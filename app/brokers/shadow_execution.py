"""Pure SHADOW pricing and eligibility rules. No network or order clients."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from app.brokers.base import OrderSide, OrderType


@dataclass(frozen=True)
class Pricing:
    tick: float
    bps: float
    absolute: float
    minimum_ticks: int
    fallback_spread_ticks: float
    impact_ticks_per_lot: float
    fallback_depth: int


def valid_terms(kind: OrderType, side: OrderSide, limit: float | None, stop: float | None) -> bool:
    if kind in (OrderType.LIMIT, OrderType.SL) and not limit:
        return False
    if kind in (OrderType.SLM, OrderType.SL) and not stop:
        return False
    if kind == OrderType.SL:
        return limit >= stop if side == OrderSide.BUY else limit <= stop
    return True


def execution_price(
    quote: dict, side: OrderSide, qty: int, lot: int, model: Pricing,
) -> tuple[float | None, dict]:
    """Return the effective executable price, rounded adversely to a tick."""
    buy = side == OrderSide.BUY
    direction = 1 if buy else -1
    ltp = quote["price"]
    bid, ask = quote.get("bid"), quote.get("ask")
    for value in (bid, ask):
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
            return None, {"reason": "invalid_book"}
    if bid is not None and ask is not None and bid > ask:
        return None, {"reason": "crossed_book"}
    name = "ask" if buy else "bid"
    touch = quote.get(name)
    size = quote.get(name + "_size") if touch is not None else None
    if size is not None and (type(size) is not int or size <= 0):
        return None, {"reason": "invalid_depth"}
    # A one-sided book supplies no evidence of liquidity on the missing side.
    if touch is None and (bid is not None or ask is not None):
        return None, {"reason": "missing_execution_side"}
    fallback = touch is None
    spread = model.fallback_spread_ticks * model.tick if fallback else (
        ask - bid if ask is not None and bid is not None else None
    )
    if fallback:
        touch = ltp + direction * spread / 2
    depth = size if size is not None else model.fallback_depth
    excess = max(0, qty - depth) if depth else 0
    impact = math.ceil(excess / lot) * model.impact_ticks_per_lot * model.tick
    slip = max(touch * model.bps / 10000 + model.absolute, model.minimum_ticks * model.tick)
    if not all(math.isfinite(x) for x in (touch, impact, slip)) or touch <= 0:
        return None, {"reason": "invalid_execution_price"}
    # Decimal tick arithmetic prevents a binary rounding error adding a tick.
    tick = Decimal(str(model.tick))
    raw = Decimal(str(touch)) + direction * (Decimal(str(slip)) + Decimal(str(impact)))
    rounded = (raw / tick).to_integral_value(rounding=ROUND_CEILING if buy else ROUND_FLOOR)
    price = float(rounded * tick)
    if price <= 0 or not math.isfinite(price):
        return None, {"reason": "invalid_execution_price"}
    return price, {
        "price_source": "ltp_fallback" if fallback else name,
        "bid": bid, "ask": ask, "spread": spread, "touch": touch,
        "depth_source": "top" if size is not None else ("configured" if depth else "unavailable"),
        "depth_units": depth or None, "impact": impact, "applied_slippage": abs(price - touch),
    }


def eligible(kind: OrderType, side: OrderSide, *, ltp: float, price: float, limit: float | None,
             stop: float | None, triggered: bool) -> tuple[bool, bool]:
    """A stop-limit latches on LTP and can rest until the executable price crosses."""
    buy = side == OrderSide.BUY
    if kind in (OrderType.SL, OrderType.SLM) and not triggered:
        triggered = ltp >= stop if buy else ltp <= stop
        if not triggered:
            return False, False
    if kind in (OrderType.LIMIT, OrderType.SL):
        return (price <= limit if buy else price >= limit), triggered
    return True, triggered
