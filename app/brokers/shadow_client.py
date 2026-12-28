"""
Shadow broker adapter.

Provides execution-time simulation without calling real broker APIs.
Fills are computed from dashboard LTP with configurable latency/slippage.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import threading
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

from app.brokers.base import (
    Balance,
    BrokerClient,
    OrderRequest,
    OrderResponse,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    ProductType,
    TimeInForce,
)
from app.brokers.positions_types import PositionsFetchResult, PositionsStatus
from app.brokers.shadow_execution import Pricing, eligible, execution_price, valid_terms
from app.core.amounts import amount_at_least
from app.core.clock import IClock, SystemClock
from app.core.dashboard_bus import dashboard_bus
from app.core.execution_mode import shadow_state_dir
from app.tenants.models import BrokerAccountModel

logger = logging.getLogger(__name__)


def _parse_int_env(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name, str(default))
    try:
        return max(minimum, int(float(raw)))
    except (TypeError, ValueError, OverflowError):
        return int(default)


def _parse_float_env(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.getenv(name, str(default))
    try:
        number = float(raw)
        return max(minimum, number) if math.isfinite(number) else float(default)
    except (TypeError, ValueError):
        return float(default)


def _clamp_probability(value: object, *, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed < 0:
        return 0.0
    if parsed > 1:
        return 1.0
    return parsed


_IST = timezone(timedelta(hours=5, minutes=30))


@dataclass
class _Remainder:
    due: datetime
    token: Optional[str]
    fee_per_unit: float
    fee_per_order: float
    lot: int
    pricing: Pricing
    limit: float | None
    stop: float | None
    triggered: bool
    reduce_only: bool
    first_qty: int
    delay_ms: int
    reserved: float
    strategy_id: str | None
    kind: str | None
    turnover_bps: float = 0.0


def _safe_float(value: object) -> Optional[float]:
    try:
        if value is None:
            return None
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _safe_positive_float(value: object) -> Optional[float]:
    parsed = _safe_float(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _safe_int(value: object, *, minimum: int = 0) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return minimum
    return max(minimum, parsed)


class ShadowSnapshotError(ValueError):
    """The persisted virtual book cannot be trusted for this account."""


class ShadowBrokerClient(BrokerClient):
    """
    Broker adapter for SHADOW runtime mode.

    Key invariants:
    - Never performs outbound broker API calls.
    - Prices virtual fills from a fresh touch or disclosed LTP fallback.
    - Persists virtual order/position state for restart warm start.
    """

    def __init__(self, account: BrokerAccountModel, *, clock: Optional[IClock] = None) -> None:
        self._account = account
        self._clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._orders: dict[str, OrderStatus] = {}
        self._remainders: dict[str, _Remainder] = {}
        self._order_sequence = 0
        self._positions: dict[str, Position] = {}
        self._margin: dict[str, float] = {}
        self._orders_submitted = 0
        self._orders_filled = 0
        self._orders_rejected = 0
        self._fills_partial = 0
        self._fills_full = 0
        self._gross_realized_pnl = 0.0
        self._fees_total = 0.0
        self._started_at = self._clock.now_utc().isoformat()

        self._virtual_balance_base = _parse_float_env(
            "SHADOW_INITIAL_BALANCE", 1_00_00_000.0, minimum=0.0
        )
        self._latency_ms = _parse_int_env("SHADOW_FILL_LATENCY_MS", 150, minimum=0)
        self._slippage_bps = _parse_float_env(
            "SHADOW_SLIPPAGE_BPS", 2.5, minimum=0.0
        )
        self._slippage_abs = _parse_float_env(
            "SHADOW_SLIPPAGE_ABS", 0.0, minimum=0.0
        )
        self._slippage_min_ticks = _parse_int_env(
            "SHADOW_SLIPPAGE_MIN_TICKS", 1, minimum=0
        )
        self._tick_size = _parse_float_env("SHADOW_TICK_SIZE", 0.05, minimum=0.0001)
        self._pricing = Pricing(
            self._tick_size, self._slippage_bps, self._slippage_abs, self._slippage_min_ticks,
            _parse_float_env("SHADOW_FALLBACK_SPREAD_TICKS", 0),
            _parse_float_env("SHADOW_IMPACT_TICKS_PER_LOT", 1),
            _parse_int_env("SHADOW_FALLBACK_DEPTH_UNITS", 0),
        )
        self._partial_fill_prob = _clamp_probability(
            os.getenv("SHADOW_PARTIAL_FILL_PROB", "0.0"),
            default=0.0,
        )
        self._partial_delay_ms = min(_parse_int_env("SHADOW_PARTIAL_FILL_DELAY_MS", 1000), 86_400_000)
        self._max_ltp_age_seconds = _parse_float_env(
            "SHADOW_MAX_LTP_AGE_SECONDS", 120.0, minimum=0.0
        )
        self._turnover_bps = float(os.getenv("SHADOW_TURNOVER_FEE_BPS", "0"))
        if not math.isfinite(self._turnover_bps) or not 0 <= self._turnover_bps <= 10000:
            raise ValueError("Invalid SHADOW_TURNOVER_FEE_BPS")
        self._fee_per_order = _parse_float_env(
            "SHADOW_FEE_PER_ORDER", 0.0, minimum=0.0
        )
        self._fee_per_unit = _parse_float_env(
            "SHADOW_FEE_PER_UNIT", 0.0, minimum=0.0
        )

        self._fill_seed = (os.getenv("SHADOW_RNG_SEED") or "").strip()
        self._rng = random.Random()

        state_dir = shadow_state_dir()
        account_key = str(self._account.broker_account_id or "default")
        safe_key = "".join(
            ch if (ch.isalnum() or ch in {"_", "-", "."}) else "_"
            for ch in account_key
        )
        self._state_path = state_dir / f"{safe_key}.json"
        self.snapshot_verified = True
        self._load_state()

    async def login(self) -> None:
        logger.info(
            "ShadowBrokerClient login noop for broker_account_id=%s execution_mode=SHADOW broker_call_blocked=true",
            self._account.broker_account_id,
        )

    async def get_balance(self) -> Balance:
        with self._lock:
            self._advance_orders()
            return self._balance()

    def _balance(self) -> Balance:
        total = self._virtual_balance_base + self._gross_realized_pnl - self._fees_total
        utilized = sum(self._margin.values()) + sum(p.reserved for p in self._remainders.values())
        return Balance(available=total - utilized, utilized=utilized, total=total)

    async def get_positions(self) -> PositionsFetchResult:
        with self._lock:
            self._advance_orders()
            positions = [replace(position) for position in self._positions.values()]
        return PositionsFetchResult(
            status=PositionsStatus.OK,
            positions=positions,
            reason="ok",
        )

    async def get_orders(self) -> list[OrderStatus]:
        with self._lock:
            self._advance_orders()
            rows = sorted(
                self._orders.values(),
                key=lambda row: (str(row.updated_at or ""), str(row.order_id or "")),
            )
            return [replace(row) for row in rows]

    async def place_order(self, request: OrderRequest) -> OrderResponse:
        if not self.snapshot_verified:
            return OrderResponse(broker_order_id="", status="REJECTED", message="unverified_shadow_snapshot",
                                 execution_mode="SHADOW", virtual=True)
        with self._lock:
            self._orders_submitted += 1
        if self._latency_ms > 0:
            await asyncio.sleep(self._latency_ms / 1000.0)

        with self._lock:
            if not self.snapshot_verified:
                return self._reject("unverified_shadow_snapshot")
            self._advance_orders()
            return self._place_virtual(request)

    def _quote(self, symbol: str, token: str | None, now: datetime):
        return dashboard_bus.get_fresh_contract_tick(
            symbol=symbol, token=token, as_of=now, max_age_seconds=self._max_ltp_age_seconds,
        )

    def _reject(self, reason: str, **details) -> OrderResponse:
        self._orders_rejected += 1
        logger.warning("shadow_fill_rejected reason=%s execution_mode=SHADOW broker_call_blocked=true", reason)
        return OrderResponse(
            broker_order_id="", status="REJECTED", message="shadow_" + reason,
            execution_mode="SHADOW", virtual=True,
            details={"execution_mode": "SHADOW", "broker_call_blocked": True, **details, "reason": reason},
        )

    def _place_virtual(self, request: OrderRequest) -> OrderResponse:
        qty = request.quantity
        if type(qty) is not int or qty <= 0:
            return self._reject("invalid_quantity")
        try:
            side = OrderSide(request.side)
            kind = OrderType(request.order_type)
            tif = TimeInForce(request.time_in_force)
            product = ProductType(request.product_type)
        except ValueError:
            return self._reject("invalid_order_terms")
        limit = _safe_positive_float(request.limit_price) if kind in (OrderType.LIMIT, OrderType.SL) else None
        stop = _safe_positive_float(request.stop_price) if kind in (OrderType.SL, OrderType.SLM) else None
        if not valid_terms(kind, side, limit, stop):
            return self._reject("invalid_order_terms")
        now = self._clock.now_utc()
        quote, label = self._quote(request.symbol, request.symbol_token, now)
        if not quote:
            return self._reject("ltp_unavailable", ltp_source=label)
        lot = _safe_int(quote.get("lot_size"), minimum=1)
        current = self._positions.get(request.symbol)
        if current and current.product_type != product:
            return self._reject("product_mismatch")
        if any(self._orders[oid].symbol == request.symbol and self._orders[oid].product_type != product.value
               for oid in self._remainders):
            return self._reject("product_mismatch")
        if any(o.status in {"OPEN", "PARTIALLY_FILLED"} and o.order_id not in self._remainders
               for o in self._orders.values()) and not request.is_exit_order:
            return self._reject("unverified_pending_margin")
        oid = self._next_order_id()
        first_qty = qty
        if (qty >= 2 * lot and qty % lot == 0 and self._partial_fill_prob > 0
                and self._partial_fill_draw(oid) < self._partial_fill_prob):
            first_qty = (qty // lot // 2) * lot
        pricing = replace(self._pricing, tick=_safe_positive_float(request.tick_size) or self._tick_size)
        pending = _Remainder(
            due=now, token=request.symbol_token, fee_per_unit=self._fee_per_unit,
            fee_per_order=self._fee_per_order, lot=lot, pricing=pricing, limit=limit, stop=stop,
            triggered=False, reduce_only=request.is_exit_order, first_qty=first_qty,
            delay_ms=self._partial_delay_ms, reserved=0.0, strategy_id=request.strategy_id,
            kind=quote.get("kind"), turnover_bps=self._turnover_bps,
        )
        row = OrderStatus(
            order_id=oid, symbol=request.symbol, side=side.value, status="OPEN", order_type=kind.value,
            product_type=product.value, quantity=qty, filled_quantity=0, price=limit,
            exchange=request.exchange or "SHADOW", variety="VIRTUAL", updated_at=now.isoformat(),
            execution_mode="SHADOW", virtual=True, fees=0.0,
        )
        details = self._attempt(row, pending, quote, now, ioc=tif == TimeInForce.IOC)
        if "reason" in details:
            return self._reject(**details)
        self._orders[oid] = row
        if row.status in {"OPEN", "PARTIALLY_FILLED"}:
            self._remainders[oid] = pending
        self._persist_state()
        details.update(
            execution_mode="SHADOW", broker_call_blocked=True, raw_ltp=quote["price"], ltp_source=label,
            latency_ms=self._latency_ms, slippage_bps=pricing.bps, slippage_abs=pricing.absolute,
            slippage_min_ticks=pricing.minimum_ticks, final_fill_price=row.average_price,
            filled_qty=row.filled_quantity, requested_qty=qty, fees=row.fees,
            reserved_margin=pending.reserved, utilized_margin=self._balance().utilized,
        )
        logger.info(
            "shadow_order status=%s source=%s depth=%s execution_mode=SHADOW broker_call_blocked=true",
            row.status, details["price_source"], details["depth_source"],
        )
        return OrderResponse(
            broker_order_id=oid, status=row.status, message="shadow_virtual_" + (
                "fill" if row.filled_quantity else row.status.lower()
            ), filled_quantity=row.filled_quantity, average_price=row.average_price, requested_quantity=qty,
            execution_mode="SHADOW", virtual=True, details=details,
        )

    def _requirement(self, row: OrderStatus, pending: _Remainder, units: int, price: float) -> float:
        """Use the same short-option, futures and notional rules as the shared preflight."""
        if not units:
            return 0.0
        from app.config.runtime_config import get_runtime_settings
        from app.risk.capital_engine import CapitalEngine

        config = get_runtime_settings(
            tenant_id=self._account.tenant_id, broker_account_id=self._account.broker_account_id,
            strategy_id=pending.strategy_id,
        )
        order = OrderRequest(
            row.symbol, units, OrderSide(row.side), OrderType(row.order_type),
            ProductType(row.product_type), TimeInForce.DAY,
        )
        estimate = CapitalEngine().estimate_order_requirement(
            order=order, instrument_meta={"kind": pending.kind, "lot_size": pending.lot},
            account_state={"reference_price": price}, config=config,
        )
        requirement = _safe_positive_float(estimate.required_capital)
        if requirement is None:
            raise ValueError("Unverified SHADOW margin")
        return requirement

    def _attempt(self, row: OrderStatus, pending: _Remainder, quote: dict, now: datetime, *, ioc=False) -> dict:
        """Execute at most one slice. The reservation is replaced, never charged twice."""
        side, kind = OrderSide(row.side), OrderType(row.order_type)
        remaining = row.quantity - row.filled_quantity
        qty = remaining if row.filled_quantity else pending.first_qty
        price, details = execution_price(quote, side, qty, pending.lot, pending.pricing)
        if price is None:
            return details
        marketable, pending.triggered = eligible(
            kind, side, ltp=quote["price"], price=price, limit=pending.limit,
            stop=pending.stop, triggered=pending.triggered,
        )
        details.update(triggered=pending.triggered, eligible=marketable)
        if not marketable:
            if ioc:
                row.status = "CANCELLED"
                return details
            if row.order_id in self._remainders:
                return details
            qty = 0

        current = self._positions.get(row.symbol)
        net = current.quantity if current else 0
        if current and current.product_type.value != row.product_type:
            return {"reason": "product_mismatch"}
        closing = abs(net) if net * (1 if side == OrderSide.BUY else -1) < 0 else 0
        if pending.reduce_only and remaining > closing:
            return {"reason": "exit_exceeds_position"}
        opening = max(0, qty - closing)
        rest = 0 if ioc else remaining - qty
        # Resting entry orders reserve their full unexecuted size. Exits cannot reverse.
        reserved_units = 0 if pending.reduce_only else rest
        fee = (pending.fee_per_order if not row.filled_quantity else 0.0)
        turnover_rate = pending.turnover_bps / 10000
        charge = fee + qty * (pending.fee_per_unit + price * turnover_rate) if qty else 0.0
        reserve_price = pending.limit or max(price, pending.stop or 0.0)
        try:
            added = self._requirement(row, pending, opening, price)
            reserve = self._requirement(row, pending, reserved_units, reserve_price)
        except Exception as exc:  # noqa: BLE001 - a failed provider must block the simulated entry
            logger.error("shadow_margin_unavailable error=%s", type(exc).__name__)
            return {"reason": "margin_unavailable"}
        if reserved_units:
            reserve += rest * (pending.fee_per_unit + reserve_price * turnover_rate) + (0 if qty else fee)
        previous = self._margin.get(row.symbol, 0.0)
        released = previous * min(qty, closing) / closing if closing else 0.0
        realized = 0.0
        if closing:
            realized = (price - current.avg_price) * min(qty, closing) * (1 if net > 0 else -1)
        available = self._balance().available + pending.reserved + released + realized
        if (opening or reserved_units) and not amount_at_least(available, added + reserve + charge):
            return {"reason": "insufficient_margin", "available": available, "required": added + reserve + charge}
        pending.reserved = reserve
        if not qty:
            return details

        self._gross_realized_pnl += self._apply_fill_to_positions(
            symbol=row.symbol, product_type=ProductType(row.product_type), side=side, qty=qty, fill_price=price,
            symbol_token=pending.token,
        )
        if row.symbol in self._positions:
            self._margin[row.symbol] = max(0.0, previous - released) + added
        else:
            self._margin.pop(row.symbol, None)
        if closing and qty >= closing:
            # Retire outstanding protective orders before a same-symbol re-entry.
            for oid, other in list(self._remainders.items()):
                if oid != row.order_id and other.reduce_only and self._orders[oid].symbol == row.symbol:
                    self._orders[oid].status = "CANCELLED"
                    self._orders[oid].updated_at = now.isoformat()
                    del self._remainders[oid]
        self._fees_total += charge
        if not row.filled_quantity:
            self._orders_filled += 1
        row.average_price = ((row.average_price or 0.0) * row.filled_quantity + price * qty) / (
            row.filled_quantity + qty
        )
        row.filled_quantity += qty
        row.price = price
        row.fees += charge
        row.updated_at = now.isoformat()
        if row.filled_quantity == row.quantity:
            row.status = "FILLED"
            self._fills_full += 1
        else:
            row.status = "CANCELLED" if ioc else "PARTIALLY_FILLED"
            self._fills_partial += 1
            pending.due = now + timedelta(milliseconds=pending.delay_ms)
        logger.info(
            "shadow_fill_model_applied status=%s side=%s qty=%d price=%.6f source=%s depth=%s "
            "impact=%.6f execution_mode=SHADOW broker_call_blocked=true fee=%.6f fee_model=%s",
            row.status, row.side, qty, price, details["price_source"], details["depth_source"], details["impact"],
            charge, "configured" if pending.turnover_bps or pending.fee_per_order or pending.fee_per_unit else "zero",
        )
        return details

    async def cancel_order(
        self,
        broker_order_id: str,
        *,
        symbol: str | None = None,
        variety: str | None = None,
    ) -> OrderResponse:
        oid = str(broker_order_id or "").strip()
        if not self.snapshot_verified:
            return OrderResponse(broker_order_id=oid, status="REJECTED", message="unverified_shadow_snapshot",
                                 execution_mode="SHADOW", virtual=True)
        with self._lock:
            row = self._orders.get(oid)
            reason = None
            if row is None:
                reason = "unknown_order_id" if oid else "missing_order_id"
            elif symbol and symbol.strip() != row.symbol:
                reason = "symbol_mismatch"
            else:
                # A due execution takes precedence over a late cancel.
                self._advance_orders()
                if row.status in {"PARTIALLY_FILLED", "OPEN"}:
                    self._remainders.pop(oid, None)
                    row.status = "CANCELLED"
                    row.updated_at = self._clock.now_utc().isoformat()
                    self._persist_state()
                elif row.status != "CANCELLED":
                    reason = "already_terminal"

            details = {"execution_mode": "SHADOW", "broker_call_blocked": True}
            if reason:
                return OrderResponse(
                    broker_order_id=oid, status="REJECTED", message=f"shadow_cancel_{reason}",
                    execution_mode="SHADOW", virtual=True, details={**details, "reason": reason},
                )
            return OrderResponse(
                broker_order_id=oid, status="CANCELLED", message="shadow_virtual_cancel",
                filled_quantity=row.filled_quantity, average_price=row.average_price,
                requested_quantity=row.quantity, execution_mode="SHADOW", virtual=True,
                details={**details, "fees": row.fees},
            )

    def _advance_orders(self) -> None:
        """Reprice DAY orders on each broker interaction under the account lock."""
        if not self._remainders or not self.snapshot_verified:
            return
        now = self._clock.now_utc()
        changed = False
        for oid, pending in list(self._remainders.items()):
            if oid not in self._remainders:
                continue
            row = self._orders[oid]
            placed = datetime.fromisoformat(row.updated_at)
            local, submitted = now.astimezone(_IST), placed.astimezone(_IST)
            close = submitted.replace(hour=15, minute=30, second=0, microsecond=0)
            if local.date() > submitted.date() or (
                row.exchange in {"NSE", "BSE", "NFO", "BFO"} and submitted < close <= local
            ):
                row.status = "EXPIRED"
            elif now >= pending.due:
                quote, _ = self._quote(row.symbol, pending.token, now)
                if not quote:
                    continue
                latched = pending.triggered
                result = self._attempt(row, pending, quote, now)
                reason = result.get("reason")
                if reason in {"invalid_book", "crossed_book", "invalid_depth", "missing_execution_side",
                              "invalid_execution_price", "margin_unavailable"}:
                    continue
                if reason:
                    row.status = "CANCELLED" if row.filled_quantity else "REJECTED"
                    self._orders_rejected += 1
                    logger.warning("shadow_pending_terminal status=%s reason=%s", row.status, reason)
                elif not result["eligible"]:
                    changed |= latched != pending.triggered
                    continue
            else:
                continue
            row.updated_at = now.isoformat()
            if row.status not in {"OPEN", "PARTIALLY_FILLED"}:
                del self._remainders[oid]
            changed = True
        if changed:
            self._persist_state()

    def shadow_metrics_snapshot(self) -> dict[str, Any]:
        with self._lock:
            open_positions = list(self._positions.values())
            open_qty = sum(abs(int(p.quantity or 0)) for p in open_positions)
            return {
                "execution_mode": "SHADOW",
                "virtual": True,
                "orders_submitted": self._orders_submitted,
                "orders_filled": self._orders_filled,
                "orders_rejected": self._orders_rejected,
                "fills_full": self._fills_full,
                "fills_partial": self._fills_partial,
                "open_positions": len(open_positions),
                "open_qty": open_qty,
                "utilized_margin": self._balance().utilized,
                "reserved_margin": sum(p.reserved for p in self._remainders.values()),
                "available_balance": self._balance().available,
                "gross_realized_pnl": self._gross_realized_pnl,
                "fees_total": self._fees_total,
                "net_realized_pnl": self._gross_realized_pnl - self._fees_total,
                "started_at": self._started_at,
            }

    def shadow_summary(self) -> dict[str, Any]:
        return self.shadow_metrics_snapshot()

    def _partial_fill_draw(self, broker_order_id: str) -> float:
        if not self._fill_seed:
            return self._rng.random()
        # The virtual order ID includes the account and persisted sequence.
        # A string seed is stable across interpreter restarts, unlike hash().
        key = json.dumps([self._fill_seed, str(self._account.tenant_id), broker_order_id])
        return random.Random(key).random()

    def _next_order_id(self) -> str:
        self._order_sequence += 1
        # A restored backup or a fresh state directory can reuse a sequence.
        # Seeded replays retain their deterministic order identities.
        suffix = "" if self._fill_seed else f"-{uuid4().hex}"
        return f"SHADOW-{self._account.broker_account_id}-{self._order_sequence:08d}{suffix}"

    def _restored_margin(self, row: dict, position: Position) -> float:
        if "margin" in row:
            value = _safe_positive_float(row["margin"])
            if value is None and position.quantity:
                raise ShadowSnapshotError("Unverified SHADOW holding margin")
            return value or 0.0
        # A legacy holding has no immutable lot or admission evidence. Until
        # it closes, withhold the opening balance and permit risk reduction.
        return self._virtual_balance_base if position.quantity else 0.0

    def _apply_fill_to_positions(
        self,
        *,
        symbol: str,
        product_type: ProductType,
        side: OrderSide,
        qty: int,
        fill_price: float,
        symbol_token: str | None = None,
    ) -> float:
        if qty <= 0 or fill_price <= 0:
            return 0.0
        signed_delta = qty if side == OrderSide.BUY else -qty
        with self._lock:
            current = self._positions.get(symbol)
            current_qty = int(current.quantity) if current is not None else 0
            current_avg = float(current.avg_price) if current is not None else 0.0
            gross_realized = 0.0

            if current_qty == 0:
                new_qty = signed_delta
                new_avg = fill_price
            elif (current_qty > 0 and signed_delta > 0) or (current_qty < 0 and signed_delta < 0):
                new_qty = current_qty + signed_delta
                total_units = abs(current_qty) + abs(signed_delta)
                if total_units <= 0:
                    new_avg = 0.0
                else:
                    new_avg = (
                        (abs(current_qty) * current_avg) + (abs(signed_delta) * fill_price)
                    ) / total_units
            else:
                close_qty = min(abs(current_qty), abs(signed_delta))
                side_mult = 1.0 if current_qty > 0 else -1.0
                gross_realized = (fill_price - current_avg) * close_qty * side_mult
                new_qty = current_qty + signed_delta
                if new_qty == 0:
                    new_avg = 0.0
                elif (current_qty > 0 and new_qty > 0) or (current_qty < 0 and new_qty < 0):
                    new_avg = current_avg
                else:
                    new_avg = fill_price

            if new_qty == 0:
                self._positions.pop(symbol, None)
            else:
                self._positions[symbol] = Position(
                    symbol=symbol,
                    quantity=new_qty,
                    avg_price=float(new_avg),
                    symbol_token=(
                        current.symbol_token or symbol_token
                        if current and current_qty * new_qty > 0
                        else symbol_token
                    ),
                    product_type=product_type,
                    # Scaling or reducing a holding keeps its original trailing
                    # peak. Flat-to-open and direction changes start a new one.
                    entry_ts=(
                        current.entry_ts
                        if current and current.entry_ts and current_qty * new_qty > 0
                        else self._clock.now_utc().isoformat()
                    ),
                    execution_mode="SHADOW",
                    virtual=True,
                )
            return float(gross_realized)

    def _restore_remainder(self, order: OrderStatus, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        try:
            due = datetime.fromisoformat(raw["due"])
            placed = datetime.fromisoformat(order.updated_at)
            kind, side = OrderType(order.order_type), OrderSide(order.side)
            ProductType(order.product_type)
            if (not due.tzinfo or not placed.tzinfo or due < placed
                    or order.execution_mode != "SHADOW" or not order.virtual or not order.symbol
                    or order.status not in {"PARTIALLY_FILLED", "OPEN"}
                    or not 0 <= order.filled_quantity < order.quantity
                    or (order.status == "OPEN") != (order.filled_quantity == 0)
                    or (order.filled_quantity and not order.average_price)):
                return
            if set(raw) == {"due", "token", "fee_per_unit"}:
                # Earlier v2 snapshots only scheduled partial DAY market orders.
                if kind != OrderType.MARKET or not order.filled_quantity:
                    return
                pending = _Remainder(
                    due, raw["token"], raw["fee_per_unit"], 0, 1, self._pricing, None, None,
                    False, False, order.filled_quantity, 0, 0, None, None,
                )
            else:
                pending = _Remainder(**{**raw, "due": due, "pricing": Pricing(**raw["pricing"])})
            model = pending.pricing
            numeric = (pending.fee_per_unit, pending.fee_per_order, pending.reserved,
                       pending.turnover_bps, *asdict(model).values())
            if (any(type(n) not in (float, int) or not math.isfinite(n) or n < 0 for n in numeric)
                    or pending.turnover_bps > 10000 or model.tick <= 0 or type(pending.triggered) is not bool
                    or type(pending.reduce_only) is not bool
                    or pending.reduce_only and pending.reserved
                    or type(pending.delay_ms) is not int or not 0 <= pending.delay_ms <= 86_400_000
                    or type(pending.lot) is not int or pending.lot <= 0
                    or type(pending.first_qty) is not int or not 0 < pending.first_qty <= order.quantity
                    or (order.filled_quantity and pending.first_qty != order.filled_quantity)
                    or any(v is not None and not isinstance(v, str)
                           for v in (pending.token, pending.strategy_id, pending.kind))
                    or any(v is not None and (type(v) not in (float, int) or not _safe_positive_float(v))
                           for v in (pending.stop, pending.limit))
                    or not valid_terms(kind, side, pending.limit, pending.stop)):
                return
        except (KeyError, ValueError, TypeError, OverflowError):
            return
        self._remainders[order.order_id] = pending

    def _load_state(self) -> None:
        path = self._state_path
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            raise ShadowSnapshotError("Unreadable SHADOW snapshot") from exc

        if (not isinstance(payload, dict)
                or payload.get("broker_account_id") != str(self._account.broker_account_id)
                or payload.get("tenant_id", str(self._account.tenant_id)) != str(self._account.tenant_id)):
            raise ShadowSnapshotError("SHADOW snapshot account mismatch or missing tenant")
        # Keep old snapshots inspectable for reconciliation. Never schedule
        # a remainder, admit a runner or update a book without provenance.
        self.snapshot_verified = payload.get("version") == 2 and "tenant_id" in payload
        # Never coerce missing tags, strings such as "false", or damaged
        # position quantities into evidence of a flat or virtual account.
        for name, key in (("orders", "order_id"), ("positions", "symbol")):
            rows = payload.get(name)
            if not isinstance(rows, list):
                raise ShadowSnapshotError("Incomplete SHADOW snapshot")
            seen = set()
            for row in rows:
                if (not isinstance(row, dict)
                        or not isinstance(row.get(key), str) or not row[key].strip()
                        or row[key].strip() in seen or type(row.get("quantity")) is not int):
                    raise ShadowSnapshotError("Unverified SHADOW snapshot row")
                seen.add(row[key].strip())
                if row.get("execution_mode") != "SHADOW" or row.get("virtual") is not True:
                    self.snapshot_verified = False
        with self._lock:
            self._order_sequence = _safe_int(payload.get("order_sequence"), minimum=0)

            raw_orders = payload.get("orders") if isinstance(payload, dict) else []
            self._orders.clear()
            if isinstance(raw_orders, list):
                for row in raw_orders:
                    if not isinstance(row, dict):
                        continue
                    oid = str(row.get("order_id") or "").strip()
                    if not oid:
                        continue
                    self._orders[oid] = OrderStatus(
                        order_id=oid,
                        symbol=str(row.get("symbol") or ""),
                        side=str(row.get("side") or ""),
                        status=str(row.get("status") or ""),
                        order_type=str(row.get("order_type") or ""),
                        product_type=str(row.get("product_type") or ""),
                        quantity=_safe_int(row.get("quantity"), minimum=0),
                        filled_quantity=_safe_int(row.get("filled_quantity"), minimum=0),
                        average_price=_safe_positive_float(row.get("average_price")),
                        price=_safe_positive_float(row.get("price")),
                        exchange=str(row.get("exchange") or "") or None,
                        variety=str(row.get("variety") or "") or None,
                        fees=_safe_positive_float(row.get("fees")) or 0.0,
                        updated_at=str(row.get("updated_at") or "") or None,
                        execution_mode=row.get("execution_mode"),
                        virtual=row.get("virtual") is True,
                    )
                    if self.snapshot_verified:
                        self._restore_remainder(self._orders[oid], row.get("remainder"))
            # Poll in submission order even if an older order was updated later.
            self._remainders = dict(sorted(self._remainders.items()))

            raw_positions = payload.get("positions") if isinstance(payload, dict) else []
            self._positions.clear()
            self._margin.clear()
            if isinstance(raw_positions, list):
                for row in raw_positions:
                    if not isinstance(row, dict):
                        continue
                    symbol = str(row.get("symbol") or "").strip()
                    if not symbol:
                        continue
                    try:
                        product_type = ProductType(str(row.get("product_type") or "INTRADAY"))
                    except Exception:
                        product_type = ProductType.INTRADAY
                    self._positions[symbol] = Position(
                        symbol=symbol,
                        quantity=int(row.get("quantity") or 0),
                        avg_price=float(row.get("avg_price") or 0.0),
                        product_type=product_type,
                        entry_ts=str(row.get("entry_ts") or "") or None,
                        symbol_token=str(row.get("symbol_token") or "").strip() or None,
                        execution_mode=row.get("execution_mode"),
                        virtual=row.get("virtual") is True,
                    )

                    self._margin[symbol] = self._restored_margin(row, self._positions[symbol])

            stats = payload.get("stats") if isinstance(payload, dict) else {}
            if isinstance(stats, dict):
                self._orders_submitted = _safe_int(stats.get("orders_submitted"), minimum=0)
                self._orders_filled = _safe_int(stats.get("orders_filled"), minimum=0)
                self._orders_rejected = _safe_int(stats.get("orders_rejected"), minimum=0)
                self._fills_partial = _safe_int(stats.get("fills_partial"), minimum=0)
                self._fills_full = _safe_int(stats.get("fills_full"), minimum=0)
                self._gross_realized_pnl = float(stats.get("gross_realized_pnl") or 0.0)
                self._fees_total = float(stats.get("fees_total") or 0.0)
                started_at = str(stats.get("started_at") or "").strip()
                if started_at:
                    self._started_at = started_at

        logger.info(
            "ShadowBrokerClient restored state for broker_account_id=%s orders=%d positions=%d path=%s execution_mode=SHADOW",
            self._account.broker_account_id,
            len(self._orders),
            len(self._positions),
            path,
        )

    def _persist_state(self) -> None:
        path = self._state_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = {
                    "version": 2,
                    "tenant_id": str(self._account.tenant_id),
                    "broker_account_id": str(self._account.broker_account_id),
                    "updated_at": self._clock.now_utc().isoformat(),
                    "order_sequence": self._order_sequence,
                    "orders": [
                        {
                            "order_id": row.order_id,
                            "symbol": row.symbol,
                            "side": row.side,
                            "status": row.status,
                            "order_type": row.order_type,
                            "product_type": row.product_type,
                            "quantity": row.quantity,
                            "filled_quantity": row.filled_quantity,
                            "fees": row.fees,
                            "remainder": {**asdict(pending), "due": pending.due.isoformat()}
                            if (pending := self._remainders.get(row.order_id)) else None,
                            "average_price": row.average_price,
                            "price": row.price,
                            "exchange": row.exchange,
                            "variety": row.variety,
                            "updated_at": row.updated_at,
                            "execution_mode": row.execution_mode,
                            "virtual": row.virtual,
                        }
                        for row in sorted(
                            self._orders.values(),
                            key=lambda item: (str(item.updated_at or ""), str(item.order_id or "")),
                        )
                    ],
                    "positions": [
                        {
                            "symbol": pos.symbol,
                            "quantity": pos.quantity,
                            "avg_price": pos.avg_price,
                            "margin": self._margin[pos.symbol],
                            "product_type": (
                                pos.product_type.value
                                if hasattr(pos.product_type, "value")
                                else str(pos.product_type)
                            ),
                            "entry_ts": pos.entry_ts,
                            "symbol_token": pos.symbol_token,
                            "execution_mode": pos.execution_mode,
                            "virtual": pos.virtual,
                        }
                        for pos in self._positions.values()
                    ],
                    "stats": {
                        "orders_submitted": self._orders_submitted,
                        "orders_filled": self._orders_filled,
                        "orders_rejected": self._orders_rejected,
                        "fills_partial": self._fills_partial,
                        "fills_full": self._fills_full,
                        "gross_realized_pnl": self._gross_realized_pnl,
                        "fees_total": self._fees_total,
                        "started_at": self._started_at,
                    },
                }
            tmp_path = path.with_suffix(path.suffix + ".tmp")
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=True, separators=(",", ":")),
                encoding="utf-8",
            )
            tmp_path.replace(path)
        except Exception as exc:
            self.snapshot_verified = False
            raise ShadowSnapshotError("SHADOW write failed, reconciliation required") from exc


__all__ = ["ShadowBrokerClient"]
