"""
PnLEngine: in-memory PnL tracking for the multi-tenant hub.

Consumes TradeEvent objects and maintains per-(tenant, account, strategy)
PnLSnapshot objects.

Mark-to-Market Source (Architecture S12):
    Unrealized PnL uses the **Last Traded Price (LTP)** as the mark-to-market
    source.  When LTP is unavailable or stale, the system falls back to the
    last valid mark and logs a staleness warning.  Bid/ask midpoint is NOT
    used because Indian exchange data quality for bid/ask on illiquid options
    is unreliable.

Stale Quote Thresholds (Architecture S12):
    Quote freshness is configurable per instrument class via environment
    variables.  When a quote exceeds its class-specific threshold, PnL reads
    emit warnings and risk checks may block new entries.

    Environment variables:
        QUOTE_FRESHNESS_THRESHOLD_OPTIONS_SECONDS  (default: 120)
        QUOTE_FRESHNESS_THRESHOLD_FUTURES_SECONDS   (default: 60)
        QUOTE_FRESHNESS_THRESHOLD_EQUITY_SECONDS    (default: 300)
        PNL_FRESHNESS_THRESHOLD_SECONDS             (default: 300, global fallback)

Phase 1:
- Only realized PnL is updated from trades.
- Unrealized PnL and exposure can be updated via explicit calls if needed.
"""

from __future__ import annotations

from datetime import datetime, date, timezone
from threading import RLock
from typing import Optional, Any
import logging
import math
import os
from zoneinfo import ZoneInfo

from app.core.identifiers import BrokerAccountId, StrategyId, TenantId
from app.core.clock import IClock, SystemClock
from app.core.execution_mode import process_trade_mode
from app.core.quote_freshness import threshold_for_class
from app.config.settings import get_settings
from app.pnl.types import (
    OpenPositionBasis,
    PnLSnapshot,
    PnLSnapshotKey,
    TradeEvent,
    TradeOpenEvent,
    TradeCloseEvent,
)
from app.data.bq_persister import insert_daily_pnl_snapshot
from app.pnl.state_store import (
    InMemoryPnLStateStore,
    PnLStateStore,
    PostgresPnLStateStore,
)

logger = logging.getLogger(__name__)

ACCOUNT_BOOTSTRAP_STRATEGY_ID = StrategyId("__account_seed__")
_UNAVAILABLE_MARK_SOURCES = {
    "broker_sync_stale_mark",
    "broker_sync_mark_unavailable",
}


class PnLEngine:
    """In-memory PnL tracker using LTP mark-to-market.

    Mark-to-Market Source:
        All unrealized PnL calculations use Last Traded Price (LTP) as the
        mark source.  The ``update_unrealized_and_exposure`` method accepts
        externally computed unrealized PnL which MUST be derived from LTP.

    Stale Mark Handling:
        When a snapshot's ``freshness_updated_at`` exceeds the configured
        threshold, mark-dependent reads such as ``get_current_total_pnl()`` and
        freshness-checked accessors emit structured warnings. Trade-derived
        realized PnL reads remain available without mark-freshness warnings.
        RiskEngine consumers should treat stale marks as fail-closed (block
        new entries).

    Per-Instrument-Class Thresholds:
        Use ``get_freshness_threshold_for_class()`` to obtain the correct
        threshold for options, futures, or equity instruments.
    """

    # Initialize in-memory snapshot store.
    def __init__(
        self,
        state_store: Optional[PnLStateStore] = None,
        clock: Optional[IClock] = None,
    ) -> None:
        self._state_store: PnLStateStore = state_store or InMemoryPnLStateStore()
        self._clock: IClock = clock or SystemClock()
        self._fill_lock = RLock()
        tz_name = "UTC"
        try:
            tz_name = str(get_settings().default_time_zone or "UTC")
        except Exception:
            tz_name = "UTC"
        try:
            self._tz = ZoneInfo(tz_name)
        except Exception:
            self._tz = ZoneInfo("UTC")

    def _today(self, now: Optional[datetime] = None) -> date:
        now_dt = now or self._clock.now_utc()
        try:
            return now_dt.astimezone(self._tz).date()
        except Exception:
            return now_dt.date()

    def _reset_if_new_day(self, snap: PnLSnapshot, now: datetime) -> bool:
        today = self._today(now)
        if snap.session_date is None:
            snap.session_date = today
            snap.freshness_updated_at = now
            snap.freshness_source = "day_init"
            return True
        if snap.session_date != today:
            snap.cash_flow = 0.0
            snap.realized_pnl = 0.0
            snap.unrealized_pnl = 0.0
            snap.gross_exposure = 0.0
            snap.session_date = today
            snap.freshness_updated_at = now
            snap.freshness_source = "day_reset"
            # Reset control PnL fields on new trading day
            snap.control_realized_pnl = 0.0
            snap.control_open_pnl = 0.0
            snap.control_open_premium = 0.0
            snap.control_open_qty = 0
            return True
        return False

    # Get or create a snapshot for a tenant/account/strategy.
    def _get_snapshot(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: StrategyId,
    ) -> Optional[PnLSnapshot]:
        return self._state_store.get_snapshot(
            tenant_id=tenant_id,
            broker_account_id=broker_account_id,
            strategy_id=strategy_id,
        )

    def _get_or_create_snapshot(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: StrategyId,
        *,
        store: PnLStateStore | None = None,
    ) -> PnLSnapshot:
        snap = (store if store is not None else self._state_store).get_snapshot(
            tenant_id=tenant_id,
            broker_account_id=broker_account_id,
            strategy_id=strategy_id,
        )
        if snap is None:
            snap_key = PnLSnapshotKey(
                tenant_id=tenant_id,
                broker_account_id=broker_account_id,
                strategy_id=strategy_id,
            )
            snap = PnLSnapshot(key=snap_key)
        return snap

    # Ensure an account has at least one PnL snapshot row.
    def ensure_account_snapshot(
        self,
        *,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: Optional[StrategyId] = None,
    ) -> bool:
        """Ensure a bootstrap snapshot exists for the account.

        Returns True if a NEW snapshot was created (seeded), False if an
        existing snapshot was found and retained.  When the state store is
        Postgres-backed, an existing same-day snapshot carries its persisted
        realized_pnl forward — no data is lost on restart (§75).
        """
        seed_strategy_id = strategy_id or ACCOUNT_BOOTSTRAP_STRATEGY_ID
        now = self._clock.now_utc()
        existing = self._state_store.get_snapshot(
            tenant_id=tenant_id,
            broker_account_id=broker_account_id,
            strategy_id=seed_strategy_id,
        )
        if existing is not None:
            changed = self._reset_if_new_day(existing, now)
            # Backfill freshness for snapshots created before freshness was tracked
            if existing.freshness_updated_at is None:
                existing.freshness_updated_at = now
                existing.freshness_source = "bootstrap_backfill"
                changed = True
            if changed:
                self._state_store.upsert_snapshot(existing)
            return False

        snapshot = PnLSnapshot(
            key=PnLSnapshotKey(
                tenant_id=tenant_id,
                broker_account_id=broker_account_id,
                strategy_id=seed_strategy_id,
            ),
            realized_pnl=0.0,
            unrealized_pnl=0.0,
            gross_exposure=0.0,
            as_of=now,
            session_date=self._today(now),
            freshness_updated_at=now,
            freshness_source="bootstrap",
        )
        self._state_store.upsert_snapshot(snapshot)
        return True

    def flat_handoff_blocker(self, tenant_id: TenantId, broker_account_id: BrokerAccountId) -> str | None:
        """Inspect persisted marks and fill basis without revaluing or resetting them."""
        rows = self._state_store.list_account_snapshots(
            tenant_id=tenant_id, broker_account_id=broker_account_id,
        )
        today = self._today()
        account_seen = False
        for snap in rows:
            if (snap.key.tenant_id != tenant_id or snap.key.broker_account_id != broker_account_id
                    or snap.session_date != today or snap.freshness_source != "broker_sync_flat"):
                return "unverified_account_pnl"
            if not all(math.isfinite(value) for value in (snap.realized_pnl, snap.cash_flow)):
                return "invalid_account_pnl"
            if snap.unrealized_pnl != 0 or snap.gross_exposure != 0 or snap.open_positions:
                return "unsettled_account_pnl"
            if snap.key.strategy_id == ACCOUNT_BOOTSTRAP_STRATEGY_ID:
                account_seen = True
        return None if account_seen else "unverified_account_pnl"

    def get_session_realized_pnl(
        self,
        *,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
    ) -> float:
        """Return the total realized P&L for the current session."""
        return float(self.get_current_realized_pnl(tenant_id, broker_account_id) or 0.0)

    # Persist a snapshot to BigQuery for reporting.
    def _persist_snapshot(self, snap: PnLSnapshot) -> None:
        """
        Persist a PnL snapshot to BigQuery.
        This is called whenever a snapshot is modified to ensure real-time data.
        """
        # This legacy reporting sink has no execution-mode dimension.
        if process_trade_mode() == "SHADOW":
            return
        try:
            now = self._clock.now_utc()
            record: dict[str, Any] = {
                "date": (snap.as_of or now).date(),
                "timestamp": snap.as_of or now,
                "tenant_id": str(snap.key.tenant_id),
                "broker_account_id": str(snap.key.broker_account_id),
                "strategy_id": str(snap.key.strategy_id),
                "realized_pnl": snap.realized_pnl,
                "unrealized_pnl": snap.unrealized_pnl,
                "total_pnl": snap.realized_pnl + snap.unrealized_pnl,
                "gross_exposure": snap.gross_exposure,
            }
            insert_daily_pnl_snapshot(record)
        except Exception as exc:
            logger.error(
                "Failed to persist PnL snapshot for %s/%s/%s: %s",
                snap.key.tenant_id,
                snap.key.broker_account_id,
                snap.key.strategy_id,
                exc,
            )

    # Consume a trade event and update realized PnL.
    def on_trade(self, event: TradeEvent) -> float:
        """Book cash flow separately and realize P&L on matched closing units."""
        if not event.qty:
            return 0.0
        with self._fill_lock:
            snap, realized = self._book_trade(event, self._state_store)
        if snap is not None:
            self._persist_snapshot(snap)
        return realized

    # A booked fill owns its contract basis and realized P&L atomically.
    # Legacy adapters still expose the independent open/close hook interface.
    accounts_for_control_fills = True

    def _book_trade(self, event: TradeEvent, store: PnLStateStore) -> tuple[PnLSnapshot | None, float]:
        snap = self._find_manual_close_basis(event, store) if event.match_account_position else None
        snap = snap or self._get_or_create_snapshot(
            event.tenant_id, event.broker_account_id, event.strategy_id, store=store,
        )
        self._reset_if_new_day(snap, event.trade_time)
        if event.reduce_only:
            basis = snap.open_positions.get(event.position_key)
            if (basis is None or basis.qty * event.qty >= 0
                    or abs(event.qty) > abs(basis.qty)
                    or not math.isfinite(basis.average_price) or basis.average_price <= 0):
                logger.warning("PnL exit has no matching opening basis; reconciliation required")
                return None, 0.0
        snap.cash_flow -= event.qty * event.price + event.fees
        realized_before = snap.realized_pnl
        self._apply_fill_to_basis(snap, event)
        realized = snap.realized_pnl - realized_before
        snap.as_of = event.trade_time
        snap.freshness_updated_at = event.trade_time
        snap.freshness_source = "trade"
        store.upsert_snapshot(snap)
        return snap, realized

    @property
    def uses_postgres(self) -> bool:
        return isinstance(self._state_store, PostgresPnLStateStore)

    def book_postgres_fill(self, event: TradeEvent, *, dsn: str, claim, write_ledger) -> bool:
        """Commit a durable claim, its basis change and its ledger row together."""
        from app.data.postgres import connect_with_retry

        if not isinstance(self._state_store, PostgresPnLStateStore) or not event.qty:
            raise ValueError("Expected PostgreSQL and a nonzero fill")
        with self._fill_lock, connect_with_retry(dsn, autocommit=False) as conn:
            store = self._state_store.for_fill(conn, dsn=dsn)
            # Different order IDs may still update the same account basis.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                         (str(event.tenant_id), str(event.broker_account_id)))
            if not claim(conn):
                return False
            snap, realized = self._book_trade(event, store)
            if snap is None:
                raise ValueError("Unmatched closing fill needs reconciliation")
            write_ledger(conn, realized)
        # Publish only after the transaction has committed.
        self._persist_snapshot(snap)
        return True

    def _find_manual_close_basis(self, event: TradeEvent, store: PnLStateStore) -> PnLSnapshot | None:
        snapshots = store.list_account_snapshots(
            tenant_id=event.tenant_id, broker_account_id=event.broker_account_id
        )
        matches = [snap for snap in snapshots if event.position_key in snap.open_positions]
        if len(matches) != 1:
            return None
        position = matches[0].open_positions[event.position_key]
        if position.qty * event.qty < 0 and abs(event.qty) <= abs(position.qty):
            return matches[0]
        return None

    @staticmethod
    def _apply_fill_to_basis(snap: PnLSnapshot, event: TradeEvent) -> None:
        key = event.position_key
        position = snap.open_positions.get(key)
        # Buy fees add to unit cost and sell fees reduce unit proceeds. This
        # allocates both opening and closing fees to the units actually closed.
        price = event.price + event.fees / event.qty
        if position is None:
            snap.open_positions[key] = OpenPositionBasis(event.qty, price)
            return

        net_qty = position.qty + event.qty
        if position.qty * event.qty > 0:
            basis = (position.qty * position.average_price + event.qty * price) / net_qty
            snap.open_positions[key] = OpenPositionBasis(net_qty, basis)
            return

        closed_qty = min(abs(position.qty), abs(event.qty))
        unit_pnl = (price - position.average_price) if position.qty > 0 else (
            position.average_price - price
        )
        snap.realized_pnl += unit_pnl * closed_qty
        if net_qty == 0:
            del snap.open_positions[key]
        else:
            basis = position.average_price if net_qty * position.qty > 0 else price
            snap.open_positions[key] = OpenPositionBasis(net_qty, basis)

    def get_display_realized_pnl(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: StrategyId,
    ) -> Optional[float]:
        return self.get_current_realized_pnl(tenant_id, broker_account_id, strategy_id)

    # Update unrealized PnL and exposure for a snapshot.
    def update_unrealized_and_exposure(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: StrategyId,
        unrealized_pnl: float,
        gross_exposure: float,
        as_of: Optional[datetime] = None,
    ) -> None:
        snap = self._get_or_create_snapshot(
            tenant_id,
            broker_account_id,
            strategy_id,
        )
        self._reset_if_new_day(snap, as_of or self._clock.now_utc())
        now = as_of or self._clock.now_utc()
        snap.unrealized_pnl = unrealized_pnl
        snap.gross_exposure = gross_exposure
        snap.as_of = now
        snap.freshness_updated_at = now
        snap.freshness_source = "mark_update"
        self._state_store.upsert_mark_snapshot(snap)
        
        # Persist to BigQuery in real-time
        self._persist_snapshot(snap)

    def sync_account_mark_to_market(
        self,
        *,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        account_unrealized_pnl: float,
        account_gross_exposure: float,
        per_strategy_marks: Optional[dict[StrategyId, tuple[float, float]]] = None,
        as_of: Optional[datetime] = None,
        source: str = "broker_sync",
    ) -> None:
        """
        Refresh mark-to-market snapshots for an account from a broker positions sync.

        The account bootstrap snapshot always carries the aggregate broker view.
        Any existing strategy snapshots for the account are refreshed as well;
        strategies without current owned positions are zeroed so total-PnL reads
        do not keep warning off stale day-reset timestamps.
        """
        now = as_of or self._clock.now_utc()
        strategy_marks = {
            StrategyId(str(strategy_id)): (
                float(values[0] or 0.0),
                float(values[1] or 0.0),
            )
            for strategy_id, values in (per_strategy_marks or {}).items()
            if str(strategy_id or "").strip()
        }

        existing = {
            snap.key.strategy_id: snap
            for snap in self._state_store.list_account_snapshots(
                tenant_id=tenant_id,
                broker_account_id=broker_account_id,
            )
        }

        target_strategy_ids: set[StrategyId] = set(existing.keys())
        target_strategy_ids.update(strategy_marks.keys())
        target_strategy_ids.add(ACCOUNT_BOOTSTRAP_STRATEGY_ID)

        for strategy_id in target_strategy_ids:
            snap = existing.get(strategy_id)
            if snap is None:
                snap = self._get_or_create_snapshot(
                    tenant_id=tenant_id,
                    broker_account_id=broker_account_id,
                    strategy_id=strategy_id,
                )
            self._reset_if_new_day(snap, now)

            if strategy_id == ACCOUNT_BOOTSTRAP_STRATEGY_ID:
                unrealized_pnl = float(account_unrealized_pnl or 0.0)
                gross_exposure = float(account_gross_exposure or 0.0)
            else:
                unrealized_pnl, gross_exposure = strategy_marks.get(
                    strategy_id,
                    (0.0, 0.0),
                )

            snap.unrealized_pnl = unrealized_pnl
            snap.gross_exposure = gross_exposure
            snap.as_of = now
            snap.freshness_updated_at = now
            snap.freshness_source = str(source or "broker_sync")
            self._state_store.upsert_mark_snapshot(snap)

            # Persist synced mark snapshots using the same contract as other PnL mutations.
            self._persist_snapshot(snap)

    # Return a snapshot for a specific tenant/account/strategy.
    def get_snapshot(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: StrategyId,
    ) -> Optional[PnLSnapshot]:
        with self._fill_lock:
            snap = self._state_store.get_snapshot(
                tenant_id=tenant_id,
                broker_account_id=broker_account_id,
                strategy_id=strategy_id,
            )
            if snap is not None:
                if self._reset_if_new_day(snap, self._clock.now_utc()):
                    self._state_store.upsert_snapshot(snap)
            return snap

    # Return strategy_ids that have snapshots for this account (excludes bootstrap seed).
    def list_account_strategies(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
    ) -> list[StrategyId]:
        snaps = self._state_store.list_account_snapshots(
            tenant_id=tenant_id,
            broker_account_id=broker_account_id,
        )
        seen: list[StrategyId] = []
        seen_set: set[StrategyId] = set()
        for snap in snaps:
            sid = snap.key.strategy_id
            if sid == ACCOUNT_BOOTSTRAP_STRATEGY_ID:
                continue
            if sid in seen_set:
                continue
            seen_set.add(sid)
            seen.append(sid)
        return seen

    def get_display_realized_pnl_account(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
    ) -> float:
        return self.get_session_realized_pnl(
            tenant_id=tenant_id,
            broker_account_id=broker_account_id,
        )

    def _list_scoped_snapshots(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: Optional[StrategyId] = None,
    ) -> list[PnLSnapshot]:
        if strategy_id is not None:
            snap = self.get_snapshot(tenant_id, broker_account_id, strategy_id)
            return [snap] if snap is not None else []
        with self._fill_lock:
            snaps = self._state_store.list_account_snapshots(
                tenant_id=tenant_id,
                broker_account_id=broker_account_id,
            )
            now = self._clock.now_utc()
            for snap in snaps:
                if self._reset_if_new_day(snap, now):
                    self._state_store.upsert_snapshot(snap)
            return snaps

    def _warn_if_mark_snapshot_stale(
        self,
        *,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        snap: PnLSnapshot,
        now: datetime,
        read_kind: str,
    ) -> None:
        threshold = self._default_freshness_threshold_seconds()
        if snap.freshness_updated_at is not None:
            age = (now - snap.freshness_updated_at).total_seconds()
            if age > threshold:
                logger.warning(
                    "PnL snapshot stale during %s read (%.1fs > %.1fs) "
                    "for %s/%s/%s source=%s",
                    read_kind,
                    age,
                    threshold,
                    tenant_id,
                    broker_account_id,
                    snap.key.strategy_id,
                    snap.freshness_source or "unknown",
                )
            return
        if snap.as_of is not None:
            logger.warning(
                "PnL snapshot has no freshness timestamp during %s read "
                "for %s/%s/%s",
                read_kind,
                tenant_id,
                broker_account_id,
                snap.key.strategy_id,
            )

    @staticmethod
    def _mark_snapshot_unavailable(snap: PnLSnapshot) -> bool:
        return (
            str(snap.freshness_source or "").strip().lower()
            in _UNAVAILABLE_MARK_SOURCES
        )

    def _warn_if_mark_snapshot_unavailable(
        self,
        *,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        snap: PnLSnapshot,
        read_kind: str,
    ) -> None:
        logger.warning(
            "PnL snapshot unavailable during %s read for %s/%s/%s source=%s",
            read_kind,
            tenant_id,
            broker_account_id,
            snap.key.strategy_id,
            snap.freshness_source or "unknown",
        )

    # Return current realized PnL for a strategy or account.
    def get_current_realized_pnl(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: Optional[StrategyId] = None,
    ) -> Optional[float]:
        snaps = self._list_scoped_snapshots(
            tenant_id=tenant_id,
            broker_account_id=broker_account_id,
            strategy_id=strategy_id,
        )
        if not snaps:
            return None
        return float(sum(s.realized_pnl or 0.0 for s in snaps))

    # Return current total PnL (realized + unrealized).
    def get_current_total_pnl(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: Optional[StrategyId] = None,
    ) -> Optional[float]:
        now = self._clock.now_utc()
        snaps = self._list_scoped_snapshots(
            tenant_id=tenant_id,
            broker_account_id=broker_account_id,
            strategy_id=strategy_id,
        )
        if not snaps:
            return None
        if strategy_id is None:
            account_seed = next(
                (
                    snap
                    for snap in snaps
                    if snap.key.strategy_id == ACCOUNT_BOOTSTRAP_STRATEGY_ID
                ),
                None,
            )
            if account_seed is not None:
                if self._mark_snapshot_unavailable(account_seed):
                    self._warn_if_mark_snapshot_unavailable(
                        tenant_id=tenant_id,
                        broker_account_id=broker_account_id,
                        snap=account_seed,
                        read_kind="total PnL",
                    )
                    return None
                self._warn_if_mark_snapshot_stale(
                    tenant_id=tenant_id,
                    broker_account_id=broker_account_id,
                    snap=account_seed,
                    now=now,
                    read_kind="total PnL",
                )
                realized_total = float(
                    sum(
                        s.realized_pnl or 0.0
                        for s in snaps
                        if s.key.strategy_id != ACCOUNT_BOOTSTRAP_STRATEGY_ID
                    )
                )
                if len(snaps) == 1:
                    realized_total += float(account_seed.realized_pnl or 0.0)
                return float(realized_total + float(account_seed.unrealized_pnl or 0.0))
        for snap in snaps:
            if self._mark_snapshot_unavailable(snap):
                self._warn_if_mark_snapshot_unavailable(
                    tenant_id=tenant_id,
                    broker_account_id=broker_account_id,
                    snap=snap,
                    read_kind="total PnL",
                )
                return None
            self._warn_if_mark_snapshot_stale(
                tenant_id=tenant_id,
                broker_account_id=broker_account_id,
                snap=snap,
                now=now,
                read_kind="total PnL",
            )

        return float(
            sum((s.realized_pnl or 0.0) + (s.unrealized_pnl or 0.0) for s in snaps)
        )

    def _default_freshness_threshold_seconds(self) -> float:
        """Return freshness threshold from env or default 300s (5 min)."""
        return float(os.environ.get("PNL_FRESHNESS_THRESHOLD_SECONDS", "300"))

    def get_snapshot_age_seconds(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: StrategyId,
    ) -> Optional[float]:
        """
        Return the age in seconds of the latest snapshot's freshness timestamp.
        Returns None if the snapshot does not exist or has no freshness timestamp.
        """
        snap = self.get_snapshot(tenant_id, broker_account_id, strategy_id)
        if snap is None or snap.freshness_updated_at is None:
            return None
        return (self._clock.now_utc() - snap.freshness_updated_at).total_seconds()

    def is_snapshot_fresh(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: StrategyId,
        *,
        threshold_seconds: Optional[float] = None,
    ) -> bool:
        """
        Return True if the snapshot exists and its freshness_updated_at is
        within *threshold_seconds* of now.  Returns False when the snapshot is
        missing or has no freshness timestamp (fail-closed).
        """
        snap = self.get_snapshot(tenant_id, broker_account_id, strategy_id)
        if snap is None or snap.freshness_updated_at is None:
            return False
        threshold = threshold_seconds if threshold_seconds is not None else self._default_freshness_threshold_seconds()
        age = (self._clock.now_utc() - snap.freshness_updated_at).total_seconds()
        return age <= threshold

    def get_snapshot_with_freshness_check(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        strategy_id: StrategyId,
        *,
        threshold_seconds: Optional[float] = None,
        fail_closed: bool = True,
    ) -> Optional[PnLSnapshot]:
        """
        Return the snapshot only if it is fresh.

        * If the snapshot is stale (or missing) and *fail_closed* is True,
          return None so callers block new entries.
        * If *fail_closed* is False, return the stale snapshot but log a
          warning.
        """
        snap = self.get_snapshot(tenant_id, broker_account_id, strategy_id)
        if snap is None:
            return None

        threshold = threshold_seconds if threshold_seconds is not None else self._default_freshness_threshold_seconds()

        if snap.freshness_updated_at is None:
            if fail_closed:
                logger.warning(
                    "PnL snapshot has no freshness timestamp – fail-closed for %s/%s/%s",
                    tenant_id, broker_account_id, strategy_id,
                )
                return None
            logger.warning(
                "PnL snapshot has no freshness timestamp – returning stale for %s/%s/%s",
                tenant_id, broker_account_id, strategy_id,
            )
            return snap

        age = (self._clock.now_utc() - snap.freshness_updated_at).total_seconds()
        if age > threshold:
            if fail_closed:
                logger.warning(
                    "PnL snapshot stale (%.1fs > %.1fs) – fail-closed for %s/%s/%s",
                    age, threshold, tenant_id, broker_account_id, strategy_id,
                )
                return None
            logger.warning(
                "PnL snapshot stale (%.1fs > %.1fs) – returning anyway for %s/%s/%s",
                age, threshold, tenant_id, broker_account_id, strategy_id,
            )
        return snap

    def get_account_total_pnl_checked(
        self,
        tenant_id: TenantId,
        broker_account_id: BrokerAccountId,
        *,
        threshold_seconds: Optional[float] = None,
        fail_closed: bool = True,
    ) -> Optional[float]:
        """
        Sum realized + unrealized PnL across all strategies for an account.

        Returns None if *any* snapshot is stale and *fail_closed* is True.
        """
        snaps = self._state_store.list_account_snapshots(
            tenant_id=tenant_id,
            broker_account_id=broker_account_id,
        )
        if not snaps:
            return None

        threshold = threshold_seconds if threshold_seconds is not None else self._default_freshness_threshold_seconds()
        now = self._clock.now_utc()

        for snap in snaps:
            if self._reset_if_new_day(snap, now):
                self._state_store.upsert_snapshot(snap)

            if snap.freshness_updated_at is None:
                if fail_closed:
                    logger.warning(
                        "Account PnL check: snapshot has no freshness timestamp – "
                        "fail-closed for %s/%s/%s",
                        tenant_id, broker_account_id, snap.key.strategy_id,
                    )
                    return None
                continue

            age = (now - snap.freshness_updated_at).total_seconds()
            if age > threshold:
                if fail_closed:
                    logger.warning(
                        "Account PnL check: snapshot stale (%.1fs > %.1fs) – "
                        "fail-closed for %s/%s/%s",
                        age, threshold, tenant_id, broker_account_id,
                        snap.key.strategy_id,
                    )
                    return None

        return float(
            sum((s.realized_pnl or 0.0) + (s.unrealized_pnl or 0.0) for s in snaps)
        )


    # ── Control PnL methods: track short-option legs separate from cash ledger ──

    def on_open_position(self, event: "TradeOpenEvent") -> None:
        """Record opening short-option leg for control PnL. Does NOT touch realized_pnl."""
        with self._fill_lock:
            snap = self._get_or_create_snapshot(event.tenant_id, event.broker_account_id, event.strategy_id)
            self._reset_if_new_day(snap, event.trade_time or datetime.now(timezone.utc))
            snap.control_open_premium += float(event.entry_price) * int(event.qty) * int(event.lot_size or 1)
            snap.control_open_qty += int(event.qty)
            snap.freshness_source = "open_position"
            self._state_store.upsert_snapshot(snap)

    def on_close_position(self, event: "TradeCloseEvent") -> None:
        """Record economic close. Computes control_realized_pnl. Does NOT touch realized_pnl."""
        with self._fill_lock:
            snap = self._get_or_create_snapshot(event.tenant_id, event.broker_account_id, event.strategy_id)
            self._reset_if_new_day(snap, event.trade_time or datetime.now(timezone.utc))
            if snap.control_open_qty <= 0:
                logger.warning("on_close_position: no tracked open position for %s/%s/%s",
                               event.tenant_id, event.broker_account_id, event.strategy_id)
                return
            qty = min(int(event.qty), snap.control_open_qty)
            avg_entry = snap.control_open_premium / snap.control_open_qty
            lot_size = int(event.lot_size or 1)
            snap.control_realized_pnl += (avg_entry - float(event.exit_price)) * qty * lot_size
            snap.control_open_premium = max(0.0, snap.control_open_premium - avg_entry * qty * lot_size)
            snap.control_open_qty = max(0, snap.control_open_qty - qty)
            snap.freshness_source = "close_position"
            self._state_store.upsert_snapshot(snap)

    def update_control_open_pnl(
        self,
        tenant_id: Any,
        broker_account_id: Any,
        strategy_id: Any,
        current_ltp: float,
        as_of: Optional[datetime] = None,
    ) -> None:
        """Refresh control_open_pnl from current LTP for open short positions."""
        with self._fill_lock:
            snap = self._get_or_create_snapshot(tenant_id, broker_account_id, strategy_id)
            now = as_of or datetime.now(timezone.utc)
            self._reset_if_new_day(snap, now)
            if snap.control_open_qty <= 0:
                snap.control_open_pnl = 0.0
            else:
                avg_entry = snap.control_open_premium / snap.control_open_qty
                snap.control_open_pnl = (avg_entry - float(current_ltp)) * snap.control_open_qty
            self._state_store.upsert_snapshot(snap)

    def get_control_total_pnl(
        self,
        tenant_id: Any,
        broker_account_id: Any,
        strategy_id: Any = None,
    ) -> Optional[float]:
        """Return control_realized_pnl + control_open_pnl.

        Returns None if no control data exists (fallback signal).
        """
        snaps = self._list_scoped_snapshots(tenant_id, broker_account_id, strategy_id)
        if not snaps:
            return None
        has_control = any(
            (s.control_open_qty or 0) > 0 or (s.control_realized_pnl or 0.0) != 0.0
            for s in snaps
        )
        if not has_control:
            # Durable snapshots carry signed, fee-adjusted contract basis.
            # Use account MTM once, never an average across unrelated strikes.
            if any(s.open_positions or s.realized_pnl or s.cash_flow for s in snaps):
                if not any(s.open_positions for s in snaps):
                    return float(sum(s.realized_pnl for s in snaps))
                if any(s.open_positions and s.freshness_source == "trade" for s in snaps):
                    return None
                return self.get_current_total_pnl(tenant_id, broker_account_id, strategy_id)
            return None
        return float(sum(
            (s.control_realized_pnl or 0.0) + (s.control_open_pnl or 0.0)
            for s in snaps
        ))

    # ── Per-instrument-class stale thresholds (H4 / Architecture §12) ──

    @staticmethod
    def get_freshness_threshold_for_class(instrument_class: str) -> float:
        """Return the freshness threshold in seconds for an instrument class.

        Configurable via environment variables:
            QUOTE_FRESHNESS_THRESHOLD_OPTIONS_SECONDS  (default: 120)
            QUOTE_FRESHNESS_THRESHOLD_FUTURES_SECONDS   (default: 60)
            QUOTE_FRESHNESS_THRESHOLD_EQUITY_SECONDS    (default: 300)

        Falls back to PNL_FRESHNESS_THRESHOLD_SECONDS (default: 300) for
        unknown instrument classes.
        """
        return threshold_for_class(instrument_class)


__all__ = ["PnLEngine", "TradeOpenEvent", "TradeCloseEvent"]
