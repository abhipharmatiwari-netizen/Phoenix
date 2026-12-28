"""Fixed synthetic broker tape versus the SHADOW adapter. No LIVE client is constructed."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock, Mock

import pytest

from app.brokers.base import (
    OrderPurpose, OrderRequest, OrderResponse, OrderSide, OrderStatus, OrderType,
    Position, ProductType, TimeInForce,
)
from app.brokers.shadow_client import ShadowBrokerClient
from app.core.clock import SimulatedClock
from app.core.dashboard_bus import DashboardBus, dashboard_bus
from app.data.state_store import StateStore
from app.hub.account_runner import AccountRunner
from app.orders.order_lifecycle import OrderLifecycleService
from app.orders.position_ownership import PositionOwnershipStore, derive_contract_key
from app.orders.trade_processed_store import InMemoryProcessedTradeStore
from app.pnl.pnl_engine import PnLEngine
from app.tenants.models import BrokerAccountModel
from tests.integration.parity_trace import Trace, assert_parity, paise


START = datetime(2026, 12, 18, 4, tzinfo=timezone.utc)
SYMBOL = "BANKNIFTY29DEC2663500CE"
LABEL = "BANKNIFTY_ATM_CE_63500"
OWNER = "ema20_strategy"
SCOPE = dict(tenant_id="tenant", broker_account_id="fixture")
ACCOUNT = BrokerAccountModel(**SCOPE, broker_type="angel", display_name="test",
                             client_code="fixture", secret_ref="fixture")
ENTRY = OrderRequest(
    symbol=SYMBOL, side=OrderSide.SELL, quantity=60, purpose=OrderPurpose.ENTRY,
    product_type=ProductType.INTRADAY, time_in_force=TimeInForce.DAY,
    order_type=OrderType.MARKET, exchange="NFO", symbol_token="123", position_label=LABEL,
)
KEY, _ = derive_contract_key(ENTRY)


def setup_market(patch, directory, mode="SHADOW"):
    for name, value in {
        "TRADE_MODE": mode, "SHADOW_STATE_DIR": str(directory), "SHADOW_FILL_LATENCY_MS": "0",
        "SHADOW_PARTIAL_FILL_PROB": "1", "SHADOW_PARTIAL_FILL_DELAY_MS": "1000",
        "SHADOW_SLIPPAGE_BPS": "0", "SHADOW_SLIPPAGE_ABS": "0", "SHADOW_SLIPPAGE_MIN_TICKS": "0",
        "SHADOW_TICK_SIZE": "0.05", "SHADOW_MAX_LTP_AGE_SECONDS": "2",
        "SHADOW_FEE_PER_ORDER": "2", "SHADOW_FEE_PER_UNIT": "0.1", "SHADOW_RNG_SEED": "406",
        "ORDER_LIFECYCLE_USE_BROKER_SNAPSHOT": "false", "ORDER_SNAPSHOT_PRESERVE_TERMINAL": "false",
        "TRADE_CSV_ENABLED": "0", "ORDER_CSV_ENABLED": "0",
    }.items():
        patch.setenv(name, value)
    patch.setattr(dashboard_bus, "__dict__", DashboardBus().__dict__)
    dashboard_bus.set_instrument_meta({LABEL: dict(symbol=SYMBOL, token="123", lot_size=30, exchange="NFO")})
    dashboard_bus.record_tick(LABEL, 100, START)
    return SimulatedClock(START)


async def run_sequence(mode, patch, directory, cancel):
    shadow = mode == "SHADOW"
    clock = setup_market(patch, directory, mode)
    trace = Trace(START)
    ledger = []
    network = Mock(side_effect=AssertionError("unexpected network call"))
    patch.setattr("socket.create_connection", network)
    patch.setattr("app.data.trade_store_postgres.insert_trade_postgres", lambda row: ledger.append(dict(row)))
    patch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", Mock())
    patch.setattr("app.orders.order_lifecycle.insert_trade_record", Mock())
    state = StateStore()
    pnl = PnLEngine(clock=clock)
    pnl.ensure_account_snapshot(**SCOPE)
    ownership = PositionOwnershipStore()
    service = OrderLifecycleService(
        state_store=state, pnl_engine=pnl, clock=clock, position_ownership_store=ownership,
        processed_store=InMemoryProcessedTradeStore(),
    )
    assert service._stability_flags.order_lifecycle_use_broker_snapshot
    assert service._stability_flags.order_snapshot_preserve_terminal
    client = ShadowBrokerClient(ACCOUNT, clock=clock) if shadow else AsyncMock()
    runner = AccountRunner(tenant_id="tenant", broker_account=ACCOUNT, broker_client=client,
                           state_store=state, position_ownership_store=ownership, runtime_mode=mode)

    def record(phase, request, row):
        trace.record(
            clock.now_utc(), phase, order_id=row.order_id, signal=request.purpose.value,
            contract=row.symbol, side=row.side, quantity=row.quantity, status=row.status,
            filled=row.filled_quantity, price_paise=paise(row.average_price), fees_paise=paise(row.fees),
            owner=ownership.get_owner(**SCOPE, contract_key=KEY),
            position=sum(p.quantity for p in state.get_positions("fixture")),
            pending=service.has_pending_account("fixture"), trades=len(ledger),
            realized_paise=paise(pnl.get_current_realized_pnl("tenant", "fixture")),
        )

    async def sync_position(qty, price):
        if not shadow:
            client.get_positions.return_value = (
                [Position(SYMBOL, qty, price, ProductType.INTRADAY, execution_mode="LIVE", virtual=False)]
                if qty else []
            )
        await runner._sync_positions(force=True)
        assert [(p.quantity, p.avg_price) for p in state.get_positions("fixture")] == (
            [(qty, price)] if qty else []
        )

    async def submit(index, request, price, partial=False):
        request = replace(request, origin_execution_mode=mode)
        dashboard_bus.record_tick(LABEL, price, clock.now_utc())
        lock = ownership.try_acquire(**SCOPE, contract_key=KEY, strategy_id=OWNER,
                                     is_exit_order=request.is_exit_order, unknown_mode="block")
        assert lock.allowed
        if shadow:
            response = await client.place_order(request)
        else:
            qty = 30 if partial else request.quantity
            response = OrderResponse(f"live-{index}", "PARTIALLY_FILLED" if partial else "FILLED",
                                     "fixture", qty, price, execution_mode="LIVE", virtual=False,
                                     details={"fees": 2 + qty / 10})
        ack = dict(**SCOPE, strategy_id=OWNER, hub_order_id=f"hub-{index}", order_req=request,
                   response=response, contract_key=KEY, ownership_pending_acquired=lock.acquired_pending)
        service.register_submission(**ack)
        service.register_submission(**ack)  # acknowledgement redelivery
        if shadow:
            row = next(o for o in await client.get_orders() if o.order_id == response.broker_order_id)
        else:
            row = OrderStatus(response.broker_order_id, SYMBOL, request.side.value, response.status,
                              "MARKET", "INTRADAY", request.quantity, qty, price, fees=response.details["fees"],
                              updated_at=clock.now_utc().isoformat(), execution_mode="LIVE", virtual=False)
        return row

    def report(row):
        service.process_observed_order_status("fixture", row, transition_source="snapshot")

    try:
        first = await submit(1, ENTRY, 100, partial=True)
        assert first.filled_quantity == 30 and service.has_pending_account("fixture") and not ledger
        await sync_position(-30, 100)
        record("partial", ENTRY, first)
        clock.advance(timedelta(milliseconds=999))
        report(first)
        report(replace(first, status="OPEN", filled_quantity=0, average_price=None))
        assert service.has_pending_account("fixture") and not ledger
        if shadow:
            assert (await client.get_orders())[0] == first
        record("pending", ENTRY, first)

        if cancel:
            if shadow:
                result = await client.cancel_order(first.order_id, symbol=SYMBOL)
                assert result.status == "CANCELLED" and result.filled_quantity == 30
                assert result == await client.cancel_order(first.order_id, symbol=SYMBOL)
            size, avg = 30, 100
            terminal = replace(first, status="CANCELLED")
        else:
            size, avg = 60, 105
            terminal = replace(first, status="FILLED", filled_quantity=60, average_price=105, fees=8)
        clock.advance(timedelta(milliseconds=1))
        dashboard_bus.record_tick(LABEL, 110, clock.now_utc())
        if shadow:
            if not cancel:
                result = await client.cancel_order(first.order_id, symbol=SYMBOL)
                assert result.status == "REJECTED" and result.details["reason"] == "already_terminal"
            terminal = (await client.get_orders())[0]
        else:
            terminal.updated_at = clock.now_utc().isoformat()
            client.get_orders.return_value = [terminal]
        await runner._sync_orders(force=True)
        assert not state.get_orders("fixture") and state.get_order_snapshot("fixture") == [terminal]
        await service._tick_once()
        assert not service.has_pending_account("fixture") and len(ledger) == 1
        report(first)
        report(terminal)
        assert first.status == "PARTIALLY_FILLED" and first.filled_quantity == 30
        assert len(ledger) == 1 and not service.has_pending_account("fixture")
        assert ledger[0]["price"] == avg and ledger[0]["fees"] == 2 + size / 10
        assert ownership.get_owner(**SCOPE, contract_key=KEY) == OWNER
        await sync_position(-size, avg)
        record("terminal", ENTRY, terminal)

        # The fixed tape has complete fills for the exit and re-entry.
        if shadow:
            patch.setenv("SHADOW_PARTIAL_FILL_PROB", "0")
            client = ShadowBrokerClient(ACCOUNT, clock=clock)
            runner._broker_client = client
        clock.advance(timedelta(seconds=1))
        exit_req = replace(ENTRY, side=OrderSide.BUY, quantity=size, purpose=OrderPurpose.EXIT)
        closed = await submit(2, exit_req, 90)
        assert closed.status == "FILLED" and len(ledger) == 2
        await sync_position(0, 0)
        assert not ownership.get_owner(**SCOPE, contract_key=KEY)
        record("flat", exit_req, closed)
        expected = 290 if cancel else 884
        assert trace.events[-1].realized_paise == expected * 100
        if shadow:
            assert client.shadow_summary()["net_realized_pnl"] == expected

        clock.advance(timedelta(seconds=1))
        again = await submit(3, ENTRY, 120)
        report(closed)
        report(terminal)
        report(again)
        assert len(ledger) == service.processed_count == 3
        assert all(r["execution_mode"] == mode and r["virtual"] is shadow for r in ledger)
        assert [p.quantity for p in state.get_positions("fixture")] == [-60]
        await sync_position(-60, 120)
        record("re-entry", ENTRY, again)
        assert trace.events[-1].owner == OWNER and trace.events[-1].realized_paise == expected * 100
        network.assert_not_called()
        return trace
    finally:
        runner._release_positions_key()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_partial_terminal_exit_and_reentry(monkeypatch, tmp_path, cancel):
    traces = []
    for mode in ("SHADOW", "LIVE"):
        with monkeypatch.context() as patch:
            traces.append(await run_sequence(mode, patch, tmp_path / mode, cancel))
    assert_parity(*traces)


@pytest.mark.asyncio
async def test_pending_restart_stale_quote_then_reprice_once(monkeypatch, tmp_path):
    clock = setup_market(monkeypatch, tmp_path)
    client = ShadowBrokerClient(ACCOUNT, clock=clock)
    ack = await client.place_order(ENTRY)
    for oid, symbol in (("missing", SYMBOL), ("", SYMBOL), (ack.broker_order_id, "WRONG")):
        assert (await client.cancel_order(oid, symbol=symbol)).status == "REJECTED"
    clock.advance(timedelta(seconds=3))
    monkeypatch.setenv("SHADOW_FEE_PER_UNIT", "3")
    client = ShadowBrokerClient(ACCOUNT, clock=clock)
    assert (await client.get_orders())[0].status == "PARTIALLY_FILLED"
    restored, = (await client.get_positions()).positions
    assert (restored.quantity, restored.symbol_token) == (-30, ENTRY.symbol_token)
    dashboard_bus.record_tick(LABEL, 110, clock.now_utc())
    assert (await client.get_positions()).positions[0].quantity == -60
    for broker in (client, ShadowBrokerClient(ACCOUNT, clock=clock)):
        row, = await broker.get_orders()
        assert (row.status, row.filled_quantity, row.average_price, row.fees) == ("FILLED", 60, 105, 8)
        assert broker.shadow_summary()["fees_total"] == 8


@pytest.mark.asyncio
async def test_unfilled_day_balance_expires_on_date_change(monkeypatch, tmp_path):
    clock = setup_market(monkeypatch, tmp_path)
    client = ShadowBrokerClient(ACCOUNT, clock=clock)
    await client.place_order(ENTRY)
    clock.advance(timedelta(days=1))
    dashboard_bus.record_tick(LABEL, 110, clock.now_utc())
    row, = await client.get_orders()
    assert (row.status, row.filled_quantity, row.fees) == ("EXPIRED", 30, 5)
    assert (await client.get_positions()).positions[0].quantity == -30


def test_normalize_ids_and_clock_origins_but_detect_changes_in_order_or_elapsed_time():
    later = START + timedelta(days=1)
    shadow, live = Trace(START), Trace(later)
    for trace, start, oid in ((shadow, START, "virtual-id"), (live, later, "transport-id")):
        trace.record(start, "ack", order_id=oid)
        trace.record(start + timedelta(seconds=1), "fill", order_id=oid, price_paise=10000)
    assert_parity(shadow, live)
    live.events[1] = replace(live.events[1], elapsed_ms=1001, order=2)
    with pytest.raises(AssertionError, match="elapsed_ms SHADOW=1000 LIVE=1001"):
        assert_parity(shadow, live)
    live.events[1] = replace(live.events[1], elapsed_ms=1000)
    with pytest.raises(AssertionError, match="order SHADOW=1 LIVE=2"):
        assert_parity(shadow, live)
    live.events.pop()
    with pytest.raises(AssertionError, match="missing in LIVE"):
        assert_parity(shadow, live)


@pytest.mark.asyncio
@pytest.mark.parametrize("qty,expected", [(30, 30), (90, 30), (120, 60)])
async def test_virtual_splits_preserve_whole_lots(monkeypatch, tmp_path, qty, expected):
    clock = setup_market(monkeypatch, tmp_path)
    client = ShadowBrokerClient(ACCOUNT, clock=clock)
    ack = await client.place_order(replace(ENTRY, quantity=qty))
    assert ack.filled_quantity == expected
    assert ack.status == ("FILLED" if qty == expected else "PARTIALLY_FILLED")
    clock.advance(timedelta(seconds=1))
    row, = await client.get_orders()
    assert row.status == "FILLED" and row.filled_quantity == qty


@pytest.mark.asyncio
async def test_reassigned_token_cannot_complete_a_pending_order(monkeypatch, tmp_path):
    clock = setup_market(monkeypatch, tmp_path)
    client = ShadowBrokerClient(ACCOUNT, clock=clock)
    ack = await client.place_order(ENTRY)
    dashboard_bus.set_instrument_meta({LABEL: dict(symbol=SYMBOL, token="999", lot_size=30)})
    dashboard_bus.record_tick(LABEL, 500, clock.advance(timedelta(seconds=1)))
    result = await client.cancel_order(ack.broker_order_id)
    assert (result.status, result.filled_quantity, result.average_price) == ("CANCELLED", 30, 100)
    dashboard_bus.set_instrument_meta({LABEL: dict(symbol=SYMBOL, token="123", lot_size=30)})
    dashboard_bus.record_tick(LABEL, 110, clock.now_utc())
    restored = ShadowBrokerClient(ACCOUNT, clock=clock)
    assert (await restored.get_positions()).positions[0].quantity == -30
    assert (await restored.get_orders())[0].status == "CANCELLED"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["legacy", "wrong_tenant", "invalid_time", "untagged"])
async def test_unverified_snapshot_cannot_schedule_a_fill(monkeypatch, tmp_path, invalid):
    clock = setup_market(monkeypatch, tmp_path)
    client = ShadowBrokerClient(ACCOUNT, clock=clock)
    await client.place_order(ENTRY)
    path = tmp_path / "fixture.json"
    payload = json.loads(path.read_text())
    row = payload["orders"][0]
    if invalid == "legacy":
        payload["version"] = 1
        del payload["tenant_id"], row["remainder"], row["fees"]
    elif invalid == "wrong_tenant":
        payload["tenant_id"] = "other"
    elif invalid == "untagged":
        del row["virtual"]
    else:
        row["remainder"]["due"] = "invalid"
    path.write_text(json.dumps(payload))
    clock.advance(timedelta(seconds=1))
    if invalid == "wrong_tenant":
        with pytest.raises(ValueError, match="account mismatch"):
            ShadowBrokerClient(ACCOUNT, clock=clock)
        return
    restored = ShadowBrokerClient(ACCOUNT, clock=clock)
    assert (await restored.get_orders())[0].status == "PARTIALLY_FILLED"
    assert (await restored.get_positions()).positions[0].quantity == -30
    if invalid in {"legacy", "untagged"}:
        before = path.read_bytes()
        assert (await restored.place_order(ENTRY)).message == "unverified_shadow_snapshot"
        assert (await restored.cancel_order(row["order_id"])).status == "REJECTED"
        assert path.read_bytes() == before
