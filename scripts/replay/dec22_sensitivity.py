"""Descriptive policy comparisons on the frozen 22 December tape. No order transport."""
from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from app.pnl.position_trailing_lock import PositionTrailingLockManager

DATA = Path(__file__).resolve().parents[2] / "tests" / "integration" / "data"


def read(name):
    with (DATA / name).open(encoding="utf8", newline="") as source:
        return list(csv.DictReader(source))


def instant(value):
    return datetime.fromisoformat("2026-12-22T" + value + "+05:30")


@dataclass(frozen=True)
class Trade:
    contract: str
    start: datetime
    end: datetime
    entry: int
    units: int
    realized: int
    reason: str

    @property
    def bank(self):
        return self.contract.startswith("BANKNIFTY")


def tape():
    bars = defaultdict(list)
    trades = []
    active = {}
    for row in read("dec22_session.csv"):
        symbol, now = row["contract"], instant(row["ist"])
        price = int(row["price_paise"])
        if row["event"] == "bar":
            bars[symbol].append((now, price))
        elif row["event"] == "sell":
            active[symbol] = now, price
        else:
            start, entry = active.pop(symbol)
            trades.append(Trade(symbol, start, now, entry, int(row["units"]),
                                int(row["realized_paise"]), row["reason"]))
    return sorted(trades, key=lambda t: t.start), bars


def cutoff(start, bank, minutes):
    end = start.replace(hour=14, minute=30 if bank else 15, second=0, microsecond=0)
    return start >= end - timedelta(minutes=minutes)


def candidate_filters(trades):
    signal = {instant(r["ist"]).replace(second=0): float(r["close"]) - float(r["ema8"])
              for r in read("dec22_banknifty.csv")}
    previous = {}
    affected = defaultdict(list)
    for trade in trades:
        prev = previous.get(trade.bank)
        gap = (trade.start - prev.end).total_seconds() if prev else float("inf")
        for seconds in (60, 180, 300):
            if gap < seconds:
                affected[f"cooldown_{seconds}s"].append(trade)
        minute = trade.start.replace(second=0, microsecond=0)
        if trade.bank:
            assert signal[minute] < 0
            if signal[minute - timedelta(minutes=1)] < 0:
                affected["bank_fresh_cross"].append(trade)
                affected["bank_cross_or_180s"].append(trade)
            elif gap < 180:
                affected["bank_cross_or_180s"].append(trade)
        for minutes in (5, 10, 15):
            if cutoff(trade.start, trade.bank, minutes):
                affected[f"cutoff_{minutes}m"].append(trade)
        previous[trade.bank] = trade
    return {key: (len(rows), sum(t.realized for t in rows)) for key, rows in affected.items()}


def sensitivity(trades, bars, bank_floor, nifty_floor, giveback, stop_pct):
    """Measure triggers through the observed exit only. No assumed prices beyond it."""
    totals = []
    for bank in (True, False):
        armed = triggered = stopped = sampled = 0
        for trade in trades:
            if bank != trade.bank:
                continue
            lock = PositionTrailingLockManager()
            samples = [(ts, price) for ts, price in bars[trade.contract] if trade.start < ts < trade.end]
            if not samples:
                continue
            sampled += 1
            decisions = [lock.evaluate(
                tenant_id="fixture", broker_account_id="test", symbol=trade.contract,
                current_unrealized_pnl=(trade.entry - value) * trade.units / 100,
                floor_inr=bank_floor if bank else nifty_floor, giveback_pct=giveback,
                exit_cooldown_seconds=0,
            ) for _, value in samples]
            armed += any(d.armed for d in decisions)
            triggered += any(d.exit_required for d in decisions)
            stopped += any(100 * (value - trade.entry) >= stop_pct * trade.entry for _, value in samples)
        totals.append((sampled, armed, triggered, stopped))
    return totals


def trigger_comparison(bank_floor, nifty_floor, giveback):
    """Re-evaluate actual logged peaks and breach ticks, without reconstructing intervening ticks."""
    result = []
    for bank in (True, False):
        armed = breached = 0
        for row in read("dec22_trailing.csv"):
            if row["contract"].startswith("BANKNIFTY") != bank:
                continue
            lock = PositionTrailingLockManager()
            for field in ("peak_paise", "trigger_paise"):
                decision = lock.evaluate(
                    tenant_id="fixture", broker_account_id="test", symbol=row["contract"],
                    current_unrealized_pnl=int(row[field]) / 100,
                    floor_inr=bank_floor if bank else nifty_floor, giveback_pct=giveback,
                    exit_cooldown_seconds=0,
                )
            armed += decision.armed
            breached += decision.exit_required
        result.append((armed, breached))
    return result


def report():
    trades, bars = tape()
    print("Entry filters (matched trades and recorded P&L in paise, independently screened)")
    for name, result in candidate_filters(trades).items():
        print(name, *result)
    print("BANKNIFTY and NIFTY (sampled, armed, trailing breaches, stop breaches)")
    for args in [(500, 500, .10, 30), (1000, 500, .10, 23), (1500, 750, .20, 15),
                 (500, 500, .20, 10), (1000, 500, .20, 20)]:
        print(args, sensitivity(trades, bars, *args), "logged peaks and breaches",
              trigger_comparison(*args[:3]))
    for bank in (True, False):
        pnl = [t.realized for t in trades if t.bank == bank]
        print("BANKNIFTY" if bank else "NIFTY", "gross winners / losses in paise",
              sum(max(x, 0) for x in pnl), sum(min(x, 0) for x in pnl))


if __name__ == "__main__":
    report()
