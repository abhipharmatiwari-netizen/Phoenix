"""SHADOW launch checks. No vault, PostgreSQL, broker or Docker daemon required."""

import json
from pathlib import Path

import pytest
import yaml

from scripts.ops import check_shadow_deployment as guard

ROOT = Path(__file__).resolve().parents[2]
DEFAULT = ("tenant-1", "A1")
SHADOW = (*DEFAULT, "SHADOW")
LIVE = (*DEFAULT, "LIVE")
RUNNER = {"tenant_id": DEFAULT[0], "broker_account_id": DEFAULT[1], "runtime_mode": "SHADOW", "is_running": True}


@pytest.mark.parametrize(
    "accounts,subscriptions,runners",
    [
        ([], [], []),
        ([LIVE], [SHADOW], None),
        ([SHADOW], [LIVE], None),
        ([SHADOW], [SHADOW, LIVE], None),
        ([SHADOW], [], None),
        ([SHADOW, ("t2", "a2", "LIVE")], [SHADOW], None),
        ([SHADOW], [SHADOW], []),
        ([SHADOW], [SHADOW], [dict(RUNNER, runtime_mode="LIVE")]),
        ([SHADOW], [SHADOW], [dict(RUNNER, is_running=False)]),
        ([SHADOW], [SHADOW], [dict(RUNNER, tenant_id="other")]),
    ],
)
def test_incompatible_deployment_is_blocked(accounts, subscriptions, runners):
    with pytest.raises(guard.DeploymentBlocked):
        guard.check_modes(accounts, subscriptions, DEFAULT, runners)


def test_shadow_overlay_is_explicit_and_does_not_inherit_pgpassword():
    services = yaml.safe_load((ROOT / "docker-compose.shadow.yml").read_text("utf-8"))["services"]
    env = services["backend"]["environment"]
    assert env["TRADE_MODE"] == "SHADOW"
    assert env["REQUIRE_LIVE_TRADE_MODE"] == "false"
    for name in ("migrator", "db-preflight"):
        job = services[name]
        assert job["environment"]["PGPASSWORD"] == ""
        assert "control_plane_pg_password" in job["secrets"]
        assert "/run/secrets/control_plane_pg_password" in job["entrypoint"][2]


@pytest.mark.parametrize("mode,require_live", [("LIVE", "false"), ("SHADOW", "true"), ("", "")])
def test_runtime_rejects_wrong_process_before_loading_secret(monkeypatch, mode, require_live):
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setenv("REQUIRE_LIVE_TRADE_MODE", require_live)
    with pytest.raises(guard.DeploymentBlocked, match="environment"):
        guard.runtime()


@pytest.mark.parametrize("stop", ["none", "durable", "legacy", "divergent", "unready"])
def test_runtime_checks_all_stops_even_when_health_is_green(monkeypatch, stop):
    monkeypatch.setenv("TRADE_MODE", "SHADOW")
    monkeypatch.setenv("REQUIRE_LIVE_TRADE_MODE", "false")
    monkeypatch.setenv("HUB_DEFAULT_TENANT_ID", DEFAULT[0])
    monkeypatch.setenv("HUB_DEFAULT_BROKER_ACCOUNT_ID", DEFAULT[1])
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: "test-only")
    identity = {"tenant_id": DEFAULT[0], "broker_account_id": DEFAULT[1]}
    replies = {
        "/admin/broker-accounts": {
            "broker_accounts": [dict(identity, enabled=True, trading_mode="SHADOW")]
        },
        "/admin/subscriptions": {
            "subscriptions": [dict(identity, mode="SHADOW", start_at="2020-01-01T00:00:00+00:00",
                                   end_at="2090-01-01T00:00:00+00:00")]
        },
        "/admin/runners": {"runners": [RUNNER]},
        "/admin/kill-switch/state": {
            "trade_mode": "SHADOW",
            "source": "kill_switch_manager",
            "active_count": int(stop == "durable"),
            "legacy_kill_switch": {"active": stop == "legacy"},
            "divergence": {"divergent": stop == "divergent"},
        },
        "/readyz": {"ready": stop != "unready", "reason": "private text that must stay hidden"},
    }

    class LocalBackend:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8080)

        def request(self, method, path, headers):
            assert method == "GET"
            assert headers == ({"X-Admin-Key": "test-only"} if path.startswith("/admin/") else {})
            self.payload = replies[path]
            self.status = 503 if path == "/readyz" and stop == "unready" else 200

        def getresponse(self):
            return self

        def read(self):
            return json.dumps(self.payload).encode()

        def close(self):
            pass

    monkeypatch.setattr(guard.http.client, "HTTPConnection", LocalBackend)
    result = guard.runtime()
    assert result["ready"] == (stop == "none")
    assert result["runners"] == 1
    assert "private" not in str(result)
    if stop in {"durable", "legacy", "divergent"}:
        assert "kill_switch_active_or_divergent" in result["reasons"]
