"""Read-only, tenant-scoped evidence. No broker I/O or raw identifiers in the payload."""
import math
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.core.execution_mode import process_trade_mode
from app.core.quote_freshness import threshold_for_class
from app.hub.mode_transition import adapter_error
from app.orders.position_authority_recovery import _positions_snapshot_fresh
from app.risk.account_loss_guard import account_loss_guard

_MODES = {"SHADOW", "LIVE", "PAPER"}
_IST = ZoneInfo("Asia/Kolkata")


def _amount(value):
    return round(value, 2) if isinstance(value, (float, int)) and math.isfinite(value) else None


def _account(runtime, runner, bus, now):
    account, tenant = runner.broker_account_id, runner.tenant_id
    mode = runner.runtime_mode if runner.runtime_mode in _MODES else "UNKNOWN"
    row = {"account_mode": mode, "destination": "UNVERIFIED", "valuation": "unavailable"}
    if mode not in {"SHADOW", "LIVE"} or adapter_error(runner):
        row["valuation"] = "adapter_conflict"
        return row
    row["destination"] = "VIRTUAL" if mode == "SHADOW" else "BROKER"
    if runner.mode_transition_reason or not runner.is_running:
        row["valuation"] = "runner_on_hold"
        return row
    if getattr(runtime, "pnl_execution_mode", None) != mode:
        row["valuation"] = "pnl_mode_conflict"
        return row
    row["decisions"] = runtime.order_router.decision_summary.read(tenant, account, mode)
    snap = account_loss_guard.get_snapshot(tenant_id=tenant, broker_account_id=account)
    if not snap or snap.execution_mode != mode:
        row["valuation"] = "risk_snapshot_unavailable"
        return row
    row.update(
        assessed_at=snap.updated_at.isoformat(), max_daily_loss=_amount(snap.max_daily_loss),
        max_drawdown=_amount(snap.max_intraday_drawdown), kill_active=snap.kill_switch_activated,
    )
    if snap.updated_at.astimezone(_IST).date() != now.astimezone(_IST).date() or snap.updated_at > now:
        row["valuation"] = "risk_snapshot_expired"
        return row
    row.update(realized=_amount(snap.daily_realized_pnl), realized_peak=_amount(snap.realized_peak),
               total_peak=_amount(snap.total_peak))
    fresh, _, ts = _positions_snapshot_fresh(runtime.state_store, account)
    if not fresh or not ts or ts > now:
        row["valuation"] = "positions_unverified"
        return row
    positions = [p for p in runtime.state_store.get_positions(account) if p.quantity]
    ages = []
    row["positions"] = len(positions)
    row["quote_source"] = "contract_ltp" if positions else "flat"
    for pos in positions:
        if pos.execution_mode != mode or pos.virtual is not (mode == "SHADOW"):
            row["valuation"] = "position_mode_conflict"
            return row
        tick, reason = bus.get_fresh_contract_tick(symbol=pos.symbol, as_of=now)
        if tick is None:
            row["valuation"] = reason if reason in {
                "future_quote", "stale_quote", "invalid_price", "missing_quote", "symbol_mismatch",
                "token_mismatch", "invalid_timestamp", "missing_symbol", "invalid_freshness_threshold",
            } else "unavailable"
            return row
        ages.append((now - tick["ts"]).total_seconds())
    row["oldest_quote_seconds"] = round(max(ages), 2) if ages else None
    limit = threshold_for_class("PNL")
    if positions and (not math.isfinite(limit) or limit <= 0 or (now - snap.updated_at).total_seconds() > limit):
        row["valuation"] = "risk_snapshot_expired"
        return row
    total, unrealized = _amount(snap.daily_total_pnl), _amount(snap.unrealized_pnl)
    if total is None or unrealized is None or row["realized"] is None:
        return row
    if abs(total - row["realized"] - unrealized) > 0.011 or (not positions and unrealized != 0):
        row["valuation"] = "valuation_pending"
        return row
    row.update(total=total, unrealized=unrealized, valuation="marked" if positions else "flat")
    return row


def execution_evidence(runtime, bus, ctx, tenant):
    mode = process_trade_mode()
    rows = []
    for account in sorted(runtime.hub.list_runner_ids()):
        if not ctx.can_access_broker_account(account):
            continue
        runner = runtime.hub.get_runner(account)
        if not runner or runner.tenant_id != tenant or runner.broker_account_id != account:
            continue
        try:
            row = _account(runtime, runner, bus, datetime.now(UTC))
            if runtime.hub.get_runner(account) is not runner or runner.mode_transition_reason:
                row = {"valuation": "runner_on_hold"}
        except Exception:
            row = {"valuation": "unavailable"}
        rows.append(row)
    return {"process_mode": mode if mode in _MODES else "UNKNOWN",
            "observed_at": datetime.now(UTC).isoformat(), "accounts": rows}
