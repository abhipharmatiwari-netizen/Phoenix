"""Local, read-only Phoenix monitoring. Only sanitized summaries leave the machine."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / ".artifacts" / "shadow_sessions"
DOCS = ROOT / "docs"
REPO = "abhipharmatiwari-netizen/Phoenix"
IST = timezone(timedelta(hours=5, minutes=30))
SLOTS = (*(f"{h:02}:00" for h in range(9, 16)), "15:30")
BACKEND = "phoenix-v9-backend"
WEB = "phoenix-v9-web"
# Only fixed classifications and numeric aggregates may enter reports or issues.
RULES = {
    "Admin dashboard checks returned HTTP 401": r"/admin/.*\b401\b",
    "Network timeout while fetching market quotes": r"quote fetch failed.*timed out",
    "Indicator reset after a missing interval": r"Resetting indicator state.*stale_gap",
    "Future-dated valuation rejected": r"mark\.unavailable:.*reason=future_quote",
    "Incomplete daily reference levels": r"daily_reference_levels_incomplete|Historical fetch failed for",
    "Flat-position recovery after exits": r"broker-flat position-authority auto-recovery cleared",
    "System trailing exits used the ownership bypass": r"ORDER_POSITION_OWNERSHIP_BYPASS.*position_trailing_lock",
    "Position trailing lock submitted protective exits": r"POSITION_TRAILING_LOCK_EXIT_SUBMITTED",
    "Close hook reported no tracked open position": r"on_close_position: no tracked open position",
    "Unexpected LIVE order evidence": r"execution_mode[=: ]+live\b|broker_call_blocked=false|live_order_placed",
    "Execution mode conflict": r"mode_conflict|mode_transition_block|unverified_shadow|mode_mismatch",
    "Missing or stale valuation": r"unavailable_marks=[1-9]|unrealized_pnl=unavailable|stale[_ ](?:quote|ltp|price|mark)|ltp_unavailable",
    "Quote or tick failure": r"quote fetch failed|tick.*(?:dropped|out.of.order)|feed.*(?:stale|lagging)|crossed_book|invalid_depth|missing_execution_side",
    "Broker or stream disconnect": r"socket.*(?:lost|disconnect|closed|error)|reconnect(?:ing|ed)|connection (?:reset|refused)|timed? ?out",
    "Authentication failure": r"invalid token|unauthori[sz]ed|login failed|token expired|authentication[_ ]failed",
    "Exit quantity exceeded the held position": r"ORDER_EXIT_QTY_CLAMPED_TO_POSITION",
    "Capital price unavailable": r"CAPITAL_NOTIONAL_MISSING|missing_or_non_positive_price_fail_closed",
    "Risk or safety intervention": r"kill[_ -]switch[ _](?:active|activated|tripped)|max_daily_loss_(?:hit|breach)|drawdown.*breach|safety_hold",
    "State or order discrepancy": r"duplicate_fill|orphan[_ ]|reconcil\w*[_ ](?:failed|mismatch)|degraded_scope[s]?=[1-9]|ledger_pnl_mismatch|unknown_order_id",
    "Virtual order rejection": r"shadow_fill_rejected|shadow_pending_terminal|order_lifecycle_terminal_reject",
    "Margin discrepancy": r"insufficient_margin|margin_unavailable|unverified_pending_margin|available_balance=-[0-9]",
    "HTTP server error": r'HTTP/[\d.]+"? 5\d\d\b|upstream timed out|no live upstreams',
    "Unhandled exception": r"Traceback \(most recent call last\)",
    "Storage failure": r"database.*(?:failed|error|unavailable)|deadlock detected|failed to persist|disk full",
}
PATTERNS = [(name, re.compile(rule, re.I)) for name, rule in RULES.items()]
PROBLEMS = {
    "wrong_mode": "Backend outside SHADOW", "checkpoint": "Checkpoint outside active SHADOW",
    "degraded": "Degraded position authority", "recovery": "Unresolved recovery record",
    "missing_marker": "Trade missing processed marker", "mismatch": "Book versus ledger discrepancy",
    "nonvirtual_trades": "Nonvirtual ledger activity", "probe_failed": "Database or authority check unavailable",
    "unverified_book": "Virtual book provenance missing",
}
EVENTS = {
    "heartbeats": "SHADOW_HEARTBEAT", "fills": "shadow_fill_model_applied",
    "submissions": r"\bORDER_PLACED\b", "rejections": "shadow_fill_rejected",
    "terminal": "ORDER_LIFECYCLE_TERMINAL_FILL", "fallback": "shadow_fill_model_applied.*(?:source=ltp_fallback|raw_ltp=)",
    "trailing": "POSITION_TRAILING_LOCK_EXIT_SUBMITTED",
}
COMPONENTS = ("account_runner", "universe_builder", "order_lifecycle", "capital_engine", "risk_engine",
              "shadow_client", "multi_instrument_stream", "router", "pnl_engine", "exit_engines",
              "position_ownership", "websocket", "hub", "postgres", "profit_lock", "position_trailing_lock")


def trading_dates(start, count=10):
    calendars = json.loads((ROOT / "app/config/market_holidays.json").read_text(encoding="utf-8"))["holidays"]
    closed = set(calendars["NSE"]) | set(calendars["BSE"])
    days = []
    while len(days) < count:
        if start.weekday() < 5 and start.isoformat() not in closed:
            days.append(start.isoformat())
        start += timedelta(days=1)
    return days


def run(args, *, stdin=None, timeout=75):
    # Never print commands' raw output, even on authentication or connection errors.
    result = subprocess.run(args, cwd=ROOT, input=stdin, capture_output=True, timeout=timeout,
                            encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("Service unavailable")
    return result.stdout, result.stderr


def stamp(text):
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(IST)
    except ValueError:
        return None


def classify(lines, source, start, end):
    findings, totals, beats = {}, Counter(), []

    def note(code, when):
        record = findings.setdefault(code, {"count": 0, "first": when, "last": when})
        record["count"] += 1
        record["first"] = min(record["first"], when)
        record["last"] = max(record["last"], when)

    for line in lines:
        raw, _, msg = line.partition(" ")
        ts = stamp(raw)
        if ts is None or not start <= ts < end:
            continue
        totals["lines"] += 1
        if source == "backend":
            if "position.exit_flat_confirmed" in msg:
                confirmed = re.search(r"\bcount=(\d+)", msg)
                if confirmed:
                    totals["confirmed"] += int(confirmed[1])
            if "ENTRY_BLOCKED_COOLOFF" in msg and "[WARNING]" in msg:
                totals["cooldowns"] += 1
            if "POSITION_TRAILING_LOCK_SKIPPED_KILL_SWITCH" in msg:
                totals["held_trailing_checks"] += 1
            if "Resetting indicator state" in msg and "session_rollover" in msg:
                totals["session_rollovers"] += 1
            if "universe.quote_recovered" in msg:
                totals["quote_recoveries"] += 1
            if "SIGNAL_SUMMARY" in msg:
                # Anchoring at the word boundary excludes totals_fired, etc.
                for field, value in re.findall(r"\b(checked|fired|orders_submitted|orders_blocked)=(\d+)", msg):
                    totals[field] += int(value)
            for event, pattern in EVENTS.items():
                if re.search(pattern, msg, re.I):
                    totals[event] += 1
                    if event == "heartbeats":
                        beats.append(ts)
        codes = [name for name, pattern in PATTERNS if pattern.search(msg)]
        if "Admin dashboard checks returned HTTP 401" in codes:
            codes = [c for c in codes if c != "Authentication failure"]
        if "HTTP server error" in codes:
            # Keep only status and fixed route classes, never request paths or query strings.
            match = re.search(r'HTTP/[\d.]+"? (5\d\d)\b', msg)
            kind = "readyz" if re.search(r"\bGET /readyz(?:[? ]|$)", msg) else "other"
            status = match[1] if match else "upstream"
            totals[f"{source}_{kind}_{status}"] += 1
        if "Network timeout while fetching market quotes" in codes:
            codes = [c for c in codes if c not in {"Quote or tick failure", "Broker or stream disconnect"}]
        if not codes and not re.search(r"\b(ERROR|CRITICAL|FATAL|alert|crit)\b", msg, re.I):
            if "ENTRY_BLOCKED_COOLOFF" in msg or ("Resetting indicator state" in msg and "session_rollover" in msg):
                continue
        if not codes and re.search(r"\[(?:WARN(?:ING)?|ERROR|CRITICAL|FATAL|alert|crit)\]|\b(?:ERROR|CRITICAL|WARNING):", msg, re.I):
            level = "Warning" if re.search("warn", msg, re.I) else "Error"
            subsystem = next((x for x in COMPONENTS if x in msg[:120]), source)
            codes = [f"{level} from {subsystem}"]
        for code in codes:
            note(code, ts.strftime("%H:%M:%S"))
    if source == "backend":
        points = [start, *sorted(beats), end]
        if any(b - a > timedelta(minutes=3) for a, b in zip(points, points[1:])):
            note("Heartbeat coverage gap", end.strftime("%H:%M:%S"))
    return findings, dict(totals)


def probe(script, *args):
    body = (ROOT / "scripts" / "ops" / script).read_text(encoding="utf-8-sig")
    out, _ = run(["docker", "exec", "-i", BACKEND, "python", "-I", "-B", "-", *args], stdin=body)
    return json.loads(out)


def review(start, end, now, *, closing=False):
    observations, counts, metrics = {}, Counter(), {}
    late = now - end > timedelta(minutes=5)

    def flag(code):
        value = end.strftime("%H:%M:%S")
        observations[code] = {"count": 1, "first": value, "last": value}

    if late:
        flag("Scheduled review delayed")
    for container, source in ((BACKEND, "backend"), (WEB, "nginx")):
        try:
            status, _ = run(["docker", "inspect", "-f", "{{.State.StartedAt}} {{.State.Health.Status}}", container])
            boot, health = status.strip().split()
            if health != "healthy":
                flag(f"Unhealthy {source} container")
            started_at = stamp(boot)
            if not started_at or started_at > start:
                flag(f"Container restart or incomplete {source} logs")
                if started_at:
                    counts[f"{source}_uncovered_seconds"] = int((min(started_at, end) - start).total_seconds())
            data = run(["docker", "logs", "--timestamps", "--since", start.isoformat(), "--until", end.isoformat(), container])
            hits, events = classify((data[0] + "\n" + data[1]).splitlines(), source, start, end)
            for code, occurrence in hits.items():
                if source == "nginx" and code == "Admin dashboard checks returned HTTP 401":
                    # The same request traverses nginx and the backend BFF.
                    # Preserve both observations without filing two incidents.
                    counts["nginx_401"] += occurrence["count"]
                    observations.setdefault(code, occurrence)
                else:
                    observations[code if source == "backend" else f"{source} {code}"] = occurrence
            counts.update(events)
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
            flag(f"Unable to review {source} logs")
    if late and not (closing and now.date() == end.date()):
        flag("Historical runtime snapshot unavailable")
        return {"findings": observations, "counts": dict(counts), "metrics": metrics}
    try:
        web = HTTPConnection("127.0.0.1", 80, timeout=10)
        web.request("GET", "/readyz")
        resp = web.getresponse()
        if resp.status != 200 or json.loads(resp.read()).get("ready") is not True:
            flag("Public readiness failed")
    except Exception:
        flag("Public readiness unavailable")
    finally:
        web.close()
    try:
        state = probe("check_shadow_deployment.py", "runtime")
        if not state["ready"] or state["runners"] != 1:
            flag("Runner readiness or safety hold")
    except Exception:
        flag("SHADOW mode or safety check unavailable")
    try:
        raw = probe("shadow_session_probe.py")
        if closing and raw.get("mismatch"):
            time.sleep(30)
            raw = probe("shadow_session_probe.py")
        metrics = {key: value for key, value in raw.items() if type(value) in (int, float)}
        for key, code in PROBLEMS.items():
            if metrics.get(key):
                flag(code)
        if closing and any(metrics.get(key) for key in ("positions", "open_orders", "active_outbox", "nonflat_internal")):
            flag("Exposure or pending orders at close")
    except Exception:
        flag("Position or ledger check unavailable")
    return {"findings": observations, "counts": dict(counts), "metrics": metrics}


def save(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".new")
    temp.write_text(text, encoding="utf-8", newline="\n")
    temp.replace(path)


def aggregate(windows):
    """Group repeated symptoms and keep every affected hourly interval."""
    result = {}
    for slot, window in sorted(windows.items()):
        for name, sample in window["findings"].items():
            row = result.setdefault(name, {"count": 0, "first": sample["first"], "last": sample["last"], "slots": []})
            row["count"] += sample["count"]
            row["last"] = sample["last"]
            row["slots"].append(slot)
    return result


def file_issues(day, windows, links):
    findings = aggregate(windows)
    if not findings or all(k in links for k in findings):
        return
    result, _ = run(["gh", "issue", "list", "--repo", REPO, "--state", "open", "--limit", "300",
                     "--json", "number,title"])
    existing = {i["title"]: int(i["number"]) for i in json.loads(result)}
    for name, row in sorted(findings.items()):
        if name in links:
            continue
        title = f"[SHADOW review] {name}"
        tag = f"<!-- phoenix-review-{day} -->"
        body = (f"{tag}\nPhoenix SHADOW observation on {day} IST for #406.\n\n"
                f"**{name}** appeared {row['count']} time(s) between {row['first']} and {row['last']}. "
                f"Review windows ending at {', '.join(row['slots'])} IST.\n\n"
                "Review the corresponding local Docker logs and reconcile against the account snapshot. "
                "This is an observation for investigation. A risk rejection can be expected behavior. "
                "Reproduce with a broker double before changing execution or safety logic.")
        if title in existing:
            number = existing[title]
            history, _ = run(["gh", "issue", "view", str(number), "--repo", REPO, "--json", "body,comments"])
            previous = json.loads(history)
            if not any(tag in entry.get("body", "") for entry in (previous, *previous["comments"])):
                run(["gh", "issue", "comment", str(number), "--repo", REPO, "--body-file", "-"], stdin=body)
        else:
            url, _ = run(["gh", "issue", "create", "--repo", REPO, "--title", title, "--body-file", "-"], stdin=body)
            number = int(url.strip().rsplit("/", 1)[-1])
        links[name] = number


def document(day, windows, links):
    findings = aggregate(windows)
    totals = Counter()
    for window in windows.values():
        totals.update(window["counts"])
    done = "15:30" in windows
    state = "End-of-day summary" if done else "Intraday review"
    lines = [
        f"# Phoenix SHADOW · {day}", "", f"## {state}", "",
        f"{len(windows)} of 8 scheduled windows recorded. {len(findings)} distinct findings. "
        f"{totals['lines']} log lines, {totals['heartbeats']} heartbeats, {totals['fired']} signals fired, "
        f"{totals['orders_submitted']} strategy submissions, {totals['orders_blocked']} strategy blocks, "
        f"{totals['trailing']} trailing exits, {totals['submissions']} placements, {totals['fills']} fill slices, "
        f"{totals['fallback']} fills using LTP and {totals['rejections']} immediate rejections.", "",
        f"Additional observations include {totals['confirmed']} verified flat exit confirmations, "
        f"{totals['cooldowns']} EMA20 cooldown blocks, {totals['quote_recoveries']} recovered quote batches "
        f"and {totals['nginx_401']} nginx 401 log lines. HTTP counts from different layers can overlap.", "",
        f"Recorded {totals['held_trailing_checks']} trailing hold messages and "
        f"{totals['session_rollovers']} session rollover resets. Time before the current container started "
        f"was {totals['backend_uncovered_seconds']}s for the backend and {totals['nginx_uncovered_seconds']}s for nginx.", "",
        "HTTP failures by layer, route class and status appear below when available.",
        *[f"- {key.replace('_', ' ')} × {totals[key]}" for key in sorted(totals)
          if re.fullmatch(r"(backend|nginx)_(readyz|other)_(5\d\d|upstream)", key)], "",
        "Times are IST. The opening check includes five pre-open minutes. Counts describe log events. "
        "One terminal trade can include several fills. Ledger figures are cumulative from 09:00 and allow "
        "three minutes for reconciliation during the session. A dash means the snapshot was unavailable.", "",
        "| Window end | Lines | Beats | Signals | Placements | Fills | Positions | Open orders | Trades | Realized ₹ | Fees ₹ | Findings |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for slot, item in sorted(windows.items()):
        stats = item["counts"]
        values = [item["metrics"].get(k, "–") for k in ("positions", "open_orders", "ledger_rows", "realized", "fees")]
        cells = [slot, stats.get("lines", 0), stats.get("heartbeats", 0), stats.get("fired", 0),
                 stats.get("submissions", 0), stats.get("fills", 0), *values,
                 ", ".join(sorted(item["findings"])) or "None detected"]
        lines.append("| " + " | ".join(str(v) for v in cells) + " |")
    lines.extend(["", "## Discrepancies", ""])
    for name, item in sorted(findings.items()):
        ref = (f"[#{links[name]}](https://github.com/{REPO}/issues/{links[name]})"
               if name in links else "Issue pending")
        lines.append(f"- **{name}** · {item['count']} observations from {item['first']} to {item['last']} · {ref}")
    if not findings:
        lines.append("No discrepancies detected by the automated checks in the recorded windows.")
    report = f"observations/SHADOW-{day}.md"
    save(DOCS / report, "\n".join(lines) + "\n")
    if done:
        checklist = DOCS / "SHADOW-LIVE Parity Checklist.md"
        text = checklist.read_text(encoding="utf-8")
        label = f"- [{day}]({report})"
        summary = (f"{label} · {len(windows)}/8 windows recorded · {len(findings)} distinct findings · "
                   f"{len(links)} linked issues")
        header = "## SHADOW trading session observations"
        if header not in text:
            text = text.rstrip() + "\n\n" + header + "\n"
        if label in text:
            text = "\n".join(summary if line.startswith(label) else line for line in text.splitlines()) + "\n"
        else:
            text = text.replace(header, header + "\n\n" + summary, 1)
        save(checklist, text)


def process(day, now):
    path = DATA / f"{day}.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"windows": {}, "issues": {}}
    windows, links = state["windows"], state["issues"]
    changed = False
    start = datetime.fromisoformat(day + "T08:55:00").replace(tzinfo=IST)
    for slot in SLOTS:
        end = datetime.fromisoformat(day + "T" + slot).replace(tzinfo=IST)
        if end > now:
            break
        if slot not in windows:
            windows[slot] = review(start, end, now, closing=slot == "15:30")
            changed = True
            save(path, json.dumps(state, indent=2))
        start = end
    if not windows:
        return True
    if "15:30" in windows and not state.get("completed"):
        counts = Counter()
        for window in windows.values():
            counts.update(window["counts"])
        if windows["15:30"]["metrics"].get("ledger_rows") and (not counts["submissions"] or not counts["fills"]):
            windows["15:30"]["findings"]["Session summary missed signal and order events from the previous image"] = {
                "first": "15:30:00", "last": "15:30:00", "count": 1,
            }
        try:
            file_issues(day, windows, links)
        except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError, KeyError):
            print("Issue delivery pending. The next local run will retry.")
        save(path, json.dumps(state, indent=2))
        document(day, windows, links)
        state["completed"] = len(links) == len(aggregate(windows))
        save(path, json.dumps(state, indent=2))
        return state["completed"]
    if changed:
        document(day, windows, links)
    return True


def main():
    parser = argparse.ArgumentParser()
    options = parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--preview", action="store_true", help="Read checks only, without reports or GitHub writes")
    options.add_argument("--plan", type=date.fromisoformat)
    options.add_argument("--dates", help="Comma-separated ISO session dates from the local task")
    args = parser.parse_args()
    now = datetime.now(IST)
    if args.plan:
        print(",".join(trading_dates(args.plan)))
    elif args.preview:
        print(json.dumps(review(now - timedelta(minutes=10), now, now), indent=2))
    else:
        days = sorted({date.fromisoformat(value) for value in args.dates.split(",")})
        if len(days) > 10 or any(day.weekday() > 4 for day in days):
            parser.error("Expected at most ten trading weekdays")
        ok = True
        for day in days:
            if day <= now.date():
                ok &= process(day.isoformat(), now)
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
