"""
Tenant-facing APIs.

All endpoints require authenticated admin/user context plus an entitlement-backed
TenantContext. Client-supplied tenant selectors may only choose from the caller's
server-authorized tenant scope.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.dashboard.auth import TenantContext, get_admin_context, get_tenant_context
from app.tenants.firestore_client import (
    get_broker_accounts_for_tenant,
    get_broker_account,
)
from app.hub.runtime import get_hub_runtime
from app.data.bq_persister import fetch_trades_for_tenant
from app.core.dashboard_bus import dashboard_bus
from app.core.identifiers import BrokerAccountId, StrategyId
from app.core.logging_utils import log_event
from app.core.lot_size import lot_size_for_symbol, qty_to_lots
from app.pnl.pnl_engine import PnLEngine
from app.pnl.types import PnLSnapshot

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/tenant",
    tags=["tenant"],
    dependencies=[Depends(get_admin_context)],
)


def _coerce_int(value: Any) -> int:
    try:
        if value is None:
            return 0
        return int(float(value))
    except Exception:
        return 0


def _coerce_float(value: Any) -> float:
    try:
        if value is None:
            return 0.0
        return float(value)
    except Exception:
        return 0.0


_PRESENT_SENTINEL = object()


def _first_present(obj: Any, *keys: str) -> Any:
    """Return the value of the first key that is present (not missing and not
    None) on ``obj``. Crucially, an explicit numeric zero counts as "present"
    -- unlike ``a or b`` which skips falsy zeros and silently falls through to
    the next key.

    Issue #204 (Codex #3): the avg_price normalization used to be
    ``row.get('avg_price') or ... or row.get('entry_price')``. A row that
    explicitly contained the corrupt ``avg_price=0`` plus a non-zero
    ``entry_price`` then fell through to entry_price, hiding the corrupt
    avg_price from the avg_price=0 dashboard defence below. This helper
    preserves the explicit zero.
    """
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
        return None
    for key in keys:
        val = getattr(obj, key, _PRESENT_SENTINEL)
        if val is not _PRESENT_SENTINEL and val is not None:
            return val
    return None


def _normalize_position_view(pos: Any) -> dict[str, Any]:
    if isinstance(pos, dict):
        row = dict(pos)
        symbol = str(
            row.get("symbol")
            or row.get("tradingsymbol")
            or row.get("trading_symbol")
            or ""
        ).strip()
        token = (
            row.get("symboltoken")
            or row.get("token")
            or row.get("instrument_token")
        )
        qty = _coerce_int(
            row.get("quantity", row.get("qty", row.get("net_qty", row.get("netqty"))))
        )
        avg_price = _coerce_float(
            _first_present(
                row,
                "avg_price",
                "avgPrice",
                "average_price",
                "avgprice",
                "entry_price",
            )
        )
        entry_price = _coerce_float(
            _first_present(
                row,
                "entry_price",
                "entryPrice",
                "avg_price",
                "avgPrice",
                "average_price",
                "avgprice",
            )
        )
        entry_ts = row.get("entry_ts") or row.get("entryTs") or row.get("entry_ts_utc")
        product_type = (
            row.get("product_type")
            or row.get("productType")
            or row.get("producttype")
            or ""
        )
    else:
        symbol = str(
            getattr(pos, "symbol", None)
            or getattr(pos, "tradingsymbol", None)
            or getattr(pos, "trading_symbol", None)
            or ""
        ).strip()
        token = (
            getattr(pos, "symboltoken", None)
            or getattr(pos, "token", None)
            or getattr(pos, "instrument_token", None)
            or getattr(pos, "symbol_token", None)
        )
        qty = _coerce_int(
            getattr(pos, "quantity", None)
            or getattr(pos, "qty", None)
            or getattr(pos, "net_qty", None)
        )
        avg_price = _coerce_float(
            _first_present(
                pos,
                "avg_price",
                "avgPrice",
                "average_price",
                "avgprice",
                "entry_price",
            )
        )
        entry_price = _coerce_float(
            _first_present(
                pos,
                "entry_price",
                "entryPrice",
                "avg_price",
                "avgPrice",
                "average_price",
                "avgprice",
            )
        )
        entry_ts = (
            getattr(pos, "entry_ts", None)
            or getattr(pos, "entryTs", None)
            or getattr(pos, "entry_ts_utc", None)
        )
        product_type = getattr(pos, "product_type", "")
        if hasattr(product_type, "value"):
            product_type = product_type.value
        product_type = str(product_type or "")

    token_text = str(token).strip() if token not in (None, "") else None
    tick = dashboard_bus.get_last_tick_for_instrument(
        symbol=symbol or None,
        token=token_text,
    )
    if tick is None and symbol:
        tick = dashboard_bus.get_last_tick(symbol)
    try:
        ltp = float(tick["price"]) if tick is not None else None
    except (KeyError, TypeError, ValueError):
        ltp = None
    mark_ts = tick.get("ts") if tick is not None else None

    side = "BUY" if qty > 0 else "SELL" if qty < 0 else ""
    lot_size = lot_size_for_symbol(symbol)
    qty_lots = qty_to_lots(qty, symbol)
    # Issue #204: refuse to compute Unrealized PnL when avg_price <= 0 on an
    # OPEN row. Computing (ltp - 0) * qty would book the contract's full
    # notional as paper profit -- the canonical 2026-05-08 NIFTY24250CE
    # incident (₹9,828 = 151.20 × 65 with avg_price=0). Emit a structured
    # ALERT so the upstream desync (corrupted internal_position_records)
    # is observable instead of silently rendered as fake unrealised gain.
    if qty != 0 and avg_price <= 0.0:
        if ltp is not None:
            log_event(
                logger,
                event_type="POSITION_VIEW_AVG_PRICE_INVALID",
                message=(
                    "Position has non-zero qty but avg_price<=0; refusing to "
                    "compute Unrealized PnL (would render full notional as "
                    "fake profit)."
                ),
                level=logging.WARNING,
                instrument=symbol,
                qty=qty,
                avg_price=avg_price,
                ltp=ltp,
                product_type=str(product_type or ""),
            )
        unrealized_pnl = None
    elif ltp is not None:
        unrealized_pnl = round((ltp - avg_price) * qty, 2)
    else:
        unrealized_pnl = None

    return {
        "symbol": symbol,
        "token": token_text,
        "quantity": qty,
        "net_qty": qty,
        "qty_lots": qty_lots,
        "lot_size": lot_size,
        "avg_price": avg_price,
        "entry_price": entry_price,
        "entry_ts": entry_ts,
        "product_type": product_type,
        "side": side,
        "ltp": ltp,
        "mark_ts": mark_ts.isoformat() if isinstance(mark_ts, datetime) else mark_ts,
        "unrealized_pnl": unrealized_pnl,
    }


def _build_live_account_mark_snapshot(positions: list[Any]) -> dict[str, Any]:
    """Aggregate per-position marks into account-level totals.

    Issue #204 Codex P2 #1: when a row has qty != 0 + LTP known + avg_price
    invalid, ``_normalize_position_view`` correctly returns
    ``unrealized_pnl=None`` to suppress the fake-profit display. The caller
    of this snapshot must NOT silently coalesce that None to 0 in the
    aggregate -- that would hide the desync at the account/strategy total.
    Instead we count those rows in ``invalid_marks_count`` and skip them
    from the unrealised total, so the PnL endpoint can surface the count
    to operators.
    """
    unrealized_total = 0.0
    gross_exposure = 0.0
    invalid_marks_count = 0
    for pos in positions:
        view = _normalize_position_view(pos)
        qty = int(view["quantity"] or 0)
        if qty == 0:
            continue
        mark_price = view["ltp"]
        unrealized = view["unrealized_pnl"]
        if mark_price is not None:
            if unrealized is None:
                # avg_price<=0 defence already fired (POSITION_VIEW_AVG_PRICE_INVALID
                # WARNING was emitted). Surface the count here so the API
                # response can flag the desync rather than silently zero it.
                invalid_marks_count += 1
            else:
                unrealized_total += float(unrealized)
        gross_exposure += abs(qty) * float(
            mark_price if mark_price is not None else view["avg_price"]
        )
    return {
        "unrealized_pnl": round(unrealized_total, 2),
        "gross_exposure": round(gross_exposure, 2),
        "invalid_marks_count": invalid_marks_count,
    }


def _account_allowed_for_context(account: Any, ctx: TenantContext) -> bool:
    if account is None:
        return False
    account_tenant_id = str(getattr(account, "tenant_id", "") or "").strip()
    if account_tenant_id != str(ctx.tenant_id):
        return False
    if not ctx.broker_account_ids:
        return True
    account_id = str(getattr(account, "broker_account_id", "") or "").strip()
    return bool(account_id and account_id in ctx.broker_account_ids)


def _filter_accounts_for_context(accounts: list[Any], ctx: TenantContext) -> list[Any]:
    if not ctx.broker_account_ids:
        return list(accounts)
    filtered: list[Any] = []
    for account in accounts:
        account_id = str(
            getattr(account, "broker_account_id", None)
            or (account.get("broker_account_id") if isinstance(account, dict) else "")
            or ""
        ).strip()
        if account_id and account_id in ctx.broker_account_ids:
            filtered.append(account)
    return filtered


def _filter_trades_for_context(trades: list[Any], ctx: TenantContext) -> list[Any]:
    if not ctx.broker_account_ids:
        return list(trades)
    filtered: list[Any] = []
    for trade in trades:
        broker_account_id = str(
            getattr(trade, "broker_account_id", None)
            or (trade.get("broker_account_id") if isinstance(trade, dict) else "")
            or ""
        ).strip()
        if broker_account_id and broker_account_id in ctx.broker_account_ids:
            filtered.append(trade)
    return filtered


# List broker accounts for the current tenant.
@router.get("/me/accounts")
async def list_my_accounts(
    ctx: TenantContext = Depends(get_tenant_context),
):
    """
    Return broker accounts belonging to the current tenant.
    """
    accounts = _filter_accounts_for_context(get_broker_accounts_for_tenant(ctx.tenant_id), ctx)
    return {"tenant_id": ctx.tenant_id, "accounts": accounts}


# Return balance for a tenant's broker account.
@router.get("/me/accounts/{broker_account_id}/balance")
async def get_account_balance(
    broker_account_id: BrokerAccountId,
    ctx: TenantContext = Depends(get_tenant_context),
):
    account = get_broker_account(broker_account_id)
    if not _account_allowed_for_context(account, ctx):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broker account not found for this tenant.",
        )

    runtime = get_hub_runtime()
    balance = runtime.state_store.get_balance(broker_account_id)
    return {
        "tenant_id": ctx.tenant_id,
        "broker_account_id": broker_account_id,
        "balance": balance,
    }


# Return normalized open positions for a tenant's broker account.
@router.get("/me/accounts/{broker_account_id}/positions")
async def get_account_positions(
    broker_account_id: BrokerAccountId,
    ctx: TenantContext = Depends(get_tenant_context),
):
    account = get_broker_account(broker_account_id)
    if not _account_allowed_for_context(account, ctx):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broker account not found for this tenant.",
        )

    runtime = get_hub_runtime()
    positions = runtime.state_store.get_positions(broker_account_id)
    normalized = []
    for pos in positions:
        row = dict(pos) if isinstance(pos, dict) else {}
        row.update(_normalize_position_view(pos))
        normalized.append(row)
    return {
        "tenant_id": ctx.tenant_id,
        "broker_account_id": broker_account_id,
        "positions": normalized,
    }


# Return order history for a tenant's broker account.
@router.get("/me/accounts/{broker_account_id}/orders")
async def get_account_orders(
    broker_account_id: BrokerAccountId,
    ctx: TenantContext = Depends(get_tenant_context),
):
    account = get_broker_account(broker_account_id)
    if not _account_allowed_for_context(account, ctx):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broker account not found for this tenant.",
        )

    runtime = get_hub_runtime()
    orders = runtime.state_store.get_order_snapshot(broker_account_id)
    if not orders:
        orders = runtime.state_store.get_orders(broker_account_id)
    return {
        "tenant_id": ctx.tenant_id,
        "broker_account_id": broker_account_id,
        "orders": orders,
    }


# Return PnL snapshot for a tenant's broker account and optional strategy.
@router.get("/me/accounts/{broker_account_id}/pnl")
async def get_account_pnl(
    broker_account_id: BrokerAccountId,
    strategy_id: Optional[StrategyId] = Query(default=None, alias="strategy_id"),
    ctx: TenantContext = Depends(get_tenant_context),
):
    account = get_broker_account(broker_account_id)
    if not _account_allowed_for_context(account, ctx):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broker account not found for this tenant.",
        )

    runtime = get_hub_runtime()
    pnl_engine: PnLEngine = runtime.pnl_engine
    positions = runtime.state_store.get_positions(broker_account_id)
    live_mark = _build_live_account_mark_snapshot(positions)
    now = datetime.now(timezone.utc)

    # Strategy-specific snapshot when requested.
    if strategy_id:
        snapshot: Optional[PnLSnapshot] = pnl_engine.get_snapshot(
            tenant_id=ctx.tenant_id,
            broker_account_id=broker_account_id,
            strategy_id=strategy_id,
        )
        if snapshot is not None:
            mark_source = str(snapshot.freshness_source or "").strip().lower()
            unrealized_pnl = (
                float(snapshot.unrealized_pnl or 0.0)
                if mark_source == "mark_update"
                else float(live_mark["unrealized_pnl"])
            )
            gross_exposure = (
                float(snapshot.gross_exposure or 0.0)
                if mark_source == "mark_update"
                else float(live_mark["gross_exposure"])
            )
            # Use display-corrected realized PnL that subtracts open-position
            # cash-flow contributions (sell proceeds of uncovered shorts are
            # booked by the cash-flow ledger but are not true realized P&L).
            display_realized = pnl_engine.get_display_realized_pnl(
                tenant_id=ctx.tenant_id,
                broker_account_id=broker_account_id,
                strategy_id=strategy_id,
            )
            if display_realized is None:
                display_realized = float(snapshot.realized_pnl or 0.0)
            return {
                "tenant_id": ctx.tenant_id,
                "broker_account_id": broker_account_id,
                "strategy_id": strategy_id,
                "pnl": {
                    "realized_pnl": round(display_realized, 2),
                    "unrealized_pnl": round(unrealized_pnl, 2),
                    "gross_exposure": round(gross_exposure, 2),
                    "as_of": (snapshot.as_of or now).isoformat(),
                    "session_date": (
                        snapshot.session_date.isoformat()
                        if snapshot.session_date is not None
                        else None
                    ),
                    "invalid_marks_count": int(
                        live_mark.get("invalid_marks_count", 0)
                    ),
                },
                "strategy_unknown": False,
            }
        # No snapshot for this strategy. Do NOT silently aggregate other
        # strategies' realized PnL into this one (would mislabel it). Instead
        # return live unrealized + gross_exposure from the broker positions
        # cache so the page is never blank when positions exist, and flag the
        # response so the UI can surface a hint.
        return {
            "tenant_id": ctx.tenant_id,
            "broker_account_id": broker_account_id,
            "strategy_id": strategy_id,
            "pnl": {
                "realized_pnl": 0.0,
                "unrealized_pnl": float(live_mark["unrealized_pnl"]),
                "gross_exposure": float(live_mark["gross_exposure"]),
                "as_of": now.isoformat(),
                "session_date": None,
                "invalid_marks_count": int(
                    live_mark.get("invalid_marks_count", 0)
                ),
            },
            "strategy_unknown": True,
        }

    # Account-level aggregate: combine realized PnL snapshots with live position marks.
    # Use display-corrected realized so per-strategy open-position cash-flow
    # contributions are removed before summing (matches strategy-scoped path).
    display_realized_account = pnl_engine.get_display_realized_pnl_account(
        tenant_id=ctx.tenant_id,
        broker_account_id=broker_account_id,
    )

    return {
        "tenant_id": ctx.tenant_id,
        "broker_account_id": broker_account_id,
        "strategy_id": strategy_id,
        "pnl": {
            "realized_pnl": round(display_realized_account, 2),
            "unrealized_pnl": float(live_mark["unrealized_pnl"]),
            "gross_exposure": float(live_mark["gross_exposure"]),
            "as_of": now.isoformat(),
            "session_date": None,
            "invalid_marks_count": int(
                live_mark.get("invalid_marks_count", 0)
            ),
        },
        "strategy_unknown": False,
    }


# Return strategy_ids that actually have PnL snapshots for this account.
# Drives the PnL page strategy dropdown; replaces reliance on the operator-
# managed broker_accounts.default_strategies field, which goes stale as
# real strategies are added/removed.
@router.get("/me/accounts/{broker_account_id}/strategies")
async def list_account_strategies(
    broker_account_id: BrokerAccountId,
    ctx: TenantContext = Depends(get_tenant_context),
):
    account = get_broker_account(broker_account_id)
    if not _account_allowed_for_context(account, ctx):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broker account not found for this tenant.",
        )

    runtime = get_hub_runtime()
    pnl_engine: PnLEngine = runtime.pnl_engine
    strategies = pnl_engine.list_account_strategies(
        tenant_id=ctx.tenant_id,
        broker_account_id=broker_account_id,
    )
    return {
        "tenant_id": ctx.tenant_id,
        "broker_account_id": broker_account_id,
        "strategies": [str(s) for s in strategies],
    }


# Return recent trades for the tenant, optionally filtered.
@router.get("/me/trades")
async def get_my_trades(
    ctx: TenantContext = Depends(get_tenant_context),
    broker_account_id: Optional[BrokerAccountId] = Query(default=None),
    from_time: Optional[datetime] = Query(default=None),
    to_time: Optional[datetime] = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
):
    """
    Return recent trades for the current tenant, optionally filtered by
    broker_account_id and time window.
    """
    if broker_account_id is not None and ctx.broker_account_ids and str(broker_account_id) not in ctx.broker_account_ids:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broker account not found for this tenant.",
        )
    trades = fetch_trades_for_tenant(
        tenant_id=ctx.tenant_id,
        broker_account_id=broker_account_id,
        start_time=from_time,
        end_time=to_time,
        limit=limit,
    )
    scoped_trades = _filter_trades_for_context(trades, ctx)
    return {
        "tenant_id": ctx.tenant_id,
        "count": len(scoped_trades),
        "trades": scoped_trades,
    }


__all__ = ["router"]
