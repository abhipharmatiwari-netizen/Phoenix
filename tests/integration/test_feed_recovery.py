"""#452. Isolated times, synthetic identities, no broker transport."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from functools import lru_cache
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.brokers.base import (
    OrderPurpose, OrderRequest, OrderResponse, OrderSide, OrderStatus, OrderType,
    Position, ProductType, TimeInForce,
)
from app.core.clock import SimulatedClock
from app.core.dashboard_bus import DashboardBus, dashboard_bus
from app.core.risk_manager import RiskManager
from app.data.state_store import StateStore
from app.orders.interceptors import PositionOwnershipInterceptor
from app.orders.order_lifecycle import OrderLifecycleService
from app.orders.order_outbox import InMemoryOrderSubmissionOutbox
from app.orders.position_ownership import PositionOwnershipStore, derive_contract_key
from app.orders.router import OrderRouter
from app.orders.trade_processed_store import InMemoryProcessedTradeStore
from app.pnl.pnl_engine import PnLEngine
from app.pnl.types import TradeEvent
from app.risk.account_loss_guard import AccountLossGuard
from app.risk.risk_engine import RiskEngine
from app.runners.multi_instrument_stream import _refresh_stream_session
from scripts.replay.dec21_24_losses import HOLDS, instant, reconcile, sessions

IST = timezone(timedelta(hours=5, minutes=30))
SCOPE = dict(tenant_id="fixture", broker_account_id="fixture")
OWNER = "ema20_strategy"
LABEL = "BANKNIFTY_ATM_CE_62300"
SYMBOL = "BANKNIFTY29DEC2662300CE"
META = dict(symbol=SYMBOL, exchange="NFO", token="123", lot_size=30, underlying="BANKNIFTY",
            expiry="2026-12-29", kind="ATM_CE", strike=62300)
COVER = OrderRequest(
    symbol=SYMBOL, side=OrderSide.BUY, quantity=60, purpose=OrderPurpose.EXIT,
    product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY,
    order_type=OrderType.MARKET, exchange="NFO", symbol_token="123", position_label=LABEL,
    require_position_evidence=True, broker_unit_exit=True, exit_reason="KILL_SWITCH_ACCOUNT_LOSS",
)
KEY, _ = derive_contract_key(COVER)


def utc(t):
    return t.replace(tzinfo=IST).astimezone(UTC)


@pytest.fixture(params=["LIVE", "SHADOW"])
def case(request, monkeypatch):
    mode = request.param
    external = Mock(side_effect=AssertionError("unexpected transport"))
    def block_connections():
        # Install after the Windows event loop has created its private socket pair.
        for func in ("connect", "connect_ex"):
            monkeypatch.setattr(socket.socket, func, external)

    for func in ("place_order", "cancel_order"):
        monkeypatch.setattr("app.brokers.angel_client.AngelBrokerClient." + func, external)
    monkeypatch.setattr(RiskManager, "_submit_order", external)
    monkeypatch.setattr(RiskManager, "square_off_all", external)
    monkeypatch.setattr(RiskManager, "_publish_legacy_kill_switch_state_to_hub", Mock())
    monkeypatch.setattr(RiskManager, "_propagate_kill_switch_to_durable_manager", Mock(return_value=True))
    monkeypatch.setattr("app.core.risk_manager.executed_tokens_tracker", Mock())
    monkeypatch.setattr("app.data.trade_store_postgres.insert_trade_postgres", Mock())
    monkeypatch.setattr("app.orders.order_lifecycle.insert_trade_record", Mock())
    monkeypatch.setattr(PnLEngine, "_persist_snapshot", Mock())
    monkeypatch.setattr(OrderRouter, "_record_order_to_bq", Mock())
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setenv("QUOTE_FRESHNESS_THRESHOLD_OPTIONS_SECONDS", "120")
    monkeypatch.setenv("RISK_INCLUDE_UNREALIZED_IN_DAILY_LOSS", "true")
    for var in ("ORDER_TRADE_CSV_ENABLED", "ORDER_CSV_ENABLED", "TRADE_CSV_ENABLED"):
        monkeypatch.setenv(var, "false")
    monkeypatch.setattr(dashboard_bus, "__dict__", DashboardBus().__dict__)
    dashboard_bus.set_instrument_meta({LABEL: META})
    settings = SimpleNamespace(
        default_time_zone="Asia/Kolkata", position_ownership_enabled=True,
        position_ownership_allow_system_exit=True, order_router_enforce_idempotency=True,
        risk_enable_daily_loss=True, risk_max_daily_loss=10000, risk_include_unrealized_in_daily_loss=True,
        risk_fail_closed_on_missing_pnl=True,
    )
    for mod in ("app.orders.router", "app.risk.risk_engine"):
        monkeypatch.setattr(mod + ".get_settings", lambda: settings)
        monkeypatch.setattr(mod + ".get_runtime_settings", lambda **kw: settings)
    clock = SimulatedClock(utc(instant(23, "09:00:00")))

    class ReplayTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now_utc().astimezone(tz)

    for mod in ("app.core.risk_manager", "app.orders.position_ownership"):
        monkeypatch.setattr(mod + ".datetime", ReplayTime)
    pnl = PnLEngine(clock=clock)
    pnl.ensure_account_snapshot(**SCOPE)
    runner = SimpleNamespace(**SCOPE, runtime_mode=mode, is_running=True, place_order=AsyncMock())
    yield SimpleNamespace(mode=mode, virtual=mode == "SHADOW", clock=clock, runner=runner,
                          state=StateStore(), pnl=pnl, patch=monkeypatch, isolate=block_connections)
    external.assert_not_called()


def position(c, qty):
    pos = Position(SYMBOL, -qty, 510.10, ProductType.INTRADAY, execution_mode=c.mode, virtual=c.virtual)
    pos.symbol_token, pos.lot_size, pos.exchange = "123", 30, "NFO"
    c.state.set_positions("fixture", [pos] if qty else [])
    c.state.update_positions_status(
        "fixture", status="OK", last_ok_ts=c.clock.now_utc().isoformat(), last_count=int(bool(qty)),
        error_reason=None, blocked_ts=None, retry_after_seconds=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [0, 30])
async def test_restart_pending_cover_survives_watchdog_and_late_reports(case, partial):
    c = case
    c.isolate()
    outbox = InMemoryOrderSubmissionOutbox()
    markers = InMemoryProcessedTradeStore()
    request = replace(COVER, origin_execution_mode=c.mode)
    mode = dict(execution_mode=c.mode, virtual=c.virtual)
    owner = PositionOwnershipStore()

    def boot():
        shared = dict(state_store=c.state, pnl_engine=c.pnl, clock=c.clock, submission_outbox=outbox,
                      position_ownership_store=owner)
        service = OrderLifecycleService(**shared, processed_store=markers)
        router = OrderRouter(
            **shared, hub=SimpleNamespace(get_runner=lambda _: c.runner), capital_engine=None,
            risk_engine=None, profit_engine=None, order_lifecycle=service,
            interceptors=(PositionOwnershipInterceptor(store=owner),),
        )
        return service, router

    async def submit(key, req=request):
        return (await router.submit_order(**SCOPE, strategy_id=OWNER,
                                          order_req=replace(req, idempotency_key=key)))[1]

    service, router = boot()
    entry = replace(request, purpose=OrderPurpose.ENTRY, side=OrderSide.SELL,
                    require_position_evidence=False, broker_unit_exit=False, exit_reason=None)
    service.register_submission(
        **SCOPE, strategy_id=OWNER, contract_key=KEY, hub_order_id="original-entry",
        order_req=entry, response=OrderResponse("sell", "FILLED", "fixture", 60, 510.10, **mode),
    )
    assert c.state.get_positions("fixture")[0].symbol_token == META["token"]
    position(c, 60)
    wrong_token = await submit("wrong-token", replace(request, symbol_token="456"))
    assert wrong_token.status == "REJECTED"
    c.runner.place_order.assert_not_awaited()
    c.runner.place_order.return_value = OrderResponse("first", "OPEN", "pending", **mode)
    assert (await submit("original")).status == "OPEN"
    initial = OrderStatus("first", SYMBOL, "BUY", "PARTIALLY_FILLED" if partial else "OPEN",
                          "MARKET", "INTRADAY", 60, partial, 590 if partial else None, **mode)
    c.clock.advance(timedelta(seconds=330))
    c.state = StateStore()
    position(c, 60 - partial)
    # A reused ID with a contradictory contract must never consume the original exit.
    conflict = replace(initial, symbol="OTHERCE", status="FILLED", filled_quantity=60, average_price=590)
    c.state.set_orders("fixture", [conflict])
    checkpoint = deepcopy(service._position_records)
    service, router = boot()
    service._position_records = checkpoint
    await router.recover_submission_outbox()
    assert service.has_pending_account("fixture")
    assert len(outbox.list_active_submissions()) == 1
    c.state.set_orders("fixture", [initial])
    await router.recover_submission_outbox()
    assert service.has_pending_account("fixture")
    assert owner.get_owner(**SCOPE, contract_key=KEY) == OWNER
    assert not service.has_pending_exit(**SCOPE, execution_mode=c.mode, request=replace(request, symbol="OTHERCE"))
    assert not service.has_pending_exit(**SCOPE, execution_mode=c.mode, request=replace(request, side=OrderSide.SELL))
    assert not service.has_pending_exit(**SCOPE, execution_mode="SHADOW" if not c.virtual else "LIVE", request=request)
    assert not service.has_pending_exit(tenant_id="other", broker_account_id="fixture",
                                        execution_mode=c.mode, request=request)
    for i in range(2):
        c.clock.advance(timedelta(seconds=100))
        position(c, 60 - partial)
        retry = await submit(f"retry-{i}")
        assert retry.status == "REJECTED" and "exit_already_in_flight" in retry.message
    c.runner.place_order.assert_awaited_once()

    def report(row):
        service.process_observed_order_status("fixture", row, transition_source="snapshot")

    terminal = replace(initial, status="CANCELLED" if partial else "FILLED",
                       filled_quantity=partial or 60, average_price=590)
    for wrong in (conflict, replace(terminal, side="SELL"), replace(terminal, quantity=90),
                  replace(terminal, product_type="DELIVERY"), replace(terminal, filled_quantity=90)):
        report(wrong)
        assert service.has_pending_account("fixture")
    report(initial)
    report(terminal)
    report(initial)
    report(terminal)
    assert not service.has_pending_account("fixture")
    c.state.set_orders("fixture", [])
    if partial:
        assert owner.get_owner(**SCOPE, contract_key=KEY) == OWNER
        position(c, 30)
        c.runner.place_order.return_value = OrderResponse("last", "FILLED", "done", 30, 590, **mode)
        assert (await submit("residual")).status == "FILLED"
        report(terminal)
    assert [call.args[0].quantity for call in c.runner.place_order.await_args_list] == (
        [60, 30] if partial else [60]
    )
    assert not owner.get_owner(**SCOPE, contract_key=KEY)
    assert c.pnl.get_current_realized_pnl("fixture", "fixture") == pytest.approx(-4794)
    assert not outbox.list_active_submissions()


def test_dec23_feed_gap_session_expiry_and_restart(case, tmp_path):
    c = case
    c.isolate()
    trade, = [t for t in reconcile(sessions()[23]) if t.entry.ts == instant(23, "10:29:01.979889")]
    hold = HOLDS[0]
    guard = AccountLossGuard()
    c.patch.setattr("app.core.risk_manager.account_loss_guard", guard)
    runtime = SimpleNamespace(pnl_execution_mode=c.mode, state_store=c.state, pnl_engine=c.pnl)
    hub = lru_cache(maxsize=1)(lambda: runtime)
    hub()
    c.patch.setattr("app.hub.runtime.get_hub_runtime", hub)
    risk = RiskEngine(pnl_engine=c.pnl, account_loss_guard_store=guard)
    covers = Mock(return_value=True)

    def boot():
        rm = RiskManager(
            instrument_meta={LABEL: META}, order_client=None, max_daily_loss=10000,
            max_intraday_drawdown=2500, kill_switch_square_off_open_positions=True,
            state_path=str(tmp_path / "risk.json"), **SCOPE,
        )
        rm.current_trade_mode = c.mode
        rm.set_operating_mode("HUB_AUTHORITATIVE")
        rm.set_hub_exit_submitter(covers)
        return rm

    def advance(when):
        target = utc(instant(23, when) if isinstance(when, str) else when)
        assert target >= c.clock.now_utc()
        return c.clock.advance(target - c.clock.now_utc())

    def value(when, quote=None):
        now = advance(when)
        if quote is not None:
            dashboard_bus.record_tick(LABEL, quote, now)
        return manager.evaluate_account_loss(now=now, force=True)

    def allowed(purpose):
        return risk.check_order_allowed("fixture", "fixture", OWNER, replace(COVER, purpose=purpose))

    def unavailable(when):
        result = value(when)
        assert result["authoritative_source"] == "hub_pnl_engine_incomplete_mark"
        assert result["unrealized_pnl"] is result["daily_total_pnl"] is result["total_drawdown"] is None
        assert result["daily_peak_total_pnl"] == pytest.approx(3463.50)
        assert allowed(OrderPurpose.ENTRY) == (False, "missing_pnl_fail_closed")
        assert allowed(OrderPurpose.EXIT)[0]
        covers.assert_not_called()

    for event in sessions()[23]:
        if event.ts > trade.entry.ts:
            break
        if event.kind == "bar":
            continue
        qty = -event.units if event.kind == "entry" else event.units
        c.pnl.on_trade(TradeEvent("fixture", "fixture", OWNER, event.symbol, qty, event.price / 100,
                                  advance(event.ts), reduce_only=qty > 0))
    position(c, 30)
    manager = boot()
    # Peak implied by recorded account total and drawdown. Its tick time is unknown.
    manager.daily_peak_total_pnl = (hold.realized + hold.floating + hold.drawdown) / 100
    closes = {b.ts.time().isoformat(): b.price / 100 for b in trade.marks}
    assert not [k for k in closes if "10:38:30" < k < "10:44:00"]
    assert value("10:38:30", closes["10:38:30"])["daily_total_pnl"] == pytest.approx(2419.50)
    assert value("10:38:37")["daily_total_pnl"] == pytest.approx(2419.50)
    unavailable("10:41:01")
    manager._persist_state(force=True)
    manager = boot()
    dashboard_bus.__dict__ = DashboardBus().__dict__
    dashboard_bus.set_instrument_meta({LABEL: META})
    unavailable("10:41:31")

    # Inject an expired credential and renewal, independently of the outage's cause.
    from app.core import daily_levels

    reply = SimpleNamespace(status=401, read=lambda: b"{}")
    connection = SimpleNamespace(request=Mock(), close=Mock(), getresponse=lambda: reply)
    c.patch.setattr(daily_levels, "_make_angel_connection", lambda: connection)
    c.patch.setattr(daily_levels.rate_limiter, "acquire", lambda _: None)
    client = SimpleNamespace(_headers=dict, jwt_token="expired")
    levels = daily_levels.DailyLevelsCache(client)
    assert not levels.refresh_for_instruments([dict(label="BANKNIFTY_IDX", exchange="NSE", token=1)])
    assert levels.auth_expired
    session = dict(clientCode="test", API_KEY="test", jwtToken="renewed", feedToken="feed")
    ws = Mock()
    with pytest.raises(ValueError):
        _refresh_stream_session(session, "other", "test", client, ws)
    ws.stage_session_for_reconnect.assert_not_called()
    unavailable("10:41:44")
    _refresh_stream_session(session, "test", "test", client, ws)
    ws.stage_session_for_reconnect.assert_called_once()
    unavailable("10:41:56")
    dashboard_bus.record_tick("BANKNIFTY_IDX", 62300, advance("10:42:00"))
    unavailable("10:42:00")
    dashboard_bus.set_instrument_meta({LABEL: {**META, "symbol": "OTHERCE", "token": "456"}})
    dashboard_bus.record_tick(LABEL, 700, advance("10:43:59"))
    unavailable("10:43:59")
    dashboard_bus.set_instrument_meta({LABEL: {**META, "token": "456"}})
    dashboard_bus.record_tick(LABEL, 700, advance("10:43:59.500"))
    unavailable("10:43:59.500")
    dashboard_bus.set_instrument_meta({LABEL: META})
    for ts in ("10:44:00", "10:44:30", "10:45:00"):
        result = value(ts, closes[ts])
        assert result["daily_total_pnl"] == pytest.approx(3408 + (510.10 - closes[ts]) * 30)
        assert not result["kill_switch_activated"]
    # The decision mark follows from logged floating P&L and the only open leg.
    result = value(hold.trip, (trade.entry.price - hold.floating / trade.entry.units) / 100)
    assert result["total_drawdown"] == pytest.approx(2512.50)
    assert result["kill_switch_activated"] and result["daily_total_pnl"] == pytest.approx(951)
    covers.assert_called_once_with(
        label=LABEL, strategy_name=OWNER, exchange="NFO", symboltoken="123", tradingsymbol=SYMBOL,
        side="BUY", quantity=30, broker_unit_exit=True, trade_mode=c.mode, tag="KILL_SWITCH_EXIT",
        reason="KILL_SWITCH_ACCOUNT_LOSS",
    )
    manager._persist_state(force=True)
    manager = boot()
    assert value("10:45:05")["kill_switch_activated"]
    delta = c.pnl.on_trade(TradeEvent("fixture", "fixture", OWNER, SYMBOL, 30,
                                      trade.exit.price / 100, advance(trade.exit.ts), reduce_only=True))
    assert delta == pytest.approx(-2401.50)
    position(c, 0)
    for ts in ("11:08:19", "11:12:40", "11:13:29"):
        result = value(ts)
        assert result["daily_total_pnl"] == pytest.approx(1006.50)
        assert result["kill_switch_activated"]
        assert allowed(OrderPurpose.ENTRY) == (False, "kill_switch_active")
    covers.assert_called_once()


@pytest.mark.parametrize("terminal", ["CANCELLED", "FILLED"])
def test_delayed_carry_forward_exit_accepts_angel_spelling_only_for_same_product(case, terminal):
    c = case
    c.isolate()
    service = OrderLifecycleService(state_store=c.state, pnl_engine=c.pnl, clock=c.clock,
                                    processed_store=InMemoryProcessedTradeStore())
    cover = replace(COVER, product_type=ProductType.CARRY_FORWARD, origin_execution_mode=c.mode)
    entry = replace(cover, purpose=OrderPurpose.ENTRY, side=OrderSide.SELL, broker_unit_exit=False,
                    require_position_evidence=False, exit_reason=None)
    key, _ = derive_contract_key(cover)
    scope = dict(**SCOPE, strategy_id=OWNER, contract_key=key)
    mode = dict(execution_mode=c.mode, virtual=c.virtual)
    service.register_submission(**scope, hub_order_id="entry", order_req=entry,
                                response=OrderResponse("entry", "FILLED", "fixture", 60, 510, **mode))
    service.register_submission(**scope, hub_order_id="cover", order_req=cover,
                                response=OrderResponse("cover", "OPEN", "pending", **mode))
    filled = terminal == "FILLED"
    report = OrderStatus("cover", SYMBOL, "BUY", terminal, "MARKET", "CARRYFORWARD",
                         60, 60 if filled else 0, 520 if filled else None, **mode)
    for product in ("INTRADAY", "DELIVERY", "", "UNKNOWN"):
        service.process_observed_order_status("fixture", replace(report, product_type=product))
        assert service.has_pending_exit(**SCOPE, execution_mode=c.mode, request=cover)
    service.process_observed_order_status("fixture", report)
    assert not service.has_pending_account("fixture")
    assert c.pnl.get_current_realized_pnl("fixture", "fixture") == pytest.approx(-600 if filled else 0)
