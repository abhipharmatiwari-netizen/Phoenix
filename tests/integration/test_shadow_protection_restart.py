"""Restart tests use only temporary SHADOW data and intercepted order submissions."""

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.brokers.base import OrderRequest, OrderResponse, OrderSide, OrderType, ProductType, TimeInForce
from app.brokers.shadow_client import ShadowBrokerClient
from app.core.dashboard_bus import DashboardBus
from app.data.state_store import StateStore
from app.hub import runtime
from app.hub.exit_engines import PositionTrailingLockEngine
from app.pnl.position_trailing_lock import PositionTrailingLockManager
from app.tenants.models import BrokerAccountModel


SYMBOL = "BANKNIFTY29DEC2663500CE"
LABEL = "BANKNIFTY_ATM_CE_63500"


@pytest.fixture
def shadow(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADE_MODE", "SHADOW")
    monkeypatch.setenv("SHADOW_STATE_DIR", str(tmp_path))
    for key in ("SHADOW_FILL_LATENCY_MS", "SHADOW_SLIPPAGE_BPS", "SHADOW_PARTIAL_FILL_PROB"):
        monkeypatch.setenv(key, "0")
    monkeypatch.setattr(runtime, "get_sweep_state_dsn", lambda *_: pytest.fail("LIVE storage access"))
    quotes = DashboardBus()
    quotes.set_instrument_meta({LABEL: {
        "label": LABEL, "symbol": SYMBOL, "token": "123", "lot_size": 30, "exchange": "NFO",
    }})
    for module in ("app.brokers.shadow_client", "app.hub.exit_engines", "app.orders.position_ownership"):
        monkeypatch.setattr(module + ".dashboard_bus", quotes)
    account = BrokerAccountModel(
        tenant_id="test", broker_account_id="test", broker_type="angel",
        display_name="test", client_code="test", secret_ref="test",
    )
    settings = SimpleNamespace(
        default_time_zone="Asia/Kolkata", profit_lock_enabled=True,
        position_trailing_lock_enabled=True, position_trailing_lock_tick_enabled=True,
        position_trailing_lock_floor_inr=500, position_trailing_lock_giveback_pct=0.10,
        position_trailing_lock_exit_cooldown_seconds=0,
    )
    return SimpleNamespace(
        quotes=quotes, account=account, settings=settings, path=tmp_path,
        runner=SimpleNamespace(tenant_id="test", broker_account_id="test", runtime_mode="SHADOW"),
    )


async def _fill(c, client, side, qty=30, price=967.55):
    c.quotes.record_tick(LABEL, price, datetime.now(timezone.utc))
    result = await client.place_order(OrderRequest(
        symbol=SYMBOL, symbol_token="123", side=side, quantity=qty,
        order_type=OrderType.MARKET, product_type=ProductType.INTRADAY,
        time_in_force=TimeInForce.DAY,
    ))
    assert result.virtual and result.status == "FILLED"
    return (await client.get_positions()).positions


def _engine(c, positions, submit):
    state = StateStore()
    state.set_positions("test", positions)
    backend = runtime._build_position_trailing_backend(c.settings)
    return PositionTrailingLockEngine(
        settings=c.settings, state_store=state, order_router=SimpleNamespace(submit_order=submit),
        manager=PositionTrailingLockManager(backend=backend), inflight_backend=backend,
    )


async def _tick(c, engine, price):
    await engine.evaluate_tick(
        [c.runner], tick_label=LABEL, tick_symbol=SYMBOL, tick_token="123", price=price,
    )


@pytest.mark.asyncio
async def test_shadow_holding_keeps_entry_time_through_partial_fills_and_restart(shadow):
    c = shadow
    broker = ShadowBrokerClient(c.account)
    first = (await _fill(c, broker, OrderSide.SELL))[0]
    added = (await _fill(c, broker, OrderSide.SELL))[0]
    reduced = (await _fill(c, broker, OrderSide.BUY))[0]
    positions = (await ShadowBrokerClient(c.account).get_positions()).positions
    state = StateStore()
    state.set_positions("test", positions)
    restored = state.get_positions("test")[0]
    assert first.entry_ts == added.entry_ts == reduced.entry_ts == restored.entry_ts
    assert await _fill(c, broker, OrderSide.BUY) == []
    reopened = (await _fill(c, broker, OrderSide.SELL))[0]
    assert first.entry_ts != reopened.entry_ts


@pytest.mark.asyncio
@pytest.mark.parametrize("reopened", [False, True])
async def test_peak_and_pending_exit_survive_restart_only_for_original_holding(shadow, reopened):
    c = shadow
    broker = ShadowBrokerClient(c.account)
    submit = AsyncMock(return_value=("id", OrderResponse("virtual-1", "OPEN", "pending")))
    positions = await _fill(c, broker, OrderSide.SELL)
    await _tick(c, _engine(c, positions, submit), 897.80)
    submit.assert_not_awaited()
    if reopened:
        # Simulate a missed close callback. A new trade must start unarmed.
        await _fill(c, broker, OrderSide.BUY)
        await _fill(c, broker, OrderSide.SELL)
    restored = (await ShadowBrokerClient(c.account).get_positions()).positions
    await _tick(c, _engine(c, restored, submit), 975.70)
    if reopened:
        submit.assert_not_awaited()
        return
    submit.assert_awaited_once()
    order = submit.await_args.kwargs["order_req"]
    assert order.side == OrderSide.BUY and order.quantity == 1
    assert order.exit_reason == "position_giveback_breach"
    await _tick(c, _engine(c, restored, submit), 975.70)
    submit.assert_awaited_once()


def test_live_position_peak_recovery_uses_only_live_backend(shadow, monkeypatch):
    monkeypatch.setenv("TRADE_MODE", "LIVE")
    monkeypatch.setattr(runtime, "get_sweep_state_dsn", lambda settings: "test")
    store = Mock()
    store.load_state.return_value = None
    monkeypatch.setattr(runtime, "PostgresPositionTrailingLockBackend", lambda **kw: store)
    def evaluate(pnl):
        manager = PositionTrailingLockManager(
            backend=runtime._build_position_trailing_backend(shadow.settings)
        )
        return manager.evaluate(
            tenant_id="test", broker_account_id="test", symbol=SYMBOL,
            current_unrealized_pnl=pnl, floor_inr=500, giveback_pct=0.1, exit_cooldown_seconds=0,
        )
    assert evaluate(2092.50).armed
    store.load_state.return_value = store.save_state.call_args.args[0]
    assert evaluate(-244.50).exit_required
    assert not list(shadow.path.iterdir())
    monkeypatch.setattr(runtime, "PostgresPositionTrailingLockBackend", Mock(side_effect=OSError))
    with pytest.raises(RuntimeError, match="durable position peaks"):
        runtime._build_position_trailing_backend(shadow.settings)


def test_shadow_profit_peak_is_scoped_and_resets_on_new_day(shadow, monkeypatch):
    def evaluate(manager, tenant, account, pnl):
        return manager.evaluate(
            tenant_id=tenant, broker_account_id=account, total_pnl=pnl,
            target=1000, giveback_pct=0.10, require_signal=False,
            signal_valid=True, exit_cooldown_seconds=0,
        )

    manager = runtime._build_profit_lock_manager(shadow.settings)
    assert evaluate(manager, "a", "b", 1200).lock_active
    restored = runtime._build_profit_lock_manager(shadow.settings)
    assert not evaluate(restored, "a", "c", 900).lock_active
    assert not evaluate(restored, "d", "b", 900).lock_active
    assert evaluate(restored, "a", "b", 900).exit_required
    monkeypatch.setattr(restored, "_today", lambda: "2099-01-01")
    assert not evaluate(restored, "a", "b", 900).lock_active


@pytest.mark.asyncio
async def test_invalid_peak_never_overwrites_evidence_or_submits(shadow, caplog):
    c = shadow
    submit = AsyncMock()
    positions = await _fill(c, ShadowBrokerClient(c.account), OrderSide.SELL)
    await _tick(c, _engine(c, positions, submit), 897.80)
    path, = c.path.rglob("peak-*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mode"] = "LIVE"
    path.write_text(json.dumps(data), encoding="utf-8")
    engine = _engine(c, positions, submit)
    with pytest.raises(ValueError, match="scope mismatch"):
        engine.inflight_backend.load_state("test", "test", SYMBOL)
    await _tick(c, engine, 975.70)
    assert "POSITION_TRAILING_LOCK_TICK_RUNNER_ERROR" in caplog.text
    assert "scope mismatch" in caplog.text
    assert json.loads(path.read_text(encoding="utf-8")) == data
    submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["load", "save"])
async def test_shadow_trailing_does_not_submit_without_pending_order_protection(
    shadow, monkeypatch, fault
):
    c = shadow
    submit = AsyncMock()
    positions = await _fill(c, ShadowBrokerClient(c.account), OrderSide.SELL)
    await _tick(c, _engine(c, positions, submit), 897.80)
    engine = _engine(c, positions, submit)
    method = "load_all" if fault == "load" else "save_marker"
    fail = Mock(side_effect=OSError("test storage unavailable"))
    monkeypatch.setattr(engine.inflight_backend, method, fail)
    await _tick(c, engine, 975.70)
    assert fail.called
    submit.assert_not_awaited()
