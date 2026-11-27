"""Tests verifying sweep uses control PnL when available, cash PnL as fallback."""
import pytest
from unittest.mock import AsyncMock, MagicMock

from app.config.settings import Settings
from app.core.identifiers import BrokerAccountId, TenantId
from app.hub.exit_engines import ProfitSweepEngine
from app.pnl.profit_lock import ProfitLockManager


@pytest.fixture
def mock_settings():
    settings = MagicMock(spec=Settings)
    settings.default_time_zone = "Asia/Kolkata"
    settings.profit_sweep_enabled = True
    settings.profit_sweep_strategy = "SIMPLE"
    settings.profit_simple_enabled = True
    settings.profit_daily_target = 5000.0
    settings.profit_daily_target_paper = None
    settings.profit_multiple_enabled = False
    settings.profit_multiple_target = None
    settings.profit_sweep_cooldown_minutes = 30
    settings.profit_max_sweeps_per_day = 1
    settings.profit_lock_enabled = False
    settings.profit_lock_giveback_pct = 0.1
    settings.profit_lock_exit_cooldown_seconds = 0.0
    settings.profit_lock_require_signal = False
    settings.profit_simple_target_mode = "absolute"
    settings.profit_simple_target_premium_pct = 0.5
    return settings


@pytest.fixture
def make_sweep_engine(mock_settings):
    def _factory(pnl_engine):
        from app.hub.sweep_state import SweepStateManager, SweepStateStore
        mock_sweep = MagicMock()
        mock_state_store = MagicMock()
        mock_state_store.get_positions = MagicMock(return_value=[MagicMock()])
        mock_state_store.get_strategy_signal_valid = MagicMock(return_value=None)
        mock_order_router = MagicMock()
        mock_order_router.submit_order = AsyncMock(
            return_value=("order_1", MagicMock(status="PENDING"))
        )
        fs = MagicMock(spec=SweepStateStore)
        fs.can_sweep_now = MagicMock(return_value=(True, None))
        fs.record_sweep = MagicMock()
        fs.get_sweep_state = MagicMock(
            return_value=MagicMock(sweep_count_today=0, last_sweep_time=None, last_reset_date="2026-01-15")
        )
        fs.get_minutes_since_last_sweep = MagicMock(return_value=None)
        mgr = SweepStateManager(state_store=fs)
        plm = ProfitLockManager(default_time_zone="Asia/Kolkata")
        engine = ProfitSweepEngine(
            settings=mock_settings,
            pnl_engine=pnl_engine,
            sweep_engine=mock_sweep,
            state_store=mock_state_store,
            order_router=mock_order_router,
            sweep_state_manager=mgr,
            profit_lock_manager=plm,
        )
        engine._is_excluded_exchange = MagicMock(return_value=False)
        engine._exit_all_positions = AsyncMock(return_value=1)
        return engine, fs
    return _factory


def make_runner(tenant_id="t1", account_id="A1"):
    runner = MagicMock()
    runner.is_running = True
    runner.tenant_id = TenantId(tenant_id)
    runner.broker_account_id = BrokerAccountId(account_id)
    runner.runtime_mode = "LIVE"
    return runner


@pytest.mark.asyncio
@pytest.mark.parametrize(("realized_pnl", "expected_sweep"), [(6000.0, True), (0.0, False), (None, False)])
async def test_daily_sweep_uses_realized_pnl(make_sweep_engine, realized_pnl, expected_sweep):
    pnl_engine = MagicMock()
    pnl_engine.get_current_total_pnl.return_value = 11765.0
    pnl_engine.get_current_realized_pnl.return_value = realized_pnl
    engine, store = make_sweep_engine(pnl_engine)

    await engine.maybe_sweep_simple([make_runner()])

    assert store.record_sweep.called is expected_sweep
    pnl_engine.get_current_total_pnl.assert_not_called()
