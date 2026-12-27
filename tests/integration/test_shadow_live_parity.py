"""Deterministic account valuation and risk checks with no real order transport."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.brokers.base import (
    OrderPurpose, OrderRequest, OrderResponse, OrderSide, OrderType, Position, ProductType, TimeInForce,
)
from app.brokers.shadow_client import ShadowBrokerClient
from app.core.dashboard_bus import DashboardBus
from app.core.risk_manager import RiskManager
from app.data.state_store import StateStore
from app.hub.account_runner import AccountRunner
from app.hub.exit_engines import (
    EODExitEngine, PositionTrailingLockEngine, ProfitSweepEngine, build_position_exit_plan,
)
from app.orders.interceptors import (
    CapitalGuardInterceptor,
    PositionOwnershipInterceptor,
    ProfitGuardInterceptor,
    RiskGuardInterceptor,
)
from app.orders.order_outbox import InMemoryOrderSubmissionOutbox
from app.orders.position_ownership import PositionOwnershipStore, derive_contract_key_from_position
from app.orders.router import OrderRouter
from app.pnl.pnl_engine import PnLEngine
from app.pnl.position_trailing_lock import PositionTrailingLockManager
from app.pnl.profit_lock import ProfitLockManager
from app.risk.account_loss_guard import AccountLossGuard
from app.risk.capital_engine import CapitalEngine
from app.risk.profit_engine import ProfitEngine
from app.risk.risk_engine import RiskEngine
from app.strategies import ema20_strategy as ema20
from app.tenants.models import BrokerAccountModel
from tests.integration.parity_trace import Trace, assert_parity, paise


SYMBOL = "BANKNIFTY29DEC2663500CE"
LABEL = "BANKNIFTY_ATM_CE_63500"
META = {"symbol": SYMBOL, "token": "123", "lot_size": 30}


@pytest.fixture
def quotes(monkeypatch):
    bus = DashboardBus()
    bus.set_instrument_meta({LABEL: META})
    monkeypatch.setattr("app.hub.account_runner.dashboard_bus", bus)
    monkeypatch.setattr("app.brokers.shadow_client.dashboard_bus", bus)
    monkeypatch.setattr("app.core.risk_manager.dashboard_bus", bus)
    monkeypatch.setenv("QUOTE_FRESHNESS_THRESHOLD_OPTIONS_SECONDS", "120")
    return bus


def _account():
    return BrokerAccountModel(
        tenant_id="test", broker_account_id="test", broker_type="angel",
        display_name="test", client_code="test", secret_ref="test",
    )


def _runner(mode):
    store = StateStore()
    store.set_positions("test", [Position(SYMBOL, -30, 967.55, ProductType.INTRADAY)])
    runner = AccountRunner(
        tenant_id="test", broker_account=_account(), runtime_mode=mode,
        broker_client=SimpleNamespace(), state_store=store, pnl_engine=PnLEngine(),
    )
    return runner, store


@pytest.fixture(params=["SHADOW", "LIVE"])
def loss_case(request, quotes, monkeypatch, tmp_path):
    mode = request.param
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setenv("RISK_INCLUDE_UNREALIZED_IN_DAILY_LOSS", "true")
    guard = AccountLossGuard()
    monkeypatch.setattr("app.core.risk_manager.account_loss_guard", guard)
    monkeypatch.setattr("app.core.risk_manager.executed_tokens_tracker", Mock())
    for name in (
        "_publish_legacy_kill_switch_state_to_hub", "_load_hub_authoritative_flat_account_pnl",
        "_propagate_kill_switch_to_durable_manager", "square_off_all",
    ):
        monkeypatch.setattr(RiskManager, name, Mock(return_value=None))
    monkeypatch.setattr(RiskManager, "_submit_order", Mock(side_effect=AssertionError("order")))
    settings = SimpleNamespace(
        risk_enable_daily_loss=True, risk_max_daily_loss=5000,
        risk_include_unrealized_in_daily_loss=True, risk_fail_closed_on_missing_pnl=True,
    )
    monkeypatch.setattr("app.risk.risk_engine.get_settings", lambda: settings)
    monkeypatch.setattr("app.risk.risk_engine.get_runtime_settings", lambda **kw: settings)

    def manager():
        rm = RiskManager(
            instrument_meta={LABEL: META}, order_client=None, max_daily_loss=5000,
            max_intraday_drawdown=2500, kill_switch_square_off_open_positions=True,
            state_path=str(tmp_path / "risk.json"), tenant_id="test", broker_account_id="test",
        )
        rm.current_trade_mode = mode
        return rm

    risk = manager()
    risk.open_positions[LABEL] = dict(
        side="SELL", qty=1, lot_size=30, entry_price=967.55, tradingsymbol=SYMBOL,
        symboltoken="123",
    )
    return SimpleNamespace(
        mode=mode, risk=risk, guard=guard, bus=quotes, restart=manager, settings=settings,
        now=datetime.now(timezone.utc),
    )


def _guard_decision(case, purpose):
    # Even a previously healthy hub snapshot cannot override a known missing mark.
    cached = SimpleNamespace(
        get_current_total_pnl=lambda **kw: 0.0, get_current_realized_pnl=lambda **kw: 0.0,
    )
    engine = RiskEngine(pnl_engine=cached, account_loss_guard_store=case.guard)
    return engine.check_order_allowed("test", "test", "ema20", OrderRequest(
        symbol=SYMBOL, quantity=30, side=OrderSide.BUY, order_type=OrderType.MARKET,
        product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY, purpose=purpose,
    ))


@pytest.mark.parametrize("identity", ["symbol_token", "token_only"])
def test_old_label_reassigned_never_prices_the_new_contract(loss_case, identity):
    c = loss_case
    if identity == "token_only":
        del c.risk.open_positions[LABEL]["tradingsymbol"]
    c.bus.set_instrument_meta({
        LABEL: {"symbol": "OTHERCE", "token": "456"}, "OTM": META,
    })
    c.bus.record_tick(LABEL, 1, c.now)
    c.bus.record_tick("OTM", 1067.55, c.now)
    result = c.risk.evaluate_account_loss(now=c.now, force=True)
    assert result["unrealized_pnl"] == pytest.approx(-3000)
    assert result["kill_switch_activated"]
    c.risk.square_off_all.assert_called_once()
    assert c.risk.square_off_all.call_args.kwargs["ltp_lookup"] == {LABEL: 1067.55}


@pytest.mark.parametrize("problem", [
    "missing", "avg_price", "stale", "future", "invalid", "wrong_token", "partial",
])
def test_unknown_floating_pnl_is_not_a_peak_or_drawdown(loss_case, problem):
    c = loss_case
    c.risk.daily_peak_total_pnl = 2700.0
    c.risk.last_total_pnl = c.risk.last_unrealized_pnl = 2600.0
    if problem == "avg_price":
        c.risk.open_positions[LABEL]["avg_price"] = 967.55
    if problem == "partial":
        c.risk.open_positions["OTHER"] = dict(
            side="BUY", qty=1, lot_size=1, entry_price=100, symbol="OTHER",
        )
        c.bus.record_tick("OTHER", 5000, c.now)
    if problem == "wrong_token":
        c.risk.open_positions[LABEL]["symboltoken"] = "456"
    if problem in {"stale", "future", "invalid", "wrong_token"}:
        age = {"stale": 121, "future": -1}.get(problem, 0)
        c.bus.record_tick(LABEL, 0 if problem == "invalid" else 1, c.now - timedelta(seconds=age))
    result = c.risk.evaluate_account_loss(now=c.now, force=True)
    assert result["unrealized_pnl"] is result["daily_total_pnl"] is result["total_drawdown"] is None
    assert result["daily_peak_total_pnl"] == 2700
    assert not result["kill_switch_activated"]
    c.risk.square_off_all.assert_not_called()
    snapshot = c.guard.get_snapshot(tenant_id="test", broker_account_id="test")
    assert snapshot.unrealized_pnl is snapshot.daily_total_pnl is None
    assert c.risk.evaluate_account_loss(now=c.now)["daily_total_pnl"] is None
    assert _guard_decision(c, OrderPurpose.ENTRY) == (False, "missing_pnl_fail_closed")
    assert _guard_decision(c, OrderPurpose.EXIT)[0]
    c.bus.record_tick(LABEL, 967.55, c.now)
    if problem == "wrong_token":
        assert c.risk.evaluate_account_loss(now=c.now, force=True)["daily_total_pnl"] is None
        c.risk.open_positions[LABEL]["symboltoken"] = META["token"]
    c.bus.record_tick("OTHER", 100, c.now)
    recovered = c.risk.evaluate_account_loss(now=c.now, force=True)
    assert recovered["unrealized_pnl"] == 0
    assert recovered["total_drawdown"] == 2700
    assert recovered["kill_switch_activated"]
    c.risk.square_off_all.assert_called_once()


def test_feed_gap_with_restart_needs_exact_held_quote_before_drawdown_exit(loss_case):
    """Reproduce the sequence of the Dec 23 outage with controlled prices."""
    c = loss_case
    c.bus.record_tick(LABEL, 867.55, c.now)
    initial = c.risk.evaluate_account_loss(now=c.now, force=True)
    assert initial["daily_peak_total_pnl"] == pytest.approx(3000)
    for elapsed in (151, 181, 322):
        now = c.now + timedelta(seconds=elapsed)
        if elapsed == 181:
            c.risk._persist_state(force=True)
            c.risk = c.restart()
        if elapsed == 322:
            c.bus.set_instrument_meta({LABEL: {"symbol": "OTHERCE", "token": "456"}, "HELD": META})
            c.bus.record_tick(LABEL, 1100, now)
        result = c.risk.evaluate_account_loss(now=now, force=True)
        assert result["daily_total_pnl"] is result["total_drawdown"] is None
        assert result["daily_peak_total_pnl"] == pytest.approx(3000)
        assert _guard_decision(c, OrderPurpose.ENTRY) == (False, "missing_pnl_fail_closed")
        assert _guard_decision(c, OrderPurpose.EXIT)[0]
        c.risk.square_off_all.assert_not_called()

    now = c.now + timedelta(seconds=323)
    c.bus.record_tick("HELD", 967.55, now)
    restored = c.risk.evaluate_account_loss(now=now, force=True)
    assert restored["total_drawdown"] == pytest.approx(3000)
    assert restored["kill_switch_activated"]
    c.risk.evaluate_account_loss(now=now + timedelta(seconds=1), force=True)
    c.risk.square_off_all.assert_called_once()
    assert c.risk.square_off_all.call_args.kwargs["ltp_lookup"] == {LABEL: 967.55}


def test_unknown_mark_preserves_realized_loss_protection(loss_case):
    c = loss_case
    c.risk.daily_realized_pnl = -5000
    result = c.risk.evaluate_account_loss(now=c.now, force=True)
    assert result["kill_switch_activated"]
    assert result["daily_total_pnl"] is None
    assert c.risk._propagate_kill_switch_to_durable_manager.call_args.kwargs["reasons"] == [
        "realized_loss", "realized_drawdown",
    ]
    c.risk.square_off_all.assert_called_once()


def test_restored_open_positions_require_fresh_evidence_before_entry(loss_case):
    c = loss_case
    c.risk._persist_state()
    c.risk = c.restart()
    assert not _guard_decision(c, OrderPurpose.ENTRY)[0]
    assert _guard_decision(c, OrderPurpose.EXIT)[0]
    c.bus.record_tick(LABEL, 967.55, c.now)
    assert c.risk.evaluate_account_loss(now=c.now, force=True)["daily_total_pnl"] == 0
    assert _guard_decision(c, OrderPurpose.ENTRY) == (True, "risk_ok")


def test_missing_mark_blocks_direct_entry_before_submission(loss_case):
    c = loss_case
    result = c.risk.place_order(
        label="OTHER", side="BUY", qty=1, price=1, trade_mode=c.mode,
    )
    assert not result.allowed
    assert result.reason == "missing_pnl_fail_closed"
    c.risk._submit_order.assert_not_called()


def test_explicit_missing_mark_blocks_entries_even_with_a_cached_total(loss_case):
    c = loss_case
    c.settings.risk_fail_open_on_missing_pnl = True
    c.settings.risk_fail_closed_on_missing_pnl = False
    c.risk.evaluate_account_loss(now=c.now, force=True)
    assert _guard_decision(c, OrderPurpose.ENTRY) == (False, "missing_pnl_fail_closed")
    assert _guard_decision(c, OrderPurpose.EXIT)[0]


def test_realized_only_guard_does_not_depend_on_floating_marks(loss_case):
    c = loss_case
    c.settings.risk_include_unrealized_in_daily_loss = False
    c.risk._include_unrealized_in_kill_switch = False
    c.risk.evaluate_account_loss(now=c.now, force=True)
    assert _guard_decision(c, OrderPurpose.ENTRY) == (True, "risk_ok")
    c.risk.daily_realized_pnl = -5000
    assert c.risk.evaluate_account_loss(now=c.now, force=True)["kill_switch_activated"]
    assert _guard_decision(c, OrderPurpose.ENTRY) == (False, "kill_switch_active")


@pytest.mark.parametrize("floating", [False, True])
@pytest.mark.parametrize("peak", [0, 1000])
@pytest.mark.parametrize("loss", [2499.99, 2500])
def test_drawdown_boundaries(loss_case, floating, peak, loss):
    c = loss_case
    c.risk.daily_peak_total_pnl = peak
    if floating:
        c.risk.open_positions[LABEL].update(side="BUY", lot_size=1, entry_price=3000)
        c.bus.record_tick(LABEL, 3000 + peak - loss, c.now)
    else:
        c.risk.open_positions.clear()
        c.risk.daily_peak_equity = peak
        c.risk.daily_realized_pnl = peak - loss
    result = c.risk.evaluate_account_loss(now=c.now, force=True)
    assert result["total_drawdown"] == pytest.approx(loss)
    assert result["kill_switch_activated"] is (loss >= 2500)


@pytest.mark.parametrize("floating", [False, True])
@pytest.mark.parametrize("limit", [5000, 10000])
@pytest.mark.parametrize("offset", [-0.01, 0])
def test_daily_loss_boundaries(loss_case, floating, limit, offset):
    c = loss_case
    loss = limit + offset
    c.risk.max_daily_loss = c.settings.risk_max_daily_loss = limit
    c.risk.max_intraday_drawdown = 0
    if floating:
        c.risk.open_positions[LABEL].update(side="BUY", lot_size=1, entry_price=12000)
        c.bus.record_tick(LABEL, 12000 - loss, c.now)
    else:
        c.risk.open_positions.clear()
        c.risk.daily_realized_pnl = -loss
    result = c.risk.evaluate_account_loss(now=c.now, force=True)
    assert result["daily_total_pnl"] == pytest.approx(-loss)
    assert result["kill_switch_activated"] is (loss >= limit)
    assert _guard_decision(c, OrderPurpose.ENTRY) == (
        (False, "kill_switch_active") if loss >= limit else (True, "risk_ok")
    )


@pytest.mark.parametrize("entry, mark, limit", [(100.03, 350.03, 2500), (100.08, 1100.08, 10000)])
def test_float_noise_cannot_hide_exact_loss_or_drawdown(loss_case, entry, mark, limit):
    c = loss_case
    c.risk.max_daily_loss = c.settings.risk_max_daily_loss = 10000
    c.risk.max_intraday_drawdown = 2500 if limit == 2500 else 0
    c.risk.open_positions[LABEL].update(lot_size=10, entry_price=entry)
    c.bus.record_tick(LABEL, mark, c.now)
    result = c.risk.evaluate_account_loss(now=c.now, force=True)
    assert result["daily_total_pnl"] == pytest.approx(-limit)
    assert result["kill_switch_activated"]
    c.risk.square_off_all.assert_called_once()
    if limit == 10000:
        pnl = Mock()
        pnl.get_current_realized_pnl.return_value = 0
        pnl.get_current_total_pnl.return_value = (entry - mark) * 10
        engine = RiskEngine(pnl_engine=pnl, account_loss_guard_store=AccountLossGuard())
        allowed, reason = engine.check_order_allowed("test", "test", "ema20", OrderRequest(
            symbol=SYMBOL, quantity=30, side=OrderSide.SELL, purpose=OrderPurpose.ENTRY,
            order_type=OrderType.MARKET, product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY,
        ))
        assert not allowed and reason.startswith("max_daily_loss_reached")


def test_exact_decimal_giveback_floor_is_not_a_breach(loss_case):
    account = ProfitLockManager()
    position = PositionTrailingLockManager()
    params = {"tenant_id": "test", "broker_account_id": "test", "giveback_pct": 0.1,
              "exit_cooldown_seconds": 60}
    for realized, floating, breach in [(12000.70, 600.20, False), (10800.63, 540.18, False),
                                       (10800.62, 540.17, True)]:
        guard = account.evaluate(**params, total_pnl=realized, target=10000, signal_valid=True, require_signal=True)
        pos = position.evaluate(**params, symbol=SYMBOL, current_unrealized_pnl=floating, floor_inr=500)
        assert guard.exit_required is pos.exit_required is breach


@pytest.mark.parametrize("age", [121, -60])
def test_trailing_ignores_unusable_marks_and_recovers(loss_case, age, monkeypatch):
    c = loss_case
    monkeypatch.setattr("app.hub.exit_engines.dashboard_bus", c.bus)
    pos = Position(SYMBOL, -30, 967.55, ProductType.INTRADAY)
    c.bus.record_tick(LABEL, 1, c.now - timedelta(seconds=age))
    assert PositionTrailingLockEngine._compute_unrealized_pnl(pos, SYMBOL) is None
    c.bus.record_tick(LABEL, 897.80, c.now)
    assert PositionTrailingLockEngine._compute_unrealized_pnl(pos, SYMBOL) == pytest.approx(2092.50)


@pytest.mark.parametrize("symbol,token", [("OTHERCE", "123"), (SYMBOL, "456")])
def test_trailing_rejects_contradictory_tick_identity(quotes, monkeypatch, symbol, token):
    monkeypatch.setattr("app.hub.exit_engines.dashboard_bus", quotes)
    assert not PositionTrailingLockEngine._position_matches_tick(
        {"symbol": SYMBOL, "symbol_token": "123"}, tick_label=LABEL,
        tick_symbol=symbol, tick_token=token,
    )


@pytest.mark.parametrize("target", [1000, 10000])
def test_profit_lock_and_position_trailing_boundaries(loss_case, target):
    # Evaluate the two production rules independently. Do not send exit orders.
    c = loss_case
    profit = ProfitLockManager()
    trailing = PositionTrailingLockManager()
    params = dict(
        tenant_id="test", broker_account_id="test",
        giveback_pct=0.10, exit_cooldown_seconds=0,
    )
    floor = 500 if target == 10000 else 1000
    for factor, offset, armed, exit_required in [
        (1, -0.01, False, False), (1, 0, True, False), (1.20, 0, True, False),
        (1.08, 0, True, False), (1.08, -0.01, True, True),
    ]:
        value = round(floor * factor + offset, 2)
        c.risk.open_positions[LABEL].update(side="BUY", lot_size=1, entry_price=100)
        c.bus.record_tick(LABEL, 100 + value, c.now)
        risk = c.risk.evaluate_account_loss(now=c.now, force=True)
        assert not risk["kill_switch_activated"]
        lock = profit.evaluate(
            **params, total_pnl=round(target * factor + offset, 2), target=target,
            require_signal=True, signal_valid=True,
        )
        position = trailing.evaluate(
            **params, symbol=SYMBOL, current_unrealized_pnl=risk["unrealized_pnl"], floor_inr=floor,
        )
        assert lock.lock_active is position.armed is armed
        assert lock.exit_required is position.exit_required is exit_required
    assert (lock.peak_total_pnl, lock.lock_floor) == (target * 1.2, target * 1.08)
    assert (position.peak_unrealized_pnl, position.lock_floor) == (floor * 1.2, floor * 1.08)
    assert lock.exit_reason == "giveback_breach"
    assert position.exit_reason == "position_giveback_breach"


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), -float("inf"), OSError("offline")])
def test_missing_or_unreadable_evidence_does_not_spend_an_exit(loss_case, monkeypatch, bad):
    c = loss_case
    settings = SimpleNamespace(
        enable_profit_checks=True, profit_enable_daily_target=True, profit_daily_target=10000,
        profit_lock_enabled=True, profit_block_new_orders_on_target=True,
    )
    monkeypatch.setattr("app.risk.profit_engine.get_settings", lambda: settings)
    monkeypatch.setattr("app.risk.profit_engine.get_runtime_settings", lambda **kw: settings)
    scope = {"tenant_id": "test", "broker_account_id": "test"}
    params = {**scope, "giveback_pct": 0.10, "exit_cooldown_seconds": 60}
    account = ProfitLockManager()
    trailing = PositionTrailingLockManager()

    def lock(value):
        return account.evaluate(**params, target=10000, total_pnl=value, signal_valid=True, require_signal=True)

    def position(value):
        return trailing.evaluate(**params, symbol=SYMBOL, current_unrealized_pnl=value, floor_inr=500)

    assert lock(12000).lock_floor == 10800
    assert position(600).lock_floor == 540
    pnl = Mock()
    if isinstance(bad, Exception):
        pnl.get_current_realized_pnl.side_effect = bad
    else:
        pnl.get_current_realized_pnl.return_value = pnl.get_current_total_pnl.return_value = bad
        with pytest.raises(ValueError):
            lock(bad)
        with pytest.raises(ValueError):
            position(bad)
    guard = ProfitEngine(pnl, profit_lock_manager=account)
    result = guard.check_order_allowed(**scope, strategy_id="ema20")
    assert not result.allowed and result.reason == "profit_pnl_unavailable"
    c.guard.update_snapshot(**scope, realized_pnl=0, daily_realized_pnl=0, max_daily_loss=10000,
                            kill_switch_activated=False, source="prior_flat")
    risk = RiskEngine(pnl_engine=pnl, account_loss_guard_store=c.guard)
    for purpose, expected in [(OrderPurpose.ENTRY, (False, "missing_pnl_fail_closed")),
                              (OrderPurpose.ADJUST, (False, "missing_pnl_fail_closed")),
                              (OrderPurpose.EXIT, (True, "missing_pnl_fail_closed_exit_allowed"))]:
        order = OrderRequest(symbol=SYMBOL, quantity=30, side=OrderSide.BUY, purpose=purpose,
                             order_type=OrderType.MARKET, product_type=ProductType.INTRADAY,
                             time_in_force=TimeInForce.DAY)
        assert risk.check_order_allowed(**scope, strategy_id="ema20", order=order) == expected
    assert lock(10799.99).exit_required and position(539.99).exit_required


@pytest.mark.asyncio
async def test_failed_profit_lock_blocks_entry_without_skipping_other_accounts(loss_case, monkeypatch):
    c = loss_case
    settings = SimpleNamespace(
        enable_profit_checks=True, profit_enable_daily_target=True, profit_daily_target=10000,
        profit_lock_enabled=True, profit_block_new_orders_on_target=True, profit_simple_enabled=True,
        profit_sweep_enabled=True, profit_sweep_strategy="SIMPLE", default_time_zone="Asia/Kolkata",
    )
    monkeypatch.setattr("app.risk.profit_engine.get_settings", lambda: settings)
    monkeypatch.setattr("app.risk.profit_engine.get_runtime_settings", lambda **kw: settings)
    backend = Mock()

    def load(tenant, account):
        if account == "blocked":
            raise OSError("store unavailable")

    backend.load_state.side_effect = load
    manager = ProfitLockManager(backend=backend)
    pnl = Mock()
    pnl.get_current_realized_pnl.return_value = 12000
    result = ProfitEngine(pnl, profit_lock_manager=manager).check_order_allowed(
        tenant_id="test", broker_account_id="blocked", strategy_id="ema20",
    )
    assert not result.allowed and result.reason == "profit_lock_unavailable"
    backend.save_state.assert_not_called()
    runners = [SimpleNamespace(tenant_id="test", broker_account_id=name, is_running=True, runtime_mode=c.mode)
               for name in ("blocked", "healthy")]
    sweep = ProfitSweepEngine(settings=settings, pnl_engine=pnl, state_store=StateStore(),
                              order_router=Mock(), sweep_engine=None, sweep_state_manager=Mock(),
                              profit_lock_manager=manager)
    attempt = AsyncMock(return_value=(False, "test hold"))
    monkeypatch.setattr(sweep, "_try_execute_sweep", attempt)
    await sweep.maybe_sweep_simple(runners)
    attempt.assert_not_awaited()
    pnl.get_current_realized_pnl.return_value = 10799.99
    await sweep.maybe_sweep_simple(runners)
    attempt.assert_awaited_once()
    assert attempt.await_args.kwargs["broker_account_id"] == "healthy"
    assert all(call.args[0].broker_account_id == "healthy" for call in backend.save_state.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("deployed", [False, True], ids=["synthetic", "december-limits"])
@pytest.mark.parametrize("first", ["trailing", "loss", "profit", "eod", "ema20"])
async def test_competing_protections_submit_one_cover_per_holding(loss_case, monkeypatch, first, deployed):
    """Vary scheduler order. The first accepted exit stays pending during all other checks."""
    c = loss_case
    peak, reversal = (12000.0, 10799.99) if deployed else (1200.0, 1050.0)
    if deployed:
        c.risk.max_daily_loss = c.settings.risk_max_daily_loss = 10000
    for module in ("hub.exit_engines", "orders.position_ownership", "orders.router"):
        monkeypatch.setattr("app." + module + ".dashboard_bus", c.bus, raising=False)
    c.bus.set_instrument_meta({LABEL: {
        **META, "label": LABEL, "exchange": "NFO", "underlying": "BANKNIFTY",
        "expiry": "2026-12-29", "kind": "ATM_CE", "strike": 63500,
    }})
    settings = SimpleNamespace(
        default_time_zone="Asia/Kolkata", position_ownership_enabled=True,
        position_ownership_allow_system_exit=True, order_router_enforce_idempotency=True,
        profit_sweep_enabled=True, profit_sweep_strategy="SIMPLE", profit_simple_enabled=True,
        enable_risk_checks=True, enable_capital_checks=True, enable_profit_checks=True,
        profit_enable_daily_target=True, profit_block_new_orders_on_target=True,
        profit_daily_target=10000 if deployed else 1000, profit_lock_enabled=True, profit_lock_giveback_pct=0.10,
        profit_lock_require_signal=deployed, profit_lock_exit_cooldown_seconds=30,
        position_trailing_lock_enabled=True, position_trailing_lock_tick_enabled=True,
        position_trailing_lock_floor_inr=500, position_trailing_lock_giveback_pct=0.10,
        position_trailing_lock_exit_cooldown_seconds=0,
        enable_eod_exit=True, eod_exit_time="15:20", eod_cancel_open_orders_enabled=False,
    )
    monkeypatch.setattr("app.orders.router.get_settings", lambda: settings)
    monkeypatch.setattr("app.orders.router.get_runtime_settings", lambda **kw: settings)
    monkeypatch.setattr("app.risk.profit_engine.get_settings", lambda: settings)
    monkeypatch.setattr("app.risk.profit_engine.get_runtime_settings", lambda **kw: settings)
    monkeypatch.setattr(OrderRouter, "_record_order_to_bq", Mock())
    monkeypatch.setenv("ORDER_TRADE_CSV_ENABLED", "false")
    runner, store = _runner(c.mode)
    runner._running = True
    runner.place_order = AsyncMock(return_value=OrderResponse(
        "pending-1", "OPEN", "pending", execution_mode=c.mode, virtual=c.mode == "SHADOW",
    ))
    pos = store.get_positions("test")[0]
    pos.execution_mode, pos.virtual = c.mode, c.mode == "SHADOW"
    pos.symbol_token, pos.exchange, pos.lot_size = "123", "NFO", 30
    store.set_positions("test", [pos])
    store.update_positions_status(
        "test", status="OK", last_ok_ts=c.now.isoformat(), last_count=1,
        error_reason=None, blocked_ts=None, retry_after_seconds=None,
    )
    owner = PositionOwnershipStore()
    key, _ = derive_contract_key_from_position(pos)
    assert key is not None
    owner.apply_fill(
        tenant_id="test", broker_account_id="test", contract_key=key,
        strategy_id=ema20.EMA20_STRATEGY_ID, signed_qty=-30,
    )
    realized = Mock(return_value=peak)
    pnl = SimpleNamespace(get_current_realized_pnl=realized, get_current_total_pnl=realized)
    manager = ProfitLockManager()
    profit_guard = ProfitEngine(pnl, state_store=store, profit_lock_manager=manager)
    router = OrderRouter(
        hub=SimpleNamespace(get_runner=lambda _: runner), state_store=store,
        capital_engine=CapitalEngine(), risk_engine=RiskEngine(pnl_engine=pnl, account_loss_guard_store=c.guard),
        profit_engine=profit_guard,
        interceptors=(PositionOwnershipInterceptor(store=owner), CapitalGuardInterceptor(),
                      RiskGuardInterceptor(), ProfitGuardInterceptor()),
        position_ownership_store=owner, submission_outbox=InMemoryOrderSubmissionOutbox(),
    )
    router.submit_order = AsyncMock(wraps=router.submit_order)
    shared = dict(settings=settings, state_store=store, order_router=router)
    trailing = PositionTrailingLockEngine(**shared, manager=PositionTrailingLockManager())
    sweep_state = Mock()
    sweep_state.try_execute_sweep.return_value = (True, None)
    sweep = ProfitSweepEngine(
        **shared, pnl_engine=pnl, sweep_engine=None, sweep_state_manager=sweep_state, profit_lock_manager=manager,
    )
    local_time = {"hour": 15, "minute": 19, "second": 59, "microsecond": 0}
    clock = SimpleNamespace(
        now_local=lambda tz: c.now.astimezone(tz).replace(**local_time),
        now_utc=lambda: c.now,
    )
    eod = EODExitEngine(**shared, clock=clock)
    # Adapt the strategy's synchronous bridge to this test's local router.
    loop = asyncio.get_running_loop()

    def submit_strategy_exit(*, strategy_id, order_req, **_):
        submission = router.submit_order(
            tenant_id="test", broker_account_id="test", strategy_id=strategy_id,
            order_req=order_req,
        )
        return asyncio.run_coroutine_threadsafe(submission, loop).result(timeout=5)[1]

    monkeypatch.setattr(ema20, "place_order_via_bridge", submit_strategy_exit)
    monkeypatch.setattr(ema20, "_get_hub_runtime", lambda: SimpleNamespace(
        state_store=store, routing_table=SimpleNamespace(get_routes_for_strategy=lambda _: [runner]),
    ))
    c.risk.open_positions[LABEL].update(
        strategy_name="ema20_strategy", underlying="BANKNIFTY", exchange="NFO",
        entry_ts=c.now.isoformat(),
    )
    strategy = ema20.Ema20Strategy(
        {LABEL: META}, env_prefix="BANKNIFTY_", underlying_label="BANKNIFTY_IDX",
        sl_pct=0.005, tp_pct=0.2, trail_trigger_pct=0.2, square_off_time="15:29",
    )
    strategy.risk_manager = c.risk
    monkeypatch.setattr(strategy, "_now_ist", lambda: clock.now_local(ema20.IST))
    await asyncio.to_thread(strategy.on_tick, LABEL, 897.80)
    assert strategy.position is not None
    c.risk.max_intraday_drawdown = 2500 if deployed else 2000
    c.risk.daily_realized_pnl = peak
    c.bus.record_tick(LABEL, 897.80, c.now)
    assert not c.risk.evaluate_account_loss(now=c.now, force=True)["kill_switch_activated"]
    await sweep.maybe_sweep_simple([runner])
    await trailing.evaluate_tick([runner], tick_label=LABEL, tick_symbol=SYMBOL, price=897.80)
    await eod.maybe_force_exit_all([runner])
    runner.place_order.assert_not_awaited()
    local_time.update(minute=20, second=0)
    realized.return_value = c.risk.daily_realized_pnl = reversal
    c.bus.record_tick(LABEL, 975.70, c.now)
    # New exposure is blocked, but an entry decision cannot postpone a protective sweep.
    decision = profit_guard.check_order_allowed(
        tenant_id="test", broker_account_id="test", strategy_id=ema20.EMA20_STRATEGY_ID,
    )
    assert not decision.allowed and "profit" in decision.reason

    async def loss():
        result = c.risk.evaluate_account_loss(now=c.now, force=True)
        assert result["kill_switch_activated"] and result["total_drawdown"] == pytest.approx(2337 + peak - reversal)
        assert _guard_decision(c, OrderPurpose.ENTRY) == (False, "kill_switch_active")
        # The synchronous broker bridge is intercepted. Route its exit intent
        # through the same ownership gate as the other protective orders.
        intent = c.risk.square_off_all.call_args.kwargs
        plan = build_position_exit_plan(pos, tag=intent["tag"], exit_reason=intent["reason"])
        await router.submit_order(
            tenant_id="test", broker_account_id="test", strategy_id=ema20.EMA20_STRATEGY_ID,
            order_req=plan.order_req,
        )

    actions = {
        "trailing": lambda: trailing.evaluate_tick(
            [runner], tick_label=LABEL, tick_symbol=SYMBOL, price=975.70,
        ),
        "loss": loss, "profit": lambda: sweep.maybe_sweep_simple([runner]),
        "eod": lambda: eod.maybe_force_exit_all([runner]),
        "ema20": lambda: asyncio.to_thread(strategy.on_tick, LABEL, 975.70),
    }
    for name in [first, *(n for n in actions if n != first)]:
        await actions[name]()
        runner.place_order.assert_awaited_once()
    order = runner.place_order.await_args.args[0]
    assert order.tag == {
        "trailing": "position_giveback_breach", "loss": "KILL_SWITCH_EXIT",
        "profit": "PROFIT_LOCK_EXIT", "eod": "EOD_EXIT", "ema20": "EMA20_EXIT_SL",
    }[first]
    assert (order.symbol, order.side, order.quantity) == (SYMBOL, OrderSide.BUY, 30)
    assert order.origin_execution_mode == c.mode
    attempted = {call.kwargs["order_req"].tag for call in router.submit_order.await_args_list}
    assert {"EOD_EXIT", "PROFIT_LOCK_EXIT", "KILL_SWITCH_EXIT", "EMA20_EXIT_SL"} <= attempted
    c.risk.square_off_all.assert_called_once()
    assert sweep_state.record_sweep_execution.call_count == int(first == "profit")


def test_mapped_position_reversal_reaches_account_and_drawdown_guard(
    quotes, monkeypatch, tmp_path, caplog
):
    traces = []
    now = datetime.now(timezone.utc)
    for mode in ("SHADOW", "LIVE"):
        with monkeypatch.context() as patch:
            patch.setattr(quotes, "__dict__", DashboardBus().__dict__)
            traces.append(_reversal(mode, quotes, patch, tmp_path / mode, caplog, now))
    assert_parity(*traces)


def _reversal(mode, quotes, monkeypatch, tmp_path, caplog, now):
    trace = Trace(now)
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setenv("RISK_INCLUDE_UNREALIZED_IN_DAILY_LOSS", "true")
    runner, store = _runner(mode)
    # Isolate persistence and exit side effects, not the account-loss calculation.
    for name in (
        "_publish_account_loss_guard", "_publish_legacy_kill_switch_state_to_hub",
        "_load_hub_authoritative_flat_account_pnl", "_propagate_kill_switch_to_durable_manager",
        "square_off_all",
    ):
        monkeypatch.setattr(RiskManager, name, Mock(return_value=None))
    risk = RiskManager(
        instrument_meta={LABEL: META}, order_client=None,
        max_daily_loss=10000, max_intraday_drawdown=2000,
        kill_switch_square_off_open_positions=True,
        state_path=str(tmp_path / "risk.json"),
    )
    risk.current_trade_mode = mode
    risk.kill_switch_date = now.astimezone(timezone(timedelta(hours=5, minutes=30))).date()
    risk.open_positions[LABEL] = dict(
        side="SELL", qty=1, lot_size=30, entry_price=967.55, symbol=SYMBOL,
    )
    caplog.set_level(logging.INFO, logger="app.hub.account_runner")
    for index, (price, expected, drawdown) in enumerate(
        [(897.80, 2092.50, 0.0), (975.70, -244.50, 2337.0)]
    ):
        # Move the same contract to a different stream label after the first tick.
        label = LABEL if not index else "BANKNIFTY_OTM_CE_63500"
        quotes.set_instrument_meta({label: META})
        quotes.record_tick(label, price, now)
        runner._sync_pnl_from_positions(store.get_positions("test"))
        assert runner._pnl_engine.get_current_total_pnl(
            tenant_id="test", broker_account_id="test"
        ) == pytest.approx(expected)
        caplog.clear()
        runner._maybe_emit_shadow_heartbeat(1000 + 600 * index)
        if mode == "SHADOW":
            assert f"unrealized_pnl={expected:.2f}" in caplog.text
        else:
            assert "SHADOW_HEARTBEAT" not in caplog.text
        result = risk.evaluate_account_loss(now=now, source="test", force=True)
        trace.record(now, "valuation", contract=SYMBOL, price_paise=paise(price),
                     unrealized_paise=paise(result["unrealized_pnl"]),
                     peak_paise=paise(result["daily_peak_total_pnl"]),
                     drawdown_paise=paise(result["total_drawdown"]),
                     kill_active=result["kill_switch_activated"])
        assert result["unrealized_pnl"] == pytest.approx(expected)
        assert result["total_drawdown"] == pytest.approx(drawdown)
        assert result["kill_switch_activated"] is bool(index)
    risk.square_off_all.assert_called_once()
    assert risk._propagate_kill_switch_to_durable_manager.call_args.kwargs["reasons"] == [
        "floating_drawdown"
    ]
    return trace


@pytest.mark.parametrize("mode", ["SHADOW", "LIVE"])
@pytest.mark.parametrize("price,age", [(None, 0), (900, 121), (900, -60), (0, 0), (float("nan"), 0)])
def test_bad_quote_is_unavailable_until_genuine_zero_mark(
    mode, price, age, quotes, monkeypatch, caplog
):
    monkeypatch.setenv("TRADE_MODE", mode)
    runner, store = _runner(mode)
    now = datetime.now(timezone.utc)
    if price is not None:
        quotes.record_tick(LABEL, price, now - timedelta(seconds=age))
    caplog.set_level(logging.INFO, logger="app.hub.account_runner")
    runner._sync_pnl_from_positions(store.get_positions("test"))
    assert runner._pnl_engine.get_current_total_pnl(
        tenant_id="test", broker_account_id="test"
    ) is None
    runner._maybe_emit_shadow_heartbeat(1000)
    if mode == "SHADOW":
        assert "unrealized_pnl=unavailable" in caplog.text
        assert "unavailable_marks=1" in caplog.text
    caplog.clear()
    quotes.record_tick(LABEL, 967.55, now)
    runner._sync_pnl_from_positions(store.get_positions("test"))
    assert runner._pnl_engine.get_current_total_pnl(
        tenant_id="test", broker_account_id="test"
    ) == 0.0
    runner._maybe_emit_shadow_heartbeat(1600)
    if mode == "SHADOW":
        assert "unrealized_pnl=0.00" in caplog.text
        assert "unavailable_marks=0" in caplog.text


def test_one_missing_quote_invalidates_total_but_flat_recovers(quotes, caplog):
    runner, store = _runner("SHADOW")
    positions = store.get_positions("test") + [
        Position("OTHER_CE", 10, 100, ProductType.INTRADAY)
    ]
    store.set_positions("test", positions)
    quotes.record_tick(LABEL, 975.70, datetime.now(timezone.utc))
    caplog.set_level(logging.INFO, logger="app.hub.account_runner")
    runner._sync_pnl_from_positions(positions)
    runner._maybe_emit_shadow_heartbeat(1000)
    assert "unavailable_marks=1" in caplog.text
    assert "unrealized_pnl=unavailable" in caplog.text
    assert runner._pnl_engine.get_current_total_pnl("test", "test") is None
    store.set_positions("test", [])
    runner._sync_pnl_from_positions([])
    runner._maybe_emit_shadow_heartbeat(1600)
    assert "positions=0 gross_exposure=0.00 unrealized_pnl=0.00" in caplog.text
    assert runner._pnl_engine.get_current_total_pnl("test", "test") == 0.0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "token,age,limit,expected",
    [
        ("123", 0, None, "FILLED"),
        ("wrong", 0, None, "REJECTED"),
        ("123", 60, None, "REJECTED"),
        ("123", 600, 975.70, "REJECTED"),
        ("123", -600, None, "REJECTED"),
    ],
)
async def test_virtual_fills_require_a_fresh_matching_quote(
    quotes, token, age, limit, expected, monkeypatch, tmp_path
):
    monkeypatch.setenv("TRADE_MODE", "SHADOW")
    monkeypatch.setenv("SHADOW_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_FILL_LATENCY_MS", "0")
    monkeypatch.setenv("SHADOW_MAX_LTP_AGE_SECONDS", "120")
    monkeypatch.setenv("SHADOW_PARTIAL_FILL_PROB", "0")
    monkeypatch.setenv("QUOTE_FRESHNESS_THRESHOLD_OPTIONS_SECONDS", "30")
    client = ShadowBrokerClient(_account())
    quotes.record_tick(LABEL, 975.70, datetime.now(timezone.utc) - timedelta(seconds=age))
    response = await client.place_order(OrderRequest(
        symbol=SYMBOL, symbol_token=token, side=OrderSide.BUY, quantity=30,
        order_type=OrderType.LIMIT if limit else OrderType.MARKET,
        limit_price=limit, product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY,
    ))
    assert response.status == expected
    assert response.virtual
    if expected == "FILLED":
        assert response.details["raw_ltp"] == 975.70
        assert response.details["ltp_source"] == LABEL
    else:
        assert response.filled_quantity == 0
        assert (await client.get_positions()).positions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream_ms,queue_ms,accepted", [(119000, 2000, False), (300, 200, True)])
async def test_websocket_delay_through_valuation_and_exit_consumers(
    loss_case, monkeypatch, tmp_path, upstream_ms, queue_ms, accepted,
):
    import struct

    import requests

    from app.core.signal_metrics import get_labeled_metrics
    from app.runners import multi_instrument_stream as stream
    from app.runners.stream_event_queue import LatestPerKeyDispatcher, StreamEventQueue

    # The SmartAPI package may try to discover the public IP on import.
    monkeypatch.setattr(requests, "get", Mock(side_effect=OSError("offline")))
    from SmartApi.smartWebSocketV2 import SmartWebSocketV2

    c = loss_case
    now = c.now.replace(microsecond=0)
    received = now - timedelta(milliseconds=queue_ms)
    exchange = received - timedelta(milliseconds=upstream_ms)
    wire = struct.pack("<BB25sqqq", 1, 2, b"123", 1, int(exchange.timestamp() * 1000), 89780)
    sdk = SmartWebSocketV2.__new__(SmartWebSocketV2)
    message = sdk._parse_binary_data(wire)
    assert message["exchange_timestamp"] == int(exchange.timestamp() * 1000)
    message["last_traded_timestamp"] = int(received.timestamp() * 1000)
    monkeypatch.setattr(stream, "datetime", SimpleNamespace(
        now=lambda tz: received, fromtimestamp=datetime.fromtimestamp,
    ))
    monotonic = iter([0.0, queue_ms / 1000])
    monkeypatch.setattr(stream, "time", SimpleNamespace(monotonic=lambda: next(monotonic)))
    monkeypatch.setattr(stream, "dashboard_bus", c.bus)
    monkeypatch.setattr("app.hub.exit_engines.dashboard_bus", c.bus)
    metrics = get_labeled_metrics()
    metrics.reset_for_tests()
    queue = StreamEventQueue()
    dispatcher = LatestPerKeyDispatcher(queue, overload_threshold=0)
    delivered = []

    def deliver(payload, *, quote_time):
        assert str(payload["token"]) == META["token"]
        delivered.append(stream._publish_market_tick(
            label=LABEL, meta=META, ltp=payload["last_traded_price"] / 100,
            quote_time=quote_time, now=now, metrics=metrics,
        ))

    stream._queue_market_tick(message, event_queue=queue, tick_dispatcher=dispatcher,
                              metrics=metrics, process_tick=deliver)
    message["last_traded_price"] = 1
    queue.start()
    try:
        queue.submit_and_wait(lambda: None, timeout=5)
    finally:
        queue.close()
    assert delivered == [accepted]
    labels = {"queue": "stream"}
    assert metrics.gauge_value("stream_tick_upstream_lag_ms", labels=labels) == upstream_ms
    assert metrics.gauge_value("stream_tick_processing_lag_ms", labels=labels) == queue_ms
    if not accepted:
        assert metrics.counter_value("stream_quote_rejected_total", labels={"reason": "stale_quote"}) == 1
    expected = pytest.approx(2092.50) if accepted else None
    price, _ = c.bus.get_fresh_contract_price(symbol=SYMBOL, as_of=now)
    assert price == (897.80 if accepted else None)
    runner, store = _runner(c.mode)
    positions = store.get_positions("test")
    runner._sync_pnl_from_positions(positions)
    assert runner._pnl_engine.get_current_total_pnl(tenant_id="test", broker_account_id="test") == expected
    assert c.risk.evaluate_account_loss(now=now, force=True)["unrealized_pnl"] == expected
    assert PositionTrailingLockEngine._compute_unrealized_pnl(positions[0], SYMBOL) == expected
    if c.mode == "SHADOW":
        monkeypatch.setenv("SHADOW_STATE_DIR", str(tmp_path))
        monkeypatch.setenv("SHADOW_FILL_LATENCY_MS", "0")
        monkeypatch.setenv("SHADOW_PARTIAL_FILL_PROB", "0")
        client = ShadowBrokerClient(_account())
        response = await client.place_order(OrderRequest(
            symbol=SYMBOL, symbol_token="123", side=OrderSide.BUY, quantity=30,
            order_type=OrderType.MARKET, product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY,
        ))
        assert response.status == ("FILLED" if accepted else "REJECTED")


def test_invalid_or_older_delivery_cannot_replace_a_verified_mark(quotes, monkeypatch):
    from app.core.signal_metrics import get_labeled_metrics
    from app.runners import multi_instrument_stream as stream

    now = datetime.now(UTC)
    metrics = get_labeled_metrics()
    metrics.reset_for_tests()
    monkeypatch.setattr(stream, "dashboard_bus", quotes)
    quotes.record_tick(LABEL, 100, now)
    for stamp in [None, 0, 1700000000, True, "bad", int(now.timestamp() * 1000) + 60000]:
        stream._queue_market_tick({"exchange_timestamp": stamp}, event_queue=None, tick_dispatcher=None,
                                  metrics=metrics, process_tick=None)
    assert metrics.counter_value("stream_quote_rejected_total", labels={"reason": "invalid_timestamp"}) == 5
    assert metrics.counter_value("stream_quote_rejected_total", labels={"reason": "future_quote"}) == 1
    assert not stream._publish_market_tick(label=LABEL, meta=META, ltp=12,
                                           quote_time=now - timedelta(seconds=2), now=now, metrics=metrics)
    assert quotes.get_fresh_contract_price(symbol=SYMBOL, as_of=now) == (100, LABEL)


@pytest.mark.parametrize("mode", ["LIVE", "SHADOW"])
@pytest.mark.parametrize("second", [(946.0, "fresh"), (None, "future_quote")])
def test_future_mark_rechecked_once_without_accepting_clock_skew(monkeypatch, mode, second):
    runner, store = _runner(mode)
    lookup = Mock(side_effect=[(None, "future_quote"), second])
    monkeypatch.setattr("app.hub.account_runner.dashboard_bus.get_fresh_contract_price", lookup)
    runner._sync_pnl_from_positions(store.get_positions("test"))
    assert lookup.call_count == 2
    assert lookup.call_args_list[1].kwargs["as_of"] >= lookup.call_args_list[0].kwargs["as_of"]
    total = runner._pnl_engine.get_current_total_pnl("test", "test")
    if second[0] is None:
        assert total is None
    else:
        assert total == pytest.approx((967.55 - second[0]) * 30)
