"""Issue #404. No credentials, external databases, market feeds or broker calls."""

from datetime import UTC, datetime, timedelta, timezone
import json
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException

from app.brokers.angel_client import AngelBrokerClient
from app.brokers.base import (
    Balance, OrderPurpose, OrderRequest, OrderResponse, OrderSide, OrderType, Position,
    ProductType, TimeInForce,
)
from app.brokers.shadow_client import ShadowBrokerClient
from app.core.position_flat_registry import PositionFlatRegistry
from app.core.position_state import PositionState
from app.dashboard import admin_routes
from app.dashboard.auth import AdminContext, AdminRole
from app.hub.hub import Hub
from app.hub.mode_checkpoint import ModeEvidenceChanged
from app.hub.exit_engines import ProfitSweepEngine, PositionTrailingLockEngine
from app.hub.mode_transition import account_blocker
from app.orders.order_lifecycle import OrderLifecycleService
from app.orders.order_outbox import InMemoryOrderSubmissionOutbox
from app.orders.position_ownership import PositionOwnershipStore, derive_contract_key
from app.orders.trade_processed_store import InMemoryProcessedTradeStore
from app.pnl.pnl_engine import PnLEngine
from app.pnl.position_trailing_lock import PositionTrailingLockManager
from app.pnl.profit_lock import ProfitLockManager, ProfitLockState
from app.pnl.types import TradeEvent
from app.strategies import ema20_strategy
from app.tenants.models import BrokerAccountModel, SubscriptionModel


SYMBOL = "BANKNIFTY29DEC2663500CE"
LABEL = "BANKNIFTY_ATM_CE_63500"
META = {LABEL: {"symbol": SYMBOL, "token": "123", "lot_size": 30, "exchange": "NFO"}}


@pytest.fixture
def case(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADE_MODE", "LIVE")
    monkeypatch.setenv("SHADOW_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_FILL_LATENCY_MS", "0")
    monkeypatch.setattr("app.orders.order_lifecycle.insert_trade_record", lambda *a, **k: None)
    monkeypatch.setattr("app.data.trade_store_postgres.insert_trade_postgres", lambda *a, **k: None)
    registry = PositionFlatRegistry()
    monkeypatch.setattr("app.core.position_flat_registry.position_flat_registry", registry)
    account = BrokerAccountModel(
        broker_account_id="a", tenant_id="t", broker_type="angel", display_name="test",
        client_code="test", secret_ref="test",
    )
    now = datetime.now(timezone.utc)
    sub = SubscriptionModel(
        subscription_id="sub", broker_account_id="a", tenant_id="t", mode="SHADOW",
        start_at=now - timedelta(hours=1), end_at=now + timedelta(hours=1),
    )
    monkeypatch.setattr("app.hub.hub.get_all_active_tenants", lambda: [SimpleNamespace(tenant_id="t")])
    monkeypatch.setattr("app.hub.hub.get_enabled_broker_accounts", lambda: [account])
    monkeypatch.setattr("app.hub.hub.get_all_subscriptions", lambda: [c.sub])
    shadow = ShadowBrokerClient(account)
    live = AngelBrokerClient(account, None)
    live.login = AsyncMock(side_effect=AssertionError("no login"))
    live.get_balance = AsyncMock(return_value=Balance(available=100000, utilized=0, total=100000))
    live.get_positions = AsyncMock(return_value=[])
    live.place_order = AsyncMock(side_effect=AssertionError("real order"))
    live.cancel_order = AsyncMock(side_effect=AssertionError("real cancel"))

    async def orders():
        live._order_cache_time = time.monotonic()
        return []

    live.get_orders = AsyncMock(side_effect=orders)
    monkeypatch.setattr("app.hub.hub.create_broker_client",
                        lambda account, runtime_mode: live if runtime_mode == "LIVE" else shadow)
    ownership = PositionOwnershipStore()
    hub = Hub(position_ownership_store=ownership)
    monkeypatch.setattr(hub, "_control_plane_ready", AsyncMock(return_value=True))
    svc = OrderLifecycleService(
        state_store=hub.state_store, pnl_engine=PnLEngine(),
        processed_store=InMemoryProcessedTradeStore(),
    )
    c = SimpleNamespace(
        hub=hub, state_store=hub.state_store, sub=sub, live=live, shadow=shadow,
        order_lifecycle=svc, position_ownership_store=ownership, registry=registry,
        order_submission_outbox=InMemoryOrderSubmissionOutbox(),
        position_trailing_lock_engine=PositionTrailingLockEngine(
            settings=SimpleNamespace(), state_store=hub.state_store,
            order_router=Mock(), manager=PositionTrailingLockManager(),
        ),
    )
    hub.set_mode_check(lambda runner, **kw: account_blocker(c, runner, **kw))
    monkeypatch.setattr(admin_routes, "get_hub_runtime", lambda: c)
    monkeypatch.setattr(admin_routes, "check_rate_limit", lambda *a: None)
    monkeypatch.setattr(admin_routes, "emit_audit_event", Mock())
    conn = MagicMock()
    c.conn = conn.__enter__.return_value
    c.cursor = c.conn.cursor.return_value.__enter__.return_value
    c.cursor.rowcount = 1
    def connect_test_database(*args, autocommit):
        assert autocommit is False
        return conn
    monkeypatch.setattr("app.data.postgres.connect_with_retry", connect_test_database)
    monkeypatch.setattr("app.data.postgres.get_control_plane_dsn", lambda: "test")
    yield c
    live.login.assert_not_awaited()
    live.place_order.assert_not_awaited()
    live.cancel_order.assert_not_awaited()


async def poll(c):
    runner = c.hub.get_runner("a")
    runner._running = True
    await runner.refresh_state(force=True)
    return runner


def test_checkpoint_backend_selection_requires_durable_live_storage(monkeypatch):
    from app.hub.mode_checkpoint import PostgresModeCheckpoints, build_mode_checkpoints

    config = SimpleNamespace(control_plane_backend="firestore")
    with pytest.raises(RuntimeError, match="LIVE execution mode recovery requires PostgreSQL"):
        build_mode_checkpoints(config, "LIVE")
    assert build_mode_checkpoints(config, "SHADOW") is None
    config.control_plane_backend = "postgres"
    monkeypatch.setattr("app.hub.mode_checkpoint.get_control_plane_dsn", lambda _: "test")
    for mode in ("LIVE", "SHADOW"):
        assert isinstance(build_mode_checkpoints(config, mode), PostgresModeCheckpoints)
    assert build_mode_checkpoints(config, "PAPER") is None


@pytest.mark.asyncio
async def test_checkpoint_outage_cannot_release_or_create_a_live_runner(case, monkeypatch):
    from app.hub.mode_checkpoint import ModeCheckpoint

    c = case
    c.sub = c.sub.model_copy(update={"mode": "LIVE"})
    storage = Mock()
    c.hub._mode_checkpoints = storage
    storage.restore.side_effect = RuntimeError("read unavailable")
    factory = Mock(return_value=c.live)
    monkeypatch.setattr("app.hub.hub.create_broker_client", factory)
    await c.hub.initialize()
    factory.assert_not_called()
    assert c.hub.mode_transition_blocks == {"a": "mode_checkpoint_unavailable"}
    storage.restore.side_effect = None
    storage.restore.return_value = ModeCheckpoint("t", "a", "LIVE", "VERIFYING", 1)
    await c.hub._reconcile_runners_once()
    runner = await poll(c)
    storage.advance.side_effect = RuntimeError("write unavailable")
    await c.hub._reconcile_runners_once()
    assert runner.mode_transition_reason == "mode_checkpoint_unavailable"
    assert (await runner.place_order(request())).status == "REJECTED"
    storage.advance.side_effect = None
    storage.advance.return_value = ModeCheckpoint("t", "a", "LIVE", "ACTIVE", 2)
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert not runner.mode_transition_reason and not c.hub.mode_transition_blocks


async def change(c, source="SHADOW"):
    c.sub = c.sub.model_copy(update={"mode": source})
    await c.hub._reconcile_runners_once()
    runner = await poll(c)
    c.sub = c.sub.model_copy(update={"mode": "LIVE" if source == "SHADOW" else "SHADOW"})
    await c.hub._reconcile_runners_once()
    assert runner.mode_transition_reason
    assert c.hub.get_runner("a") is runner
    return runner


async def arrive(c):
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is None, c.hub.mode_transition_blocks
    await c.hub._reconcile_runners_once()
    runner = c.hub.get_runner("a")
    assert runner.runtime_mode == c.sub.mode
    assert runner.mode_transition_reason
    return runner


def request():
    return OrderRequest(
        symbol=SYMBOL, quantity=30, side=OrderSide.SELL, order_type=OrderType.MARKET,
        product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY,
        purpose=OrderPurpose.ENTRY, position_label=LABEL, exchange="NFO",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["SHADOW", "LIVE"])
async def test_change_requires_new_polls_on_both_sides(case, source):
    c = case
    old = await change(c, source)
    assert (await old.place_order(request())).message == "mode_transition_pending"
    new = await arrive(c)
    assert (await old.place_order(request())).message == "inactive_account_runner"
    new._running = True
    await c.hub._reconcile_runners_once()
    assert (await new.place_order(request())).message == "mode_transition_pending"
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert not c.hub.mode_transition_blocks and not new.mode_transition_reason
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is new


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "order", "late_fill", "unknown_positions", "missing_orders", "cached_orders", "old_orders",
    "future_positions", "ownership", "outbox", "lifecycle", "storage", "peak", "pending_exit",
])
async def test_unsettled_live_source_retains_runner_and_blocks_entries(case, monkeypatch, fault):
    c = case
    old = await change(c, "LIVE")
    if fault == "order":
        async def active():
            c.live._order_cache_time = time.monotonic()
            return [SimpleNamespace(status="OPEN", order_id="pending")]
        c.live.get_orders.side_effect = active
    elif fault == "late_fill":
        c.live.get_positions.return_value = [Position(SYMBOL, -30, 950, ProductType.INTRADAY)]
    elif fault == "unknown_positions":
        c.live.get_positions.return_value = None
    elif fault == "missing_orders":
        c.live.get_orders.side_effect = OSError("offline")
    elif fault == "cached_orders":
        c.live.get_orders.side_effect = None
        c.live.get_orders.return_value = []
    elif fault == "ownership":
        key, _ = derive_contract_key(request())
        assert c.position_ownership_store.try_acquire(
            tenant_id="t", broker_account_id="a", strategy_id="ema20_strategy", contract_key=key,
            is_exit_order=False, unknown_mode="block_entries",
        ).allowed
    elif fault == "outbox":
        c.order_submission_outbox.reserve_submission(
            tenant_id="t", broker_account_id="a", strategy_id="ema20_strategy", submission_key="pending",
            hub_order_id="hub", order_req=request(), contract_key=None, ownership_strategy_id=None,
            created_at=datetime.now(timezone.utc),
        )
        assert c.order_submission_outbox.has_active_submissions("a")
        assert not c.order_submission_outbox.has_active_submissions("other")
    elif fault == "lifecycle":
        c.order_lifecycle.register_submission(
            tenant_id="t", broker_account_id="a", strategy_id="ema20_strategy", hub_order_id="pending",
            order_req=request(), response=OrderResponse("order", "OPEN", "pending"),
        )
    elif fault == "storage":
        monkeypatch.setattr(c.order_submission_outbox, "has_active_submissions", Mock(side_effect=OSError))
    elif fault == "peak":
        c.position_trailing_lock_engine.manager.evaluate(
            tenant_id="t", broker_account_id="a", symbol=SYMBOL, current_unrealized_pnl=1200,
            floor_inr=500, giveback_pct=0.1, exit_cooldown_seconds=0,
        )
    elif fault == "pending_exit":
        c.position_trailing_lock_engine._set_inflight_marker(
            tenant_id="t", broker_account_id="a", symbol=SYMBOL, broker_order_id="pending",
        )
    await poll(c)
    if fault == "old_orders":
        c.state_store.update_orders_ok_ts("a", last_ok_ts="2000-01-01T00:00:00+00:00")
    if fault == "future_positions":
        c.state_store.update_positions_status(
            "a", status="OK", last_ok_ts="2099-01-01T00:00:00+00:00", last_count=0,
            blocked_ts=None, retry_after_seconds=None, error_reason=None,
        )
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is old and old.is_running
    assert old.mode_transition_reason and (await old.place_order(request())).status == "REJECTED"
    if fault == "late_fill":
        assert c.state_store.get_positions("a")[0].quantity == -30
        protect = request()
        protect.purpose, protect.side = OrderPurpose.EXIT, OrderSide.BUY
        old._execution_port.place = AsyncMock(return_value=OrderResponse("cover", "OPEN", "ok"))
        assert (await old.place_order(protect)).status == "OPEN"


@pytest.mark.asyncio
async def test_hub_detects_wrong_adapter_on_refresh(case):
    c = case
    c.sub = c.sub.model_copy(update={"mode": "LIVE"})
    await c.hub._reconcile_runners_once()
    live = await poll(c)
    live._execution_port.broker_client = c.shadow
    await c.hub._reconcile_runners_once()
    assert c.hub.mode_transition_blocks == {"a": "execution_adapter_conflict"}
    assert (await live.place_order(request())).status == "REJECTED"


def clear(c, prior, *, force=False):
    return admin_routes.clear_position_record(
        SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1")),
        admin_routes.ClearPositionRecordRequest(
            scope_key=prior.ownership_key, reason="verified test flat", force=force,
        ),
        AdminContext(caller="test", role=AdminRole.OPERATOR),
    )


@pytest.mark.parametrize("mode", ["SHADOW", "LIVE"])
def test_contradictory_ack_and_late_fill_cannot_change_pnl_or_claim_order(case, monkeypatch, mode):
    monkeypatch.setenv("TRADE_MODE", mode)
    other = "SHADOW" if mode == "LIVE" else "LIVE"
    order = request()
    order.origin_execution_mode = mode
    scope = dict(tenant_id="t", broker_account_id="a", strategy_id="ema20_strategy",
                 hub_order_id="hub", order_req=order)
    service = case.order_lifecycle
    ack = OrderResponse("accepted", "OPEN", "test", execution_mode=mode, virtual=mode == "SHADOW")
    service.register_submission(**scope, response=ack)
    wrong = OrderResponse("accepted", "FILLED", "test", filled_quantity=30, average_price=950,
                          execution_mode=other, virtual=other == "SHADOW")
    with pytest.raises(ValueError, match="mode conflict"):
        service.register_submission(**scope, response=wrong)
    service._process_order_status(
        "a", SimpleNamespace(order_id="accepted", status="COMPLETE", filled_quantity=30,
                             average_price=950, execution_mode=other, virtual=other == "SHADOW"),
        transition_source="test",
    )
    assert service.has_pending_account("a")
    assert not service._processed_store.is_processed("a", "accepted")
    assert service._pnl_engine.get_current_realized_pnl("t", "a") is None


def record_virtual(c, order_id, symbol, label):
    req = request()
    req.symbol, req.position_label, req.origin_execution_mode = symbol, label, "SHADOW"
    key, _ = derive_contract_key(req)
    c.order_lifecycle.register_submission(
        tenant_id="t", broker_account_id="a", strategy_id="ema20_strategy", hub_order_id=order_id,
        order_req=req, contract_key=key,
        response=OrderResponse(order_id, "FILLED", "ok", filled_quantity=30, average_price=950,
                               execution_mode="SHADOW", virtual=True),
    )


@pytest.mark.parametrize("acquired", [True, False])
def test_mixed_virtual_cover_releases_only_its_own_pending_lock(case, acquired):
    c = case
    service = c.order_lifecycle
    ownership = service._position_ownership_store = c.position_ownership_store
    record_virtual(c, "v1", SYMBOL, LABEL)
    req = request()
    req.side, req.purpose, req.origin_execution_mode = OrderSide.BUY, OrderPurpose.EXIT, "SHADOW"
    contract, _ = derive_contract_key(req)
    account = dict(tenant_id="t", broker_account_id="a")
    scope = dict(**account, strategy_id="ema20_strategy", contract_key=contract)
    ownership.apply_fill(**scope, signed_qty=-30)
    assert ownership.try_acquire(**scope, is_exit_order=True, unknown_mode="block_entries").acquired_pending
    service.register_submission(
        **scope, hub_order_id="cover", order_req=req, ownership_pending_acquired=acquired,
        response=OrderResponse("cover", "FILLED", "ok", filled_quantity=30, average_price=945,
                               execution_mode="SHADOW", virtual=True),
    )
    assert ownership.has_unsettled_account(**account, pending_only=True) is (not acquired)
    assert ownership.get_owner(**account, contract_key=contract) == "ema20_strategy"
    assert ownership.has_unsettled_account(**account)


@pytest.mark.asyncio
async def test_each_virtual_holding_requires_its_own_verified_clear(case):
    c = case
    holdings = {}
    for index, strike in enumerate(("63500", "63600")):
        label, symbol = LABEL.replace("63500", strike), SYMBOL.replace("63500", strike)
        record_virtual(c, f"v{index}", symbol, label)
        holdings[label] = SimpleNamespace(
            execution_mode="SHADOW", entry_order_id=f"v{index}", broker_symbol=symbol,
        )
    strategy = SimpleNamespace(
        risk_manager=SimpleNamespace(tenant_id="t", broker_account_id="a", open_positions={}),
        _managed_positions=holdings,
        on_position_flat_by_sync=lambda label, reason: holdings.pop(label),
    )
    c.registry.subscribe(strategy)
    first, second = c.order_lifecycle.list_position_records()
    c.shadow.get_positions = AsyncMock(return_value=c.state_store.get_positions("a"))
    await change(c)
    live = await arrive(c)
    for _ in range(3):
        await poll(c)
    await c.hub._reconcile_runners_once()
    assert live.mode_transition_reason == "unresolved_position_record"
    # A missing entry association or a different contract must block even
    # the first clear. The broker's flat book is insufficient on its own.
    order_id = c.order_lifecycle._virtual_entries.pop(second.position_id)
    with pytest.raises(HTTPException) as unverified:
        clear(c, first)
    assert unverified.value.status_code == 409
    c.order_lifecycle._virtual_entries[second.position_id] = order_id
    holdings[LABEL].broker_symbol = "OTHER"
    with pytest.raises(HTTPException) as mismatch:
        clear(c, first)
    assert mismatch.value.status_code == 409
    holdings[LABEL].broker_symbol = SYMBOL
    c.conn.commit.assert_not_called()
    assert clear(c, first)["status"] == "ok"
    assert LABEL not in holdings and len(holdings) == 1
    await c.hub._reconcile_runners_once()
    assert live.mode_transition_reason == "unresolved_position_record"
    assert (await live.place_order(request())).status == "REJECTED"
    assert clear(c, second)["status"] == "ok"
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert c.conn.commit.call_count == 2 and not holdings
    assert not live.mode_transition_reason


@pytest.mark.asyncio
async def test_mixed_shadow_does_not_update_live_account_marks_or_profit_peaks(case, monkeypatch):
    c = case
    ledger, reporting = Mock(), Mock()
    monkeypatch.setattr("app.data.trade_store_postgres.insert_trade_postgres", ledger)
    monkeypatch.setattr("app.orders.order_lifecycle.insert_trade_record", reporting)
    pnl = c.hub._pnl_engine = c.order_lifecycle._pnl_engine = Mock()
    reconciler = c.hub._external_fill_reconciler = Mock()
    record_virtual(c, "v1", SYMBOL, LABEL)
    row = ledger.call_args.args[0]
    assert row["execution_mode"] == "SHADOW" and row["virtual"] is True
    reporting.assert_not_called()
    c.shadow.get_positions = AsyncMock(return_value=c.state_store.get_positions("a"))
    await c.hub.initialize()
    runner = await poll(c)
    lock = Mock()
    sweep = ProfitSweepEngine(
        settings=SimpleNamespace(profit_daily_target=1000, profit_lock_enabled=True),
        pnl_engine=pnl, sweep_engine=Mock(), state_store=c.state_store,
        order_router=Mock(), sweep_state_manager=Mock(), profit_lock_manager=lock,
    )
    monkeypatch.setattr(sweep, "_dual_sweep_enabled", lambda: True)
    await sweep.maybe_sweep_simple([runner])
    assert not lock.mock_calls and not pnl.mock_calls and not reconciler.mock_calls
    trailing = c.position_trailing_lock_engine
    trailing.manager = Mock()
    await trailing._evaluate_runner(runner, giveback_pct=0.1, floor_inr=100, cooldown=0)
    trailing.on_position_closed(SimpleNamespace(execution_mode="SHADOW"))
    assert not trailing.manager.mock_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["basis", "invalid_pnl", "peak", "missing_peak", "read_failure"])
async def test_account_evidence_required_before_admitting_live_entries(case, monkeypatch, problem):
    c = case
    monkeypatch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", lambda _: None)
    pnl = c.hub._pnl_engine = c.pnl_engine = PnLEngine()
    backend = Mock()
    c.settings = SimpleNamespace(profit_lock_enabled=True)
    manager = c.profit_lock_manager = ProfitLockManager(backend=backend)
    manager._states[("t", "a")] = ProfitLockState("t", "a", manager._today(), True, 2500)
    backend.load_state.return_value = ProfitLockState("t", "a", manager._today(), True, 2500)
    await change(c)
    live = await arrive(c)
    if problem == "basis":
        pnl.on_trade(TradeEvent(tenant_id="t", broker_account_id="a", strategy_id="ema20",
                                symbol=SYMBOL, qty=-30, price=950, trade_time=datetime.now(timezone.utc)))
    if problem == "read_failure":
        backend.load_state.side_effect = RuntimeError("unavailable")
    if problem == "peak":
        backend.load_state.return_value.peak_total_pnl = 2000
    if problem == "missing_peak":
        backend.load_state.return_value = None
    await poll(c)
    if problem == "invalid_pnl":
        pnl._state_store.list_account_snapshots(tenant_id="t", broker_account_id="a")[0].realized_pnl = float("nan")
    await c.hub._reconcile_runners_once()
    expected = {"basis": "unsettled_account_pnl", "invalid_pnl": "invalid_account_pnl",
                "peak": "profit_lock_state_mismatch", "missing_peak": "profit_lock_state_mismatch",
                "read_failure": "mode_evidence_unavailable"}
    assert live.mode_transition_reason == expected[problem]
    assert (await live.place_order(request())).status == "REJECTED"
    backend.save_state.assert_not_called()


@pytest.mark.asyncio
async def test_verified_virtual_clear_allows_exactly_one_new_ema20_entry(case, monkeypatch, caplog):
    c = case
    strat = ema20_strategy.Ema20Strategy(
        META, env_prefix="BANKNIFTY_", underlying_label="BANKNIFTY_FUT",
        signal_timeframe=300, ema_period=20, min_atr=1.0, ce_label_prefix="BANKNIFTY_ATM_CE",
    )
    strat.ce_label = LABEL
    strat.risk_manager = SimpleNamespace(tenant_id="t", broker_account_id="a", open_positions={})
    c.registry.subscribe(strat)
    bridge = Mock(side_effect=[
        OrderResponse("virtual", "FILLED", "ok", filled_quantity=30, average_price=950,
                      execution_mode="SHADOW", virtual=True),
        OrderResponse("real-double", "OPEN", "ok", execution_mode="LIVE", virtual=False),
    ])
    monkeypatch.setattr(ema20_strategy, "place_order_via_bridge", bridge)
    monkeypatch.setattr(ema20_strategy, "_get_hub_runtime", lambda: c)
    def fire(bar):
        strat._short_call_once_per_bar(SimpleNamespace(start_ts=bar), close_price=950, ema_val=949)

    fire(1)
    assert bridge.call_count == 1
    req = bridge.call_args.kwargs["order_req"]
    req.quantity, req.origin_execution_mode = 30, "SHADOW"
    key, _ = derive_contract_key(req)
    c.order_lifecycle.register_submission(
        tenant_id="t", broker_account_id="a", strategy_id="ema20_strategy", hub_order_id="virtual",
        order_req=req, contract_key=key,
        response=OrderResponse("virtual", "COMPLETE", "ok", filled_quantity=30,
                               average_price=950, execution_mode="SHADOW", virtual=True),
    )
    prior, = c.order_lifecycle.list_position_records()
    assert c.order_lifecycle.is_virtual_entry(prior)
    c.shadow.get_positions = AsyncMock(return_value=c.state_store.get_positions("a"))
    await change(c)
    new = await arrive(c)
    with pytest.raises(HTTPException):
        clear(c, prior)
    # The ownership ledger needs three corroborating flat snapshots in RECONCILING.
    for _ in range(3):
        await poll(c)
    await c.hub._reconcile_runners_once()
    assert new.mode_transition_reason == "unresolved_position_record"
    strat._last_entry_mono_by_label[LABEL] = time.monotonic() - 3600
    with caplog.at_level("INFO"):
        fire(2)
    assert "EMA20_ENTRY_SUPPRESSED" in caplog.text and bridge.call_count == 1
    with pytest.raises(HTTPException):
        clear(c, prior, force=True)
    # A late order while the guarded database update runs prevents commit.
    def pending_order(*args):
        c.state_store.set_orders("a", [SimpleNamespace(status="OPEN", order_id="late")])
    c.cursor.execute.side_effect = pending_order
    with pytest.raises(HTTPException) as exc:
        clear(c, prior)
    assert exc.value.status_code == 409
    c.conn.commit.assert_not_called()
    assert strat.position and c.order_lifecycle.list_position_records()[0].net_qty == -30
    c.cursor.execute.side_effect = None
    await poll(c)
    c.cursor.rowcount = 0
    with pytest.raises(HTTPException) as exc:
        clear(c, prior)
    assert exc.value.status_code == 503
    assert strat.position and c.order_lifecycle.list_position_records()[0].net_qty == -30
    c.cursor.rowcount = 1
    assert clear(c, prior)["status"] == "ok"
    assert c.order_lifecycle.list_position_records()[0].position_state == PositionState.FLAT
    assert not strat._managed_positions and strat.position is None
    await c.hub._reconcile_runners_once()
    assert not new.mode_transition_reason
    fire(3)
    fire(3)
    c.order_lifecycle.notify_confirmed_flat(prior)
    fire(4)
    assert bridge.call_count == 2 and strat.position.entry_order_id == "real-double"


@pytest.mark.asyncio
async def test_fill_in_order_book_after_flat_poll_needs_another_position_read(case):
    c = case
    old = await change(c, "LIVE")
    async def filled():
        c.live._order_cache_time = time.monotonic()
        return [SimpleNamespace(status="COMPLETE", order_id="late", filled_quantity=30)]
    c.live.get_orders.side_effect = filled
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert old.mode_transition_reason == "awaiting_new_snapshots"
    c.live.get_positions.return_value = [Position(SYMBOL, -30, 950, ProductType.INTRADAY)]
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is old and old.mode_transition_reason == "open_or_unverified_position"


@pytest.mark.asyncio
async def test_order_started_before_hold_cannot_race_runner_replacement(case):
    import asyncio
    c = case
    c.sub = c.sub.model_copy(update={"mode": "LIVE"})
    await c.hub._reconcile_runners_once()
    old = await poll(c)
    started, release = asyncio.Event(), asyncio.Event()
    async def pending(_order):
        started.set()
        await release.wait()
        return OrderResponse("order", "OPEN", "pending")
    old._execution_port.place = pending
    task = asyncio.create_task(old.place_order(request()))
    await asyncio.wait_for(started.wait(), timeout=2)
    c.sub = c.sub.model_copy(update={"mode": "SHADOW"})
    await c.hub._reconcile_runners_once()
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert old.mode_transition_reason == "order_dispatch_in_progress"
    release.set()
    await task
    await c.hub._reconcile_runners_once()
    assert old.mode_transition_reason == "awaiting_new_snapshots"
    assert c.hub.get_runner("a") is old


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", ["adapter", "scope", "subscription"])
async def test_live_runner_never_starts_with_unverified_destination(case, monkeypatch, wrong):
    c = case
    c.sub = c.sub.model_copy(update={"mode": "LIVE"})
    if wrong == "subscription":
        c.sub = c.sub.model_copy(update={"tenant_id": "other"})
    elif wrong == "scope":
        c.live._account = c.live._account.model_copy(update={"broker_account_id": "other"})
    else:
        monkeypatch.setattr("app.hub.hub.create_broker_client", lambda **kw: c.shadow)
    start = AsyncMock()
    monkeypatch.setattr(c.hub, "_start_runner", start)
    c.hub._running = True
    await c.hub._reconcile_runners_once()
    await c.hub._reconcile_runners_once()
    assert c.hub.mode_transition_blocks["a"] in {
        "execution_adapter_conflict", "execution_account_conflict", "subscription_tenant_conflict"
    }
    start.assert_not_awaited()


@pytest.mark.asyncio
async def test_unverified_source_positions_cannot_be_retired_as_virtual(case):
    c = case
    old = await change(c)
    c.shadow.get_positions = AsyncMock(return_value=[Position(SYMBOL, -30, 950, ProductType.INTRADAY)])
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert old.mode_transition_reason == "open_or_unverified_position"
    assert c.hub.get_runner("a") is old


@pytest.mark.asyncio
async def test_live_destination_holds_on_real_exposure_and_refuses_shadow_exit(case):
    c = case
    await change(c)
    live = await arrive(c)
    c.live.get_positions.return_value = [Position(SYMBOL, -30, 950, ProductType.INTRADAY)]
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert live.mode_transition_reason == "open_or_unverified_position"
    cover = request()
    cover.side, cover.purpose, cover.origin_execution_mode = OrderSide.BUY, OrderPurpose.EXIT, "SHADOW"
    assert (await live.place_order(cover)).message == "execution_mode_conflict"
    assert c.state_store.get_positions("a")[0].quantity == -30


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["tenant", "missing", "string", "mode", "corrupt"])
async def test_shadow_restart_quarantines_legacy_exposure(case, monkeypatch, problem):
    from app.brokers.factory import create_broker_client

    monkeypatch.setenv("TRADE_MODE", "SHADOW")
    monkeypatch.setattr("app.hub.hub.create_broker_client", create_broker_client)
    path = case.shadow._state_path
    row = {"symbol": SYMBOL, "quantity": -30, "execution_mode": "SHADOW", "virtual": True}
    payload = {"version": 2, "tenant_id": "t", "broker_account_id": "a", "orders": [], "positions": [row]}
    if problem == "tenant":
        del payload["tenant_id"]
    elif problem == "missing":
        del row["virtual"]
    elif problem == "string":
        row["virtual"] = "false"
    elif problem == "mode":
        row["execution_mode"] = "LIVE"
    path.write_text("{" if problem == "corrupt" else json.dumps(payload))
    original = path.read_bytes()
    for _ in range(2):
        await case.hub._reconcile_runners_once()
        assert case.hub.get_runner("a") is None
        assert case.hub.mode_transition_blocks == {"a": "unverified_shadow_snapshot"}
    assert path.read_bytes() == original


@pytest.mark.asyncio
async def test_virtual_destination_cannot_erase_existing_live_owner(case):
    await change(case, "LIVE")
    runner = await arrive(case)
    key, _ = derive_contract_key(request())
    scope = {"tenant_id": "t", "broker_account_id": "a", "contract_key": key}
    case.position_ownership_store.apply_fill(**scope, strategy_id="ema20_strategy", signed_qty=-30)
    for _ in range(2):
        await poll(case)
        await case.hub._reconcile_runners_once()
        assert runner.mode_transition_reason == "unresolved_position_ownership"
        assert case.position_ownership_store.get_owner(**scope) == "ema20_strategy"
        assert (await runner.place_order(request())).status == "REJECTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["LIVE", "SHADOW"])
async def test_late_reservation_prevents_checkpoint_commit(case, monkeypatch, source):
    old = await change(case, source)
    await poll(case)

    async def save(account, mode, phase, *, blocker):
        case.order_submission_outbox.reserve_submission(
            tenant_id="t", broker_account_id=account, strategy_id="ema20_strategy",
            submission_key="late", hub_order_id="hub", order_req=request(), contract_key=None,
            ownership_strategy_id=None, created_at=datetime.now(UTC),
        )
        reason = blocker()
        assert reason == "unresolved_outbox"
        raise ModeEvidenceChanged(reason)

    monkeypatch.setattr(case.hub, "_save_mode", save)
    await case.hub._reconcile_runners_once()
    assert old.mode_transition_reason == "unresolved_outbox"
    assert case.hub.get_runner("a") is old
    assert (await old.place_order(request())).status == "REJECTED"


@pytest.mark.asyncio
async def test_live_source_retains_protective_exit_while_shadow_request_is_held(case, monkeypatch):
    old = await change(case, "LIVE")
    case.live.get_positions.return_value = [Position(SYMBOL, -30, 950, ProductType.INTRADAY,
                                                     execution_mode="LIVE", virtual=False)]
    await poll(case)
    await case.hub._reconcile_runners_once()
    assert old.mode_transition_reason == "open_or_unverified_position"
    transport = AsyncMock(return_value=OrderResponse("protect", "OPEN", "test"))
    monkeypatch.setattr(old._execution_port, "place", transport)
    cover = request()
    cover.side, cover.purpose, cover.origin_execution_mode = OrderSide.BUY, OrderPurpose.EXIT, "SHADOW"
    assert (await old.place_order(cover)).status == "REJECTED"
    transport.assert_not_awaited()
    cover.origin_execution_mode = "LIVE"
    assert (await old.place_order(cover)).status == "OPEN"
    transport.assert_awaited_once_with(cover)


@pytest.mark.asyncio
async def test_readyz_summarizes_mode_hold_without_account_info(case, monkeypatch):
    import json
    from app import server
    await change(case, "LIVE")
    monkeypatch.setattr(server, "get_settings", lambda: SimpleNamespace(enable_multi_hub=True))
    monkeypatch.setattr(server, "get_hub_runtime", lambda: case)
    monkeypatch.setattr(server, "get_app_runtime", lambda: SimpleNamespace(ready=True))
    monkeypatch.setattr(server, "_readiness_trade_mode", lambda: "LIVE")
    monkeypatch.setattr(server, "_leader_lease_readiness_snapshot", lambda runtime: {"enabled": False})
    resp = await server.readyz()
    payload = json.loads(resp.body)
    assert resp.status_code == 503 and payload["ready"] is False
    assert payload["reason"] == "mode_transition_pending"
    assert payload["mode_transition_reasons"] == ["awaiting_new_snapshots"]


@pytest.mark.asyncio
@pytest.mark.parametrize("as_dict", [False, True])
async def test_eod_refresh_does_not_reopen_terminal_shadow_history(case, as_dict):
    await change(case, "LIVE")
    runner = await arrive(case)
    await poll(case)
    history = [{"order_id": str(i), "status": "FILLED", "execution_mode": "SHADOW", "virtual": True}
               for i in range(11)]
    book = history if as_dict else [SimpleNamespace(**row) for row in history]
    case.shadow.get_orders = AsyncMock(return_value=book)
    case.shadow.cancel_order = AsyncMock(side_effect=AssertionError("already filled"))
    summary = await runner.cancel_open_intraday_orders(refresh=True)
    assert summary["attempted"] == 0
    assert case.state_store.get_orders("a") == []
    await case.hub._reconcile_runners_once()
    assert not case.hub.mode_transition_blocks
    case.shadow.cancel_order.assert_not_awaited()
    # Keep unfamiliar and pending orders blocking. The refresh may never
    # promote such a row to terminal merely because it isn't cancellable.
    other = {"order_id": "other", "status": "MODIFY PENDING", "execution_mode": "SHADOW", "virtual": True}
    book.append(other if as_dict else SimpleNamespace(**other))
    await runner.cancel_open_intraday_orders(refresh=True, statuses={"OPEN"})
    assert len(case.state_store.get_orders("a")) == 1
    case.shadow.cancel_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_pass_skips_virtual_orders_on_live_runner(case):
    c = case
    c.sub = c.sub.model_copy(update={"mode": "LIVE"})
    await c.hub._reconcile_runners_once()
    runner = await poll(c)
    c.state_store.set_orders("a", [
        SimpleNamespace(order_id="virtual", status="OPEN", execution_mode="SHADOW", virtual=True),
    ])
    result = await runner.cancel_open_intraday_orders(refresh=False)
    assert result["attempted"] == 0 and result["skipped"] == 1


@pytest.mark.asyncio
async def test_subscription_gap_cannot_bypass_source_verification(case):
    c = case
    c.sub = c.sub.model_copy(update={"mode": "LIVE"})
    await c.hub._reconcile_runners_once()
    await poll(c)
    active = c.sub
    c.sub = active.model_copy(update={"end_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is None
    c.sub = active.model_copy(update={"mode": "SHADOW"})
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is None
    assert c.hub.mode_transition_blocks["a"] == "prior_runner_evidence_missing"
    c.sub = active
    await c.hub._reconcile_runners_once()
    restored = await poll(c)
    assert restored.mode_transition_reason
    await c.hub._reconcile_runners_once()
    assert not c.hub.mode_transition_blocks


def test_flat_notification_matches_account_contract_and_entry_generation(case):
    def subscriber(account, order_id="virtual", symbol=SYMBOL):
        sub = SimpleNamespace(
            risk_manager=SimpleNamespace(tenant_id="t", broker_account_id=account, open_positions={}),
            _managed_positions={LABEL: SimpleNamespace(
                execution_mode="SHADOW", entry_order_id=order_id, broker_symbol=symbol,
            )},
            on_position_flat_by_sync=Mock(),
        )
        case.registry.subscribe(sub)
        return sub
    expected = subscriber("a")
    other = subscriber("b")
    newer = subscriber("a", "new")
    rolled = subscriber("a", symbol="OTHER")
    case.registry.notify(label=LABEL, symbol=SYMBOL, tenant_id="t", broker_account_id="a",
                         reason="recovered", virtual_order_id="virtual")
    expected.on_position_flat_by_sync.assert_called_once()
    for sub in (other, newer, rolled):
        sub.on_position_flat_by_sync.assert_not_called()
    case.registry.notify(label=LABEL, reason="pos_sync_strong_flat", source_risk=other.risk_manager)
    other.on_position_flat_by_sync.assert_called_once()
    expected.on_position_flat_by_sync.assert_called_once()
