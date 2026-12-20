"""
PositionFlatRegistry — decoupled subscription registry for broker-flat notifications.

Strategies subscribe once at startup. When position_sync confirms a STRONG-evidence
flat for a scope label, it notifies all subscribers via notify(). This replaces the
fragile hub_runtime.routing_table path that silently becomes a no-op if the routing
table API changes.

Thread-safe; designed for write-once-at-startup / read-many-at-runtime access.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, List

logger = logging.getLogger(__name__)

# Callback type: (label: str, reason: str) -> None
FlatCallback = Callable[[str, str], None]


class PositionFlatRegistry:
    """Thread-safe registry of on_position_flat_by_sync callbacks.

    Usage:
        # At strategy init:
        position_flat_registry.subscribe(my_strategy)

        # From position_sync after STRONG-evidence flat:
        position_flat_registry.notify(label="NIFTY_ATM_CE_24300", reason="pos_sync_strong_flat")
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: List[Any] = []  # objects with on_position_flat_by_sync method

    def subscribe(self, strategy: Any) -> None:
        """Register a strategy to receive flat notifications.

        The strategy must expose on_position_flat_by_sync(*, label, reason).
        Duplicate registrations are silently ignored.
        """
        if not callable(getattr(strategy, "on_position_flat_by_sync", None)):
            logger.warning(
                "PositionFlatRegistry.subscribe: %r has no on_position_flat_by_sync method",
                strategy,
            )
            return
        with self._lock:
            if strategy not in self._subscribers:
                self._subscribers.append(strategy)
                logger.debug(
                    "PositionFlatRegistry: registered %r (total=%d)",
                    strategy, len(self._subscribers),
                )

    def unsubscribe(self, strategy: Any) -> None:
        """Deregister a strategy. Safe to call even if not registered."""
        with self._lock:
            try:
                self._subscribers.remove(strategy)
            except ValueError:
                pass

    def has_account_exposure(
        self, tenant_id: str, broker_account_id: str, *,
        verified_virtual: set[tuple[str, str, str]] | None = None,
    ) -> bool:
        """Do not resume entries while a strategy or its risk manager still sees exposure."""
        with self._lock:
            subscribers = list(self._subscribers)
        for strategy in subscribers:
            risk = getattr(strategy, "risk_manager", None)
            if (not getattr(risk, "tenant_id", None) or not getattr(risk, "broker_account_id", None)):
                if getattr(strategy, "_managed_positions", None):
                    return True
                continue
            if (getattr(risk, "tenant_id", None) != tenant_id
                    or getattr(risk, "broker_account_id", None) != broker_account_id):
                continue
            if getattr(risk, "open_positions", None) or getattr(strategy, "_exit_in_flight", False):
                return True
            for label, held in list(getattr(strategy, "_managed_positions", {}).items()):
                identity = (getattr(held, "entry_order_id", None), label, getattr(held, "broker_symbol", None))
                if (verified_virtual and getattr(held, "execution_mode", None) == "SHADOW"
                        and identity in verified_virtual):
                    continue
                return True
        return False

    def notify(
        self, label: str, reason: str, *, symbol: str | None = None,
        tenant_id: str | None = None, broker_account_id: str | None = None,
        virtual_order_id: str | None = None,
        source_risk: object | None = None,
    ) -> None:
        """Notify all subscribers that a scope label is authoritatively flat.

        Exceptions raised by individual callbacks are caught and logged so that
        one misbehaving strategy cannot block notification of the others.
        """
        with self._lock:
            subscribers = list(self._subscribers)

        for strategy in subscribers:
            if source_risk is not None and getattr(strategy, "risk_manager", None) is not source_risk:
                continue
            if symbol is not None:
                # A label can be reused across accounts or during an ATM roll.
                risk = getattr(strategy, "risk_manager", None)
                if (not tenant_id or not broker_account_id
                        or str(getattr(risk, "tenant_id", "")) != str(tenant_id)
                        or str(getattr(risk, "broker_account_id", "")) != str(broker_account_id)):
                    continue
                held = getattr(strategy, "_managed_positions", {}).get(label)
                if getattr(held, "broker_symbol", None) != symbol:
                    continue
                if virtual_order_id and (
                    getattr(held, "execution_mode", None) != "SHADOW"
                    or getattr(held, "entry_order_id", None) != virtual_order_id
                    or getattr(risk, "open_positions", {}).get(label)
                ):
                    continue
            fn = getattr(strategy, "on_position_flat_by_sync", None)
            if not callable(fn):
                continue
            try:
                fn(label=label, reason=reason)
            except Exception as exc:
                logger.warning(
                    "PositionFlatRegistry.notify: callback failed for %r label=%s: %s",
                    strategy, label, exc,
                )

    def clear(self) -> None:
        """Remove all subscribers. Used in tests."""
        with self._lock:
            self._subscribers.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._subscribers)


# Module-level singleton — imported by position_sync and strategies.
position_flat_registry = PositionFlatRegistry()

__all__ = ["PositionFlatRegistry", "position_flat_registry"]
