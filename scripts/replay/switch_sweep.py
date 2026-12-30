"""Offline parameter search. Use no broker, network, account state or order sink."""

from __future__ import annotations

import argparse
import csv
import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import product
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import patch

from app.core.indicators_engine import Candle
from app.strategies.adaptive import MarketContextBuilder, RegimeClassifier
from app.strategies.exclusive_nifty_ce_buy import ExclusiveNiftyCeBuyStrategy
from app.strategies.put_momentum_scalper import PutMomentumScalperStrategy
from app.strategies.put_reversion_writer import PutReversionWriterStrategy
from scripts.replay.switch_history import read

EMA = "ema20_strategy"
CE = "exclusive_nifty_ce_buy"
MOM = "put_momentum_scalper"
REV = "put_reversion_writer"
DELTA = "delta_strangle"
REGIMES = {
    EMA: {"NORMAL", "TRENDING"},
    CE: {"TRENDING_UP"},
    MOM: {"TRENDING_DOWN"},
    REV: {"NORMAL", "TRENDING", "TRENDING_UP"},
    DELTA: {"CHOPPY"},
}
KEYS = "atr rsi adx plus_di minus_di ema_20 ema_50 macd_hist macd macd_signal".split()
LOTS = {"NIFTY": 65, "BANKNIFTY": 30, "SENSEX": 20}
IST = ZoneInfo("Asia/Kolkata")


def grid(strategy):
    # Entry filters and exit management are crossed independently.
    if strategy == EMA:
        return dict(min_adx=[14, 18, 22, 26], min_di_spread=[0, 3, 6, 9],
                    require_rsi_falling=[True, False], first=[585, 615, 645],
                    sl_pct=[.08, .12, .18, .24], tp_pct=[.12, .2, .3],
                    trail_trigger_pct=[.08, .15], trail_buffer_pct=[.03, .06])
    if strategy == CE:
        return dict(rsi_min=[45, 50, 55], rsi_max=[68, 75, 82], min_adx=[12, 18, 24],
                    macd_near=[0, .2, .5, 1.0], sl_atr=[1.2, 1.8, 2.4], tp_atr=[1.5, 2.5, 3.5],
                    vol_quantile=[.15, .35, .55])
    if strategy == MOM:
        return dict(lookback_breakdown_bars=[3, 5, 8], rsi_max=[40, 48, 55],
                    min_atr_ratio=[.0004, .0008, .0012], option_sl_pct=[.1, .16, .23],
                    final_tp_r=[1, 1.5, 2.5], max_bars_in_trade=[3, 6, 10], timeframe_seconds_5m=[60, 180, 300])
    if strategy == REV:
        return dict(support_lookback_bars=[4, 8, 16], breakdown_buffer_pct=[0, .0003, .0008],
                    rsi_recovery_level=[35, 42, 49], sl_pct=[.1, .16, .24],
                    tp_decay_pct=[.12, .22, .32], max_bars_in_trade=[3, 6, 10], otm_steps=[1, 2],
                    timeframe_seconds_5m=[60, 180, 300])
    return dict(first=[585, 615, 645, 675, 735, 795], sl_pct=[.1, .15, .2, .25, .3],
                tp_pct=[.1, .2, .3, .4, .5], otm_steps=[1, 2, 3, 5, 10], max_hold_minutes=[10, 20, 40])


def candidates(strategy):
    params = grid(strategy)
    for values in product(*params.values()):
        yield dict(zip(params, values))


class Day:
    def __init__(self, symbol, date, data):
        self.units = LOTS[symbol]
        self.symbol = symbol
        self.date = date
        self.bars = defaultdict(dict)
        self.marks = defaultdict(dict)
        self.strikes = defaultdict(list)
        self.otm = defaultdict(list)
        self.atm = {}
        self.regime = {}
        self.signals = defaultdict(list)
        self.cache = {}
        midnight = datetime.fromisoformat(date).replace(tzinfo=IST)
        for t, money, right, strike, price, span in data["options"]:
            if price <= 0:
                continue
            key = right, strike
            self.marks[key][t] = price
            if span != 30:
                continue
            self.strikes[t, right].append(strike)
            if money == "OTM":
                self.otm[t, right].append(strike)
            if money == "ATM":
                self.atm[t, right] = key
        for t, tf, span, close, o, h, low, *values in data["index"]:
            if tf != span:
                continue
            end = midnight + timedelta(seconds=t * 30)
            candle = Candle(end - timedelta(seconds=tf), end, o, h, low, close)
            self.bars[tf][t] = candle, dict(zip(KEYS, values))
        self.regimes()
        self.ema_signals()
        self.ce_signals()
        for tf in (60, 180, 300):
            self.put_signals(tf)
        for t in self.bars[60]:
            if self.regime[t] in REGIMES[DELTA] and t <= 1680:
                calls, puts = self.otm[t, "CE"], self.otm[t, "PE"]
                if calls and puts:
                    for n in (1, 2, 3, 5, 10):
                        if min(len(calls), len(puts)) >= n:
                            self.signals[DELTA, n].append((t, (("CE", sorted(calls)[n-1]),
                                                               ("PE", sorted(puts)[-n]))))

    def regimes(self):
        builder, classifier = MarketContextBuilder(), RegimeClassifier()
        for t, (c, ind) in self.bars[60].items():
            ctx = builder.build(candle=c, indicators=ind)
            self.regime[t] = classifier.update(ctx).value

    def selected(self, t, strategy):
        return self.regime.get(t - t % 2) in REGIMES[strategy]

    def nearest(self, t, right, spot, offset=0):
        strikes = sorted(set(self.strikes[t, right]))
        if not strikes:
            return None
        step = 50 if self.symbol == "NIFTY" else 100
        nearest = min(strikes, key=lambda k: abs(k - spot))
        if abs(nearest - spot) > step:
            return None
        target = nearest - step * offset
        return (right, target) if target in strikes else None

    def ema_signals(self):
        hist = {}
        for t, (c, ind) in self.bars[60].items():
            hist[t] = ind["rsi"]
            if not self.selected(t, EMA) or t > 1710:
                continue
            key = self.atm.get((t, "CE"))
            adx, plus, minus, ema = (ind[k] for k in ("adx", "plus_di", "minus_di", "ema_20"))
            if not key or None in (adx, plus, minus, ema) or plus >= minus or c.c >= ema:
                continue
            rsi = [hist.get(t - n) for n in (4, 2, 0)]
            falling = None not in rsi and rsi[0] > rsi[1] > rsi[2]
            self.signals[EMA].append((t, key, adx, minus - plus, falling))

    def strategy(self, cls, params):
        return cls({}, None, None, env_prefix=self.symbol + "_",
                   underlying_label=self.symbol + "_IDX", params=params)

    @patch("app.strategies.exclusive_nifty_ce_buy.build_exclusive_nifty_ce_indicator_store", return_value=None)
    def ce_signals(self, _store):
        # Exercise Phoenix's private EMA and rolling volatility logic directly.
        ce = self.strategy(ExclusiveNiftyCeBuyStrategy, dict(
            rsi_min=45, rsi_max=82, min_adx=12, min_di_spread=0, macd_near=1.,
            macd_hist_min=0, ema_atr_buffer=.05, vol_quantile=.15))
        self.private = {}
        for t, (c, ind) in self.bars[30].items():
            ce._update_buffers(c, ind)
            self.private[t] = ce._compute_ema(ce.buffers.closes, 20)
            if 1170 <= t <= 1740 and self.selected(t, CE):
                signal, _ = ce._compute_buy_signal(ind)
                if signal and ind["atr"] > 0:
                    key = self.nearest(t, "CE", c.c)
                    if key:
                        import numpy as np
                        q = max(x for x in (.15, .35, .55)
                                if ce.buffers.vol20[-1] >= np.quantile(ce.buffers.vol20, x))
                        self.signals[CE].append((t, key, ind["rsi"], ind["adx"],
                                                 ind["macd"] - ind["macd_signal"], q))
            ce.prev_macd, ce.prev_macd_signal = ind["macd"], ind["macd_signal"]

    def put_signals(self, tf):
        # Fill absent EMA50 series from consecutive closes only.
        last, size, avg = None, 0, None
        for t, (c, ind) in self.bars[tf].items():
            if last is None or last + tf // 30 != t:
                avg, size = c.c, 0
            last, size = t, size + 1
            avg += (c.c - avg) * 2 / 51
            if size >= 50 and ind["ema_50"] is None:
                ind["ema_50"] = avg
        # Intercept before contract lookup or order construction. No callbacks submit.
        for n in (3, 5, 8):
            mom = self.strategy(PutMomentumScalperStrategy, dict(
                timeframe_seconds_5m=tf, entry_start="09:30", entry_end="14:30", min_atr_ratio=.0004,
                rsi_min=15, rsi_max=55, rsi_falling_bars_required=1, lookback_breakdown_bars=n,
                trend_ema_tolerance_ratio=.0015))
            found = []
            mom._enter_position = lambda candle, ema, vwap: found.append(candle)
            for t, (c, ind) in self.bars[tf].items():
                mom.on_bar(mom.underlying_label, tf, c, ind)
                if found and found[-1] is c and self.selected(t, MOM):
                    key = self.nearest(t, "PE", c.c)
                    if key:
                        self.signals[MOM, tf, n].append((t, key, ind["rsi"], ind["atr"] / c.c))
                if t in self.bars[900]:
                    mom.on_bar(mom.underlying_label, 900, *self.bars[900][t])
        for n, buffer, recovery in product(*list(grid(REV).values())[:3]):
            rev = self.strategy(PutReversionWriterStrategy, dict(
                timeframe_seconds_5m=tf, support_lookback_bars=n, initial_window_bars=3, breakdown_buffer_pct=buffer,
                rsi_recovery_level=recovery, rsi_oversold_level=35,
                morning_entry_start="09:30", morning_entry_end="12:00",
                afternoon_entry_start="12:00", afternoon_entry_end="14:30"))
            found = []
            rev._enter_position = lambda candle: found.append(candle)
            for t, (c, ind) in self.bars[tf].items():
                rev.on_bar(rev.underlying_label, tf, c, ind)
                if found and found[-1] is c and self.selected(t, REV):
                    self.signals[REV, tf, n, buffer, recovery].append((t, c.c, rev.state.last_breakdown_low))

    def entries(self, strategy, p):
        if strategy == MOM:
            for t, key, rsi, atr in self.signals[MOM, p["timeframe_seconds_5m"], p["lookback_breakdown_bars"]]:
                if rsi <= p["rsi_max"] and atr >= p["min_atr_ratio"]:
                    yield t, (key,), 0
        elif strategy == REV:
            for t, spot, low in self.signals[REV, p["timeframe_seconds_5m"], p["support_lookback_bars"],
                                            p["breakdown_buffer_pct"], p["rsi_recovery_level"]]:
                key = self.nearest(t, "PE", spot, p["otm_steps"])
                if key:
                    yield t, (key,), low
        elif strategy == CE:
            for t, key, rsi, adx, div, q in self.signals[CE]:
                if (q >= p["vol_quantile"] and p["rsi_min"] < rsi < p["rsi_max"]
                        and adx >= p["min_adx"] and div > -p["macd_near"]):
                    yield t, (key,), 0
        elif strategy == DELTA:
            for t, keys in self.signals[DELTA, p["otm_steps"]]:
                if t >= p["first"] * 2:
                    yield t, keys, 0
        else:
            for t, key, adx, spread, falling in self.signals[EMA]:
                if (t - 2 >= 2 * p["first"] and adx >= p["min_adx"] and spread >= p["min_di_spread"]
                        and (falling or not p["require_rsi_falling"])):
                    yield t, (key,), 0

    def leg(self, strategy, key, t, delay, low, stop, target, trigger, buffer, bars, tf, hold):
        begin = t + delay
        marks = self.marks[key]
        entry = marks[begin]
        side = 1 if strategy in (CE, MOM) else -1
        last, best, failures = begin, entry, 0
        gap = False
        cutoff = {EMA: 1710, DELTA: 1830, CE: 1830, MOM: 1840, REV: 1830}[strategy]
        if strategy == DELTA:
            cutoff = min(cutoff, t + hold * 2)
        elapsed_bars = 0
        if strategy == CE:
            spot, ind = self.bars[30][t]
            atr = ind["atr"]
        due = None
        for i in range(begin + 1, 1861):
            mark = marks.get(i)
            if due is None:
                exit_now = i >= cutoff
                if strategy == CE and i in self.bars[30]:
                    c = self.bars[30][i][0]
                    avg = self.private[i]
                    if avg is not None:
                        failures = failures + 1 if c.c < avg - .1 * atr else 0
                        exit_now |= (c.low <= spot.c - stop * atr or c.h >= spot.c + target * atr
                                     or (c.h >= spot.c + .8 * atr and c.low < avg - .16 * atr)
                                     or failures >= 3)
                elif strategy != CE and mark is not None:
                    change = side * (mark - entry) / entry
                    exit_now |= change <= -stop or change >= target
                    if strategy == EMA:
                        best = min(best, mark)
                        exit_now |= best <= entry * (1 - trigger) and mark >= best * (1 + buffer)
                if strategy in (MOM, REV) and i in self.bars[tf]:
                    c, fields = self.bars[tf][i]
                    elapsed_bars += 1
                    exit_now |= elapsed_bars >= bars
                    if strategy == MOM:
                        exit_now |= c.c > self.bars[tf][t][0].h or (
                            fields["ema_20"] is not None and c.c > fields["ema_20"])
                    else:
                        exit_now |= c.c < low * .9985
                if exit_now:
                    due = i + delay
            if mark is not None:
                gap |= i - last > 4
                last = i
                if due is not None and i >= due:
                    return i, side * (mark - entry) * self.units, gap
        return None

    def simulate(self, strategy, p, delay):
        free, gross, legs, gaps, cooldown = 0, 0, 0, 0, {}
        stop = p.get("sl_pct", p.get("option_sl_pct", p.get("sl_atr")))
        target = p.get("tp_pct", p.get("tp_decay_pct", p.get("tp_atr", stop * p.get("final_tp_r", 0))))
        for t, keys, low in self.entries(strategy, p):
            if t <= free or t < cooldown.get(keys, 0) or any(t + delay not in self.marks[k] for k in keys):
                continue
            for key in keys:
                args = (strategy, key, t, delay, low, stop, target, p.get("trail_trigger_pct"),
                        p.get("trail_buffer_pct"), p.get("max_bars_in_trade"),
                        p.get("timeframe_seconds_5m"), p.get("max_hold_minutes"))
                if args not in self.cache:
                    self.cache[args] = self.leg(*args)
                result = self.cache[args]
                if result is None:
                    return None
                end, gain, gap = result
                free = max(end, free)
                gross += gain
                legs += 1
                gaps += int(gap)
            if strategy in (DELTA, CE) or gross - legs * (40 + self.units) <= -2500:
                break
            if strategy == EMA:
                cooldown[keys] = t + 10
        return round(gross - legs * (40 + self.units), 2), legs, gaps


def evaluate(days, strategy, p):
    result = {"symbol": days[0].symbol, "strategy": strategy, "params": json.dumps(p, sort_keys=True)}
    for delay in (0, 1):
        runs = [d.simulate(strategy, p, delay) for d in days]
        for split, rows in (("train", runs[:-5]), ("later", runs[-5:])):
            net = sum(r[0] for r in rows if r is not None)
            names = dict(net=round(net, 2), best=max([0] + [r[0] for r in rows if r]),
                         gaps=sum(r[2] for r in rows if r), missing=rows.count(None),
                         legs=sum(r[1] for r in rows if r), active=sum(bool(r and r[1]) for r in rows))
            result.update({f"{split}_{k}_{delay}": v for k, v in names.items()})
    return result


def rank(row):
    # No later observation participates in the choice. Prefer resolved exits,
    # then minimum activity, then profit without the best day across both timings.
    return (not any(row[f"train_missing_{d}"] for d in (0, 1)),
            min(5, row["train_active_0"], row["train_active_1"]),
            not any(row[f"train_gaps_{d}"] for d in (0, 1)),
            min(row[f"train_net_{d}"] - row[f"train_best_{d}"] - 250 * row[f"train_gaps_{d}"]
                for d in (0, 1)))


def full_rank(row):
    """Retrospective SHADOW candidates. Never use this as a holdout estimate."""
    windows = ("train", "later")
    def values(field):
        return [float(row[f"{s}_{field}_{d}"]) for s in windows for d in (0, 1)]
    return (
        not any(values("missing")),
        min(4, *values("active")[:2]),
        min(values("active")[2:]) > 0,
        min(values("net")) > 0,
        not any(values("gaps")),
        min(sum(float(row[f"{s}_net_{d}"]) - 250 * int(row[f"{s}_gaps_{d}"]) for s in windows)
            - max(float(row[f"{s}_best_{d}"]) for s in windows) for d in (0, 1)),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("history")
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    sessions = list(read(args.history))
    if len(sessions) < 6 or [d for d, _ in sessions] != sorted({d for d, _ in sessions}):
        raise ValueError("Need distinct chronological sessions")
    args.out.mkdir(exist_ok=True, parents=True)
    chosen, frozen = [], []
    for symbol in LOTS:
        days = [Day(symbol, date, data[symbol]) for date, data in sessions if symbol in data]
        if len(days) < 6:
            print(symbol, "insufficient history", len(days))
            continue
        print(symbol, len(days), Counter(r for day in days for r in day.regime.values()), flush=True)
        for name in REGIMES:
            rows = sorted((evaluate(days, name, p) for p in candidates(name)), key=rank, reverse=True)
            frozen.append(rows[0])
            chosen.append(max(rows, key=full_rank))
            print(name, len(rows), full_rank(chosen[-1]), chosen[-1], flush=True)
            with (args.out / f"{symbol}_{name}.csv").open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
    for filename, selection in (("selected.csv", chosen), ("frozen.csv", frozen)):
        if not selection:
            continue
        with (args.out / filename).open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(selection[0]))
            writer.writeheader()
            writer.writerows(selection)


if __name__ == "__main__":
    main()
