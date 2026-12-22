# SHADOW issue review for 21–22 December 2026

This review covers the 15 open issues on 22 December. It uses the [21 December report](SHADOW-2026-12-21.md), the [22 December report](SHADOW-2026-12-22.md), the [Phase 6 replay](SHADOW-2026-12-22-replay.md) and a separate read-only extraction from PostgreSQL. All times are IST.

## What the replay established

| Date | Virtual fills | 30-second closes retained | Trailing exits | Other exits | Flat realized P&L | First drawdown stop with closes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 21 December | 20 | 497 | 8 | 2 | +₹1,116.75 | None |
| 22 December | 48 | 589 | 20 | 4 | −₹1,377.75 | 12:51:30, ₹2,631 drawdown |

The two sessions were replayed separately through the [production risk and P&L test harness](../../tests/integration/test_dec22_session.py) with the corresponding trade date and PostgreSQL fill times. Each session ran in SHADOW and offline LIVE, once with fills alone and once with the available closes. Network and broker mutations were blocked. All paired traces matched. The controls used the same ₹10,000 daily loss and ₹2,500 intraday drawdown settings. All four comparisons and two independent trailing checks passed.

- The read-only extraction matched trade, outbox and processed marker on tenant, account and broker order ID. All 68 fills were virtual and terminal. Each entry and exit pair balanced. Signed cash flows agreed with each realized amount. Historical recorded fees were zero.
- The replay included 30-second contract closes from entry through five minutes after exit. Valuation was incomplete at 7 and 15 evaluation points respectively. The last available price was used only while fresh. No missing close was interpolated. Restoring a flat account without a new tick returned the same realized totals.
- On 22 December the marked replay requested one simulated 30-unit cover and refused five later entries. With fills alone the first realized breach was at 13:18:19.796467 for ₹5,409 and four later entries were refused. Those times use database fill timestamps. Earlier reports used order log times. A sampled breach cannot establish the exact exchange tick.
- Observed fills continued through the forensic ledger after the stop. These totals describe the recorded book. The stopped strategy's alternative P&L is unknown. No risk state or order was written back.

## Findings by issue

| Issues | Finding and resolution |
| --- | --- |
| #403 | Existing EMA20 contract matching passed stop, trailing and scheduled exit tests across label changes. |
| #404 | Existing handoff tests covered both directions, late fills, stale evidence, pending orders, real holdings and repeated reconciliation. Verified virtual clearance permitted exactly one new eligible entry at the test bridge. |
| #407, #424 | The backend HTTP client recorded 16 unauthorized admin responses on 21 December and 13 on 22 December. The latter appeared as 39 backend and 26 proxy log lines. The browser now renews expiring sessions before authenticated reads. Concurrent polls share a refresh. Logout, rejected refresh and access denial have dedicated tests. Request counts alone cannot establish the cause of every 401. |
| #408, #409 | The two 21 December reports cover one NSE read timeout at 10:12:48. Universe building finished about one second later. The 22 December retry at 15:08:22 was followed by completion about five seconds later. Neither six-second window contained a fill. The batch now has a freshness deadline, rejects invalid responses and records retry duration. This does not establish continuous tick delivery. |
| #410 | Ten and 24 flat-poll messages corresponded to ten and 24 round trips. A zero-quantity exit still needs independent broker confirmation. The runner now counts these confirmations separately while keeping warnings for unexpected repairs. |
| #411, #412 | All 28 bypasses belonged to the system trailing lock for EMA20. Each bought back exactly the open quantity. The other six exits used ordinary strategy ownership. The production trailing manager reproduced every logged trigger using a ₹500 activation threshold and 10% giveback. Each logged floor agreed with 90% of peak to the nearest paise. |
| #413 | The earlier fill-transaction fix passed isolated PostgreSQL checks for partial fills, restart, re-entry and end-of-day attribution. No duplicate close accounting was required. |
| #414 | The corrected reports count 12 + 8 and 28 + 20 strategy and protective submissions. Both match the terminal book. The reporting tests cover both fill formats and exclude running totals. |
| #415 | Startup originally used two stream-enabled indices and manual refresh used the full five-index universe. Startup and refresh now share the same reference list without changing trading subscriptions. The original historical provider error remains unconfirmed. Temporary failures now receive at most three attempts per fetch. Refresh retains valid levels, retries missing indices on the next universe cycle and checks the IST day. Readiness returns HTTP 503 while requested levels are incomplete. |
| #421 | A newer tick can arrive between recording the valuation time and reading a mark. Both modes recheck once with the current clock. A still-future mark remains unavailable. No fill occurred in the six seconds following 12:39:10. |
| #422 | Of 27 generic warnings, 22 were EMA20 entry cooldowns and five were indicator resets after gaps exceeding the 90-second limit. The held contract lacked four consecutive closes from 12:48:00 through 12:49:30. Other labels and heartbeats continued. The ledger had no fills in this interval. The review now separates cooldowns and gaps. The cause of the missing closes remains unconfirmed. |

## Release scope

The deployment check confirmed zero open positions, open orders, unprocessed fills or ledger discrepancies. A separate read-only query across all 145 outbox rows found zero active or null statuses. No mode was inferred and no historical order was resubmitted.

The final local run passed 3,263 tests with 23 skips, including six checks using the two PostgreSQL sessions. The separate temporary PostgreSQL run passed all 19 tests. Five browser session tests, TypeScript and local Ruff passed. The isolated Docker check verified 31 migrations and three boots after a first probe timed out during concurrent testing.

#406 remains the release tracker. The [checklist](<../SHADOW-LIVE Parity Checklist.md>) still requires console reconciliation, staging, rollback, the remaining scheduled observations and final review. Recheck proxy authentication, actual mark availability and fill costs during market hours. These tests provide no authorization for LIVE routing.
