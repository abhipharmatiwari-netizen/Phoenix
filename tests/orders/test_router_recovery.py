from __future__ import annotations

import importlib
from datetime import datetime, timezone

import pytest

from app.brokers.base import (
    OrderRequest,
    OrderPurpose,
    OrderResponse,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    ProductType,
    TimeInForce,
)
from app.data.state_store import StateStore
from app.orders.order_lifecycle import OrderLifecycleService
from app.orders.order_outbox import (
    InMemoryOrderSubmissionOutbox,
    OUTBOX_STATUS_SUBMITTING,
)
from app.orders.trade_processed_store import InMemoryProcessedTradeStore

MODULE_PATH = "app.orders.router"


class _Hub:
    def __init__(self, runner) -> None:
        self._runner = runner

    def get_runner(self, _broker_account_id):
        return self._runner


class _SuccessRunner:
    is_running = True

    def __init__(self, *, broker_order_id: str, status: str = "SUCCESS") -> None:
        self.broker_order_id = broker_order_id
        self.status = status
        self.calls = 0

    async def place_order(self, _order_req):
        self.calls += 1
        return OrderResponse(
            broker_order_id=self.broker_order_id,
            status=self.status,
            message="ok",
            filled_quantity=0,
            average_price=None,
        )


class _CrashAfterAcceptRunner:
    is_running = True

    def __init__(self, *, state_store: StateStore, request_symbol: str, quantity: int) -> None:
        self._state_store = state_store
        self._request_symbol = request_symbol
        self._quantity = quantity
        self.calls = 0

    async def place_order(self, order_req):
        self.calls += 1
        quantity = int(getattr(order_req, "quantity", self._quantity) or self._quantity)
        completed = OrderStatus(
            order_id="OID-RECOVER-1",
            symbol=self._request_symbol,
            side="BUY",
            status="COMPLETE",
            order_type="MARKET",
            product_type="INTRADAY",
            quantity=quantity,
            filled_quantity=quantity,
            average_price=101.5,
            price=None,
            exchange="NFO",
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        self._state_store.set_order_snapshot("A1", [completed])
        self._state_store.set_orders("A1", [])
        raise TimeoutError("broker timeout after accept")


def _patch_router_basics(monkeypatch, mod) -> None:
    monkeypatch.setattr(
        mod.dashboard_bus,
        "resolve_instrument_meta",
        lambda **_k: {"lot_size": 1, "label": "NIFTY_ATM_CE_25750"},
    )
    monkeypatch.setattr(mod.dashboard_bus, "get_fresh_contract_price", lambda **_k: (7000.0, "fixture"))
    monkeypatch.setattr(
        mod,
        "get_runtime_settings",
        lambda **_kwargs: type("Cfg", (), {"order_router_enforce_idempotency": True})(),
    )
    monkeypatch.setattr(mod, "get_settings", lambda: type("Cfg", (), {"default_time_zone": "UTC"})())


def _request(idempotency_key: str | None = None) -> OrderRequest:
    return OrderRequest(
        symbol="NIFTY17FEB2625750CE",
        quantity=1,
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        product_type=ProductType.INTRADAY,
        time_in_force=TimeInForce.DAY,
        symbol_token="12345",
        idempotency_key=idempotency_key,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "origin,destination",
    [("PAPER", "PAPER"), ("SHADOW", "SHADOW"), ("LIVE", "LIVE"),
     ("SHADOW", "LIVE"), ("LIVE", "SHADOW")],
)
async def test_router_replays_completed_outbox_response_across_router_restart(
    monkeypatch, origin, destination
):
    mod = importlib.import_module(MODULE_PATH)
    _patch_router_basics(monkeypatch, mod)

    outbox = InMemoryOrderSubmissionOutbox()
    runner = _SuccessRunner(broker_order_id="OID-OUTBOX-1")
    state_store = StateStore()

    monkeypatch.setenv("TRADE_MODE", origin)
    runner.runtime_mode = origin
    router_1 = mod.OrderRouter(
        hub=_Hub(runner),
        capital_engine=None,
        risk_engine=None,
        profit_engine=None,
        state_store=state_store,
        submission_outbox=outbox,
    )
    first_hub_id, first_response = await router_1.submit_order(
        tenant_id="tenant-1",
        broker_account_id="A1",
        strategy_id="ema20-trend",
        order_req=_request(idempotency_key="idem-outbox-1"),
    )
    assert outbox.list_active_submissions()[0].order_request["origin_execution_mode"] == origin
    monkeypatch.setenv("TRADE_MODE", destination)
    runner.runtime_mode = destination
    router_2 = mod.OrderRouter(
        hub=_Hub(runner),
        capital_engine=None,
        risk_engine=None,
        profit_engine=None,
        state_store=state_store,
        submission_outbox=outbox,
    )
    second_hub_id, second_response = await router_2.submit_order(
        tenant_id="tenant-1",
        broker_account_id="A1",
        strategy_id="ema20-trend",
        order_req=_request(idempotency_key="idem-outbox-1"),
    )

    assert first_hub_id == "idem-outbox-1"
    assert second_hub_id == "idem-outbox-1"
    assert runner.calls == 1
    assert first_response.broker_order_id == "OID-OUTBOX-1"
    if origin == destination:
        assert second_response.broker_order_id == "OID-OUTBOX-1"
    else:
        assert second_response.status == "REJECTED"
        assert second_response.message == "outbox_execution_mode_conflict"
        assert not second_response.broker_order_id
        summary = await router_2.recover_submission_outbox()
        assert summary["deferred"] == 1
        assert summary["rehydrated"] == summary["replayed"] == 0
        assert runner.calls == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode,snapshot_mode,virtual,adopt",
    [
        ("PAPER", None, None, True),
        ("LIVE", None, None, True),
        ("LIVE", "SHADOW", True, False),
        ("LIVE", None, True, False),
        ("SHADOW", "SHADOW", True, True),
        ("SHADOW", "LIVE", False, False),
    ],
)
async def test_router_recovery_adopts_broker_snapshot_after_submit_timeout(
    monkeypatch, mode, snapshot_mode, virtual, adopt
):
    monkeypatch.setenv("TRADE_MODE", mode)
    mod = importlib.import_module(MODULE_PATH)
    _patch_router_basics(monkeypatch, mod)

    inserted_rows: list[dict] = []
    reporting: list[dict] = []
    monkeypatch.setattr(
        "app.orders.order_lifecycle.insert_trade_record",
        lambda row, **_kwargs: reporting.append(dict(row)),
    )
    monkeypatch.setattr(
        "app.data.trade_store_postgres.insert_trade_postgres",
        lambda row, **_kwargs: inserted_rows.append(dict(row)),
    )

    state_store = StateStore()
    outbox = InMemoryOrderSubmissionOutbox()
    lifecycle = OrderLifecycleService(
        state_store=state_store,
        pnl_engine=None,
        processed_store=InMemoryProcessedTradeStore(),
        submission_outbox=outbox,
    )
    runner = _CrashAfterAcceptRunner(
        state_store=state_store,
        request_symbol="NIFTY17FEB2625750CE",
        quantity=1,
    )
    runner.runtime_mode = mode
    router = mod.OrderRouter(
        hub=_Hub(runner),
        capital_engine=None,
        risk_engine=None,
        profit_engine=None,
        state_store=state_store,
        order_lifecycle=lifecycle,
        submission_outbox=outbox,
    )

    with pytest.raises(TimeoutError, match="broker timeout after accept"):
        await router.submit_order(
            tenant_id="tenant-1",
            broker_account_id="A1",
            strategy_id="ema20-trend",
            order_req=_request(idempotency_key="idem-recover-1"),
        )

    active_records = outbox.list_active_submissions()
    assert len(active_records) == 1
    assert active_records[0].status == OUTBOX_STATUS_SUBMITTING
    snapshot = state_store.get_order_snapshot("A1")
    snapshot[0].execution_mode = snapshot_mode
    snapshot[0].virtual = virtual
    state_store.set_order_snapshot("A1", snapshot)

    summary = await router.recover_submission_outbox()

    if not adopt:
        assert summary["deferred"] == summary["unresolved_active"] == 1
        assert summary["adopted"] == summary["replayed"] == 0
        assert runner.calls == 1
        assert inserted_rows == reporting == []
        assert outbox.list_active_submissions()[0].status == OUTBOX_STATUS_SUBMITTING
        return
    assert summary["adopted"] == 1
    assert runner.calls == 1
    assert len(inserted_rows) == 1
    assert inserted_rows[0]["trade_id"] == "OID-RECOVER-1"
    assert inserted_rows[0]["execution_mode"] == mode
    assert inserted_rows[0]["virtual"] is (mode == "SHADOW")
    assert [row["trade_id"] for row in reporting] == ([] if mode == "SHADOW" else ["OID-RECOVER-1"])
    assert outbox.list_active_submissions() == []


@pytest.mark.anyio
@pytest.mark.parametrize("purpose,virtual,accepted", [
    (OrderPurpose.ENTRY, True, False), (OrderPurpose.ADJUST, True, False),
    (OrderPurpose.EXIT, None, False), (OrderPurpose.EXIT, False, False),
    (OrderPurpose.EXIT, True, True),
])
async def test_live_deployment_only_allows_confirmed_virtual_covers_on_shadow_runner(
    monkeypatch, purpose, virtual, accepted
):
    monkeypatch.setenv("TRADE_MODE", "LIVE")
    mod = importlib.import_module(MODULE_PATH)
    _patch_router_basics(monkeypatch, mod)
    runner = _SuccessRunner(broker_order_id="virtual-id", status="OPEN")
    runner.runtime_mode = "SHADOW"
    store = StateStore()
    req = _request("mixed")
    req.purpose = purpose
    if purpose == OrderPurpose.EXIT:
        store.set_positions("A1", [
            Position(req.symbol, -65, 100, ProductType.INTRADAY, virtual=virtual),
        ])
    router = mod.OrderRouter(
        hub=_Hub(runner), capital_engine=None, risk_engine=None, profit_engine=None,
        state_store=store, submission_outbox=InMemoryOrderSubmissionOutbox(), interceptors=(),
    )
    _, response = await router.submit_order("tenant-1", "A1", "ema20-trend", req)
    assert runner.calls == int(accepted)
    assert response.status == ("OPEN" if accepted else "REJECTED")
    if purpose != OrderPurpose.EXIT:
        assert response.message == "mixed_execution_mode_entry_blocked"


@pytest.mark.anyio
async def test_transition_holds_entries_and_replay_but_allows_verified_cover(monkeypatch):
    monkeypatch.setenv("TRADE_MODE", "LIVE")
    mod = importlib.import_module(MODULE_PATH)
    _patch_router_basics(monkeypatch, mod)
    store = StateStore()
    runner = _SuccessRunner(broker_order_id="protective", status="OPEN")
    runner.runtime_mode = "LIVE"
    runner.mode_transition_reason = "open_or_unverified_position"
    outbox = InMemoryOrderSubmissionOutbox()
    router = mod.OrderRouter(
        hub=_Hub(runner), capital_engine=None, risk_engine=None, profit_engine=None,
        state_store=store, submission_outbox=outbox, interceptors=(),
    )
    entry = _request("held")
    entry.origin_execution_mode = "LIVE"
    _, response = await router.submit_order("tenant-1", "A1", "ema20-trend", entry)
    assert response.message == "mode_transition_pending"
    assert not outbox.has_active_submissions("A1")
    outbox.reserve_submission(
        tenant_id="tenant-1", broker_account_id="A1", strategy_id="ema20-trend",
        submission_key="held", hub_order_id="held", order_req=entry, contract_key=None,
        ownership_strategy_id=None, created_at=datetime.now(timezone.utc),
    )
    summary = await router.recover_submission_outbox()
    assert summary["deferred"] == 1 and runner.calls == 0
    store.set_positions("A1", [Position(entry.symbol, -65, 100, ProductType.INTRADAY)])
    cover = _request("protect")
    cover.purpose = OrderPurpose.EXIT
    _, response = await router.submit_order("tenant-1", "A1", "ema20-trend", cover)
    assert response.status == "OPEN" and runner.calls == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "origin,destination,should_replay",
    [
        ("LIVE", "LIVE", True),
        ("SHADOW", "SHADOW", True),
        ("SHADOW", "LIVE", False),
        ("SHADOW", "MIXED", False),
        ("LIVE", "SHADOW", False),
        (None, "LIVE", False),
        (None, "SHADOW", False),
        ("PAPER", "PAPER", True),
        (None, "PAPER", False),
    ],
)
async def test_router_recovery_replays_pending_outbox_submission(
    monkeypatch, origin, destination, should_replay
):
    monkeypatch.setenv("TRADE_MODE", "LIVE" if destination == "MIXED" else destination)
    mod = importlib.import_module(MODULE_PATH)
    _patch_router_basics(monkeypatch, mod)

    state_store = StateStore()
    outbox = InMemoryOrderSubmissionOutbox()
    lifecycle = OrderLifecycleService(
        state_store=state_store,
        pnl_engine=None,
        processed_store=InMemoryProcessedTradeStore(),
        submission_outbox=outbox,
    )
    runner = _SuccessRunner(broker_order_id="OID-PENDING-1", status="OPEN")
    runner.runtime_mode = "SHADOW" if destination == "MIXED" else destination
    router = mod.OrderRouter(
        hub=_Hub(runner),
        capital_engine=None,
        risk_engine=None,
        profit_engine=None,
        state_store=state_store,
        order_lifecycle=lifecycle,
        submission_outbox=outbox,
    )

    request = _request(idempotency_key="idem-pending-1")
    request.origin_execution_mode = origin
    request.require_position_evidence = True
    claimed, record = outbox.reserve_submission(
        tenant_id="tenant-1",
        broker_account_id="A1",
        strategy_id="ema20-trend",
        submission_key="idem-pending-1",
        hub_order_id="idem-pending-1",
        order_req=request,
        contract_key=None,
        ownership_strategy_id=None,
        created_at=datetime.now(timezone.utc),
    )
    assert claimed is True
    assert record.status == "PENDING"
    assert record.as_order_request().origin_execution_mode == origin
    assert record.as_order_request().require_position_evidence is True

    summary = await router.recover_submission_outbox()

    if not should_replay:
        assert summary["deferred"] == summary["unresolved_active"] == 1
        assert summary["replayed"] == summary["adopted"] == runner.calls == 0
        assert outbox.list_active_submissions()[0].status == "PENDING"
        return
    assert summary["replayed"] == 1
    assert runner.calls == 1
    active_records = outbox.list_active_submissions()
    assert len(active_records) == 1
    assert active_records[0].broker_order_id == "OID-PENDING-1"
    assert active_records[0].status == "ACKED"
