import importlib
import types
from types import SimpleNamespace

import pytest

MODULE_PATH = "app.hub.account_runner"
CALLABLE_NAMES = ['AccountRunner']


def test_import_module_succeeds():
    mod = importlib.import_module(MODULE_PATH)
    assert isinstance(mod, types.ModuleType)


@pytest.mark.parametrize("name", CALLABLE_NAMES)
def test_module_defines_callable(name):
    mod = importlib.import_module(MODULE_PATH)
    assert hasattr(mod, name), f"Module {MODULE_PATH} should define {name}"


@pytest.mark.parametrize("name", CALLABLE_NAMES)
def test_callable_behaviour_placeholder(name):
    mod = importlib.import_module(MODULE_PATH)
    obj = getattr(mod, name)
    assert obj is not None


@pytest.mark.asyncio
async def test_account_runner_login_failure_keeps_runner_not_running():
    mod = importlib.import_module(MODULE_PATH)

    class _BrokerClient:
        async def login(self):
            raise RuntimeError("bad credentials")

    runner = mod.AccountRunner(
        tenant_id="tenant-1",
        broker_account=SimpleNamespace(
            broker_account_id="A1",
            broker_type="angel",
        ),
        broker_client=_BrokerClient(),
        execution_port=SimpleNamespace(),
        runtime_mode="LIVE",
        state_store=SimpleNamespace(),
    )

    await runner.start()

    assert runner.is_running is False
    await runner.stop()


@pytest.mark.asyncio
async def test_post_trade_sync_respects_minimum_interval_backoff_and_expiry(monkeypatch):
    from unittest.mock import AsyncMock
    from app.data.state_store import StateStore

    mod = importlib.import_module(MODULE_PATH)
    now = 100.0
    monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=lambda: now))
    client = SimpleNamespace(get_positions=AsyncMock(return_value=[]), get_orders=AsyncMock(return_value=[]))
    runner = mod.AccountRunner(
        tenant_id="t405",
        broker_account=SimpleNamespace(broker_account_id="a405", broker_type="angel"),
        broker_client=client, execution_port=SimpleNamespace(), runtime_mode="LIVE",
        state_store=StateStore(),
    )
    runner._orders_interval = runner._positions_interval = 90
    runner._last_orders_sync_ts = runner._last_positions_sync_ts = now
    backoff = SimpleNamespace(can_attempt=lambda ts: ts >= 107, register_ok=lambda: None)
    monkeypatch.setattr(runner, "_positions_backoff", lambda: backoff)
    runner.request_post_trade_sync()
    for now, calls in [(104, (0, 0)), (105, (1, 0)), (107, (1, 1)), (121, (1, 1))]:
        await runner._sync_orders()
        await runner._sync_positions()
        assert (client.get_orders.await_count, client.get_positions.await_count) == calls
    await runner.stop()
