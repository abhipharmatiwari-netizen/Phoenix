"""One-session incident recovery. Run with workers stopped and fresh broker evidence.

The default rehearsal uses transaction-local copies. --apply rechecks the broker
and exact incident fingerprint, then commits the repair and audit together.
The restart helper is replaced atomically last. A rerun can finish that step.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
from datetime import datetime, timezone
from decimal import Decimal
import io
import json
import logging
import os
from pathlib import Path

from psycopg.types.json import Jsonb

DAY = "2026-12-17"
SYMBOL = "BANKNIFTY29DEC2663500CE"
OWNER = "ema20_strategy"
EXIT = "system::position_trailing_lock"
INCIDENT = "phoenix-405-20261217-63500CE"
EXPECTED = [("SELL", "875.20"), ("BUY", "853.15"), ("SELL", "877.65"), ("BUY", "874.30")]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def money(value):
    return Decimal(str(value)).quantize(Decimal("0.01"))


def verify_book(positions, orders):
    require(positions.get("status") is True and orders.get("status") is True,
            "Broker snapshot unavailable")
    rows = positions["data"]
    require(len(rows) == 1 and rows[0]["tradingsymbol"] == SYMBOL and int(rows[0]["netqty"]) == 0,
            "Account must be flat with exactly the incident contract")
    require(money(rows[0]["totalsellvalue"]) - money(rows[0]["totalbuyvalue"]) == 762,
            "Broker cash totals differ")
    trades = sorted(orders["data"], key=lambda o: datetime.strptime(o["updatetime"], "%d-%b-%Y %H:%M:%S"))
    require(len(trades) == 4, "Unexpected orders or activity")
    for row, (side, price) in zip(trades, EXPECTED):
        require(row["tradingsymbol"] == SYMBOL and row["transactiontype"] == side
                and str(row["orderstatus"]).lower() == "complete"
                and row["updatetime"].startswith("17-Dec-2026 ")
                and int(row["filledshares"]) == int(row["quantity"]) == 30
                and money(row["averageprice"]) == money(price), "Broker fills differ")
    ids = [str(row["orderid"]) for row in trades]
    require(len(set(ids)) == 4, "Duplicate broker identifiers")
    return ids


async def evidence():
    from app.tenants.postgres_control_plane import get_enabled_broker_accounts
    from app.brokers.angel_client import AngelBrokerClient
    from app.brokers.secret_loader import resolve_angel_secrets

    account, = get_enabled_broker_accounts()
    require(account.broker_type.lower() == "angel" and account.trading_mode.upper() == "LIVE",
            "Unexpected account type")
    client = AngelBrokerClient(account=account, secrets=resolve_angel_secrets(account))
    await client.login()
    api = client._order_client
    ids = verify_book(api.get_positions(), api.get_order_book())
    return str(account.tenant_id), str(account.broker_account_id), ids


def corrected_risk(state):
    require(state["open_positions"] == {} and not state["kill_switch_activated"]
            and state["last_unrealized_pnl"] == 0, "Risk state is not flat")
    result = dict(state)
    for key in ("realized_pnl", "daily_realized_pnl", "last_total_pnl"):
        require(money(state[key]) in (money(661.5), money(762)), "Risk P&L differs")
        result[key] = 762.0
    for key in ("daily_peak_equity", "daily_peak_total_pnl"):
        result[key] = max(state[key], 762.0)
    return result


def repair(cur, tenant, account, ids, risk):
    params = (tenant, account)
    pair = "tenant_id=%s AND broker_account_id=%s"
    cur.execute("SELECT current_date::text")
    require(cur.fetchone()[0] == DAY, "Never rewrite another trading session")
    cur.execute("SELECT 1 FROM internal_position_records WHERE tenant_id=%s AND account_id=%s "
                "AND (net_qty<>0 OR position_state NOT IN ('FLAT','NONE'))", params)
    require(not cur.fetchall(), "Internal positions are not flat")
    for table in ("position_ownership_ledger", "position_trailing_lock_inflight"):
        cur.execute(f"SELECT 1 FROM {table} WHERE {pair}", params)
        require(not cur.fetchall(), "Ownership or exit outstanding")
    cur.execute(f"SELECT 1 FROM order_submission_outbox WHERE {pair} AND created_at>=current_date "
                "AND status <> 'TERMINAL_FILL'", params)
    require(not cur.fetchall(), "Outstanding or unexpected order")
    cur.execute(f"SELECT trade_id,side,price,qty,realized_pnl,strategy_id,symbol,fees FROM trades WHERE {pair} "
                "AND trade_time>=current_date AND execution_mode='LIVE' AND NOT virtual ORDER BY trade_time FOR UPDATE",
                params)
    trades = cur.fetchall()
    require([row[0] for row in trades] == ids, "Orders do not match broker fills")
    for row, (side, price) in zip(trades, EXPECTED):
        require(row[1] == side and money(row[2]) == money(price) and row[3] == 30
                and row[6] == SYMBOL and row[7] == 0, "Ledger differs from broker")
    cur.execute(f"SELECT strategy_id, realized_pnl, cash_flow, open_positions, unrealized_pnl, gross_exposure "
                f"FROM pnl_snapshots WHERE {pair} AND session_date=current_date AND strategy_id IN (%s,%s) FOR UPDATE",
                (*params, OWNER, EXIT))
    snapshots = {row[0]: row[1:] for row in cur.fetchall()}
    require(set(snapshots) == {OWNER, EXIT} and all(v[3:] == (0, 0) for v in snapshots.values()),
            "Unexpected P&L exposure")
    cur.execute(f"SELECT armed,peak_unrealized_pnl,opened_at,last_update_ts,last_exit_attempt_ts "
                f"FROM position_trailing_lock_state WHERE {pair} AND symbol=%s FOR UPDATE", (*params, SYMBOL))
    peak = cur.fetchone()
    cur.execute("SELECT 1 FROM audit_events WHERE audit_id=%s", (INCIDENT,))
    if cur.fetchone():
        require(peak is None and all(r[5] == OWNER for r in trades)
                and [money(r[4]) for r in trades] == list(map(money, (0, 661.50, 0, 100.50)))
                and snapshots[OWNER][:3] == (762, 762, {})
                and snapshots[EXIT][:3] == (0, 0, {}), "Prior recovery inconsistent")
        cur.execute(f"SELECT ownership_strategy_id FROM order_submission_outbox WHERE {pair} "
                    "AND broker_order_id=%s AND strategy_id=%s AND status='TERMINAL_FILL'",
                    (*params, ids[-1], EXIT))
        require(cur.fetchall() == [(OWNER,)], "Prior exit ownership inconsistent")
        return "already reconciled"

    require(peak is not None and peak[:2] == (True, 26940), "Unexpected peak")
    require([money(r[4]) for r in trades] == list(map(money, (0, 661.50, 0, 26229)))
            and [r[5] for r in trades] == [OWNER, OWNER, OWNER, EXIT], "Unexpected accounting")
    for key, qty, price, cash, pnl in ((OWNER, -30, 877.65, 26991, 661.50), (EXIT, 30, 874.30, -26229, 0)):
        realized, flow, positions = snapshots[key][:3]
        require(money(realized) == money(pnl) and money(flow) == cash and
                positions == {SYMBOL: {"qty": qty, "average_price": price}}, "Unmatched cost basis")
    require(money(risk["daily_realized_pnl"]) == money(661.5), "Unexpected pre-repair risk")
    cur.execute(f"UPDATE trades SET strategy_id=%s,realized_pnl=100.50 WHERE {pair} AND trade_id=%s",
                (OWNER, *params, ids[-1]))
    require(cur.rowcount == 1, "Trade count mismatch")
    cur.execute(f"UPDATE order_submission_outbox SET ownership_strategy_id=%s WHERE {pair} "
                "AND broker_order_id=%s AND strategy_id=%s AND ownership_strategy_id=%s "
                "AND status='TERMINAL_FILL' AND order_request_json->>'purpose'='EXIT'",
                (OWNER, *params, ids[-1], EXIT, EXIT))
    require(cur.rowcount == 1, "Exit owner mismatch")
    for key, total in ((OWNER, 762), (EXIT, 0)):
        cur.execute(f"UPDATE pnl_snapshots SET realized_pnl=%s, cash_flow=%s, open_positions='{{}}'::jsonb, "
                    f"updated_at=now() WHERE {pair} AND strategy_id=%s AND session_date=current_date",
                    (total, total, *params, key))
        require(cur.rowcount == 1, "Snapshot count mismatch")
    cur.execute(f"DELETE FROM position_trailing_lock_state WHERE {pair} AND symbol=%s AND armed "
                "AND peak_unrealized_pnl=26940", (*params, SYMBOL))
    require(cur.rowcount == 1, "Peak count mismatch")
    before = dict(snapshots=snapshots, peak=list(map(str, peak)), exit_owner=EXIT,
                  exit_pnl=26229, risk={k: risk[k] for k in corrected_risk(risk) if risk[k] != corrected_risk(risk)[k]})
    cur.execute("INSERT INTO audit_events(audit_id,timestamp,actor,action,resource_type,resource_id,"
                "before_state,after_state,metadata) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (INCIDENT, datetime.now(timezone.utc).isoformat(), "operator", "reconcile_405",
                 "broker_account", account, Jsonb(before),
                 Jsonb(dict(exit_owner=OWNER, exit_pnl=100.5, gross=762, peak_cleared=True)),
                 Jsonb(dict(tenant=tenant, symbol=SYMBOL, fills=4, session=DAY))))
    return "reconciled"


def run(apply):
    from app.tenants.postgres_control_plane import _conn
    path = Path(os.environ["RISK_STATE_PATH"])
    original = path.read_bytes()
    state = json.loads(original)
    target = corrected_risk(state)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        tenant, account, ids = asyncio.run(evidence())
    print("Verified broker flat, four completed orders, no pending orders, gross INR 762.00")
    with _conn() as db, db.transaction(), db.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        cur.execute("SET LOCAL lock_timeout='3s'")
        if not apply:
            for table in ("trades", "pnl_snapshots", "position_trailing_lock_state",
                          "order_submission_outbox", "audit_events"):
                cur.execute(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS SELECT * FROM public.{table} WHERE false")
                if table == "audit_events":
                    cur.execute("INSERT INTO audit_events SELECT * FROM public.audit_events WHERE audit_id=%s",
                                (INCIDENT,))
                else:
                    where = "created_at >= current_date" if table in ("trades", "order_submission_outbox") else "true"
                    cur.execute(f"INSERT INTO {table} SELECT * FROM public.{table} WHERE {where}")
        result = repair(cur, tenant, account, ids, state)
        require(repair(cur, tenant, account, ids, state) == "already reconciled", "Verification failed")
        require(path.read_bytes() == original, "Risk state changed during recovery")
    if apply and state != target:
        pending = path.with_suffix(".405.tmp")
        with pending.open("x", encoding="utf-8") as f:
            json.dump(target, f, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        pending.replace(path)
        require(json.loads(path.read_text()) == target, "Risk verification failed")
    print("Applied" if apply else "Rehearsed on temporary tables", result, "and verified idempotency")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        run(args.apply)
    except Exception as exc:
        # Driver and broker exceptions may contain connection or account details.
        raise SystemExit(f"Recovery stopped ({type(exc).__name__}). Keep workers offline and verify evidence.") from None
