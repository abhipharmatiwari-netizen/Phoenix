# Phoenix account protection replay for 22 December 2026

## Scope and result

The [session log](SHADOW-2026-12-22.md) covers all eight review windows. The 48 SHADOW fills form 24 closed short calls. The 21 winners made ₹10,892.25 and the three losses cost ₹12,270.00. Realized P&L was −₹1,377.75 with zero configured fees. The realized high was ₹9,969.75, with another position still open. This high does not establish the account value including open trades.

The [paired replay](../../tests/integration/test_dec22_session.py) applies the same observed sequence to the production P&L engine, risk manager, pre-entry check and kill switch decision in both modes. It uses an isolated clock, synthetic identities, temporary state and intercepted exits. The test blocks broker requests and socket connections. It continues to book the observed fills after a trip to reconcile the actual ledger. Those later fills would require a different market simulation to estimate an alternative outcome.

| Evidence | First observed breach in IST | Result in both modes |
| --- | --- | --- |
| 48 recorded fills alone | 13:18:19 | Realized drawdown of ₹5,409. Four later entries denied by the trip. Three earlier overlapping entries lack a mark in this run and are separately held. |
| Fills and recorded 30-second option closes | 12:51:30 | Total drawdown of ₹2,631. One intercepted BUY for 30 BANKNIFTY 61900 CE units. The 13:09, 13:25, 14:02, 14:14 and 14:25 entries are denied. |
| Restart after the first 36 fills | 13:18:19 | The realized peak survives reload. The ledger-only trip and four later entry denials match. |

A separate cold start checks a flat account after the close with no incoming ticks. Startup now registers the manager and reconciles ₹−1,377.75 against that day's Hub ledger. An older state file with no peak cannot recover previously unobserved peaks from a final balance. Existing same-day peaks and trips are retained. The retrospective breach remains replay evidence.

Both runs retain the same observed final ledger and ₹11,347.50 realized drawdown. The ₹2,500 drawdown limit and ₹10,000 daily loss limit remain unchanged. The price run uses the last available fresh contract close. Fifteen evaluation points lacked complete marks. It does not reconstruct the precise exchange tick of a breach or guarantee an execution price. The actual SHADOW ledger and safety state are never overwritten with simulated outcomes.

## Corrective backlog

- #416 and #417 use the runtime's isolated account ledger and contract basis, including realized changes while another contract remains open. A missing mark keeps the total unavailable. The registered manager refreshes before new exposure. A trip uses the Hub exit hook with verified ownership and quantities.
- #418 and #428 compare fills, decisions, realized P&L, marks, peaks, drawdown and safety state. The CI job also runs paired EMA20 strategy, routing and lifecycle tests. A changed decision, missing event or external call fails verification.
- #419 removes the redundant strategy-wide control write from the production lifecycle. The existing fill transaction retains the per-contract basis, fees and economic realization. A genuinely unmatched close still fails reconciliation. See #413.
- #427 requests SNAP_QUOTE in the common stream so top-of-book data can reach the simulator. MARKET_DATA_SUBSCRIBE_MODE=2 selects the older quote-only feed. SHADOW_TURNOVER_FEE_BPS adds simulated cost on executed premium to SHADOW_FEE_PER_ORDER and SHADOW_FEE_PER_UNIT. Pending fills retain their model across restart. No unverified brokerage rate was assumed. The logs disclose zero fees and any LTP fallback. Confirm actual depth availability and calibrate fees against verified charges in subsequent sessions.

## Strategy sensitivity

The [screening tool](../../scripts/replay/dec22_sensitivity.py) uses the recorded entries, 270 BANKNIFTY signal observations, 20 trailing peaks and trigger ticks, plus 589 contract closes during positions and up to five minutes afterward. It identifies affected trades independently. Filtering one trade changes the later opportunity set. These figures cannot be added to estimate achievable profit.

| Issue | Independent screen | Finding |
| --- | --- | --- |
| #420 | ₹500 activation and 10% giveback | All 16 BANKNIFTY and four NIFTY recorded breaches reproduced. |
| #420 | ₹1,000 BANKNIFTY and ₹500 NIFTY activation, 10% giveback | One BANKNIFTY and four NIFTY breaches remain at the recorded trigger times. |
| #420 | ₹500 activation and 20% giveback | Four BANKNIFTY and zero NIFTY breaches remain. |
| #423 | 60, 180 and 300 seconds after exit | Screens 6, 11 and 13 entries with observed combined P&L of +₹3,296.25, −₹291.75 and −₹1,854.75 respectively. |
| #423 | Require fresh downward crossover on BANKNIFTY | Screens 13 entries worth +₹1,012.50 combined. Adding the 180-second filter gives the same set on BANKNIFTY. |
| #425 | Compare 30%, 23%, 20%, 15% and 10% adverse premium on BANKNIFTY | Before actual exits, 30-second closes cross these bounds on 0, 1, 2, 2 and 4 trades. The actual two 30% stop fills show why candle closes alone miss intrabar moves. |
| #426 | Exclude the final 5, 10 or 15 minutes before each instrument's close | Each screen identifies the 14:25 BANKNIFTY entry, closed for −₹2,002.50. Exact boundary tests cover both instruments. |

Mean winner ₹518.68 and mean loss ₹4,090.00. A single session provides insufficient evidence to select new trading parameters. Keep strategy exits and limits unchanged until multi-session testing includes bid, ask, depth, costs and alternative entry paths.

## Reproduction

Run from the repository root with the project virtual environment active.

```powershell
python -m pytest -qs tests/integration/test_dec22_session.py
python -m scripts.replay.dec22_sensitivity
python -I -B tests/integration/test_mode_checkpoint_postgres.py
```

The PostgreSQL test requires local PostgreSQL utilities on PATH. It creates a disposable loopback database. The [fixture directory](../../tests/integration/data) contains market data and sanitized observations without credentials, account IDs or broker order IDs. The session CSV uses integer paise and timestamps in IST. Signal observations contain already computed indicators. Regenerating every indicator and exchange event from raw packets remains outside this evidence.
