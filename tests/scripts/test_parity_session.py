"""Historical import and replay stay offline and avoid private identifiers."""

import csv
import json
from datetime import UTC, date, datetime, timedelta

import pytest

from scripts.replay.capture_parity_session import capture
from scripts.replay.replay_parity_session import _read_only, isolated, replay


def test_capture_does_not_export_config_secrets_or_identifiers(tmp_path):
    day = date(2026, 12, 16)
    folder = tmp_path / day.isoformat()
    folder.mkdir()
    (folder / "strategy_runtime_startup_snapshot_fixture.json").write_text(json.dumps({
        "process_start_ts": "2026-12-16T03:00:00Z", "trade_mode": "LIVE",
        "env_overrides": {"PRIVATE": "sensitive-fixture", "BANKNIFTY_EMA20_LOTS": "1"},
    }))
    row = {
        "created_at": "2026-12-16T04:00:00Z", "tenant_id": "private_tenant",
        "broker_account_id": "private_account", "broker_order_id": "private_id",
        "symbol": "BANKNIFTY29DEC2663500CE", "side": "SELL", "status": "FILLED", "quantity": 30,
        "filled_quantity": 30, "average_price": "967.55", "execution_mode": "SHADOW",
    }
    with (folder / "orders.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)
    (folder / "app.log").write_text(
        "2026-12-16 09:30:00,000 [INFO] event_type=ORDER_PLACED instrument=BANKNIFTY29DEC2663500CE "
        "broker_order_id=private_id execution_mode=SHADOW virtual=True\n"
        "2026-12-16 09:30:30,010 [INFO] BAR CLOSED | BANKNIFTY_ATM_CE_63500 | tf=30s | "
        "start_ist=2026-12-16T09:30:00+05:30 close=897.8\n"
        "2026-12-16 09:30:34,001 [INFO] SHADOW_HEARTBEAT positions=1 unrealized_pnl=0\n"
        "2026-12-16 09:32:31,001 [INFO] SHADOW_HEARTBEAT positions=1 unrealized_pnl=0\n"
        "2026-12-16 09:33:00,001 [INFO] event_type=ORDER_REJECTED_BY_RISK origin=capital\n"
    )
    timeline = capture(tmp_path, day, day)
    payload = json.dumps(timeline).encode()
    assert all(k not in payload for k in (b"private", b"sensitive", b"63500"))
    first = isolated(payload)
    assert first == isolated(payload)
    summary = json.loads(first)[day.isoformat()]
    assert summary["legacy_matches"] == 2
    assert summary["different_process_and_order_modes"] == 1
    assert summary["bar_differs"] == summary["insufficient_bars"] == summary["capital_rejection"] == 1


def test_no_invented_fill_or_duplicate_order():
    ts = datetime(2026, 12, 16, 5, tzinfo=UTC)
    row = {"at": ts.isoformat(), "order": 1, "mode": "SHADOW", "contract": "C001CE", "side": "SELL", "quantity": 30}
    order = dict(row, kind="order")
    fill = dict(row, kind="fill", price=12300)
    for events in ([order], [fill], [order, fill, fill], [order, dict(fill, mode="LIVE")],
                   [order, dict(fill, at=(ts - timedelta(seconds=1)).isoformat())]):
        with pytest.raises(ValueError):
            replay(events)


@pytest.mark.parametrize("event,args", [
    ("socket.connect", ()), ("open", ("data", "wb", 0)), ("os.remove", ()), ("subprocess.Popen", ()),
])
def test_replay_rejects_external_effects(event, args):
    with pytest.raises(PermissionError):
        _read_only(event, args)
