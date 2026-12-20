"""Paired EMA20 bar replay, using only test account data and local order effects."""

import asyncio
from datetime import datetime, timezone
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.brokers.angel_client import AngelBrokerClient
from app.brokers.base import Balance, OrderResponse
from app.brokers.shadow_client import ShadowBrokerClient
from app.core.clock import SimulatedClock
from app.core.dashboard_bus import dashboard_bus
from app.data.state_store import StateStore
from app.hub.account_runner import AccountRunner
from app.hub.hub import Hub
from app.hub.routing_table import HubRoute, HubRoutingTable
from app.hub.runtime import HubRuntime
from app.orders.order_lifecycle import OrderLifecycleService
from app.orders.order_outbox import InMemoryOrderSubmissionOutbox
from app.orders.position_ownership import PositionOwnershipStore, derive_contract_key
from app.orders.router import OrderRouter
from app.orders.trade_processed_store import InMemoryProcessedTradeStore
from app.pnl.pnl_engine import PnLEngine
from app.risk.account_loss_guard import AccountLossGuard
from app.risk.capital_engine import CapitalEngine
from app.risk.kill_switch import KillSwitchManager
from app.risk.profit_engine import ProfitEngine
from app.risk.risk_engine import RiskEngine
from app.strategies.ema20_strategy import Ema20Strategy, IST
from app.tenants.models import BrokerAccountModel
from tests.integration.parity_trace import Trace, assert_parity, paise

LABEL = "BANKNIFTY_ATM_CE_63500"
SYMBOL = "BANKNIFTY29DEC2663500CE"
META = {LABEL: dict(label=LABEL, symbol=SYMBOL, token="123", exchange="NFO", lot_size=30)}
BAR = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)


def replay(mode, patch, directory, *, exit_fill=90.0, slippage_ticks=0, available=200000,
           reject=False, trace=None, boundary=None):
    from app.risk import capital_engine

    for name, value in {
        "TRADE_MODE": mode, "SHADOW_STATE_DIR": str(directory), "STRATEGY_BRIDGE_MODE": "per_call_loop",
        "SHADOW_SLIPPAGE_BPS": "0", "SHADOW_FILL_LATENCY_MS": "0", "SHADOW_PARTIAL_FILL_PROB": "0",
        "SHADOW_SLIPPAGE_ABS": "0", "SHADOW_SLIPPAGE_MIN_TICKS": str(slippage_ticks),
        "SHADOW_TICK_SIZE": "0.05", "SHADOW_FEE_PER_ORDER": "0", "SHADOW_FEE_PER_UNIT": "0",
        "BANKNIFTY_EMA20_REQUIRE_RSI_FALLING": "0", "BANKNIFTY_EMA20_LOTS": "1",
        "ORDER_CSV_ENABLED": "0", "TRADE_CSV_ENABLED": "0", "GLOBAL_KILL": "0",
        "HUB_ROUTING_REFRESH_MIN_SECONDS": "3600",
        "CAPITAL_MARGIN_CHECK_MODE": "enforce",
    }.items():
        patch.setenv(name, value)
    settings = SimpleNamespace(
        default_time_zone="Asia/Kolkata", order_router_enforce_idempotency=True,
        order_router_enforce_global_kill_switch=True, position_ownership_enabled=True,
        enable_risk_checks=True, risk_enable_daily_loss=True, risk_max_daily_loss=5000,
        risk_include_unrealized_in_daily_loss=True, enable_capital_checks=True,
        capital_auto_resize_enabled=True, capital_fail_closed_on_missing_state=True,
        capital_fail_closed_on_missing_notional_price=True, capital_margin_short_option_per_lot=80000,
        enable_profit_checks=True, profit_enable_daily_target=True, profit_daily_target=5000,
        profit_block_new_orders_on_target=True, profit_lock_enabled=False,
    )
    for module in ("app.orders.router", "app.risk.risk_engine", "app.risk.profit_engine",
                   "app.risk.capital_engine", "app.pnl.pnl_engine"):
        patch.setattr(module + ".get_settings", lambda: settings)
    patch.setattr(capital_engine, "_load_env_limits", lambda: {})
    patch.setattr("app.orders.router._strategy_risk_limits",
                  lambda: {"default": {"max_lots_per_trade": 1, "max_open_lots": 1}})
    ledger = []
    patch.setattr("app.data.trade_store_postgres.insert_trade_postgres", lambda row: ledger.append(row))
    reporting = Mock()
    for path in ("app.orders.router.insert_trade_record", "app.orders.router.insert_order_record",
                 "app.orders.order_lifecycle.insert_trade_record", "app.pnl.pnl_engine.insert_daily_pnl_snapshot"):
        patch.setattr(path, reporting)
    patch.setattr(Ema20Strategy, "_write_exit_attribution_jsonl", lambda *args: None)
    # Keep the production bridge, gates and lifecycle. Replace the runtime
    # registry and transports so this test has no account access.
    account = BrokerAccountModel(broker_account_id="test", tenant_id="tenant", broker_type="angel",
                                 display_name="test", client_code="test", secret_ref="test")
    clock = SimulatedClock(BAR)
    state = StateStore()
    state.set_balance("test", Balance(available=available, utilized=0, total=available))
    pnl = PnLEngine(clock=clock)
    pnl.ensure_account_snapshot(tenant_id="tenant", broker_account_id="test")
    outbox = InMemoryOrderSubmissionOutbox()
    ownership = PositionOwnershipStore()
    lifecycle = OrderLifecycleService(
        state_store=state, pnl_engine=pnl, clock=clock, position_ownership_store=ownership,
        processed_store=InMemoryProcessedTradeStore(), submission_outbox=outbox,
    )
    route = HubRoute(tenant_id="tenant", broker_account_id="test")
    kill_switch = KillSwitchManager(audit_fn=Mock())
    scope_check = Mock(wraps=kill_switch.is_tripped_for_scope_with_block_exits)
    patch.setattr(kill_switch, "is_tripped_for_scope_with_block_exits", scope_check)
    runtime = SimpleNamespace(
        state_store=state, order_lifecycle=lifecycle,
        get_legacy_kill_switch_snapshot=lambda: dict(legacy_active=False, legacy_reason=None, publisher_seen=True),
        kill_switch_manager=kill_switch,
        routing_table=HubRoutingTable(_last_refresh_mono=time.monotonic()),
    )
    runtime.compute_kill_switch_divergence = lambda: HubRuntime.compute_kill_switch_divergence(runtime)
    patch.setattr("app.runtime.app_runtime.get_app_runtime", lambda: SimpleNamespace(ready=True))
    patch.setattr("app.hub.runtime.get_hub_runtime", lambda: runtime)
    patch.setattr("app.orders.strategy_bridge.get_hub_runtime", lambda: runtime)
    patch.setattr("app.orders.strategy_bridge.get_global_routing_table", lambda: runtime.routing_table)

    calls = []
    blocked_network = Mock(side_effect=AssertionError("unexpected network connection"))
    patch.setattr("socket.create_connection", blocked_network)
    async def fill(client, order):
        assert isinstance(client, ShadowBrokerClient if mode == "SHADOW" else AngelBrokerClient)
        calls.append(order)
        if reject:
            # Lose the quoted contract only after the capital and risk gates.
            dashboard_bus.set_instrument_meta({LABEL: dict(symbol="OTHER", token="999")})
            if mode == "LIVE":
                return OrderResponse("", "REJECTED", "fixture", execution_mode="LIVE", virtual=False,
                                     details={"reason": "ltp_unavailable"})
        if mode == "SHADOW":
            return await submit_virtual(client, order)
        price = 100.0 if len(calls) == 1 else exit_fill
        return OrderResponse(f"test-{len(calls)}", "FILLED", "test", filled_quantity=order.quantity,
                             average_price=price, execution_mode="LIVE", virtual=False)

    submit_virtual = ShadowBrokerClient.place_order
    patch.setattr(ShadowBrokerClient, "place_order", fill)
    patch.setattr(AngelBrokerClient, "place_order", fill)
    for method in ("login", "cancel_order", "get_positions", "get_orders", "get_balance"):
        patch.setattr(AngelBrokerClient, method, AsyncMock(side_effect=AssertionError("unexpected broker access")))
    client = ShadowBrokerClient(account) if mode == "SHADOW" else AngelBrokerClient(account, None)
    runner = AccountRunner(tenant_id="tenant", broker_account=account, broker_client=client, runtime_mode=mode,
                           state_store=state, pnl_engine=pnl, position_ownership_store=ownership)
    runner.bind_hub_execution()
    runner._running = True
    runtime.hub = Hub(position_ownership_store=ownership, pnl_engine=pnl)
    runtime.hub._state_store = state
    runtime.hub._account_runners["test"] = runner
    runtime.order_router = OrderRouter(
        hub=runtime.hub, capital_engine=CapitalEngine(), profit_engine=ProfitEngine(pnl),
        risk_engine=RiskEngine(pnl_engine=pnl, account_loss_guard_store=AccountLossGuard()),
        state_store=state, pnl_engine=pnl, order_lifecycle=lifecycle, submission_outbox=outbox,
        position_ownership_store=ownership, clock=clock,
    )
    strategy = Ema20Strategy(META, env_prefix="BANKNIFTY_", underlying_label="BANKNIFTY_FUT",
                             ce_label_prefix="BANKNIFTY_ATM_CE", first_entry_time="09:30", min_atr=1.0,
                             tp_pct=0.08)
    runtime.routing_table._routes_by_strategy[strategy._strategy_id] = [route]
    patch.setattr(strategy, "_now_ist", lambda: clock.now_local(IST))
    strategy.ce_label = LABEL
    candle = SimpleNamespace(start_ts=BAR, c=90.0)
    def signal():
        strategy.on_bar("BANKNIFTY_FUT", 300, candle, {"ema_20": 100.0, "atr": 2.0, "rsi": 50.0})

    try:
        dashboard_bus.set_instrument_meta(META)
        dashboard_bus.record_tick(LABEL, 100, datetime.now(timezone.utc))
        signal()
        if available < 80000:
            rejection = state.get_last_order_response("test")
            assert rejection and "MARGIN_SHORT_OPTION" in rejection.message
            assert not calls and not ledger and not outbox.list_active_submissions()
            assert not strategy.position and not state.get_positions("test")
            blocked_network.assert_not_called()
            trace.record(clock.now_utc(), "gate", signal="ENTRY", contract=SYMBOL,
                         status=rejection.status, reason="MARGIN_SHORT_OPTION")
            return
        if reject:
            rejection = state.get_last_order_response("test")
            assert rejection.status == "REJECTED" and rejection.details["reason"] == "ltp_unavailable"
            assert len(calls) == 1 and not ledger and not lifecycle.has_pending_account("test")
            assert not strategy.position and not state.get_positions("test")
            assert not outbox.list_active_submissions()
            key, _ = derive_contract_key(calls[0])
            assert not ownership.get_owner(tenant_id="tenant", broker_account_id="test", contract_key=key)
            blocked_network.assert_not_called()
            trace.record(clock.now_utc(), "rejection", signal=calls[0].purpose.value, contract=calls[0].symbol,
                         quantity=calls[0].quantity, status=rejection.status, reason=rejection.details["reason"])
            return
        assert strategy.position is not None and len(calls) == 1
        entry = strategy.position
        assert entry.fill_price_confirmed and entry.entry_price == ledger[0]["price"]
        assert entry.tp_price == entry.entry_price * (1 - 0.08)
        assert entry.sl_price == entry.entry_price * (1 + 0.30)
        key, _ = derive_contract_key(calls[0])
        owner = ownership.get_owner(tenant_id="tenant", broker_account_id="test", contract_key=key)
        assert owner == strategy._strategy_id
        if trace is not None:
            trace.record(clock.now_utc(), "entry", order_id=ledger[0]["trade_id"],
                         signal=calls[0].purpose.value, contract=calls[0].symbol, side=calls[0].side.value,
                         quantity=calls[0].quantity, price_paise=paise(entry.entry_price), owner=owner)
        assert pnl.get_current_realized_pnl("tenant", "test") == 0
        assert state.get_positions("test")[0].quantity == -30
        signal()
        assert len(calls) == 1
        state.update_positions_status("test", status="OK", last_ok_ts=datetime.now(timezone.utc).isoformat(),
                                      last_count=1, error_reason=None, blocked_ts=None, retry_after_seconds=None)
        mark = 90
        if boundary:
            mark = entry.sl_price if boundary == "SL" else entry.tp_price
            just_inside = mark - 0.01 if boundary == "SL" else mark + 0.01
            dashboard_bus.record_tick(LABEL, just_inside, datetime.now(timezone.utc))
            strategy.on_tick(LABEL, just_inside)
            assert len(calls) == 1 and strategy.position is not None
        dashboard_bus.record_tick(LABEL, mark, datetime.now(timezone.utc))
        strategy.on_tick(LABEL, mark)
        assert len(calls) == 2
        expected_reason = boundary or "TP"
        assert (calls[1].exit_reason, calls[1].tag) == (expected_reason, "EMA20_EXIT_" + expected_reason)
        assert calls[1].idempotency_key
        _, retry = asyncio.run(runtime.order_router.submit_order("tenant", "test", strategy._strategy_id, calls[1]))
        assert retry.status == "REJECTED" and retry.message == "exit_order_missing_position_evidence"
        assert len(calls) == 2
        assert len(ledger) == 2 and not outbox.list_active_submissions()
        assert all(row["execution_mode"] == mode and row["virtual"] is (mode == "SHADOW") for row in ledger)
        assert all(req.origin_execution_mode == mode for req in calls)
        assert not any(pos.quantity for pos in state.get_positions("test"))
        assert scope_check.call_count >= 2 and not runtime.compute_kill_switch_divergence()["divergent"]
        if mode == "SHADOW":
            reporting.assert_not_called()
        blocked_network.assert_not_called()
        for method in ("login", "cancel_order", "get_positions", "get_orders", "get_balance"):
            getattr(AngelBrokerClient, method).assert_not_awaited()
        prices = [round(row["price"], 2) for row in ledger]
        realized = round(pnl.get_current_realized_pnl("tenant", "test"), 2)
        assert round(sum(row["realized_pnl"] for row in ledger), 2) == realized
        assert round((prices[0] - prices[1]) * 30, 2) == realized
        if trace is not None:
            trace.record(clock.now_utc(), "exit", order_id=ledger[1]["trade_id"],
                         signal=calls[1].purpose.value, contract=calls[1].symbol, side=calls[1].side.value,
                         quantity=calls[1].quantity, price_paise=paise(prices[1]),
                         realized_paise=paise(realized), exit_reason=calls[1].exit_reason)
        return ([(req.symbol, req.side.value, req.purpose.value, req.quantity) for req in calls],
                prices, realized)
    finally:
        runner._release_positions_key()


def test_matched_ema20_round_trip_and_changed_exit_fill(monkeypatch, tmp_path):
    import pytest
    results = []
    traces = []
    # Replace the singleton contents so every run gets independent market data.
    from app.core.dashboard_bus import DashboardBus
    scenarios = [("SHADOW", 90, 0), ("LIVE", 90, 0), ("LIVE", 90.25, 0), ("SHADOW", 90, 1)]
    for index, (mode, price, ticks) in enumerate(scenarios):
        with monkeypatch.context() as patch:
            patch.setattr(dashboard_bus, "__dict__", DashboardBus().__dict__)
            traces.append(Trace(BAR))
            results.append(replay(mode, patch, tmp_path / str(index), exit_fill=price,
                                  slippage_ticks=ticks, trace=traces[-1]))
    assert_parity(traces[0], traces[1])
    with pytest.raises(AssertionError, match=r"event 2 .*price_paise SHADOW=9000 LIVE=9025"):
        assert_parity(traces[0], traces[2])
    with pytest.raises(AssertionError, match=r"event 1 .*price_paise SHADOW=9995 LIVE=10000"):
        assert_parity(traces[3], traces[1])
    assert results[0] == results[1]
    assert results[0][0] == results[2][0] == results[3][0] == [
        (SYMBOL, "SELL", "ENTRY", 30), (SYMBOL, "BUY", "EXIT", 30),
    ]
    assert results[0][1:] == ([100, 90], 300.0)
    assert results[2][1:] == ([100, 90.25], 292.50)
    assert results[3][1:] == ([99.95, 90.05], 297.0)


def test_exact_ema20_stop_and_target_boundaries(monkeypatch, tmp_path):
    from app.core.dashboard_bus import DashboardBus

    for reason, price, realized in [("SL", 130, -900), ("TP", 92, 240)]:
        traces = []
        for mode in ("SHADOW", "LIVE"):
            with monkeypatch.context() as patch:
                patch.setattr(dashboard_bus, "__dict__", DashboardBus().__dict__)
                traces.append(Trace(BAR))
                result = replay(mode, patch, tmp_path / reason / mode, exit_fill=price,
                                trace=traces[-1], boundary=reason)
                assert result[0][-1] == (SYMBOL, "BUY", "EXIT", 30)
                assert result[1:] == ([100, price], realized)
        assert_parity(*traces)


def test_paired_insufficient_margin_prevents_submission(monkeypatch, tmp_path):
    from app.core.dashboard_bus import DashboardBus
    traces = []
    for mode in ("SHADOW", "LIVE"):
        with monkeypatch.context() as patch:
            patch.setattr(dashboard_bus, "__dict__", DashboardBus().__dict__)
            traces.append(Trace(BAR))
            replay(mode, patch, tmp_path / mode, available=79999.99, trace=traces[-1])
    assert_parity(*traces)


def test_paired_rejection_after_approval_releases_ownership(monkeypatch, tmp_path):
    from app.core.dashboard_bus import DashboardBus
    traces = []
    for mode in ("SHADOW", "LIVE"):
        with monkeypatch.context() as patch:
            patch.setattr(dashboard_bus, "__dict__", DashboardBus().__dict__)
            traces.append(Trace(BAR))
            replay(mode, patch, tmp_path / mode, reject=True, trace=traces[-1])
    assert_parity(*traces)
