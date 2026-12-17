"""Issue 405: only fake broker acknowledgements and snapshots are used here."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.brokers.base import (
    OrderPurpose, OrderRequest, OrderResponse, OrderSide, OrderStatus,
    OrderType, Position, ProductType, TimeInForce,
)
from app.core.position_state import PositionState
from app.data.state_store import StateStore
from app.hub.exit_engines import PositionTrailingLockEngine
from app.orders.order_lifecycle import OrderLifecycleService
from app.orders.position_authority_recovery import auto_recover_broker_flat_zero_qty_records
from app.orders.position_ownership import PositionOwnershipStore, derive_contract_key, derive_contract_key_from_position
from app.orders.trade_processed_store import InMemoryProcessedTradeStore
from app.pnl.pnl_engine import PnLEngine
from app.pnl.position_trailing_lock import PositionTrailingLockManager

SYMBOL = "BANKNIFTY29DEC2663500CE"
STRATEGY = "ema20_strategy"
SYSTEM = "system::position_trailing_lock"


@pytest.fixture
def case(monkeypatch):
    rows = []
    monkeypatch.setattr("app.orders.order_lifecycle.insert_trade_record", lambda *a, **k: None)
    monkeypatch.setattr("app.data.trade_store_postgres.insert_trade_postgres",
                        lambda row, **k: rows.append(dict(row)))
    state = StateStore()
    pnl = PnLEngine()
    service = OrderLifecycleService(state_store=state, pnl_engine=pnl,
                                     processed_store=InMemoryProcessedTradeStore())
    return SimpleNamespace(state=state, pnl=pnl, service=service, rows=rows)


def order(case, oid, price, *, exit=False, delayed=False, owner=STRATEGY):
    req = OrderRequest(
        symbol=SYMBOL, side=OrderSide.BUY if exit else OrderSide.SELL,
        quantity=30, purpose=OrderPurpose.EXIT if exit else OrderPurpose.ENTRY,
        product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY,
        order_type=OrderType.MARKET, exchange="NFO",
        position_label=None if exit else "BANKNIFTY_ATM_CE_63500",
    )
    key, reason = derive_contract_key(req)
    assert key, reason
    case.service.register_submission(
        tenant_id="t405", broker_account_id="a405", strategy_id=SYSTEM if exit else STRATEGY,
        hub_order_id=f"t405:a405:{STRATEGY}:{oid}", contract_key=key,
        ownership_strategy_id=owner, order_req=req,
        response=OrderResponse(broker_order_id=oid, status="OPEN" if delayed else "COMPLETE",
                               message="test", filled_quantity=0 if delayed else 30,
                               average_price=None if delayed else price),
    )
    return OrderStatus(
        order_id=oid, symbol=SYMBOL, side=req.side.value, status="COMPLETE",
        order_type="MARKET", product_type="INTRADAY", quantity=30, filled_quantity=30,
        average_price=price, price=None, exchange="NFO",
        updated_at=datetime.now(timezone.utc).isoformat(),
    )


def first_round(case):
    order(case, "s1", 875.20)
    order(case, "b1", 853.15, exit=True)
    first, = case.service.list_position_records()
    assert first.position_state is PositionState.FLAT_PENDING_CONFIRMATION
    assert first.realized_pnl == pytest.approx(661.50)
    case.service.force_clear_position_record(scope_key=first.ownership_key,
                                              reason="broker_flat_auto_recovery")
    return first


def test_restart_replay_cannot_reopen_a_closed_position_or_touch_new_entry(case):
    first_round(case)
    case.service = OrderLifecycleService(
        state_store=case.state, pnl_engine=case.pnl, processed_store=case.service._processed_store,
    )
    order(case, "s1", 875.20, delayed=True)
    assert not case.service.list_position_records()
    order(case, "s2", 877.65)
    order(case, "b1", 853.15, exit=True)
    second, = case.service.list_position_records()
    assert second.position_state is PositionState.OPEN
    assert (second.net_qty, second.avg_open_price) == (-30, 877.65)
    assert len(case.rows) == 3


def test_failed_durable_claim_does_not_apply_fill(case, monkeypatch):
    def unavailable(**kwargs):
        raise RuntimeError("marker unavailable")

    monkeypatch.setattr(case.service._processed_store, "claim_processed", unavailable)
    with pytest.raises(RuntimeError, match="marker unavailable"):
        order(case, "s1", 875.20)
    assert not case.rows
    record, = case.service.list_position_records()
    assert record.net_qty == 0


def test_two_round_trips_have_distinct_lifecycles(case):
    first = first_round(case)
    order(case, "s2", 877.65)
    second, = case.service.list_position_records()
    assert second.position_id != first.position_id
    assert second.opened_by_order_id == "s2"
    assert second.position_state is PositionState.OPEN
    assert (second.net_qty, second.filled_qty_open, second.filled_qty_close) == (-30, 30, 0)
    assert second.avg_open_price == 877.65
    assert second.realized_pnl == 0
    order(case, "b2", 874.30, exit=True)
    order(case, "b2", 874.30, exit=True)
    assert [row["realized_pnl"] for row in case.rows] == pytest.approx([0, 661.5, 0, 100.5])
    assert all(row["strategy_id"] == STRATEGY for row in case.rows)
    assert case.pnl.get_session_realized_pnl(tenant_id="t405", broker_account_id="a405") == pytest.approx(762)
    assert not case.state.get_positions("a405")


def test_exit_without_entry_never_projects_a_long_or_books_premium(case):
    order(case, "b2", 874.30, exit=True, owner=SYSTEM)
    assert not case.state.get_positions("a405")
    assert case.rows[0]["realized_pnl"] == 0
    assert not any(rec.net_qty for rec in case.service.list_position_records())


@pytest.mark.parametrize("avg,price", [(0, 898), (-1, 898), (float("nan"), 898),
                                        (877.65, 0), (877.65, float("inf"))])
def test_invalid_trailing_prices_cannot_arm(avg, price):
    pos = Position(symbol=SYMBOL, quantity=30, avg_price=avg, product_type=ProductType.INTRADAY)
    assert PositionTrailingLockEngine._compute_unrealized_pnl_from_price(pos, price) is None


def _recover(case):
    stamp = datetime.now(timezone.utc).isoformat()
    case.state.set_positions("a405", [])
    case.state.update_positions_status(
        "a405", status="OK", last_ok_ts=stamp, last_count=0, error_reason=None,
        blocked_ts=None, retry_after_seconds=None,
    )
    case.state.update_orders_ok_ts("a405", last_ok_ts=stamp)
    return auto_recover_broker_flat_zero_qty_records(
        lifecycle=case.service, state_store=case.state, persist=False,
    )


@pytest.mark.asyncio
async def test_reopen_ignores_day_net_and_cleans_delayed_exit(case, monkeypatch):
    from app.core.dashboard_bus import dashboard_bus
    from app.core.position_flat_registry import position_flat_registry

    monkeypatch.setattr("app.orders.position_authority_recovery.emit_audit_event", lambda **kw: None)
    notices = []
    monkeypatch.setattr(position_flat_registry, "notify", lambda **kw: notices.append(kw))
    first_round(case)
    pending = order(case, "s2", 877.65, delayed=True)
    calls = []

    async def capture(**kwargs):
        calls.append(kwargs["order_req"])
        return "hub-exit", OrderResponse(status="OPEN", broker_order_id="b2", message="ok")

    settings = SimpleNamespace(position_trailing_lock_enabled=True,
                               position_trailing_lock_tick_enabled=True,
                               position_trailing_lock_floor_inr=500,
                               position_trailing_lock_giveback_pct=0.1,
                               position_trailing_lock_exit_cooldown_seconds=0)
    manager = PositionTrailingLockManager()
    engine = PositionTrailingLockEngine(
        settings=settings, state_store=case.state,
        order_router=SimpleNamespace(_order_lifecycle=case.service, submit_order=capture),
        manager=manager,
    )
    case.service.on_position_closed = engine.on_position_closed
    runner = SimpleNamespace(tenant_id="t405", broker_account_id="a405", runtime_mode="PAPER")
    broker = Position(symbol=SYMBOL, quantity=-30, avg_price=899.70,
                      product_type=ProductType.INTRADAY)
    dashboard_bus.upsert_instrument_meta(SYMBOL, {"symbol": SYMBOL, "lot_size": 30})

    async def tick(price):
        await engine.evaluate_tick([runner], tick_label=SYMBOL, tick_symbol=SYMBOL, price=price)

    case.state.set_positions("a405", [broker])
    await tick(872.85)  # Broker day-net basis would falsely arm at 805.50.
    assert not manager._states
    case.service.process_observed_order_status("a405", pending)
    case.state.set_positions("a405", [broker])
    await tick(870.50)
    await tick(876.15)
    peak, = manager._states.values()
    assert peak.peak_unrealized_pnl == pytest.approx(214.50)
    assert not peak.armed and not calls
    await tick(850)
    await tick(860)
    await tick(860)
    assert len(calls) == 1 and calls[0].strategy_id == STRATEGY
    assert broker.avg_price == 899.70
    exit_evidence = order(case, "b2", 874.30, exit=True, delayed=True)
    assert _recover(case)["recovered"] == 0
    assert not notices
    case.service.process_observed_order_status("a405", exit_evidence)
    case.service.process_observed_order_status("a405", exit_evidence)
    assert _recover(case)["recovered"] == 1
    assert len(notices) == 1 and notices[0]["symbol"] == SYMBOL
    assert not manager._states and not engine._inflight_markers
    assert [row["realized_pnl"] for row in case.rows] == pytest.approx([0, 661.5, 0, 100.5])


def test_broker_snapshot_before_fill_does_not_double_ownership():
    store = PositionOwnershipStore()
    position = Position(symbol=SYMBOL, quantity=-30, avg_price=877.65,
                        product_type=ProductType.INTRADAY)
    key, _ = derive_contract_key_from_position(position)
    account = dict(tenant_id="t405", broker_account_id="a405")
    assert store.try_acquire(**account, contract_key=key, strategy_id=STRATEGY,
                             is_exit_order=False, unknown_mode="block_entries").allowed
    store.reconcile_broker_positions(**account, positions=[position])
    store.apply_fill(**account, contract_key=key, strategy_id=STRATEGY, signed_qty=-30)
    assert not store.reconcile_broker_positions(**account, positions=[position]).changed
    assert store.get_owner(**account, contract_key=key) == STRATEGY
