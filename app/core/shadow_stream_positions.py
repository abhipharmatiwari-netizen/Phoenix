"""Keep the SHADOW stream's restart and dashboard data aligned with booked Hub fills."""

import logging
import math
from datetime import datetime, timezone

from app.core.dashboard_bus import dashboard_bus

logger = logging.getLogger(__name__)

# These strategies previously mirrored order acknowledgements into RiskManager.
_MIRRORED = {"delta_strangle", "exclusive_nifty_ce_buy", "put_momentum_scalper"}


def _enabled(manager):
    return (getattr(manager, "shadow_fill_projection", False) is True
            and manager.current_trade_mode == "SHADOW"
            and manager._operating_mode == "HUB_AUTHORITATIVE")


def validate_restored_scope(manager):
    """The state volume can survive a mode or account change."""
    for pos in manager.restored_positions.values():
        if "shadow_entry_order_id" not in pos:
            continue
        if (not _enabled(manager) or not pos["shadow_entry_order_id"]
                or pos.get("shadow_tenant") != manager.tenant_id
                or pos.get("shadow_account") != manager.broker_account_id):
            raise RuntimeError("SHADOW restart position requires its original account and mode")


def _save(manager):
    # Called with the risk state lock held. A projection is not another fill.
    manager._persist_state()
    dashboard_bus.bootstrap_positions(manager.open_positions)


def _retire(manager, label):
    # The Hub worker must not mutate strategy state while a tick is executing.
    # Publish the exact opening identity for the stream to observe on its next
    # tick or bar. A later opening at the same label has a different order ID.
    pos = manager.open_positions.pop(label)
    manager.restored_positions.pop(label, None)
    if pos.get("shadow_entry_order_id"):
        if not hasattr(manager, "shadow_closed_orders"):
            manager.shadow_closed_orders = {}
        manager.shadow_closed_orders[label] = (
            pos["shadow_entry_order_id"], pos["tradingsymbol"], pos["strategy_name"],
        )


def confirmed_closed(manager, label, opening, symbol, owner):
    if not opening or not symbol or not _enabled(manager):
        return False
    return getattr(manager, "shadow_closed_orders", {}).get(label) == (opening, symbol, owner)


def update_context(manager, label, context):
    """Only refresh the strategy's own trailing fields on an existing holding."""
    if not _enabled(manager):
        return
    with manager._state_lock:
        entry = manager.open_positions.get(label)
        if not entry or not entry.get("shadow_entry_order_id"):
            return
        current = entry["strategy_context"]
        changes = {k: context[k] for k in ("bars_in_trade", "ema_fail_count", "sl_price")
                   if k in context and k in current and current[k] != context[k]}
        if changes:
            current.update(changes)
            manager._persist_state()


def project_fill(manager, ctx, record):
    """Project a booked fill. Identify a holding by its opening order, even after relabelling."""
    if (not _enabled(manager) or ctx.execution_mode != "SHADOW"
            or not manager.tenant_id or not manager.broker_account_id
            or not (manager.tenant_id == ctx.tenant_id == record.tenant_id)
            or not (manager.broker_account_id == ctx.broker_account_id == record.account_id)
            or record.strategy_id not in _MIRRORED or not record.opened_by_order_id
            or record.strategy_id != (ctx.ownership_strategy_id or ctx.strategy_id)
            or not ctx.symbol or not math.isfinite(record.net_qty)):
        return
    with manager._state_lock:
        positions = manager.open_positions
        opening = record.opened_by_order_id
        matches = [label for label, pos in positions.items()
                   if pos.get("shadow_entry_order_id") == opening
                   and pos.get("tradingsymbol") == ctx.symbol
                   and pos.get("strategy_name") == record.strategy_id]
        if ctx.purpose in {"EXIT", "ADJUST"}:
            if len(matches) != 1:
                return
            label = matches[0]
            pos = positions[label]
            if ctx.side == pos["side"] or abs(record.net_qty) >= pos["quantity_units"]:
                return
            if record.net_qty == 0:
                _retire(manager, label)
                _save(manager)
                return
        elif ctx.purpose == "ENTRY" and ctx.broker_order_id == opening:
            label = ctx.position_label
            meta = manager.instrument_meta.get(label, {})
            if (not label or label in positions or matches or meta.get("symbol") != ctx.symbol
                    or not meta.get("token") or not meta.get("exchange") or not record.net_qty
                    or not math.isfinite(record.avg_open_price) or record.avg_open_price <= 0):
                return
            lot = int(meta.get("lot_size") or 0)
            if lot < 1:
                return
            pos = {
                "shadow_entry_order_id": opening, "tradingsymbol": ctx.symbol,
                "shadow_tenant": manager.tenant_id, "shadow_account": manager.broker_account_id,
                "exchange": meta["exchange"], "symboltoken": str(meta["token"]),
                "underlying": meta.get("underlying"), "strategy_name": record.strategy_id,
                "side": record.side, "lot_size": lot, "entry_price": record.avg_open_price,
                "entry_ts": (ctx.submitted_at or datetime.now(timezone.utc)).isoformat(),
                "strategy_context": dict(ctx.strategy_context or {}),
            }
        else:
            return
        if (record.net_qty < 0) != (pos["side"] == "SELL"):
            return
        units = abs(record.net_qty)
        if not float(units).is_integer():
            return
        # RiskManager and DashboardBus consume lots. The delta restart adapter
        # also needs the broker quantity in units.
        pos["quantity_units"] = int(units)
        lots = units / pos["lot_size"]
        pos["qty"] = int(lots) if lots.is_integer() else lots
        context = pos["strategy_context"]
        if record.strategy_id == "delta_strangle":
            context.update(position_qty=int(units), qty_in_lots=pos["qty"])
        else:
            context["position_qty"] = pos["qty"]
        positions[label] = pos
        _save(manager)


# Historical strangles were persisted without a broker order ID. Their exact
# entry timestamp survives in both strategy_context and the original request.
_CLOSED = """
WITH fills AS (
    SELECT t.symbol, t.strategy_id, t.side, t.qty, t.trade_time, t.trade_id,
           o.order_request_json AS request,
           (t.virtual AND t.execution_mode = 'SHADOW'
            AND m.broker_order_id IS NOT NULL AND o.status = 'TERMINAL_FILL'
            AND o.order_request_json->>'origin_execution_mode' = 'SHADOW'
            AND o.order_request_json->>'symbol' = t.symbol
            AND o.order_request_json->>'side' = t.side
            AND (o.order_request_json->>'quantity')::numeric = t.qty
            AND o.broker_response_json->>'execution_mode' = 'SHADOW'
            AND (o.broker_response_json->>'virtual')::boolean
            AND o.broker_response_json->>'status' = 'FILLED'
            AND (o.broker_response_json->>'filled_quantity')::numeric = t.qty) AS verified
    FROM trades t
    LEFT JOIN trade_processed_markers m
      ON (m.tenant_id, m.broker_account_id, m.broker_order_id) =
         (t.tenant_id, t.broker_account_id, t.trade_id)
    LEFT JOIN order_submission_outbox o
      ON (o.tenant_id, o.broker_account_id, o.broker_order_id) =
         (t.tenant_id, t.broker_account_id, t.trade_id)
     AND coalesce(o.ownership_strategy_id, o.strategy_id) = t.strategy_id
    WHERE t.tenant_id = %(tenant)s AND t.broker_account_id = %(account)s
), pairs AS (
    SELECT *, lead(verified AND request->>'purpose' = 'EXIT') OVER w AS exited,
           lead(qty) OVER w AS exit_qty, lead(side) OVER w AS exit_side,
           lead(strategy_id) OVER w AS exit_owner, lead(trade_time) OVER w AS exit_time
    FROM fills WINDOW w AS (PARTITION BY symbol ORDER BY trade_time, trade_id)
)
SELECT request->>'position_label', symbol, strategy_id, trade_id, side, qty,
       request->'strategy_context'->>'entry_time', exit_time
FROM pairs
WHERE verified AND request->>'purpose' = 'ENTRY' AND exited
  AND qty = exit_qty AND side <> exit_side AND strategy_id = exit_owner
  AND trade_time < exit_time AND exit_time <= %(checked)s
  AND request->>'position_label' = ANY(%(labels)s)
  AND EXISTS (SELECT 1 FROM execution_mode_checkpoints
              WHERE tenant_id = %(tenant)s AND broker_account_id = %(account)s
                AND runner_mode = 'SHADOW' AND phase = 'ACTIVE')
  AND NOT EXISTS (SELECT 1 FROM internal_position_records
                  WHERE tenant_id = %(tenant)s AND account_id = %(account)s AND net_qty <> 0)
  AND NOT EXISTS (SELECT 1 FROM position_ownership_ledger
                  WHERE tenant_id = %(tenant)s AND broker_account_id = %(account)s AND net_qty <> 0)
  AND NOT EXISTS (SELECT 1 FROM order_submission_outbox
                  WHERE tenant_id = %(tenant)s AND broker_account_id = %(account)s
                    AND (status IS NULL OR status NOT IN ('TERMINAL_FILL', 'TERMINAL_NON_FILL')))
  AND NOT EXISTS (SELECT 1 FROM shadow_pnl_snapshots
                  WHERE tenant_id = %(tenant)s AND broker_account_id = %(account)s
                    AND (open_positions::jsonb IS DISTINCT FROM '{}'::jsonb OR gross_exposure <> 0))
  AND EXISTS (SELECT 1 FROM shadow_pnl_snapshots
              WHERE tenant_id = %(tenant)s AND broker_account_id = %(account)s
                AND session_date = (now() AT TIME ZONE 'Asia/Kolkata')::date
                AND freshness_source = 'broker_sync_flat' AND freshness_updated_at >= now() - interval '2 minutes')
"""


def _proven_closed(positions, rows):
    matches = []
    for label, symbol, owner, opening, side, units, entry_time, _ in rows:
        pos = positions.get(label)
        if not pos or pos.get("side") != side or owner not in _MIRRORED or not opening:
            continue
        if pos.get("shadow_entry_order_id"):
            if (pos["shadow_entry_order_id"] == opening and pos.get("tradingsymbol") == symbol
                    and pos.get("strategy_name") == owner and pos.get("quantity_units") == units):
                matches.append(label)
            continue
        context = pos.get("strategy_context") or {}
        if (owner == "delta_strangle" and side == "SELL" and context.get("leg_state_version") == 1
                and pos.get("strategy_name") in (None, owner) and pos.get("tradingsymbol") in (None, symbol)
                and entry_time and context.get("entry_time") == entry_time
                and context.get("qty_in_lots") == 1 and context.get("leg_role") == symbol[-2:]
                and pos.get("lot_size") == pos.get("qty") == context.get("position_qty") == units):
            matches.append(label)
    return {label for label in matches if matches.count(label) == 1}


def try_recovery(manager, runtime):
    try:
        return recover_closed(manager, runtime)
    except Exception as exc:
        # Missing evidence must leave the risk guard in control. Never include
        # query arguments or the connection string in the service logs.
        logger.warning("shadow_stream.recovery_unavailable error=%s", type(exc).__name__)
        return 0


def recover_closed(manager, runtime):
    """Recover a missed close on restart. Never infer closure from an empty snapshot alone."""
    if (not _enabled(manager) or runtime.pnl_execution_mode != "SHADOW"
            or not manager.restored_positions or manager.open_spreads_by_underlying):
        return 0
    validate_restored_scope(manager)
    from app.data.postgres import connect_with_retry, get_control_plane_dsn
    from app.orders.position_authority_recovery import _orders_snapshot_fresh, _positions_snapshot_fresh

    tenant, account = manager.tenant_id, manager.broker_account_id
    runner = runtime.hub.get_runner(account)
    if (not tenant or not account or not runner or runner.runtime_mode != "SHADOW"
            or not runner.is_running or runner.mode_transition_reason
            or runtime.order_lifecycle.has_pending_account(account)):
        return 0
    ok, _, positions_at = _positions_snapshot_fresh(runtime.state_store, account)
    orders_ok, _, orders_at = _orders_snapshot_fresh(runtime.state_store, account)
    if (not ok or not orders_ok or not positions_at or not orders_at
            or max(orders_at, positions_at) > datetime.now(timezone.utc)
            or not manager._state_store_positions_flat_for_account(runtime)
            or not manager._state_store_orders_flat_for_account(runtime)):
        return 0
    with manager._state_lock:
        candidates = {k: dict(v) for k, v in manager.restored_positions.items()
                      if v == manager.open_positions.get(k)}
    if not candidates:
        return 0
    with connect_with_retry(get_control_plane_dsn(), autocommit=False) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cur.execute(_CLOSED, dict(tenant=tenant, account=account, labels=list(candidates),
                                  checked=min(orders_at, positions_at)))
        closed = _proven_closed(candidates, cur.fetchall())
    if not closed or runtime.order_lifecycle.has_pending_account(account):
        return 0
    with manager._state_lock:
        if any(manager.open_positions.get(k) != candidates[k] for k in closed):
            return 0
        for label in closed:
            _retire(manager, label)
        _save(manager)
    logger.info("shadow_stream.confirmed_closed_positions count=%d", len(closed))
    return len(closed)
