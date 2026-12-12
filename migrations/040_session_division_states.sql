-- Migration 040: a session's divisions have a state, not a priority flag
--
-- ADR-0018. Each division of a floor-trial session is in one of three
-- states for that session: priority, standard, or not_eligible. A dancer in
-- a division that is not eligible for a session cannot check in to it; the
-- session still lists the division, since the event runs it.
--
-- session_divisions.state replaces session_divisions.is_priority: a
-- priority division stays priority, every other becomes standard, and each
-- row keeps its priority_run_limit.
--
-- Idempotent: safe on a database where it is already there.

ALTER TABLE session_divisions
  ADD COLUMN IF NOT EXISTS state TEXT NOT NULL DEFAULT 'standard';

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
     WHERE table_schema = current_schema()
       AND table_name = 'session_divisions'
       AND column_name = 'is_priority'
  ) THEN
    UPDATE session_divisions
       SET state = CASE WHEN is_priority THEN 'priority' ELSE 'standard' END;
    ALTER TABLE session_divisions DROP COLUMN is_priority;
  END IF;
END
$$;

ALTER TABLE session_divisions
  DROP CONSTRAINT IF EXISTS session_divisions_state_check;
ALTER TABLE session_divisions
  ADD CONSTRAINT session_divisions_state_check
  CHECK (state IN ('priority', 'standard', 'not_eligible'));
