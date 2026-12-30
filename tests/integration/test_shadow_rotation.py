import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.brokers.base import OrderPurpose, OrderSide
from app.brokers.base import Balance, OrderResponse, Position, ProductType
from app.core.startup_config_validator import validate_startup_config
from app.core.strategy_config_loader import load_strategy_env_from_yaml
from app.core.universe_builder import _build_index_underlying
from app.orders import router
from app.orders.order_outbox import InMemoryOrderSubmissionOutbox
from app.runners.multi_instrument_stream import STRATEGY_REGISTRY, _should_dispatch_strategy_bar
from app.runners.stream_indicator_plan import build_indicator_engine_plan
from app.runners.stream_position_quotes import held_tick_label
from app.strategies.adaptive import MarketContextBuilder, Regime, RegimeClassifier, StrategySelector, StrategySelectorConfig
from app.strategies.delta_strangle import DeltaStrangleStrategy
from app.strategies.exclusive_nifty_ce_buy import ExclusiveNiftyCeBuyStrategy
from app.strategies.put_reversion_writer import PutReversionWriterStrategy
from scripts.replay.switch_sweep import REGIMES, EMA, DELTA, CE, REV, MOM, Day, rank

INDICES = {"NIFTY_IDX", "BANKNIFTY_IDX", "SENSEX_IDX"}


@pytest.fixture
def rotation(monkeypatch):
    for key in ("PHOENIX_SHADOW_ROTATION", "ENABLE_MULTI_HUB", "USE_HUB_ROUTER",
                "AUTO_STRATEGY_SELECT_ENABLED", "HUB_ROUTE_VALIDATION_FAIL_FAST"):
        monkeypatch.setenv(key, "true")
    monkeypatch.setenv("TRADE_MODE", "SHADOW")
    monkeypatch.setenv("CONTROL_PLANE_BACKEND", "postgres")
    monkeypatch.setenv("REQUIRE_LIVE_TRADE_MODE", "false")
    # The loader exports defaults. Restore these too when the fixture exits.
    from app.core import strategy_config_loader
    monkeypatch.setattr(strategy_config_loader, "_set_env_if_missing", lambda *args: None)
    return load_strategy_env_from_yaml()


@pytest.mark.parametrize("key,value", [("TRADE_MODE", "LIVE"), ("ENABLE_MULTI_HUB", "false"),
                                       ("USE_HUB_ROUTER", "false"), ("CONTROL_PLANE_BACKEND", "memory"),
                                       ("AUTO_STRATEGY_SELECT_ENABLED", "false")])
def test_rotation_requires_authoritative_shadow(rotation, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="rotation requires"):
        load_strategy_env_from_yaml()


@pytest.mark.parametrize("name,other,segment", [("NIFTY", "NIFTYNXT50", "NFO"),
                                               ("SENSEX", "SENSEX50", "BFO")])
def test_rotation_exact_paired_strikes(rotation, monkeypatch, name, other, segment):
    monkeypatch.setattr("app.core.universe_builder.get_ltp_for_token", lambda *_: 10001)
    chain = pd.DataFrame([
        {"name": base, "exch_seg": segment, "strike": strike * 100, "expiry": "01JAN2099",
         "symbol": f"{base}01JAN99{strike}{side}", "token": f"{base}_{strike}_{side}"}
        for base, strikes in [(name, [9900, 9950, 10000, 10010, 10050, 10100]), (other, [9995, 10005])]
        for strike in strikes for side in ("CE", "PE") if (strike, side) != (10010, "PE")
    ])
    entry = {"name": name, "options": {"otm_steps": [1, 2, 3]}}
    rows = _build_index_underlying(entry, chain, "", "")[1:]
    assert len(rows) == len({r["token"] for r in rows}) == 8
    assert {r["strike"] for r in rows if r["kind"].startswith("ATM")} == {10000}
    assert {r["strike"] for r in rows if r["kind"] == "OTM_CE"} == {10050, 10100}
    assert {r["strike"] for r in rows if r["kind"] == "OTM_PE"} == {9900, 9950}
    assert all(r["token"].startswith(name + "_") for r in rows)
    with pytest.raises(RuntimeError, match="Insufficient paired"):
        _build_index_underlying(entry, chain[chain.strike >= 1000000], "", "")


def test_rotation_configuration(rotation):
    validate_startup_config(strategy_cfg=rotation, trade_mode="SHADOW", disable_trading_window_filter=False,
                            known_strategy_names=STRATEGY_REGISTRY,
                            env={"AUTO_STRATEGY_SELECT_ENABLED": "true",
                                 "AUTO_STRATEGY_MAX_ACTIVE_PER_UNDERLYING": "2"})
    plan = build_indicator_engine_plan(rotation)
    for tf in (60, 300):
        assert {20, 50} <= set(plan.ema_periods_by_timeframe[tf])
    assert 20 in plan.ema_periods_by_timeframe[900]
    assert {30, 60, 300, 900} <= set(plan.engine_timeframes)
    assert {k for k, r in rotation["instruments"].items() if r["enabled"]} == INDICES
    selector = StrategySelector(StrategySelectorConfig.from_raw(rotation["strategy_selection"]))
    names = {row["name"] for row in rotation["strategies"] if row["enabled"]}
    assert names == {EMA, CE, DELTA, MOM, REV}
    for row in rotation["strategies"]:
        assert {i["label"] for i in row["instruments"]} == INDICES
        if row["name"] in (EMA, CE, MOM):
            assert row["params"]["dynamic_policy"]["enabled"]
    for label in INDICES:
        assert not selector.config.ema20_bypasses_selector_for(label)
        allowed = rotation["instruments"][label]["allowed_strategies"]
        assert set(allowed) == names
        for regime in Regime:
            choice = selector.select(underlying=label, regime=regime, allowed_strategies=allowed)
            assert set(choice.selected_strategies) == {n for n, rs in REGIMES.items() if regime.value in rs}


@pytest.mark.parametrize("label", sorted(INDICES))
def test_rotation_from_market_bars(rotation, label):
    selector = StrategySelector(StrategySelectorConfig.from_raw(rotation["strategy_selection"]))
    builder, classifier = MarketContextBuilder(), RegimeClassifier()
    allowed = rotation["instruments"][label]["allowed_strategies"]
    now = datetime(2026, 12, 29, 4, tzinfo=timezone.utc)
    ema = 25000

    def bars(n, *, direction=0, adx=30, atr=10):
        nonlocal now, ema
        choices = []
        for _ in range(n):
            now += timedelta(minutes=1)
            ema += direction
            context = builder.build(
                candle=SimpleNamespace(start_ts=now, c=ema + direction * 2),
                indicators=dict(ema_20=ema, adx=adx, atr=atr, plus_di=22 + 8 * direction,
                                minus_di=14 - 8 * direction),
            )
            result = selector.select(underlying=label, regime=classifier.update(context),
                                     allowed_strategies=allowed)
            choices.append(set(result.selected_strategies))
        return choices

    assert bars(12, adx=12) == [set()] * 11 + [{DELTA}]
    assert bars(3, direction=1) == [{DELTA}, {DELTA}, {CE, REV}]
    assert bars(7, direction=-1)[-1] == {MOM}
    assert bars(3, adx=21)[-1] == {EMA, REV}
    assert bars(3, atr=25)[-1] == set()
    assert bars(3, adx=12)[-1] == {DELTA}
    assert bars(1, adx=None) == [set()]


def test_rotation_matches_swept_parameters(rotation):
    report = Path(__file__).resolve().parents[2] / "docs/observations/SHADOW-rotation-selected-2026-12-29.csv"
    with report.open(encoding="utf-8", newline="") as f:
        selected = {(r["strategy"], r["symbol"]): json.loads(r["params"]) for r in csv.DictReader(f)}
    assert len(selected) == 10
    for row in rotation["strategies"]:
        for inst in row["instruments"]:
            params = {**row["params"], **inst}
            symbol = inst["label"].split("_")[0]
            expected = selected[row["name"], "BANKNIFTY" if symbol == "SENSEX" else symbol]
            for key, value in expected.items():
                if key == "first":
                    key = "entry_start_ist" if row["name"] == DELTA else "first_entry_time"
                    value = f"{value // 60:02}:{value % 60:02}"
                assert params[key] == value, (symbol, row["name"], key)


def test_deselection_preserves_management_and_cancels_queued_entry(monkeypatch):
    monkeypatch.setattr("app.strategies.exclusive_nifty_ce_buy.build_exclusive_nifty_ce_indicator_store",
                       lambda **kwargs: None)
    ce = ExclusiveNiftyCeBuyStrategy({}, None, None, env_prefix="NIFTY_", underlying_label="NIFTY_IDX")
    now = datetime.now(timezone.utc)
    ce.state.last_reset_date = ce._now_ist().date()
    ce.state.pending_entry_at = now - timedelta(seconds=1)
    ce._enter_position = Mock()
    assert _should_dispatch_strategy_bar(
        bar_label="NIFTY_IDX", underlying_label="NIFTY_IDX", timeframe_seconds=60,
        candle=None, bar_ts=now, strategy_row={"name": CE, "underlying": "NIFTY_IDX", "instance": ce},
        strategy_switch=Mock(), instrument_controller=Mock(), is_strategy_selected=lambda *args: False,
        is_strict_target_strategy=lambda name: False, strict_cutoff_reached=lambda ts: False, entry_only=True,
    )
    assert not ce.selector_entries_allowed
    ce.on_tick("NIFTY_IDX", 25000)
    assert ce.state.pending_entry_at is None
    ce._enter_position.assert_not_called()


@pytest.mark.parametrize("selected", [True, False])
def test_recovery_requires_prior_support_and_selection(selected):
    writer = PutReversionWriterStrategy({}, None, None, env_prefix="NIFTY_", underlying_label="NIFTY_IDX",
                                        params={"initial_window_bars": 3})
    writer._enter_position = Mock()
    writer.selector_entries_allowed = selected
    now = datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc)
    for i, low in enumerate([100, 102, 101, 97, 100]):
        c = SimpleNamespace(start_ts=now + timedelta(minutes=5*i), low=low, h=105, o=low, c=103)
        writer.on_bar("NIFTY_IDX", 300, c, {"rsi": 40 + i, "macd_hist": i, "ema_20": 101})
        if i == 3:
            assert writer.state.pending_recovery and writer.state.support_price == 100
    assert writer._enter_position.call_count == int(selected)


def delta(monkeypatch, statuses):
    meta = {}
    for side in ("CE", "PE"):
        for step in (1, 2, 3):
            strike = 25000 + (50 if side == "CE" else -50) * step
            meta[f"NIFTY_OTM_{side}_{strike}"] = dict(
                underlying="NIFTY", kind="OTM_" + side, symbol=f"NIFTY26DEC{strike}{side}",
                lot_size=65, strike=strike, token=str(strike), exchange="NFO")
    submitted = []
    def submit(**kwargs):
        submitted.append(kwargs["order_req"])
        return SimpleNamespace(status=statuses[len(submitted)-1])
    monkeypatch.setattr("app.strategies.delta_strangle.place_order_via_bridge", submit)
    d = DeltaStrangleStrategy(meta, otm_steps=2, entry_start_ist="00:00", entry_end_ist="23:59")
    d.last_price = dict.fromkeys(meta, 100)
    d.on_tick("NIFTY_IDX", 25000)
    return d, submitted


def test_first_rejection_never_opens_put(monkeypatch):
    d, sent = delta(monkeypatch, ["REJECTED"])
    assert len(sent) == 1 and not d.open_legs


def test_second_rejection_unwinds_only_accepted_leg(monkeypatch):
    d, sent = delta(monkeypatch, ["ACCEPTED", "REJECTED", "ACCEPTED"])
    assert sent[0].symbol.endswith("25100CE") and sent[1].symbol.endswith("24900PE")
    assert sent[2].purpose == OrderPurpose.EXIT and sent[2].symbol == sent[0].symbol
    assert not d.open_legs


def test_matching_virtual_pair_only(monkeypatch):
    d, sent = delta(monkeypatch, ["ACCEPTED"] * 3)
    monkeypatch.setattr(router, "_strategy_risk_limits", lambda: {"shadow_pair_max_open_lots": 2})
    row = dict(symbol=sent[0].symbol, quantity=-65, virtual=True)
    def cap(process="SHADOW", runner="SHADOW", owner=DELTA):
        return router._shadow_pair_limit(process, runner, owner, sent[1], [row], "NIFTY", 65, 1)
    assert cap() == 2
    assert cap(process="LIVE") == cap(runner="LIVE") == cap(owner=EMA) == 1
    row["virtual"] = False
    assert cap() == 1
    row.update(virtual=True, quantity=65)
    assert cap() == 1
    d.selector_entries_allowed = False
    leg = next(iter(d.open_legs.values()))
    d.reconcile_open_legs({}, previous_instrument_meta=d.instrument_meta)
    label = held_tick_label(d, {"token": leg.symbol_token, "symbol": leg.broker_symbol})
    assert label == leg.label
    d.on_tick(label, 200)
    assert sent[-1].side == OrderSide.BUY and sent[-1].purpose == OrderPurpose.EXIT
    assert len(d.open_legs) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["LIVE", "SHADOW"])
async def test_router_pair_scope_and_lot_conversion(rotation, monkeypatch, mode):
    # Exercise the actual preflight, sizing and dispatch. The fake account has
    # no broker client or connection. Even with SHADOW limits loaded, LIVE
    # must reject the second short leg at the normal one-lot ceiling.
    _, requests = delta(monkeypatch, ["ACCEPTED", "ACCEPTED"])
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setattr(router, "_strategy_risk_limits", lambda: rotation["risk"]["risk_limits"])
    monkeypatch.setattr(router.dashboard_bus, "resolve_instrument_meta",
                        lambda **kwargs: {"lot_size": 65, "underlying": "NIFTY"})
    monkeypatch.setattr(router.dashboard_bus, "get_fresh_contract_price", lambda **kwargs: (100, "fixture"))
    submitted = []
    async def place(request):
        submitted.append(request)
        return OrderResponse(broker_order_id="fixture", status="SUCCESS", message="ok")
    runner = SimpleNamespace(is_running=True, runtime_mode=mode, place_order=place)
    store = SimpleNamespace(
        get_balance=lambda _: Balance(available=1e6, utilized=0, total=1e6),
        get_positions=lambda _: [Position(requests[0].symbol, -65, 100, ProductType.INTRADAY,
                                          virtual=mode == "SHADOW", execution_mode=mode)],
        set_last_order_response=lambda *_: None,
    )
    hub_router = router.OrderRouter(hub=SimpleNamespace(get_runner=lambda _: runner), capital_engine=None,
                                    risk_engine=None, profit_engine=None, state_store=store, interceptors=(),
                                    submission_outbox=InMemoryOrderSubmissionOutbox())
    _, response = await hub_router.submit_order(tenant_id="fixture", broker_account_id="fixture",
                                                strategy_id=DELTA, order_req=requests[1])
    if mode == "LIVE":
        assert response.message == "max_open_lots_exceeded" and not submitted
    else:
        assert response.status == "SUCCESS"
        assert len(submitted) == 1 and submitted[0].quantity == 65


def test_missing_exit_and_ranking():
    day = Day.__new__(Day)
    day.marks = {"call": {1400: 100}}
    day.units = 65
    assert day.leg(DELTA, "call", 1400, 0, 0, .1, .1, None, None, None, None, 10) is None
    row = {f"train_{field}_{delay}": 0 for field in ("missing", "active", "best", "net", "gaps")
           for delay in (0, 1)}
    assert rank(row) == rank(dict(row, later_net_0=100000))
    assert rank(row) > rank(dict(row, train_missing_0=1, train_net_0=100000))
