"""Phase 7 uses the authorized account and never contacts an exchange."""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.brokers.angel_client import AngelBrokerClient
from app.brokers.execution import AngelExecutionAdapter, ShadowExecutionAdapter
from app.brokers.shadow_client import ShadowBrokerClient
from app.core.dashboard_bus import DashboardBus
from app.dashboard import execution_evidence as view
from app.dashboard.auth import AdminContext
from app.orders.decision_summary import DecisionSummary
from app.risk.account_loss_guard import AccountLossGuard


@pytest.fixture(params=["SHADOW", "LIVE"])
def case(request, monkeypatch):
    mode = request.param
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setenv("QUOTE_FRESHNESS_THRESHOLD_OPTIONS_SECONDS", "120")
    account, tenant = "private-book", "private-scope"
    now = datetime.now(UTC)
    client_type, adapter = ((ShadowBrokerClient, ShadowExecutionAdapter) if mode == "SHADOW"
                            else (AngelBrokerClient, AngelExecutionAdapter))
    client = object.__new__(client_type)
    client._account = SimpleNamespace(tenant_id=tenant, broker_account_id=account)
    runner = SimpleNamespace(
        tenant_id=tenant, broker_account_id=account, runtime_mode=mode,
        _broker_client=client, _execution_port=adapter(client), is_running=True, mode_transition_reason=None,
    )
    positions = [SimpleNamespace(quantity=-30, symbol="FIXTURECE", execution_mode=mode, virtual=mode == "SHADOW")]
    status = {"status": "OK", "last_ok_ts": now.isoformat()}
    decisions = DecisionSummary()
    runtime = SimpleNamespace(
        hub=SimpleNamespace(list_runner_ids=lambda: [account], get_runner=lambda _: runner),
        state_store=SimpleNamespace(get_positions=lambda _: positions, get_positions_status=lambda _: status),
        pnl_execution_mode=mode, order_router=SimpleNamespace(decision_summary=decisions),
    )
    guard = AccountLossGuard()
    monkeypatch.setattr(view, "account_loss_guard", guard)
    guard.update_snapshot(tenant_id=tenant, broker_account_id=account, execution_mode=mode,
                          realized_pnl=151.25, daily_realized_pnl=151.25, unrealized_pnl=30,
                          realized_peak=450, total_peak=570, max_daily_loss=10000, max_intraday_drawdown=2500,
                          kill_switch_activated=False, source="private-source")
    bus = DashboardBus()
    bus.record_tick("FIXTURECE", 100, now - timedelta(seconds=1))
    ctx = AdminContext(tenant_ids=(tenant,), broker_account_ids=(account,))
    return SimpleNamespace(**locals())


def read(c):
    return view.execution_evidence(c.runtime, c.bus, c.ctx, c.tenant)["accounts"][0]


def test_transport_and_valuation_are_scoped(case):
    c = case
    c.decisions.record(c.tenant, c.account, c.mode, rejection="kill_switch_active")
    c.decisions.record(c.tenant, c.account, c.mode, exit_reason="position_giveback_breach")
    row = read(c)
    assert row["destination"] == ("VIRTUAL" if c.mode == "SHADOW" else "BROKER")
    assert row["valuation"] == "marked" and row["oldest_quote_seconds"] >= 1
    assert row["realized"] == 151.25 and row["total"] == 181.25
    assert row["realized_peak"] == 450 and row["total_peak"] == 570
    assert row["max_daily_loss"] == 10000 and row["max_drawdown"] == 2500
    assert row["decisions"]["rejection"]["reason"] == "kill_switch_active"
    assert row["decisions"]["exit_request"]["reason"] == "POSITION_GIVEBACK_BREACH"
    assert "private" not in json.dumps(row)
    assert not view.execution_evidence(c.runtime, c.bus, c.ctx, "different")["accounts"]
    c.ctx.broker_account_ids = ("different",)
    assert not view.execution_evidence(c.runtime, c.bus, c.ctx, c.tenant)["accounts"]


def test_no_free_text_or_cross_mode_decisions(case):
    c = case
    c.decisions.record(c.tenant, c.account, "PAPER", exit_reason="EOD")
    c.decisions.record(c.tenant, c.account, c.mode, rejection="private response")
    assert set(read(c)["decisions"]) == {"rejection"}
    assert read(c)["decisions"]["rejection"]["reason"] == "order_rejected"
    c.runner._execution_port = object()
    assert read(c)["destination"] == "UNVERIFIED"
    assert "total" not in read(c)


def test_missing_and_stale_evidence_never_shows_cached_profit(case):
    c = case
    for seconds, reason in [(121, "stale_quote"), (-60, "future_quote")]:
        c.bus.record_tick("FIXTURECE", 100, c.now - timedelta(seconds=seconds))
        row = read(c)
        assert row["valuation"] == reason and "total" not in row
    c.positions.clear()
    assert read(c)["valuation"] == "valuation_pending"
    c.status.clear()
    assert read(c)["valuation"] == "positions_unverified"
    c.runner.mode_transition_reason = "private transition"
    assert read(c) == {"valuation": "runner_on_hold"}


def test_endpoint_requires_authentication_and_tenant_before_reading_runtime(case, monkeypatch):
    from functools import lru_cache

    from fastapi.testclient import TestClient

    from app import server
    from app.dashboard import auth

    @lru_cache(maxsize=1)
    def runtime():
        return case.runtime

    monkeypatch.setattr(server, "get_hub_runtime", runtime)
    monkeypatch.setattr(server, "dashboard_bus", case.bus)
    monkeypatch.setattr(auth, "get_tenant", lambda key: SimpleNamespace(tenant_id=key))
    client = TestClient(server.app)
    path = "/admin/execution-evidence"
    headers = {"X-Tenant-Id": case.tenant}
    with monkeypatch.context() as local:
        local.setattr(auth, "_is_auth_required", lambda: False)
        local.setattr(auth, "get_tenant", lambda _: pytest.fail("anonymous tenant lookup"))
        assert client.get(path, headers=headers).status_code == 401
    with monkeypatch.context() as deployed:
        deployed.setattr(auth, "_is_auth_required", lambda: True)
        deployed.setattr(auth, "get_settings", lambda: SimpleNamespace(admin_api_key="fixture"))
        assert client.get(path, headers=headers).status_code == 401
    case.ctx.auth_source = "bearer"
    case.ctx.role = auth.AdminRole.READONLY
    monkeypatch.setitem(server.app.dependency_overrides, server.get_admin_context, lambda: case.ctx)
    assert client.get(path, headers={"X-Tenant-Id": "other"}).status_code == 403
    assert client.get(path, headers=headers).status_code == 503
    assert runtime.cache_info().currsize == 0
    runtime()
    result = client.get(path, headers=headers)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert result.json()["accounts"][0]["valuation"] == "marked"
    assert "private" not in result.text
