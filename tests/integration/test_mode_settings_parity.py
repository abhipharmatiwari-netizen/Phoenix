"""Exercise the effective settings at each consumer with synthetic inputs only."""

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.brokers.base import (
    Balance, OrderPurpose, OrderRequest, OrderSide, OrderType, Position, ProductType, TimeInForce,
)
from app.config import runtime_config
from app.config.boot_config import StrategyValueResolver
from app.config.settings import Settings
from app.orders import router
from app.orders.interceptors import CapitalResizeInterceptor, OrderInterceptionContext
from app.risk import capital_engine, risk_engine
from app.risk.account_loss_guard import AccountLossGuard
from app.runners.multi_instrument_stream import _stream_loss_limits
from app.strategies.ema20_strategy import Ema20Strategy


@pytest.fixture(params=["SHADOW", "LIVE"])
def mode(request, monkeypatch):
    monkeypatch.setenv("TRADE_MODE", request.param)
    for name in ("CAPITAL_MARGIN_CHECK_MODE", "LIVE_RUNTIME_OVERRIDE_BREAK_GLASS",
                 "LIVE_RUNTIME_OVERRIDE_BREAK_GLASS_APPROVED_BY", "LIVE_RUNTIME_OVERRIDE_BREAK_GLASS_UNTIL"):
        monkeypatch.delenv(name, raising=False)
    # The capital engine caches parsed account limits for the process.
    # Each replay must start clean and leave no synthetic limits behind.
    capital_engine._load_env_limits.cache_clear()
    yield request.param
    capital_engine._load_env_limits.cache_clear()


@pytest.fixture
def settings(monkeypatch, mode):
    base = Settings.model_construct(
        enable_capital_checks=True, capital_auto_resize_enabled=False,
        capital_margin_short_option_per_lot=80000.0,
        enable_risk_checks=True, risk_enable_daily_loss=True, risk_max_daily_loss=5000.0,
        risk_include_unrealized_in_daily_loss=True,
    )
    monkeypatch.setattr(capital_engine, "get_settings", lambda: base)
    monkeypatch.setattr(risk_engine, "get_settings", lambda: base)
    monkeypatch.setattr(runtime_config, "emit_audit_event", Mock())
    return base


def overrides(monkeypatch, **sources):
    provider = runtime_config._provider
    snapshot = provider._merge_sources(sources)
    monkeypatch.setattr(provider, "_get_snapshot", lambda _: snapshot)


def short_entry():
    return OrderRequest(
        symbol="BANKNIFTY29DEC2663500CE", quantity=60, side=OrderSide.SELL,
        order_type=OrderType.MARKET, product_type=ProductType.INTRADAY,
        time_in_force=TimeInForce.DAY, purpose=OrderPurpose.ENTRY,
    )


def test_ema20_lots_and_stream_and_router_limits(mode, monkeypatch):
    risk = {
        "max_daily_loss": 10000, "max_intraday_drawdown": 3000,
        "risk_limits": {"default": {"max_lots_per_trade": 1, "max_open_lots": 3},
                        "per_underlying": {"BANKNIFTY": {"max_lots_per_trade": 2}}},
    }
    monkeypatch.setattr(router, "load_strategy_env_from_yaml", lambda: {"risk": risk})
    router._strategy_risk_limits.cache_clear()
    try:
        assert router._limits_for_underlying("banknifty") == {"max_lots_per_trade": 2, "max_open_lots": 3}
        assert router._limits_for_underlying("NIFTY") == {"max_lots_per_trade": 1, "max_open_lots": 3}
    finally:
        router._strategy_risk_limits.cache_clear()
    assert _stream_loss_limits(risk, {}) == (0, 10000, 3000)
    env = {"TRADE_MODE": mode, "RISK_DAY_LOSS_LIMIT": "9000",
           "RISK_MAX_DAILY_LOSS": "5000", "RISK_MAX_INTRADAY_DRAWDOWN": "2500"}
    assert _stream_loss_limits(risk, env) == (9000, 5000, 2500)
    for values, expected in [({}, 1), ({"BANKNIFTY_EMA20_LOTS": "2", "EMA20_LOTS": "3"}, 2)]:
        resolver = StrategyValueResolver(
            env_prefix="BANKNIFTY_", params={"banknifty_ema20_lots": 1}, env={**env, **values},
        )
        strategy = Ema20Strategy({}, env_prefix="BANKNIFTY_", underlying_label="BANKNIFTY",
                                 config_resolver=resolver)
        assert strategy._resolve_qty({}) == expected


@pytest.mark.parametrize("policy", [None, "off", "enforce", "shadow"])
def test_capital_limits_margin_and_account_sizing(settings, monkeypatch, policy):
    if policy is not None:
        monkeypatch.setenv("CAPITAL_MARGIN_CHECK_MODE", policy)
    monkeypatch.setenv("CAPITAL_LIMITS_JSON", json.dumps({
        "default": {"max_notional_per_order": 500},
        "a": {"max_notional_per_order": 600},
        "t:a": {"max_notional_per_order": 9000, "max_gross_exposure": 12000},
    }))
    overrides(monkeypatch, settings={"capital_auto_resize_enabled": True},
              account_overrides={"t:a": {"capital_auto_resize_enabled": False}},
              strategy_overrides={"ema20": {"capital_auto_resize_enabled": True}})
    def resize(account, strategy):
        return runtime_config.get_runtime_settings(
            base_settings=settings, tenant_id="t", broker_account_id=account,
            strategy_id=strategy,
        ).capital_auto_resize_enabled
    assert (resize("b", "other"), resize("a", "other"), resize("a", "ema20")) == (True, False, True)
    engine = capital_engine.CapitalEngine()
    assert engine.get_config("t", "b").max_notional_per_order == 500
    assert engine.get_config("other", "a").max_notional_per_order == 600
    config = engine.get_config("t", "a")
    assert (config.max_notional_per_order, config.max_gross_exposure) == (9000, 12000)
    # At 200 per unit, only one complete lot fits the account's order cap.
    for strategy, quantity in [("other", 60), ("ema20", 30)]:
        ctx = OrderInterceptionContext(
            tenant_id="t", broker_account_id="a", strategy_id=strategy,
            correlation_id=None, request_id=None, order_req=short_entry(),
            settings=runtime_config.get_runtime_settings(
                base_settings=settings, tenant_id="t", broker_account_id="a", strategy_id=strategy,
            ),
            is_exit_order=False, lot_size=30, instrument_meta=None, reference_price=200,
            balance=None, positions=[], capital_engine=engine, risk_engine=None, profit_engine=None,
        )
        assert CapitalResizeInterceptor().evaluate(ctx) is None
        assert ctx.order_req.quantity == quantity

    def decision(available):
        return engine.evaluate_order(
            "t", "a", "ema20", Balance(available=available, utilized=0, total=available),
            [], short_entry(), reference_price=100, instrument_meta={"kind": "CE"}, lot_size=30,
        )
    at = decision(160000)
    below = decision(159999.99)
    assert at.allowed and at.required_capital == below.required_capital == 160000
    if policy == "shadow":
        assert below.mode == "SHADOW" and below.allowed and below.shadow_blocked
    else:
        assert below.mode == "ENFORCE" and not below.allowed
        assert below.reason_code == "MARGIN_SHORT_OPTION"


def test_deployed_capital_boundaries_and_incomplete_evidence(settings, monkeypatch):
    """One-lot admission using sanitized December settings and synthetic balances."""
    settings.capital_margin_short_option_per_lot = 200000
    settings.capital_fail_closed_on_missing_state = True
    settings.capital_fail_closed_on_missing_notional_price = True
    monkeypatch.setenv("CAPITAL_MARGIN_CHECK_MODE", "enforce")
    monkeypatch.setenv("CAPITAL_LIMITS_JSON", json.dumps({
        "t:a": {"max_notional_per_order": 500000, "max_gross_exposure": 1000000},
    }))
    overrides(monkeypatch, settings={})
    engine = capital_engine.CapitalEngine()
    order = replace(short_entry(), quantity=30)

    def check(available=200000, price=100, held=0, entry=order):
        positions = [] if held == 0 else [Position("OTHER", -1, held, ProductType.INTRADAY)]
        result = engine.evaluate_order(
            "t", "a", "ema20", Balance(available=available, utilized=0, total=500000),
            positions, entry, reference_price=price, instrument_meta={"kind": "CE"}, lot_size=30,
        )
        return result.allowed, result.reason_code

    assert check() == (True, "CAPITAL_OK")
    assert check(available=199999.99) == (False, "MARGIN_SHORT_OPTION")
    # Isolate the order value cap from lot rounding with an exact 1-unit probe.
    unit = replace(order, quantity=1)
    assert check(available=500000, price=500000, entry=unit) == (True, "CAPITAL_OK")
    assert check(available=500000, price=500000.01, entry=unit) == (False, "NOTIONAL")
    assert check(held=997000) == (True, "CAPITAL_OK")
    assert check(held=997000.01) == (False, "GROSS_EXPOSURE")
    engine.get_config("t", "a").max_notional_per_order = 3.0
    assert engine.suggest_order_quantity(tenant_id="t", broker_account_id="a", order=order,
                                         lot_size=30, reference_price=0.10)[0] == 30
    engine.get_config("t", "a").max_notional_per_order = 500000
    for invalid in (None, float("nan"), float("inf")):
        assert check(held=invalid) == (False, "MISSING_STATE")
        assert check(available=invalid) == (False, "MISSING_STATE")
        assert check(price=invalid) == (False, "MISSING_PRICE")


@pytest.mark.parametrize("approval", ["absent", "expired", "valid"])
def test_protected_risk_and_margin_overrides(mode, settings, monkeypatch, approval):
    overrides(monkeypatch,
              settings={"risk_max_daily_loss": 9000},
              account_overrides={"t:a": {"risk_max_daily_loss": 7000,
                                         "capital_margin_short_option_per_lot": 85000}},
              strategy_overrides={"ema20": {"risk_max_daily_loss": 6000}})
    if approval != "absent":
        monkeypatch.setenv("LIVE_RUNTIME_OVERRIDE_BREAK_GLASS", "true")
        monkeypatch.setenv("LIVE_RUNTIME_OVERRIDE_BREAK_GLASS_APPROVED_BY", "test-operator")
        monkeypatch.setenv("LIVE_RUNTIME_OVERRIDE_BREAK_GLASS_UNTIL",
                           "2000-01-01T00:00:00Z" if approval == "expired" else "2099-01-01T00:00:00Z")
    def resolve():
        return runtime_config.get_runtime_settings(
            base_settings=settings, tenant_id="t", broker_account_id="a", strategy_id="ema20",
        )
    if approval != "valid":
        with pytest.raises(ValueError, match=f"{mode} runtime overrides require break-glass approval"):
            resolve()
        action = "runtime_override_rejected"
    else:
        resolved = resolve()
        assert resolved.risk_max_daily_loss == 6000
        assert resolved.capital_margin_short_option_per_lot == 85000
        action = "runtime_override_break_glass_allowed"
    event = runtime_config.emit_audit_event.call_args.kwargs
    assert event["action"] == action and event["resource_id"] == mode.lower()
    assert event["after"] == {"risk_max_daily_loss": 6000, "capital_margin_short_option_per_lot": 85000}
    assert settings.risk_max_daily_loss == 5000
    if approval == "valid":
        pnl = Mock()
        engine = risk_engine.RiskEngine(pnl_engine=pnl, account_loss_guard_store=AccountLossGuard())
        engine.get_config("t", "a").max_daily_loss = 10000
        for loss, expected in [(5999.99, True), (6000, False)]:
            pnl.get_current_realized_pnl.return_value = pnl.get_current_total_pnl.return_value = -loss
            allowed, _ = engine.check_order_allowed("t", "a", "ema20", short_entry())
            assert allowed is expected
