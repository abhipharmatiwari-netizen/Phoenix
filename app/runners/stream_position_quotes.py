"""Keep exact hub position contracts in the stream as the trading universe rotates."""

import logging
from collections.abc import Iterable
from typing import Any

from app.core.instruments_resolver import get_cached_scrip_master
from app.core.underlyings import canonical_underlying_key
from app.core.universe_builder import (
    EX_BSE_FO,
    EX_MCX_FO,
    EX_NSE_FO,
    normalize_historical_exchange,
)

logger = logging.getLogger(__name__)


def held_tick_label(strategy: Any, meta: dict[str, Any]) -> str | None:
    """Match a held contract even when its moneyness label has changed."""
    state = getattr(strategy, "state", None)
    position = getattr(state, "position", None)
    if position is True:  # The reversion writer keeps the identity on its state.
        position = state
    positions = [position] if position else (getattr(strategy, "open_legs", {}) or {}).values()
    for held in positions:
        symbol = getattr(held, "broker_symbol", None)
        token = getattr(held, "symbol_token", None)
        if not symbol or symbol != (meta.get("symbol") or meta.get("tradingsymbol")):
            continue
        if token and str(token) != str(meta.get("token")):
            continue
        return getattr(held, "option_label", None) or held.label
    return None


def hub_position_symbols(runtime: Any) -> set[str]:
    """Read the last broker position snapshot, plus entries awaiting the next sync."""
    symbols = {
        position.symbol.strip().upper()
        for account_id in runtime.hub.list_runner_ids()
        for position in runtime.state_store.get_positions(account_id)
        if position.quantity and position.symbol
    }
    if runtime.order_lifecycle is not None:
        symbols.update(runtime.order_lifecycle.position_quote_symbols())
    return symbols


def _scrip_quote_meta(symbols: set[str]) -> Iterable[dict[str, Any]]:
    master = get_cached_scrip_master()
    if master is None:
        return
    matched = master.loc[
        master["symbol"].isin(symbols), ["symbol", "token", "exch_seg"]
    ]
    exchange_types = {"NFO": EX_NSE_FO, "BFO": EX_BSE_FO, "MCX": EX_MCX_FO}
    for symbol, rows in matched.groupby("symbol", sort=False):
        contracts = {
            (normalize_historical_exchange(exchange), str(token))
            for token, exchange in rows[["token", "exch_seg"]].itertuples(
                index=False, name=None
            )
            if str(token).isdigit() and int(token) > 0
        }
        if len(contracts) != 1:
            continue
        exchange, token = contracts.pop()
        if exchange in exchange_types:
            yield {
                "symbol": symbol,
                "token": token,
                "exchange": exchange,
                "exchangeType": exchange_types[exchange],
            }


def retain_position_quotes(
    *,
    symbols: set[str],
    active_meta: dict[str, dict[str, Any]],
    previous_meta: dict[str, dict[str, Any]],
    token_labels: dict[str, str],
    token_list: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, str], list[dict[str, Any]]]:
    """Add out-of-universe contracts to quote subscriptions without adding entry candidates."""
    active_symbols = {
        str(meta.get("symbol") or "").strip().upper() for meta in active_meta.values()
    }
    held_symbols = symbols - active_symbols
    if not held_symbols:
        return {}, token_labels, token_list

    known = {
        str(meta.get("symbol") or "").strip().upper(): meta
        for meta in previous_meta.values()
        if meta.get("token") and meta.get("exchangeType") is not None
    }
    unresolved = held_symbols - known.keys()
    if unresolved:
        known.update((meta["symbol"], meta) for meta in _scrip_quote_meta(unresolved))

    held_meta: dict[str, dict[str, Any]] = {}
    labels = dict(token_labels)
    tokens = {entry["exchangeType"]: list(entry["tokens"]) for entry in token_list}
    assigned_tokens = {str(meta.get("token")) for meta in active_meta.values()}
    for symbol in sorted(held_symbols):
        meta = known.get(symbol)
        if meta is None or symbol in active_meta:
            continue
        token = str(meta["token"])
        if token in assigned_tokens:
            continue
        label = labels.get(token, symbol)
        if label in active_meta or label in held_meta:
            label = symbol
        exchange_tokens = tokens.setdefault(meta["exchangeType"], [])
        if token not in exchange_tokens:
            exchange_tokens.append(token)
        assigned_tokens.add(token)
        labels[token] = label
        held_meta[label] = {
            **meta,
            "label": label,
            "symbol": symbol,
            "token": token,
            "kind": "POSITION_QUOTE",
            "underlying": canonical_underlying_key(symbol),
        }
    if len(held_meta) != len(held_symbols):
        logger.warning(
            "Unable to resolve %d open contracts for quote subscriptions",
            len(held_symbols) - len(held_meta),
        )
    return (
        held_meta,
        labels,
        [
            {"exchangeType": exchange_type, "tokens": sorted(group)}
            for exchange_type, group in tokens.items()
        ],
    )
