"""Persist only the last runner mode and its verification phase in PostgreSQL."""

from collections.abc import Callable
from dataclasses import dataclass

from app.data.postgres import connect_with_retry, get_control_plane_dsn


class ModeEvidenceChanged(RuntimeError):
    """A broker poll invalidated the handoff while the database was busy."""


@dataclass(frozen=True)
class ModeCheckpoint:
    tenant_id: str
    account_id: str
    mode: str
    phase: str
    revision: int

    def __post_init__(self):
        if (not self.tenant_id or not self.account_id or self.mode not in {"LIVE", "SHADOW"}
                or self.phase not in {"ACTIVE", "DRAINING", "VERIFYING"} or self.revision < 1):
            raise ValueError("invalid execution mode checkpoint")


class PostgresModeCheckpoints:
    def __init__(self, dsn: str):
        self._dsn = dsn

    def restore(self, tenant: str, account: str, requested: str) -> ModeCheckpoint:
        """Create a held account if there is no prior evidence. Never overwrite another tenant."""
        with connect_with_retry(self._dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.execution_mode_checkpoints "
                    "(tenant_id, broker_account_id, runner_mode, phase) VALUES (%s, %s, %s, 'VERIFYING') "
                    "ON CONFLICT (broker_account_id) DO NOTHING",
                    (tenant, account, requested),
                )
                cur.execute(
                    "SELECT tenant_id, broker_account_id, runner_mode, phase, revision "
                    "FROM public.execution_mode_checkpoints WHERE broker_account_id = %s AND tenant_id = %s",
                    (account, tenant),
                )
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError("execution checkpoint scope mismatch")
                return ModeCheckpoint(*row)

    def advance(
        self, prior: ModeCheckpoint, mode: str, phase: str, *,
        blocker: Callable[[], str | None] | None = None,
    ) -> ModeCheckpoint:
        """A stale reconcile cycle cannot overwrite a newer decision."""
        if mode != prior.mode and (prior.phase, phase) != ("DRAINING", "VERIFYING"):
            raise ValueError("unverified change of runner mode")
        # Dispatch is reserved during finalization. Retry on the next Hub
        # reconcile instead of waiting through multiple connection attempts.
        with connect_with_retry(
            self._dsn, autocommit=False, max_attempts=1, connect_timeout_seconds=2,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '2s'")
                cur.execute(
                    "UPDATE public.execution_mode_checkpoints "
                    "SET runner_mode = %s, phase = %s, revision = revision + 1, updated_at = NOW() "
                    "WHERE tenant_id = %s AND broker_account_id = %s AND runner_mode = %s "
                    "AND phase = %s AND revision = %s "
                    "RETURNING tenant_id, broker_account_id, runner_mode, phase, revision",
                    (mode, phase, prior.tenant_id, prior.account_id, prior.mode, prior.phase, prior.revision),
                )
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError("execution checkpoint changed")
                if blocker is not None:
                    reason = blocker()
                    if reason:
                        raise ModeEvidenceChanged(reason)
                return ModeCheckpoint(*row)


def build_mode_checkpoints(settings, mode: str) -> PostgresModeCheckpoints | None:
    if mode not in {"LIVE", "SHADOW"}:
        return None
    if str(settings.control_plane_backend).strip().lower() not in {"postgres", "pg", "db", "database"}:
        if mode == "LIVE":
            raise RuntimeError("LIVE execution mode recovery requires PostgreSQL")
        return None
    return PostgresModeCheckpoints(get_control_plane_dsn(settings))
