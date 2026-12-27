import importlib
import json
import types
from datetime import UTC, date, datetime

import pytest

MODULE_PATH = "app.core.daily_levels"
CALLABLE_NAMES = ['DailyLevels', 'DailyLevelsCache']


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


def test_daily_levels_fetch_uses_proxy_aware_angel_connection(monkeypatch):
    mod = importlib.import_module(MODULE_PATH)
    requests = []
    acquire_calls = []

    class FakeResponse:
        status = 200

        def read(self):
            return json.dumps(
                {
                    "status": True,
                    "data": [
                        [
                            "2026-06-03T00:00:00+05:30",
                            100.0,
                            110.0,
                            90.0,
                            105.0,
                            12345,
                        ]
                    ],
                }
            ).encode("utf-8")

    class FakeConnection:
        def close(self):
            requests.append({"closed": True})

        def request(self, method, path, *, body=None, headers=None):
            requests.append(
                {
                    "method": method,
                    "path": path,
                    "body": body,
                    "headers": headers,
                }
            )

        def getresponse(self):
            return FakeResponse()

    class FakeClient:
        def _headers(self):
            return {"Authorization": "Bearer token", "X-PrivateKey": "api-key"}

    class FixedClock:
        def now_utc(self):
            return datetime(2026, 6, 4, tzinfo=UTC)

    def fake_make_connection():
        requests.append({"connection": "proxy-aware"})
        return FakeConnection()

    monkeypatch.setattr(mod, "_make_angel_connection", fake_make_connection)
    monkeypatch.setattr(
        mod.rate_limiter,
        "acquire",
        lambda key: acquire_calls.append(key),
    )

    cache = mod.DailyLevelsCache(FakeClient(), clock=FixedClock())
    levels = cache._fetch_last_daily_candle(
        exch_seg="NSE",
        token="26000",
        from_date=date(2026, 5, 28),
        to_date=date(2026, 6, 4),
    )

    assert requests[0] == {"connection": "proxy-aware"}
    assert requests[1]["method"] == "POST"
    assert requests[1]["path"] == "/rest/secure/angelbroking/historical/v1/getCandleData"
    assert json.loads(requests[1]["body"])["symboltoken"] == "26000"
    assert requests[1]["headers"]["Authorization"] == "Bearer token"
    assert requests[-1] == {"closed": True}
    assert acquire_calls == ["dailyLevels", "historical"]
    assert levels.trading_date == date(2026, 6, 3)
    assert levels.pdh == 110.0
    assert levels.pdl == 90.0
    assert levels.pclose == 105.0


def test_refresh_only_missing_index_and_retain_success(monkeypatch):
    mod = importlib.import_module(MODULE_PATH)
    cache = mod.DailyLevelsCache(None)
    indices = [{"label": label, "token": token, "exchange": "NSE"}
               for token, label in enumerate(["NIFTY_IDX", "BANKNIFTY_IDX"], start=1)]
    attempts = []
    level = mod.DailyLevels(date(2026, 12, 16), 4, 1, 3, 2)

    def fetch(**kwargs):
        assert cache.coverage()["required"] == 2
        assert cache.coverage()["missing"] >= 1
        attempts.append(kwargs["token"])
        return None if len(attempts) == 1 else level

    monkeypatch.setattr(cache, "_fetch_last_daily_candle", fetch)
    assert not cache.refresh_for_instruments(indices)
    assert cache.get_for_label("BANKNIFTY_IDX") is level
    assert cache.refresh_for_instruments(indices)
    assert cache.refresh_for_instruments(indices)
    assert attempts == ["1", "2", "1"]


@pytest.mark.parametrize(("code", "text", "count"), [
    (403, "Access denied because of exceeding access rate", 2),
    (429, "rate limited", 2), (403, "Forbidden", 1),
])
def test_retry_only_throttle_and_ignore_incomplete_daily_candle(monkeypatch, code, text, count):
    mod = importlib.import_module(MODULE_PATH)
    response = json.dumps({"status": True, "data": [
        ["2026-06-03T00:00:00+05:30", 1, 4, 1, 3],
        ["2026-06-04T00:00:00+05:30", 5, 8, 2, 6],
    ]})
    replies = iter([(code, text), (200, response)])
    calls = []

    def connect():
        status, body = next(replies)
        return types.SimpleNamespace(
            request=lambda *a, **k: None, close=lambda: None,
            getresponse=lambda: types.SimpleNamespace(status=status, read=lambda: body.encode()),
        )

    monkeypatch.setattr(mod, "_make_angel_connection", connect)
    monkeypatch.setattr(mod.rate_limiter, "acquire", calls.append)
    cache = mod.DailyLevelsCache(types.SimpleNamespace(_headers=dict))
    result = cache._fetch_last_daily_candle(
        exch_seg="NSE", token="1", from_date=date(2026, 6, 1), to_date=date(2026, 6, 4),
    )
    assert calls == ["dailyLevels", "historical"] * count
    if count == 2:
        assert result.trading_date == date(2026, 6, 3)
    else:
        assert result is None


@pytest.mark.parametrize("error", [TimeoutError(), 503, 200])
def test_daily_transient_failure_then_success(monkeypatch, error):
    mod = importlib.import_module(MODULE_PATH)
    attempts = []

    def connection():
        attempts.append(True)
        if len(attempts) == 1 and isinstance(error, TimeoutError):
            raise error
        fail = len(attempts) == 1
        payload = {"status": not fail, "data": [["2026-06-03", 2, 3, 1, 2]]}
        return types.SimpleNamespace(
            request=lambda *args, **kwargs: None, close=lambda: None,
            getresponse=lambda: types.SimpleNamespace(
                status=error if fail else 200, read=lambda: json.dumps(payload).encode(),
            ),
        )
    monkeypatch.setattr(mod.rate_limiter, "acquire", lambda _: None)
    monkeypatch.setattr(mod, "_make_angel_connection", connection)
    cache = mod.DailyLevelsCache(types.SimpleNamespace(_headers=dict))
    result = cache._fetch_last_daily_candle(
        exch_seg="NSE", token="1", from_date=date(2026, 6, 1), to_date=date(2026, 6, 4),
    )
    assert result.trading_date == date(2026, 6, 3) and len(attempts) == 2


def test_daily_levels_are_unavailable_after_ist_midnight(monkeypatch):
    mod = importlib.import_module(MODULE_PATH)
    now = datetime(2026, 12, 22, 18, 29, tzinfo=UTC)
    cache = mod.DailyLevelsCache(None, clock=types.SimpleNamespace(now_utc=lambda: now))
    monkeypatch.setattr(cache, "_fetch_last_daily_candle", lambda **kw: mod.DailyLevels(date(2026, 12, 21), 4, 1, 3, 2))
    assert cache.refresh_for_instruments([{"label": "NIFTY_IDX", "token": 1, "exchange": "NSE"}])
    assert cache.coverage()["missing"] == 0
    now = now.replace(minute=30)
    assert cache.coverage()["missing"] == 1 and cache.get_for_label("NIFTY_IDX") is None


@pytest.mark.parametrize("status,body", [(401, {}), (200, {"status": False, "errorcode": "AG8001"})])
def test_expired_session_stops_batch_and_retries_missing_levels_after_renewal(monkeypatch, status, body):
    mod = importlib.import_module(MODULE_PATH)
    indices = [dict(label=name, exchange="NSE", token=i) for i, name in enumerate(("BANKNIFTY_IDX", "NIFTY_IDX"))]
    replies = [(status, body)] + [(200, {"status": True, "data": [["2026-06-03", 2, 3, 1, 2]]})] * 2

    def connection():
        code, data = replies.pop(0)
        return types.SimpleNamespace(
            request=lambda *args, **kwargs: None, close=lambda: None,
            getresponse=lambda: types.SimpleNamespace(status=code, read=lambda: json.dumps(data).encode()),
        )

    monkeypatch.setattr(mod, "_make_angel_connection", connection)
    monkeypatch.setattr(mod.rate_limiter, "acquire", lambda _: None)
    cache = mod.DailyLevelsCache(types.SimpleNamespace(_headers=dict))
    assert not cache.refresh_for_instruments(indices)
    assert cache.auth_expired and len(replies) == 2 and cache.coverage()["missing"] == 2
    assert cache.refresh_for_instruments(indices)
    assert not cache.auth_expired and not replies and cache.coverage()["missing"] == 0
