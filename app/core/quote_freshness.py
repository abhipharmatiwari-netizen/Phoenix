"""Quote age limits used by valuation and virtual execution."""

from datetime import datetime
import math
import os


def threshold_for_class(instrument_class: str) -> float:
    kind = str(instrument_class or "").strip().upper()
    if kind in ("OPTIONS", "OPTION", "OPT", "CE", "PE"):
        return float(os.getenv("QUOTE_FRESHNESS_THRESHOLD_OPTIONS_SECONDS", "120"))
    if kind in ("FUTURES", "FUTURE", "FUT"):
        return float(os.getenv("QUOTE_FRESHNESS_THRESHOLD_FUTURES_SECONDS", "60"))
    if kind in ("EQUITY", "EQ", "CASH"):
        return float(os.getenv("QUOTE_FRESHNESS_THRESHOLD_EQUITY_SECONDS", "300"))
    return float(os.getenv("PNL_FRESHNESS_THRESHOLD_SECONDS", "300"))


def threshold_for_symbol(symbol: str) -> float:
    symbol = symbol.strip().upper()
    if symbol.endswith(("CE", "PE")):
        return threshold_for_class("OPTIONS")
    if symbol.endswith("FUT"):
        return threshold_for_class("FUTURES")
    return threshold_for_class("EQUITY")


def quote_age_error(
    symbol: str, ts: datetime, *, as_of: datetime, max_age_seconds: float | None = None,
) -> str | None:
    """Use the same quote age rules for streaming and cached prices."""
    if not isinstance(ts, datetime) or ts.tzinfo is None or as_of.tzinfo is None:
        return "invalid_timestamp"
    age = (as_of - ts).total_seconds()
    if age < 0:
        return "future_quote"
    try:
        threshold = threshold_for_symbol(symbol)
    except ValueError:
        return "invalid_freshness_threshold"
    if not math.isfinite(threshold) or threshold <= 0:
        return "invalid_freshness_threshold"
    # A positive execution-specific cap may only tighten the common rule.
    if max_age_seconds is not None and max_age_seconds > 0:
        threshold = min(threshold, max_age_seconds)
    return "stale_quote" if age > threshold else None
