# Index strategy rotation in SHADOW

29 December 2026, IST. Local Docker Desktop deployment. These are offline simulated results in rupees.

The strongest later-period result from the earlier-only search was **BANKNIFTY delta_strangle**. The NIFTY put buyer and put writer both lost money across the full history at both execution timings. The SHADOW profile includes them for observation. No SENSEX market history was available. Its settings copy the BANKNIFTY candidate provisionally.

## Entry selection

[SHADOW configuration](../../app/config/strategy_shadow.yaml) · [Selected profiles and evidence](SHADOW-rotation-selected-2026-12-29.csv) · [Earlier-only selection](SHADOW-rotation-frozen-2026-12-29.csv)

The SHADOW overlay sets `PHOENIX_SHADOW_ROTATION=true`. It requires PostgreSQL, Hub authority and automatic selection. The shared LIVE profile keeps its EMA20-only allow lists. Hub routes come from the account's PostgreSQL `strategy_configs` rows. These flags persist on the account across restarts and must be reviewed before any future mode change.

Each index uses its own one-minute context. The classifier normally confirms a change across three bars and enters NO_TRADE immediately on missing inputs. There is no extra selector hold. Entry permission expires after 90 seconds without a fresh selector bar. The list below controls entry eligibility. Each strategy must still satisfy its trigger, quote availability, trading window and Hub risk checks.

| Regime | Eligible strategies |
| --- | --- |
| TRENDING_UP | exclusive_nifty_ce_buy, put_reversion_writer |
| TRENDING_DOWN | put_momentum_scalper |
| NORMAL or direction unresolved TRENDING | ema20_strategy, put_reversion_writer |
| CHOPPY | delta_strangle |
| HIGH_VOL or NO_TRADE | None |

The runner keeps delivering ticks and bars for history and exit management through selector changes. It cancels pending CE entries on deselection. EMA20, momentum and CE also use their built-in adaptive policies. Delta and reversion use the common selector. The CE implementation accepts the instrument from the runner despite its historical name.

The one-minute replay classified the following numbers of completed bars. A date starts with a cold classifier in this replay. The running service can warm up from earlier PostgreSQL bars. SENSEX began collecting data on 29 December and stays in NO_TRADE during initial indicator warmup.

| Index | Up | Down | Direction unresolved | Normal | Choppy | High volatility | No trade |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| NIFTY | 1,146 | 1,084 | 34 | 2,172 | 2,179 | 30 | 524 |
| BANKNIFTY | 1,175 | 1,046 | 23 | 1,819 | 2,477 | 60 | 561 |

The instrument master also lists NIFTYNXT50, NIFTYFPI and SENSEX50. Matching by prefix mixed their strike intervals into the index ladders. This caused repeated subscriptions to the same contract under different labels. The SHADOW overlay now filters by exact underlying before choosing expiry and counts only distinct strikes with both rights listed. Historical gaps remain in the replay.

The one-lot trade cap stays in place. In a SHADOW process with a SHADOW runner, the second short put of a strangle may bring exposure to two lots when the matching one-lot virtual short call is present. The orders are sequential. If the put is explicitly rejected, the strategy requests an exit for the call. A transport exception can still leave uncertain order status requiring reconciliation. The strategy uses the second available OTM strike on each side. No Greek was inferred.

## Deployment checks

The local 09:27 IST startup snapshot (`bd18e71250a7`) lists five strategies on each of the three indexes, zero unroutable strategies and no EMA20 bypass. PostgreSQL showed one active SHADOW runner with all five routes enabled. The readiness endpoint reported ready. The 30-second bar ending at 09:29 showed both ATM contracts, two ITM contracts and ten OTM strikes on each side for each index.

At 09:20 the selector had assigned the strangle to both NIFTY and BANKNIFTY. At 09:29 the service showed CHOPPY for NIFTY and NORMAL for BANKNIFTY, making EMA20 and the put writer eligible on BANKNIFTY. SENSEX had ten one-minute bars and no ADX, EMA20 or ATR yet.

At 09:30 the running selector switched NIFTY and BANKNIFTY to HIGH_VOL and blocked fresh entries on both. SENSEX remained in NO_TRADE. The session probe showed zero orders, positions or trades. The [rotation tests](../../tests/integration/test_shadow_rotation.py) exercise changes of direction, confirmation delays, missing data, rejection handling and virtual lot limits.

## Data and method

The pre-open, read-only repeatable-read PostgreSQL export covered all retained dates for the three indexes. There were 21 sessions each for BANKNIFTY and NIFTY from 26 November through 28 December 2026. There were 643,993 thirty-second CE and PE marks and no option-chain snapshots. NIFTY had no labeled ATM quotes on 23, 24 or 28 December. Its EMA20 replay required an ATM call. Other directional entries use observed strikes near spot. Fills without price paths cannot reconstruct hypothetical entries. Only EMA20 and external fills were present in the ledger.

The [exporter](../../scripts/replay/switch_history.py) reads every index timeframe and the finest option interval. The [sweep](../../scripts/replay/switch_sweep.py) evaluates 16,335 settings per instrument, comprising 4,608 EMA20, 2,916 CE buy, 2,187 put momentum, 4,374 reversion and 2,250 strangle combinations. Inputs include timing, trend and momentum filters, volatility, strike distance, stops, targets, trails and time limits as applicable. It compares execution at the observed close and one 30-second slot later, follows the same strike across label changes and charges one premium point plus ₹40 per round trip per leg. No missing quote is filled with a synthetic price.

The retrospective rank favors fully priced exits, activity up to four earlier dates, later participation, and gains in both windows under both timings. It then prefers no gaps over 120 seconds and ranks the worse timing after removing its best day and deducting ₹250 per gap-affected leg. The earlier-only comparison freezes candidates through 18 December, targeting five active dates before the gap and profit checks. The last five dates serve as a chronological comparison. The expanded grid and ranking were developed while examining this history. Prospective evaluation is still needed.

## Replay results

Each pair is the close estimate followed by the delayed estimate. The first column uses the selected SHADOW profile retrospectively. The last column uses a separate earlier-only choice on 21–28 December. A missing exit makes the corresponding aggregate indeterminate.

| Index | Strategy | Selected profile, all dates | Earlier-only choice, later dates |
| --- | --- | ---: | ---: |
| NIFTY | EMA20 | 4,265 / 3,282 | No trades |
| NIFTY | CE buy | 2,306 / 2,143 | −1,223 / −440 |
| NIFTY | Put momentum | −117 / −62 | −89 / 344 |
| NIFTY | Put reversion | −590 / −382 | −239 / −324 |
| NIFTY | Strangle | 5,415 / 8,194 | −1,986 / unresolved |
| BANKNIFTY | EMA20 | 30,529 / 30,550 | 1,167 / −1,484 |
| BANKNIFTY | CE buy | 2,692 / 1,607 | −1,004 / −838 |
| BANKNIFTY | Put momentum | 578 / 341 | 146 / 638 |
| BANKNIFTY | Put reversion | 741 / 1,119 | 2,007 / 2,115 |
| BANKNIFTY | Strangle | 18,206 / 17,098 | 7,094 / 5,906 |

BANKNIFTY EMA20 crossed ten long gaps per timing. The NIFTY EMA20 and CE buy candidates each crossed one. The put strategies produced only one or two active dates each in the later period. The CSV fields ending in 0 or 1 correspond to the two timings. Check `missing` before using any `net` value, which sums only resolved sessions.

These simulations isolate each strategy. They model the main gates with the production regime classifier and selected signal functions. They approximate timing, option availability, stops, session resets and latency. They omit portfolio contention, tick-by-tick execution, some adaptive vetoes, account-level trailing protection and actual spreads. The records lack contract expiry continuity. Do not sum the rows into a portfolio return.

## Reproduction

The ignored snapshot is `.artifacts/switch_history.bars`. Its SHA-256 is `a2ca2f2eb9f52589f650fa409fa817c0bd164bf52d4fb5ad3385b546fac704da`. The following command regenerates the grids and both selections from that snapshot.

```powershell
python -m scripts.replay.switch_sweep .artifacts/switch_history.bars .artifacts/switch_final
```

For a fresh export, pass a read-only repeatable-read PostgreSQL connection to `scripts.replay.switch_history.export` and save the yielded ASCII records one per line. New sessions will change both rankings. The sweep does not write settings or submit orders.
