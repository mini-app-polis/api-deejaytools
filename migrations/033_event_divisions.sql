-- Migration 033: an event's own divisions, and Other with a typed division
--
-- ADR-0018.
--
-- event_divisions: the divisions an event runs. A row with is_own false is a
--   division chosen from the shared list (domain.DIVISION_GROUPS), ordered by
--   that list; a row with is_own true is one of the event's own, ordered by
--   sort_order (the order they were added). An event with no rows has not
--   chosen, and runs the whole shared list. Other is never stored: every
--   event offers it, last. Deleting the event deletes its rows.
--
-- songs.other_division, event_song_submissions.other_division,
-- checkins.other_division: the division typed in when the division is Other.
--   Null for every other division, and for an Other entry stored before
--   this migration.
--
-- "My Division Is Not Listed" becomes "Other" wherever a division is stored.
--   checkins and runs reference session_divisions by name, so a session's
--   row is copied under the new name, its check-ins and runs moved over, and
--   the old row removed. Files in Drive keep their folders and names.
--
-- Idempotent: safe on a database where it is already there.

CREATE TABLE IF NOT EXISTS event_divisions (
  id            TEXT PRIMARY KEY,
  event_id      TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  division_name TEXT NOT NULL,
  is_own        BOOLEAN NOT NULL,
  sort_order    INTEGER NOT NULL DEFAULT 0,
  created_at    BIGINT NOT NULL,
  CONSTRAINT uq_event_divisions_event_division UNIQUE (event_id, division_name)
);

CREATE INDEX IF NOT EXISTS idx_event_divisions_event_id
  ON event_divisions (event_id);

ALTER TABLE songs ADD COLUMN IF NOT EXISTS other_division TEXT;
ALTER TABLE event_song_submissions ADD COLUMN IF NOT EXISTS other_division TEXT;
ALTER TABLE checkins ADD COLUMN IF NOT EXISTS other_division TEXT;

UPDATE songs SET division = 'Other'
 WHERE division = 'My Division Is Not Listed';
UPDATE event_song_submissions SET division = 'Other'
 WHERE division = 'My Division Is Not Listed';
UPDATE event_division_run_limits SET division_name = 'Other'
 WHERE division_name = 'My Division Is Not Listed'
   AND NOT EXISTS (
     SELECT 1 FROM event_division_run_limits o
      WHERE o.event_id = event_division_run_limits.event_id
        AND o.division_name = 'Other'
   );
DELETE FROM event_division_run_limits
 WHERE division_name = 'My Division Is Not Listed';

INSERT INTO session_divisions
  (id, session_id, division_name, is_priority, sort_order, priority_run_limit)
SELECT gen_random_uuid()::text, sd.session_id, 'Other', sd.is_priority,
       sd.sort_order, sd.priority_run_limit
  FROM session_divisions sd
 WHERE sd.division_name = 'My Division Is Not Listed'
   AND NOT EXISTS (
     SELECT 1 FROM session_divisions o
      WHERE o.session_id = sd.session_id AND o.division_name = 'Other'
   );
UPDATE checkins SET division_name = 'Other'
 WHERE division_name = 'My Division Is Not Listed';
UPDATE runs SET division_name = 'Other'
 WHERE division_name = 'My Division Is Not Listed';
DELETE FROM session_divisions
 WHERE division_name = 'My Division Is Not Listed';
