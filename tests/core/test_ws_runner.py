from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from app.core import ws_runner
from app.core.signal_metrics import get_labeled_metrics
from app.runners.stream_position_quotes import retain_position_quotes


class _FakeSmartWebSocketV2:
    def __init__(self, *_args, **_kwargs) -> None:
        self.subscribe_calls: list[tuple[str, int, list]] = []
        self.unsubscribe_calls: list[tuple[str, int, list]] = []
        self.state = "OPEN"
        self.sock = object()
        self._active_subscribe = 0
        self.concurrent_subscribe_detected = False
        self._lock = threading.Lock()

    def subscribe(self, name: str, mode: int, token_list: list) -> None:
        with self._lock:
            self._active_subscribe += 1
            if self._active_subscribe > 1:
                self.concurrent_subscribe_detected = True
        time.sleep(0.01)
        self.subscribe_calls.append((name, mode, list(token_list)))
        with self._lock:
            self._active_subscribe -= 1

    def unsubscribe(self, name: str, mode: int, token_list: list) -> None:
        self.unsubscribe_calls.append((name, mode, list(token_list)))

    def connect(self) -> None:
        return

    def close_connection(self) -> None:
        self.state = "CLOSED"
        self.sock = None

    def on_close(self, *_args, **_kwargs) -> None:
        return


@pytest.fixture
def ws_module(monkeypatch):
    monkeypatch.setattr(ws_runner, "SmartWebSocketV2", _FakeSmartWebSocketV2)
    return ws_runner


def _runner(module) -> ws_runner.SmartWebSocketRunner:
    return module.SmartWebSocketRunner(
        auth_header_value="Bearer test",
        api_key="api",
        client_code="client",
        feed_token="feed",
        token_list=[{"exchangeType": 1, "tokens": ["101", "102"]}],
    )


def test_resubscribe_queues_pending_when_disconnected(ws_module):
    runner = _runner(ws_module)
    runner.sws.state = "CLOSED"
    runner.sws.sock = None

    ok = runner.resubscribe([{"exchangeType": 1, "tokens": ["201"]}])
    assert ok is False
    assert runner._pending_resubscribe is not None


def test_swap_subscriptions_unsubscribes_removed_tokens(ws_module):
    runner = _runner(ws_module)
    runner.token_list = [
        {"exchangeType": 1, "tokens": ["101", "102", "103"]},
        {"exchangeType": 2, "tokens": ["201"]},
    ]
    new_tokens = [
        {"exchangeType": 1, "tokens": ["101", "103"]},
        {"exchangeType": 2, "tokens": ["201"]},
    ]

    removed_payload, unsub_ok = runner.swap_subscriptions(new_tokens)
    assert unsub_ok is True
    assert removed_payload == [{"exchangeType": 1, "tokens": ["102"]}]
    assert runner.sws.unsubscribe_calls
    assert runner.sws.subscribe_calls


def test_atm_rollover_subscribes_new_strike_and_keeps_held_strike(ws_module):
    runner = _runner(ws_module)
    runner.token_list = [{"exchangeType": 5, "tokens": ["101"]}]
    old_symbol = "NATURALGAS23DEC26325CE"
    previous = {"NG_ATM_CE_325": {"symbol": old_symbol, "token": "101", "exchangeType": 5}}
    active = {"NG_ATM_CE_330": {"symbol": "NATURALGAS23DEC26330CE", "token": "102", "exchangeType": 5}}
    next_tokens = [{"exchangeType": 5, "tokens": ["102"]}]
    _, _, retained_tokens = retain_position_quotes(
        symbols={old_symbol}, active_meta=active, previous_meta=previous,
        token_labels={"102": "NG_ATM_CE_330"}, token_list=next_tokens,
    )

    assert runner.swap_subscriptions(retained_tokens)[0] == []
    assert runner.sws.unsubscribe_calls == []
    assert runner.sws.subscribe_calls[-1][-1] == [{"exchangeType": 5, "tokens": ["101", "102"]}]
    assert runner.swap_subscriptions(next_tokens) == ([{"exchangeType": 5, "tokens": ["101"]}], True)


def test_resubscribe_serializes_parallel_mutations(ws_module):
    runner = _runner(ws_module)
    token_list_a = [{"exchangeType": 1, "tokens": ["301"]}]
    token_list_b = [{"exchangeType": 1, "tokens": ["302"]}]

    with ThreadPoolExecutor(max_workers=2) as pool:
        future_a = pool.submit(runner.resubscribe, token_list_a)
        future_b = pool.submit(runner.resubscribe, token_list_b)
        assert future_a.result() is True
        assert future_b.result() is True

    assert runner.sws.concurrent_subscribe_detected is False
    assert runner.token_list in (token_list_a, token_list_b)


def test_set_handlers_wraps_on_data_and_emits_received_metric(ws_module):
    metrics = get_labeled_metrics()
    metrics.reset_for_tests()
    runner = _runner(ws_module)
    seen = []

    runner.set_handlers(on_data=lambda _wsapp, message: seen.append(dict(message)))
    runner.sws.on_data(None, {"token": "101"})

    assert seen == [{"token": "101"}]
    assert metrics.counter_value(
        "stream_ws_ticks_received_total",
        labels={"source": "smartapi"},
    ) == 1.0


def test_returning_socket_does_not_claim_reconnection_or_log_provider_data(ws_module, caplog):
    runner = _runner(ws_module)
    runner.set_handlers(on_data=lambda *_: None)
    runner._circuit_trigger_failures = 1

    def broken():
        problem = OSError("getaddrinfo failed fixture-private")
        runner.sws.on_error(None, problem)
        runner._closed = True
        raise problem

    runner.sws.connect = broken
    runner.start()
    assert runner._consecutive_network_failures == 1
    assert runner._circuit_open_until_mono > time.monotonic()
    assert runner.state.status != "connected"
    assert runner.state.last_error == "dns_failure"
    assert "fixture-private" not in caplog.text


def test_renewed_session_is_identity_bound_and_applied_on_reconnect(ws_module):
    from types import SimpleNamespace

    from app.runners.multi_instrument_stream import _refresh_stream_session

    client = SimpleNamespace(jwt_token="previous")
    runner = _runner(ws_module)
    fresh = dict(clientCode="same", API_KEY="app", jwtToken="fresh", feedToken="feed2")
    for invalid in ({"clientCode": "other"}, {"API_KEY": "other"}, {"feedToken": ""}, {"jwtToken": None}):
        with pytest.raises(ValueError):
            _refresh_stream_session(fresh | invalid, "same", "app", client, runner)
        assert client.jwt_token == "previous" and runner._pending_session is None
    assert _refresh_stream_session(fresh, "same", "app", client, runner) == client.jwt_token == "fresh"
    calls = []

    def connect():
        calls.append((runner.sws.auth_token, runner.sws.feed_token))
        runner._closed = True

    runner.sws.connect = connect
    runner.start()
    assert calls == [("Bearer fresh", "feed2")]
    assert runner.state.status == "disconnected"
    assert runner._pending_session is None
