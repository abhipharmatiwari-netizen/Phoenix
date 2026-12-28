# Protection during feed loss and restart · #452

**A pending cover could be ordered twice.** After a simulated restart and a wait longer than the ownership lock, both the SHADOW and isolated LIVE routers accepted a second BUY against the same short. The earlier order was still open or partially filled. This reproduced a risk in the local simulation. The historical ledger shows a single 30-unit cover on 23 December.

The router now checks the order lifecycle for an unresolved exit on the same tenant, account, mode, symbol, product and side. A second protection with a different submission key cannot bypass it. The ownership watchdog still operates when no acknowledged cover remains. An exit report with a conflicting contract, side, product, submitted size or impossible cumulative size must be reconciled before it can complete that order. The check applies during startup recovery and normal status processing.

A separate test showed that the Hub could value a matching symbol using a conflicting instrument token. The broker adapters, projected positions and SHADOW checkpoint now retain the instrument token when provided. A contradictory token blocks valuation and the router rejects a cover with a token contradicting the held position. Older records without tokens still depend on exact symbol evidence.

## Recorded incident and paired replay

Times below are IST on 23 December 2026. The [review](SHADOW-Review-2026-12-21-to-24.md), application risk logs and [sanitized tape](../../tests/integration/data/dec21_24_shadow.csv) are the historical sources. An injected clock drives the production P&L engine, risk manager and entry guard. Both execution modes use the same fixture. Network connections and actual broker order methods are blocked. The risk exit hook records requests. The separate lifecycle tests exercise the router with a broker double.

| Time | Historical evidence | SHADOW and isolated LIVE replay |
| --- | --- | --- |
| 10:29:01.979 | Sold 30 BANKNIFTY 29 Dec 62300 calls at ₹510.10. Earlier realized P&L was ₹3,408. | The preceding fills establish the same account balance and short basis. |
| 10:38:30 | Last retained pre-gap contract close was ₹543.05. The exact last good tick is unknown. | The close gives ₹2,419.50 total. A simulated disconnect seven seconds later does not itself expire a valid price. |
| 10:38:37–10:41:44 | Host network interruption. The 10:41:01 and 10:41:31 reviews recorded unavailable marks. | A missing or expired quote makes floating P&L, total and drawdown unknown. Entry is denied. A risk-reducing request can pass the loss guard. The prior peak survives a simulated risk-manager restart. |
| 10:41:56 | Socket connected. The next held contract tick time is unknown. | A simulated HTTP 401, credential renewal, reconnect, heartbeat evaluation, index price, unrelated contract and conflicting token all leave the valuation unavailable. |
| 10:44:00 | First retained post-gap option close was ₹572.35. | The fresh simulated mark restores a ₹1,540.50 total. There is no immediate drawdown trip. |
| 10:45:04.602 | Logged floating P&L was −₹2,457. Total was ₹951 and drawdown was ₹2,512.50. | The sole short implies a ₹592 mark and the logged drawdown implies a ₹3,463.50 peak. With those inputs each mode trips once and requests a single 30-unit EMA20 BUY. |
| 10:45:05.037–10:45:06.001 | Outbox submission followed by virtual fill at ₹590.15, loss ₹2,401.50. | A second restart retains the trip. Booking the recorded fill leaves ₹1,006.50 realized and no position. |
| 11:08:19–11:12:40 | Second network interruption while flat. The socket reconnected at 11:13:29. | The hold still blocks entries at all three timestamps. No further cover is requested. The historical operator clear was at 12:33:11. |

The restart and session expiry during the first interruption are injected stresses. The real restart window on 24 December was around 09:45. Daily reference coverage returned by 09:52:21, before the first recorded fill. The evidence does not establish power loss or token expiry as the cause of either incident.

## Pending orders and residual exposure

- In the paired test an acknowledged 60-unit cover is still open or 30 units filled when the router and lifecycle are recreated. A conflicting terminal report with the same ID cannot consume the order. The test restores the checkpoint and replays repeated reports after a 330-second interruption and two more 100-second waits.
- A full terminal fill closes the entire short once. After a partial fill and confirmed cancellation, fresh position evidence limits a new 60-unit request to the remaining 30. Repeated old reports do not book another fill. Both scenarios finish flat with ₹4,794 loss using synthetic premiums ₹510.10 and ₹590.
- The separate PostgreSQL restart test rebuilds ownership, lifecycle, P&L and outbox stores. A prior generation's late report cannot replace the pending cover. A competing risk request is rejected after the simulated wait. The correct terminal report settles once.

## What remains exposed

The loss guard retains realized-loss checks, previously latched holds and the last verified peak. Price-dependent exits cannot determine a breach without fresh prices. An allowed exit is no guarantee of transport, acceptance or execution. The simulation cannot recover the unseen tick sequence or prove what a broker would have filled. The historical peak time and first fresh valuation time remain unknown.

The residual test supplies a new protective request after terminal confirmation. It does not establish an automatic retry after every failed or cancelled exit. An unresolved order, missing ownership, uncertain broker acknowledgement or ambiguous position requires reconciliation. Verify the broker order book, net position, owner and last fill before taking further action. Keep LIVE release gated.

## Reproduction

Run `python -m pytest -q tests/integration/test_feed_recovery.py tests/integration/test_shadow_live_parity.py tests/integration/test_order_lifecycle_parity.py tests/core/test_daily_levels.py tests/core/test_ws_runner.py` from the project environment. The [isolated PostgreSQL check](../../tests/integration/test_mode_checkpoint_postgres.py) runs separately with `python -I -B tests/integration/test_mode_checkpoint_postgres.py` and local PostgreSQL binaries on PATH. It creates its own disposable cluster.
