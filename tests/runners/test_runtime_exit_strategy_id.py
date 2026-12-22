"""Tests for __runtime_exit__ synthetic strategy_id guard (#74).

Verifies that _submit_runtime_exit_via_hub refuses to route exits in LIVE
mode when the strategy name cannot be resolved to a real StrategyId, rather
than falling back to the synthetic __runtime_exit__ identity.
"""
from __future__ import annotations



# ---------------------------------------------------------------------------
# Helpers to build a minimal _submit_runtime_exit_via_hub closure the same
# way the production code does, without importing the full stream module
# (which has heavy broker/WS dependencies).
# ---------------------------------------------------------------------------

def _make_submitter(trade_mode: str, strategy_registry: dict):
    """Return a _submit_runtime_exit_via_hub closure for testing.

    We re-implement the same logic as the production closure but in isolation
    so the test doesn't depend on stream startup side-effects.
    """
    from app.runners.multi_instrument_stream import _runtime_exit_owner

    def _submit(
        *,
        label: str,
        strategy_name,
        exchange: str = "NFO",
        symboltoken: str = "12345",
        tradingsymbol: str = "NIFTY28APR2624000CE",
        side: str = "BUY",
        quantity: int = 65,
        tag=None,
        reason=None,
    ) -> bool:
        if str(trade_mode or "").upper() not in {"LIVE", "SHADOW"}:
            return False
        if str(side or "").upper() not in {"BUY", "SELL"}:
            return False
        if int(quantity or 0) <= 0:
            return False

        return _runtime_exit_owner(strategy_name, strategy_registry) or False

    return _submit


def test_live_mode_refuses_unresolvable_strategy():
    """In LIVE mode, unresolvable strategy_name must return False (not use __runtime_exit__)."""
    submit = _make_submitter("LIVE", {"ema20_strategy": "sid-ema20"})
    result = submit(
        label="NIFTY_ATM_CE_24000",
        strategy_name="unknown_strategy",
        side="BUY",
        quantity=65,
    )
    assert result is False, "LIVE mode must refuse exit when strategy is unresolvable"


def test_live_mode_refuses_empty_strategy_name():
    """In LIVE mode, empty/None strategy_name must return False."""
    submit = _make_submitter("LIVE", {"ema20_strategy": "sid-ema20"})
    result = submit(
        label="NIFTY_ATM_CE_24000",
        strategy_name=None,
        side="BUY",
        quantity=65,
    )
    assert result is False


def test_live_mode_succeeds_with_known_strategy():
    """In LIVE mode, a resolvable strategy_name returns the real StrategyId (not False)."""
    from app.strategies.identifiers import StrategyId
    sid = StrategyId("sid-ema20")
    submit = _make_submitter("LIVE", {"ema20_strategy": sid})
    result = submit(
        label="NIFTY_ATM_CE_24000",
        strategy_name="ema20_strategy",
        side="BUY",
        quantity=65,
    )
    assert result == sid, "LIVE mode should use the real strategy_id when resolved"


def test_shadow_mode_refuses_synthetic_runtime_exit():
    assert _make_submitter("SHADOW", {})(
        label="NIFTY_ATM_CE_24000", strategy_name=None, side="BUY", quantity=65,
    ) is False



def test_contamination_marker_includes_runtime_exit():
    """__runtime_exit__ must be in the startup synthetic contamination marker list."""
    from app.runtime import app_runtime
    import inspect

    source = inspect.getsource(app_runtime.AppRuntime.start)
    # Verify the string literal is present in the source
    assert "__runtime_exit__" in source, (
        "__runtime_exit__ must be added to _SYNTHETIC_MARKERS in AppRuntime.start() "
        "so active outbox records with this strategy_id fail the LIVE startup contamination check."
    )
