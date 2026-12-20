-- A historical peak is not automatically attributed to the current fill accounting.
-- Leave all existing lock values, cooldowns and peak amounts unchanged.
ALTER TABLE public.profit_lock_state
    ADD COLUMN IF NOT EXISTS peak_observed BOOLEAN NOT NULL DEFAULT FALSE;
