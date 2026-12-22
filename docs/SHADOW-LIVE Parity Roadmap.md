# Phoenix SHADOW and LIVE implementation roadmap

[Issue #406](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/406) · Implementation in progress · 21 December 2026

Track completed work, remaining checks and evidence in the [phase checklist](<SHADOW-LIVE Parity Checklist.md>).

## Outcome

An operator should be able to rehearse a LIVE session in SHADOW. Given the same starting state, clock, market events, settings and execution reports, both modes must make the same trading decisions and calculate the same P&L. Only the broker execution boundary changes. Real market fills may differ from modeled fills. Phoenix must make the first difference and its consequences visible.

```mermaid
flowchart TD
    A[Market data and clock] --> B[Indicators and strategy]
    B --> C[Signal, sizing, capital and risk checks]
    C --> D[Order router and lifecycle]
    D --> E{Account execution mode}
    E -->|LIVE| F[Angel One adapter]
    E -->|SHADOW| G[Virtual adapter]
    F --> H[Execution reports and reconciliation]
    G --> H
    H --> I[Positions, ownership and P&L]
    I --> J[Daily loss, drawdown, trailing, targets and square-off]
    J -->|Exit intent| D
    J --> K[Decision history and dashboard]
```

Share the logic. Keep account, mode, contract, order, position, P&L, protective state and idempotency records isolated. No simulated action may initiate a real submission, modification, cancellation or exit. LIVE must fail closed if durable state or real execution is unavailable.

## Starting evidence

- The 15–16 December SHADOW heartbeats showed zero floating P&L in all 519 observations with open positions. The heartbeat could substitute the entry price when the broker symbol did not match a quote label. Determine separately what the risk manager saw.
- In the observed sample, SHADOW BANKNIFTY positions closed at square-off. LIVE positions closed through trailing protection or drawdown. Different sessions and fills prevent a direct attribution to execution mode.
- The process mode and subscription-selected runner mode could differ. The router previously used process mode for certain lot limits. Compare both settings with the actual adapter.
- The existing EMA20 replay uses a mock risk manager. Its results alone cannot demonstrate equal enforcement of account risk limits.

## First implementation and checks

These changes were first verified locally. See the dated recovery and replay evidence below for the scope of subsequent SHADOW checks.

- **Execution isolation.** A SHADOW process skips incompatible account runners. The broker factory and real order clients also check execution mode. A request tagged SHADOW cannot be submitted through the Angel client even if the current process is LIVE.
- **Prices.** The account P&L sync, SHADOW heartbeat and simulated fills use the same [contract quote lookup](../app/core/dashboard_bus.py) and [age limits](../app/core/quote_freshness.py). A stricter virtual execution limit can still apply. Missing marks make current account P&L unavailable. A requested limit or trigger price cannot replace a missing market price.
- **Order checks.** The router now applies the same lot caps and exit evidence checks in both modes. Explicitly conflicting positions block entries and cannot justify an exit. The router checks product type when supplied. It still requires a product when strict position evidence is requested.
- **Recovery.** New [outbox records](../app/orders/order_outbox.py) preserve execution mode and the exit evidence flag in the existing order JSON. A mismatched snapshot or unverifiable order stays pending reconciliation. A duplicate submission cannot reuse a durable response from the other mode.

**Verification on 18 December 2026.** All 767 tests across 54 selected files passed locally. In the [controlled replay](../tests/integration/test_shadow_live_parity.py), SHADOW and LIVE each calculated a ₹2,337 drawdown and triggered the safety stop once at a test limit of ₹2,000. The replay injects a position into isolated account and risk state, moves the contract to a new label and exercises the real account-loss calculation with broker effects intercepted. It does not replay the full EMA20 signal or reconstruct the historical fills.

Run the focused checks from the repository root in PowerShell. They use test data and broker doubles.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_shadow_live_parity.py tests/integration/test_shadow_order_flow.py tests/brokers/test_angel_client.py tests/brokers/test_shadow_client.py tests/brokers/test_factory.py tests/core/test_order_client.py tests/hub/test_hub.py
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/orders/test_router.py tests/orders/test_router_policy_boundary.py tests/orders/test_router_recovery.py tests/test_order_router_startup_recovery.py tests/test_app_runtime_startup_recovery.py
```

**Before staging**, reconcile any older active outbox rows against the originating account, mode and order history. An older record with no verifiable mode is deferred. In strict startup recovery this can block new entries. Preserve those rows and broker evidence. Do not relabel or resubmit them based on the current process mode.

## Follow-up valuation and risk changes

The [legacy loss calculation](../app/core/risk_manager.py) now values the original holding by stored contract identity and uses the same verified marks for square-off. In a simulated rollover, the reused label previously showed +₹28,996.50 when the held contract was down ₹3,000. The regression now requires −₹3,000 and a single safety action in both modes. No real orders are sent by the tests.

An incomplete valuation publishes unavailable floating P&L, total P&L and total drawdown. The last verified peak is retained. Realized loss and realized drawdown checks continue. With floating protection enabled, an explicit missing mark on an open position blocks new entries even if a cached total exists or the general missing-P&L setting allows entries. Protective exits remain eligible under the existing safety checks. Restored positions require fresh valuation before entries resume. The tests use ₹2,500 drawdown and ₹5,000 daily loss only as fixtures.

The [periodic trailing engine](../app/hub/exit_engines.py) and [stream handoff](../app/runners/multi_instrument_stream.py) check freshness. The 20 December update measures exchange-to-receipt delay and local queue time separately. See the timestamp rules below.

The follow-up local run passed 936 tests across 70 selected files. Run the focused subset below from the repository root in PowerShell.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_shadow_live_parity.py tests/risk/test_risk_engine_behavior.py tests/test_risk_engine_missing_pnl_fail_closed.py tests/core/test_kill_switch.py tests/risk/test_legacy_killswitch_bridge.py
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/hub/test_position_trailing_lock_engine.py tests/hub/test_live_profit_protection.py tests/runners/test_multi_instrument_stream.py tests/test_position_sync_logging.py
```

## Combined exits and protection recovery

The [combined replay](../tests/integration/test_shadow_live_parity.py) starts with one open short and lets each of five protections go first in turn. It uses the EMA20 stop, position trailing, account loss, SIMPLE profit lock and end-of-day exit. The order router and ownership check see a pending cover throughout each run. The broker is intercepted, the synchronous loss exit is adapted into a router request, and realized P&L and session time are supplied by the test.

The original price move still gives ₹2,337 of floating drawdown. Reducing test realized profit from ₹1,200 to ₹1,050 adds ₹150, making total drawdown ₹2,487. The extra change exercises the realized profit lock as well. In each mode the first eligible request submitted one 30-unit buy. The kill switch still activated. The five prescribed schedules verify duplicate prevention while the first request remains pending. Real scheduling, simultaneous dispatch, partial fills and late broker responses still need a full session replay.

- **Sweeps.** A rejected or cancelled exit with no fills no longer consumes a SIMPLE or MULTIPLE sweep when no other order was accepted. Timeouts and uncertain dispatches reserve the attempt for reconciliation. An accepted submission does not establish a fill.
- **EMA20.** After a full exit acknowledgement, an expired pending-exit timer with unknown position state cannot trigger a second exit or re-adopt an unconfirmed position in either mode. A confirmed open position can be managed again.
- **Restart.** The [SHADOW protection backends](../app/pnl/shadow_protection.py) use the existing virtual state directory. Preserve the broker files and the `protection` subdirectory together. The default Docker path is `/app/logs/shadow_state` unless `SHADOW_STATE_DIR` overrides it. Check volume persistence and exclude this state from log cleanup before staging. Each simulation needs its own directory. Previously unsaved peaks cannot be reconstructed from the new files.
- **Position identity.** A same-direction partial fill retains the virtual entry timestamp. A new holding starts a new peak. Account peaks reset on a new trading date. Corrupt or mismatched state requires investigation. LIVE continues to use PostgreSQL. The [restart tests](../tests/integration/test_shadow_protection_restart.py) recreate managers and use temporary SHADOW files and an isolated LIVE storage double.
- **Mixed deployment.** A LIVE process uses LIVE protection stores. The router blocks new orders that increase SHADOW exposure and defers mixed-mode pending replays. Only confirmed virtual positions are eligible for routed SHADOW exits. Complete account isolation and mode-transition reconciliation remain open under #404.
- **Kill switch.** A trailing exit in SHADOW or LIVE waits if the configured kill-switch provider fails, returns no manager or cannot give a definite answer. After the provider confirms the switch is inactive, the engine checks the position again. This guard does not clear a tripped switch.

## Repeatable virtual partial fills

When `SHADOW_RNG_SEED` is set, the [virtual adapter](../app/brokers/shadow_client.py) now uses the seed, tenant and virtual order ID. The ID carries the account and saved sequence number. Use an empty, isolated state directory for a new replay. Keep the same directory for a restart within that replay. The first run with this implementation can differ from earlier seeded simulations because the old calculation depended on Python's process-specific hash. Unseeded simulations remain random.

The [replay tests](../tests/brokers/test_shadow_client.py) use 20 buy orders of 10 units at ₹100, a 50% partial-fill probability and two restarts. Order IDs, quantities and prices repeat for each seed. Changing only slippage from zero to 10 basis points raises the price by ₹0.10 while preserving the quantity sequence. These tests compare immediate responses. The delayed market order checks below cover the rest of the order.

Run these focused checks from the repository root in PowerShell.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_shadow_protection_restart.py tests/hub/test_live_profit_protection.py tests/integration/test_shadow_live_parity.py tests/hub/test_exit_engines_integration.py
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/orders/test_router_recovery.py tests/strategies/test_ema20_strategy.py tests/strategies/test_ema20_pending_exit_guard.py
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/hub/test_position_trailing_lock_engine.py tests/brokers/test_shadow_client.py
```

## Historical baseline on 20 December 2026

The [capture tool](../scripts/replay/capture_parity_session.py) reads the dated Windows Docker logs. It uses the timestamps inside the records because a later folder can contain exits from a previous session. It selects strategy sizing and cooldown overrides, process modes, signal counts, risk observations, rejection categories, reported quotes at simulated fills, completed 30-second bars and order evidence. A LIVE process and a SHADOW order are distinct observations. Broker acknowledgements with zero fills require a matching terminal report. Ambiguous identities stop capture.

Keep both exports and financial results in the ignored local artifacts folder. Run from the repository root in PowerShell. Use an unused filename for each new export.

```powershell
New-Item -ItemType Directory -Force .artifacts | Out-Null
$session = '.artifacts\parity-session-local.json'
.\.venv\Scripts\python.exe -I -B scripts\replay\capture_parity_session.py 'C:\ProgramData\phoenix\logs' 2026-12-15 2026-12-18 $session
.\.venv\Scripts\python.exe -I -B scripts\replay\replay_parity_session.py $session
```

The [offline replay](../scripts/replay/replay_parity_session.py) runs twice in fresh processes with a minimal environment, an in-memory dashboard and a guard against network calls, child processes and file writes. It uses recorded event times, stable aliases and integer paise. The report compares direct and mapped prices, recreates the old entry-price fallback, and separates modes and intraday books. It rejects partial fills and unresolved acknowledgements in this baseline. A historical rejection is a recorded decision. Full strategy regeneration and CI comparison are separate Phase 6 checks.

| Session (IST) | Retained observations |
| --- | --- |
| 15 December | Two simulated fills. All 259 open-position heartbeats showed zero. Five had complete recent bar coverage. |
| 16 December | Six simulated fills. All 260 open-position heartbeats showed zero. Fifty-six had complete recent bar coverage. |
| 17 December | One unmatched simulated opening and four LIVE terminal fills. The virtual position remained separate from LIVE. |
| 18 December | Four LIVE terminal fills, 42 risk rejections, one capital rejection and 52 lot-cap rejections. Reconciliation includes two additional external trade records outside the router. |

Two independent exports yielded the same 6,882 events. The old lookup reproduced all 519 zero readings. For 61 readings a same-day 30-second label close within the 120-second test limit gave a different valuation. The remaining 458 had insufficient coverage. Bar closes are proxies, and names alone cannot prove the full historical token mapping. The four retained entry risk checks on 15–16 December logged zero unrealized P&L. The logs do not preserve every tick, strategy input, runtime override, intermediate risk decision or upstream timestamp. These results cannot establish how often a historical exit should have fired.

## Phase 6 comparison on 22 December 2026

The [incident replay and corrective backlog](observations/SHADOW-2026-12-22-replay.md) cover the complete retained SHADOW ledger and account protection in both modes. The [comparison gate](../.github/workflows/ci.yml) checks the replay alongside paired EMA20, order lifecycle, risk and virtual execution tests. Price evidence consists of observed fills, selected contract bars and recorded peak and breach values. Production decision tests remain separate from retrospective strategy sensitivity comparisons.

## Quote timing and position snapshots

The [SmartAPI WebSocket 2.0 specification](https://smartapi.angelbroking.com/docs/WebSocket2) identifies the exchange feed timestamp in milliseconds. Phoenix uses this field for mark age. A separate last-trade timestamp can describe an older trade. A local clock offset affects the upstream estimate.

| Measurement | Meaning |
| --- | --- |
| `stream_tick_upstream_lag_ms` | Local UTC callback time minus exchange feed time. Includes upstream processing and clock differences. |
| `stream_tick_processing_lag_ms` | Monotonic time between enqueue and dispatch, including local backlog. |
| `stream_quote_rejected_total` | Rejections by reason, including missing or invalid feed time, future, stale, invalid price and out-of-order quotes. |
| Position `last_ok_ts` | Local UTC receipt of a successful position response, before valuation work. It establishes snapshot freshness only. |

An untimed broker position LTP stays available for reconciliation. It cannot refresh or replace a dashboard quote. With a controlled SDK packet, 119 seconds upstream plus two seconds in the queue exceeded the 120-second option threshold. Both modes refused the stale mark. A 300 ms upstream delay plus 200 ms in the queue produced matching account, risk and trailing valuations and a valid virtual fill. This is an injected delay test. Market-hour latency distributions still require observation.

Run the replay and valuation checks locally with network-independent fixtures.

```powershell
$env:PYTHON_DOTENV_DISABLED = '1'
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/scripts/test_parity_session.py tests/integration/test_shadow_live_parity.py tests/runners/test_multi_instrument_stream.py tests/test_position_sync_logging.py tests/test_position_sync_stale_close_guard.py tests/runners/test_account_runner_positions_no_wipe.py
```

## Account mode changes and issue #404

The incident involved a running backend that changed account runners while its EMA20 strategy kept a simulated short. The [Hub](../app/hub/hub.py) now holds entries for that account when a subscription changes mode. A LIVE process still blocks new simulated exposure in a SHADOW subscription. Changing a subscription cannot promote a SHADOW deployment to LIVE.

1. Phoenix verifies the tenant, account, process, runner, execution adapter and the broker client behind that adapter. A LIVE process requires durable processed-fill markers even if an environment override disables the strict setting.
2. The [runner](../app/hub/account_runner.py) keeps polling while the [router](../app/orders/router.py) defers new entries and pending submission replays. Confirmed reducing exits on the existing LIVE runner retain their normal checks. An open real position keeps the LIVE runner in place. A submission or cancellation in progress must finish before a switch. A newly observed fill requires another position poll.
3. The [transition checks](../app/hub/mode_transition.py) require new snapshots from the destination itself. Missing, stale, future or cached evidence cannot establish a flat account. Active orders, unsettled ownership, unexplained position peaks, pending trailing exits and strategy or risk exposure keep entries blocked.
4. An identified SHADOW position can remain in the virtual broker file while Phoenix verifies LIVE. During the handoff, the existing [audited clear](../app/dashboard/admin_routes.py) requires verified flat evidence, a reconciled ownership ledger and a durable update of the same position generation. Force cannot release this hold. A successful clear notifies only the matching virtual entry by tenant, account, symbol, label and opening order ID. The Hub checks again before admitting entries. No automatic deletion of real positions, peaks or virtual broker files is part of the handoff.

When the multi-hub readiness check encounters a hold, `/readyz` returns HTTP 503 with `mode_transition_pending` and the reasons. Look for `MODE_TRANSITION_HELD` and `MODE_TRANSITION_VERIFIED` in the backend log. An eligible EMA20 bar suppressed by a managed position logs `EMA20_ENTRY_SUPPRESSED`. A subscription gap with an unseen source position book produces `prior_runner_evidence_missing`. Reconcile the previous mode before retrying. Do not delete records to get a green readiness response.

The [local transition tests](../tests/integration/test_execution_mode_transition.py) use fake control-plane data, a temporary virtual state directory, broker doubles and a database double. They retain one EMA20 instance, call its eligible-bar entry method and verify exactly one later mock bridge call after reconciliation. The initial SHADOW acknowledgement is injected to reproduce legacy state. This test does not generate a live market signal or place a real order.

Run these checks from the repository root in PowerShell.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_execution_mode_transition.py tests/orders/test_router_recovery.py tests/dashboard/test_clear_position_record.py tests/orders/test_trade_processed_store.py tests/hub/test_hub.py
```

## Restart during a mode change

The next PostgreSQL deployment needs [migration 027](../migrations/027_execution_mode_checkpoints.sql) and [migration 028](../migrations/028_profit_lock_peak_observation.sql) through the [existing migration runner](../scripts/run_migrations.sh) before backend startup. They add one checkpoint per broker account and an observation flag to the account profit lock. Neither migration changes old peak amounts, positions, trades or risk limits. The first run has no checkpoint history of earlier deployments. Schedule enrollment while flat and reconcile any outstanding activity against the original broker and order history.

The [checkpoint store](../app/hub/mode_checkpoint.py) uses the PostgreSQL control plane. LIVE requires it. A SHADOW process without PostgreSQL still holds transition state in memory and cannot demonstrate restart parity.

| Saved phase or symptom | What Phoenix does | Operator action |
| --- | --- | --- |
| First enrollment or `VERIFYING` | Holds entries. Requires the selected runner to fetch fresh balance, positions and orders and pass the account checks. | Check the account, adapter, orders, position records, ownership and protection state. Wait for verification. |
| `DRAINING` | Keeps the original runner while it reconciles exposure and submissions. A verified change records the destination as `VERIFYING` before retiring the original runner. | Protect any real position and reconcile the source first. |
| `prior_runner_evidence_missing` | The requested mode differs from the saved one and the source runner is absent. Phoenix creates neither client for that account. | Verify any real exposure directly with the broker. Under an authorized recovery, restore the prior subscription and compatible process, verify that account, then retry the change with its runner present. |
| `mode_checkpoint_unavailable` | A failed read prevents startup of the account runner. A failed release keeps the hold in place. Stale revisions cannot overwrite newer decisions. | Check migration status, database connectivity, tenant mapping and competing instances. Preserve the checkpoint. |
| `ACTIVE` | The same mode uses normal startup and trading checks. | Verify readiness and independent safety gates before considering entries. |

On restore, the [order outbox](../app/orders/order_outbox.py) must corroborate a virtual entry with a single matching terminal SHADOW fill. Missing, contradictory or ambiguous evidence cannot authorize a virtual clear. During a handoff the audited clear now runs in an explicit transaction. It verifies the position generation and flat evidence again before commit. A late order detected during that check rolls back the update. A fresh broker poll that invalidates the evidence during a checkpoint write also blocks that change.

The [isolated PostgreSQL test](../tests/integration/test_mode_checkpoint_postgres.py) creates temporary password-protected loopback databases. It interrupts checkpoint writers before and after commit, then exercises both transition directions across six fresh Python processes running the Hub, lifecycle and durable stores with broker doubles. It checks the missing-source hold, restoration of the previous runner, newly polled destination evidence and final admission. The deployed Docker checks stay in SHADOW.

### Phase 1 recovery and verification on 20 December

An old book may contain a valid virtual fill yet lack proof of its tenant. A missing tenant, ambiguous execution tag or unreadable book now produces an `unverified_shadow_snapshot` hold. The simulator permits inspection of well-formed legacy rows but cannot schedule fills, place orders or cancel orders from that book. A new SHADOW runner cannot use an empty simulated position list to erase source ownership while verification is pending.

1. Preserve the original book and matched database evidence. Check tenant, account, instrument, side, product, quantity, order identity, timestamps, execution tags and price together. Historical virtual order IDs can repeat. The outbox now scopes terminal updates to the tenant, account, strategy, Hub order and broker order. New unseeded virtual orders also carry a unique suffix.
2. Review active submissions, outstanding reservations, fills, lifecycle records, ownership, real or external trades, strategy memory, P&L and protection peaks. An unfamiliar outbox status blocks handoff. Before committing a transition, the Hub checks the account and latest snapshots again with dispatch reserved.
3. For a verified, obsolete simulation, use an authorized offline recovery with a private backup and a conditional transaction. Stop on a mismatched row, an intervening order or unexplained exposure. Keep the order history. Never manufacture a closing fill, clear a safety stop, or assign a tenant based on a filename alone.
4. After restart, require the selected runner, a fresh position and order poll, an ACTIVE checkpoint and HTTP 200 at `/readyz`. Check safety state separately. End-of-day cancellation can inspect the full order history, but only nonterminal orders belong in the active-order list.

For the recovered incident, the historical book contained 11 completed simulated orders. A single old short matched the historical SHADOW acknowledgement. A later simulated cover was rejected with zero filled units. The exact contract, quantity, SHADOW operating window, submission records and absence of conflicting trade evidence identified the reconstructed ownership and reservation. The original book and matched rows were backed up and verified before retirement. The recovery preserved all 11 orders, cumulative fees, realized results and order sequence. No change to the kill switch or historical LIVE trades was required.

Run the PostgreSQL process tests in Windows PowerShell with PostgreSQL tools on the path.

```powershell
.\.venv\Scripts\python.exe -I -B tests\integration\test_mode_checkpoint_postgres.py
```

## Effective settings and decisions

The [paired settings tests](../tests/integration/test_mode_settings_parity.py) use synthetic balances and account identifiers. They exercise both precedence examples and the limits observed in the running SHADOW deployment. The [Phase 3 checks](#phase-3-risk-verification-on-20-december-2026) distinguish the two.

| Consumer | Source and verified behavior |
| --- | --- |
| EMA20 and router | EMA20 tries underlying-specific lots, general lots, underlying-specific quantity and general quantity in that order. An environment value takes priority over the corresponding strategy parameter. The router applies YAML default lot caps and then overrides individual fields for the underlying. |
| Stream risk manager | `RISK_MAX_DAILY_LOSS` and `RISK_MAX_INTRADAY_DRAWDOWN` override their YAML counterparts. `RISK_DAY_LOSS_LIMIT` is a separate input. The test resolves ₹10,000 and ₹3,000 in YAML to ₹5,000 and ₹2,500 with explicit environment settings. |
| Hub risk and capital settings | The [runtime provider](../app/config/runtime_config.py) merges global, tenant/account and strategy overrides in that order. Both modes now reject protected changes without the existing valid, time-limited approval. The audit identifies the actual mode. The Hub risk engine prefers the resolved daily loss over its account fallback. An approved strategy value can therefore differ from the stream limit. Compare both values before promotion. |
| Capital sizing | The capital engine caches `CAPITAL_LIMITS_JSON`. It chooses the first matching tenant/account, account, tenant, default or wildcard entry. With a ₹9,000 order cap, ₹200 unit price and 30-unit lots, enabled resizing reduces 60 units to 30. |
| Short-option margin | Both modes now enforce the margin check by default, including when configured as `off`. With capital checks enabled and two lots at ₹80,000 margin each, both admit ₹160,000 and reject ₹159,999.99. An explicit `CAPITAL_MARGIN_CHECK_MODE=shadow` remains report-only in both modes. Check that setting separately from `TRADE_MODE`. |

Run the focused checks in PowerShell. The second command requires installed PostgreSQL binaries on PATH and the installed psycopg driver. It uses a disposable cluster and never takes a deployment connection string.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_mode_settings_parity.py tests/integration/test_execution_mode_transition.py tests/config/test_runtime_config.py tests/data/test_schema_guard.py tests/risk/test_capital_engine.py
.\.venv\Scripts\python.exe -I -B tests/integration/test_mode_checkpoint_postgres.py
```

## Phase 3 risk verification on 20 December 2026

Read-only checks on the SHADOW deployment at `f5c09bd` compared the container environment, its strategy YAML and the enabled PostgreSQL account. Runtime overrides and automatic runtime override activation were disabled. These values describe the inspected deployment only. The recovered historical sessions lack enough configuration evidence to establish every original setting.

| Protection | Effective setting and paired check |
| --- | --- |
| Sizing | All six underlying-specific EMA20 settings selected one lot. The YAML trade and open caps were one lot each. Capital resizing was enabled. |
| Capital | The account limits in Docker matched PostgreSQL. The order cap was ₹500,000 and gross exposure cap was ₹1,000,000. The capital engine accepted the exact caps and rejected one paisa more. Short-option margin was enforced with a ₹200,000 minimum per lot. |
| Daily loss | PostgreSQL, Docker and YAML agreed on ₹10,000. Both realized and floating cases held at ₹9,999.99 loss and tripped at ₹10,000 with drawdown isolated. The ₹5,000 case remains a separate regression. |
| Drawdown | YAML supplied ₹2,500. The runtime had no overriding environment value. Checks cover zero and positive peaks at ₹2,499.99 and ₹2,500. With both loss limits enabled, drawdown can trip first. |
| Account profit lock | The SIMPLE sweep uses realized P&L. It arms at ₹10,000 and allows 10% giveback, with signal checking enabled. At a ₹12,000 peak the floor is ₹10,800. An entry check cannot start the protective sweep cooldown. |
| Position trailing | Tick evaluation and periodic trailing were enabled with a ₹500 activation floor and 10% giveback. A ₹600 peak holds at ₹540 and breaches at ₹539.99. |
| Session close | The NFO fixture held at 15:19:59 IST and allowed the end-of-day exit at 15:20:00. The inspected deployment excludes MCX from that scheduled exit. |

The [combined replay](../tests/integration/test_shadow_live_parity.py) runs five first-exit orderings per mode for two sets of limits. The second set changes realized P&L from ₹12,000 to ₹10,799.99 alongside the ₹2,337 floating reversal. Both modes trip at ₹3,537.01 total drawdown and send exactly one 30-unit cover through the intercepted transport. The accepted reason matches the first eligible protection. The [EMA20 replay](../tests/integration/test_ema20_mode_replay.py) separately holds one paisa inside the stop and target before testing equality, matching the reason, quantity, realized P&L and retry behavior with scripted fills.

The [amount comparison](../app/core/amounts.py) treats differences of at most ₹0.000000001 as equality to absorb floating-point noise. An exact ₹2,500 loss can otherwise appear as ₹2,499.9999999999995. Tests also check a ₹540.18 trailing floor and a ₹10,800.63 account floor. Stored prices, P&L, configured thresholds and one-paisa differences are preserved.

Under the strict policy a cached stream reading cannot authorize an entry or adjustment with missing Hub P&L. An unreadable open-position basis cannot reduce gross exposure by omission. Dedicated exits still run through position and ownership checks. The [storage tests](../tests/integration/test_mode_checkpoint_postgres.py) exercise denied reads, writes and position deletes against a temporary PostgreSQL cluster and a temporary SHADOW directory. A failed write preserves the observed peak in memory and releases the unused cooldown. The next successful decision survives restart. An unavailable account lock blocks its entries without stopping checks for a second account. A peak never saved before a process crash still requires reconciliation.

Run the focused checks from the repository root. The second command starts its own isolated PostgreSQL cluster and requires local PostgreSQL binaries.

```powershell
$env:PYTHON_DOTENV_DISABLED = '1'
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_shadow_live_parity.py tests/integration/test_mode_settings_parity.py tests/integration/test_ema20_mode_replay.py tests/pnl/test_position_trailing_lock.py tests/test_risk_engine_missing_pnl_fail_closed.py
.\.venv\Scripts\python.exe -I -B tests/integration/test_mode_checkpoint_postgres.py
```

These are local decision and recovery checks. The running deployment and its risk settings were left unchanged. Real broker timing, session observation and release approval remain in later phases.

## Account isolation and recovery checks on 19 December

The [P&L store](../app/pnl/state_store.py) now prefixes the configured PostgreSQL table, Redis key prefix or Firestore collection with `shadow_` for SHADOW. For the default PostgreSQL deployment, LIVE continues to use `pnl_snapshots` and SHADOW uses `shadow_pnl_snapshots`. The existing PostgreSQL store initializes its own snapshot table. The LIVE configuration must avoid the reserved prefix. A configured durable backend that cannot initialize blocks startup in either mode. Explicit in-memory SHADOW runs do not prove restart persistence.

**Prior records require review.** Historical untagged or incorrectly labeled rows are unchanged. Do not copy a mixed snapshot into the new SHADOW table, discard the old basis or assume old LIVE totals are correct. Reconcile same-day fills, fees and open quantities against their original source before promotion. Recovery of legacy open SHADOW positions with a missing cost basis requires investigation.

- The [trade writer](../app/orders/order_lifecycle.py) carries the execution mode and virtual flag into the PostgreSQL trade ledger. The [external fill reconciler](../app/orders/external_fill_reconciler.py) excludes simulated orders. Virtual orders, fills and daily snapshots skip legacy BigQuery reporting paths that lack a mode field. Use the tagged ledger for comparison.
- A SHADOW runner inside a LIVE process is limited to recovery and verified reductions. Its broker polls cannot overwrite the LIVE account's P&L or reconcile the real book as flat. Simulated fills and sweeps cannot update the shared LIVE account or trailing peaks. Use a dedicated SHADOW process for a complete rehearsal.
- A handoff checks for a fresh flat valuation, finite P&L, zero gross exposure and no remaining open fill basis. A missing or different saved peak compared with an active same-day in-memory peak keeps entries blocked. A loss of all historical evidence still needs independent reconciliation.
- Two independently identified virtual positions can now be cleared one at a time after a verified flat LIVE poll. Each clear needs its own audit reason and exact account, entry, label and symbol evidence. A missing or conflicting identity keeps the hold. Clearing one holding never authorizes another entry while the second remains unresolved.

### Account profit lock

The [profit lock manager](../app/pnl/profit_lock.py) previously discarded a peak above three times the daily target on its next evaluation. That heuristic also discarded legitimate peaks. A new observation now records `peak_observed` in PostgreSQL or the SHADOW state file. The flag means the evaluator saw the value in its input. It does not certify that historical fills were correct.

For an older, unobserved peak above the existing threshold, `unverified_profit_lock_peak` preserves the evidence. The profit guard blocks new entries and the old peak alone cannot request a sweep. Review the original ledger and lock state. A new observation at or above that peak can confirm it. Do not edit the flag or lower the peak to release the hold.

The temporary PostgreSQL tests persisted −₹300 in LIVE and +₹750 in SHADOW for the same synthetic account, then reloaded each independently. At a ₹1,000 target and 10% giveback, the observed ₹4,000 peak survived a restart and required an exit at ₹3,599.99. The same amount in an unverified legacy row caused a hold and no automatic exit. Separate worker processes exited abruptly either side of the checkpoint commit in both directions. The next reader recovered the source in `DRAINING` before commit and the destination in `VERIFYING` after commit. The parent database stayed running.

## EMA20 paired replay

The [bar and tick test](../tests/integration/test_ema20_mode_replay.py) supplies the same bar, indicator values and option quotes to EMA20, the strategy bridge, router, capital and risk checks, ownership, lifecycle and P&L. An eligible bar sells one 30-unit call lot. Repeating the bar must leave one entry. A ₹90 tick triggers the strategy's take-profit cover. The SHADOW adapter models the fills and a local double returns the prescribed LIVE fills. No broker connection is used.

| Synthetic execution | Sell | Buy back | Realized P&L | Difference from matched fills |
| --- | ---: | ---: | ---: | ---: |
| SHADOW and LIVE with identical prices | ₹100.00 | ₹90.00 | ₹300.00 | ₹0.00 |
| LIVE double with a ₹0.25 higher exit | ₹100.00 | ₹90.25 | ₹292.50 | −₹7.50 |
| SHADOW with one adverse ₹0.05 tick per side | ₹99.95 | ₹90.05 | ₹297.00 | −₹3.00 |

The replay sets fees to zero. The matched SHADOW case explicitly sets `SHADOW_SLIPPAGE_MIN_TICKS=0` because zero basis points alone leaves the minimum tick in effect. Production simulation settings are unchanged. An immediate complete fill now sets the [EMA20](../app/strategies/ema20_strategy.py) option stop and target from the fill average even if the option tick has yet to reach the strategy. Pending, partial, quantity-mismatched or invalid-price acknowledgements cannot confirm a fill price.

Run the focused checks from the repository root. The temporary database command is listed above.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_ema20_mode_replay.py tests/integration/test_execution_mode_transition.py tests/hub/test_live_profit_protection.py tests/pnl/test_pnl_state_store.py tests/orders/test_router_recovery.py tests/strategies/test_ema20_strategy.py
```

## Order lifecycle and restart evidence on 20 December

The [order replay](../tests/integration/test_order_lifecycle_parity.py) compares the SHADOW adapter against scripted LIVE reports. It uses the account runner's order and position polling, an isolated lifecycle service and synthetic price ticks. Each run sells 60 units in two 30-unit lots at an initial ₹100. The order fee is ₹2 plus ₹0.10 per executed unit. The cover fills at ₹90.

| Event | Executed entry | Average entry | Total entry and exit fees | Net realized after cover |
| --- | ---: | ---: | ---: | ---: |
| Cancel after 999 ms | 30 | ₹100 | ₹10 | ₹290 |
| Cancel at 1,000 ms with a fresh ₹110 quote | 60 | ₹105 | ₹16 | ₹884 |

The second cancellation loses the race to the scheduled fill. Both modes return to flat before entering the same contract at ₹120. Duplicate acknowledgements, an older open report and delayed reports from the previous holding leave the new position and realized P&L intact. A retry of the EMA20 cover after flat is rejected for missing position evidence. Losing a quote after the risk checks now rejects the virtual entry once and releases ownership. A one-paisa margin shortfall stops the entry before either adapter is called.

### Simulation rules and limits

- `SHADOW_PARTIAL_FILL_PROB` still defaults to zero. When a split is selected, the first fill uses half the lots rounded down. A single known lot stays whole. Missing lot metadata falls back to individual units.
- For DAY market orders, `SHADOW_PARTIAL_FILL_DELAY_MS` defaults to 1,000. The adapter checks for a due remainder on the next broker read, submission or matching cancellation. It prices the remaining units using a fresh contract quote and the configured slippage. The effective delay depends on polling. A stale or conflicting quote leaves the remainder pending. A change of trading date in India expires it. The model does not simulate an exchange close auction or order queue.
- The virtual snapshot records the due time, contract token, cumulative fees and remaining per-unit fee rate. A legacy partial order without a schedule stays pending until reconciled or cancelled. Keep the same price and slippage settings during a replay. Cancellation preserves executed units and charges. An unknown order, wrong symbol or completed order cannot be cancelled.
- SHADOW and LIVE both retain terminal reports in the full order snapshot and exclude filled orders from the active list. The lifecycle books one cumulative trade at the terminal report. See Phase 5 below for margin, liquidity and order eligibility.

### Finding the first difference

The [comparison helper](../tests/integration/parity_trace.py) assigns order numbers in first-seen order and measures milliseconds from the replay start. It compares structured fields from the [EMA20](../tests/integration/test_ema20_mode_replay.py), order and [risk](../tests/integration/test_shadow_live_parity.py) scenarios. It reports the first differing field or missing event. For example, a changed exit prints `event 2 (exit) price_paise SHADOW=9000 LIVE=9025`. The risk replay checks the peak, drawdown and kill-switch decision at both marks. The historical baseline above covers retained observations. Full strategy regeneration and production broker timing remain unverified.

### Isolated Docker restart

The [smoke test](../scripts/smoke/shadow_restart.py) uses the local `phoenix:latest` image for installed dependencies and copies the checkout's backend source into a disposable container. It uses `postgres:16-alpine` on isolated loopback, no published ports or host mounts, and a generated database credential. It applies and verifies the migration set with the repository runner. FastAPI starts with strict schema validation, the Hub enabled and the stream worker disabled. A synthetic SHADOW runner polls the virtual book. Each boot must pass `/health` and `/readyz`.

The first migration-only installation uncovered missing dashboard objects. [Migration 029](../migrations/029_dashboard_users.sql) creates the users table and case-insensitive email index when absent, matching the Docker Desktop and OCI preflight scripts. It creates no accounts and leaves an existing named index unchanged. A pre-existing table with duplicate emails and no matching index requires investigation before a rollout. Do not bypass a failed schema check. Include migrations [027](../migrations/027_execution_mode_checkpoints.sql), [028](../migrations/028_profit_lock_peak_observation.sql) and 029 in any future candidate.

The first boot stores a 30-unit partial fill. The next boot completes it at the new price. The third recovers one filled order, a 60-unit short at ₹105 and ₹8 in charges. Both restarts use a zero-second Docker stop timeout. The synthetic runner is created by the test during application startup. The database stays running. This leaves the production entrypoint, real account discovery, SHADOW-to-LIVE handoff under load, nginx, OCI and rollback for separate staging checks.

Use the repository root in PowerShell. The PostgreSQL command needs local PostgreSQL binaries. The Docker command requires both local images and removes only its own test containers.

```powershell
$env:PYTHON_DOTENV_DISABLED = '1'
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_order_lifecycle_parity.py tests/integration/test_ema20_mode_replay.py tests/integration/test_shadow_live_parity.py tests/brokers/test_shadow_client.py tests/brokers/test_execution.py
.\.venv\Scripts\python.exe -I -B tests/integration/test_mode_checkpoint_postgres.py
.\.venv\Scripts\python.exe -I -B scripts/smoke/shadow_restart.py
```

## Phase 4 lifecycle verification on 21 December 2026

The [PostgreSQL scenarios](../tests/integration/test_mode_checkpoint_postgres.py) use a temporary database and scripted broker reports in each mode. No exchange orders are sent. The [EMA20 tests](../tests/strategies/test_ema20_strategy.py) exercise stop loss, trailing, giveback and scheduled square-off after a label change under both mode settings (#403).

| Replay | Expected outcome in each mode |
| --- | --- |
| #405 first short of 30 at ₹875.20, cover at ₹853.15 | The original strategy realizes ₹661.50. A stale open order prevents flat recovery until a clean poll arrives. |
| Same contract sold again at ₹877.65, end-of-day cover at ₹874.30 | A distinct position opens. At 15:20 IST one cover is sent. A restart while it is pending, a delayed first cover and a duplicate second report leave four ledger rows, ₹762 realized before fees and no owner or open quantity. |
| Partial manual close and final close | A 30-unit short at ₹100 falls to 20 units after a cancelled order executes 10 at ₹90. The last 20 close at ₹95. Realized P&L totals ₹200. Scripted LIVE uses external orders. SHADOW rejects those reports and processes equivalent virtual covers. |
| Write interrupted before the ledger insert or after the outbox update | The PostgreSQL transaction rolls back. The acknowledged response remains recoverable. Restart books it once without resubmitting, even if an older open report arrives. |

The PostgreSQL path commits the processed marker, P&L snapshot and trade together. A routed submission also completes its matching outbox row in that transaction. Acknowledged order IDs cannot be replaced by another order with the same symbol, side and quantity. Position projections and ownership still reconcile separately against fresh account evidence. A manual execution keeps the `__external__` ledger attribution and can reduce a unique, compatible opening basis. An unavailable ownership lookup defers the import.

Run the PostgreSQL and Docker commands above from the repository root. To repeat just the four Phase 4 database cases, set `$env:PYTEST_ADDOPTS = '-k phase4'` before the PostgreSQL command and remove that temporary setting afterwards. The checks cover the tested restart boundaries. Market sessions, real broker latency, rollback and promotion remain in Phase 8.

## Phase 5 virtual execution on 21 December 2026

The [SHADOW adapter](../app/brokers/shadow_client.py) owns simulation. The [pricing functions](../app/brokers/shadow_execution.py) use one fresh, matching contract tick after the configured latency. Buys use the ask and sells use the bid. An Angel SNAP_QUOTE packet supplies the best available price and displayed units for each side. The feed subscription is unchanged. A newer price-only packet clears both sides. Missing requested sides in a one-sided book, invalid sizes and crossed quotes prevent immediate execution.

When both sides are absent, fills use LTP with half the configured fallback spread on the adverse side. Default fallback spread is zero. Missing size uses the configured fallback units. Zero means unknown depth and no additional size impact. Each lot or fraction beyond known depth costs one additional tick by default. The price also includes the existing 2.5 basis points of slippage with a one-tick minimum and adverse rounding. One tick defaults to ₹0.05. This top-of-book model does not reconstruct an exchange queue, consume liquidity across accounts or guarantee a broker fill.

DAY limits wait for an eligible effective price. A stop latches on LTP, then a stop-limit also requires its limit. The adapter samples on reads, placements and cancellations, so an intrapoll price excursion can be missed. Resting orders expire on the next trading date or on crossing 15:30 IST for NSE, BSE, NFO and BFO. A due fill wins a cancellation race. IOC cancels any unfilled balance. A stored order keeps its pricing, trigger, split, fee and reservation terms across a restart. Unverified pending records block new exposure. A legacy holding with no recorded margin withholds the opening balance until it closes.

Available funds equal the initial balance plus realized gross P&L, less charged fees, held margin and outstanding entry reservations. The adapter uses the existing capital estimator and account settings. It checks again at execution, releases unused reservations on cancellation and reduces held margin as units close. A verified reduce-only order cannot reverse a position. Estimates exclude portfolio offsets and exchange-specific margin calculations. Fees and random partial fills remain zero by default until configured. The [SHADOW Compose overlay](../docker-compose.shadow.yml) lists all deployment defaults. Use `SHADOW_RNG_SEED` only with an isolated replay book. The deployed book keeps collision-resistant order IDs.

### Repeatability evidence

The [fixed-stream test](../tests/integration/test_shadow_execution_model.py) buys 60 units in two lots with a seed of 406. It starts at ₹100, moves to ₹101 after 100 ms and observes ₹102 after 1.2 seconds. A restart separates the fills. The baseline forces a split, zero latency, zero spread, zero slippage and zero impact. The fallback size is 15 units. Only the named input changes in each row.

| Changed input | Average buy | Total fees | Margin held | Explanation |
| --- | ---: | ---: | ---: | --- |
| None, repeated | ₹101.00 | ₹0 | ₹6,060 | Equal lots at ₹100 and ₹102 |
| 150 ms latency | ₹101.50 | ₹0 | ₹6,090 | First fill sees the uptick |
| Two-tick spread | ₹101.05 | ₹0 | ₹6,063 | Half the spread on both buys |
| Two impact ticks per excess lot | ₹101.10 | ₹0 | ₹6,066 | Each slice exceeds displayed size |
| ₹2 per order | ₹101.00 | ₹2 | ₹6,060 | Fixed charge applies once |
| ₹0.10 per unit | ₹101.00 | ₹6 | ₹6,060 | Charges follow executed quantity |
| No split | ₹100.00 | ₹0 | ₹6,000 | Both lots execute immediately |

Run the two test files below and the isolated Docker smoke command above from the repository root.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/integration/test_shadow_execution_model.py tests/ops/test_shadow_session_review.py
.\.venv\Scripts\python.exe -I -B scripts/ops/shadow_session_review.py --preview
```

### Trading session review

The [local reviewer](../scripts/ops/shadow_session_review.py) and [read-only probe](../scripts/ops/shadow_session_probe.py) inspect Docker logs, public readiness, SHADOW mode, safety, open exposure, the execution checkpoint, trade markers and ledger. The opening review covers 08:55–09:00 IST. Hourly windows end at 10:00 through 15:00. The closing review covers the last half hour, writes a daily report, updates the local checklist and opens or updates a GitHub issue per distinct finding. A 15:40 retry only handles incomplete work. Later runs can backfill retained logs and flag missing snapshots. Reports use fixed classifications and aggregates. Raw logs, account identifiers and credentials stay local.

The Windows task `Phoenix SHADOW reviews 2026-12-21` uses the signed-in user's Docker Desktop, Python environment and GitHub CLI. Keep the PC awake and connected. The [installer](../scripts/ops/install-shadow-reviews.ps1) selects ten weekdays from the supplied start date, excluding NSE and BSE holidays listed in the repository. The registered dates are 21–24 and 28–31 December 2026, then 1 and 4 January 2027. Verify later calendar changes separately. The [first report](observations/SHADOW-2026-12-21.md) covers the earlier image. Market observation of Phase 5 starts with the next session.

## Delivery sequence

Effort estimates are planning ranges. A phase is complete only after its acceptance checks pass. Use small, separately reviewable changes.

| Phase | Work | Evidence to advance | Estimate |
| --- | --- | --- | --- |
| 0 · Baseline | Capture redacted settings, clock, signal, quote and order events. Reproduce each defect in isolated tests. Use test storage, a fixed clock and a broker double. | A failing test demonstrates each discrepancy. No production credentials, orders or state are used. | 1 day |
| 1 · Execution mode | Resolve the effective mode per account. Validate deployment policy, subscription, runner and adapter. Reconcile changes alongside [#404](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/404). | Mismatches block new exposure with an explicit reason. Real positions remain protected. No virtual state crosses the boundary. | 1–2 days |
| 2 · Valuation | Resolve a fresh quote for the exact contract through symbol, token and current label. Share valuation rules across broker simulation, heartbeat, P&L, dashboard and risk. Report missing or stale data explicitly. | Quote changes, missing marks, rollovers and the drawdown example below agree across all consumers. | 1–2 days |
| 3 · Risk | Compare effective settings and gates for sizing, lots, capital, margin, daily loss, drawdown, profit lock, trailing, stops, targets, duplicate prevention and session close. Retain LIVE safeguards. | Test each boundary and then all protections together. Both modes produce the same decision, reason and quantity for identical evidence. | 2–3 days |
| 4 · Lifecycle | Exercise a common submission, acknowledgement, pending, fill, exit, flat and re-entry sequence. Reconcile virtual positions using the virtual adapter. | Partial and late fills, rejection, cancellation, retries and restart recover once. No phantom positions or duplicate exits. Preserve [#403](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/403) and [#405](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/405) regressions. | 2 days |
| 5 · Execution model | Keep simulation behind the broker interface. Support repeatable latency, bid/ask where available, spread, impact, partial fills, fees, margin and cancellation outcomes. Disclose pricing assumptions and missing depth. | A fixed event stream and seed reproduce fills. Changing one assumption explains only the associated differences. | 2–3 days |
| 6 · Automated comparison | Replay one stream twice with production strategy, router, lifecycle and risk logic. Stub the broker boundary and isolate persistence. Record the first divergence. | CI checks every matched event and fails on unexplained differences. The test makes zero real order calls. | 2–3 days |
| 7 · Operator visibility | Show deployment and account modes, destination, price source, quote age, valuation status, P&L, peaks, limits, rejection and exit reasons. | Dashboard, logs and account ledger reconcile. No secrets or private account details enter test reports. | 1–2 days |
| 8 · Validation | Run isolated tests, replay historical sessions, exercise failures, then observe a separately authorized SHADOW deployment. | Review discrepancies and readiness over an estimated 5–10 market sessions. Require separate authorization for LIVE deployment. | Observation |

Estimated engineering effort is 12–18 days before market observation. Prioritize phases 0–4. Build the comparison tests as each change lands.

## Mode and recovery rules

| Condition | Expected handling |
| --- | --- |
| Valid LIVE account and LIVE execution policy | Use the real adapter with all preflight and persistence gates. |
| Valid SHADOW account and SHADOW execution policy | Use the virtual adapter for all order operations, including automated exits and retries. |
| LIVE process with SHADOW subscription | Permit only explicitly supported, verified isolation. Otherwise block new entries. |
| SHADOW process with LIVE subscription, unknown mode or incompatible adapter | Block real execution and expose the conflict. Never promote a simulated order. |
| Mode switch, restart or unresolved ownership | Suspend new entries. Reconcile destination runner, positions, pending orders, strategy memory, risk peaks and ownership. Protect real exposure. Resume only after consistent fresh evidence. |

## Required regression scenarios

1. **Price and drawdown.** Sell 30 units at ₹967.55. At ₹897.80 the open profit is ₹2,092.50. At ₹975.70 the open loss is ₹244.50 and peak-to-current drawdown is ₹2,337. With a ₹2,000 limit and other exits isolated, both runs must trip. Repeat with all protections active and compare the first exit. These values are test inputs only.
2. **Thresholds.** With an illustrative ₹2,500 drawdown limit, test ₹2,499.99 and ₹2,500 from both zero and positive peaks. Repeat with realized and floating P&L. Test daily loss, profit lock, trailing activation and giveback separately and together.
3. **Valuation.** Exercise direct and mapped quotes, ATM/OTM label changes, missing, stale and invalid ticks, partial price coverage, recovery, zero open positions and genuine zero P&L. Unknown values must remain distinguishable from zero.
4. **Execution.** Cover over-limit sizes, insufficient margin, rejections, delays, partial fills, cancel races, duplicate and out-of-order reports, ownership, external fills, end-of-day exits and same-contract re-entry.
5. **Isolation.** Test both mode transitions, a late fill during handoff, active real exposure, restart with pending orders, unavailable storage and conflicting configuration. Assert zero real broker mutations by SHADOW, including safety and retry paths.
6. **Comparison.** Normalize clocks and generated identifiers. Compare signals, contracts, quantity, reasons, order sequence, fill handling, ownership, P&L to currency precision, peak updates, first exit and kill-switch state. Repeat with deliberately different fill prices and explain the resulting differences.

## Implementation map

- Mode and routing — [subscription service](../app/tenants/subscription_service.py), [Hub](../app/hub/hub.py), [broker factory](../app/brokers/factory.py), [execution ports](../app/brokers/execution.py), [router](../app/orders/router.py).
- Quotes and risk — [dashboard bus](../app/core/dashboard_bus.py), [account runner](../app/hub/account_runner.py), [risk manager](../app/core/risk_manager.py), [P&L engine](../app/pnl/pnl_engine.py), [exit engines](../app/hub/exit_engines.py).
- Lifecycle and test infrastructure — [order lifecycle](../app/orders/order_lifecycle.py), [virtual broker](../app/brokers/shadow_client.py), [replay](../scripts/replay/replay_runtime.py), [SHADOW integration test](../tests/integration/test_shadow_order_flow.py).

## Rollout and closure

Use isolated data and verify Docker configuration, migrations, PostgreSQL persistence and deployment gates before staging. Keep strategy parameters and risk thresholds fixed during comparison. If results diverge, stop promotion, retain sanitized evidence and restore the last verified build through the approved deployment process. Preserve broker evidence, existing safety stops and open-position protection.

Review any replacement of the order router or risk manager, new service, storage redesign or change in trading decision ownership with the operator before proceeding. Close #406 only after all acceptance checks, the mode-transition tests and the market observation review pass.
