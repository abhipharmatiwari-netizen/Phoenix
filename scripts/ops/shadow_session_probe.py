"""Read-only SHADOW session checks. Run inside the backend over docker exec stdin."""

import json
import os
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path


def collect():
    import psycopg

    env = os.environ
    if env["TRADE_MODE"] != "SHADOW" or env["REQUIRE_LIVE_TRADE_MODE"] != "false":
        return {"wrong_mode": 1}
    account, tenant = env["HUB_DEFAULT_BROKER_ACCOUNT_ID"], env["HUB_DEFAULT_TENANT_ID"]
    if not account.isalnum():
        raise ValueError("Unexpected account scope")
    conn = HTTPConnection("127.0.0.1", 8080, timeout=6)
    try:
        key = Path("/run/secrets/admin_api_key").read_text(encoding="utf-8-sig").strip()
        conn.request("GET", "/admin/state/position-authority/recovery", headers={"X-Admin-Key": key})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("Position authority unavailable")
        authority = json.loads(response.read())
    finally:
        conn.close()
    metrics = {"degraded": len(authority["degraded_scopes"]), "recovery": authority["recovery_record_count"]}
    path = Path(env.get("SHADOW_STATE_DIR") or "/app/logs/shadow_state") / (account + ".json")
    state = json.loads(path.read_text(encoding="utf-8-sig"))
    if (state["tenant_id"] != tenant or state["broker_account_id"] != account or state["version"] != 2
            or any(row.get("execution_mode") != "SHADOW" or row.get("virtual") is not True
                   for row in state["orders"] + state["positions"])):
        return {**metrics, "unverified_book": 1}
    now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    start = now.replace(hour=9, minute=0, second=0, microsecond=0)
    # Allow a completed broker report time to reach the lifecycle poll and database.
    close = start.replace(hour=15, minute=30)
    cutoff = close if now >= close else now - timedelta(minutes=3)
    terminal = {}
    active = 0
    for row in state["orders"]:
        if row["status"] in {"OPEN", "PARTIALLY_FILLED"}:
            active += 1
        elif row["filled_quantity"] and start <= datetime.fromisoformat(row["updated_at"]) <= cutoff:
            terminal[row["order_id"]] = row
    metrics["open_orders"] = active
    metrics["positions"] = sum(bool(p["quantity"]) for p in state["positions"])
    params = {key.lower(): env["CONTROL_PLANE_PG_" + key] for key in ("HOST", "PORT", "USER", "SSLMODE")}
    with psycopg.connect(
        **params, dbname=env["CONTROL_PLANE_PG_DB"],
        password=Path("/run/secrets/control_plane_pg_password").read_text().strip(), connect_timeout=5,
        options="-c default_transaction_read_only=on -c statement_timeout=5000",
    ) as db:
        scope = (tenant, account)
        cp = db.execute("SELECT runner_mode,phase FROM execution_mode_checkpoints "
                        "WHERE tenant_id=%s AND broker_account_id=%s", scope).fetchall()
        metrics["checkpoint"] = int(cp != [("SHADOW", "ACTIVE")])
        metrics["active_outbox"] = db.execute(
            "SELECT count(*) FROM order_submission_outbox WHERE tenant_id=%s AND broker_account_id=%s "
            "AND status NOT IN ('TERMINAL_FILL','TERMINAL_NON_FILL')", scope,
        ).fetchone()[0]
        metrics["nonflat_internal"] = db.execute(
            "SELECT count(*) FROM internal_position_records WHERE account_id=%s AND net_qty<>0", (account,),
        ).fetchone()[0]
        rows = db.execute(
            "SELECT t.trade_id,t.qty,t.price,t.fees,t.realized_pnl,t.symbol,t.side,m.broker_order_id IS NULL "
            "FROM trades t LEFT JOIN trade_processed_markers m ON t.tenant_id=m.tenant_id "
            "AND t.broker_account_id=m.broker_account_id AND t.trade_id=m.broker_order_id "
            "WHERE t.tenant_id=%s AND t.broker_account_id=%s AND t.execution_mode='SHADOW' AND t.virtual "
            "AND t.trade_time >= %s AND t.trade_time <= %s", (*scope, start, cutoff),
        ).fetchall()
        metrics["nonvirtual_trades"] = db.execute(
            "SELECT count(*) FROM trades WHERE tenant_id=%s AND broker_account_id=%s AND trade_time >= %s "
            "AND (execution_mode IS DISTINCT FROM 'SHADOW' OR virtual IS NOT TRUE)", (*scope, start),
        ).fetchone()[0]
    metrics["ledger_rows"] = len(rows)
    metrics["realized"] = round(sum(float(r[4] or 0) for r in rows), 2)
    metrics["fees"] = round(sum(float(r[3] or 0) for r in rows), 2)
    metrics["missing_marker"] = sum(row[-1] for row in rows)
    metrics["mismatch"] = len(set(terminal).symmetric_difference(r[0] for r in rows))
    for oid, qty, price, fees, _, symbol, side, _missing in rows:
        order = terminal.get(oid)
        if order and (order["filled_quantity"] != qty or abs(order["average_price"] - float(price)) > 0.00001
                      or abs(order.get("fees", 0) - float(fees or 0)) > 0.005
                      or symbol != order["symbol"] or side != order["side"]):
            metrics["mismatch"] += 1
    return metrics


if __name__ == "__main__":
    try:
        print(json.dumps(collect(), allow_nan=False))
    except Exception:
        # Never return database, broker or authenticated request diagnostics.
        print('{"probe_failed":1}')
