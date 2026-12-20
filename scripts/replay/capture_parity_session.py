"""Export an allowlisted timeline from dated Docker log folders. No broker access."""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import re

IST = timezone(timedelta(hours=5, minutes=30))
STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) ")
BAR = re.compile(r"BAR CLOSED \| (\w+) \| tf=30s \| start_ist=(\S+) close=([\d.]+)")
CONTRACT = re.compile(r"([A-Z]+)\d{2}[A-Z]{3}\d{2}(\d+)(CE|PE)")
KEYS = re.compile(r"\b([a-z_]+)=([^\s|,]+)")
EVENTS = {
    "ORDER_REJECTED_LOT_CAP": "lot_rejection",
    "ORDER_REJECTED_BY_RISK": "risk_rejection",
    "ORDER_PASSED_RISK": "risk_pass",
    "POSITION_TRAILING_LOCK_EXIT_SUBMITTED": "trailing_request",
}


def paise(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def local(value):
    ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        raise ValueError("Ambiguous timestamp")
    return ts.astimezone(IST)


def capture(root: Path, start: date, end: date):
    """Keep raw identifiers only in memory. Resolve acknowledgements before export."""
    rows, archived = [], []
    folders = []
    for day in sorted(root.iterdir()):
        if not day.is_dir() or not re.fullmatch(r"\d{4}-\d\d-\d\d", day.name):
            continue
        if start <= date.fromisoformat(day.name) <= end + timedelta(days=1):
            folders.append(day)
            file = day / "orders.csv"
            if file.exists():
                with file.open(encoding="utf-8-sig", newline="") as stream:
                    for row in csv.DictReader(stream):
                        if start <= local(row["created_at"]).date() <= end:
                            rows.append(row)
    if not rows:
        raise ValueError("No retained orders for the selected dates")
    accounts = {(r["tenant_id"], r["broker_account_id"]) for r in rows}
    if len(accounts) != 1:
        raise ValueError("Capture one tenant and account at a time")
    tenant, account = accounts.pop()
    symbols = {}
    labels = defaultdict(set)
    for r in sorted(rows, key=lambda x: x["created_at"]):
        symbol = r["symbol"]
        match = CONTRACT.fullmatch(symbol)
        if not match:
            raise ValueError("Expected a dated option contract")
        underlying, strike, right = match.groups()
        alias = symbols.setdefault(symbol, f"C{len(symbols)+1:03d}{right}")
        labels[(local(r["created_at"]).date(), f"{underlying}_ATM_{right}_{strike}")].add(alias)

    def emit(ts, kind, **fields):
        if start <= ts.date() <= end:
            archived.append(dict(at=ts.isoformat(timespec="microseconds"), kind=kind, **fields))

    index = defaultdict(list)
    for row in rows:
        ts = local(row["created_at"])
        index[(ts.date(), row["broker_order_id"], row["symbol"])].append(row)

    for folder in folders:
        for file in sorted(folder.glob("strategy_runtime_startup_snapshot_*.json")):
            data = json.loads(file.read_text(encoding="utf-8-sig"))
            env = data["env_overrides"]
            process = data["trade_mode"]
            if process not in ("LIVE", "SHADOW", "PAPER"):
                raise ValueError("Unrecognized process mode")
            # Never copy env_overrides, any raw snapshot, or an arbitrary string.
            settings = {k: int(env[k]) for k in (
                "BANKNIFTY_EMA20_LOTS", "NIFTY_EMA20_LOTS",
                "BANKNIFTY_EMA20_ENTRY_COOLOFF_SECONDS", "NIFTY_EMA20_ENTRY_COOLOFF_SECONDS",
            ) if k in env}
            emit(local(data["process_start_ts"]), "settings", process=process, values=settings)
        attribution = folder / "exit_attribution.jsonl"
        if attribution.is_file():
            for line in attribution.read_text(encoding="utf-8-sig").splitlines():
                info = json.loads(line)
                if info.get("broker_symbol") in symbols:
                    why = info["reason"]
                    emit(local(info["ts"]), "exit", contract=symbols[info["broker_symbol"]],
                         reason=why if why in {"EOD", "TRAIL", "SL", "TP"} else "other")
        for file in sorted(folder.glob("app*.log*")):
            with file.open(encoding="utf-8-sig", errors="replace") as lines:
                for line in lines:
                    if not any(s in line for s in ("SHADOW_HEARTBEAT ", "event_type=", "BAR CLOSED | ",
                                                   "[SIGNAL_SUMMARY]", "shadow_fill_model_applied ")):
                        continue
                    stamp = STAMP.match(line)
                    if not stamp:
                        continue
                    ts = datetime.strptime(stamp[1], "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=IST)
                    if not start <= ts.date() <= end:
                        continue
                    if "BAR CLOSED | " in line:
                        bar = BAR.search(line)
                        if bar and len(labels.get((ts.date(), bar[1]), ())) == 1:
                            close = local(bar[2]) + timedelta(seconds=30)
                            emit(ts, "bar", contract=next(iter(labels[ts.date(), bar[1]])),
                                 price=paise(bar[3]), close=close.isoformat())
                        continue
                    fields = dict(KEYS.findall(line))
                    if fields.get("broker_account_id", account) != account or fields.get("tenant_id", tenant) != tenant:
                        continue
                    event = fields.get("event_type")
                    if "[SIGNAL_SUMMARY]" in line:
                        emit(ts, "signals", **{k: int(fields[k]) for k in (
                            "checked", "fired", "orders_submitted", "orders_blocked")})
                    elif "SHADOW_HEARTBEAT " in line and int(fields["positions"]):
                        value = fields["unrealized_pnl"]
                        emit(ts, "heartbeat", count=int(fields["positions"]),
                             floating=None if value in {"None", "unavailable", "NA"} else paise(value))
                    elif "shadow_fill_model_applied " in line and fields.get("symbol") in symbols:
                        emit(ts, "fill_quote", contract=symbols[fields["symbol"]],
                             price=paise(fields["raw_ltp"]), simulated_ms=int(fields["latency_ms"]))
                    elif event == "RISK_CHECK":
                        emit(ts, "risk", floating=paise(fields["unrealized_pnl"]),
                             realized=paise(fields["realized_pnl"]), limit=paise(fields["max_daily_loss"]),
                             allowed=fields["allowed"].lower() == "true")
                    elif event == "ORDER_REJECTED_BY_RISK" and fields.get("origin") == "capital":
                        emit(ts, "capital_rejection")
                    elif event in EVENTS:
                        emit(ts, EVENTS[event])
                    elif event in ("ORDER_PLACED", "ORDER_LIFECYCLE_TERMINAL_FILL"):
                        symbol = fields.get("instrument")
                        key = (ts.date(), fields.get("broker_order_id"), symbol)
                        candidates = index.get(key, [])
                        if len(candidates) != 1:
                            emit(ts, "unmatched_order")
                            continue
                        row = candidates[0]
                        if event == "ORDER_PLACED":
                            mode = fields.get("execution_mode")
                            if "_mode" in row:
                                raise ValueError("Ambiguous order acknowledgement")
                            if (mode, fields.get("virtual")) not in {("LIVE", "False"), ("SHADOW", "True")}:
                                raise ValueError("Order mode evidence missing")
                            row["_mode"] = mode
                        else:
                            if "_fill" in row:
                                raise ValueError("Ambiguous terminal report")
                            row["_fill"] = (ts, int(fields["filled_qty"]), paise(fields["price"]))

    for i, row in enumerate(sorted(rows, key=lambda r: r["created_at"]), 1):
        ts = local(row["created_at"])
        side, mode = row["side"], row.get("_mode")
        if side not in {"BUY", "SELL"} or mode is None or row["execution_mode"] not in {mode, "UNKNOWN"}:
            raise ValueError("Missing or conflicting order evidence")
        args = dict(order=i, mode=mode, contract=symbols[row["symbol"]], side=side)
        emit(ts, "order", quantity=int(row["quantity"]), **args)
        if row.get("_fill"):
            if int(row["filled_quantity"]):
                raise ValueError("Duplicate fill sources")
            ts, qty, price = row["_fill"]
            source = "terminal"
        elif row["status"] == "FILLED" and int(row["filled_quantity"]):
            qty, price, source = int(row["filled_quantity"]), paise(row["average_price"]), "order_csv"
        else:
            continue
        if not 0 < qty <= int(row["quantity"]) or price <= 0:
            raise ValueError("Invalid historical fill")
        emit(ts, "fill", quantity=qty, price=price, source=source, **args)
    return {"version": 1, "events": sorted(archived, key=lambda r: r["at"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", type=Path)
    parser.add_argument("start", type=date.fromisoformat)
    parser.add_argument("end", type=date.fromisoformat)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    timeline = capture(args.logs, args.start, args.end)
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(timeline, f, sort_keys=True, separators=(",", ":"))
    print(f"Captured {len(timeline['events'])} allowlisted events.")


if __name__ == "__main__":
    main()
