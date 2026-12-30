# SHADOW entry blocks on 30 December 2026

## Finding

The local Hub blocked new entries because the stream risk manager retained four closed delta strangle legs from 29 December. The SHADOW broker and PostgreSQL both showed zero exposure. Account protection could not establish an authoritative valuation across those conflicting sources. The durable and legacy kill switches were inactive. The readiness endpoint was healthy and all 15 strategy and index combinations had Hub routes.

This was a read-only investigation of the running service. All times are IST. The log counts cover startup through 12:34:59. They come from the backend's rotated application logs. The [scheduled review](SHADOW-2026-12-30.md) reports overlapping time windows, so its counts should not be added.

## Order evidence

All four virtual short positions have a matching buy fill. The 29 December SHADOW ledger has eight processed trade markers and eight terminal fills in the submission outbox. Each contract nets to zero.

| Contract | Units | Sell on 29 Dec | Buy on 29 Dec | Exit |
| --- | ---: | --- | --- | --- |
| SENSEX26DEC82800CE | 20 | 10:09:02 | 10:14:22 | Take profit |
| SENSEX26DEC82400PE | 20 | 10:09:05 | 10:16:12 | Stop loss |
| BANKNIFTY29DEC2663600CE | 30 | 10:10:04 | 10:11:51 | Take profit |
| BANKNIFTY29DEC2663200PE | 30 | 10:10:05 | 10:10:55 | Take profit |

At 02:43:43 on 30 December the stream logged `startup_flat_hub_reconciled=False`. The persisted risk file and the running manager still showed four positions. The virtual broker had no open orders or positions. The internal position and ownership tables had no nonzero quantities. All current SHADOW P&L snapshots reported `broker_sync_flat` with zero realized and unrealized P&L. No new order reached the submission outbox or trade ledger.

The first rejection was a NIFTY call purchase at 09:55:31. Every recorded block had `gate=RiskGuardInterceptor` and `reason=account_protection_unavailable`.

| Strategy | NIFTY | BANKNIFTY | SENSEX | Attempts |
| --- | ---: | ---: | ---: | ---: |
| delta_strangle | 648 | 6,417 | 573 | 7,638 |
| ema20_strategy | 1 | 7 | 4 | 12 |
| exclusive_nifty_ce_buy | 1 | 0 | 0 | 1 |
| put_reversion_writer | 1 | 0 | 1 | 2 |
| put_momentum_scalper | 0 | 0 | 0 | 0 |
| **Total** | **651** | **6,424** | **578** | **7,653** |

The strangle retries on eligible ticks when its first leg is rejected. These counts include repeated attempts. They cannot be used to estimate missed trades or returns.

## Failure path

1. [Delta strangle](../../app/strategies/delta_strangle.py) calls `_sync_leg_state_to_risk_manager` after entry acceptance. [Restart state](../../app/strategies/restart_state.py) calls `update_position_from_broker`, which persists a position and publishes it to the dashboard. The four stored rows lack the broker symbol and strategy name.
2. On an accepted exit, `_exit_leg` removes the strategy's copy. The confirmed Hub fills closed both virtual and ledger exposure, but the stream risk records survived. [The SHADOW runner](../../app/runners/multi_instrument_stream.py) disables the legacy broker sync loop. Daily reset preserves open positions, and restart reloads the stale records.
3. [RiskManager](../../app/core/risk_manager.py) refuses a flat Hub valuation when `self.open_positions` is nonempty. [HubRuntime](../../app/hub/runtime.py) then returns `account_protection_unavailable` during pre-entry refresh. A local offline check reproduced this result with four stale entries and with one. Removing the stale entries from the test fixture alone restored the authoritative flat valuation.
4. [DashboardBus](../../app/core/dashboard_bus.py) also values the stale labels. The strangle saves units in `qty` while the dashboard multiplies `qty` by lot size again. This inflates the displayed open loss. The alert does not represent a realized SHADOW loss.

## Recovery and prevention under issue #478

[SHADOW stream reconciliation](../../app/core/shadow_stream_positions.py) uses booked Hub fills to maintain the stream copy for strangles, CE buy and put momentum. It tracks the original opening order, account, owner and contract through partial and complete exits. The dashboard consumes lots, while the strangle restart logic also retains broker units. A rejected first leg now waits one minute before another SHADOW entry attempt. Exits remain eligible during that wait.

On restart, reconciliation requires fresh virtual positions and order snapshots, a flat account and SHADOW ledger, no pending submissions and a matched pair of fully booked fills. The four older records have no persisted broker order ID. Their original label, quantity and exact entry timestamp are matched against the scoped virtual order requests. Missing or ambiguous evidence keeps the entry guard in control. The [regression suite](../../tests/integration/test_shadow_stream_positions.py) covers these cases.

The dry run matched all four records and left the mounted file unchanged. Before deploying, back up the risk state and recheck the account. After restart, verify the confirmed closure count, the virtual book, stream and PostgreSQL quantities, the account valuation and fresh strategy selections. A readiness response alone did not detect this incident.
