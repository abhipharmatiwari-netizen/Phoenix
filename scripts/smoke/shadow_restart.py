"""Opt-in offline Docker smoke. Run from a checkout with python -I -B scripts/smoke/shadow_restart.py."""

import io
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tarfile
import time
from uuid import uuid4

PROBE = "/tmp/scripts/smoke/shadow_restart.py"


def source_archive(password, *, database=False):
    root = Path(__file__).resolve().parents[2]
    content = io.BytesIO()
    with tarfile.open(fileobj=content, mode="w") as archive:
        credential = tarfile.TarInfo("test-pg")
        credential.size = len(password)
        archive.addfile(credential, io.BytesIO(password))
        if database:
            files = [*(root / "migrations").glob("*.sql"), root / "scripts/run_migrations.sh"]
        else:
            files = [*(root / "app").rglob("*.py"), root / "app/config/universe.yaml",
                     root / "app/config/strategy_env.yaml", Path(__file__).resolve()]
        for path in files:
            if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError("invalid smoke source")
            entry = tarfile.TarInfo(path.relative_to(root).as_posix())
            data = path.read_bytes()
            if path.suffix == ".sh":
                data = data.replace(b"\r\n", b"\n")
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return content.getvalue()


def docker(*args, data=None, timeout=60):
    result = subprocess.run(["docker", *args], input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout)
    if result.returncode:
        if args[0] == "exec":
            applied = re.findall(rb"Applying migration: ([\w.]+)", result.stdout)
            if applied:
                print("Last migration attempted", applied[-1].decode())
        raise RuntimeError(f"Docker {args[0]} failed with code {result.returncode}")
    return result.stdout.decode().strip()


def create(*args):
    container = docker("create", "--pull=never", "--name", "phoenix-parity-" + uuid4().hex, *args)
    if not re.fullmatch("[a-f0-9]{64}", container):
        raise RuntimeError("Docker did not return a new container ID")
    return container


def smoke():
    password = secrets.token_urlsafe(32).encode()
    db = create("--network", "none", "--tmpfs", "/var/lib/postgresql/data",
                "--env", "POSTGRES_PASSWORD_FILE=/tmp/test-pg",
                "--env", "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256", "postgres:16-alpine")
    try:
        docker("cp", "-", db + ":/tmp", data=source_archive(password, database=True))
        docker("start", db)
        for action in ("apply", "verify"):
            docker("exec", db, "sh", "-ec",
                   'export PGHOST=127.0.0.1 PGPORT=5432 PGDATABASE=postgres PGUSER=postgres '
                   'PGPASSWORD="$(cat /tmp/test-pg)" MIGRATIONS_DIR=/tmp/migrations '
                   'PHX_MIGRATION_APP_NAME=parity-smoke; exec sh /tmp/scripts/run_migrations.sh "$1"',
                   "sh", action, timeout=120)
        result = docker("exec", db, "psql", "-U", "postgres", "-At", "-v", "ON_ERROR_STOP=1",
                        "-c", "SELECT count(*), (SELECT count(*) FROM users) FROM schema_migrations")
        migrations = Path(__file__).resolve().parents[2] / "migrations"
        if result != f"{len(list(migrations.glob('*.sql')))}|0":
            raise RuntimeError("Unexpected migration or user count")
        print("Verified", result.split("|")[0], "migrations and an empty users table")
        exercise_backend(db, source_archive(password))
    finally:
        docker("rm", "--force", db)
        print("Removed temporary database container")


def exercise_backend(db, archive):
    # Share only this test database's loopback network. Neither container has egress.
    container = create(
        "--network", "container:" + db, "--user", "appuser",
        "--cap-drop=ALL", "--security-opt", "no-new-privileges", "--no-healthcheck",
        "--workdir", "/tmp", "--entrypoint", "python", "phoenix:latest",
        "-I", "-B", PROBE, "--inside",
    )
    try:
        docker("cp", "-", container + ":/tmp", data=archive)
        for boot in (1, 2, 3):
            if boot == 1:
                docker("start", container)
            else:
                docker("restart", "--time", "0", container)
            deadline = time.monotonic() + 45
            status = ""
            while time.monotonic() < deadline:
                if docker("inspect", "--format", "{{.State.Running}}", container) != "true":
                    # Never copy free-form container logs to the terminal.
                    lines = docker("logs", container).splitlines()
                    diagnostics = [s for s in lines if re.fullmatch(r"probe [\w.]+ [\w.]+ [0-9]+", s)]
                    raise RuntimeError(f"boot {boot} stopped {diagnostics[-6:]}")
                try:
                    status = docker("exec", container, "python", "-I", "-B", PROBE,
                                    "--probe", str(boot), timeout=10)
                except RuntimeError:
                    # Startup can fail between inspect and exec. Surface the
                    # sanitized startup diagnostics on the next iteration.
                    if docker("inspect", "--format", "{{.State.Running}}", container) == "true":
                        raise
                    continue
                if status == "PASS":
                    print(f"Boot {boot} passed HTTP health, readiness, SHADOW orders, positions and fees")
                    break
                time.sleep(1)
            else:
                raise TimeoutError(f"boot {boot} never became ready ({status})")
    finally:
        docker("rm", "--force", container)
        print("Removed temporary smoke container")


def probe(boot):
    import json
    from http.client import HTTPConnection
    try:
        conn = HTTPConnection("127.0.0.1", 8080, timeout=2)
        for route in ("/health", "/readyz", "/_smoke"):
            conn.request("GET", route)
            response = conn.getresponse()
            data = json.loads(response.read())
            if response.status != 200:
                reason = data.get("reason", "")
                print(route, response.status, reason if re.fullmatch("[a-z_]+", reason) else "unknown")
                return
            if route == "/_smoke":
                if data != {"boot": boot}:
                    print("unexpected boot")
                    return
            elif data.get("ready") is not True:
                print(route, "unready")
                return
    except (OSError, ValueError) as exc:
        print(type(exc).__name__)
        return
    print("PASS")


async def verify(boot):
    from datetime import datetime, timedelta, timezone
    from app.brokers.base import OrderRequest, OrderSide, OrderType, ProductType, TimeInForce
    from app.brokers.shadow_client import ShadowBrokerClient
    from app.core.clock import SimulatedClock
    from app.core.dashboard_bus import dashboard_bus
    from app.hub.account_runner import AccountRunner
    from app.hub.runtime import get_hub_runtime
    from app.tenants.models import BrokerAccountModel

    clock = SimulatedClock(datetime(2026, 12, 18, 4, tzinfo=timezone.utc) + timedelta(seconds=boot))
    account = BrokerAccountModel(broker_account_id="smoke", tenant_id="fixture", broker_type="angel",
                                 display_name="fixture", client_code="fixture", secret_ref="fixture")
    client = ShadowBrokerClient(account, clock=clock)
    dashboard_bus.set_instrument_meta({"fixture": dict(symbol="TEST", token="1", exchange="NFO")})
    dashboard_bus.record_tick("fixture", 100 if boot == 1 else 110, clock.now_utc())
    if boot == 1:
        assert not await client.get_orders()
        await client.place_order(OrderRequest("TEST", 60, OrderSide.SELL, OrderType.MARKET,
                                              ProductType.INTRADAY, TimeInForce.DAY, symbol_token="1"))
    store = get_hub_runtime().state_store
    runner = AccountRunner(tenant_id="fixture", broker_account=account, runtime_mode="SHADOW",
                           broker_client=client, state_store=store)
    try:
        await runner.refresh_state(force=True)
        row, = store.get_order_snapshot("smoke")
        position, = store.get_positions("smoke")
        assert store.get_orders("smoke") == ([row] if boot == 1 else [])
        balance = store.get_balance("smoke")
        assert balance.utilized == (6003 if boot == 1 else 6300)
        assert balance.available == 100000 - row.fees - balance.utilized
    finally:
        runner._release_positions_key()
    assert row.virtual and row.execution_mode == "SHADOW"
    assert re.fullmatch(r"SHADOW-smoke-00000001-[0-9a-f]{32}", row.order_id)
    identity = Path("/tmp/first-shadow-order-id")
    if boot == 1:
        identity.write_text(row.order_id)
    else:
        assert row.order_id == identity.read_text()
    expected = ("PARTIALLY_FILLED", 30, 100, 5) if boot == 1 else ("FILLED", 60, 105, 8)
    assert (row.status, row.filled_quantity, row.average_price, row.fees) == expected
    assert (position.quantity, position.avg_price) == (-row.filled_quantity, row.average_price)
    assert client.shadow_summary()["fees_total"] == row.fees


def serve():
    from contextlib import asynccontextmanager
    import traceback
    if Path(__file__).resolve() != Path(PROBE) or not Path("/.dockerenv").exists():
        raise RuntimeError("expected isolated smoke container")
    os.environ.clear()
    os.environ.update(
        PATH="/usr/local/bin:/usr/bin:/bin", HOME="/tmp", TRADE_MODE="SHADOW",
        ENABLE_MULTI_HUB="true", DISABLE_STREAM_WORKER="true", PYTHON_DOTENV_DISABLED="1",
        CONTROL_PLANE_PG_HOST="127.0.0.1", CONTROL_PLANE_PG_PORT="5432", SCHEMA_CHECK_MODE="strict",
        CONTROL_PLANE_PG_DB="postgres", CONTROL_PLANE_PG_USER="postgres", CONTROL_PLANE_PG_SSLMODE="disable",
        CONTROL_PLANE_PG_PASSWORD=Path("/tmp/test-pg").read_text(),
        SHADOW_STATE_DIR="/tmp/shadow", SHADOW_INITIAL_BALANCE="100000",
        SHADOW_FILL_LATENCY_MS="0", SHADOW_PARTIAL_FILL_PROB="1",
        SHADOW_PARTIAL_FILL_DELAY_MS="1000", SHADOW_SLIPPAGE_BPS="0", SHADOW_SLIPPAGE_MIN_TICKS="0",
        SHADOW_FEE_PER_ORDER="2", SHADOW_FEE_PER_UNIT="0.1",
    )
    sys.path.insert(0, "/tmp")

    def diagnose(exc):
        for frame in traceback.extract_tb(exc.__traceback__)[-6:]:
            print("probe", type(exc).__name__, Path(frame.filename).name, frame.lineno, flush=True)

    try:
        import uvicorn
        from app.server import app
        marker = Path("/tmp/boot")
        boot = int(marker.read_text()) + 1 if marker.exists() else 1
        original = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(application):
            try:
                async with original(application):
                    await verify(boot)
                    marker.write_text(str(boot))
                    yield
            except Exception as exc:
                diagnose(exc)
                raise

        app.router.lifespan_context = lifespan

        @app.get("/_smoke")
        def smoke_status():
            return {"boot": boot}

        uvicorn.run(app, host="127.0.0.1", port=8080, lifespan="on", access_log=False)
    except Exception as exc:
        diagnose(exc)
        raise


if __name__ == "__main__":
    if sys.argv[1:] == ["--inside"]:
        serve()
    elif sys.argv[1:2] == ["--probe"]:
        probe(int(sys.argv[2]))
    else:
        smoke()
