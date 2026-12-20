"""Read-only checks for the Docker Desktop SHADOW launcher.

The host runs the settings check. The runtime check is also usable over
docker exec stdin, with only the Python standard library in the backend.
"""

from __future__ import annotations

from datetime import datetime, timezone
import http.client
import json
import math
import os
from pathlib import Path
import re
import sys


class DeploymentBlocked(Exception):
    """Only use fixed, operator-safe messages here."""


def check_modes(accounts, subscriptions, default, runners=None):
    # Check every enabled account, not just the dashboard's selected tenant.
    enabled = set()
    for tenant, account, mode in accounts:
        if not tenant or not account or mode != "SHADOW" or (tenant, account) in enabled:
            raise DeploymentBlocked("Every enabled broker account must be in SHADOW.")
        enabled.add((tenant, account))
    if default not in enabled:
        raise DeploymentBlocked("The configured default account is not enabled for the selected tenant.")

    active = set()
    for tenant, account, mode in subscriptions:
        if mode != "SHADOW":
            raise DeploymentBlocked("A current subscription is outside SHADOW. Review subscriptions first.")
        active.add((tenant, account))
    if active != enabled:
        raise DeploymentBlocked("Current subscriptions and enabled account identities do not match.")
    if runners is not None:
        running = set()
        for row in runners:
            if row["runtime_mode"] != "SHADOW":
                raise DeploymentBlocked("A running account is outside SHADOW.")
            if row["is_running"] is True:
                running.add((row["tenant_id"], row["broker_account_id"]))
        if running != enabled or len(runners) != len(enabled):
            raise DeploymentBlocked("The SHADOW runner set is incomplete.")


def default_account():
    return os.environ["HUB_DEFAULT_TENANT_ID"], os.environ["HUB_DEFAULT_BROKER_ACCOUNT_ID"]


def settings():
    # Reuse the existing SecretStore deployment policy for broker identity,
    # account-specific capital limits and loss limits. Never return credentials.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import export_live_deploy_values_from_postgres as source

    tenant, account = default_account()
    with source.psycopg.connect(source._conninfo_from_env()) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '10s'")
        accounts = conn.execute(
            "SELECT tenant_id, broker_account_id, trading_mode FROM broker_accounts WHERE enabled"
        ).fetchall()
        subscriptions = conn.execute(
            "SELECT tenant_id, broker_account_id, mode FROM subscriptions "
            "WHERE CURRENT_TIMESTAMP BETWEEN start_at AND end_at"
        ).fetchall()
        check_modes(accounts, subscriptions, (tenant, account))
        if conn.execute(
            "SELECT 1 FROM broker_accounts b LEFT JOIN tenants t ON t.tenant_id = b.tenant_id "
            "WHERE b.enabled AND t.status IS DISTINCT FROM 'active' LIMIT 1"
        ).fetchone():
            raise DeploymentBlocked("An enabled account has no active tenant.")

    values = source.fetch_deploy_values(tenant_id=tenant, broker_account_id=account)
    limit = os.environ.get("RISK_MAX_DAILY_LOSS") or values["risk_max_daily_loss"]
    if not limit or not math.isfinite(float(limit)) or float(limit) <= 0:
        raise DeploymentBlocked("Configure a positive daily loss limit before deployment.")
    values["risk_max_daily_loss"] = str(limit)
    limits = os.environ.get("CAPITAL_LIMITS_JSON") or values["capital_limits_json"]
    if not source._capital_limits_json_has_account_key(
        limits, tenant_id=tenant, broker_account_id=account
    ):
        raise DeploymentBlocked("The configured capital limits do not include the selected account.")
    values["capital_limits_json"] = limits
    return values


def runtime():
    if os.environ.get("TRADE_MODE") != "SHADOW" or os.environ.get("REQUIRE_LIVE_TRADE_MODE") != "false":
        raise DeploymentBlocked("Backend environment is not SHADOW.")
    key = Path("/run/secrets/admin_api_key").read_text(encoding="utf-8-sig").strip()

    def read(path):
        conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=8)
        try:
            conn.request("GET", path, headers={"X-Admin-Key": key} if path.startswith("/admin/") else {})
            response = conn.getresponse()
            if response.status != 200 and not (path == "/readyz" and response.status == 503):
                raise DeploymentBlocked(f"Backend check failed at {path} (HTTP {response.status}).")
            return json.loads(response.read()), response.status
        finally:
            conn.close()

    accounts = read("/admin/broker-accounts")[0]["broker_accounts"]
    subscriptions = read("/admin/subscriptions")[0]["subscriptions"]
    runners = read("/admin/runners")[0]["runners"]
    now = datetime.now(timezone.utc)
    check_modes(
        [(a["tenant_id"], a["broker_account_id"], a["trading_mode"]) for a in accounts if a["enabled"]],
        [(s["tenant_id"], s["broker_account_id"], s["mode"]) for s in subscriptions
         if datetime.fromisoformat(s["start_at"]) <= now <= datetime.fromisoformat(s["end_at"])],
        default_account(),
        runners,
    )
    state = read("/admin/kill-switch/state")[0]
    if state["trade_mode"] != "SHADOW" or state["source"] != "kill_switch_manager":
        raise DeploymentBlocked("Could not confirm SHADOW safety manager.")
    ready, status = read("/readyz")
    reasons = []
    if status != 200 or ready.get("ready") is not True:
        reasons = ready.get("mode_transition_reasons") or [ready.get("reason")]
    if (state["active_count"] != 0 or state["legacy_kill_switch"]["active"] is not False
            or state["divergence"]["divergent"] is not False):
        reasons.append("kill_switch_active_or_divergent")
    # Do not echo raw backend responses or broker diagnostics.
    codes = [s if isinstance(s, str) and re.fullmatch("[a-z_]{1,80}", s)
             else "readiness_failed" for s in reasons]
    return {"runners": len(runners), "ready": not codes, "reasons": codes}


def main():
    try:
        if sys.argv[1:] == ["settings"]:
            result = settings()
        elif sys.argv[1:] == ["runtime"]:
            result = runtime()
        else:
            raise DeploymentBlocked("Expected settings or runtime.")
        print(json.dumps(result, separators=(",", ":")))
    except DeploymentBlocked as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    except Exception:
        print(json.dumps({"error": "Check failed. Verify PostgreSQL, account settings and backend access."}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
