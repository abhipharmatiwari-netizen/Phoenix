"""Stream a repeatable read of all index signals and the finest retained CE/PE marks."""

import base64
import json
import zlib
from zoneinfo import ZoneInfo


def export(db):
    if db.execute("show transaction_read_only").fetchone()[0] != "on":
        raise ValueError("Read-only PostgreSQL transaction required")
    if db.execute("show transaction_isolation").fetchone()[0] != "repeatable read":
        raise ValueError("Repeatable read required")
    tz = ZoneInfo("Asia/Kolkata")
    with db.cursor(name="switch_history") as cur:
        cur.execute("""
            SELECT ts_start, ts_end, label, timeframe_seconds, c,
                   CASE WHEN label IN ('NIFTY_IDX','BANKNIFTY_IDX','SENSEX_IDX')
                   THEN ARRAY[o,h,l,atr,rsi,adx,plus_di,minus_di,ema_20,ema_50,macd_hist,macd,macd_signal]
                   END
            FROM indicator_bars
            WHERE label IN ('NIFTY_IDX','BANKNIFTY_IDX','SENSEX_IDX')
               OR (timeframe_seconds=30 AND label ~ '^(NIFTY|BANKNIFTY|SENSEX)_(OTM|ATM|ITM)_(CE|PE)_[0-9]+$')
            ORDER BY ts_end,label,timeframe_seconds
        """)
        day, data = None, {}
        for start, end, label, tf, close, values in cur:
            local = end.astimezone(tz)
            if local.date() != day:
                if data:
                    yield encode(day, data)
                day, data = local.date(), {}
            i = local.hour * 120 + local.minute * 2 + local.second // 30
            if local.second % 30 or local.microsecond:
                raise ValueError("Non-aligned close")
            rows = data.setdefault(label.split("_")[0], {"index": [], "options": []})
            span = int((end - start).total_seconds())
            if values is not None:
                rows["index"].append([i, tf, span, float(close),
                                      *[None if x is None else float(x) for x in values]])
            else:
                _, money, right, strike = label.split("_")
                rows["options"].append([i, money, right, int(strike), float(close), span])
        if data:
            yield encode(day, data)


def encode(day, data):
    raw = json.dumps([day.isoformat(), data], separators=(",", ":"), allow_nan=False).encode()
    return base64.b64encode(zlib.compress(raw)).decode("ascii")


def read(path):
    with open(path, encoding="ascii") as stream:
        for line in stream:
            yield json.loads(zlib.decompress(base64.b64decode(line.strip(), validate=True)))
