import importlib
import types
from datetime import datetime, timedelta, timezone
import pytest

from app.brokers.base import OrderResponse, Position, ProductType
from app.runners.stream_position_quotes import retain_position_quotes

MODULE_PATH = "app.strategies.ema20_strategy"
CALLABLE_NAMES = ['Ema20Strategy']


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


def _make_candle(ts: datetime, close: float):
    return types.SimpleNamespace(start_ts=ts, c=close)


def _make_strategy(monkeypatch, *, require_rsi_falling: str = "1", **kwargs):
    monkeypatch.setenv("NG_EMA20_REQUIRE_RSI_FALLING", require_rsi_falling)
    mod = importlib.import_module(MODULE_PATH)
    instrument_meta = {
        "NG_FUT": {"symbol": "NG_FUT"},
        "NG_ATM_CE_100": {
            "symbol": "NATURALGAS20FEB26100CE",
            "token": "123",
            "lot_size": 1,
            "exchange": "MCX",
        },
    }
    return mod, mod.Ema20Strategy(
        instrument_meta,
        env_prefix="NG_",
        underlying_label="NG_FUT",
        signal_timeframe=300,
        ema_period=20,
        **kwargs,
    )


def _make_restored_risk_manager(
    *,
    label: str = "NG_ATM_CE_100",
    entry_price: float = 100.0,
    qty: int = 1,
    strategy_name: str = "ema20-trend",
    tp_pct: float = 0.10,
    sl_pct: float = 0.15,
    trail_buffer_pct: float = 0.10,
    trail_trigger_pct: float = 0.20,
):
    entry_ts = datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc).isoformat()
    return types.SimpleNamespace(
        restored_positions={
            label: {
                "side": "SELL",
                "qty": qty,
                "entry_price": entry_price,
                "template_name": strategy_name,
                "strategy_name": strategy_name,
                "underlying": "NG",
                "entry_ts": entry_ts,
                "exchange": "MCX",
                "symboltoken": "123",
                "tradingsymbol": "NATURALGAS20FEB26100CE",
                "lot_size": 1,
                "strategy_context": {
                    "sl_pct": sl_pct,
                    "tp_pct": tp_pct,
                    "trail_buffer_pct": trail_buffer_pct,
                    "trail_trigger_pct": trail_trigger_pct,
                    "managed_exit_mode": "strategy",
                    "broker_brackets_enabled": False,
                },
            }
        }
    )


def _patch_bridge(monkeypatch, mod):
    calls = []

    def fake_place_order_via_bridge(**kwargs):
        calls.append(kwargs)
        return OrderResponse(
            broker_order_id="order-1",
            status="SUCCESS",
            message="ok",
        )

    monkeypatch.setattr(mod, "place_order_via_bridge", fake_place_order_via_bridge)
    return calls


def test_ema20_blocks_when_rsi_not_falling(monkeypatch):
    mod, strategy = _make_strategy(monkeypatch)
    calls = _patch_bridge(monkeypatch, mod)

    base_ts = datetime(2025, 1, 1, 3, 30, tzinfo=timezone.utc)
    for idx, rsi in enumerate([60.0, 58.0, 59.0]):
        candle = _make_candle(base_ts + timedelta(minutes=5 * idx), 90.0)
        strategy.on_bar(
            "NG_FUT",
            300,
            candle,
            {"ema_20": 100.0, "atr": 1.0, "rsi": rsi},
        )

    assert calls == []


def test_ema20_allows_when_rsi_falling(monkeypatch):
    mod, strategy = _make_strategy(monkeypatch)
    calls = _patch_bridge(monkeypatch, mod)

    base_ts = datetime(2025, 1, 1, 3, 30, tzinfo=timezone.utc)
    for idx, rsi in enumerate([60.0, 59.0, 58.0]):
        candle = _make_candle(base_ts + timedelta(minutes=5 * idx), 90.0)
        strategy.on_bar(
            "NG_FUT",
            300,
            candle,
            {"ema_20": 100.0, "atr": 1.0, "rsi": rsi},
        )

    assert len(calls) == 1


def test_ema20_adx_filter_blocks_when_indicator_values_missing(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        use_adx_filter=True,
    )
    calls = _patch_bridge(monkeypatch, mod)
    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )
    assert calls == []


def test_ema20_adx_filter_blocks_when_adx_is_low(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        use_adx_filter=True,
        min_adx=25.0,
    )
    calls = _patch_bridge(monkeypatch, mod)
    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {
            "ema_20": 100.0,
            "atr": 1.0,
            "rsi": 50.0,
            "adx": 18.0,
            "plus_di": 20.0,
            "minus_di": 35.0,
        },
    )
    assert calls == []


def test_ema20_adx_filter_blocks_when_direction_is_not_bearish(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        use_adx_filter=True,
        min_adx=18.0,
        require_bearish_di=True,
    )
    calls = _patch_bridge(monkeypatch, mod)
    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {
            "ema_20": 100.0,
            "atr": 1.0,
            "rsi": 50.0,
            "adx": 30.0,
            "plus_di": 31.0,
            "minus_di": 25.0,
        },
    )
    assert calls == []


def test_ema20_adx_filter_blocks_when_di_spread_too_low(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        use_adx_filter=True,
        min_adx=18.0,
        require_bearish_di=True,
        min_di_spread=8.0,
    )
    calls = _patch_bridge(monkeypatch, mod)
    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {
            "ema_20": 100.0,
            "atr": 1.0,
            "rsi": 50.0,
            "adx": 30.0,
            "plus_di": 21.0,
            "minus_di": 25.0,
        },
    )
    assert calls == []


def test_ema20_adx_filter_allows_when_bearish_trend_is_strong(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        use_adx_filter=True,
        min_adx=18.0,
        require_bearish_di=True,
        min_di_spread=3.0,
    )
    calls = _patch_bridge(monkeypatch, mod)
    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {
            "ema_20": 100.0,
            "atr": 1.0,
            "rsi": 50.0,
            "adx": 30.0,
            "plus_di": 18.0,
            "minus_di": 27.0,
        },
    )
    assert len(calls) == 1


def test_ema20_blocks_new_entries_after_square_off(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        square_off_time="15:20",
    )
    calls = _patch_bridge(monkeypatch, mod)

    # 15:30 IST
    candle = _make_candle(datetime(2025, 1, 1, 10, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )

    assert calls == []
    assert strategy.position is None


def test_ema20_forces_exit_at_or_after_square_off(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        square_off_time="15:20",
    )
    calls = _patch_bridge(monkeypatch, mod)

    # 15:10 IST, should allow entry.
    pre_cutoff = _make_candle(datetime(2025, 1, 1, 9, 40, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        pre_cutoff,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )
    assert strategy.position is not None
    assert len(calls) == 1

    # 15:30 IST, should force exit without taking new entry.
    post_cutoff = _make_candle(datetime(2025, 1, 1, 10, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        post_cutoff,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )

    assert strategy.position is None
    assert len(calls) == 2
    assert calls[1]["order_req"].tag == "EMA20_EXIT_EOD"


def test_ema20_time_guards_without_candle_use_strategy_clock(monkeypatch):
    _mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        first_entry_time="09:30",
        square_off_time="15:20",
    )
    calls = {"n": 0}

    def _fake_now_ist() -> datetime:
        calls["n"] += 1
        return datetime(2025, 1, 1, 9, 0, tzinfo=_mod.IST)

    strategy._now_ist = _fake_now_ist  # type: ignore[method-assign]

    assert strategy._is_before_first_entry() is True
    assert strategy._is_after_square_off() is False
    assert calls["n"] >= 2


def test_ema20_on_tick_square_off_uses_strategy_clock(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        square_off_time="15:20",
    )
    calls = _patch_bridge(monkeypatch, mod)

    # 15:10 IST, should allow entry.
    pre_cutoff = _make_candle(datetime(2025, 1, 1, 9, 40, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        pre_cutoff,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )
    assert strategy.position is not None
    assert len(calls) == 1

    # After entry, forbid any direct datetime.now usage inside on_tick time checks.
    class _ForbiddenDateTime:
        @classmethod
        def now(cls, *_args, **_kwargs):
            raise AssertionError("datetime.now should not be used in replayable time checks")

    monkeypatch.setattr(mod, "datetime", _ForbiddenDateTime)
    strategy._now_ist = (
        lambda: datetime(2025, 1, 1, 15, 0, tzinfo=mod.IST)
    )  # type: ignore[method-assign]
    strategy.on_tick("NG_FUT", 90.0)

    assert strategy.position is not None
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["SHADOW", "LIVE"])
@pytest.mark.parametrize("position_only", [False, True])
@pytest.mark.parametrize(
    "exit_reason, exit_ltp",
    [("SL", 126.20), ("TRAIL", 86.0), ("GIVEBACK", 92.0)],
)
def test_ema20_manages_contract_after_option_label_changes(
    monkeypatch, position_only, exit_reason, exit_ltp, mode
):
    monkeypatch.setenv("TRADE_MODE", mode)
    mod = importlib.import_module(MODULE_PATH)
    entry_label = "NIFTY_ATM_CE_25700"
    symbol = "NIFTY08DEC2625700CE"
    original_meta = {
        "symbol": symbol, "token": "123", "exchange": "NFO",
        "exchangeType": 2, "lot_size": 65,
    }
    trail_buffer = 0.0 if exit_reason == "GIVEBACK" else 0.05
    strategy = mod.Ema20Strategy(
        {entry_label: original_meta},
        env_prefix="NIFTY_",
        underlying_label="NIFTY_IDX",
        sl_pct=0.23,
        tp_pct=0.36,
        trail_buffer_pct=trail_buffer,
        trail_trigger_pct=0.15,
        giveback_pct=0.50,
        giveback_arm_pct=0.15,
    )
    risk = _make_restored_risk_manager(
        label=entry_label,
        entry_price=101.95,
        strategy_name="ema20_strategy",
        sl_pct=0.23,
        tp_pct=0.36,
        trail_buffer_pct=trail_buffer,
        trail_trigger_pct=0.15,
    )
    risk.restored_positions[entry_label].update(
        underlying="NIFTY", tradingsymbol=symbol, exchange="NFO", lot_size=65
    )
    risk.open_positions = risk.restored_positions.copy()
    strategy.risk_manager = risk
    strategy.sync_position_from_risk_manager()
    calls = _patch_bridge(monkeypatch, mod)

    if exit_reason in {"TRAIL", "GIVEBACK"}:
        strategy.on_tick(entry_label, 80.0)
        assert strategy.position.giveback_armed
        assert strategy.position.trail_active == (exit_reason == "TRAIL")

    previous = {entry_label: original_meta}
    active = {
        entry_label: {**original_meta, "symbol": "NIFTY15DEC2625700CE", "token": "456"}
    }
    quote_label = "NIFTY_ITM_CE_25700"
    if position_only:
        held, _, _ = retain_position_quotes(
            symbols={symbol},
            active_meta=active,
            previous_meta=previous,
            token_labels={"456": entry_label},
            token_list=[{"exchangeType": 2, "tokens": ["456"]}],
        )
        quote_label = symbol
        quote_meta = held[quote_label]
        risk.open_positions = {}
    else:
        quote_meta = active[quote_label] = previous[entry_label]
        risk.open_positions = {quote_label: risk.open_positions[entry_label]}
    strategy.refresh_atm_labels(active)

    strategy.on_tick(entry_label, 150.0)
    assert calls == []
    assert list(strategy._managed_positions) == [entry_label]

    strategy.on_tick(quote_label, exit_ltp, quote_meta=quote_meta)
    order = calls[0]["order_req"]
    assert order.tag == f"EMA20_EXIT_{exit_reason}"
    assert order.symbol == symbol
    assert order.symbol_token == "123"
    assert order.position_label == entry_label
    assert order.quantity == 1

    strategy.on_tick(quote_label, exit_ltp, quote_meta=quote_meta)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "snapshot, qty, product, expected",
    [
        ("OK", -1, ProductType.INTRADAY, "exit"),
        ("OK", 0, ProductType.INTRADAY, "flat"),
        ("OK", 1, ProductType.INTRADAY, "flat"),
        ("OK", -1, ProductType.CARRY_FORWARD, "flat"),
        ("ERROR", -1, ProductType.INTRADAY, "defer"),
        ("STALE", -1, ProductType.INTRADAY, "defer"),
    ],
)
@pytest.mark.parametrize("mode", ["SHADOW", "LIVE"])
def test_ema20_square_off_checks_broker_when_entry_label_is_missing(
    monkeypatch, snapshot, qty, product, expected, mode
):
    monkeypatch.setenv("TRADE_MODE", mode)
    mod, strategy = _make_strategy(monkeypatch, square_off_time="15:20")
    risk = _make_restored_risk_manager()
    risk.open_positions = risk.restored_positions.copy()
    strategy.risk_manager = risk
    strategy.sync_position_from_risk_manager()
    risk.open_positions.clear()
    strategy.refresh_atm_labels({})
    calls = _patch_bridge(monkeypatch, mod)
    now = datetime(2025, 1, 1, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(strategy, "_now_utc", lambda: now)
    monkeypatch.setattr(strategy, "_now_ist", lambda: now.astimezone(mod.IST))
    status = {
        "status": "OK" if snapshot == "STALE" else snapshot,
        "last_ok_ts": (
            now - timedelta(minutes=5 if snapshot == "STALE" else 0)
        ).isoformat(),
    }
    symbol = strategy.position.broker_symbol
    runtime = types.SimpleNamespace(
        routing_table=types.SimpleNamespace(
            get_routes_for_strategy=lambda _: [
                types.SimpleNamespace(broker_account_id="A1")
            ]
        ),
        state_store=types.SimpleNamespace(
            get_positions_status=lambda _: status,
            get_positions=lambda _: [Position(symbol, qty, 100.0, product)] if qty else [],
        ),
    )
    monkeypatch.setattr(mod, "_get_hub_runtime", lambda: runtime)
    strategy.on_tick("NG_FUT", 99.0)

    if expected == "exit":
        assert len(calls) == 1
        order = calls[0]["order_req"]
        assert order.tag == "EMA20_EXIT_EOD"
        assert order.position_label == "NG_ATM_CE_100"
        assert order.symbol == symbol
        assert order.require_position_evidence
    else:
        assert calls == []
    assert (strategy.position is not None) == (expected == "defer")


def test_ema20_exit_uses_entry_broker_symbol_when_meta_symbol_missing(monkeypatch):
    mod, strategy = _make_strategy(monkeypatch, require_rsi_falling="0")
    calls = _patch_bridge(monkeypatch, mod)

    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )
    assert strategy.position is not None
    assert len(calls) == 1

    option_label = strategy.position.option_label
    entry_broker_symbol = calls[0]["order_req"].symbol
    assert entry_broker_symbol != option_label

    # Simulate stale metadata losing tradingsymbol at exit time.
    strategy.instrument_meta[option_label] = {
        "token": "123",
        "exchange": "MCX",
    }

    strategy._exit_position(reason="EOD")

    assert len(calls) == 2
    assert calls[1]["order_req"].symbol == entry_broker_symbol


def test_ema20_exit_circuit_breaker_caps_retry_attempts(monkeypatch, caplog):
    monkeypatch.setenv("NG_EMA20_EXIT_RETRY_COOLDOWN_SECONDS", "0.5")
    monkeypatch.setenv("NG_EMA20_EXIT_MAX_RETRIES", "2")
    monkeypatch.setenv("NG_EMA20_EXIT_CIRCUIT_OPEN_SECONDS", "30")
    mod, strategy = _make_strategy(monkeypatch, require_rsi_falling="0")

    clock = {"t": 1000.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["t"])

    calls = []

    def fake_place_order_via_bridge(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return OrderResponse(
                broker_order_id="entry-1",
                status="SUCCESS",
                message="ok",
            )
        raise RuntimeError("insufficient funds")

    monkeypatch.setattr(mod, "place_order_via_bridge", fake_place_order_via_bridge)

    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )
    assert strategy.position is not None
    assert len(calls) == 1

    with caplog.at_level("ERROR"):
        strategy._exit_position(reason="EOD")
        assert len(calls) == 2
        assert strategy._exit_failure_count == 1

        clock["t"] += 0.6
        strategy._exit_position(reason="EOD")
        assert len(calls) == 3
        assert strategy._exit_failure_count == 2
        assert strategy._exit_circuit_open_until_mono > clock["t"]

        clock["t"] += 0.1
        strategy._exit_position(reason="EOD")
        assert len(calls) == 3

    assert strategy.position is not None
    assert any("circuit opened" in rec.message.lower() for rec in caplog.records)


def test_ema20_blocks_entries_before_first_entry_time(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        first_entry_time="09:30",
    )
    calls = _patch_bridge(monkeypatch, mod)

    # 09:25 IST
    candle = _make_candle(datetime(2025, 1, 1, 3, 55, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )

    assert calls == []
    assert strategy.position is None


def test_ema20_allows_entries_at_first_entry_time(monkeypatch):
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        first_entry_time="09:30",
    )
    calls = _patch_bridge(monkeypatch, mod)

    # 09:30 IST
    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )

    assert len(calls) == 1
    assert strategy.position is not None


def test_ema20_warns_when_qty_equals_known_lot_size(monkeypatch, caplog):
    monkeypatch.setenv("NG_EMA20_LOTS", "1250")
    with caplog.at_level("WARNING"):
        _mod, _strategy = _make_strategy(monkeypatch, require_rsi_falling="0")
    assert any(
        "EMA20 lots may be misconfigured" in rec.message
        for rec in caplog.records
    )


@pytest.mark.parametrize("status,filled,average,confirmed", [
    ("COMPLETE", 2, 101.5, True),
    ("OPEN", 0, 101.5, False),
    ("PARTIALLY_FILLED", 1, 101.5, False),
    ("FILLED", 1, 101.5, False),
    ("FILLED", 2, 0.0, False),
    ("FILLED", 2, float("nan"), False),
])
def test_only_a_complete_priced_fill_replaces_the_option_mark(monkeypatch, status, filled, average, confirmed):
    mod, strategy = _make_strategy(monkeypatch, require_rsi_falling="0", sl_pct=0.15, tp_pct=0.10)
    strategy.last_price["NG_ATM_CE_100"] = 100.0
    monkeypatch.setattr(mod, "place_order_via_bridge", lambda **_: OrderResponse(
        broker_order_id="test", status=status, message="test", requested_quantity=2,
        filled_quantity=filled, average_price=average,
    ))
    strategy.on_bar(
        "NG_FUT", 300, _make_candle(datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc), 90.0),
        {"ema_20": 100, "atr": 1, "rsi": 50},
    )
    position = strategy.position
    assert position.fill_price_confirmed is confirmed
    basis = 101.5 if confirmed else 100.0
    assert position.best_price == position.entry_price == basis
    assert position.tp_price == pytest.approx(0.90 * basis)
    assert position.sl_price == pytest.approx(1.15 * basis)


def test_ema20_entry_uses_effective_lots_from_requested_broker_quantity(monkeypatch):
    monkeypatch.setenv("BANKNIFTY_EMA20_REQUIRE_RSI_FALLING", "0")
    monkeypatch.setenv("BANKNIFTY_EMA20_LOTS", "30")
    mod = importlib.import_module(MODULE_PATH)
    instrument_meta = {
        "BANKNIFTY_IDX": {"symbol": "BANKNIFTY_IDX"},
        "BANKNIFTY_ATM_CE_61000": {
            "symbol": "BANKNIFTY24FEB2661000CE",
            "token": "61000",
            "lot_size": 30,
            "exchange": "NFO",
        },
    }
    strategy = mod.Ema20Strategy(
        instrument_meta,
        env_prefix="BANKNIFTY_",
        underlying_label="BANKNIFTY_IDX",
        signal_timeframe=300,
        ema_period=20,
        min_atr=1.0,
        require_rsi_falling=False,
    )

    def fake_place_order_via_bridge(**_kwargs):
        return OrderResponse(
            broker_order_id="order-1",
            status="SUCCESS",
            message="ok",
            requested_quantity=60,  # 2 lots after router-side sizing
        )

    monkeypatch.setattr(mod, "place_order_via_bridge", fake_place_order_via_bridge)
    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 61000.0)
    strategy.on_bar(
        "BANKNIFTY_IDX",
        300,
        candle,
        {"ema_20": 61200.0, "atr": 5.0, "rsi": 50.0},
    )

    assert strategy.position is not None
    assert strategy.position.requested_lots == 30
    assert strategy.position.qty == 2
    assert strategy.position.broker_qty == 60
    assert strategy.position.lot_size == 30


def test_ema20_exit_prefers_open_quantity_from_state_store(monkeypatch):
    monkeypatch.setenv("BANKNIFTY_EMA20_REQUIRE_RSI_FALLING", "0")
    mod = importlib.import_module(MODULE_PATH)
    instrument_meta = {
        "BANKNIFTY_IDX": {"symbol": "BANKNIFTY_IDX"},
        "BANKNIFTY_ATM_CE_61000": {
            "symbol": "BANKNIFTY24FEB2661200CE",
            "token": "61000",
            "lot_size": 30,
            "exchange": "NFO",
        },
    }
    strategy = mod.Ema20Strategy(
        instrument_meta,
        env_prefix="BANKNIFTY_",
        underlying_label="BANKNIFTY_IDX",
        signal_timeframe=300,
        ema_period=20,
        min_atr=1.0,
        require_rsi_falling=False,
    )
    strategy.position = mod.Ema20Position(
        option_label="BANKNIFTY_ATM_CE_61000",
        broker_symbol="BANKNIFTY24FEB2661200CE",
        exchange="NFO",
        symbol_token="61000",
        qty=30,
        requested_lots=30,
        lot_size=30,
        broker_qty=900,
        entry_price=100.0,
        sl_price=110.0,
        tp_price=90.0,
        best_price=100.0,
        trail_active=False,
        entry_time=datetime.now(timezone.utc),
    )
    calls = []

    def fake_place_order_via_bridge(**kwargs):
        calls.append(kwargs)
        return OrderResponse(
            broker_order_id="exit-1",
            status="SUCCESS",
            message="ok",
        )

    runtime = types.SimpleNamespace(
        routing_table=types.SimpleNamespace(
            get_routes_for_strategy=lambda _sid: [
                types.SimpleNamespace(broker_account_id="A1")
            ]
        ),
        state_store=types.SimpleNamespace(
            get_positions=lambda _acct: [
                types.SimpleNamespace(
                    symbol="BANKNIFTY24FEB2661200CE",
                    quantity=-60,  # two lots currently open
                )
            ]
        ),
    )

    monkeypatch.setattr(mod, "place_order_via_bridge", fake_place_order_via_bridge)
    monkeypatch.setattr(mod, "_get_hub_runtime", lambda: runtime)

    strategy._exit_position(reason="EOD")

    assert len(calls) == 1


def test_ema20_entry_carries_live_strategy_context(monkeypatch):
    mod, strategy = _make_strategy(monkeypatch, require_rsi_falling="0")
    calls = _patch_bridge(monkeypatch, mod)

    candle = _make_candle(datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc), 90.0)
    strategy.on_bar(
        "NG_FUT",
        300,
        candle,
        {"ema_20": 100.0, "atr": 1.0, "rsi": 50.0},
    )

    assert len(calls) == 1
    order_req = calls[0]["order_req"]
    assert order_req.position_label == "NG_ATM_CE_100"
    ctx = order_req.strategy_context
    # Legacy entry context fields are unchanged when profit-booking enhancements
    # are disabled (PHX#182/#183/#184 default = off).
    assert ctx["sl_pct"] == pytest.approx(0.30)
    assert ctx["tp_pct"] == pytest.approx(0.30)
    assert ctx["trail_buffer_pct"] == pytest.approx(0.0)
    assert ctx["trail_trigger_pct"] is None
    assert ctx["managed_exit_mode"] == "strategy"
    assert ctx["broker_brackets_enabled"] is False
    # New keys default to disabled values.
    assert ctx["tp1_pct"] is None
    assert ctx["tp1_qty_pct"] == pytest.approx(0.0)
    assert ctx["giveback_pct"] is None
    assert ctx["giveback_arm_pct"] is None
    assert ctx["decay_tighten_minutes_before_eod"] is None


def test_ema20_exit_timeout_clears_local_position_when_broker_state_is_fresh_and_flat(
    monkeypatch,
):
    mod, strategy = _make_strategy(monkeypatch, require_rsi_falling="0")
    strategy.position = mod.Ema20Position(
        option_label="NG_ATM_CE_100",
        broker_symbol="NATURALGAS20FEB26100CE",
        exchange="MCX",
        symbol_token="123",
        qty=1,
        requested_lots=1,
        lot_size=1,
        broker_qty=1,
        entry_price=100.0,
        sl_price=110.0,
        tp_price=90.0,
        best_price=100.0,
        trail_active=False,
        entry_time=datetime.now(timezone.utc),
    )

    def _raise_timeout(**_kwargs):
        raise TimeoutError("timed out")

    runtime = types.SimpleNamespace(
        routing_table=types.SimpleNamespace(
            get_routes_for_strategy=lambda _sid: [
                types.SimpleNamespace(broker_account_id="A1")
            ]
        ),
        state_store=types.SimpleNamespace(
            get_positions_status=lambda _acct: {
                "status": "OK",
                "last_ok_ts": datetime.now(timezone.utc).isoformat(),
            },
            get_positions=lambda _acct: [],
        ),
    )

    monkeypatch.setattr(mod, "place_order_via_bridge", _raise_timeout)
    monkeypatch.setattr(mod, "_get_hub_runtime", lambda: runtime)

    strategy._exit_position(reason="TP")

    assert strategy.position is None
    assert strategy._exit_failure_count == 0
    assert strategy._next_exit_retry_mono == 0.0


def test_ema20_exit_treats_error_status_as_failed_retryable(monkeypatch):
    mod, strategy = _make_strategy(monkeypatch, require_rsi_falling="0")
    strategy.position = mod.Ema20Position(
        option_label="NG_ATM_CE_100",
        broker_symbol="NATURALGAS20FEB26100CE",
        exchange="MCX",
        symbol_token="123",
        qty=1,
        requested_lots=1,
        lot_size=1,
        broker_qty=1,
        entry_price=100.0,
        sl_price=110.0,
        tp_price=90.0,
        best_price=100.0,
        trail_active=False,
        entry_time=datetime.now(timezone.utc),
    )

    def _error_response(**_kwargs):
        return OrderResponse(
            broker_order_id="",
            status="ERROR",
            message="timed out",
        )

    monkeypatch.setattr(mod, "place_order_via_bridge", _error_response)

    strategy._exit_position(reason="TP")

    assert strategy.position is not None
    assert strategy._exit_failure_count == 1


@pytest.mark.parametrize("mode", ["SHADOW", "LIVE"])
@pytest.mark.parametrize("price,tag", [(89.0, "EMA20_EXIT_TP"), (116.0, "EMA20_EXIT_SL")])
def test_ema20_rehydrates_restored_position_and_exits_after_restart(monkeypatch, mode, price, tag):
    risk_manager = _make_restored_risk_manager(entry_price=100.0)
    risk_manager.current_trade_mode = mode
    risk_manager.open_positions = dict(risk_manager.restored_positions)
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        risk_manager=risk_manager,
        sl_pct=0.15,
        tp_pct=0.10,
        trail_buffer_pct=0.10,
        trail_trigger_pct=0.20,
    )
    calls = _patch_bridge(monkeypatch, mod)

    assert strategy.position is not None
    assert strategy.position.option_label == "NG_ATM_CE_100"
    assert strategy.position.entry_price == pytest.approx(100.0)
    assert strategy.position.sl_price == pytest.approx(115.0)
    assert strategy.position.tp_price == pytest.approx(90.0)

    strategy.on_tick("NG_ATM_CE_100", price)

    assert strategy.position is None
    assert len(calls) == 1
    assert calls[0]["order_req"].tag == tag
    assert calls[0]["order_req"].quantity == 1
    assert calls[0]["order_req"].symbol == "NATURALGAS20FEB26100CE"


def test_ema20_restore_ignores_broker_sync_markers_without_warning(monkeypatch, caplog):
    risk_manager = _make_restored_risk_manager(strategy_name="broker_sync")
    caplog.set_level("WARNING")

    _mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        risk_manager=risk_manager,
    )

    assert strategy.position is None
    assert "Unknown strategy name 'broker_sync'" not in caplog.text


def test_ema20_rehydrated_position_trailing_activates_only_after_threshold(monkeypatch):
    risk_manager = _make_restored_risk_manager(entry_price=100.0, tp_pct=0.30)
    mod, strategy = _make_strategy(
        monkeypatch,
        require_rsi_falling="0",
        risk_manager=risk_manager,
        sl_pct=0.15,
        tp_pct=0.30,
        trail_buffer_pct=0.10,
        trail_trigger_pct=0.20,
    )
    calls = _patch_bridge(monkeypatch, mod)

    assert strategy.position is not None

    strategy.on_tick("NG_ATM_CE_100", 85.0)

    assert strategy.position is not None
    assert strategy.position.trail_active is False
    assert strategy.position.sl_price == pytest.approx(115.0)

    strategy.on_tick("NG_ATM_CE_100", 79.0)

    assert strategy.position is not None
    assert strategy.position.trail_active is True
    assert strategy.position.best_price == pytest.approx(79.0)
    assert strategy.position.sl_price == pytest.approx(86.9)

    strategy.on_tick("NG_ATM_CE_100", 82.0)

    assert strategy.position is not None
    assert strategy.position.best_price == pytest.approx(79.0)
    assert strategy.position.sl_price == pytest.approx(86.9)
    assert calls == []

    strategy.on_tick("NG_ATM_CE_100", 87.0)

    assert strategy.position is None
    assert len(calls) == 1
    assert calls[0]["order_req"].tag == "EMA20_EXIT_TRAIL"
