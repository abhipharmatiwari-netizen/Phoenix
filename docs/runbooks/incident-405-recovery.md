# Phoenix incident 405 recovery

This procedure covers only the 17 December 2026 session for BANKNIFTY29DEC2663500CE. The repair has been applied. Do not run it on a trading worker or use it as a daily reset.

## Reconciliation

| Round | Qty | Short sale | Cover | Gross INR |
| --- | ---: | ---: | ---: | ---: |
| 1 | 30 | 875.20 | 853.15 | 661.50 |
| 2 | 30 | 877.65 | 874.30 | 100.50 |

The four fills give INR 52,585.50 in sales less INR 51,823.50 in purchases, or INR 762.00 gross. Broker charges are separate. The broker's rounded day averages produce a different figure. Use the individual executed quantities and prices, confirmed by the broker cash totals.

The protective order was submitted by the trailing lock engine on behalf of EMA20. It had booked its entire cover premium of INR 26,229 as profit while two P&L snapshots held offsetting positions. The peak of INR 26,940 had no valid opening basis. At a low of 870.50 the second entry's gain was INR 214.50, below the INR 500 arming threshold.

## Controlled recovery

1. Suspend trading and keep all writers offline. Preserve broker records, PostgreSQL data, the mounted risk file and the incident logs. Never thaw an old worker against repaired state. Stop if there is any exposure, other activity, missing evidence or uncertain ownership.
2. From a separate maintenance process using the backend dependencies and existing secret mounts, run `python -B ops/reconcile_405.py` from the repository root with the project on the Python path. The tool is outside the production image. The default mode checks the actual account with login, positions and order book reads. It rehearses changes on transaction-local copies and verifies a second pass. It has no submission path.
3. For the original unrepaired session only, after a successful rehearsal and comparison with the broker, use the same command with `--apply` and the correct writable risk-state mount. The serializable transaction updates the second exit's owner and realized profit, the outbox ownership field and two snapshots, removes only the exact invalid peak, and inserts audit event `phoenix-405-20261217-63500CE`. It preserves order IDs, execution prices, submitter, processing markers, original position records and protective settings.
4. The risk file replacement follows the database commit. If interrupted, keep writers offline, compare the audit event and database with the broker, and check the original and temporary risk files. A verified rerun during the same session can finish the file replacement. Never delete the audit event or reset the kill switch. Escalate any mismatch or session rollover for separate reconciliation.
5. Independently verify four LIVE trades, INR 762.00 gross in the ledger, EMA20 snapshot and risk file, no nonzero positions, no outstanding submissions, no affected peak or pending exits and one audit event. Confirm strict schema validation and protective settings before starting a clean image.
6. Check the actual account, active subscription and running worker all report LIVE. Verify startup recovery, broker synchronization, position authority, zero degraded scopes, the kill switch state, live market data and the release evidence. Suspend new entries if any of these checks fail. Never replay a completed broker order to test recovery.
