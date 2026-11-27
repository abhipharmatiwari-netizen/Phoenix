from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from app.brokers.base import Position, ProductType
from app.core.dashboard_bus import DashboardBus
from app.data.state_store import StateStore
from app.runners import stream_position_quotes as quotes


@pytest.mark.parametrize(
    "label,held_symbol,next_symbol,exchange,exchange_type,quantity",
    [
        (
            "NG_ATM_CE_325",
            "NATURALGAS23DEC26325CE",
            "NATURALGAS22JAN27325CE",
            "MCX",
            5,
            -1250,
        ),
        (
            "NIFTY_ATM_CE_25750",
            "NIFTY17NOV2625750CE",
            "NIFTY24NOV2625750CE",
            "NFO",
            2,
            65,
        ),
        (
            "BANKNIFTY_ATM_PE_54000",
            "BANKNIFTY24NOV2654000PE",
            "BANKNIFTY29DEC2654000PE",
            "NFO",
            2,
            -30,
        ),
    ],
)
def test_hub_position_quote_survives_atm_refresh_and_is_removed_when_flat(
    label,
    held_symbol,
    next_symbol,
    exchange,
    exchange_type,
    quantity,
):
    state = StateStore()
    state.set_positions(
        "A1", [Position(held_symbol, quantity, 25.75, ProductType.INTRADAY)]
    )
    state.set_positions(
        "A2", [Position(held_symbol, -quantity, 25.75, ProductType.INTRADAY)]
    )
    runtime = SimpleNamespace(
        hub=SimpleNamespace(list_runner_ids=lambda: ["A1", "A2"]),
        state_store=state,
        order_lifecycle=None,
    )
    old = {
        label: {
            "symbol": held_symbol,
            "token": "101",
            "exchange": exchange,
            "exchangeType": exchange_type,
        }
    }
    active = {
        label: {
            "symbol": next_symbol,
            "token": "102",
            "exchange": exchange,
            "exchangeType": exchange_type,
        }
    }
    incoming_labels = {"102": label}
    incoming_tokens = [{"exchangeType": exchange_type, "tokens": ["102"]}]
    bus = DashboardBus()
    mark_time = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    bus.set_instrument_meta(old)
    bus.record_tick(label, 26.15, mark_time)

    def refresh(previous):
        return quotes.retain_position_quotes(
            symbols=quotes.hub_position_symbols(runtime),
            active_meta=active,
            previous_meta=previous,
            token_labels=incoming_labels,
            token_list=incoming_tokens,
        )

    held, labels, subscriptions = refresh(old)
    assert labels == {"101": held_symbol, "102": label}
    assert subscriptions == [{"exchangeType": exchange_type, "tokens": ["101", "102"]}]
    assert held[held_symbol]["kind"] == "POSITION_QUOTE"
    assert list(active) == [label]
    bus.set_instrument_meta(active | held)
    assert bus.get_last_tick_for_instrument(symbol=held_symbol)["ts"] == mark_time
    assert bus.get_last_price_for_instrument(symbol=next_symbol) is None
    bus.record_tick(labels["101"], 27.15, mark_time + timedelta(seconds=1))
    bus.record_tick(labels["102"], 23.85, mark_time + timedelta(seconds=1))
    assert bus.get_last_price_for_instrument(symbol=held_symbol) == 27.15
    assert bus.get_last_price_for_instrument(symbol=next_symbol) == 23.85

    state.set_positions("A1", [])
    assert refresh(active | held)[0] == held
    state.set_positions("A2", [Position(held_symbol, 0, 25.75, ProductType.INTRADAY)])
    released, labels, subscriptions = refresh(active | held)
    assert (released, labels, subscriptions) == ({}, incoming_labels, incoming_tokens)
    bus.set_instrument_meta(active)
    assert bus.get_last_price(held_symbol) is None


def test_positions_outside_the_startup_universe_resolve_from_cached_scrip_master(
    monkeypatch,
):
    held_symbol = "NATURALGAS23DEC26325CE"
    ambiguous_symbol = "NIFTY24NOV2625750CE"
    master = pd.DataFrame(
        [
            {"symbol": held_symbol, "token": 101, "exch_seg": "MCX"},
            {"symbol": ambiguous_symbol, "token": 201, "exch_seg": "NFO"},
            {"symbol": ambiguous_symbol, "token": 202, "exch_seg": "NFO"},
            {"symbol": "NATURALGAS23DEC26330CE", "token": 102, "exch_seg": "MCX"},
        ]
    )
    monkeypatch.setattr(quotes, "get_cached_scrip_master", lambda: master)
    held, labels, subscriptions = quotes.retain_position_quotes(
        symbols={held_symbol, ambiguous_symbol},
        active_meta={},
        previous_meta={},
        token_labels={},
        token_list=[],
    )
    assert set(held) == {held_symbol}
    assert labels == {"101": held_symbol}
    assert subscriptions == [{"exchangeType": 5, "tokens": ["101"]}]


def test_held_strike_still_in_the_new_universe_uses_the_new_label():
    symbol = "NIFTY24NOV2625750CE"
    active = {
        "NIFTY_OTM_CE_25750": {"symbol": symbol, "token": "101", "exchangeType": 2}
    }
    held, labels, subscriptions = quotes.retain_position_quotes(
        symbols={symbol},
        active_meta=active,
        previous_meta={},
        token_labels={"101": "NIFTY_OTM_CE_25750"},
        token_list=[{"exchangeType": 2, "tokens": ["101"]}],
    )
    assert held == {}
    assert labels == {"101": "NIFTY_OTM_CE_25750"}
    assert subscriptions == [{"exchangeType": 2, "tokens": ["101"]}]
