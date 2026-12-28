"""Offline #451 screen. All amounts and premiums in integer paise. Local naive times are IST."""

from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path

DATA = Path(__file__).resolve().parents[2] / "tests/integration/data/dec21_24_shadow.csv"
STALE = timedelta(seconds=120)


def instant(day, time):
    return datetime.fromisoformat(f"2026-12-{day}T{time}")


@dataclass(frozen=True)
class Hold:
    trip: datetime
    rearm: datetime
    realized: int
    floating: int
    drawdown: int


# Risk activation logs and operator-confirmed clears. These are never synthetic trading signals.
HOLDS = tuple(
    Hold(instant(day, start), instant(day, end), realized, floating, dd)
    for day, start, end, realized, floating, dd in (
        (23, "10:45:04.602", "12:33:11", 340800, -245700, 251250),
        (23, "14:14:02.066", "15:15:22", 463200, -233550, 253350),
        (24, "10:42:05.368", "11:26:59", 190800, -237750, 255450),
        (24, "12:35:53.987", "13:51:11", -30900, -222300, 252600),
    )
)


@dataclass(frozen=True)
class Event:
    ts: datetime
    symbol: str
    kind: str
    price: int
    units: int = 0
    delta: int = 0
    stop: int = 0
    submitted: datetime | None = None
    low: int = 0
    high: int = 0

    @property
    def index(self):
        return "BANKNIFTY" if self.symbol.startswith("BANKNIFTY") else "NIFTY"


@dataclass(frozen=True)
class Trade:
    entry: Event
    exit: Event
    reason: str
    marks: tuple[Event, ...] = ()

    @property
    def pnl(self):
        return (self.entry.price - self.exit.price) * self.entry.units


def sessions(path=DATA):
    days = defaultdict(list)
    with path.open(encoding="ascii", newline="") as source:
        for r in csv.DictReader(source):
            ts = datetime.fromisoformat(r["ist"])
            days[ts.day].append(Event(
                ts, r["contract"], r["event"], int(r["price_paise"]), int(r["units"] or 0),
                int(r["realized_paise"] or 0), int(r["stop_pct"] or 0),
                instant(ts.day, r["submitted_ist"]) if r["submitted_ist"] else None,
                int(r["low"] or 0), int(r["high"] or 0),
            ))
    return days


def reconcile(events):
    """Pair by exact contract, discard old marks on re-entry and verify every recorded fill."""
    held = {}
    trades = []
    used = set()
    realized = 0
    last = datetime.min
    for row in events:
        if row.ts < last or row.price <= 0:
            raise ValueError("invalid price or event order")
        last = row.ts
        key = row.symbol
        if row.kind == "bar":
            if not row.low <= row.price <= row.high or key not in held:
                raise ValueError("invalid bar")
            held[key][1].append(row)
            continue
        if not row.submitted or row.submitted > row.ts or row.units <= 0:
            raise ValueError("unverified order")
        if row.kind == "entry":
            if key in held or row.delta or not row.stop or any(
                h.trip <= row.ts < h.rearm or h.trip <= row.submitted < h.rearm for h in HOLDS
            ):
                raise ValueError("invalid entry or active hold")
            held[key] = row, []
            continue
        entry, marks = held.pop(key)
        reason = row.kind
        if reason == "unlabelled":
            matches = [h for h in HOLDS if entry.ts < h.trip <= row.submitted < h.rearm
                       and row.submitted - h.trip < timedelta(seconds=1) and h.realized == realized]
            if held or len(matches) != 1 or matches[0] in used:
                raise ValueError("ambiguous account exit")
            used.add(matches[0])
            reason = "drawdown"
        trade = Trade(entry, row, reason, tuple(marks))
        if row.units != entry.units or trade.pnl != row.delta or reason not in {
            "drawdown", "SL", "trailing", "TP", "EOD"
        }:
            raise ValueError("fill mismatch")
        trades.append(trade)
        realized += trade.pnl
    if held or used != {h for h in HOLDS if h.trip.date() == last.date()}:
        raise ValueError("incomplete session")
    return trades


@dataclass
class Run:
    trades: list[Trade] = field(default_factory=list)
    blocked: list[Event] = field(default_factory=list)
    trip: datetime | None = None
    trip_dd: int = 0
    marked_dd: int = 0
    incomplete: int = 0


def screen(events, cap=None, *, hold=False, delayed=False):
    """Fixed entries and original exits as deadlines. No extrapolation after recorded covers."""
    run = Run()
    active = {}
    pending = {}
    latest = {}
    realized = peak = realized_peak = 0

    def close(row, reason):
        nonlocal realized
        key = row.symbol
        trade = Trade(active.pop(key), row, reason)
        pending.pop(key, None)
        latest.pop(key, None)
        run.trades.append(trade)
        realized += trade.pnl

    for now, group in groupby(events, key=lambda e: e.ts):
        batch = list(group)
        # Only simultaneous bar closes are batched in this tape.
        for row in batch:
            key = row.symbol
            if row.kind == "entry":
                if hold and (run.trip or any(
                    s not in latest or now - latest[s].ts > STALE for s in active
                )):
                    run.blocked.append(row)
                else:
                    active[key] = row
            elif key in active and row.kind == "bar":
                latest[key] = row
            elif key in active:
                close(row, "drawdown" if row.kind == "unlabelled" else row.kind)
        for key, entry in list(active.items()):
            bar = latest.get(key)
            if not bar or bar.ts != now:
                continue
            if key in pending:
                close(bar, pending[key])
            elif cap and (bar.price - entry.price) * 100 >= cap * entry.price:
                if delayed:
                    pending[key] = "cap"
                else:
                    close(bar, "cap")

        realized_peak = max(realized_peak, realized)
        drawdown = realized_peak - realized
        trip = realized <= -1000000 or drawdown >= 250000
        if all(k in latest and now - latest[k].ts <= STALE for k in active):
            total = realized + sum((e.price - latest[k].price) * e.units for k, e in active.items())
            peak = max(peak, total)
            run.marked_dd = max(run.marked_dd, peak - total)
            drawdown = max(drawdown, peak - total)
            trip |= total <= -1000000 or drawdown >= 250000
        else:
            run.incomplete += 1
        if trip and not run.trip:
            run.trip, run.trip_dd = now, drawdown
            if hold:
                for key in list(active):
                    if key in latest and latest[key].ts == now and not delayed:
                        close(latest[key], "hold")
                    else:
                        pending[key] = "hold"
    if active:
        raise ValueError("unpriced residual")
    return run


def metrics(trades, *, fee=0, slip=0):
    """Realized drawdown in chronological exit order, starting at zero."""
    pnl = peak = dd = 0
    amounts = []
    for trade in trades:
        value = trade.pnl - fee - slip * trade.entry.units
        amounts.append(value)
        pnl += value
        peak = max(peak, pnl)
        dd = max(dd, peak - pnl)
    losses = [v for v in amounts if v < 0]
    return len(amounts), len(losses), sum(losses), min(amounts, default=0), dd, pnl

# exit_attribution records for the six EMA20 losses, keyed by fill day and strike.
# Decision premium and favorable excursion per unit are in paise.
ATTRIBUTION = {
    (21, "25550CE"): (11050, 730),
    (21, "62900CE"): (69000, 0),
    (22, "61900CE"): (77995, 130),
    (22, "62300CE"): (69120, 1125),
    (22, "62400CE"): (66100, 130),
    (24, "63000CE"): (36835, 350),
}


def money(paise):
    return f"{paise / 100:,.2f}"


def tables():
    days = sessions()
    lines = []

    def table(title, columns):
        lines.extend([f"## {title}", "", f"| {columns} |", "| --- " * (columns.count("|") + 1) + "|"])

    def row(*values):
        lines.append("| " + " | ".join(map(str, values)) + " |")

    table("Loss worksheet", "Dec | Call | Sold IST | Basis × units | Best | Worst | Stop | "
          "Decision | By IST | Bought IST | Fill | Fill − stop | Fill − decision | P&L | Cause")
    for day, events in days.items():
        for t in reconcile(events):
            if t.pnl >= 0:
                continue
            e, x = t.entry, t.exit
            strike = e.symbol[-7:]
            stop = e.price * (100 + e.stop) / 100
            full = [b for b in t.marks if b.ts - e.ts >= timedelta(seconds=30)]
            if t.reason == "drawdown":
                h, = [h for h in HOLDS if e.ts < h.trip < x.ts]
                decision = e.price - h.floating // e.units
                best = 0
                when = h.trip
            else:
                decision, best = ATTRIBUTION[day, strike]
                when = x.submitted
            favorable = max([best, *(e.price - b.price for b in t.marks), *(e.price - b.low for b in full)])
            adverse = max([decision, x.price, *(b.price for b in t.marks), *(b.high for b in full)]) - e.price
            row(day, strike, f"{e.ts:%H:%M:%S}", f"{money(e.price)} × {e.units}",
                money(favorable * e.units), money(-adverse * e.units), f"{stop/100:.5f}",
                money(decision), when.time().isoformat(timespec="milliseconds"), f"{x.ts:%H:%M:%S}",
                money(x.price), f"{(x.price-stop)/100:+.5f}", money(x.price - decision), money(t.pnl), t.reason)

    lines.append("")
    table("Fixed entry comparison", "Cap | Dec | Index | Trades | Losses | Gross losses | Worst | Realized DD | Net")
    scenarios = {}
    for cap in (None, 10, 15, 20):
        name = f"{cap}%" if cap else "Recorded"
        scenarios[name] = []
        for day, events in days.items():
            trades = screen(events, cap).trades
            scenarios[name].extend(trades)
            for index in ["All", "BANKNIFTY", "NIFTY"]:
                sample = [t for t in trades if index == "All" or t.entry.index == index]
                if sample:
                    count, losses, *amounts = metrics(sample)
                    row(name, day, index, count, losses, *map(money, amounts))
        for index in ["All", "BANKNIFTY", "NIFTY"]:
            sample = [t for t in scenarios[name] if index == "All" or t.entry.index == index]
            count, losses, *amounts = metrics(sample)
            row(name, "All", index, count, losses, *map(money, amounts))

    lines.append("")
    table("Execution sensitivity", "Cap | Changed exits | Net | Next mark | Cost stress | Both")
    for name, trades in scenarios.items():
        cap = None if name == "Recorded" else int(name[:-1])
        delayed = [t for events in days.values() for t in screen(events, cap, delayed=True).trades]
        row(name, sum(t.reason == "cap" for t in trades), money(metrics(trades)[-1]),
            money(metrics(delayed)[-1]), money(metrics(trades, fee=4000, slip=100)[-1]),
            money(metrics(delayed, fee=4000, slip=100)[-1]))

    lines.append("")
    table("Uninterrupted bar screen without rearm",
          "Cap | Dec | First hold IST | DD at hold | Denied | Trades | Worst | Marked DD | Net")
    for day, events in days.items():
        for cap in (None, 10, 15, 20):
            run = screen(events, cap, hold=True)
            n, _, _, worst, _, net = metrics(run.trades)
            row(f"{cap}%" if cap else "Original exits", day, run.trip.strftime("%H:%M:%S") if run.trip else "None",
                money(run.trip_dd), len(run.blocked), n, money(worst), money(run.marked_dd), money(net))
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(tables(), end="")
