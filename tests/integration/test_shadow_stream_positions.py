"""Regression coverage for #478. Only synthetic fills and temporary risk state."""
import json
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock

import pytest

from app.brokers.base import OrderPurpose, OrderRequest, OrderResponse, OrderSide, OrderType, ProductType, TimeInForce
from app.core import shadow_stream_positions as stream
from app.core.dashboard_bus import DashboardBus
from app.core.risk_manager import RiskManager
from app.data.state_store import StateStore
from app.hub.runtime import HubRuntime
from app.orders.order_lifecycle import OrderLifecycleService
from app.orders.position_ownership import derive_contract_key
from app.orders.trade_processed_store import InMemoryProcessedTradeStore
from app.pnl.pnl_engine import PnLEngine
from app.strategies.delta_strangle import DeltaStrangleStrategy
from app.strategies.restart_state import sync_open_position_state

LABEL = "BANKNIFTY_OTM_CE_63600"
SYMBOL = "BANKNIFTY29DEC2663600CE"
DELTA = "delta_strangle"
ENTRY = "2026-12-29T04:40:02.639892+00:00"
CONTEXT = dict(leg_role="CE", leg_state_version=1, qty_in_lots=1, position_qty=30, entry_time=ENTRY)


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADE_MODE", "SHADOW")
    monkeypatch.setattr(RiskManager, "_maybe_migrate_legacy_state", lambda self: None)
    monkeypatch.setattr(RiskManager, "_publish_legacy_kill_switch_state_to_hub", lambda self: None)
    monkeypatch.setattr("app.core.risk_manager.executed_tokens_tracker", Mock())
    monkeypatch.setattr("app.core.risk_manager.account_loss_guard", Mock())
    bus = DashboardBus()
    monkeypatch.setattr(stream, "dashboard_bus", bus)
    monkeypatch.setattr("app.core.risk_manager.dashboard_bus", bus)
    meta = {LABEL: dict(symbol=SYMBOL, token="123", lot_size=30, exchange="NFO",
                        underlying="BANKNIFTY", kind="OTM_CE")}
    path = tmp_path / "risk.json"
    def manager():
        m = RiskManager(instrument_meta=meta, order_client=None, tenant_id="t", broker_account_id="a",
                        state_path=str(path), max_daily_loss=5000, max_intraday_drawdown=2500)
        m.set_operating_mode("HUB_AUTHORITATIVE")
        m.current_trade_mode = "SHADOW"
        m.shadow_fill_projection = True
        return m

    m = manager()
    store = StateStore()
    pnl = PnLEngine()
    pnl.ensure_account_snapshot(tenant_id="t", broker_account_id="a")
    processed = InMemoryProcessedTradeStore()
    processed.claim_and_book = Mock(return_value=True)
    service = OrderLifecycleService(state_store=store, pnl_engine=pnl, processed_store=processed)
    monkeypatch.setattr(OrderLifecycleService, "uses_postgres_fill_booking", property(lambda self: True))
    runner = NS(runtime_mode="SHADOW", is_running=True, mode_transition_reason=None)
    hub = NS(pnl_execution_mode="SHADOW", order_lifecycle=service, pnl_engine=pnl, state_store=store,
             hub=NS(get_runner=lambda account: runner), iter_legacy_risk_managers=lambda: [("a", m)])
    cached = lru_cache(maxsize=1)(lambda: hub)
    cached()
    monkeypatch.setattr("app.hub.runtime.get_hub_runtime", cached)
    service.on_shadow_position_fill = lambda ctx, record: HubRuntime._project_shadow_fill(hub, ctx, record)
    return NS(service=service, risk=m, manager=manager, path=path, bus=bus, hub=hub, store=store,
              processed=processed, runner=runner)


def fill(case, oid="opening", *, exit=False, qty=30, pending=False, strategy=DELTA):
    sell = (strategy == DELTA) != exit
    req = OrderRequest(
        symbol=SYMBOL, side=OrderSide.SELL if sell else OrderSide.BUY, quantity=qty,
        purpose=OrderPurpose.EXIT if exit else OrderPurpose.ENTRY,
        order_type=OrderType.MARKET, product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY,
        position_label=None if exit else LABEL, origin_execution_mode="SHADOW", exchange="NFO",
        strategy_context=CONTEXT if strategy == DELTA else {"position_qty": 1},
    )
    key, reason = derive_contract_key(req)
    assert key, reason
    case.service.register_submission(
        tenant_id="t", broker_account_id="a", strategy_id="system::position_trailing_lock" if exit else strategy,
        ownership_strategy_id=strategy, hub_order_id="test-" + oid, contract_key=key, order_req=req,
        response=OrderResponse(broker_order_id=oid, status="OPEN" if pending else "COMPLETE",
                               message="test", filled_quantity=0 if pending else qty, virtual=True,
                               execution_mode="SHADOW", average_price=None if pending else 100),
    )


def mirror_ack(case):
    sync_open_position_state(risk_manager=case.risk, label=LABEL, side="SELL", qty=30, entry_price=99,
                             strategy_context=CONTEXT)


def test_ack_is_not_a_position(case):
    fill(case, pending=True)
    mirror_ack(case)
    assert not case.risk.open_positions and not case.bus.snapshot()["trades"]["open_positions"]


def test_booking_failure_does_not_create_stream_holding(case):
    case.processed.claim_and_book.side_effect = RuntimeError("booking unavailable")
    with pytest.raises(RuntimeError, match="booking unavailable"):
        fill(case)
    assert not case.risk.open_positions


@pytest.mark.parametrize("strategy", [DELTA, "exclusive_nifty_ce_buy", "put_momentum_scalper"])
def test_confirmed_fill_external_exit_and_next_session(case, strategy):
    fill(case, strategy=strategy)
    pos = case.risk.open_positions[LABEL]
    assert pos["qty"] == 1 and pos["quantity_units"] == 30
    assert pos["entry_price"] == 100 and pos["shadow_entry_order_id"] == "opening"
    case.bus.record_tick(LABEL, 110, datetime.now(timezone.utc))
    assert case.bus.snapshot()["pnl"]["open"] == (-300 if strategy == DELTA else 300)
    restored = case.manager()
    assert restored.restored_positions[LABEL]["strategy_name"] == strategy
    if strategy == DELTA:
        d = DeltaStrangleStrategy(restored.instrument_meta, risk_manager=restored,
                                  env_prefix="BANKNIFTY_", underlying_label="BANKNIFTY_IDX")
        assert d.open_legs[LABEL].qty == 30 and d.open_legs[LABEL].qty_in_lots == 1
    fill(case, "closing", exit=True, strategy=strategy)
    mirror_ack(case)
    assert not case.risk.open_positions and not case.bus.snapshot()["trades"]["open_positions"]
    assert not json.loads(case.path.read_text())["open_positions"]
    tomorrow = case.manager()
    tomorrow._reset_daily_if_new_day(datetime.now(timezone.utc) + timedelta(days=1))
    assert not tomorrow.restored_positions
    case.hub.iter_legacy_risk_managers = lambda: [("a", tomorrow)]
    assert tomorrow.refresh_flat_hub_on_startup()
    assert HubRuntime._refresh_account_loss(case.hub, "t", "a") is None


@pytest.mark.parametrize("field", ["current_trade_mode", "tenant_id", "broker_account_id"])
def test_never_restore_shadow_position_in_another_scope(case, field):
    fill(case)
    restored = case.manager()
    stream.validate_restored_scope(restored)
    setattr(restored, field, "LIVE" if field == "current_trade_mode" else "other")
    with pytest.raises(RuntimeError, match="original account and mode"):
        stream.validate_restored_scope(restored)


def test_partial_exit_retains_remaining_exposure(case):
    fill(case, qty=60)
    fill(case, "closing", exit=True, qty=30)
    assert case.risk.open_positions[LABEL]["quantity_units"] == 30
    assert case.manager().restored_positions[LABEL]["qty"] == 1


@pytest.mark.parametrize("conflict", ["order", "symbol", "tenant", "account", "mode", "runner", "owner"])
def test_no_cross_scope_cleanup(case, conflict):
    fill(case)
    pos = case.risk.open_positions[LABEL]
    if conflict == "order":
        pos["shadow_entry_order_id"] = "new-opening"
    elif conflict == "symbol":
        pos["tradingsymbol"] = "another-contract"
    elif conflict == "tenant":
        case.risk.tenant_id = "other"
    elif conflict == "account":
        case.risk.broker_account_id = "other"
    elif conflict == "mode":
        case.hub.pnl_execution_mode = "LIVE"
    elif conflict == "runner":
        case.risk.current_trade_mode = "LIVE"
    else:
        pos["strategy_name"] = "another-strategy"
    fill(case, "closing", exit=True)
    assert case.risk.open_positions[LABEL] is pos


def seed_stale(case, monkeypatch):
    risk = case.risk
    risk.open_positions[LABEL] = dict(qty=30, lot_size=30, side="SELL", entry_price=55,
                                      strategy_context=dict(CONTEXT))
    risk.restored_positions = dict(risk.open_positions)
    risk._persist_state()
    now = datetime.now(timezone.utc).isoformat()
    case.store.set_positions("a", [])
    case.store.set_orders("a", [])
    case.store.update_positions_status("a", status="OK", last_ok_ts=now, last_count=0,
                                       error_reason=None, blocked_ts=None, retry_after_seconds=None)
    case.store.update_orders_ok_ts("a", last_ok_ts=now)
    row = (LABEL, SYMBOL, DELTA, "opening", "SELL", 30, ENTRY, now)
    cx = MagicMock()
    cur = cx.__enter__.return_value.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [row]
    monkeypatch.setattr("app.data.postgres.get_control_plane_dsn", lambda: "fixture")
    monkeypatch.setattr("app.data.postgres.connect_with_retry", lambda *a, **k: cx)
    return cur, row


def test_478_restart_and_account_protection(case, monkeypatch):
    seed_stale(case, monkeypatch)
    assert not case.risk.refresh_flat_hub_on_startup()
    assert HubRuntime._refresh_account_loss(case.hub, "t", "a") == "account_protection_unavailable"
    assert stream.recover_closed(case.risk, case.hub) == 1
    assert case.risk.refresh_flat_hub_on_startup()
    assert HubRuntime._refresh_account_loss(case.hub, "t", "a") is None
    assert not case.manager().restored_positions
    assert stream.recover_closed(case.risk, case.hub) == 0


@pytest.mark.parametrize("different_order", [True, False])
def test_deferred_recovery_retires_only_the_original_restored_leg(case, monkeypatch, different_order):
    cur, row = seed_stale(case, monkeypatch)
    case.risk.open_positions.clear()
    case.risk.restored_positions.clear()
    fill(case)
    restored = case.manager()
    strategy = DeltaStrangleStrategy(restored.instrument_meta, risk_manager=restored,
                                    env_prefix="BANKNIFTY_", underlying_label="BANKNIFTY_IDX",
                                    max_hold_minutes=40)
    assert LABEL in strategy.open_legs
    strategy._place_order = Mock(side_effect=AssertionError("unexpected exit"))
    strategy.selector_entries_allowed = False
    cur.fetchall.return_value = [row]
    case.store.set_positions("a", [])
    assert stream.recover_closed(restored, case.hub) == 1
    if different_order:
        strategy._entry_order_ids[LABEL] = "later-opening"
    strategy.on_tick(LABEL, 100)
    assert (LABEL in strategy.open_legs) is different_order
    if not different_order:
        strategy.on_tick("BANKNIFTY_IDX", 63400)
        assert not strategy._order_identity_by_label
    strategy._place_order.assert_not_called()


@pytest.mark.parametrize("owner", ["put_momentum_scalper", "exclusive_nifty_ce_buy"])
def test_signal_strategy_retires_confirmed_hub_exit_on_next_tick(case, monkeypatch, owner):
    from app.strategies.put_momentum_scalper import PutMomentumScalperStrategy
    from app.strategies.exclusive_nifty_ce_buy import ExclusiveNiftyCeBuyStrategy
    monkeypatch.setattr("app.strategies.exclusive_nifty_ce_buy.build_exclusive_nifty_ce_indicator_store",
                        lambda **kwargs: None)
    fill(case, strategy=owner)
    case.risk.open_positions[LABEL]["strategy_context"].update(
        stop_price=90, partial_tp=110, final_tp=120, breakdown_high=63500,
        entry_underlying_price=63400, entry_atr=12, sl_price=90, target_price=125,
    )
    case.risk._persist_state()
    restored = case.manager()
    cls = PutMomentumScalperStrategy if owner == "put_momentum_scalper" else ExclusiveNiftyCeBuyStrategy
    strategy = cls(restored.instrument_meta, None, restored, env_prefix="BANKNIFTY_",
                   underlying_label="BANKNIFTY_IDX")
    assert strategy.state.position.entry_order_id == "opening"
    strategy._exit_position = Mock()
    strategy._adaptive_policy.mark_position_closed = Mock()
    if owner == "exclusive_nifty_ce_buy":
        strategy.cooldown_bars_cfg = 4
        strategy.state.ema_fail_count = 2
        strategy.state.pending_entry_at = datetime.now(timezone.utc)
    case.hub.iter_legacy_risk_managers = lambda: [("a", restored)]
    fill(case, "exit", exit=True, strategy=owner)
    strategy.on_tick(LABEL, 80)
    assert strategy.state.position is None
    strategy._exit_position.assert_not_called()
    strategy._adaptive_policy.mark_position_closed.assert_called_once()
    if owner == "exclusive_nifty_ce_buy":
        assert strategy.state.cooldown_bars == 4
        assert strategy.state.ema_fail_count == 0
        assert strategy.state.pending_entry_at is None


@pytest.mark.parametrize("reason", ["duplicate", "different entry", "partial", "pending", "mode", "position",
                                    "stale orders", "db error", "hold", "unknown"])
def test_recovery_preserves_unproven_exposure(case, monkeypatch, reason):
    cur, row = seed_stale(case, monkeypatch)
    if reason == "duplicate":
        cur.fetchall.return_value = [row, row]
    elif reason == "different entry":
        cur.fetchall.return_value = [(*row[:6], "other", row[7])]
    elif reason == "partial":
        cur.fetchall.return_value = [(*row[:5], 15, *row[6:])]
    elif reason == "pending":
        case.service.has_pending_account = lambda _: True
    elif reason == "mode":
        case.runner.runtime_mode = "LIVE"
    elif reason == "position":
        case.store.get_positions = lambda _: [NS(quantity=30)]
    elif reason == "stale orders":
        case.store.get_orders_status = lambda _: {}
    elif reason == "db error":
        cur.execute.side_effect = RuntimeError("unavailable")
    elif reason == "hold":
        case.runner.mode_transition_reason = "hold"
    else:
        cur.fetchall.return_value = []
    assert stream.try_recovery(case.risk, case.hub) == 0
    assert LABEL in case.risk.open_positions and LABEL in case.manager().restored_positions


def test_rejected_first_leg_has_backoff(case, monkeypatch):
    meta = dict(case.risk.instrument_meta)
    meta["BANKNIFTY_OTM_PE_63200"] = dict(meta[LABEL], kind="OTM_PE", symbol="BANKNIFTY29DEC2663200PE")
    d = DeltaStrangleStrategy(meta, risk_manager=case.risk, env_prefix="BANKNIFTY_",
                              underlying_label="BANKNIFTY_IDX", entry_start_ist="00:00", entry_end_ist="23:59")
    d.last_price = dict.fromkeys(meta, 100)
    d._place_order = Mock(return_value=False)
    clock = Mock(return_value=1.0)
    monkeypatch.setattr("app.strategies.delta_strangle.monotonic", clock)
    for _ in range(500):
        d.on_tick("BANKNIFTY_IDX", 63400)
    assert d._place_order.call_count == 1
    clock.return_value = 61.1
    d.on_tick("BANKNIFTY_IDX", 63400)
    assert d._place_order.call_count == 2


def test_intraday_strangle_external_covers_without_duplicate_orders(case, monkeypatch):
    """30 Dec SHADOW sequence. Both trailing exits have no position label."""
    from dataclasses import replace

    ce, pe = "BANKNIFTY_OTM_CE_62800", "BANKNIFTY_OTM_PE_62400"
    prices = {ce: 1074.0, pe: 796.95}
    meta = {label: dict(underlying="BANKNIFTY", exchange="NFO", token=str(i), lot_size=30,
                        kind="OTM_" + right, symbol=f"BANKNIFTY25JAN27{strike}{right}")
            for i, (label, right, strike) in enumerate([(ce, "CE", 62800), (pe, "PE", 62400)], 1)}
    case.risk.instrument_meta = meta
    strategy = DeltaStrangleStrategy(meta, risk_manager=case.risk, env_prefix="BANKNIFTY_",
                                     underlying_label="BANKNIFTY_IDX", entry_start_ist="00:00",
                                     entry_end_ist="23:59", otm_steps=1, max_hold_minutes=40)

    def booked(req, oid, price, owner):
        req = replace(req, quantity=30, origin_execution_mode="SHADOW")
        key, reason = derive_contract_key(req)
        assert key, reason
        response = OrderResponse(broker_order_id=oid, status="FILLED", message="fixture",
                                 filled_quantity=30, average_price=price, virtual=True, execution_mode="SHADOW")
        case.service.register_submission(
            tenant_id="t", broker_account_id="a", strategy_id=owner, ownership_strategy_id=DELTA,
            hub_order_id="hub-" + oid, contract_key=key, order_req=req, response=response,
        )
        return response

    requests = {}
    def submit(*, strategy_id, order_req):
        assert order_req.purpose == OrderPurpose.ENTRY
        label = order_req.position_label
        assert label not in requests
        requests[label] = order_req
        return booked(order_req, "opening-" + label, prices[label], strategy_id)

    monkeypatch.setattr("app.strategies.delta_strangle.place_order_via_bridge", submit)
    for label, price in prices.items():
        strategy.on_tick(label, price)
    strategy.on_tick("BANKNIFTY_IDX", 62600)
    assert set(strategy.open_legs) == set(case.risk.open_positions) == {ce, pe}

    for label, price in ((pe, 785.45), (ce, 1065.4)):
        cover = replace(requests[label], side=OrderSide.BUY, purpose=OrderPurpose.EXIT,
                        position_label=None, strategy_context=None)
        booked(cover, "exit-" + label, price, "system::position_trailing_lock")
        # Even a subsequent stop-triggering quote must not send a second BUY.
        strategy.on_tick(label, prices[label] * 2)
        assert label not in strategy.open_legs
        assert set(strategy.open_legs) == set(case.risk.open_positions)

    for _ in range(250):
        strategy.on_tick("BANKNIFTY_IDX", 62600)
    assert len(requests) == 2 and case.processed.claim_and_book.call_count == 4
    assert not case.risk.open_positions and not case.manager().restored_positions
