-- Migration 041: NovInt Routines is renamed NextGen; Superstar leaves the
-- shared list
--
-- ADR-0018. The shared division NovInt Routines is now NextGen
-- (domain.DIVISION_GROUPS). Every stored use of the old name takes the new
-- one: the same rows, renamed, so their history stays. Songs, song
-- submissions, an event's divisions and run limits, session divisions,
-- check-ins, runs and DJ song lists. A registration list keeps the
-- division as the event's own export names it (migration 009).
--
-- An event may already have its own division named NextGen, in any case.
-- The two become one, never NextGen twice: the event's own row is dropped
-- and the shared NextGen takes its place (or the own row becomes the shared
-- one, when the event did not choose NovInt Routines), and every stored use
-- of the own division's spelling is renamed NextGen too. A session that ran
-- both keeps one NextGen row: priority if either was (keeping the priority
-- run limit), else standard if either was, else not eligible. Its check-ins
-- move to that row before the others are removed, as in migration 033.
--
-- Superstar is no longer on the shared list. Data stored as Superstar keeps
-- its label. An event that chose Superstar from the shared list keeps
-- running it, as a division of its own, after the ones it has.
--
-- Drive is not touched: folders already named NovInt Routines stay as they
-- are; songs filed from now on go to a NextGen folder.
--
-- Runs after migration 040 (session_divisions.state). Idempotent.

-- Songs: their upload division.
UPDATE songs SET division = 'NextGen'
 WHERE division = 'NovInt Routines' OR lower(division) = 'nextgen';

-- Song submissions: the division they are entered under, when not the song's.
UPDATE event_song_submissions SET division = 'NextGen'
 WHERE division = 'NovInt Routines' OR lower(division) = 'nextgen';

-- An event's divisions: its own NextGen goes where the shared one is ...
DELETE FROM event_divisions own
 WHERE own.is_own
   AND lower(own.division_name) = 'nextgen'
   AND EXISTS (
     SELECT 1 FROM event_divisions s
      WHERE s.event_id = own.event_id
        AND NOT s.is_own
        AND s.division_name IN ('NovInt Routines', 'NextGen')
   );
-- ... and is the shared one where the event did not choose it.
UPDATE event_divisions SET division_name = 'NextGen', is_own = false
 WHERE division_name = 'NovInt Routines' OR lower(division_name) = 'nextgen';

-- An event's run limits: one NextGen row, the greatest limit kept.
INSERT INTO event_division_run_limits (event_id, division_name, priority_run_limit)
SELECT event_id, 'NextGen', max(priority_run_limit)
  FROM event_division_run_limits
 WHERE division_name = 'NovInt Routines' OR lower(division_name) = 'nextgen'
 GROUP BY event_id
ON CONFLICT (event_id, division_name)
  DO UPDATE SET priority_run_limit = EXCLUDED.priority_run_limit;
DELETE FROM event_division_run_limits
 WHERE (division_name = 'NovInt Routines' OR lower(division_name) = 'nextgen')
   AND division_name <> 'NextGen';

-- Session divisions: one NextGen row per session, merged ...
INSERT INTO session_divisions
  (id, session_id, division_name, state, sort_order, priority_run_limit)
SELECT gen_random_uuid()::text, session_id, 'NextGen',
       CASE
         WHEN bool_or(state = 'priority') THEN 'priority'
         WHEN bool_or(state = 'standard') THEN 'standard'
         ELSE 'not_eligible'
       END,
       min(sort_order),
       coalesce(
         max(priority_run_limit) FILTER (WHERE state = 'priority'),
         max(priority_run_limit)
       )
  FROM session_divisions
 WHERE division_name = 'NovInt Routines' OR lower(division_name) = 'nextgen'
 GROUP BY session_id
ON CONFLICT (session_id, division_name) DO UPDATE
   SET state = EXCLUDED.state,
       sort_order = EXCLUDED.sort_order,
       priority_run_limit = EXCLUDED.priority_run_limit;
-- ... its check-ins and runs moved to it, then the old rows removed.
UPDATE checkins SET division_name = 'NextGen'
 WHERE (division_name = 'NovInt Routines' OR lower(division_name) = 'nextgen')
   AND division_name <> 'NextGen';
UPDATE runs SET division_name = 'NextGen'
 WHERE (division_name = 'NovInt Routines' OR lower(division_name) = 'nextgen')
   AND division_name <> 'NextGen';
DELETE FROM session_divisions
 WHERE (division_name = 'NovInt Routines' OR lower(division_name) = 'nextgen')
   AND division_name <> 'NextGen';

-- DJ song lists name the event's divisions too.
UPDATE dj_song_entries SET division = 'NextGen'
 WHERE division = 'NovInt Routines' OR lower(division) = 'nextgen';

-- Superstar chosen from the shared list: now one of the event's own.
UPDATE event_divisions d
   SET is_own = true,
       sort_order = coalesce(
         (SELECT max(o.sort_order) + 1 FROM event_divisions o
           WHERE o.event_id = d.event_id AND o.is_own),
         0
       )
 WHERE d.division_name = 'Superstar' AND NOT d.is_own;
