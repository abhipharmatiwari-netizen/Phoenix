"""
Fetch and cache previous-day high/low/close levels for underlyings.
Used by strategies that need daily reference levels.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, Optional
from zoneinfo import ZoneInfo

from app.core.clock import IClock, SystemClock
from app.core.order_client import AngelOrderClient, _make_angel_connection
from app.core.rate_limiter import rate_limiter

logger = logging.getLogger(__name__)


@dataclass
class DailyLevels:
    trading_date: date
    pdh: float
    pdl: float
    pclose: float
    popen: float


class DailyLevelsCache:
    """
    Fetches and caches previous-day levels per instrument label.
    """

    # Initialize the cache with a historical data client and lookback window.
    def __init__(
        self,
        historical_client: AngelOrderClient,
        *,
        lookback_days: int = 7,
        clock: Optional[IClock] = None,
    ) -> None:
        self._client = historical_client
        self._lookback_days = max(1, lookback_days)
        self._clock: IClock = clock or SystemClock()
        self._levels: Dict[str, DailyLevels] = {}
        self._loaded_for_date: Optional[date] = None
        self._requested: frozenset[str] = frozenset()
        self._refresh_lock = threading.Lock()
        self.auth_expired = False

    # Refresh cached levels for a list of instruments if needed.
    def refresh_for_instruments(self, instruments: Iterable[Dict[str, Any]]) -> bool:
        with self._refresh_lock:
            return self._refresh_missing(instruments)

    def _refresh_missing(self, instruments: Iterable[Dict[str, Any]]) -> bool:
        self.auth_expired = False
        today = self._today()
        if self._loaded_for_date != today:
            self._levels.clear()
            self._loaded_for_date = today
        from_dt = today - timedelta(days=self._lookback_days)
        to_dt = today
        allowed = {"NIFTY_IDX", "BANKNIFTY_IDX", "FINNIFTY_IDX", "SENSEX_IDX", "MIDCPNIFTY_IDX"}
        indices = [
            inst for inst in instruments
            if str(inst.get("label") or "").upper() in allowed
            and str(inst.get("kind") or "").upper() in ("", "UNDERLYING")
        ]
        # Publish the full requirement before the first blocking provider call.
        self._requested = frozenset(str(inst["label"]) for inst in indices)
        for inst in indices:
            label = str(inst["label"])
            exchange = inst.get("exchange") or inst.get("segment") or inst.get("exch_seg")
            token = inst.get("token")
            if label in self._levels:
                continue
            if not label or not exchange or token is None:
                logger.debug("Skipping index without exchange/token: %s", label)
                continue
            try:
                levels = self._fetch_last_daily_candle(
                    exch_seg=str(exchange),
                    token=str(token),
                    from_date=from_dt,
                    to_date=to_dt,
                )
            except Exception as exc:
                logger.warning("Failed to fetch daily levels for %s: %s", label, type(exc).__name__)
                continue
            if self.auth_expired:
                # Do not repeat an explicitly expired session across every index.
                break
            if levels is None:
                continue
            self._levels[label] = levels
            logger.info(
                "Loaded daily levels for %s: pdh=%.3f pdl=%.3f pclose=%.3f",
                label,
                levels.pdh,
                levels.pdl,
                levels.pclose,
            )

        return bool(self._requested) and self._requested.issubset(self._levels)

    def _today(self) -> date:
        return self._clock.now_utc().astimezone(ZoneInfo("Asia/Kolkata")).date()

    def coverage(self) -> dict[str, int]:
        # Health polling must never wait for a historical HTTP request.
        requested = self._requested
        present = sum(label in self._levels for label in requested) if self._loaded_for_date == self._today() else 0
        return {"required": len(requested), "available": present, "missing": len(requested) - present}

    # Return cached levels for a label, if available.
    def get_for_label(self, label: str) -> Optional[DailyLevels]:
        return self._levels.get(label) if self._loaded_for_date == self._today() else None

    # Fetch the most recent completed daily candle and convert to levels.
    def _fetch_last_daily_candle(
        self,
        *,
        exch_seg: str,
        token: str,
        from_date: date,
        to_date: date,
    ) -> Optional[DailyLevels]:
        """
        Calls Angel historical API for ONE_DAY candles and returns the latest completed day.
        """
        payload = {
            "exchange": exch_seg,
            "symboltoken": str(token),
            "interval": "ONE_DAY",
            "fromdate": f"{from_date.isoformat()} 09:00",
            "todate": f"{to_date.isoformat()} 15:30",
        }

        body = json.dumps(payload)
        for attempt in range(3):
            rate_limiter.acquire("dailyLevels")
            rate_limiter.acquire("historical")
            conn = None
            try:
                conn = _make_angel_connection()
                conn.request(
                    "POST",
                    "/rest/secure/angelbroking/historical/v1/getCandleData",
                    body=body,
                    headers=self._client._headers(),  # type: ignore[attr-defined]
                )
                res = conn.getresponse()
                text = res.read().decode("utf-8")
            except (OSError, http.client.HTTPException) as exc:
                if attempt == 2:
                    raise
                logger.info("Daily levels transient transport failure type=%s retry=%d", type(exc).__name__, attempt + 1)
                continue
            finally:
                if conn is not None:
                    conn.close()
            if res.status == 401:
                self.auth_expired = True
            limited = res.status in {408, 429, 500, 502, 503, 504} or (
                res.status == 403 and "exceeding access rate" in text.lower()
            )
            # A provider can return HTTP 200 with an unsuccessful status.
            # Never retry an explicit authentication or permission failure.
            if res.status == 200:
                try:
                    decoded = json.loads(text)
                except json.JSONDecodeError:
                    decoded = {}
                if isinstance(decoded, dict) and not decoded.get("status"):
                    message = str(decoded.get("message") or "").lower()
                    self.auth_expired = decoded.get("errorcode") == "AG8001" or any(
                        term in message for term in ("invalid token", "token expired")
                    )
                    limited = not self.auth_expired and not any(
                        term in message for term in ("token", "unauthorized", "forbidden", "permission")
                    )
            if not limited or attempt == 2:
                break
            logger.info("Daily levels temporary failure http=%s retry=%d", res.status, attempt + 1)
        if res.status != 200:
            logger.warning(
                "Historical fetch failed for %s:%s http=%s",
                exch_seg,
                token,
                res.status,
            )
            return None
        if not text:
            logger.warning("Historical fetch empty response for %s:%s", exch_seg, token)
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("Historical fetch invalid JSON for %s:%s", exch_seg, token)
            return None
        if not isinstance(data, dict) or not data.get("status"):
            logger.warning("Historical fetch failed for %s:%s", exch_seg, token)
            return None
        data_block = data.get("data", {})
        candles = data_block.get("candles") if isinstance(data_block, dict) else data_block
        if not candles:
            return None
        for candle in reversed(candles):
            try:
                ts_raw, o, h, low_, c, *_rest = candle
                if isinstance(ts_raw, (int, float)):
                    dt = datetime.fromtimestamp(ts_raw, ZoneInfo("Asia/Kolkata"))
                else:
                    dt = datetime.fromisoformat(str(ts_raw))
                if dt.date() >= to_date:
                    continue
                values = tuple(map(float, (o, h, low_, c)))
                if not all(math.isfinite(v) and v > 0 for v in values):
                    return None
                opening, high, low, close = values
                if not (low <= opening <= high and low <= close <= high):
                    return None
                return DailyLevels(trading_date=dt.date(), pdh=high, pdl=low, pclose=close, popen=opening)
            except (ValueError, TypeError, OSError, OverflowError):
                logger.warning("Malformed candle for %s:%s", exch_seg, token)
                return None
        return None


__all__ = ["DailyLevels", "DailyLevelsCache"]
