"""Read-only December incident export. Caller supplies a read-only psycopg connection."""

import csv
import re
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

FILLS = """
SELECT r.trade_time, r.side, r.symbol, r.qty, r.price, r.realized_pnl, r.fees,
       r.strategy_id, o.strategy_id, o.ownership_strategy_id,
       o.order_request_json->>'exit_reason', o.order_request_json->>'position_ownership_bypass',
       o.status, r.trade_id=m.broker_order_id, r.virtual, r.execution_mode,
       o.order_request_json->>'purpose', o.order_request_json->>'quantity',
       o.order_request_json->'strategy_context'->>'sl_pct', o.created_at,
       o.order_request_json->>'symbol', o.order_request_json->>'side'
FROM public.trades r
LEFT JOIN public.order_submission_outbox o
  ON (r.tenant_id,r.broker_account_id,r.trade_id)=(o.tenant_id,o.broker_account_id,o.broker_order_id)
LEFT JOIN public.trade_processed_markers m
  ON (r.tenant_id,r.broker_account_id,r.trade_id)=(m.tenant_id,m.broker_account_id,m.broker_order_id)
WHERE r.tenant_id=%s AND r.broker_account_id=%s
  AND r.trade_time BETWEEN '2026-12-21 09:00:00+05:30' AND '2026-12-24 15:30:00+05:30'
ORDER BY r.trade_time
"""

BARS = """
SELECT ts_start, ts_end, l, h, c FROM public.indicator_bars
WHERE label=ANY(%s) AND timeframe_seconds=30
  AND ts_start >= %s AND ts_start < %s AND ts_end > %s AND ts_end < %s
ORDER BY ts_end
"""


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def paise(value):
    raw = Decimal(str(value)) * 100
    require(abs(raw - round(raw)) < Decimal("0.001"), "fractional paise")
    return round(raw)


def snapshot(db, tenant, account, target):
    require(db.execute("SHOW transaction_read_only").fetchone()[0] == "on", "read-only transaction required")
    rows = db.execute(FILLS, (tenant, account)).fetchall()
    require(len(rows) == 112 and len({r[0] for r in rows}) == 112, "missing or duplicate fills")
    active = {}
    tape = []
    for (ts, side, symbol, qty, price, delta, fees, strategy, actor, owner, reason, bypass, status,
         marked, virtual, mode, purpose, units, stop, submitted, request_symbol, request_side) in rows:
        match = re.fullmatch(r"(BANKNIFTY29|NIFTY22)DEC26(\d{5})CE", symbol)
        require(match and marked and virtual and mode == "SHADOW" and status == "TERMINAL_FILL",
                "unexpected contract or unverified virtual fill")
        require(strategy == owner == "ema20_strategy" and qty == int(units) > 0 and fees == 0
                and request_symbol == symbol and request_side == side and submitted <= ts,
                "fill request mismatch")
        ts = ts.astimezone(IST)
        if side == "SELL":
            require(symbol not in active and purpose == "ENTRY" and delta == 0 and stop
                    and reason is None, "unexpected entry")
            active[symbol] = ts, qty, paise(price)
            event = "entry"
        else:
            require(side == "BUY" and purpose == "EXIT" and symbol in active, "unexpected exit")
            start, held, basis = active.pop(symbol)
            require(start.date() == ts.date() and qty == held and (basis - paise(price)) * qty == paise(delta),
                    "quantity or realization mismatch")
            event = {None: "unlabelled", "position_giveback_breach": "trailing",
                     "EOD": "EOD", "SL": "SL", "TP": "TP"}[reason]
            labels = [f"{match[1][:-2]}_{role}_CE_{match[2]}" for role in ("ATM", "ITM", "OTM")]
            seen = set()
            for left, right, low, high, close in db.execute(
                BARS, (labels, start - timedelta(seconds=30), ts, start, ts)
            ):
                require(right - left == timedelta(seconds=30) and low > 0 and low <= close <= high,
                        "invalid candle")
                bar = (right.astimezone(IST), symbol, "bar", paise(close), "", "", "", "",
                       paise(low), paise(high))
                if bar not in seen:
                    tape.append(bar)
                    seen.add(bar)
            require(len({b[0] for b in seen}) == len(seen), "conflicting strike aliases")
        trailing = event == "trailing"
        require(actor == ("system::position_trailing_lock" if trailing else owner)
                and bypass == ("true" if trailing else "false"), "unexpected exit authority")
        tape.append((ts, symbol, event, paise(price), int(qty), paise(delta),
                     paise(stop) if stop else "", submitted.astimezone(IST).time(), "", ""))
    require(not active, "open position at end")
    writer = csv.writer(target, lineterminator="\n")
    writer.writerow("ist,contract,event,price_paise,units,realized_paise,stop_pct,submitted_ist,low,high".split(","))
    for ts, *fields in sorted(tape):
        writer.writerow([ts.replace(tzinfo=None).isoformat(), *fields])
