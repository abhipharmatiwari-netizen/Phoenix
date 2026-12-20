"""Money comparisons for risk decisions. Never round a stored P&L or price."""

import math


def amount_at_least(value: float, threshold: float) -> bool:
    """Include equality after float arithmetic on prices and quantities.

    Use a fixed tolerance in rupees. A relative tolerance would widen as
    exposure grows and could eventually hide a one-paisa difference.
    """
    return value >= threshold or math.isclose(value, threshold, rel_tol=0.0, abs_tol=1e-9)
