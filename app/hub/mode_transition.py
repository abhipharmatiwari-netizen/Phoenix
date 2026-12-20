"""Read-only checks for in-process execution mode changes."""

from datetime import datetime, timezone
import math

from app.brokers.angel_client import AngelBrokerClient
from app.brokers.execution import AngelExecutionAdapter, ShadowExecutionAdapter
from app.brokers.shadow_client import ShadowBrokerClient
from app.core.execution_mode import mixed_shadow, process_trade_mode
from app.orders.position_authority_recovery import _orders_snapshot_fresh, _positions_snapshot_fresh


def adapter_error(runner) -> str | None:
    """Validate the actual transport, including the client the port wraps."""
    mode = runner.runtime_mode
    process = process_trade_mode()
    if (process == "SHADOW" and mode != "SHADOW") or (mode == "LIVE" and process != "LIVE"):
        return "execution_process_conflict"
    if mode == "PAPER":
        return None
    expected = {
        "LIVE": (AngelBrokerClient, AngelExecutionAdapter),
        "SHADOW": (ShadowBrokerClient, ShadowExecutionAdapter),
    }.get(mode)
    if expected is None:
        return "execution_mode_unknown"
    client = runner._broker_client
    port = runner._execution_port
    if (type(client) is not expected[0] or type(port) is not expected[1]
            or port.broker_client is not client):
        return "execution_adapter_conflict"
    account = getattr(client, "_account", None)
    if (getattr(account, "tenant_id", None) != runner.tenant_id
            or getattr(account, "broker_account_id", None) != runner.broker_account_id):
        return "execution_account_conflict"
    return None


def snapshot_blocker(runner, *, leaving_shadow: bool = False) -> str | None:
    """Old account snapshots must never qualify a newly constructed runner."""
    if not runner.is_running or not runner.has_ever_synced_balance:
        return "runner_not_ready"
    if not runner.transition_snapshots_ready:
        return "awaiting_new_snapshots"
    account = runner.broker_account_id
    store = runner._state_store
    now = datetime.now(timezone.utc)
    for check in (_positions_snapshot_fresh, _orders_snapshot_fresh):
        ok, reason, checked = check(store, account)
        if not ok or checked is None or checked > now:
            return reason or "invalid_snapshot_time"
    if store.get_orders(account):
        return "active_broker_orders"
    for pos in store.get_positions(account):
        quantity = float(pos.quantity)
        if not math.isfinite(quantity):
            return "invalid_position_quantity"
        if not quantity:
            continue
        if (leaving_shadow and runner.runtime_mode == "SHADOW"
                and pos.virtual is True and pos.execution_mode == "SHADOW"):
            continue
        return "open_or_unverified_position"
    return None


def account_blocker(runtime, runner, *, leaving_shadow: bool = False, clearing=None) -> str | None:
    """Check order intent, ownership and strategy state before admitting entries."""
    from app.core.position_flat_registry import position_flat_registry
    from app.core.position_state import PositionState

    account = runner.broker_account_id
    tenant = runner.tenant_id
    lifecycle = runtime.order_lifecycle
    if lifecycle.has_pending_account(account):
        return "pending_lifecycle_order"
    if runtime.order_submission_outbox.has_active_submissions(account):
        return "unresolved_outbox"
    if runtime.position_trailing_lock_engine.has_unresolved_protection(tenant, account):
        return "unresolved_trailing_protection"
    if not mixed_shadow(runner.runtime_mode):
        pnl = getattr(runtime, "pnl_engine", None)
        if pnl is not None:
            reason = pnl.flat_handoff_blocker(tenant, account)
            if reason:
                return reason
        if getattr(getattr(runtime, "settings", None), "profit_lock_enabled", False):
            reason = runtime.profit_lock_manager.handoff_blocker(
                tenant, account, target=getattr(runtime.settings, "profit_daily_target", None),
            )
            if reason:
                return reason
    if runtime.position_ownership_store.has_unsettled_account(
        tenant_id=tenant, broker_account_id=account, pending_only=leaving_shadow,
    ):
        return "unresolved_position_ownership"
    verified_virtual = set()
    opening_ids = set()
    for record in lifecycle.list_position_records():
        if record.account_id != account:
            continue
        if record.tenant_id != tenant:
            return "lifecycle_tenant_conflict"
        if record.position_state in (PositionState.FLAT, PositionState.NONE) and not record.net_qty:
            continue
        if clearing is not None:
            # One audited clear per generation. Other confirmed virtual
            # holdings still block normal admission until individually cleared.
            identity = lifecycle.virtual_entry_identity(record)
            if identity is None or identity[0] in opening_ids:
                return "unresolved_position_record"
            opening_ids.add(identity[0])
            verified_virtual.add(identity)
            continue
        if leaving_shadow and lifecycle.is_virtual_entry(record):
            continue
        return "unresolved_position_record"
    if clearing is not None and lifecycle.virtual_entry_identity(clearing) not in verified_virtual:
        return "unverified_virtual_handoff"
    if not leaving_shadow and position_flat_registry.has_account_exposure(
        tenant, account, verified_virtual=verified_virtual,
    ):
        return "unresolved_strategy_or_risk_state"
    return None


def virtual_clear_blocker(runtime, runner, prior) -> str | None:
    """An audited clear can release only an identified SHADOW generation."""
    if (runner is None or runner.tenant_id != prior.tenant_id
            or runner.broker_account_id != prior.account_id or runner.runtime_mode != "LIVE"
            or not runner.mode_transition_reason or not runtime.order_lifecycle.is_virtual_entry(prior)):
        return "unverified_virtual_handoff"
    return (adapter_error(runner) or snapshot_blocker(runner)
            or account_blocker(runtime, runner, clearing=prior))
