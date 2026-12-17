from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.hub import runtime
from app.pnl.profit_lock import PostgresProfitLockBackend


def _settings():
    return SimpleNamespace(default_time_zone="Asia/Kolkata", profit_lock_enabled=True)


def _evaluate(manager, pnl):
    return manager.evaluate(
        tenant_id="tenant", broker_account_id="account", total_pnl=pnl,
        target=10000, giveback_pct=0.10, signal_valid=True,
        require_signal=True, exit_cooldown_seconds=30,
    )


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


def test_shadow_does_not_touch_live_profit_lock(monkeypatch):
    monkeypatch.setenv("TRADE_MODE", "SHADOW")
    factory = Mock(side_effect=AssertionError("LIVE storage accessed in SHADOW"))
    monkeypatch.setattr(runtime, "PostgresProfitLockBackend", factory)
    assert _evaluate(runtime._build_profit_lock_manager(_settings()), 10001).lock_active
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
