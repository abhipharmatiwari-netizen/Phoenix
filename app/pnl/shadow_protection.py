"""SHADOW-only implementations of the existing profit protection backends.

The virtual broker and these snapshots share one local state directory. Each
record has its own atomic replacement so a tick never rewrites broker orders.
"""

from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import tempfile
from threading import RLock
from typing import Iterable

from app.core.execution_mode import shadow_state_dir
from app.pnl.profit_lock import ProfitLockState
from app.pnl.position_trailing_lock import (
    PositionTrailingLockInflightMarker,
    PositionTrailingLockState,
)


def _key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class _Snapshots:
    def __init__(self) -> None:
        self.root = shadow_state_dir() / "protection"
        self._lock = RLock()
        self._saved: dict[Path, dict] = {}

    def _path(self, tenant: str, account: str, kind: str, symbol: str = "") -> Path:
        name = f"{kind}-{_key(symbol)}" if symbol else kind
        return self.root / _key(tenant, account) / f"{name}.json"

    def _read(self, path: Path, kind: str) -> dict | None:
        with self._lock:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
            if data.pop("mode", None) != "SHADOW" or path != self._path(
                data["tenant_id"], data["broker_account_id"], kind, data.get("symbol", "")
            ):
                raise ValueError("SHADOW protection snapshot scope mismatch")
            return data

    def _write(self, kind: str, data: dict) -> None:
        path = self._path(data["tenant_id"], data["broker_account_id"], kind, data.get("symbol", ""))
        # Avoid a disk write on every tick when only the observation time changed.
        values = {k: v for k, v in data.items() if k != "last_update_ts"}
        with self._lock:
            if self._saved.get(path) == values:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False,
            )
            try:
                with tmp:
                    json.dump({"mode": "SHADOW", **data}, tmp, allow_nan=False)
                Path(tmp.name).replace(path)
                self._saved[path] = values
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def _delete(self, path: Path) -> None:
        with self._lock:
            path.unlink(missing_ok=True)
            self._saved.pop(path, None)


class ShadowProfitLockBackend(_Snapshots):
    def load_state(self, tenant_id: str, broker_account_id: str) -> ProfitLockState | None:
        data = self._read(self._path(tenant_id, broker_account_id, "account"), "account")
        if data is None:
            return None
        state = ProfitLockState(**data)
        if (not math.isfinite(state.peak_total_pnl) or type(state.target_reached) is not bool
                or type(state.peak_observed) is not bool):
            raise ValueError("Invalid SHADOW profit lock state")
        return state

    def save_state(self, state: ProfitLockState) -> None:
        self._write("account", asdict(state))


class ShadowPositionTrailingBackend(_Snapshots):
    def load_state(
        self, tenant_id: str, broker_account_id: str, symbol: str,
    ) -> PositionTrailingLockState | None:
        path = self._path(tenant_id, broker_account_id, "peak", symbol)
        data = self._read(path, "peak")
        if data is None:
            return None
        state = PositionTrailingLockState(**data)
        if not math.isfinite(state.peak_unrealized_pnl) or type(state.armed) is not bool:
            raise ValueError("Invalid SHADOW trailing state")
        return state

    def save_state(self, state: PositionTrailingLockState) -> None:
        self._write("peak", asdict(state))

    def delete_state(self, tenant_id: str, broker_account_id: str, symbol: str) -> None:
        self._delete(self._path(tenant_id, broker_account_id, "peak", symbol))

    def list_states(self, tenant_id: str, broker_account_id: str) -> Iterable[PositionTrailingLockState]:
        for path in (self.root / _key(tenant_id, broker_account_id)).glob("peak-*.json"):
            data = self._read(path, "peak")
            if data is not None:
                yield PositionTrailingLockState(**data)

    def save_marker(
        self, marker: PositionTrailingLockInflightMarker, *, raise_on_failure: bool = False,
    ) -> None:
        data = asdict(marker)
        data["submitted_at"] = marker.submitted_at.isoformat()
        self._write("pending", data)

    def delete_marker(
        self, tenant_id: str, broker_account_id: str, symbol: str, *, raise_on_failure: bool = False,
    ) -> None:
        self._delete(self._path(tenant_id, broker_account_id, "pending", symbol))

    def load_all(self, *, raise_on_failure: bool = False) -> Iterable[PositionTrailingLockInflightMarker]:
        for path in self.root.glob("*/pending-*.json"):
            data = self._read(path, "pending")
            if data is not None:
                data["submitted_at"] = datetime.fromisoformat(data["submitted_at"])
                yield PositionTrailingLockInflightMarker(**data)
