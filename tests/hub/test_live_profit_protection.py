from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.hub import runtime
from app.pnl.profit_lock import PostgresProfitLockBackend, ProfitLockManager, ProfitLockState


def _settings():
    return SimpleNamespace(default_time_zone="Asia/Kolkata", profit_lock_enabled=True)


def _evaluate(manager, pnl):
    return manager.evaluate(
        tenant_id="tenant", broker_account_id="account", total_pnl=pnl,
        target=10000, giveback_pct=0.10, signal_valid=True,
        require_signal=True, exit_cooldown_seconds=30,
    )


def test_legacy_oversized_peak_cannot_force_exit_or_silently_disappear(monkeypatch):
    from app.risk import profit_engine

    store = Mock()
    manager = ProfitLockManager(backend=store)
    saved = ProfitLockState("tenant", "account", manager._today(), True, 40000)
    store.load_state.return_value = saved
    assert manager.handoff_blocker("tenant", "account", target=10000) == "unverified_profit_lock_peak"
    decision = _evaluate(manager, 35000)
    assert decision.lock_active and not decision.exit_required and decision.lock_floor is None
    assert decision.exit_reason == "unverified_profit_lock_peak" and saved.peak_total_pnl == 40000
    settings = SimpleNamespace(
        enable_profit_checks=True, profit_enable_daily_target=True, profit_lock_enabled=True,
        profit_daily_target=10000, profit_block_new_orders_on_target=False,
    )
    monkeypatch.setattr(profit_engine, "get_settings", lambda: settings)
    pnl = Mock()
    pnl.get_current_realized_pnl.return_value = 35000
    result = profit_engine.ProfitEngine(pnl, profit_lock_manager=manager).check_order_allowed(
        tenant_id="tenant", broker_account_id="account", strategy_id="ema20",
    )
    assert not result.allowed and result.reason == "unverified_profit_lock_peak"
    store.save_state.assert_not_called()
    assert _evaluate(manager, 40000).lock_floor == 36000
    assert saved.peak_observed is True
    assert not _evaluate(manager, 36000).exit_required
    assert _evaluate(manager, 35999.99).exit_required


def test_live_profit_lock_recovers_same_day_peak(monkeypatch):
    monkeypatch.setenv("TRADE_MODE", "LIVE")
    monkeypatch.setattr(runtime, "get_sweep_state_dsn", lambda settings: "test")
    store = Mock()
    store.load_state.return_value = None
    factory = Mock(return_value=store)
    monkeypatch.setattr(runtime, "PostgresProfitLockBackend", factory)
    manager = runtime._build_profit_lock_manager(_settings())
    factory.assert_called_once_with(dsn="test")
    assert not _evaluate(manager, 9999).lock_active
    assert _evaluate(manager, 12000).lock_floor == 10800
    store.load_state.return_value = store.save_state.call_args.args[0]
    restarted = runtime._build_profit_lock_manager(_settings())
    decision = _evaluate(restarted, 10799)
    assert decision.exit_required and decision.exit_reason == "giveback_breach"
    assert decision.peak_total_pnl == 12000


def test_shadow_does_not_touch_live_profit_lock(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADE_MODE", "SHADOW")
    monkeypatch.setenv("SHADOW_STATE_DIR", str(tmp_path))
    factory = Mock(side_effect=AssertionError("LIVE storage accessed in SHADOW"))
    monkeypatch.setattr(runtime, "PostgresProfitLockBackend", factory)
    assert _evaluate(runtime._build_profit_lock_manager(_settings()), 12000).lock_active
    recovered = _evaluate(runtime._build_profit_lock_manager(_settings()), 10799)
    assert recovered.peak_total_pnl == 12000
    assert recovered.exit_required and recovered.exit_reason == "giveback_breach"
    factory.assert_not_called()


def test_live_profit_lock_does_not_fall_back_if_postgres_unavailable(monkeypatch):
    monkeypatch.setenv("TRADE_MODE", "LIVE")
    monkeypatch.setattr(runtime, "get_sweep_state_dsn", lambda settings: "test")
    monkeypatch.setattr(runtime, "PostgresProfitLockBackend", Mock(side_effect=ConnectionError))
    with pytest.raises(ConnectionError):
        runtime._build_profit_lock_manager(_settings())


def test_profit_lock_read_error_does_not_overwrite_existing_peak(monkeypatch):
    monkeypatch.setenv("TRADE_MODE", "LIVE")
    monkeypatch.setattr(runtime, "get_sweep_state_dsn", lambda settings: "test")
    conn = Mock()
    monkeypatch.setattr("app.data.postgres.connect_with_retry", lambda dsn: conn)
    manager = runtime._build_profit_lock_manager(_settings())
    conn.execute.reset_mock()
    conn.execute.side_effect = ConnectionError
    with pytest.raises(ConnectionError):
        _evaluate(manager, 0)
    assert conn.execute.call_count == 1
    assert conn.execute.call_args.args[0] == PostgresProfitLockBackend._SELECT
