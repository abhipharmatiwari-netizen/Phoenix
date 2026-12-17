from __future__ import annotations

import re
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
LIVE_COMPOSE_PATH = REPO_ROOT / "docker-compose.live.single.yml"
DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"
NGINX_TEMPLATE_PATH = REPO_ROOT / "nginx" / "nginx.conf.template"
SECRETSTORE_LAUNCHER_PATH = REPO_ROOT / "start-docker-secretstore.ps1"
RELEASE_EVIDENCE_SCRIPT_PATH = REPO_ROOT / "scripts" / "capture_release_evidence.ps1"
DOCKER_DESKTOP_RUNBOOK_PATH = REPO_ROOT / "docs" / "runbooks" / "docker_desktop_live_deployment.md"
RELEASE_EVIDENCE_RUNBOOK_PATH = REPO_ROOT / "docs" / "runbooks" / "release_evidence.md"


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_live_compose_header_matches_active_docker_desktop_runtime():
    text = _read_text(LIVE_COMPOSE_PATH)

    assert "ACTIVE LIVE RUNTIME FROM 2026-06-29 ONWARD." in text
    assert "Windows Docker Desktop stack" in text
    assert "NON-CURRENT FOR PRODUCTION" not in text
    assert "current production runtime is the OCI VM" not in text


def test_live_compose_enables_pending_lock_persistence():
    text = _read_text(LIVE_COMPOSE_PATH)
    assert 'OWNERSHIP_PERSIST_PENDING_LOCKS: "true"' in text


def test_desktop_live_profit_and_loss_guards():
    env = yaml.safe_load(_read_text(LIVE_COMPOSE_PATH))["services"]["backend"]["environment"]
    for flag in (
        "ENABLE_RISK_CHECKS", "RISK_ENABLE_DAILY_LOSS",
        "RISK_INCLUDE_UNREALIZED_IN_DAILY_LOSS", "RISK_FAIL_CLOSED_ON_MISSING_PNL",
        "ENABLE_PROFIT_CHECKS", "PROFIT_ENABLE_DAILY_TARGET",
        "PROFIT_BLOCK_NEW_ORDERS_ON_TARGET", "PROFIT_LOCK_ENABLED",
        "PROFIT_SWEEP_ENABLED", "PROFIT_SIMPLE_ENABLED",
        "POSITION_TRAILING_LOCK_ENABLED", "POSITION_TRAILING_LOCK_TICK_ENABLED",
    ):
        assert env[flag] == "true", flag
    assert env["RISK_FAIL_OPEN_ON_MISSING_PNL"] == "false"
    assert env["RISK_MAX_DAILY_LOSS"].startswith("${RISK_MAX_DAILY_LOSS:?")
    assert float(env["POSITION_TRAILING_LOCK_FLOOR_INR"]) > 0
    for flag in ("PROFIT_LOCK_GIVEBACK_PCT", "POSITION_TRAILING_LOCK_GIVEBACK_PCT"):
        assert 0 < float(env[flag]) < 1
    assert float(env["POSITION_TRAILING_LOCK_INFLIGHT_MAX_SECONDS"]) >= 90


def test_live_compose_sets_non_empty_hub_instance_name_default():
    text = _read_text(LIVE_COMPOSE_PATH)
    match = re.search(
        r'HUB_INSTANCE_NAME:\s*"\$\{HUB_INSTANCE_NAME:-([^}]+)\}"',
        text,
    )
    assert match is not None
    assert match.group(1).strip() != ""


def test_live_compose_enables_postgres_leader_lease_single_stack_guard():
    text = _read_text(LIVE_COMPOSE_PATH)
    assert 'LEADER_LEASE_ENABLED: "true"' in text
    assert 'LEADER_LEASE_BACKEND: "postgres"' in text
    match = re.search(
        r'LEADER_LEASE_ID:\s*"\$\{LEADER_LEASE_ID:-([^}]+)\}"',
        text,
    )
    assert match is not None
    assert match.group(1).strip() == "phoenix-live-single-stack"


def test_live_compose_sslmode_default_is_require():
    """§105: compose default for CONTROL_PLANE_PG_SSLMODE must be 'require', not 'prefer'."""
    text = _read_text(LIVE_COMPOSE_PATH)
    # Both the x-pg-env and x-db-client-env blocks must default to require.
    assert ":-prefer}" not in text, (
        "Found ':-prefer}' in compose — CONTROL_PLANE_PG_SSLMODE or PGSSLMODE defaults "
        "to 'prefer'. Change the default to 'require' (issue #105)."
    )
    assert ":-require}" in text, (
        "Expected ':-require}' for CONTROL_PLANE_PG_SSLMODE default in compose (issue #105)."
    )


def test_live_container_healthchecks_use_liveness_not_readiness():
    compose_text = _read_text(LIVE_COMPOSE_PATH)
    dockerfile_text = _read_text(DOCKERFILE_PATH)
    nginx_template_text = _read_text(NGINX_TEMPLATE_PATH)

    assert "/readyz" in dockerfile_text
    assert 'test: ["CMD", "curl", "-f", "http://localhost:8080/health"]' in compose_text
    assert 'test: ["CMD-SHELL", "wget -q -O - http://127.0.0.1/nginx-health >/dev/null 2>&1 || exit 1"]' in compose_text
    assert "location = /readyz {" in nginx_template_text
    assert "location = /nginx-health {" in nginx_template_text
    assert "proxy_pass http://backend/readyz-public;" in nginx_template_text


def test_live_stack_publishes_only_the_loopback_dashboard():
    compose = yaml.safe_load(_read_text(LIVE_COMPOSE_PATH))
    services = compose["services"]

    assert set(services) == {"migrator", "db-preflight", "backend", "nginx"}
    published_ports = {
        name: service["ports"] for name, service in services.items() if service.get("ports")
    }
    assert published_ports == {"nginx": ["127.0.0.1:80:80"]}
    assert all(service.get("network_mode") != "host" for service in services.values())


def test_secretstore_launcher_builds_all_local_live_images_before_no_build_up():
    script_text = _read_text(SECRETSTORE_LAUNCHER_PATH)

    assert '@("docker", "compose", "-f", $composeFile, "build", "backend", "nginx")' in script_text
    assert '@("docker", "compose", "-f", $composeFile, "up", "-d", "--no-build", "--force-recreate")' in script_text


def test_secretstore_launcher_requires_postgres_account_specific_capital_limits():
    script_text = _read_text(SECRETSTORE_LAUNCHER_PATH)

    assert '$env:BROKER_SECRET_BACKEND = "postgres"' in script_text
    assert "Generic 5L/10L launcher defaults are not allowed for LIVE deployment" in script_text
    assert "Type YES to acknowledge and continue with generic limits" not in script_text
    assert "ALLOW_LIVE_CAPITAL_LIMITS_DEFAULT_ONLY=true found" not in script_text


def test_secretstore_launcher_redacts_capital_limits_json_output():
    script_text = _read_text(SECRETSTORE_LAUNCHER_PATH)

    assert 'if ($name -eq "CAPITAL_LIMITS_JSON")' in script_text
    assert "<present: redacted>" in script_text


def test_secretstore_launcher_defaults_live_state_and_logs_outside_repo():
    script_text = _read_text(SECRETSTORE_LAUNCHER_PATH)

    assert "Set-DefaultHostPathOutsideRepo" in script_text
    assert "PHOENIX_STATE_HOST_PATH" in script_text
    assert "PHOENIX_LOG_HOST_PATH" in script_text
    assert "C:\\ProgramData\\phoenix\\state" in script_text
    assert "C:\\ProgramData\\phoenix\\logs" in script_text
    assert "LIVE Docker Desktop state and logs must be outside the checkout" in script_text
    assert "Copy-LegacyRiskStateIfMissing" in script_text
    assert "risk_positions.json.bak" in script_text


def test_docker_desktop_runbook_documents_secretstore_path_defaults():
    runbook_text = _read_text(DOCKER_DESKTOP_RUNBOOK_PATH)

    assert "Issue #388" in runbook_text
    assert "start-docker-secretstore.ps1` defaults `PHOENIX_STATE_HOST_PATH`" in runbook_text
    assert "PHOENIX_STATE_HOST_PATH=C:\\ProgramData\\phoenix\\state" in runbook_text
    assert "PHOENIX_LOG_HOST_PATH=C:\\ProgramData\\phoenix\\logs" in runbook_text
    assert "rejects any override that resolves inside the" in runbook_text
    assert "raw `docker compose up`" in runbook_text
    assert "phoenix-local-live" not in runbook_text
    assert "LEADER_LEASE_ID=phoenix-live-single-stack" in runbook_text


def test_docker_desktop_runbook_keeps_only_redacted_compose_evidence():
    runbook_text = _read_text(DOCKER_DESKTOP_RUNBOOK_PATH)

    assert "config > .\\compose.rendered.live.yml" not in runbook_text
    assert "docker compose -f .\\docker-compose.live.single.yml config --quiet" in runbook_text
    assert "compose.rendered.live.redacted.yml" in runbook_text
    assert "PGPASSWORD" in runbook_text
    assert "<redacted>" in runbook_text
    assert "Do not retain an unredacted `docker compose config` output." in runbook_text


def test_release_evidence_script_uses_backend_local_readyz():
    script_text = _read_text(RELEASE_EVIDENCE_SCRIPT_PATH)
    runbook_text = _read_text(RELEASE_EVIDENCE_RUNBOOK_PATH)

    assert '[string]$BackendContainer = "phoenix-v9-backend"' in script_text
    assert '[string]$ReadyzUrl   = ""' in script_text
    assert "function Invoke-BackendReadyz" in script_text
    assert "docker exec $BackendContainer curl -fsS --max-time $TimeoutSec http://localhost:8080/readyz" in script_text
    assert 'Invoke-PhoenixApi "/readyz"' not in script_text
    assert "Fetching backend-local /readyz" in script_text
    assert "degraded_scope_count == 0" in script_text
    assert "RESULT: ALL CHECKS PASSED - deployment approved" in script_text
    assert "RESULT: ONE OR MORE CHECKS FAILED - DO NOT APPROVE RELEASE" in script_text

    assert "docker exec phoenix-v9-backend curl http://localhost:8080/readyz" in runbook_text
    assert "nginx `/readyz`, which is" in runbook_text
    assert "-ReadyzUrl http://127.0.0.1:8080/readyz" in runbook_text
