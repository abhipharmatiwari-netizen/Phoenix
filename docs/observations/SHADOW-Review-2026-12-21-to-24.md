# Phoenix SHADOW performance review

21–24 December 2026 · Prepared 27 December 2026 · All times IST · Virtual execution only

## Four sessions ended ₹552 below break-even

**46 of 56 trades made money, but the average loss was 4.7 times the average win.** The 46 winners earned ₹24,048.75 and the 10 losers cost ₹24,600.75. Average wins were ₹522.80 against average losses of ₹2,460.08. No fees were recorded, so actual costs would reduce the result further.

| Session | Signals | Submitted | Blocked | Trailing exits | Fills | Wins / losses | Realized P&L |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 21 Dec | 12 | 12 | 0 | 8 | 20 | 8 / 2 | +₹1,116.75 |
| 22 Dec | 28 | 28 | 0 | 20 | 48 | 21 / 3 | −₹1,377.75 |
| 23 Dec | 39 | 17 | 22 | 13 | 30 | 13 / 2 | +₹2,286.00 |
| 24 Dec | 54 | 10 | 44 | 4 | 14 | 4 / 3 | −₹2,577.00 |
| **Total** | **133** | **67** | **66** | **45** | **112** | **46 / 10** | **−₹552.00** |

Submitted counts the strategy submission path, including some exits. The 45 separately routed trailing exits bring placements to 112. Each recorded order had one terminal fill. A completed trade pairs an entry with its cover. The 66 blocks happened before placement. There were zero immediate virtual execution rejections.

### What deserves attention

- **Loss size.** The two stop-loss exits on 22 December alone lost ₹10,267.50. On 24 December, three losing trades cost ₹4,905 against ₹2,328 of winners. A high win rate did not cover these losses.
- **Feed continuity.** A position was open through a confirmed network interruption on 23 December. It was closed after prices resumed. On 24 December, all five daily reference levels were available by 09:52:21, before the first fill. The evidence does not establish that a token refresh fixed the problem.
- **Risk controls.** Four recorded drawdown trips on 23–24 December led to four covers. The operator confirmed that the subsequent clearances were intentional. The repeated warnings describe time spent on hold.
- **Book integrity.** All four closing checks were flat. No open orders, active outbox records, degraded scopes, nonvirtual fills, missing processed markers or book-to-ledger mismatches remained.

**Review position.** Continue the scheduled SHADOW evaluation. Prioritize price availability, recovery while exposed and the size of losing trades. The sample spans different builds and pricing assumptions. It does not establish LIVE profitability or justify relaxing protection.

## Where the results changed

### Cumulative realized P&L at the review windows

| Window end | 21 Dec | 22 Dec | 23 Dec | 24 Dec |
| --- | ---: | ---: | ---: | ---: |
| 09:00 | ₹0.00 | ₹0.00 | ₹0.00 | ₹0.00 |
| 10:00 | ₹0.00 | ₹0.00 | ₹0.00 | ₹0.00 |
| 11:00 | +₹928.50 | +₹438.00 | +₹1,006.50 | −₹309.00 |
| 12:00 | +₹1,846.50 | +₹4,354.50 | +₹1,006.50 | −₹309.00 |
| 13:00 | +₹2,721.00 | +₹9,547.25 | +₹1,440.00 | −₹2,535.00 |
| 14:00 | +₹1,952.25 | −₹297.75 | +₹4,632.00 | −₹2,535.00 |
| 15:00 | +₹1,116.75 | −₹1,377.75 | +₹2,286.00 | −₹2,577.00 |
| **15:30** | **+₹1,116.75** | **−₹1,377.75** | **+₹2,286.00** | **−₹2,577.00** |

These are cumulative checkpoints. They exclude open-position P&L. During the session the monitor allows three minutes for reconciliation. For example, the 13:59:39 cover on 24 December appears after the 14:00 ledger snapshot. The closing records reconcile.

### Exit attribution

| Exit type | Completed trades | Realized P&L | Interpretation |
| --- | ---: | ---: | --- |
| Position trailing lock | 45 | +₹23,177.75 | All 45 closes were profitable. |
| Take profit | 1 | +₹871.00 | One strategy target on 22 December. |
| Strategy stop loss | 3 | −₹11,622.75 | One on 21 December and two on 22 December. |
| Drawdown protection | 4 | −₹9,190.50 | Two each on 23 and 24 December. |
| Scheduled square-off | 3 | −₹3,787.50 | One each on 21, 22 and 24 December. |

**BANKNIFTY** contributed −₹1,897.50 across 50 trades. **NIFTY** contributed +₹1,345.50 across six trades. All 22 trades on 23–24 December were BANKNIFTY.

The first two days used last traded price (LTP) for all 68 fills. The next two used 22 bid and 22 ask fills, with no LTP fallback recorded. The change makes a direct before-and-after strategy comparison unreliable. The 45 observed trailing triggers met the logged ₹500 activation and 10% giveback rule. Profit after holding longer is unknown.

The 22 December sensitivity study found only four of the 20 recorded triggers would still breach at 20% giveback. It also identified the 14:25 entry that lost ₹2,002.50 at square-off. These are retrospective screens. Later prices, re-entry opportunities and alternative fills would change with the rules.

## Drawdown trips and intentional recovery

**All four observed trips breached the ₹2,500 intraday drawdown limit.** None reached the ₹10,000 daily loss limit. Drawdown measures the drop from a previous peak, including open P&L. It can trigger while the account is still profitable.

| Date | Trip | Total P&L at trip | Drawdown | Cover filled | Trade result | Rearmed |
| --- | --- | ---: | ---: | --- | ---: | --- |
| 23 Dec | 10:45:04 | +₹951.00 | ₹2,512.50 | 10:45:06 | −₹2,401.50 | 12:33:11 |
| 23 Dec | 14:14:02 | +₹2,296.50 | ₹2,533.50 | 14:14:03 | −₹2,346.00 | 15:15:22 |
| 24 Dec | 10:42:05 | −₹469.50 | ₹2,554.50 | 10:42:06 | −₹2,217.00 | 11:26:59 |
| 24 Dec | 12:35:53 | −₹2,532.00 | ₹2,526.00 | 12:35:55 | −₹2,226.00 | 13:51:11 |

Trade result is the realized amount on the covered position. Total P&L at trip includes the day’s earlier results and the open mark before the fill. The audit trail confirms request, confirmation and rearm for all four clearances. The operator confirmed the clearances were deliberate.

### How the holds affected trading

- **63 signals were blocked by the active kill switch**, 20 on 23 December and 43 on 24 December. The monitor counted 60 and 129 intervention messages respectively. Multiple log entries described the same decision.
- **291 exit-engine warnings** were repeated notices that trailing evaluation was skipped while the switch was active. They do not represent 291 separate missed exits. Each of the four protective buys matched the existing 30-unit short.
- **After each rearm**, the next recorded entry was at 12:48:01 on 23 December, then 11:29:01 and 13:59:01 on 24 December. There was no further entry after the 15:15:22 rearm on 23 December. The second 24 December trip occurred after trading resumed.
- **Attribution gap.** The four protective order payloads contained kill-switch evidence but lacked a dedicated exit-reason value. The classification above uses the trip logs, router events and matching fills. Explicit reasons would make future reviews easier.

### Why 22 December belongs in a separate category

The older image recorded a realized high of ₹9,969.75 and closed at −₹1,377.75, a ₹11,347.50 decline. The later paired replay using 30-second closes first detected a ₹2,631 drawdown at 12:51:30. It requested a simulated cover and blocked five later entries. Fills alone detected the first breach at 13:18:19. Fifteen marked evaluations lacked complete prices. These are simulated decisions, not additional actual trips. The alternative day's return is unknown.

## Feed gaps, morning readiness and recovery

### 23 December · two confirmed network interruptions

| Windows network events | Market-data evidence | Trading context |
| --- | --- | --- |
| 10:38:37 disconnected, 10:41:44 reconnected | WebSocket reconnected at 10:41:56. Both index series jump from 10:38:30 to 10:44:00. | A BANKNIFTY short opened at 10:29:01. Two marks were unavailable at 10:41:01 and 10:41:31. The switch tripped at 10:45:04. |
| 11:08:19 disconnected, 11:12:40 reconnected | WebSocket reconnected at 11:13:29. Both index series jump from 11:08:00 to 11:15:00. | The book was flat and the first safety hold was still active. |
| No matching host disconnect established at 15:22 | BANKNIFTY bars jump from 15:21:00 to 15:22:30. Sixteen indicator resets followed at 15:22:39–15:23:01. | The last position closed at 14:14:03. |

The application recorded DNS lookup failures and lost WebSocket connections around the first two events. The 144 disconnect matches, 48 quote or tick matches, 15 WebSocket errors and 24 traceback matches overlap. The first interruption coincided with open exposure. Whether uninterrupted data would have changed the exit price cannot be determined.

### 24 December · incomplete morning references

- **08:55–09:46.** The review counted 51 failed history lookups. At 09:00 readiness failed. Backend and nginx each recorded two HTTP server-error lines around 09:00:08. At 09:15 there was a stale BANKNIFTY heartbeat and 70 session-rollover resets. Rollover is distinct from a gap reset.
- **09:45–09:48.** The old application log ends at 09:45:00 and the next starts at 09:45:50. The monitor flagged both containers for restart or incomplete coverage. BANKNIFTY and NIFTY 30-second bars resumed at 09:47:30 and 09:48:00 respectively. Both last showed a close at 09:44:30.
- **09:46–09:52.** NIFTY, BANKNIFTY, FINNIFTY and MIDCPNIFTY levels loaded by 09:46:40. A BSE request returned HTTP 403 at 09:46:39. SENSEX loaded at 09:52:21, completing all five. The first fill was at 10:01:02.
- **10:02:36.** An NSE quote timeout was followed by success on the second attempt. The logged batch took 8.719 seconds in total. Neither of the final two windows reported new discrepancies.

**Operator context.** Delayed token refresh and power interruptions are plausible contributors. The retained evidence confirms recovery of data and connectivity, without proving which action restored service. No matching unexpected Windows restart was found during the four trading sessions. A router or upstream power loss could occur while Windows stayed running. The earlier admin HTTP 401s concerned dashboard access and do not establish broker token expiry.

## What needs review next

### 1. Trace the three missing NIFTY prices

The capital check refused these orders because its reference price was missing or non-positive. PostgreSQL contains positive 30-second option closes at each timestamp. A candle close can be persisted after the order check, so it cannot establish the availability of a fresh, executable quote at that instant.

| Time | Contract | 30-second close | Decision |
| --- | --- | ---: | --- |
| 23 Dec 13:36 | NIFTY 29 Dec 25400 CE | ₹157.85 | Blocked before placement |
| 23 Dec 13:39 | NIFTY 29 Dec 25400 CE | ₹155.05 | Blocked before placement |
| 24 Dec 10:57 | NIFTY 29 Dec 25300 CE | ₹147.75 | Blocked before placement |

Review the contract mapping, quote timestamp, bid and ask availability and the price passed into the capital check. Preserve rejection when valid evidence is missing. These three blocks occurred outside the two confirmed network interruptions.

### 2. Verify recovery with an open position

Record the time of the last good tick, first missing mark, network recovery, first fresh tick and first successful valuation. Compare the protected quantity and eventual cover. Check that a heartbeat from a running application never substitutes for a fresh market price.

### 3. Measure loss size before changing settings

Separate the four intentional recovery periods from uninterrupted sessions. Compare stops, late entries and trailing giveback on identical, cost-adjusted inputs. Retain the original fills as evidence and report alternative results separately. The four-day record cannot answer how much an alternative rule would have earned.

### 4. Keep early operational issues in context

- **21–22 December.** Dashboard HTTP clients recorded 16 and 13 unauthorized responses. Repeated logging inflated the counts. The 26 nginx matches on 22 December overlap the same access issue. Neither later report flagged admin 401s.
- **21–22 December.** The NSE timeout at 10:12:48 on 21 December and the 15:08:22 retry on 22 December were followed by completed universe construction about one and five seconds later. A future-dated mark at 12:39:10 on 22 December was rejected. Four consecutive held-contract closes were absent at 12:48:00–12:49:30. Five indicator resets and 22 cooldown warnings made up that day's 27 generic backend warnings.
- **Reconciliation.** The older images logged 10 and 24 flat recoveries and the same numbers of redundant close-hook warnings. The following days recorded 15 and 7 verified flat confirmations. No unmatched closing fill was found. The 21 and 8 cooldowns on 23–24 December are separate from the 66 blocked signals.

## Issue register and evidence

The 23 and 24 December reports list 15 and 17 categories. They map to **22 distinct open issues** after combining repeats. The table assigns each issue once to its primary review topic. [#406](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/406) remains the overall parity tracker.

| Review topic | GitHub issues | Suggested disposition |
| --- | --- | --- |
| Network, stream, unpriced exposure and exceptions | [#429](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/429), [#431](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/431), [#433](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/433), [#435](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/435), [#439](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/439) | Review the two network events together. Verify reconnection and mark recovery separately. |
| Indicator gaps | [#432](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/432) | Check 23 December late-session resets against the bar gap. |
| Risk actions and repeated warnings | [#430](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/430), [#436](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/436), [#437](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/437), [#440](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/440), [#442](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/442), [#443](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/443) | Separate four protective trips, intentional clears, readiness holds, quantity clamps and generic log matches. |
| Trailing exits and ownership | [#434](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/434), [#438](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/438) | Reconcile protective orders as pairs. A system exit and its ownership check describe one action. |
| Capital price validation | [#441](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/441) | Trace three blocked NIFTY prices. |
| Morning restart, daily levels and readiness | [#444](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/444), [#445](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/445), [#446](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/446), [#447](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/447), [#449](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/449), [#450](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/450) | Review the 24 December sequence together. Keep token and power causes unconfirmed. |
| Quote timeout | [#448](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/448) | Recovery recorded. Monitor elapsed time and recurrence. |

**Earlier work.** The 21–22 December reviews cover dashboard, pricing, confirmation, ownership, reporting and startup findings #407–#415, #421, #422 and #424. The replay documents risk, lifecycle, execution and strategy work #416–#420, #423 and #425–#428. These issues were absent from the open list on 27 December. No issue was updated in this review.

### Scope and checks

- All 32 scheduled review windows were recorded across four days, covering 500,617 log lines and 1,571 heartbeats. A recorded window does not prove uninterrupted tick coverage. The 21 December corrected counts replace incomplete counters in the original automated summary.
- The read-only PostgreSQL check matched each fill to its terminal order and processed marker. All 112 were virtual SHADOW fills. Entry and cover quantities balanced and signed price differences agreed with realized P&L. All fees were zero. Audit and application records were matched by timestamps across daily file rotations.
- The schedule covers ten dates. The first four are complete, and 25 December is a configured market holiday. The next review is scheduled for **28 December at 09:00 IST**, followed by hourly checks through 15:00, the 15:30 close and a 15:40 retry. Six scheduled dates remain.

### Source reports

[21 December](SHADOW-2026-12-21.md) · [22 December](SHADOW-2026-12-22.md) · [23 December](SHADOW-2026-12-23.md) · [24 December](SHADOW-2026-12-24.md) · [Issue review](SHADOW-2026-12-22-issue-review.md) · [Account protection replay](SHADOW-2026-12-22-replay.md)
