-- Restart evidence for the single account runner selected by the Hub.
-- No broker payloads or credentials are stored. Existing accounts enroll
-- on first use and must complete a fresh verification before new entries.
CREATE TABLE IF NOT EXISTS public.execution_mode_checkpoints (
    broker_account_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    runner_mode TEXT NOT NULL CHECK (runner_mode IN ('SHADOW', 'LIVE')),
    phase TEXT NOT NULL CHECK (phase IN ('VERIFYING', 'ACTIVE', 'DRAINING')),
    revision BIGINT NOT NULL DEFAULT 1 CHECK (revision > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
