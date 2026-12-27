# Phoenix SHADOW and LIVE parity checklist

[Roadmap](<SHADOW-LIVE Parity Roadmap.md>) · [GitHub #406](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/406) · 27 December 2026

A checked box records a verified result within the stated scope. Leave partial work unchecked. Check a phase gate only after its tasks pass together. For each update, add the test or sanitized observation to the evidence log. Local tests do not authorize deployment.

## Progress on 27 December 2026

**53 of 58 boxes checked.** The five open boxes include two phase gates. The counts track verification tasks of different sizes and do not estimate effort remaining.

| Phase | Checked | Next evidence needed |
| --- | ---: | --- |
| 0 · Baseline | 6/6 | Replayed retained records from 15–18 December. Exact exchange ticks were unavailable. |
| 1 · Execution mode | 8/8 | Verified with isolated process restarts, broker doubles and a SHADOW recovery |
| 2 · Valuation | 10/10 | Verified with decoded packets and controlled delays. Market-hour observation remains in Phase 8. |
| 3 · Risk | 8/8 | Matched decisions at the inspected limits and verified failure handling in isolated storage. |
| 4 · Lifecycle | 7/7 | Verified external and virtual closes, ownership, re-entry and end-of-day recovery in paired database tests. |
| 5 · Execution model | 4/4 | Replayed price eligibility, size, margin and timing across restarts. Market observation continues in Phase 8. |
| 6 · Comparison | 5/5 | Paired CI gate passed with 48 historical fills. Market verification continues in Phase 8. |
| 7 · Operator visibility | 2/3 | Console and ledger reconciliation |
| 8 · Release | 3/7 | Staging, rollback and market observation |

## Phase 0 · Baseline

- [x] Record the observed SHADOW heartbeat discrepancy and the limitations of comparing different market sessions.
- [x] Reproduce the mapped quote reporting error using isolated account state and a controlled short position.
- [x] Reproduce missing order limits, incompatible destinations and cross-mode recovery using broker doubles.
- [x] Capture a sanitized session with effective settings, timestamps, signals, quotes, fills and order decisions. Identify what risk actually saw during the reported sessions or document gaps in retained evidence.
  - The [historical baseline](<SHADOW-LIVE Parity Roadmap.md#historical-baseline-on-20-december-2026>) documents the surviving settings, simulated fills, confirmed LIVE fills and data gaps. Four retained entry checks on 15–16 December logged zero unrealized P&L. Intermediate risk evaluations are unavailable.
- [x] Freeze clocks and identifiers in the baseline, isolate all storage and prohibit external writes in the full replay.
  - [Replay tests](../tests/scripts/test_parity_session.py) cover deterministic reconstruction, sanitized inputs and isolation. The historical replay uses recorded times and aliases.
- [x] **Phase gate** — Reproduce each known discrepancy from preserved inputs without production credentials or mutable production state.
  - Historical evidence reproduces the zero heartbeats. Controlled fixtures cover mapped valuation, order limits and mode conflicts. Regenerating every historical signal and proving identical profitability remain outside this baseline.

## Phase 1 · Execution mode and isolation

- [x] Reject incompatible subscriptions and broker selection in a SHADOW deployment before obtaining broker credentials.
- [x] Block real placement and cancellation from a SHADOW process and block a SHADOW-tagged request in the real adapter.
- [x] Reject contradictory position tags for entries and exclude incompatible positions from exit evidence.
- [x] Defer conflicting saved submissions and order snapshots in both directions. Prevent duplicate requests from reusing the other mode’s durable response.
- [x] Verify the actual adapter against process, subscription and runner at startup and refresh. Check that LIVE rejects simulated adapters and fails startup on missing required durable storage, including processed-fill markers. Storage failure tests used doubles.
- [x] Block routed new entries and adjustments for a SHADOW subscription inside a LIVE process. Require explicitly virtual evidence for a reducing exit and hold pending mixed-mode replays.
- [x] Exercise both transitions in [#404](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/404) with untagged positions, real exposure, a late fill and unavailable storage. Reconcile orders, positions, ownership, strategy memory, peaks and idempotency before resuming entries.
  - [Checkpoint tests](../tests/integration/test_mode_checkpoint_postgres.py) interrupted database writers and restarted the Hub and order services across six independent processes. [Transition tests](../tests/integration/test_execution_mode_transition.py) verify both directions, legacy holds, late reservations, protected exits and re-entry after reconciliation. The actual Docker recovery stayed in SHADOW.
- [x] **Phase gate** — Preserve real-position protection and prove zero SHADOW broker mutations across placement, modification, cancellation, automated exits, safety actions and retries.
  - [Transport tests](../tests/brokers/test_angel_client.py) intercept entry, adjustment, exit and cancellation attempts, including retries. No separate real modify method exists. [Direct order tests](../tests/core/test_order_client.py) fail on any attempt to open a real connection in SHADOW. The tests use broker doubles and do not authorize LIVE deployment.

## Phase 2 · Quotes and valuation

- [x] Share fresh contract lookup and age limits across account P&L, SHADOW heartbeat and virtual fills. Reject mismatched tokens.
- [x] Reject simulated fills without a valid market quote even when a limit or stop price is supplied.
- [x] Distinguish incomplete P&L from genuine zero, including partial coverage, flat positions, missing, stale, invalid and future ticks in account valuation.
- [x] Verify a short of 30 at ₹967.55 moves to +₹2,092.50 and then −₹244.50 after a label move, producing ₹2,337 drawdown and one trip per mode at a ₹2,000 test limit.
- [x] Resolve the held contract in legacy risk when its old label is reused by a different instrument. Reuse the verified price for the square-off request.
- [x] Prevent missing or invalid marks from manufacturing floating profit, loss, peaks or drawdown. Preserve realized-loss checks and recover on fresh marks.
- [x] Verify the direct entry block, shared risk gate, protective exit permission and restart with an unavailable valuation in both modes.
- [x] Reject stale or future prices in periodic trailing checks and at the stream handoff. Reject explicitly conflicting symbols and tokens in the trailing engine.
- [x] Measure upstream feed delay separately from local queue time. Verify a delayed stream message end to end and confirm timestamp semantics for broker position snapshots.
  - [Position synchronization](../tests/test_position_sync_logging.py) leaves market timestamps unchanged. [Account polling](../tests/runners/test_account_runner_positions_no_wipe.py) records receipt time separately.
- [x] **Phase gate** — Reconcile direct and mapped prices, freshness, rollover, P&L, drawdown and unavailable states across dashboard, account, simulation, risk and exit consumers.
  - [Consumer tests](../tests/integration/test_shadow_live_parity.py) use a decoded packet and the real dispatcher with simulated clocks. The option age limit applies to total elapsed time.

## Phase 3 · Risk and protections

- [x] Enforce per-trade and open-lot caps in both modes. Check exit direction, reducible quantity and product evidence.
- [x] Compare effective strategy, YAML, runtime and account overrides for sizing, capital, margin and risk limits.
  - [Paired inputs](../tests/integration/test_mode_settings_parity.py) cover sizing, caps, resizing, margin, approvals and loss sources. [Read-only deployment checks](<SHADOW-LIVE Parity Roadmap.md#phase-3-risk-verification-on-20-december-2026>) established the current baseline. Historical override coverage remains limited.
- [x] Exercise ₹2,499.99 and ₹2,500 drawdown from zero and positive peaks with realized and floating results in each mode.
- [x] Compare realized and floating losses one paisa below and at both the ₹5,000 example and the ₹10,000 deployed limit.
- [x] Test profit-lock and position-trailing activation, peak updates, exact floor and one-paise giveback breach using identical inputs to the two decision functions.
- [x] Verify account and position peak recovery across manager restarts in both modes. Compare [EMA20 stop and target decisions](../tests/integration/test_ema20_mode_replay.py) with matched inputs. Recovery tests use temporary SHADOW files and an isolated PostgreSQL cluster for LIVE-mode logic.
- [x] Combine EMA20 stop, trailing, account loss, profit lock and session close on the reversal. Compare first exit, reason, quantity, duplicate suppression and kill-switch state across five prescribed orderings per mode.
- [x] **Phase gate** — Match decisions at every boundary and preserve all LIVE safeguards, including failure handling for missing data and durable storage.
  - [Combined protection tests](../tests/integration/test_shadow_live_parity.py) verify strict entry and adjustment checks, protective exits, exact decimal thresholds and a single cover under competing exits. [Storage tests](../tests/integration/test_mode_checkpoint_postgres.py) verify failure propagation, retry and restart. No real broker orders were sent.

## Phase 4 · Order lifecycle

- [x] Route a SHADOW order through a virtual fill and update P&L.
- [x] Store original execution mode and position-evidence requirements in order JSON. Exercise same-mode recovery and quarantine unverifiable pending records.
- [x] Run the [#405](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/405) same-contract re-entry, delayed exit, restart and ownership regressions.
- [x] Compare submission, acknowledgement, pending, fill, exit, flat and re-entry for both modes. Reconcile virtual positions using the virtual adapter.
- [x] Compare insufficient margin, rejection, delay, partial and late fills, cancel races, retries, duplicate and out-of-order reports.
  - The [paired order replay](../tests/integration/test_order_lifecycle_parity.py) polls both order books, reconciles positions and covers a cancel before and at the scheduled execution. The [EMA20 test](../tests/integration/test_ema20_mode_replay.py) covers a one-paisa margin shortfall, a missing quote after approval and a repeated exit after flat. LIVE responses are scripted. Race order is deterministic.
- [x] Compare external fills, ownership, end-of-day exits and restart. Confirm coverage of [#403](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/403) and #405 with matched inputs.
  - [EMA20 label changes](../tests/strategies/test_ema20_strategy.py) and [PostgreSQL restart cases](../tests/integration/test_mode_checkpoint_postgres.py) cover both modes. SHADOW ignores manual broker orders and accepts equivalent virtual covers.
- [x] **Phase gate** — Apply each fill exactly once without phantom positions or duplicate exits, including after restart.
  - [Phase 4 evidence](<SHADOW-LIVE Parity Roadmap.md#phase-4-lifecycle-verification-on-21-december-2026>) covers transaction failures, stale reports and pending end-of-day exits. The tests use isolated stores and broker doubles.

## Phase 5 · Virtual execution model

- [x] Keep simulated fills inside the broker adapter. Test side-dependent slippage, partial-fill support and persisted virtual state. Repeat the same seeded immediate fills across restarts and vary slippage independently.
- [x] Model latency, bid/ask, spread, impact and limit/trigger eligibility. Disclose missing depth and fallback assumptions.
- [x] Model partial fills over time, fees, margin and cancellation outcomes with repeatable settings.
  - [Execution model tests](../tests/integration/test_shadow_execution_model.py) verify adverse pricing, trigger persistence, cancellation, expiry, immediate-or-cancel orders, reservation, gap checks and margin release. [Docker smoke](../scripts/smoke/shadow_restart.py) checks balances across two restarts.
- [x] **Phase gate** — Reproduce fills from the same stream and seed. Vary one assumption at a time and explain the differences.
  - [Phase 5 evidence](<SHADOW-LIVE Parity Roadmap.md#phase-5-virtual-execution-on-21-december-2026>) records the fixed stream, changed assumptions and expected results.

## Phase 6 · Automated comparison

- [x] Replay a controlled reversal in both modes using the production account-loss calculation with order effects intercepted.
- [x] Replay identical market events through production EMA20, router, lifecycle and risk with isolated persistence and only broker effects stubbed.
  - The [paired replay](../tests/integration/test_ema20_mode_replay.py) starts at a supplied bar and indicator values. It exercises strategy dispatch, the bridge, account checks, routing, entry ownership, duplicate-bar suppression, virtual or prescribed fills and a tick-triggered take-profit exit. The test uses synthetic account data, a ready test runtime and isolated stores. Indicator construction and a full market session remain open.
- [x] Normalize clocks and generated IDs. Report the first divergence in signal, contract, quantity, reason, order sequence, fills, ownership, P&L to the paise, peaks, exit or safety state.
  - The [comparator](../tests/integration/parity_trace.py) checks typed synthetic events from the order, EMA20 and [risk replays](../tests/integration/test_shadow_live_parity.py). It preserves elapsed time and repeated order identity. Comparing a fully regenerated historical session in CI remains open.
- [x] Deliberately vary fill prices and attribute the resulting differences.
  - With zero fees the same 30-unit short earned ₹300 at matched prices. A ₹0.25 higher exit reduced P&L by ₹7.50. A ₹0.05 adverse tick on each side reduced it by ₹3. The order sequence, contract and quantity matched.
- [x] **Phase gate** — Run in CI, reject unexplained differences and assert zero external order calls.
  - The dedicated comparison step passed on Python 3.11 and 3.12 in [GitHub Actions](https://github.com/abhipharmatiwari-netizen/Phoenix/actions/runs/51032382557). Repository-wide lint and dependency audit failures remain separate release concerns.
  - The [22 December replay](observations/SHADOW-2026-12-22-replay.md) covers all 48 observed fills, intraday prices, missing marks, a manager restart and the first detected trip in each mode. The [CI step](../.github/workflows/ci.yml) runs the historical test with the paired strategy, lifecycle, execution and safety suites. Raw tick and indicator regeneration remain limited by the retained data.

## Phase 7 · Operator visibility

- [x] Display unavailable marks and a count in SHADOW heartbeat logs. Emit explicit routing and recovery conflicts.
- [x] Show process and account modes, actual destination, quote source and age, valuation status, P&L, peaks, effective limits, rejection and exit reasons in the console.
- [ ] **Phase gate** — Reconcile dashboard, logs and ledger. Audit test reports and diagnostics for secrets and private account information.

The [23–24 December investigation](observations/SHADOW-2026-12-23-24-investigation.md) records the console tests and historical ledger checks. The remaining gate needs a comparison against the deployed console.

## Phase 8 · Validation and release

- [x] Run selected isolated regressions covering valuation, broker guards, strategy triggers, risk, startup and recovery.
- [x] Replay sanitized historical sessions and failure scenarios while holding strategy parameters and risk limits constant.
  - [21–22 December review](observations/SHADOW-2026-12-22-issue-review.md) covers paired PostgreSQL replays, missing marks, drawdown, re-entry and restart. The recorded ledger is preserved.
- [ ] Verify Docker, OCI, nginx, FastAPI, PostgreSQL, environment variables, migrations and deployment gates in isolated staging.
  - The [offline Docker test](../scripts/smoke/shadow_restart.py) exercises FastAPI startup, PostgreSQL migrations and SHADOW recovery across two immediate restarts. It uses local images with checkout sources. Production Compose wiring, nginx, OCI, mode changes under load and rollback remain open.
- [x] Reconcile older active outbox rows against original account, order history and mode. Preserve evidence and keep ambiguous rows on hold.
  - The 22 December read-only PostgreSQL inventory found all 145 outbox rows terminal across the database. There were no active or unclassified rows to reconcile. No row was changed or resubmitted.
- [ ] Rehearse rollback to the last verified build. Halt promotion on unexplained differences and preserve risk stops and real-position protection.
- [ ] Obtain authorization for SHADOW deployment, then observe an estimated 5–10 trading sessions. Record discrepancies and review readiness.
- [ ] **Phase gate** — Review all preceding gates, transitions and observation evidence before closing #406. Obtain separate approval before any LIVE deployment.

## Change controls and evidence

Review any replacement of the router or risk manager, new service, storage redesign or transfer of trading decision ownership with the operator first. Reopen a checked item if its regression fails. Keep this checklist in sync with the [roadmap and test commands](<SHADOW-LIVE Parity Roadmap.md>).

| Date | Scope | Evidence |
| --- | --- | --- |
| 22 Dec 2026 | Open issues and historical validation | [68 virtual fills, 1,086 closes and 28 trailing decisions](observations/SHADOW-2026-12-22-issue-review.md) matched across both offline modes. The final local run including historical checks passed 3,263 tests with 23 skips. The separate PostgreSQL run passed all 19 tests. |
| 22 Dec 2026 | Corrective backlog and Phase 6 | 180 paired and supporting checks passed within 3,241 local passes and 23 skips. All 19 isolated PostgreSQL tests passed separately. Three Docker boots verified 31 migrations, readiness and virtual fills. See the [replay evidence](observations/SHADOW-2026-12-22-replay.md). |
| 21 Dec 2026 | Phase 5 | The controlled 60-unit replay repeated the same IDs, quantities, prices, fees and times. A 150 ms wait increased the average buy from ₹101 to ₹101.50. The same stream with only a ₹2 order fee still averaged ₹101. |
| 21 Dec 2026 | Phase 4 lifecycle | All four paired PostgreSQL cases passed. A ledger failure and a failure after the outbox update both rolled back. Recovery sent no replacement order. Each mode booked four #405 trades, realized ₹762 and sent one end-of-day cover. The manual and equivalent virtual closes each realized ₹200. |
| 20 Dec 2026 | Phase 3 risk gate | 166 focused checks passed within the local CI selection of 3,175 passes and 19 skips. All 17 opt-in database tests passed separately. Two strategy identifier cases had no parameters. Both modes matched across five exit orderings at two sets of thresholds. Read-only checks confirmed the deployed loss and capital settings. The backend was left unchanged. |
| 20 Dec 2026 | Phase 0 historical replay | Two identical captures of 6,882 events. The [replay](../scripts/replay/replay_parity_session.py) matched 17 fills and reproduced 519 zero heartbeats. Recent bar closes gave nonzero estimates for 61. The remaining 458 lacked sufficient evidence. |
| 20 Dec 2026 | Phase 2 valuation | Both modes rejected a packet delayed 119 seconds upstream and 2 seconds in the queue against a 120-second limit. A packet delayed 300 ms upstream and 200 ms locally passed valuation and the simulated fill check. |
| 20 Dec 2026 | Phase 1 completion | 517 selected regression checks and 11 isolated PostgreSQL tests passed. The [recovery procedure](<SHADOW-LIVE Parity Roadmap.md#phase-1-recovery-and-verification-on-20-december>) preserved the 11 virtual orders and verified the SHADOW checkpoint, safety status and readiness. Full release validation remains in Phase 8. |
| 18 Dec 2026 | Initial local changes | 767 tests passed across 54 selected files. [Valuation replay](../tests/integration/test_shadow_live_parity.py), [virtual orders](../tests/integration/test_shadow_order_flow.py), [fill model](../tests/brokers/test_shadow_client.py), [routing](../tests/orders/test_router_policy_boundary.py), [restart](../tests/orders/test_router_recovery.py) and [re-entry](../tests/orders/test_same_contract_reentry.py). |
| 18 Dec 2026 | Follow-up local checks | 936 tests passed across 70 selected files, including the original set. [Contract rollover, missing marks and boundaries](../tests/integration/test_shadow_live_parity.py), [missing P&L policy](../tests/test_risk_engine_missing_pnl_fail_closed.py), [trailing engine](../tests/hub/test_position_trailing_lock_engine.py), [stream handoff](../tests/runners/test_multi_instrument_stream.py) and [profit lock](../tests/hub/test_live_profit_protection.py). No broker or market-session validation. |
| 18 Dec 2026 | Combined protection and restart | 1,028 tests passed across 77 selected files. Each of ten [exit schedules](../tests/integration/test_shadow_live_parity.py) submitted a single 30-unit cover while pending. The run covered [restart and storage failures](../tests/integration/test_shadow_protection_restart.py), [EMA20 guards](../tests/strategies/test_ema20_pending_exit_guard.py), [sweep outcomes](../tests/hub/test_exit_engines_integration.py) and [mixed-mode routing](../tests/orders/test_router_recovery.py). |
| 18 Dec 2026 | Safety lookup and seeded fills | 1,037 tests passed across the same 77 files, including [kill-switch failure and recovery](../tests/hub/test_position_trailing_lock_engine.py) and [repeatable virtual fills](../tests/brokers/test_shadow_client.py). A separate four-process check matched all 20 fills per seed across different Python hash seeds. Changing the simulation seed changed 9 of 20 quantities. No real orders or production storage were used. |
| 18 Dec 2026 | Mode changes and #404 | 1,156 tests passed across 87 selected files. [Transition tests](../tests/integration/test_execution_mode_transition.py) exercised both directions, wrong adapters, stale evidence, a late fill, an in-flight submission, cancellation isolation, unresolved peaks, storage failures and HTTP 503 readiness. The verified virtual clear let the next eligible EMA20 bar reach the mock bridge exactly once. [Router](../tests/orders/test_router_recovery.py) and [durable fill marker](../tests/orders/test_trade_processed_store.py) tests passed. No deployment or real broker validation. |
| 19 Dec 2026 | Restart evidence and effective settings | 1,223 tests passed across 96 selected files. The [paired settings tests](../tests/integration/test_mode_settings_parity.py) verified sizing, margin and loss decisions under the same inputs. [Transition tests](../tests/integration/test_execution_mode_transition.py) blocked entries on checkpoint errors. The [schema guard](../tests/data/test_schema_guard.py) rejected a missing revision column. |
| 19 Dec 2026 | Isolated PostgreSQL | Two additional [PostgreSQL tests](../tests/integration/test_mode_checkpoint_postgres.py) passed. Applied [migration 027](../migrations/027_execution_mode_checkpoints.sql) twice to a disposable database. Confirmed tenant isolation, stale writer rejection, both switch directions, recovery from persisted virtual entry evidence and rollback when a late order or pending poll invalidated verification. Services were recreated in one Python process with broker doubles. No deployment, production database or live broker operations. |
| 19 Dec 2026 | Account protection, multiple holdings and EMA20 | 1,273 tests passed across 101 selected files. [Mixed-mode recovery](../tests/integration/test_execution_mode_transition.py) preserved real ownership and released only the virtual cover's own pending lock. [Fill handling](../tests/strategies/test_ema20_strategy.py) checked completed, pending, partial, quantity-mismatched and invalid-price reports. [Paired EMA20 replay](../tests/integration/test_ema20_mode_replay.py) compared matched fills and two isolated price changes through a take-profit exit. |
| 19 Dec 2026 | PostgreSQL restart and peak recovery | Eight additional [isolated tests](../tests/integration/test_mode_checkpoint_postgres.py) passed, including the earlier database checks. Four workers stopped abruptly around commit in either direction. [Migration 028](../migrations/028_profit_lock_peak_observation.sql) preserved an older peak without using it to exit. Reloaded P&L stayed separate at −₹300 LIVE and +₹750 SHADOW for one synthetic account. No real orders or deployment changes. |
| 20 Dec 2026 | Order lifecycle and first difference | 1,312 tests passed across 104 selected files. One Starlette warning concerned per-request test cookies in the existing auth suite. The [order replay](../tests/integration/test_order_lifecycle_parity.py) verified ₹290 or ₹884 net profit depending on which side of the cancellation deadline executed. Both modes re-entered with one 60-unit short. The [EMA20 comparison](../tests/integration/test_ema20_mode_replay.py) located a 25-paisa difference at the second fill and a one-tick difference at entry. |
| 20 Dec 2026 | Database and Docker | Nine additional [PostgreSQL checks](../tests/integration/test_mode_checkpoint_postgres.py) passed, including applying [migration 029](../migrations/029_dashboard_users.sql) twice, preserving an existing row and rejecting a duplicate email. The [Docker smoke test](../scripts/smoke/shadow_restart.py) verified all 31 migrations, an empty users table and three healthy and ready boots. The second restart retained a single 60-unit fill at ₹105 with ₹8 charged. No deployed data, containers or broker were used. |

## SHADOW trading session observations

- [2026-12-24](observations/SHADOW-2026-12-24.md) · 8/8 windows recorded · 17 distinct findings · 17 linked issues

- [2026-12-23](observations/SHADOW-2026-12-23.md) · 8/8 windows recorded · 15 distinct findings · 15 linked issues

- [2026-12-22](observations/SHADOW-2026-12-22.md) · 8/8 windows recorded · 9 distinct findings · 9 linked issues

- [2026-12-21](observations/SHADOW-2026-12-21.md) · 8/8 windows · previous image `a7281fc` · 20 virtual fills, ₹1,116.75 realized, flat at close. Seven automatic findings and one report correction are tracked in #407–#414. This session predates Phase 5.
  - After close, image `8a33ea6` passed the SHADOW deployment checks and retained all 31 historical orders. [#415](https://github.com/abhipharmatiwari-netizen/Phoenix/issues/415) tracks an incomplete daily-levels load. A manual cache refresh restored all five reference levels. Nine scheduled sessions remain.
