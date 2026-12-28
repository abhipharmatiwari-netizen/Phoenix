"""Opt-in PostgreSQL test. Run using the repository venv with -I -B and this file."""

from datetime import UTC, datetime, timezone
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]

if __name__ == "__main__":
    # Import the installed driver before adding the project (which has a test shim).
    if not getattr(psycopg, "__version__", None):
        raise SystemExit("Use python -I to load the installed PostgreSQL driver.")
    sys.path.insert(0, str(ROOT))
    for name in list(os.environ):
        if name.upper().startswith("PG"):
            os.environ.pop(name)
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ["PHOENIX_TEMP_PG_TEST"] = "1"
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider", "--tb=short"]))
else:
    # Only pytest collection can import project modules after the isolated bootstrap.
    from fastapi import HTTPException

    from app.data.postgres import connect_with_retry
    from app.hub.hub import Hub
    from app.hub.mode_checkpoint import PostgresModeCheckpoints
    from app.hub.mode_transition import account_blocker
    from app.hub.runtime import (
        _build_position_trailing_backend,
        _build_profit_lock_manager,
    )
    from app.orders.order_lifecycle import OrderLifecycleService
    from app.orders.order_outbox import PostgresOrderSubmissionOutbox
    from app.orders.position_ownership import (
        PositionOwnershipStore,
        PostgresPositionOwnershipBackend,
        derive_contract_key,
    )
    from app.orders.trade_processed_store import PostgresProcessedTradeStore
    from app.pnl.pnl_engine import ACCOUNT_BOOTSTRAP_STRATEGY_ID, PnLEngine
    from app.pnl.position_trailing_lock import PositionTrailingLockManager
    from app.pnl.profit_lock import PostgresProfitLockBackend, ProfitLockManager
    from app.pnl.state_store import PostgresPnLStateStore, build_pnl_state_store
    from app.pnl.types import TradeEvent
    from tests.integration.test_execution_mode_transition import (
        OrderResponse,
        case,
        clear,
        poll,
        request,
    )

pytestmark = pytest.mark.skipif(
    os.getenv("PHOENIX_TEMP_PG_TEST") != "1" or not hasattr(psycopg, "__version__"),
    reason="requires explicit isolated PostgreSQL test run",
)


@pytest.fixture(scope="module")
def cluster():
    yield from _isolated_database()


def _isolated_database():
    """Create a private loopback cluster. Never accept an existing DSN or data directory."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
    with TemporaryDirectory(prefix="phoenix-pg-check-") as work:
        root = Path(work)
        data = root / "data"
        secret = secrets.token_urlsafe(32)
        password = root / "init-password"
        password.write_text(secret + "\n", encoding="ascii")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        client_file = root / "pgpass"
        client_file.write_text(f"127.0.0.1:{port}:postgres:phoenix_test:{secret}\n", encoding="ascii")
        client_file.chmod(0o600)
        dsn = psycopg.conninfo.make_conninfo(
            host="127.0.0.1", hostaddr="127.0.0.1", port=port, dbname="postgres", user="phoenix_test",
            passfile=str(client_file), sslmode="disable", connect_timeout=15,
        )
        def run(binary, *args):
            exe = shutil.which(binary)
            if not exe:
                raise RuntimeError(f"Missing PostgreSQL binary {binary}")
            # On Windows the server can inherit pg_ctl's pipes, preventing
            # communicate() from observing EOF until the server stops.
            output = root / "command.log"
            with output.open("ab") as log:
                result = subprocess.run(
                    [exe, *args], env=env, cwd=work, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=60,
                )
            if result.returncode:
                raise RuntimeError(f"{binary} failed. {output.read_text(errors='replace')[-500:]}")

        run("initdb", "-D", str(data), "-U", "phoenix_test", "-A", "scram-sha-256",
            "--pwfile", str(password), "--encoding=UTF8", "--locale=C", "--no-sync")
        password.unlink()
        try:
            run("pg_ctl", "-D", str(data), "-l", str(root / "server.log"), "-w", "-t", "30",
                "-o", f"-h 127.0.0.1 -p {port}", "start")
            with psycopg.connect(dsn) as conn:
                assert Path(conn.execute("SHOW data_directory").fetchone()[0]).samefile(data)
                for n in ("001", "008", "009", "012", "013", "016", "027", "027", "028", "028"):
                    sql, = (ROOT / "migrations").glob(n + "_*.sql")
                    conn.execute(sql.read_text(encoding="utf-8-sig"))
                    if n == "013":
                        conn.execute(
                            "INSERT INTO profit_lock_state (tenant_id, broker_account_id, last_reset_date, "
                            "target_reached, peak_total_pnl) VALUES ('t','old',%s,TRUE,4000)",
                            (ProfitLockManager()._today(),),
                        )
            yield dsn
        finally:
            if (data / "postmaster.pid").exists():
                run("pg_ctl", "-D", str(data), "-m", "fast", "-w", "-t", "30", "stop")


def test_dashboard_migration_is_empty_unique_and_preserves_existing_rows(cluster):
    sql = (ROOT / "migrations/029_dashboard_users.sql").read_text(encoding="utf-8-sig")
    with psycopg.connect(cluster) as conn:
        conn.execute(sql)
        assert conn.execute("SELECT count(*) FROM users").fetchone() == (0,)
        conn.execute(
            "INSERT INTO users (id,email,name,password_hash,role) "
            "VALUES ('fixture','fixture@example.invalid','fixture','disabled','VIEWER')"
        )
        conn.execute(sql)
        assert conn.execute("SELECT id,role FROM users").fetchall() == [("fixture", "VIEWER")]
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(
                "INSERT INTO users (id,email,name,password_hash,role) "
                "SELECT 'second', upper(email), name, password_hash, role FROM users"
            )


def test_migration_preserves_an_unverified_legacy_peak_without_triggering_an_exit(cluster):
    manager = ProfitLockManager(backend=PostgresProfitLockBackend(cluster))
    assert manager.handoff_blocker("t", "old", target=1000) == "unverified_profit_lock_peak"
    decision = _lock(manager, 3599.99, "old")
    assert decision.lock_active and not decision.exit_required and decision.lock_floor is None
    with psycopg.connect(cluster) as conn:
        assert conn.execute(
            "SELECT peak_total_pnl, target_reached, peak_observed FROM profit_lock_state "
            "WHERE tenant_id='t' AND broker_account_id='old'"
        ).fetchone() == (4000, True, False)


def test_enrollment_scope_and_stale_writers(cluster):
    storage = PostgresModeCheckpoints(cluster)
    state = storage.restore("tenant", "fresh", "SHADOW")
    assert state.phase == "VERIFYING"
    with pytest.raises(RuntimeError):
        storage.restore("different", "fresh", "LIVE")
    active = storage.advance(state, "SHADOW", "ACTIVE")
    with pytest.raises(RuntimeError):
        storage.advance(state, "SHADOW", "DRAINING")
    with pytest.raises(ValueError):
        storage.advance(active, "LIVE", "ACTIVE")
    assert storage.restore("tenant", "fresh", "LIVE") == active


@pytest.mark.parametrize("source,destination", [("SHADOW", "LIVE"), ("LIVE", "SHADOW")])
@pytest.mark.parametrize("interrupt", ["before_commit", "after_commit"])
def test_interrupted_writer_preserves_last_verified_phase(cluster, source, destination, interrupt):
    """Terminate only our disposable worker. No Python cleanup or connection close."""
    account = f"crash-{source}-{interrupt}"
    worker = """
import os, sys, psycopg
sys.path.insert(0, os.getcwd())
from app.hub.mode_checkpoint import PostgresModeCheckpoints
source, destination, account, interrupt = sys.argv[1:]
storage = PostgresModeCheckpoints(sys.stdin.read())
held = storage.restore("test", account, source)
active = storage.advance(held, source, "ACTIVE")
draining = storage.advance(active, source, "DRAINING")
def stop():
    os._exit(81)
storage.advance(draining, destination, "VERIFYING",
                blocker=stop if interrupt == "before_commit" else None)
os._exit(82)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", worker, source, destination, account, interrupt],
        input=cluster, text=True, cwd=ROOT, timeout=25, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == (81 if interrupt == "before_commit" else 82)
    restored = PostgresModeCheckpoints(cluster).restore("test", account, destination)
    expected = (source, "DRAINING", 3) if interrupt == "before_commit" else (destination, "VERIFYING", 4)
    assert (restored.mode, restored.phase, restored.revision) == expected


def _lock(manager, total, account="a"):
    return manager.evaluate(
        tenant_id="t", broker_account_id=account, total_pnl=total, target=1000,
        giveback_pct=0.10, signal_valid=True, require_signal=True, exit_cooldown_seconds=0,
    )


def test_account_pnl_and_peak_recovery_across_modes(cluster, tmp_path, monkeypatch):
    settings = SimpleNamespace(control_plane_backend="postgres", profit_lock_enabled=True,
                               default_time_zone="Asia/Kolkata")
    monkeypatch.setenv("SHADOW_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("PNL_STATE_BACKEND", "postgres")
    monkeypatch.setenv("PNL_STATE_TABLE", "replay_pnl")
    monkeypatch.setattr("app.pnl.state_store.get_control_plane_dsn", lambda _: cluster)
    monkeypatch.setattr("app.hub.runtime.get_sweep_state_dsn", lambda _: cluster)
    monkeypatch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", lambda _: None)

    def load(mode):
        monkeypatch.setenv("TRADE_MODE", mode)
        pnl = PnLEngine(state_store=build_pnl_state_store(settings))
        pnl.ensure_account_snapshot(tenant_id="t", broker_account_id="replay")
        return pnl, _build_profit_lock_manager(settings)

    for mode, close, peak in [("LIVE", 110, 2000), ("SHADOW", 75, 4000)]:
        pnl, manager = load(mode)
        assert pnl.get_current_realized_pnl("t", "replay") == 0
        for quantity, price in [(-30, 100), (30, close)]:
            pnl.on_trade(TradeEvent(
                tenant_id="t", broker_account_id="replay", strategy_id="ema20", symbol="contract",
                qty=quantity, price=price, trade_time=datetime.now(timezone.utc), fees=0.0,
            ))
        assert _lock(manager, peak, "replay").peak_total_pnl == peak
    for mode, realized, peak in [("LIVE", -300, 2000), ("SHADOW", 750, 4000)]:
        pnl, manager = load(mode)
        pnl.sync_account_mark_to_market(tenant_id="t", broker_account_id="replay",
                                        account_unrealized_pnl=0, account_gross_exposure=0,
                                        source="broker_sync_flat")
        assert pnl.flat_handoff_blocker("t", "replay") is None
        assert pnl.get_current_realized_pnl("t", "replay") == realized
        assert manager.handoff_blocker("t", "replay") is None
        decision = _lock(manager, peak * 0.9 - 0.01, "replay")
        assert decision.peak_total_pnl == peak and decision.exit_required


@pytest.mark.parametrize("mode", ["LIVE", "SHADOW"])
@pytest.mark.parametrize("kind", ["account", "position"])
def test_protection_storage_failure_and_recovery(cluster, tmp_path, monkeypatch, mode, kind):
    """Exercise the actual durable stores. No connection to a trading account."""
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setenv("SHADOW_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("app.hub.runtime.get_sweep_state_dsn", lambda _: cluster)
    settings = SimpleNamespace(default_time_zone="Asia/Kolkata", profit_lock_enabled=True,
                               position_trailing_lock_enabled=True)
    account = "phase3-" + kind
    scope = {"tenant_id": "t", "broker_account_id": account}

    def manager():
        if kind == "account":
            return _build_profit_lock_manager(settings)
        return PositionTrailingLockManager(backend=_build_position_trailing_backend(settings))

    def evaluate(service, value):
        params = {**scope, "giveback_pct": 0.10, "exit_cooldown_seconds": 60}
        if kind == "account":
            return service.evaluate(**params, total_pnl=value, target=10000,
                                    signal_valid=True, require_signal=True)
        return service.evaluate(**params, symbol="BANKNIFTY_CE",
                                current_unrealized_pnl=value, floor_inr=500)

    def interrupt(patch, service, operation):
        if mode == "LIVE":
            # Real database errors after a successful connection. Neither
            # a missing relation nor a denied write means an empty account.
            option = "search_path=pg_catalog" if operation == "read" else "default_transaction_read_only=on"
            patch.setattr(service._backend, "_connect", lambda: psycopg.connect(
                cluster, autocommit=True, options="-c " + option,
            ))
            return psycopg.errors.UndefinedTable if operation == "read" else psycopg.errors.ReadOnlySqlTransaction

        def unavailable(*args, **kwargs):
            raise PermissionError("temporary snapshot error")

        patch.setattr(service._backend, {"read": "_read", "write": "_write", "delete": "_delete"}[operation],
                      unavailable)
        return PermissionError

    assert evaluate(manager(), 12000).lock_floor == 10800
    restored = manager()
    with monkeypatch.context() as patch, pytest.raises(interrupt(patch, restored, "read")):
        evaluate(restored, 0)
    assert not evaluate(restored, 10800).exit_required
    with monkeypatch.context() as patch, pytest.raises(interrupt(patch, restored, "write")):
        evaluate(restored, 10799.99)
    # No false cooldown from a failed decision. Persistence makes the next
    # successful exit visible after a manager restart.
    assert evaluate(restored, 10799.99).exit_required
    after = manager()
    retry = evaluate(after, 10799.99)
    assert retry.lock_floor == 10800 and not retry.exit_required and retry.exit_reason == "exit_cooldown"
    if kind == "position":
        with monkeypatch.context() as patch, pytest.raises(interrupt(patch, after, "delete")):
            after.reset_position(**scope, symbol="BANKNIFTY_CE")
        assert manager().has_unresolved_peak("t", account)
        after.reset_position(**scope, symbol="BANKNIFTY_CE")
        assert not manager().has_unresolved_peak("t", account)


def restart(c, dsn):
    """Recreate the Hub, lifecycle and durable stores while retaining broker doubles."""
    c.position_ownership_store = PositionOwnershipStore(
        backend=PostgresPositionOwnershipBackend(dsn=dsn)
    )
    c.settings = SimpleNamespace(profit_lock_enabled=True)
    c.profit_lock_manager = ProfitLockManager(backend=PostgresProfitLockBackend(dsn))
    c.pnl_engine = PnLEngine(state_store=PostgresPnLStateStore(dsn=dsn))
    c.pnl_engine.ensure_account_snapshot(tenant_id="t", broker_account_id="a")
    c.hub = Hub(
        pnl_engine=c.pnl_engine,
        position_ownership_store=c.position_ownership_store,
        mode_checkpoints=PostgresModeCheckpoints(dsn),
    )
    c.hub._control_plane_ready = AsyncMock(return_value=True)
    c.hub.set_mode_check(lambda runner, **kw: account_blocker(c, runner, **kw))
    c.state_store = c.hub.state_store
    c.order_submission_outbox = PostgresOrderSubmissionOutbox(dsn=dsn)
    c.order_lifecycle = OrderLifecycleService(
        state_store=c.state_store, pnl_engine=c.pnl_engine,
        processed_store=PostgresProcessedTradeStore(dsn=dsn),
        submission_outbox=c.order_submission_outbox,
    )
    with psycopg.connect(dsn) as conn:
        c.order_lifecycle.load_position_records(conn)


@pytest.mark.asyncio
async def test_restart_during_switch_and_actual_transaction_rollback(case, cluster, monkeypatch):
    c = case
    monkeypatch.setattr("app.data.postgres.connect_with_retry", connect_with_retry)
    monkeypatch.setattr("app.data.postgres.get_control_plane_dsn", lambda: cluster)
    monkeypatch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", lambda _: None)
    restart(c, cluster)
    assert _lock(c.profit_lock_manager, 2500).peak_total_pnl == 2500
    await c.hub.initialize()
    runner = await poll(c)
    assert runner.mode_transition_reason
    await c.hub._reconcile_runners_once()
    assert not runner.mode_transition_reason
    assert runner.runtime_mode == "SHADOW"
    assert c.pnl_engine.get_snapshot("t", "a", ACCOUNT_BOOTSTRAP_STRATEGY_ID).freshness_source == "bootstrap"

    # Reproduce a legacy virtual fill, preserving both durable sources of evidence.
    req = request()
    req.origin_execution_mode = "SHADOW"
    key, _ = derive_contract_key(req)
    response = OrderResponse("test-open", "COMPLETE", "ok", filled_quantity=30, average_price=950,
                             execution_mode="SHADOW", virtual=True)
    scope = dict(tenant_id="t", broker_account_id="a", strategy_id="ema20_strategy")
    outbox = c.order_submission_outbox
    outbox.reserve_submission(**scope, submission_key="key", hub_order_id="hub", order_req=req,
                              contract_key=key, ownership_strategy_id=None, created_at=datetime.now(timezone.utc))
    outbox.record_response(**scope, submission_key="key", response=response, updated_at=datetime.now(timezone.utc))
    c.order_lifecycle.register_submission(**scope, hub_order_id="hub", order_req=req,
                                          contract_key=key, response=response)
    with psycopg.connect(cluster) as conn:
        assert c.order_lifecycle.save_position_records(conn) == 1
    c.shadow.get_positions = AsyncMock(return_value=c.state_store.get_positions("a"))
    c.sub = c.sub.model_copy(update={"mode": "LIVE"})
    await c.hub._reconcile_runners_once()
    assert PostgresModeCheckpoints(cluster).restore("t", "a", "LIVE").phase == "DRAINING"
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is None, c.hub.mode_transition_blocks

    restart(c, cluster)
    await c.hub.initialize()
    live = c.hub.get_runner("a")
    assert live.mode_transition_reason
    assert (await live.place_order(request())).status == "REJECTED"
    prior, = c.order_lifecycle.list_position_records()
    assert c.order_lifecycle.is_virtual_entry(prior)
    # A terminal outbox flag alone is insufficient. Corrupt one persisted
    # field at a time, then restore the original JSON before continuing.
    with psycopg.connect(cluster) as conn:
        conn.execute("CREATE TEMP TABLE saved_order AS SELECT * FROM order_submission_outbox WHERE submission_key='key'")
        for mutation in (
            """broker_response_json = broker_response_json || '{"filled_quantity":0}'::jsonb""",
            """broker_response_json = broker_response_json || '{"status":"REJECTED"}'::jsonb""",
            """order_request_json = order_request_json || '{"symbol":"BANKNIFTY29DEC2663500PE"}'::jsonb""",
            """order_request_json = order_request_json || '{"origin_execution_mode":"LIVE"}'::jsonb""",
        ):
            conn.execute(f"UPDATE order_submission_outbox SET {mutation} WHERE submission_key='key'")
            conn.commit()
            assert c.order_submission_outbox.confirmed_virtual_entry(prior) is None
            conn.execute(
                "UPDATE order_submission_outbox SET order_request_json=s.order_request_json, "
                "broker_response_json=s.broker_response_json FROM saved_order s "
                "WHERE order_submission_outbox.submission_key=s.submission_key"
            )
    assert c.order_submission_outbox.confirmed_virtual_entry(prior) == (req.position_label, req.symbol)
    for _ in range(3):
        await poll(c)
    await c.hub._reconcile_runners_once()
    assert live.mode_transition_reason == "unresolved_position_record"

    def read_state():
        with psycopg.connect(cluster) as conn:
            return conn.execute(
                "SELECT position_state, net_qty FROM internal_position_records WHERE position_id=%s",
                (prior.position_id,),
            ).fetchone()

    # Simulate an order arriving after UPDATE and before COMMIT.
    outbox_check = c.order_submission_outbox.has_active_submissions
    checks = []
    def late_order(account):
        checks.append(read_state())
        return len(checks) == 2 or outbox_check(account)
    monkeypatch.setattr(c.order_submission_outbox, "has_active_submissions", late_order)
    with pytest.raises(HTTPException) as error:
        clear(c, prior)
    assert error.value.status_code == 409
    assert checks == [("OPEN", -30), ("OPEN", -30)] and read_state() == ("OPEN", -30)
    monkeypatch.setattr(c.order_submission_outbox, "has_active_submissions", outbox_check)
    assert clear(c, prior)["status"] == "ok"
    assert read_state() == ("FLAT", 0)
    restart(c, cluster)
    await c.hub.initialize()
    assert c.hub.get_runner("a").mode_transition_reason
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert not c.hub.mode_transition_blocks
    assert PostgresModeCheckpoints(cluster).restore("t", "a", "LIVE").phase == "ACTIVE"
    assert not c.order_lifecycle.list_position_records()
    assert _lock(c.profit_lock_manager, 2249.99).peak_total_pnl == 2500
    assert c.pnl_engine.get_current_realized_pnl("t", "a") == 0

    # Lose the source runner before it has proved flat. Neither adapter
    # may be selected just because the subscription now requests SHADOW.
    c.sub = c.sub.model_copy(update={"mode": "SHADOW"})
    await c.hub._reconcile_runners_once()
    old = await poll(c)
    checkpoints = c.hub._mode_checkpoints
    advance = checkpoints.advance

    def concurrent_poll(prior, mode, phase, *, blocker):
        def invalidate():
            # As in _sync_orders, a new read invalidates the last book
            # until the broker responds. The SQL update has already run.
            old._verified_orders_at = 0.0
            return blocker()
        return advance(prior, mode, phase, blocker=invalidate)

    monkeypatch.setattr(checkpoints, "advance", concurrent_poll)
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is old
    assert old.mode_transition_reason == "awaiting_new_snapshots"
    assert PostgresModeCheckpoints(cluster).restore("t", "a", "LIVE").phase == "DRAINING"
    restart(c, cluster)
    await c.hub.initialize()
    assert c.hub.get_runner("a") is None
    assert c.hub.mode_transition_blocks == {"a": "prior_runner_evidence_missing"}
    c.sub = c.sub.model_copy(update={"mode": "LIVE"})
    await c.hub._reconcile_runners_once()
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert not c.hub.mode_transition_blocks
    c.sub = c.sub.model_copy(update={"mode": "SHADOW"})
    await c.hub._reconcile_runners_once()
    await poll(c)
    await c.hub._reconcile_runners_once()
    assert c.hub.get_runner("a") is None
    restart(c, cluster)
    await c.hub.initialize()
    shadow = await poll(c)
    await c.hub._reconcile_runners_once()
    assert shadow.mode_transition_reason == "open_or_unverified_position"
    assert (await shadow.place_order(request())).status == "REJECTED"
    assert PostgresModeCheckpoints(cluster).restore("t", "a", "SHADOW").phase == "VERIFYING"


def test_terminal_updates_isolate_reused_virtual_ids(cluster):
    box = PostgresOrderSubmissionOutbox(dsn=cluster)
    scope = {"tenant_id": "t", "broker_account_id": "legacy", "strategy_id": "ema20_strategy"}
    now = datetime.now(UTC)
    for key in ("old", "new"):
        box.reserve_submission(**scope, submission_key=key, hub_order_id=key, order_req=request(),
                               contract_key=None, ownership_strategy_id=None, created_at=now)
        box.record_response(**scope, submission_key=key, updated_at=now,
                            response=OrderResponse("reused", "OPEN", "ok"))
    args = {"broker_order_id": "reused", "terminal_status": "FILLED", "updated_at": now}
    assert box.mark_terminal_by_broker_order(**scope, hub_order_id="unknown", **args) is None
    assert box.mark_terminal_by_broker_order(**scope, hub_order_id="new", **args).submission_key == "new"
    active = [r.submission_key for r in box.list_active_submissions() if r.broker_account_id == "legacy"]
    assert active == ["old"]
    assert box.has_active_submissions("legacy")


async def _boot_transition(dsn, directory, source, destination, step):
    """One isolated backend process. All broker I/O uses the fixture's doubles."""
    with pytest.MonkeyPatch.context() as patch:
        fixture = case.__wrapped__(patch, Path(directory))
        c = next(fixture)
        patch.setattr("app.data.postgres.connect_with_retry", connect_with_retry)
        patch.setattr("app.data.postgres.get_control_plane_dsn", lambda: dsn)
        patch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", lambda _: None)
        restart(c, dsn)
        checkpoints = c.hub._mode_checkpoints
        c.sub = c.sub.model_copy(update={"mode": source if step == "drain" else destination})
        await c.hub.initialize()
        if step == "missing":
            assert c.hub.get_runner("a") is None
            assert c.hub.mode_transition_blocks["a"] == "prior_runner_evidence_missing"
            c.sub = c.sub.model_copy(update={"mode": source})
            await c.hub._reconcile_runners_once()
        runner = await poll(c)
        if step != "drain" or source != "LIVE":
            assert runner.mode_transition_reason and (await runner.place_order(request())).status == "REJECTED"
        else:
            assert checkpoints.restore("t", "a", source).phase == "ACTIVE"
        await c.hub._reconcile_runners_once()
        assert not runner.mode_transition_reason, c.hub.mode_transition_blocks
        if step == "verify":
            assert runner.runtime_mode == destination
            assert checkpoints.restore("t", "a", destination).phase == "ACTIVE"
        else:
            c.sub = c.sub.model_copy(update={"mode": destination})
            await c.hub._reconcile_runners_once()
            assert checkpoints.restore("t", "a", source).phase == "DRAINING"
            assert runner.mode_transition_reason
            if step == "missing":
                await poll(c)
                await c.hub._reconcile_runners_once()
                assert c.hub.get_runner("a") is None, c.hub.mode_transition_blocks
                assert checkpoints.restore("t", "a", destination).phase == "VERIFYING"
        with pytest.raises(StopIteration):
            next(fixture)


def test_backend_process_restarts_in_both_directions(tmp_path):
    # Use a separate cluster so none of the intentionally unresolved fixtures
    # in the rollback tests can qualify a fresh runner.
    from contextlib import contextmanager
    worker = """
import asyncio, os, sys, psycopg
sys.path.insert(0, os.getcwd())
from tests.integration.test_mode_checkpoint_postgres import _boot_transition
asyncio.run(_boot_transition(sys.stdin.read(), *sys.argv[1:]))
"""
    env = {k: v for k, v in os.environ.items() if k.upper() in
           {"PATH", "SYSTEMROOT", "USERPROFILE", "TEMP", "TMP", "LOCALAPPDATA", "WINDIR"}}
    env.update(PYTHON_DOTENV_DISABLED="1", APP_LOG_DIR=str(tmp_path))
    with contextmanager(_isolated_database)() as dsn:
        for source, dest in (("SHADOW", "LIVE"), ("LIVE", "SHADOW")):
            for step in ("drain", "missing", "verify"):
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", worker, str(tmp_path), source, dest, step],
                    check=False, input=dsn, cwd=ROOT, env=env, text=True, capture_output=True, timeout=120,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if result.returncode:
                    pytest.fail(f"{source} {step} failed: {result.stderr[-1200:]}")


@pytest.fixture(scope="module")
def phase4_database():
    # Startup recovery scans all active accounts, including other test fixtures.
    yield from _isolated_database()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["SHADOW", "LIVE"])
async def test_phase4_durable_booking_recovery_and_eod(phase4_database, monkeypatch, mode, caplog):
    """Replay #405 plus an EOD retry using real database stores and no broker."""
    from dataclasses import replace
    from datetime import timedelta

    from app.brokers.base import OrderPurpose, OrderSide, OrderStatus
    from app.core.clock import SimulatedClock
    from app.core.dashboard_bus import DashboardBus, dashboard_bus
    from app.data import trade_store_postgres
    from app.data.state_store import StateStore
    from app.hub.exit_engines import EODExitEngine
    from app.orders.interceptors import PositionOwnershipInterceptor
    from app.orders.position_authority_recovery import (
        auto_recover_broker_flat_zero_qty_records,
    )
    from app.orders.router import OrderRouter

    cluster = phase4_database
    monkeypatch.setattr("app.data.postgres.get_control_plane_dsn", lambda *_: cluster)
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setenv("ORDER_TRADE_CSV_ENABLED", "false")
    monkeypatch.setenv("ORDER_CSV_ENABLED", "false")
    monkeypatch.setenv("TRADE_CSV_ENABLED", "false")
    monkeypatch.setattr("app.orders.order_lifecycle.insert_trade_record", lambda *a, **kw: None)
    monkeypatch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", lambda _: None)
    monkeypatch.setattr("app.orders.position_authority_recovery.emit_audit_event", lambda **kw: None)
    monkeypatch.setattr(OrderRouter, "_record_order_to_bq", lambda *a, **kw: None)
    monkeypatch.setattr(dashboard_bus, "__dict__", DashboardBus().__dict__)
    settings = SimpleNamespace(default_time_zone="Asia/Kolkata", position_ownership_enabled=True,
                               position_ownership_allow_system_exit=True, order_router_enforce_idempotency=True,
                               enable_eod_exit=True, eod_exit_time="15:20", eod_cancel_open_orders_enabled=False)
    monkeypatch.setattr("app.orders.router.get_settings", lambda: settings)
    monkeypatch.setattr("app.orders.router.get_runtime_settings", lambda **kwargs: settings)
    owner = "ema20_strategy"
    account = "phase4-" + mode
    scope = {"tenant_id": "t", "broker_account_id": account}
    virtual = mode == "SHADOW"
    entry = replace(request(), origin_execution_mode=mode, symbol_token="123")
    key, _ = derive_contract_key(entry)
    dashboard_bus.set_instrument_meta({entry.position_label: {
        "symbol": entry.symbol, "token": "123", "lot_size": 30, "exchange": "NFO",
    }})
    clock = SimulatedClock(datetime.now(UTC).replace(hour=9, minute=49, second=59, microsecond=0))
    runner = SimpleNamespace(**scope, runtime_mode=mode, is_running=True, place_order=AsyncMock())
    hub = SimpleNamespace(get_runner=lambda _: runner)
    table = "shadow_phase4_pnl" if virtual else "phase4_pnl"

    def boot():
        state = StateStore()
        pnl = PnLEngine(state_store=PostgresPnLStateStore(dsn=cluster, table_name=table), clock=clock)
        pnl.ensure_account_snapshot(**scope)
        markers = PostgresProcessedTradeStore(dsn=cluster)
        ownership = PositionOwnershipStore(backend=PostgresPositionOwnershipBackend(dsn=cluster))
        outbox = PostgresOrderSubmissionOutbox(dsn=cluster)
        shared = {"state_store": state, "pnl_engine": pnl, "position_ownership_store": ownership,
                  "submission_outbox": outbox, "clock": clock}
        service = OrderLifecycleService(**shared, processed_store=markers)
        with psycopg.connect(cluster) as conn:
            service.load_position_records(conn)
        router = OrderRouter(**shared, hub=hub, capital_engine=None, risk_engine=None, profit_engine=None,
                             order_lifecycle=service, interceptors=(PositionOwnershipInterceptor(store=ownership),))
        return SimpleNamespace(state=state, pnl=pnl, markers=markers, service=service, ownership=ownership,
                               router=router, outbox=outbox)

    def register(c, oid, req, price, *, strategy=owner):
        args = {**scope, "strategy_id": strategy}
        ack = OrderResponse(oid, "FILLED", "fixture", filled_quantity=30, average_price=price,
                            execution_mode=mode, virtual=virtual)
        c.outbox.reserve_submission(**args, submission_key=oid, hub_order_id="hub-" + oid, order_req=req,
                                    contract_key=key, ownership_strategy_id=owner, created_at=clock.now_utc())
        c.router._record_outbox_response(**args, submission_key=oid, response=ack)
        c.service.register_submission(**args, hub_order_id="hub-" + oid, order_req=req,
                                      contract_key=key, ownership_strategy_id=owner, response=ack)

    def fresh(c, positions):
        ts = (clock.now_utc() if positions else datetime.now(UTC)).isoformat()
        c.state.set_positions(account, positions)
        c.state.update_positions_status(account, status="OK", last_ok_ts=ts, last_count=len(positions),
                                        error_reason=None, blocked_ts=None, retry_after_seconds=None)
        c.state.update_orders_ok_ts(account, last_ok_ts=ts)

    def rows():
        with psycopg.connect(cluster) as conn:
            return conn.execute("SELECT trade_id, realized_pnl, strategy_id, execution_mode, virtual "
                                "FROM trades WHERE broker_account_id=%s ORDER BY price DESC", (account,)).fetchall()

    c = boot()
    # Fail after both the processed marker and P&L snapshot have been written.
    def abort(*args):
        raise RuntimeError("ledger unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(trade_store_postgres, "insert_confirmed_fill", abort)
        with pytest.raises(RuntimeError, match="ledger unavailable"):
            register(c, "s1", entry, 875.20)
        assert not c.markers.is_processed(account, "s1") and not rows()
        assert not c.pnl.get_snapshot("t", account, owner)
        assert (await boot().router.recover_submission_outbox())["deferred"] == 1
    complete = PostgresOrderSubmissionOutbox.mark_terminal_by_broker_order

    def fail_after_update(self, **kwargs):
        assert complete(self, **kwargs) is not None
        raise RuntimeError("worker interrupted before commit")

    with monkeypatch.context() as patch:
        patch.setattr(PostgresOrderSubmissionOutbox, "mark_terminal_by_broker_order", fail_after_update)
        assert (await boot().router.recover_submission_outbox())["deferred"] == 1
    assert not c.markers.is_processed(account, "s1") and not rows()
    assert not c.pnl.get_snapshot("t", account, owner)
    assert [r.status for r in c.outbox.list_active_submissions()] == ["ACKED"]
    c = boot()
    c.state.set_orders(account, [OrderStatus("s1", entry.symbol, "SELL", "OPEN", "MARKET", "INTRADAY",
                                             30, 0, None, execution_mode=mode, virtual=virtual)])
    assert (await c.router.recover_submission_outbox())["rehydrated"] == 1
    assert not c.outbox.list_active_submissions()
    assert (await c.router.recover_submission_outbox())["scanned"] == 0
    runner.place_order.assert_not_awaited()
    prior = next(p for p in c.service.list_position_records() if p.account_id == account)
    assert prior.net_qty == -30
    cover = replace(entry, purpose=OrderPurpose.EXIT, side=OrderSide.BUY)
    register(c, "b1", cover, 853.15, strategy="system::position_trailing_lock")
    assert c.pnl.get_current_realized_pnl("t", account) == pytest.approx(661.50)
    fresh(c, [])
    # The stale OPEN poll still prevents declaring this generation flat.
    assert auto_recover_broker_flat_zero_qty_records(
        lifecycle=c.service, state_store=c.state, persist=False, broker_account_id=account,
    )["recovered"] == 0
    c.state.set_orders(account, [])
    fresh(c, [])
    assert auto_recover_broker_flat_zero_qty_records(
        lifecycle=c.service, state_store=c.state, persist=False, broker_account_id=account,
    )["recovered"] == 1
    assert not c.ownership.get_owner(**scope, contract_key=key)
    register(c, "s2", entry, 877.65)
    current = next(p for p in c.service.list_position_records() if p.account_id == account)
    assert current.position_id != prior.position_id
    assert (current.net_qty, current.avg_open_price) == (-30, 877.65)
    assert c.ownership.get_owner(**scope, contract_key=key) == owner
    held = c.state.get_positions(account)
    assert len(held) == 1 and held[0].quantity == -30
    held[0].symbol_token, held[0].lot_size, held[0].exchange = "123", 30, "NFO"
    fresh(c, held)
    runner.place_order.return_value = OrderResponse("b2", "OPEN", "pending", execution_mode=mode, virtual=virtual)

    def eod(c):
        return EODExitEngine(settings=settings, state_store=c.state, order_router=c.router, clock=clock)

    engine = eod(c)
    await engine.maybe_force_exit_all([runner])
    runner.place_order.assert_not_awaited()
    clock.advance(timedelta(seconds=1))
    await engine.maybe_force_exit_all([runner])
    runner.place_order.assert_awaited_once()
    sent = runner.place_order.await_args.args[0]
    assert (sent.tag, sent.quantity, sent.side, sent.symbol) == ("EOD_EXIT", 30, OrderSide.BUY, entry.symbol)
    assert sent.origin_execution_mode == mode
    with psycopg.connect(cluster) as conn:
        c.service.save_position_records(conn)
    c = boot()
    fresh(c, held)
    # Same contract, side and size as b2. This delayed b1 is not the pending exit.
    c.state.set_orders(account, [OrderStatus("b1", entry.symbol, "BUY", "COMPLETE", "MARKET", "INTRADAY",
                                             30, 30, 853.15, updated_at=clock.now_utc().isoformat(),
                                             execution_mode=mode, virtual=virtual)])
    assert (await c.router.recover_submission_outbox())["rehydrated"] == 1
    assert [r.broker_order_id for r in c.outbox.list_active_submissions()] == ["b2"]
    # A competing risk exit has its own submission key and can outlive the
    # in-memory ownership watchdog. The recovered cover still owns this leg.
    clock.advance(timedelta(seconds=330))
    fresh(c, held)
    _, retry = await c.router.submit_order(
        **scope, strategy_id=owner, order_req=replace(
            sent, tag="KILL_SWITCH_EXIT", idempotency_key="separate-protection",
            quantity=30, broker_unit_exit=True, require_position_evidence=True,
        ),
    )
    assert (retry.status, retry.message) == ("REJECTED", "exit_already_in_flight")
    runner.place_order.assert_awaited_once()
    c.state.set_orders(account, [])
    await eod(c).maybe_force_exit_all([runner])
    runner.place_order.assert_awaited_once()
    terminal = OrderStatus("b2", entry.symbol, "BUY", "COMPLETE", "MARKET", "INTRADAY", 30, 30,
                           874.30, updated_at=clock.now_utc().isoformat(), execution_mode=mode, virtual=virtual)
    for oid in ("b1", "b2", "b2"):
        c.service.process_observed_order_status(account, replace(terminal, order_id=oid))
    assert not c.outbox.list_active_submissions()
    assert not c.ownership.get_owner(**scope, contract_key=key)
    assert not c.state.get_positions(account)
    assert not any(p.net_qty for p in c.service.list_position_records() if p.account_id == account)
    restored = boot().pnl
    assert restored.get_current_realized_pnl("t", account) == pytest.approx(762)
    assert restored.get_control_total_pnl("t", account) == pytest.approx(762)
    assert "no tracked open position" not in caplog.text
    ledger = rows()
    assert len(ledger) == 4
    assert {r[0]: r[1] for r in ledger} == pytest.approx({"s1": 0, "b1": 661.5, "s2": 0, "b2": 100.5})
    assert all(row[2:] == (owner, mode, virtual) for row in ledger)
    with psycopg.connect(cluster) as conn:
        ids = conn.execute("SELECT trade_id, hub_order_id FROM trades WHERE broker_account_id=%s",
                           (account,)).fetchall()
    assert all(hub == f"t:{account}:{oid}" for oid, hub in ids)


@pytest.mark.parametrize("mode", ["SHADOW", "LIVE"])
def test_phase4_manual_close_and_equivalent_virtual_cover(phase4_database, monkeypatch, mode):
    """A manual broker fill cannot enter SHADOW. Replay equivalent virtual fills there."""
    from dataclasses import replace
    from datetime import timedelta

    from app.brokers.base import OrderPurpose, OrderSide
    from app.data import trade_store_postgres
    from app.data.state_store import StateStore
    from app.orders.external_fill_reconciler import ExternalFillReconciler

    dsn = phase4_database
    monkeypatch.setenv("TRADE_MODE", mode)
    monkeypatch.setenv("ORDER_TRADE_CSV_ENABLED", "false")
    monkeypatch.setenv("TRADE_CSV_ENABLED", "false")
    monkeypatch.setattr("app.data.postgres.get_control_plane_dsn", lambda *_: dsn)
    monkeypatch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", lambda _: None)
    monkeypatch.setattr("app.orders.order_lifecycle.insert_trade_record", lambda *a, **kw: None)
    account, owner = "manual-" + mode, "ema20_strategy"
    scope = {"tenant_id": "t", "broker_account_id": account}
    virtual = mode == "SHADOW"
    entry = replace(request(), origin_execution_mode=mode)
    key, _ = derive_contract_key(entry)
    PostgresOrderSubmissionOutbox(dsn=dsn)

    def restart():
        table = "shadow_phase4_pnl" if virtual else "phase4_pnl"
        pnl = PnLEngine(state_store=PostgresPnLStateStore(dsn=dsn, table_name=table))
        markers = PostgresProcessedTradeStore(dsn=dsn)
        owners = PositionOwnershipStore(backend=PostgresPositionOwnershipBackend(dsn=dsn))
        lifecycle = OrderLifecycleService(state_store=StateStore(), pnl_engine=pnl, processed_store=markers,
                                          position_ownership_store=owners)
        with psycopg.connect(dsn) as conn:
            lifecycle.load_position_records(conn)
        return SimpleNamespace(owners=owners, lifecycle=lifecycle, pnl=pnl, markers=markers,
                               external=ExternalFillReconciler(pnl, markers))

    def fill(c, req, oid, qty, price):
        c.lifecycle.register_submission(
            **scope, strategy_id=owner, hub_order_id="hub-" + oid, order_req=req, contract_key=key,
            ownership_strategy_id=owner, response=OrderResponse(
                oid, "FILLED", "fixture", filled_quantity=qty, average_price=price,
                execution_mode=mode, virtual=virtual,
            ),
        )

    c = restart()
    fill(c, entry, "initial", 30, 100)
    assert c.owners.get_owner(**scope, contract_key=key) == owner
    with psycopg.connect(dsn) as conn:
        c.lifecycle.save_position_records(conn)

    now = datetime.now(UTC)
    partial = {
        "order_id": "manual1", "symbol": entry.symbol, "side": "BUY", "quantity": 30,
        "filled_quantity": 10, "average_price": 90, "status": "CANCELLED",
        "product_type": "INTRADAY", "updated_at": now,
    }
    final = dict(partial, order_id="manual2", quantity=20, filled_quantity=20, average_price=95,
                 status="COMPLETE", updated_at=now + timedelta(seconds=1))
    tape = [final, partial, partial]
    if not virtual:
        def fail(*args):
            raise RuntimeError("failed before ledger commit")

        with monkeypatch.context() as patch:
            patch.setattr(trade_store_postgres, "insert_confirmed_fill", fail)
            assert c.external.reconcile_orders(**scope, orders=tape) == 0
        assert not any(c.markers.is_processed(account, r["order_id"]) for r in tape)
    c = restart()
    assert c.owners.get_owner(**scope, contract_key=key) == owner
    assert c.pnl.get_current_realized_pnl("t", account) == 0
    assert c.external.reconcile_orders(**scope, orders=[partial]) == (0 if virtual else 1)
    cover = replace(entry, purpose=OrderPurpose.EXIT, side=OrderSide.BUY)
    if virtual:
        assert not c.markers.is_processed(account, "manual1")
        fill(c, replace(cover, quantity=10), "sim1", 10, 90)
    snap = c.pnl.get_snapshot("t", account, owner)
    assert [p.qty for p in snap.open_positions.values()] == [-20]
    assert snap.realized_pnl == pytest.approx(100)
    assert c.external.reconcile_orders(**scope, orders=tape) == (0 if virtual else 1)
    if virtual:
        fill(c, replace(cover, quantity=20), "sim2", 20, 95)
    else:
        # Ownership requires corroborated position snapshots after a broker-side close.
        c.owners.reconcile_broker_positions(**scope, positions=[])
        assert c.owners.get_owner(**scope, contract_key=key) == owner
        c.owners.reconcile_broker_positions(**scope, positions=[])
    c = restart()
    assert c.external.reconcile_orders(**scope, orders=tape) == 0
    assert not c.owners.get_owner(**scope, contract_key=key)
    assert not c.pnl.get_snapshot("t", account, owner).open_positions
    assert c.pnl.get_current_realized_pnl("t", account) == pytest.approx(200)
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT trade_id, strategy_id, execution_mode, virtual, realized_pnl "
                            "FROM trades WHERE broker_account_id=%s ORDER BY trade_id", (account,)).fetchall()
    assert len(rows) == 3 and rows[0][:4] == ("initial", owner, mode, virtual)
    for i, row in enumerate(rows[1:], 1):
        expected = (f"sim{i}", owner, mode) if virtual else (f"manual{i}", "__external__", "EXTERNAL")
        assert row == (*expected, virtual, 100)
