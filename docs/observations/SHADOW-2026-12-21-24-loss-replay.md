# EMA20 loss review for 21–24 December 2026 · #451

**Keep the deployed settings unchanged.** Three stops cost ₹11,622.75. Of this, ₹11,504.715 follows directly from the confirmed premiums, units and stop percentages. The combined excess beyond those levels was ₹118.035 before rounding. The two BANKNIFTY stops alone cost ₹10,267.50 on 22 December. A 30% premium stop on 30 units at ₹599.85 permits ₹5,398.65 loss before any gap. The position size and stop distance explain most of the loss. The evidence does not establish a missed earlier tick.

All 112 virtual fills reconcile to processed terminal requests owned by EMA20, with zero recorded fees and no overnight residual. The 45 trailing exits and one take-profit earned ₹24,048.75. Four drawdown covers lost ₹9,190.50 and three scheduled exits lost ₹3,787.50. With the three stops the total was −₹552.00. The 46 winners averaged ₹522.80 and the 10 losses averaged ₹2,460.08 in magnitude.

## What changed in the simulations

- At 15%, five earlier covers improved the fixed sequence to ₹5,625.25. Waiting one more price and applying the cost stress left ₹586.50. At 10%, two eventual winners became losses, including the ₹991.50 winner on 24 December. On that day the 10% screen lost ₹3,690 compared with ₹2,577 recorded. This small, selected sample cannot establish a deployable setting.
- The two BANKNIFTY sales in the final five minutes before 14:30 lost ₹3,325.50. The 14:05 entry on 24 December also lost ₹462 at the scheduled exit. All three remain in the comparison. The tape includes simultaneous holdings on 21 and 22 December and 31 same-day repeat sales of previously closed contracts. Each sale starts a new basis and quote history.
- Every candidate keeps the actual sales, later opportunities and original exit deadlines. A lower cap uses the first observed 30-second **close** at or above the premium threshold, including any overshoot. A delayed cover takes the next observed close or the original fill, whichever occurs first. A missing mark never triggers a synthetic fill. No new signals, replacement trades or post-exit prices were invented. Earlier exits could change every later decision.
- Amounts are rupees. Counts, losses, worst trade, net and peak-to-trough realized drawdown use chronological exits and a zero starting balance per row. Combined rows carry the balance across days. Fees in the stress are an illustrative ₹40 per round trip plus ₹1 adverse premium per unit on the cover. These assumptions affect reported net only.

## Recorded holds and the separate no-rearm scenario

| Dec | Actual trip IST | Total | Drawdown | Operator rearm IST |
| --- | --- | --- | --- | --- |
| 23 | 10:45:04 | 951.00 | 2,512.50 | 12:33:11 |
| 23 | 14:14:02 | 2,296.50 | 2,533.50 | 15:15:22 |
| 24 | 10:42:05 | −469.50 | 2,554.50 | 11:26:59 |
| 24 | 12:35:53 | −2,532.00 | 2,526.00 | 13:51:11 |

The [original review](SHADOW-Review-2026-12-21-to-24.md) supplies the operator times. Four outbox exits lacked a reason. Each matched a unique logged trip within one second before submission, the realized balance and a single open leg. No sale was submitted or filled during these holds. There was **no actual trip on 22 December**. The [paired production risk replay](SHADOW-2026-12-22-replay.md) found a retrospective ₹2,631 drawdown at 12:51:30 using closes, or ₹5,409 at 13:18:19 using fills alone.

The final table resets peaks each morning and runs without operator intervention. It independently applies the ₹10,000 daily loss and ₹2,500 drawdown checks to realized balances and complete sampled valuations. It blocks entries with missing marks or after the first trip, and covers open legs on the triggering close or next available price. Marked drawdown measures sampled total P&L. The simulation omits intrabar peaks and trip ticks, so it can miss the actual trips on 23–24 December. Original covers still bound the data. This is a sensitivity screen, not a forecast.

## Evidence and limitations

The [read-only exporter](../../scripts/replay/dec21_24_export.py) restricts the snapshot to the scoped virtual ledger, checked against the outbox and processed markers. The [sanitized tape](../../tests/integration/data/dec21_24_shadow.csv) uses trade timestamps in IST. Run `python -m scripts.replay.dec21_24_losses` to reproduce the tables. The 1,221 bars match underlying, strike and call type across ATM, ITM and OTM aliases. Labels omit expiry and token. They are price proxies. All 406 in-position closes on 22 December match the prior tape.

The exact exchange ticks, order book and intrabar chronology are unavailable. On 22 December the 61900 call has no closes between 12:47:30 and 12:50:00. On 23 December the 62300 call has none between 10:38:30 and 10:44:00. A 120-second limit prevents stale carry. The 12:48:01–12:48:28 trade on 23 December has no intervening bar.

Best and worst are sampled favorable and adverse P&L relative to entry, including zero at entry. They use closes, complete in-position candle extremes, decision and fill evidence, plus logged strategy favorable excursions where available. Partial entry candles contribute only their close. The 25550 call is NIFTY. All others are BANKNIFTY. Stop is the unrounded initial premium using 23% or 30%. No retained complete candle high established an earlier hard stop on the ten losses. Only the three SL rows have documented strategy breaches. For strategy exits, decision is the logged attribution premium and “By IST” is the outbox submission bound, truncated to milliseconds. For account exits, the logged floating loss and sole leg imply the decision premium at the trip. Gaps are per unit. Negative stop gaps mean the fill was below the hard stop.

## Loss worksheet

| Dec | Call | Sold IST | Basis × units | Best | Worst | Stop | Decision | By IST | Bought IST | Fill | Fill − stop | Fill − decision | P&L | Cause |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 21 | 25550CE | 12:39:01 | 89.70 × 65 | 474.50 | -1,355.25 | 110.33100 | 110.50 | 13:19:05.927 | 13:19:06 | 110.55 | +0.21900 | 0.05 | -1,355.25 | SL |
| 21 | 62900CE | 14:29:01 | 646.10 × 30 | 0.00 | -1,557.00 | 839.93000 | 690.00 | 14:30:51.993 | 14:30:52 | 690.20 | -149.73000 | 0.20 | -1,323.00 | EOD |
| 22 | 61900CE | 12:47:07 | 599.85 × 30 | 39.00 | -5,409.00 | 779.80500 | 779.95 | 13:18:18.743 | 13:18:19 | 780.15 | +0.34500 | 0.20 | -5,409.00 | SL |
| 22 | 62300CE | 13:25:01 | 529.45 × 30 | 337.50 | -4,858.50 | 688.28500 | 691.20 | 13:51:17.927 | 13:51:18 | 691.40 | +3.11500 | 0.20 | -4,858.50 | SL |
| 22 | 62400CE | 14:25:02 | 594.45 × 30 | 39.00 | -2,002.50 | 772.78500 | 661.00 | 14:30:00.463 | 14:30:01 | 661.20 | -111.58500 | 0.20 | -2,002.50 | EOD |
| 23 | 62300CE | 10:29:01 | 510.10 × 30 | 3.00 | -2,457.00 | 663.13000 | 592.00 | 10:45:04.602 | 10:45:06 | 590.15 | -72.98000 | -1.85 | -2,401.50 | drawdown |
| 23 | 62700CE | 13:56:01 | 426.60 × 30 | 198.00 | -2,346.00 | 554.58000 | 504.45 | 14:14:02.066 | 14:14:03 | 504.80 | -49.78000 | 0.35 | -2,346.00 | drawdown |
| 24 | 62800CE | 10:31:01 | 423.00 × 30 | 0.00 | -2,377.50 | 549.90000 | 502.25 | 10:42:05.368 | 10:42:06 | 496.90 | -53.00000 | -5.35 | -2,217.00 | drawdown |
| 24 | 63000CE | 11:29:01 | 371.40 × 30 | 303.00 | -2,226.00 | 482.82000 | 445.50 | 12:35:53.987 | 12:35:55 | 445.60 | -37.22000 | 0.10 | -2,226.00 | drawdown |
| 24 | 63000CE | 14:05:01 | 355.00 × 30 | 105.00 | -1,380.00 | 461.50000 | 368.35 | 14:31:07.202 | 14:31:08 | 370.40 | -91.10000 | 2.05 | -462.00 | EOD |

## Fixed entry comparison

| Cap | Dec | Index | Trades | Losses | Gross losses | Worst | Realized DD | Net |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Recorded | 21 | All | 10 | 2 | -2,678.25 | -1,355.25 | 1,604.25 | 1,116.75 |
| Recorded | 21 | BANKNIFTY | 9 | 1 | -1,323.00 | -1,323.00 | 1,323.00 | 2,472.00 |
| Recorded | 21 | NIFTY | 1 | 1 | -1,355.25 | -1,355.25 | 1,355.25 | -1,355.25 |
| Recorded | 22 | All | 24 | 3 | -12,270.00 | -5,409.00 | 11,347.50 | -1,377.75 |
| Recorded | 22 | BANKNIFTY | 19 | 3 | -12,270.00 | -5,409.00 | 11,347.50 | -4,078.50 |
| Recorded | 22 | NIFTY | 5 | 0 | 0.00 | 422.50 | 0.00 | 2,700.75 |
| Recorded | 23 | All | 15 | 2 | -4,747.50 | -2,401.50 | 2,401.50 | 2,286.00 |
| Recorded | 23 | BANKNIFTY | 15 | 2 | -4,747.50 | -2,401.50 | 2,401.50 | 2,286.00 |
| Recorded | 24 | All | 7 | 3 | -4,905.00 | -2,226.00 | 4,485.00 | -2,577.00 |
| Recorded | 24 | BANKNIFTY | 7 | 3 | -4,905.00 | -2,226.00 | 4,485.00 | -2,577.00 |
| Recorded | All | All | 56 | 10 | -24,600.75 | -5,409.00 | 11,638.50 | -552.00 |
| Recorded | All | BANKNIFTY | 50 | 9 | -23,245.50 | -5,409.00 | 11,638.50 | -1,897.50 |
| Recorded | All | NIFTY | 6 | 1 | -1,355.25 | -1,355.25 | 1,355.25 | 1,345.50 |
| 10% | 21 | All | 10 | 2 | -1,986.00 | -1,323.00 | 1,323.00 | 1,809.00 |
| 10% | 21 | BANKNIFTY | 9 | 1 | -1,323.00 | -1,323.00 | 1,323.00 | 2,472.00 |
| 10% | 21 | NIFTY | 1 | 1 | -663.00 | -663.00 | 663.00 | -663.00 |
| 10% | 22 | All | 24 | 4 | -7,734.00 | -2,049.00 | 4,442.00 | 2,828.25 |
| 10% | 22 | BANKNIFTY | 19 | 4 | -7,734.00 | -2,049.00 | 4,864.50 | 127.50 |
| 10% | 22 | NIFTY | 5 | 0 | 0.00 | 422.50 | 0.00 | 2,700.75 |
| 10% | 23 | All | 15 | 2 | -2,893.50 | -1,557.00 | 1,557.00 | 4,140.00 |
| 10% | 23 | BANKNIFTY | 15 | 2 | -2,893.50 | -1,557.00 | 1,557.00 | 4,140.00 |
| 10% | 24 | All | 7 | 4 | -5,026.50 | -1,299.00 | 3,690.00 | -3,690.00 |
| 10% | 24 | BANKNIFTY | 7 | 4 | -5,026.50 | -1,299.00 | 3,690.00 | -3,690.00 |
| 10% | All | All | 56 | 12 | -17,640.00 | -2,049.00 | 5,026.50 | 5,087.25 |
| 10% | All | BANKNIFTY | 50 | 11 | -16,977.00 | -2,049.00 | 5,026.50 | 3,049.50 |
| 10% | All | NIFTY | 6 | 1 | -663.00 | -663.00 | 663.00 | 2,037.75 |
| 15% | 21 | All | 10 | 2 | -2,207.00 | -1,323.00 | 1,323.00 | 1,588.00 |
| 15% | 21 | BANKNIFTY | 9 | 1 | -1,323.00 | -1,323.00 | 1,323.00 | 2,472.00 |
| 15% | 21 | NIFTY | 1 | 1 | -884.00 | -884.00 | 884.00 | -884.00 |
| 15% | 22 | All | 24 | 3 | -7,260.00 | -2,751.00 | 5,915.00 | 3,632.25 |
| 15% | 22 | BANKNIFTY | 19 | 3 | -7,260.00 | -2,751.00 | 6,337.50 | 931.50 |
| 15% | 22 | NIFTY | 5 | 0 | 0.00 | 422.50 | 0.00 | 2,700.75 |
| 15% | 23 | All | 15 | 2 | -4,393.50 | -2,401.50 | 2,401.50 | 2,640.00 |
| 15% | 23 | BANKNIFTY | 15 | 2 | -4,393.50 | -2,401.50 | 2,401.50 | 2,640.00 |
| 15% | 24 | All | 7 | 3 | -4,563.00 | -2,217.00 | 4,143.00 | -2,235.00 |
| 15% | 24 | BANKNIFTY | 7 | 3 | -4,563.00 | -2,217.00 | 4,143.00 | -2,235.00 |
| 15% | All | All | 56 | 10 | -18,423.50 | -2,751.00 | 5,915.00 | 5,625.25 |
| 15% | All | BANKNIFTY | 50 | 9 | -17,539.50 | -2,751.00 | 6,337.50 | 3,808.50 |
| 15% | All | NIFTY | 6 | 1 | -884.00 | -884.00 | 884.00 | 1,816.75 |
| 20% | 21 | All | 10 | 2 | -2,538.50 | -1,323.00 | 1,464.50 | 1,256.50 |
| 20% | 21 | BANKNIFTY | 9 | 1 | -1,323.00 | -1,323.00 | 1,323.00 | 2,472.00 |
| 20% | 21 | NIFTY | 1 | 1 | -1,215.50 | -1,215.50 | 1,215.50 | -1,215.50 |
| 20% | 22 | All | 24 | 3 | -9,234.00 | -3,739.50 | 7,889.00 | 1,658.25 |
| 20% | 22 | BANKNIFTY | 19 | 3 | -9,234.00 | -3,739.50 | 8,311.50 | -1,042.50 |
| 20% | 22 | NIFTY | 5 | 0 | 0.00 | 422.50 | 0.00 | 2,700.75 |
| 20% | 23 | All | 15 | 2 | -4,747.50 | -2,401.50 | 2,401.50 | 2,286.00 |
| 20% | 23 | BANKNIFTY | 15 | 2 | -4,747.50 | -2,401.50 | 2,401.50 | 2,286.00 |
| 20% | 24 | All | 7 | 3 | -4,905.00 | -2,226.00 | 4,485.00 | -2,577.00 |
| 20% | 24 | BANKNIFTY | 7 | 3 | -4,905.00 | -2,226.00 | 4,485.00 | -2,577.00 |
| 20% | All | All | 56 | 10 | -21,425.00 | -3,739.50 | 8,180.00 | 2,623.75 |
| 20% | All | BANKNIFTY | 50 | 9 | -20,209.50 | -3,739.50 | 8,602.50 | 1,138.50 |
| 20% | All | NIFTY | 6 | 1 | -1,215.50 | -1,215.50 | 1,215.50 | 1,485.25 |

## Execution sensitivity

| Cap | Changed exits | Net | Next mark | Cost stress | Both |
| --- | --- | --- | --- | --- | --- |
| Recorded | 0 | -552.00 | -552.00 | -4,682.00 | -4,682.00 |
| 10% | 11 | 5,087.25 | 5,604.00 | 957.25 | 1,474.00 |
| 15% | 5 | 5,625.25 | 4,716.50 | 1,495.25 | 586.50 |
| 20% | 3 | 2,623.75 | 1,285.50 | -1,506.25 | -2,844.50 |

## Uninterrupted bar screen without rearm

| Cap | Dec | First hold IST | DD at hold | Denied | Trades | Worst | Marked DD | Net |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Original exits | 21 | None | 0.00 | 0 | 10 | -1,355.25 | 2,323.25 | 1,116.75 |
| 10% | 21 | None | 0.00 | 0 | 10 | -1,323.00 | 1,614.00 | 1,809.00 |
| 15% | 21 | None | 0.00 | 0 | 10 | -1,323.00 | 2,080.00 | 1,588.00 |
| 20% | 21 | None | 0.00 | 0 | 10 | -1,323.00 | 2,301.00 | 1,256.50 |
| Original exits | 22 | 12:51:30 | 2,631.00 | 5 | 19 | -2,631.00 | 2,631.00 | 6,916.25 |
| 10% | 22 | 13:27:00 | 2,568.50 | 3 | 21 | -2,049.00 | 2,568.50 | 4,701.75 |
| 15% | 22 | 12:51:30 | 2,631.00 | 5 | 19 | -2,631.00 | 2,631.00 | 6,916.25 |
| 20% | 22 | 12:51:30 | 2,631.00 | 5 | 19 | -2,631.00 | 2,631.00 | 6,916.25 |
| Original exits | 23 | 12:56:30 | 2,625.00 | 6 | 9 | -2,401.50 | 2,625.00 | 838.50 |
| 10% | 23 | None | 0.00 | 0 | 15 | -1,557.00 | 1,780.50 | 4,140.00 |
| 15% | 23 | 12:56:30 | 2,625.00 | 6 | 9 | -2,401.50 | 2,625.00 | 838.50 |
| 20% | 23 | 12:56:30 | 2,625.00 | 6 | 9 | -2,401.50 | 2,625.00 | 838.50 |
| Original exits | 24 | 11:33:00 | 2,661.00 | 2 | 5 | -2,217.00 | 2,661.00 | -753.00 |
| 10% | 24 | 11:47:30 | 2,935.50 | 2 | 5 | -1,291.50 | 2,935.50 | -2,811.00 |
| 15% | 24 | 11:33:00 | 2,661.00 | 2 | 5 | -2,217.00 | 2,661.00 | -753.00 |
| 20% | 24 | 11:33:00 | 2,661.00 | 2 | 5 | -2,217.00 | 2,661.00 | -753.00 |
