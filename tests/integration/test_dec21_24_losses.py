"""Frozen, de-identified SHADOW data. Replays do not require network access."""

from collections import Counter
from dataclasses import replace
from datetime import timedelta
import socket

import pytest

from scripts.replay.dec21_24_losses import (
    ATTRIBUTION, DATA, HOLDS, Event, instant, metrics, reconcile, screen, sessions, tables,
)
from scripts.replay.dec22_sensitivity import tape


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected transport during loss replay")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


def test_verified_ledger_and_readable_report():
    days = sessions()
    trades = [t for events in days.values() for t in reconcile(events)]
    assert sum(len(t.marks) for t in trades) == 1221
    assert metrics(trades) == (56, 10, -2460075, -540900, 1163850, -55200)
    assert Counter(t.reason for t in trades) == dict(trailing=45, TP=1, SL=3, EOD=3, drawdown=4)
    assert [sum(t.pnl for t in trades if t.reason == reason) for reason in ("SL", "drawdown", "EOD")] == [
        -1162275, -919050, -378750,
    ]
    for t in trades:
        if t.pnl >= 0:
            continue
        e = t.entry
        for bar in t.marks:
            high = bar.high if bar.ts - e.ts >= timedelta(seconds=30) else bar.price
            assert 100 * (high - e.price) < e.stop * e.price
        if t.reason == "SL":
            decision, _ = ATTRIBUTION[e.ts.day, e.symbol[-7:]]
            assert e.price * (100 + e.stop) <= decision * 100 <= t.exit.price * 100
    report = DATA.parents[3] / "docs/observations/SHADOW-2026-12-21-24-loss-replay.md"
    assert report.read_text(encoding="utf8").endswith(tables())


def test_reject_mismatched_fill_or_entry_during_hold():
    rows = sessions()[23]
    with pytest.raises(ValueError, match="fill mismatch"):
        reconcile([*rows[:-1], replace(rows[-1], delta=0)])
    for h in HOLDS:
        with pytest.raises(ValueError, match="active hold"):
            reconcile([replace(rows[0], submitted=h.trip, ts=h.rearm - timedelta(seconds=1))])


def test_replay_matches_previous_screen_and_separates_actual_holds():
    rows = sessions()[22]
    _, bars = tape()
    assert all((e.ts.time(), e.price) in {(ts.time(), p) for ts, p in bars[e.symbol]}
               for e in rows if e.kind == "bar")
    observed = screen(rows)
    assert len(observed.trades) == 24 and not observed.blocked
    assert all(h.trip.day != 22 for h in HOLDS)
    held = screen(rows, hold=True)
    assert (held.trip, held.trip_dd) == (instant(22, "12:51:30"), 263100)
    assert len(held.blocked) == 5 and len(held.trades) == 19
    assert [t.pnl for t in held.trades if t.reason == "hold"] == [-263100]


@pytest.mark.parametrize("cap,net,delayed_net,losses", [
    (None, -55200, -55200, 10), (10, 508725, 560400, 12),
    (15, 562525, 471650, 10), (20, 262375, 128550, 10),
])
def test_fixed_sales_and_fills_at_observed_prices(cap, net, delayed_net, losses):
    for delayed, expected in ((False, net), (True, delayed_net)):
        trades = []
        for events in sessions().values():
            result = screen(events, cap, delayed=delayed)
            original = reconcile(events)
            assert {t.entry for t in result.trades} == {t.entry for t in original}
            if not cap:
                assert [t.exit for t in result.trades] == [t.exit for t in original]
            trades.extend(result.trades)
        assert metrics(trades)[:2] == (56, losses)
        assert metrics(trades)[-1] == expected
        assert metrics(trades, fee=4000, slip=100)[-1] == expected - 413000


def test_gap_overlap_reentry_and_stale_mark():
    start = instant(21, "14:25:00")

    def event(seconds, symbol, kind, price):
        return Event(start + timedelta(seconds=seconds), symbol, kind, price, units=30)

    rows = [
        event(0, "a", "entry", 10000), event(1, "a", "bar", 10400),
        event(2, "b", "entry", 10000), event(3, "b", "bar", 9100),
        event(3, "a", "bar", 12600), event(4, "a", "SL", 12000),
        event(5, "a", "entry", 12000), event(6, "a", "bar", 12600),
        event(7, "a", "EOD", 12000), event(124, "c", "entry", 10000),
        event(125, "c", "EOD", 10000), event(126, "b", "EOD", 9500),
    ]
    run = screen(rows, 10, hold=True)
    assert run.blocked == [rows[9]]
    assert [t.pnl for t in run.trades] == [-78000, 0, 15000]
    assert run.trades[0].exit == rows[4] and run.trades[1].entry == rows[6]
    assert run.trip is None
