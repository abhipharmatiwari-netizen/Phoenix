"""Phase 5. Every fixture uses a synthetic account, clock and order book."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.brokers.base import OrderPurpose, OrderSide, OrderType, TimeInForce
from app.brokers.shadow_client import ShadowBrokerClient, ShadowSnapshotError
from app.core.dashboard_bus import dashboard_bus
from tests.integration.test_order_lifecycle_parity import (
    ACCOUNT,
    ENTRY,
    LABEL,
    START,
    setup_market,
)

BUY = replace(ENTRY, side=OrderSide.BUY)
COVER = replace(BUY, purpose=OrderPurpose.EXIT)


@pytest.fixture
def market(monkeypatch, tmp_path):
    clock = setup_market(monkeypatch, tmp_path)
    network = Mock(side_effect=AssertionError("SHADOW reached a network client"))
    monkeypatch.setattr("socket.create_connection", network)
    monkeypatch.setattr("app.brokers.angel_client.AngelBrokerClient.place_order", network)
    monkeypatch.setattr("app.brokers.angel_client.AngelBrokerClient.cancel_order", network)
    config = SimpleNamespace(capital_margin_short_option_per_lot=200000,
                             capital_margin_futures_per_lot=200000, capital_margin_futures_rate=0.12)
    monkeypatch.setattr("app.config.runtime_config.get_runtime_settings", lambda **kw: config)
    for name, value in {
        "SHADOW_PARTIAL_FILL_PROB": "0", "SHADOW_INITIAL_BALANCE": "1000000",
        "SHADOW_FEE_PER_ORDER": "0", "SHADOW_FEE_PER_UNIT": "0", "SHADOW_TURNOVER_FEE_BPS": "0",
        "SHADOW_IMPACT_TICKS_PER_LOT": "1", "SHADOW_FALLBACK_SPREAD_TICKS": "0",
        "SHADOW_FALLBACK_DEPTH_UNITS": "0",
    }.items():
        monkeypatch.setenv(name, value)

    def tick(value=100, **book):
        dashboard_bus.record_tick(LABEL, value, clock.now_utc(), **book)

    yield SimpleNamespace(clock=clock, tick=tick, client=lambda: ShadowBrokerClient(ACCOUNT, clock=clock))
    network.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("side,price", [(OrderSide.BUY, 100.15), (OrderSide.SELL, 99.85)])
async def test_side_depth_and_price_only_refresh(market, side, price):
    from app.runners.multi_instrument_stream import _publish_market_tick

    packet = {
        "best_5_buy_data": [{"price": 9970, "quantity": 90}, {"price": 9990, "quantity": 30}],
        "best_5_sell_data": [{"price": 10030, "quantity": 90}, {"price": 10010, "quantity": 30}],
    }
    assert _publish_market_tick(label=LABEL, meta={"symbol": ENTRY.symbol}, ltp=100,
                                quote_time=START, now=START, metrics=Mock(), message=packet)
    client = market.client()
    response = await client.place_order(replace(ENTRY, side=side))
    assert response.average_price == pytest.approx(price)
    assert response.details["impact"] == pytest.approx(0.05)
    assert response.details["spread"] == pytest.approx(0.20)
    assert response.details["depth_source"] == "top"
    market.tick()
    fallback = await client.place_order(replace(ENTRY, side=side))
    assert fallback.average_price == 100
    assert fallback.details["depth_source"] == "unavailable"
    assert fallback.details["price_source"] == "ltp_fallback"


@pytest.mark.asyncio
@pytest.mark.parametrize("book", [{"bid": 101, "ask": 100}, {"bid": 99}, {"ask": float("nan")},
                                  {"ask": 102, "ask_size": 0}])
async def test_invalid_or_missing_execution_side_prevents_fill(market, book):
    market.tick(**book)
    client = market.client()
    assert (await client.place_order(BUY)).status == "REJECTED"
    assert (await client.get_balance()).utilized == 0
    assert not (await client.get_positions()).positions


@pytest.mark.asyncio
@pytest.mark.parametrize("side,limit,first,second", [
    (OrderSide.BUY, 100, 101, 100), (OrderSide.SELL, 100, 99, 100),
])
async def test_limit_never_fills_at_ineligible_touch(market, side, limit, first, second):
    order = replace(ENTRY, side=side, order_type=OrderType.LIMIT, limit_price=limit)
    touch = "ask" if side == OrderSide.BUY else "bid"
    market.tick(**{touch: first})
    response = await market.client().place_order(order)
    assert response.status == "OPEN" and response.average_price is None
    assert response.details["reserved_margin"] == (6000 if side == OrderSide.BUY else 400000)
    restored = market.client()
    assert (await restored.get_balance()).utilized == response.details["reserved_margin"]
    market.tick(**{touch: second})
    row, = await restored.get_orders()
    assert row.status == "FILLED" and row.average_price == 100
    assert restored.shadow_summary()["reserved_margin"] == 0
    assert (await restored.get_balance()).utilized == response.details["reserved_margin"]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [replace(BUY, order_type=OrderType.SL, limit_price=101, stop_price=101),
                                   replace(ENTRY, order_type=OrderType.SL, limit_price=99, stop_price=99)])
async def test_stop_limit_latches_across_gap_restart_and_retrace(market, order):
    buy = order.side == OrderSide.BUY
    client = market.client()
    assert (await client.place_order(order)).status == "OPEN"
    market.tick(102 if buy else 98)
    assert (await client.get_orders())[0].status == "OPEN"
    market.tick(100)
    row, = await market.client().get_orders()
    assert row.status == "FILLED" and row.average_price == 100


@pytest.mark.asyncio
async def test_stop_market_uses_execution_quote_and_expiry_releases_reservation(market):
    client = market.client()
    stop = replace(BUY, order_type=OrderType.SLM, stop_price=101)
    assert (await client.place_order(stop)).status == "OPEN"
    market.tick(101, ask=103)
    assert (await client.get_orders())[0].average_price == 103
    pending = await client.place_order(replace(BUY, order_type=OrderType.LIMIT, limit_price=80))
    assert pending.status == "OPEN"
    market.clock.advance(timedelta(hours=6))
    market.tick(79)
    rows = await client.get_orders()
    assert rows[-1].status == "EXPIRED"
    assert (await client.get_balance()).utilized == 60 * 103


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,limit,stop", [(OrderType.LIMIT, 0, None), (OrderType.SL, None, 100),
                                               (OrderType.SL, 99, 100), (OrderType.SLM, None, float("inf"))])
async def test_invalid_terms(market, kind, limit, stop):
    req = replace(BUY, order_type=kind, limit_price=limit, stop_price=stop)
    assert (await market.client().place_order(req)).status == "REJECTED"


@pytest.mark.asyncio
async def test_fee_and_margin_boundaries_partial_cancel_reduce_and_release(market, monkeypatch):
    monkeypatch.setenv("SHADOW_PARTIAL_FILL_PROB", "1")
    monkeypatch.setenv("SHADOW_FEE_PER_ORDER", "2")
    monkeypatch.setenv("SHADOW_FEE_PER_UNIT", "0.1")
    monkeypatch.setenv("SHADOW_INITIAL_BALANCE", "400007.99")
    poor = market.client()
    failed = await poor.place_order(ENTRY)
    assert failed.message == "shadow_insufficient_margin"
    assert (await poor.get_balance()).utilized == 0
    monkeypatch.setenv("SHADOW_INITIAL_BALANCE", "400008")
    client = market.client()
    opening = await client.place_order(ENTRY)
    assert opening.status == "PARTIALLY_FILLED" and opening.filled_quantity == 30
    assert (await client.get_balance()).available == 0
    assert client.shadow_summary()["reserved_margin"] == 200003
    assert (await client.place_order(ENTRY)).status == "REJECTED"
    client = market.client()
    cancel = await client.cancel_order(opening.broker_order_id)
    assert cancel.filled_quantity == 30 and cancel.details["fees"] == 5
    assert (await client.get_balance()).utilized == 200000
    assert (await client.get_balance()).available == 200003
    market.tick(90)
    assert (await client.place_order(replace(COVER, quantity=30))).status == "FILLED"
    final = await market.client().get_balance()
    assert final.utilized == 0 and final.available == final.total == 400298


@pytest.mark.asyncio
async def test_turnover_cost_uses_each_execution_price_and_survives_restart(market, monkeypatch):
    monkeypatch.setenv("SHADOW_TURNOVER_FEE_BPS", "10")
    monkeypatch.setenv("SHADOW_PARTIAL_FILL_PROB", "1")
    monkeypatch.setenv("SHADOW_PARTIAL_FILL_DELAY_MS", "1000")
    market.tick(100)
    client = market.client()
    first = await client.place_order(ENTRY)
    assert first.filled_quantity == 30 and first.details["fees"] == pytest.approx(3)
    assert client.shadow_summary()["reserved_margin"] == pytest.approx(200003)
    monkeypatch.setenv("SHADOW_TURNOVER_FEE_BPS", "0")
    client = market.client()
    market.clock.advance(timedelta(milliseconds=1100))
    market.tick(90)
    order, = await client.get_orders()
    assert order.filled_quantity == 60 and order.fees == pytest.approx(5.70)
    assert client.shadow_summary()["reserved_margin"] == 0


@pytest.mark.parametrize("value", ["nan", "-1", "inf", "10001"])
def test_invalid_turnover_cost_stops_adapter(market, monkeypatch, value):
    monkeypatch.setenv("SHADOW_TURNOVER_FEE_BPS", value)
    with pytest.raises(ValueError, match="SHADOW_TURNOVER"):
        market.client()


@pytest.mark.asyncio
async def test_ioc_does_not_leave_open_orders_or_charge_for_unfilled_units(market, monkeypatch):
    monkeypatch.setenv("SHADOW_PARTIAL_FILL_PROB", "1")
    monkeypatch.setenv("SHADOW_FEE_PER_ORDER", "2")
    monkeypatch.setenv("SHADOW_FEE_PER_UNIT", "0.1")
    client = market.client()
    req = replace(BUY, time_in_force=TimeInForce.IOC)
    miss = await client.place_order(replace(req, order_type=OrderType.LIMIT, limit_price=99))
    assert miss.status == "CANCELLED" and miss.details["fees"] == 0
    partial = await client.place_order(req)
    assert partial.status == "CANCELLED" and partial.filled_quantity == 30
    market.clock.advance(timedelta(seconds=1))
    restored = market.client()
    assert all(row.status == "CANCELLED" for row in await restored.get_orders())
    assert (await restored.get_balance()).utilized == 3000
    assert restored.shadow_summary()["fees_total"] == 5


@pytest.mark.asyncio
async def test_protective_stop_does_not_follow_reentry(market):
    client = market.client()
    await client.place_order(ENTRY)
    stop = await client.place_order(replace(COVER, order_type=OrderType.SLM, stop_price=105))
    assert stop.status == "OPEN"
    await client.place_order(COVER)
    await client.place_order(ENTRY)
    market.tick(110)
    restored = market.client()
    assert {r.order_id: r.status for r in await restored.get_orders()}[stop.broker_order_id] == "CANCELLED"
    assert (await restored.get_positions()).positions[0].quantity == -60
    assert (await restored.get_balance()).utilized == 400000


@pytest.mark.asyncio
async def test_failed_snapshot_write_blocks_following_execution(market, monkeypatch):
    client = market.client()
    monkeypatch.setattr("pathlib.Path.replace", Mock(side_effect=OSError("fixture")))
    with pytest.raises(ShadowSnapshotError):
        await client.place_order(ENTRY)
    assert not client.snapshot_verified
    assert (await client.place_order(ENTRY)).status == "REJECTED"


@pytest.mark.asyncio
async def test_paired_stream_replay_isolates_each_assumption(market, monkeypatch, tmp_path):
    """The same timed stream has a 100 ms uptick and a 1 s second fill."""
    async def replay(name, **settings):
        with monkeypatch.context() as patch:
            clock = setup_market(patch, tmp_path / name)
            for key, value in {"FEE_PER_ORDER": 0, "FEE_PER_UNIT": 0, "PARTIAL_FILL_PROB": 1,
                               "FALLBACK_DEPTH_UNITS": 15, "IMPACT_TICKS_PER_LOT": 0, **settings}.items():
                patch.setenv("SHADOW_" + key, str(value))

            async def latency(seconds):
                clock.advance(timedelta(seconds=seconds))
                if seconds >= 0.100:
                    dashboard_bus.record_tick(LABEL, 101, START + timedelta(milliseconds=100))

            patch.setattr("app.brokers.shadow_client.asyncio.sleep", latency)
            client = ShadowBrokerClient(ACCOUNT, clock=clock)
            ack = await client.place_order(BUY)
            if clock.now_utc() == START:
                dashboard_bus.record_tick(LABEL, 101, clock.advance(timedelta(milliseconds=100)))
            # The next observation should see the original execution assumptions even after restart.
            patch.setenv("SHADOW_IMPACT_TICKS_PER_LOT", "40")
            patch.setenv("SHADOW_FEE_PER_UNIT", "100")
            client = ShadowBrokerClient(ACCOUNT, clock=clock)
            clock.advance(START + timedelta(milliseconds=1200) - clock.now_utc())
            dashboard_bus.record_tick(LABEL, 102, clock.now_utc())
            row, = await client.get_orders()
            balance = await client.get_balance()
            return (ack.broker_order_id, ack.filled_quantity, ack.average_price, row.filled_quantity,
                    row.average_price, row.fees, balance.utilized, row.updated_at)

    base = await replay("baseline")
    assert await replay("repeat") == base
    assert base[1:7] == (30, 100, 60, 101, 0, 6060)
    for key, value, expected in (
        ("FILL_LATENCY_MS", 150, (30, 101, 60, 101.5, 0, 6090)),
        ("FALLBACK_SPREAD_TICKS", 2, (30, 100.05, 60, 101.05, 0, 6063)),
        ("IMPACT_TICKS_PER_LOT", 2, (30, 100.10, 60, 101.10, 0, 6066)),
        ("FEE_PER_ORDER", 2, (30, 100, 60, 101, 2, 6060)),
        ("FEE_PER_UNIT", 0.1, (30, 100, 60, 101, 6, 6060)),
        ("PARTIAL_FILL_PROB", 0, (60, 100, 60, 100, 0, 6000)),
    ):
        observed = await replay(key, **{key: value})
        assert observed[0] == base[0]
        assert observed[1:7] == pytest.approx(expected), key
        if key != "PARTIAL_FILL_PROB":
            assert observed[7] == base[7]


@pytest.mark.asyncio
async def test_pending_margin_rechecked_after_price_gap(market, monkeypatch):
    monkeypatch.setenv("SHADOW_INITIAL_BALANCE", "6060")
    client = market.client()
    order = replace(BUY, order_type=OrderType.SLM, stop_price=101)
    assert (await client.place_order(order)).status == "OPEN"
    assert (await client.get_balance()).available == 0
    assert (await client.place_order(BUY)).status == "REJECTED"
    market.tick(102)
    assert (await client.get_orders())[0].status == "REJECTED"
    assert (await client.get_balance()).utilized == 0
    assert not (await client.get_positions()).positions


@pytest.mark.asyncio
async def test_delay_can_make_a_quote_stale(market, monkeypatch):
    async def delayed(seconds):
        market.clock.advance(timedelta(seconds=seconds))

    monkeypatch.setattr("app.brokers.shadow_client.asyncio.sleep", delayed)
    monkeypatch.setenv("SHADOW_FILL_LATENCY_MS", "2100")
    client = market.client()
    response = await client.place_order(BUY)
    assert response.message == "shadow_ltp_unavailable"
    assert (await client.get_balance()).utilized == 0


@pytest.mark.asyncio
async def test_cancelling_resting_limit_releases_full_reservation(market):
    client = market.client()
    pending = await client.place_order(replace(BUY, order_type=OrderType.LIMIT, limit_price=90))
    assert (await client.get_balance()).utilized == 5400
    assert (await client.cancel_order(pending.broker_order_id)).filled_quantity == 0
    market.tick(85)
    restored = market.client()
    assert (await restored.get_balance()).utilized == 0
    assert not (await restored.get_positions()).positions
