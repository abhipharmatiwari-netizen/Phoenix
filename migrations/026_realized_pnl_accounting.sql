-- Separate cash receipts from profit on closed quantities. Legacy realized_pnl
-- stored signed cash flow. Recover closed profit from the per-fill ledger and
-- carry the opening basis of positions still held at cutover.
ALTER TABLE pnl_snapshots
    ADD COLUMN IF NOT EXISTS cash_flow DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS open_positions JSONB NOT NULL DEFAULT '{}'::jsonb;

WITH closed_profit AS (
    SELECT s.tenant_id, s.broker_account_id, s.strategy_id,
           COALESCE(SUM(t.realized_pnl), 0) AS realized_pnl
    FROM pnl_snapshots AS s
    LEFT JOIN trades AS t
      ON t.tenant_id = s.tenant_id
     AND t.broker_account_id = s.broker_account_id
     AND t.strategy_id = s.strategy_id
     AND (t.trade_time AT TIME ZONE 'Asia/Kolkata')::date =
         COALESCE(s.session_date, (s.as_of AT TIME ZONE 'Asia/Kolkata')::date)
    WHERE s.cash_flow IS NULL
    GROUP BY s.tenant_id, s.broker_account_id, s.strategy_id
), open_basis AS (
    SELECT p.tenant_id, p.account_id, p.strategy_id,
           UPPER(COALESCE(NULLIF(t.symbol, ''), outbox.symbol,
               CASE WHEN p.contract_key NOT LIKE '(%' THEN NULLIF(p.contract_key, '') END
           )) AS symbol,
           UPPER(COALESCE(
               substring(p.contract_key FROM ', ''([^'']+)''\)$'),
               outbox.product_type,
               'INTRADAY'
           )) AS product_type,
           p.net_qty, p.avg_open_price
    FROM internal_position_records AS p
    LEFT JOIN trades AS t
      ON t.broker_account_id = p.account_id AND t.trade_id = p.opened_by_order_id
    LEFT JOIN LATERAL (
        SELECT NULLIF(o.order_request_json->>'symbol', '') AS symbol,
               NULLIF(o.order_request_json->>'product_type', '') AS product_type
        FROM order_submission_outbox AS o
        WHERE o.tenant_id = p.tenant_id AND o.broker_account_id = p.account_id
          AND o.broker_order_id = p.opened_by_order_id
        ORDER BY o.created_at
        LIMIT 1
    ) AS outbox ON TRUE
    WHERE p.position_state NOT IN ('FLAT', 'NONE')
      AND p.net_qty <> 0 AND p.avg_open_price > 0
), positions_by_symbol AS (
    SELECT tenant_id, account_id, strategy_id,
           CASE WHEN product_type = 'INTRADAY' THEN symbol
                ELSE symbol || ':' || product_type END AS position_key,
           SUM(net_qty) AS qty,
           SUM(net_qty * avg_open_price) / SUM(net_qty) AS average_price
    FROM open_basis
    WHERE symbol IS NOT NULL
    GROUP BY tenant_id, account_id, strategy_id, symbol, product_type
    HAVING SUM(net_qty) <> 0
), position_books AS (
    SELECT tenant_id, account_id, strategy_id,
           jsonb_object_agg(position_key, jsonb_build_object(
               'qty', qty, 'average_price', average_price
           )) AS positions
    FROM positions_by_symbol
    GROUP BY tenant_id, account_id, strategy_id
), migrated AS (
    UPDATE pnl_snapshots AS s
    SET cash_flow = s.realized_pnl,
        realized_pnl = p.realized_pnl,
        open_positions = COALESCE(b.positions, '{}'::jsonb)
    FROM closed_profit AS p
    LEFT JOIN position_books AS b
      ON b.tenant_id = p.tenant_id AND b.account_id = p.broker_account_id
     AND b.strategy_id = p.strategy_id
    WHERE s.tenant_id = p.tenant_id AND s.broker_account_id = p.broker_account_id
      AND s.strategy_id = p.strategy_id AND s.cash_flow IS NULL
    RETURNING s.tenant_id, s.broker_account_id
)

-- The prior peak may include cash proceeds or unrealized P&L. A subsequent
-- profit check evaluates the migrated realized P&L against the current target.
UPDATE profit_lock_state AS lock
SET target_reached = FALSE,
    peak_total_pnl = 0,
    last_exit_attempt_ts = NULL,
    updated_at = NOW()
WHERE (lock.target_reached OR lock.peak_total_pnl <> 0)
  AND EXISTS (
      SELECT 1 FROM migrated AS m
      WHERE m.tenant_id = lock.tenant_id AND m.broker_account_id = lock.broker_account_id
  );
