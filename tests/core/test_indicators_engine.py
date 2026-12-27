import importlib
import types
import pytest

MODULE_PATH = "app.core.indicators_engine"
CALLABLE_NAMES = ['Candle', 'TimeframeState', 'InstrumentState', '_compute_atr', '_compute_rsi_from_closes', '_ema_series', '_compute_macd_from_closes', '_compute_adx_dmi', 'MultiInstrumentIndicatorEngine']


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


def test_session_rollover_is_informational_but_stale_gap_still_warns(caplog):
    import logging
    from datetime import UTC, datetime

    engine = importlib.import_module(MODULE_PATH).MultiInstrumentIndicatorEngine()
    caplog.set_level(logging.INFO, logger="indicators_engine")
    for reason in ["session_rollover", "stale_gap"]:
        engine._log_reset_warning(label="IDX", timeframe_seconds=30, reason=reason,
                                  bar_duration_seconds=600, max_duration_seconds=60, event_ts=datetime.now(UTC))
    events = [record for record in caplog.records if "Resetting indicator state" in record.message]
    assert [r.levelno for r in events] == [logging.INFO, logging.WARNING]
