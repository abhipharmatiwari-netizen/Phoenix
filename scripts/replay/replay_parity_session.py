"""Offline replay of a capture_parity_session timeline. All prices are integer paise."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys


def replay(events):
    """Use the recorded clock and order sequence. A bar is only a valuation proxy."""
    from app.core.dashboard_bus import DashboardBus

    days = {}
    seen = set()
    previous = None
    day = process = None
    pending = {}
    for event in events:
        ts = datetime.fromisoformat(event["at"])
        if ts.tzinfo is None or (previous and ts < previous):
            raise ValueError("Expected chronological, timezone-aware events")
        previous = ts
        if day != ts.date():
            day = ts.date()
            summary = days[day.isoformat()] = Counter()
            # Intraday sessions are independent. Never carry a prior day's
            # book or quotes into the next day or across execution modes.
            direct, mapped = DashboardBus(), DashboardBus()
            lots = {}
            marks = {}
            process = None
        kind = event["kind"]
        summary[kind] += 1
        if kind == "settings":
            process = event["process"]
            direct, mapped = DashboardBus(), DashboardBus()
            marks.clear()
        elif kind == "signals":
            summary["signals_fired"] += event["fired"]
        elif kind == "risk":
            summary["risk_zero"] += int(event["floating"] == 0)
            summary["risk_disallowed"] += int(not event["allowed"])
        elif kind == "order":
            number = event["order"]
            if number in pending or number in seen:
                raise ValueError("Reused order identity")
            pending[number] = event
            summary["different_process_and_order_modes"] += int(
                process is not None and process != event["mode"])
        elif kind == "fill":
            number = event["order"]
            acknowledgement = pending.pop(number, None)
            if not acknowledgement or any(event[k] != acknowledgement[k] for k in ("side", "mode", "contract")):
                raise ValueError("Missing or contradictory order identity")
            seen.add(number)
            mode = event["mode"]
            key = mode, event["contract"]
            qty, price = event["quantity"], event["price"]
            if qty != acknowledgement["quantity"] or qty <= 0 or price <= 0:
                raise ValueError("This baseline requires complete fills")
            signed = qty if event["side"] == "BUY" else -qty
            if key in lots:
                units, entry = lots.pop(key)
                if units != -signed:
                    raise ValueError("Only matched round trips are supported")
                summary[mode + "_gross_paise"] += units * (price - entry)
                summary[mode + "_round_trips"] += 1
            else:
                lots[key] = signed, price
            summary[mode + "_open"] = sum(m == mode for m, _ in lots)
        elif kind == "bar":
            symbol = event["contract"]
            close = datetime.fromisoformat(event["close"])
            if close > ts or (symbol in marks and marks[symbol] >= close):
                summary["ignored_bar"] += 1
                continue
            marks[symbol] = close
            label = "mapped_" + symbol
            mapped.upsert_instrument_meta(label, {"symbol": symbol, "token": symbol})
            direct.record_tick(symbol, event["price"] / 100, close)
            mapped.record_tick(label, event["price"] / 100, close)
        elif kind == "heartbeat":
            positions = [(s, units, entry) for (m, s), (units, entry) in lots.items() if m == "SHADOW"]
            if len(positions) != event["count"] or not positions:
                summary["unmatched_heartbeat"] += 1
                continue
            summary["observed_zero"] += int(event["floating"] == 0)
            legacy = total = 0
            complete = True
            for symbol, units, entry in positions:
                # Reproduce the historical direct-key fallback on the mapped book.
                old = mapped.get_last_tick(symbol)
                legacy += units * (round(old["price"] * 100) - entry) if old else 0
                price, _ = mapped.get_fresh_contract_price(symbol=symbol, as_of=ts)
                reference, _ = direct.get_fresh_contract_price(symbol=symbol, as_of=ts)
                if price != reference:
                    raise ValueError("Mapped and direct valuation disagree")
                if price is None:
                    complete = False
                else:
                    total += units * (round(price * 100) - entry)
            summary["legacy_matches"] += int(legacy == event["floating"])
            if complete:
                summary["bar_covered"] += 1
                summary["bar_differs"] += int(total != event["floating"])
            else:
                summary["insufficient_bars"] += 1
    if pending or not days:
        raise ValueError("Empty session or unresolved acknowledgement")
    return days


def _read_only(event, args):
    if event == "open":
        _, mode, flags = args
        if (mode and any(letter in mode for letter in "wax+")) or (
            flags & (os.O_CREAT | os.O_TRUNC | os.O_APPEND | os.O_WRONLY | os.O_RDWR)
        ):
            raise PermissionError("Replay forbids writes")
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.spawn")) or event in {
        "os.remove", "os.mkdir", "os.rename", "os.rmdir", "os.system", "os.link", "os.symlink",
        "os.chmod", "os.truncate", "os.startfile",
    }:
        raise PermissionError("Replay forbids external effects")


def isolated(payload: bytes) -> bytes:
    # No database client, real broker, vault or shared state path is constructed.
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
    env.update(PYTHON_DOTENV_DISABLED="1", TRADE_MODE="SHADOW",
               QUOTE_FRESHNESS_THRESHOLD_OPTIONS_SECONDS="120")
    result = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker"],
                            input=payload, env=env, capture_output=True, timeout=60)
    if result.returncode:
        raise ValueError("Isolated replay failed. Check the event schema, timestamps and fill identities.")
    return result.stdout


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        sys.addaudithook(_read_only)
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        payload = json.load(sys.stdin)
        if payload["version"] != 1:
            raise ValueError("Unsupported capture")
        print(json.dumps(replay(payload["events"]), sort_keys=True, indent=2))
    elif len(sys.argv) == 2:
        raw = Path(sys.argv[1]).read_bytes()
        first = isolated(raw)
        if first != isolated(raw):
            raise SystemExit("Nondeterministic replay")
        sys.stdout.buffer.write(first)
    else:
        raise SystemExit("Pass the path of a sanitized capture")
