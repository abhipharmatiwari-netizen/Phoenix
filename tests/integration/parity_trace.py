"""Compare synthetic replays. Keep raw transport IDs, payloads and broker text out of reports."""

from dataclasses import dataclass, fields
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from itertools import zip_longest


def paise(value):
    if value is None:
        return None
    return int((Decimal(str(value)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class Event:
    elapsed_ms: int
    phase: str
    order: int | None
    signal: str = ""
    contract: str = ""
    side: str = ""
    quantity: int = 0
    reason: str = ""
    status: str = ""
    filled: int = 0
    price_paise: int | None = None
    fees_paise: int | None = None
    pending: bool = False
    owner: str | None = None
    position: int = 0
    trades: int = 0
    realized_paise: int | None = None
    unrealized_paise: int | None = None
    peak_paise: int | None = None
    drawdown_paise: int | None = None
    exit_reason: str = ""
    kill_active: bool | None = None


class Trace:
    def __init__(self, start: datetime):
        self.start = start
        self.events: list[Event] = []
        self._orders: dict[str, int] = {}

    def record(self, now, phase, *, order_id=None, **values):
        number = self._orders.setdefault(order_id, len(self._orders) + 1) if order_id else None
        elapsed_ms = round((now - self.start).total_seconds() * 1000)
        self.events.append(Event(elapsed_ms, phase, number, **values))


def assert_parity(shadow: Trace, live: Trace):
    for index, (left, right) in enumerate(zip_longest(shadow.events, live.events), 1):
        if left is None or right is None:
            missing = "SHADOW" if left is None else "LIVE"
            raise AssertionError(f"event {index} ({(left or right).phase}) missing in {missing}")
        for field in fields(Event):
            a, b = getattr(left, field.name), getattr(right, field.name)
            if a != b:
                raise AssertionError(
                    f"event {index} ({left.phase}) {field.name} SHADOW={a!r} LIVE={b!r}"
                )
