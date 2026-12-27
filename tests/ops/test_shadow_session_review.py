"""Local review tests. All service and issue writes are test doubles."""

import json
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest

from scripts.ops import shadow_session_review as review

DAY = "2026-12-21"
OPEN = datetime(2026, 12, 21, 9, tzinfo=review.IST)


def test_ten_trading_dates_exclude_weekends_and_christmas():
    dates = review.trading_dates(date.fromisoformat(DAY))
    assert dates[0] == DAY and dates[-1] == "2027-01-04"
    assert len(dates) == len(set(dates)) == 10
    assert "2026-12-25" not in dates
    assert all(date.fromisoformat(d).weekday() < 5 for d in dates)


def test_log_boundaries_classification_and_redaction():
    lines = [
        "2026-12-21T03:29:59.999999999Z [ERROR] before",
        "2026-12-21T03:30:00.123456789Z SHADOW_HEARTBEAT unavailable_marks=1",
        "2026-12-21T03:31:00Z [WARNING] app.orders.router: unrelated fixture-private",
        "2026-12-21T03:31:35Z [INFO] execution_mode=LIVE fixture-private",
        "2026-12-21T03:32:00Z [ERROR] excluded fixture-private",
    ]
    hits, totals = review.classify(lines, "backend", OPEN, OPEN + timedelta(minutes=2))
    assert totals == {"heartbeats": 1, "lines": 3}
    assert set(hits) == {"Unexpected LIVE order evidence", "Missing or stale valuation", "Warning from router"}
    assert "fixture-private" not in json.dumps(hits)
    gaps, _ = review.classify([], "backend", OPEN, OPEN + timedelta(hours=1))
    assert "Heartbeat coverage gap" in gaps


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "DOCS", tmp_path)
    monkeypatch.setattr(review, "DATA", tmp_path / "local")
    checklist = tmp_path / "SHADOW-LIVE Parity Checklist.md"
    checklist.write_text("# Checklist\n", encoding="utf-8")
    observer = Mock(return_value={"findings": {"Heartbeat coverage gap": {
        "count": 2, "first": "09:01:00", "last": "09:03:00",
    }}, "counts": {"lines": 12, "heartbeats": 2}, "metrics": {"positions": 0}})
    monkeypatch.setattr(review, "review", observer)
    return observer, checklist


def test_close_collects_final_half_hour_and_one_issue_per_discrepancy(session, monkeypatch):
    observer, checklist = session
    cli = Mock(side_effect=[("[]", ""), ("https://github.com/example/test/issues/123", "")])
    monkeypatch.setattr(review, "run", cli)
    assert review.process(DAY, OPEN - timedelta(seconds=1))
    assert not observer.called
    assert review.process(DAY, OPEN)
    assert observer.call_count == 1 and not cli.called
    assert review.process(DAY, OPEN + timedelta(hours=6))
    assert observer.call_count == 7 and not cli.called
    close = OPEN + timedelta(hours=6, minutes=30)
    for now in (close, close + timedelta(minutes=10)):
        assert review.process(DAY, now)
    assert observer.call_count == 8 and cli.call_count == 2
    assert observer.call_args.args[:2] == (close - timedelta(minutes=30), close)
    assert observer.call_args.kwargs["closing"]
    assert "16 time(s)" in cli.call_args.kwargs["stdin"]
    assert checklist.read_text(encoding="utf-8").count(DAY + "]") == 1
    report = (review.DOCS / "observations" / f"SHADOW-{DAY}.md").read_text(encoding="utf-8")
    assert "#123" in report and "End-of-day" in report and "96 log lines" in report


def test_retry_reuses_issue_and_does_not_repeat_comment(session, monkeypatch):
    existing = json.dumps([{"number": 456, "title": "[SHADOW review] Heartbeat coverage gap"}])
    history = json.dumps({"body": "previous report", "comments": [{"body": f"<!-- phoenix-review-{DAY} -->"}]})
    cli = Mock(side_effect=[RuntimeError("offline"), (existing, ""), (history, "")])
    monkeypatch.setattr(review, "run", cli)
    assert not review.process(DAY, OPEN + timedelta(hours=7))
    assert review.process(DAY, OPEN + timedelta(hours=8))
    assert cli.call_count == 3
    assert session[0].call_count == 8
    assert session[1].read_text(encoding="utf-8").count(DAY + "]") == 1


def test_unavailable_logs_never_count_as_clean(monkeypatch):
    monkeypatch.setattr(review, "run", Mock(side_effect=RuntimeError("fixture-private")))
    result = review.review(OPEN, OPEN + timedelta(hours=1), OPEN + timedelta(hours=4))
    assert {"Unable to review backend logs", "Unable to review nginx logs", "Scheduled review delayed",
            "Historical runtime snapshot unavailable"} <= set(result["findings"])
    assert "fixture-private" not in json.dumps(result)


def test_pre_phase5_and_current_log_formats_match_orders_without_duplicate_totals():
    prefix = "2026-12-21T03:30:15Z "
    logs = [
        "[SIGNAL_SUMMARY] window=60.0s checked=123 fired=3 orders_submitted=3 orders_blocked=0 totals_fired=42",
        "event_type=ORDER_PLACED",
        "shadow_fill_model_applied raw_ltp=100 fill_price=101",
        "shadow_fill_model_applied source=ltp_fallback",
        "shadow_fill_model_applied source=bid",
        "[WARNING] event_type=POSITION_TRAILING_LOCK_EXIT_SUBMITTED",
        "GET /admin/health/summary HTTP/1.1 401 Unauthorized",
        "[WARNING] Quote fetch failed for NSE. Read timed out",
    ]
    findings, counts = review.classify([prefix + m for m in logs], "backend", OPEN, OPEN + timedelta(minutes=1))
    assert counts["fired"] == counts["orders_submitted"] == 3
    assert counts["trailing"] == counts["submissions"] == 1
    assert counts["fills"] == 3 and counts["fallback"] == 2
    assert set(findings) == {"Network timeout while fetching market quotes", "Admin dashboard checks returned HTTP 401",
                             "Position trailing lock submitted protective exits"}


def test_expected_cooloff_and_confirmations_separate_from_mark_and_gap_findings():
    messages = ["[WARNING] ENTRY_BLOCKED_COOLOFF", "position.exit_flat_confirmed count=2",
                "universe.quote_recovered attempts=2", "[WARNING] mark.unavailable: reason=future_quote",
                "[WARNING] Resetting indicator state due to stale_gap"]
    findings, counts = review.classify([f"{OPEN.isoformat()} {line}" for line in messages],
                                       "backend", OPEN, OPEN + timedelta(minutes=2))
    assert counts["cooldowns"] == counts["quote_recoveries"] == 1
    assert counts["confirmed"] == 2
    assert set(findings) == {"Future-dated valuation rejected", "Indicator reset after a missing interval"}


def test_reviewer_preserves_safety_signals_and_redacts_http_details():
    lines = [
        "[WARNING] Resetting indicator state due to session_rollover",
        "[ERROR] Kill-switch activated",
        "[WARNING] ENTRY_BLOCKED_COOLOFF execution_mode=LIVE",
        "[WARNING] ORDER_EXIT_QTY_CLAMPED_TO_POSITION",
        "[WARNING] CAPITAL_NOTIONAL_MISSING",
        '[INFO] "GET /readyz?private HTTP/1.1" 503',
        '[INFO] "GET /private HTTP/1.1" 500',
    ]
    findings, counts = review.classify([f"{OPEN.isoformat()} {line}" for line in lines],
                                       "backend", OPEN, OPEN + timedelta(minutes=2))
    assert counts["backend_readyz_503"] == counts["backend_other_500"] == 1
    assert counts["session_rollovers"] == 1
    assert findings["HTTP server error"]["count"] == 2
    assert "Unexpected LIVE order evidence" in findings and "Risk or safety intervention" in findings
    assert "Exit quantity exceeded the held position" in findings
    assert "Capital price unavailable" in findings
    assert "Warning from backend" not in findings
    assert "private" not in json.dumps([counts, findings])
