"""22 December 2026 incident. Never initialize a real Hub or send a real order."""
import csv
import json
import socket
from datetime import UTC, datetime, timedelta, timezone
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from app.core.dashboard_bus import DashboardBus
from app.core.risk_manager import RiskManager
from app.hub.runtime import HubRuntime
from app.pnl.pnl_engine import PnLEngine
from app.pnl.types import TradeEvent
from app.risk.account_loss_guard import AccountLossGuard
from app.risk.risk_engine import RiskEngine
from scripts.replay.dec22_sensitivity import (
    candidate_filters,
    cutoff,
    sensitivity,
    tape,
    trigger_comparison,
)
from tests.integration.parity_trace import Trace, assert_parity, paise

DATA = Path(__file__).with_name("data")
IST = timezone(timedelta(hours=5, minutes=30))


def time_of(value):
    return datetime.fromisoformat("2026-12-22T" + value).replace(tzinfo=IST)


def session():
    with (DATA / "dec22_session.csv").open(encoding="utf8", newline="") as f:
        return list(csv.DictReader(f))


def replay(mode, tmp_path, patch, *, use_bars, restart=False):
    start = time_of("09:00:00")
    clock = SimpleNamespace(now_utc=lambda: now.astimezone(UTC))
    now = start
    external = Mock(side_effect=AssertionError("External request during offline replay"))
    patch.setattr(socket.socket, "connect", external)
    patch.setattr(socket.socket, "connect_ex", external)
    patch.setattr("app.brokers.angel_client.AngelBrokerClient.place_order", external)
    patch.setattr("app.brokers.angel_client.AngelBrokerClient.cancel_order", external)
    patch.setenv("TRADE_MODE", mode)
    patch.setenv("RISK_INCLUDE_UNREALIZED_IN_DAILY_LOSS", "true")
    patch.setattr("app.core.risk_manager.executed_tokens_tracker", Mock())
    patch.setattr(RiskManager, "_submit_order", external)
    patch.setattr(RiskManager, "square_off_all", external)
    patch.setattr(RiskManager, "_publish_legacy_kill_switch_state_to_hub", lambda self: None)
    trips = Mock(return_value=True)
    patch.setattr(RiskManager, "_propagate_kill_switch_to_durable_manager", trips)
    patch.setattr(PnLEngine, "_persist_snapshot", lambda *args: None)
    guard = AccountLossGuard()
    patch.setattr("app.core.risk_manager.account_loss_guard", guard)
    bus = DashboardBus()
    patch.setattr("app.core.risk_manager.dashboard_bus", bus)
    rows = session()
    symbols = sorted({r["contract"] for r in rows})
    bus.set_instrument_meta({s: {"symbol": s, "token": str(n + 1)} for n, s in enumerate(symbols)})
    positions = {}
    covers = Mock(return_value=True)
    engine = PnLEngine(clock=clock)
    engine._tz = ZoneInfo("Asia/Kolkata")
    engine.ensure_account_snapshot(tenant_id="fixture", broker_account_id="account")
    hub = SimpleNamespace(
        pnl_execution_mode=mode, pnl_engine=engine,
        state_store=SimpleNamespace(get_positions=lambda _: [
            SimpleNamespace(symbol=k, quantity=v, product_type="INTRADAY", execution_mode=mode,
                            virtual=mode == "SHADOW") for k, v in positions.items() if v
        ]),
        iter_legacy_risk_managers=lambda: [("account", manager)],
    )
    cached = lru_cache(maxsize=1)(lambda: hub)
    cached()
    patch.setattr("app.hub.runtime.get_hub_runtime", cached)
    settings = SimpleNamespace(
        risk_enable_daily_loss=True, risk_max_daily_loss=10000,
        risk_include_unrealized_in_daily_loss=True, risk_fail_closed_on_missing_pnl=True,
    )
    patch.setattr("app.risk.risk_engine.get_settings", lambda: settings)
    patch.setattr("app.risk.risk_engine.get_runtime_settings", lambda **kwargs: settings)

    class ReplayTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    patch.setattr("app.core.risk_manager.datetime", ReplayTime)

    def restore():
        rm = RiskManager(
            instrument_meta={s: {"symbol": s, "token": str(i + 1), "exchange": "NFO"}
                             for i, s in enumerate(symbols)},
            order_client=None, max_daily_loss=10000, max_intraday_drawdown=2500,
            kill_switch_square_off_open_positions=True, tenant_id="fixture", broker_account_id="account",
            state_path=str(tmp_path / f"{mode}-{use_bars}-{restart}.json"),
        )
        rm.current_trade_mode = mode
        rm.set_operating_mode("HUB_AUTHORITATIVE")
        rm.set_hub_exit_submitter(covers)
        return rm

    manager = restore()
    assert manager.refresh_flat_hub_on_startup()
    router_guard = RiskEngine(
        pnl_engine=engine, account_loss_guard_store=guard,
        refresh_account_loss=lambda *args: HubRuntime._refresh_account_loss(hub, *args),
    )
    trace = Trace(start)
    first_trip = None
    denied = []
    unpriced = []
    running = fills = gaps = 0
    for ts, batch in groupby(rows, key=lambda r: r["ist"]):
        now = time_of(ts)
        for row in batch:
            contract = row["contract"]
            price = int(row["price_paise"]) / 100
            units = int(row["units"])
            action = row["event"]
            if action == "bar":
                if use_bars:
                    bus.record_tick(contract, price, now)
                continue
            if action == "sell":
                allowed, reason = router_guard.check_order_allowed(
                    "fixture", "account", "ema20_strategy", SimpleNamespace(is_exit_order=False),
                )
                trace.record(now, "entry", contract=contract, quantity=units, reason=reason,
                             status="allowed" if allowed else "blocked")
                if not allowed:
                    if reason == "account_protection_unavailable" and not use_bars:
                        assert any(positions.values()) and not first_trip
                        unpriced.append(ts)
                    else:
                        assert reason == "kill_switch_active", (ts, reason)
                        denied.append(ts)
                assert not positions.get(contract)
                units = -units
            else:
                assert positions.get(contract) == -units
            # Keep consuming observed fills after a trip for forensic reconciliation.
            # A denied entry is never submitted, nor treated as hypothetical revenue.
            positions[contract] = positions.get(contract, 0) + units
            fills += 1
            delta = engine.on_trade(TradeEvent(
                "fixture", "account", "ema20_strategy", contract, units, price,
                now, reduce_only=action == "buy",
            ))
            assert paise(delta) == int(row["realized_paise"])
            running += paise(delta)
            trace.record(now, "fill", order_id=str(fills), contract=contract, quantity=abs(units),
                         side=action, price_paise=paise(price), realized_paise=running,
                         owner="ema20_strategy", exit_reason=row["reason"])
            if restart and fills == 36:
                manager = restore()
        if not use_bars and action == "bar":
            continue
        result = manager.evaluate_account_loss(now=now, source="offline_replay", force=True)
        assert result["authoritative_source"]
        assert paise(result["daily_realized_pnl"]) == running
        if result["daily_total_pnl"] is None:
            gaps += 1
        if result["kill_switch_activated"] and not first_trip:
            first_trip = (ts, paise(result["realized_drawdown"]), paise(result["total_drawdown"]))
        trace.record(now, "risk", realized_paise=running, unrealized_paise=paise(result["unrealized_pnl"]),
                     peak_paise=paise(result["daily_peak_equity"]), drawdown_paise=paise(result["total_drawdown"]),
                     kill_active=result["kill_switch_activated"])
    # Reproduce an after-close backend replacement with no new market tick.
    # The saved state can predate the corrected stream and have no peak evidence.
    new_path = tmp_path / f"cold-{mode}-{use_bars}-{restart}.json"
    cold = RiskManager(
        instrument_meta={}, order_client=None, max_daily_loss=10000, max_intraday_drawdown=2500,
        tenant_id="fixture", broker_account_id="account", state_path=str(new_path),
    )
    cold.current_trade_mode = mode
    cold.set_operating_mode("HUB_AUTHORITATIVE")
    assert cold.refresh_flat_hub_on_startup()
    assert paise(cold.daily_realized_pnl) == -137775
    assert cold.daily_peak_equity == 0 and not cold.kill_switch_activated
    assert paise(json.loads(new_path.read_text())["daily_realized_pnl"]) == -137775
    external.assert_not_called()
    if use_bars:
        covers.assert_called_once()
        cover = covers.call_args.kwargs
        assert cover["tradingsymbol"] == "BANKNIFTY29DEC2661900CE"
        assert cover["side"] == "BUY" and cover["quantity"] == 30
        assert cover["strategy_name"] == "ema20_strategy" and cover["trade_mode"] == mode
        assert cover["reason"] == "KILL_SWITCH_ACCOUNT_LOSS"
        assert cover["broker_unit_exit"] is True
    else:
        covers.assert_not_called()
        assert len(unpriced) == 3
    assert fills == 48 and not any(positions.values()) and running == -137775
    assert paise(result["daily_peak_equity"]) == 996975
    assert paise(result["realized_drawdown"]) == 1134750
    assert first_trip and trips.called and manager.kill_switch_activated
    assert not any(positions.values())
    print(mode, "bars" if use_bars else "ledger", "fills", fills, "first trip IST and drawdowns in paise",
          first_trip, "denied entries", denied, "unpriced entries", unpriced, "incomplete marks", gaps, "external calls", external.call_count)
    return trace, first_trip, denied


@pytest.mark.parametrize("use_bars", [False, True])
def test_dec22_paired_session(tmp_path, monkeypatch, use_bars):
    results = []
    for mode in ("SHADOW", "LIVE"):
        with monkeypatch.context() as patch:
            results.append(replay(mode, tmp_path, patch, use_bars=use_bars))
    assert_parity(results[0][0], results[1][0])
    assert results[0][1:] == results[1][1:]
    if use_bars:
        assert results[0][1] == ("12:51:30", 0, 263100)
        assert len(results[0][2]) == 5
    else:
        assert results[0][1][:2] == ("13:18:19.707988", 540900)
        assert len(results[0][2]) == 4


def test_dec22_policy_sensitivity():
    trades, bars = tape()
    assert len(trades) == 24
    assert candidate_filters(trades) == {
        "cooldown_60s": (6, 329625), "cooldown_180s": (11, -29175), "cooldown_300s": (13, -185475),
        "bank_fresh_cross": (13, 101250), "bank_cross_or_180s": (13, 101250),
        "cutoff_5m": (1, -200250), "cutoff_10m": (1, -200250), "cutoff_15m": (1, -200250),
    }
    for bank, boundary in ((True, "14:25:00"), (False, "14:10:00")):
        assert cutoff(time_of(boundary), bank, 5)
        assert not cutoff(time_of(boundary) - timedelta(microseconds=1), bank, 5)
    assert trigger_comparison(500, 500, .10) == [(16, 16), (4, 4)]
    assert trigger_comparison(1000, 500, .10) == [(1, 1), (4, 4)]
    assert trigger_comparison(500, 500, .20) == [(16, 4), (4, 0)]
    assert [sensitivity(trades, bars, 500, 500, .10, pct)[0][-1]
            for pct in (30, 23, 20, 15, 10)] == [0, 1, 2, 2, 4]


def test_phase6_rejects_changed_risk_and_missing_event():
    now = time_of("12:51:30")
    shadow, live = Trace(now), Trace(now)
    shadow.record(now, "risk", kill_active=True)
    with pytest.raises(AssertionError, match="missing in LIVE"):
        assert_parity(shadow, live)
    live.record(now, "risk", kill_active=False)
    with pytest.raises(AssertionError, match="kill_active"):
        assert_parity(shadow, live)


def test_dec22_restart(tmp_path, monkeypatch):
    for mode in ("SHADOW", "LIVE"):
        with monkeypatch.context() as patch:
            _, trip, denied = replay(mode, tmp_path, patch, use_bars=False, restart=True)
        assert trip[1] == 540900 and len(denied) == 4
