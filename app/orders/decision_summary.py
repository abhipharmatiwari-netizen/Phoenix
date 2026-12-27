"""Ephemeral, allow-listed evidence for the authenticated account console."""
from datetime import UTC, datetime
from threading import Lock

_REJECTIONS = frozenset({
    "startup_recovery_degraded", "mode_transition_pending", "mixed_execution_mode_entry_blocked",
    "execution_mode_conflict", "position_execution_mode_conflict", "max_lots_per_trade_exceeded",
    "max_open_lots_exceeded", "kill_switch_active", "daily_loss_limit", "daily_loss_limit_exceeded",
    "account_protection_unavailable", "account_loss_guard", "position_ownership_conflict",
    "missing_or_non_positive_price_fail_closed", "token_mismatch", "symbol_mismatch",
    "insufficient_margin", "missing_quote", "stale_quote", "future_quote", "no_matching_position",
    "invalid_quantity", "duplicate_order", "risk_limit_exceeded", "runner_unavailable",
})
_EXITS = frozenset({
    "SL", "TP", "EOD", "STOP_LOSS", "TAKE_PROFIT", "TRAILING_STOP", "SQUARE_OFF",
    "STRATEGY_SQUARE_OFF", "KILL_SWITCH_ACCOUNT_LOSS", "POSITION_GIVEBACK_BREACH",
    "PROFIT_LOCK", "PROFIT_GIVEBACK_BREACH", "KILL_SWITCH_EXIT", "TRAILING_SL",
})


class DecisionSummary:
    """Keep at most two events per account and mode. Never retain provider messages."""

    def __init__(self):
        self._lock = Lock()
        self._events = {}

    def record(self, tenant, account, mode, *, rejection=None, exit_reason=None):
        try:
            if mode not in {"SHADOW", "LIVE", "PAPER"}:
                return
            if rejection is not None:
                category = "rejection"
                code = str(rejection).strip().lower()
                if code not in _REJECTIONS:
                    code = "order_rejected"
            elif exit_reason is not None:
                category = "exit_request"
                code = str(exit_reason).strip().upper()
                if code not in _EXITS:
                    code = "OTHER_EXIT"
            else:
                return
            event = {"reason": code, "at": datetime.now(UTC).isoformat()}
            with self._lock:
                self._events.setdefault((tenant, account, mode), {})[category] = event
        except Exception:
            # Telemetry must never interrupt order submission or settlement.
            return

    def read(self, tenant, account, mode):
        with self._lock:
            return {key: dict(value) for key, value in self._events.get((tenant, account, mode), {}).items()}
