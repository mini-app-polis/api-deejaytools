-- Migration 043: events that never chose divisions keep running Superstar
--
-- ADR-0018. An event with no event_divisions rows runs the whole shared
-- list. Before migration 041 that list held Superstar; 041 took it off and
-- kept it, as one of the event's own, only for events that had chosen it
-- explicitly. An event that had chosen nothing lost it, though its data
-- may still use it.
--
-- Each such event that stores anything under Superstar (song submissions,
-- by the division they count as; its run limits; its sessions' divisions,
-- check-ins and runs; its DJ song lists) now chooses, explicitly, what it
-- ran before 041: every division on today's shared list (NovInt Routines is
-- NextGen there), and Superstar as its own after them. It keeps running
-- exactly what it ran. Events with no Superstar data are left on the shared
-- list, and events that chose their divisions are not touched.
--
-- The shared list below is the list as it stands when this runs
-- (domain.DIVISION_GROUPS, Other aside, which is never chosen).
--
-- Idempotent: an event is only written while it has no event_divisions
-- rows, so a second run finds nothing to do.

WITH unchosen AS (
  SELECT e.id
    FROM events e
   WHERE NOT EXISTS (SELECT 1 FROM event_divisions d WHERE d.event_id = e.id)
),
superstar AS (
  SELECT u.id AS event_id
    FROM unchosen u
   WHERE EXISTS (
           SELECT 1
             FROM event_song_submissions s
             JOIN songs g ON g.id = s.song_id
            WHERE s.event_id = u.id
              AND btrim(coalesce(s.division, g.division, '')) = 'Superstar'
         )
      OR EXISTS (
           SELECT 1 FROM event_division_run_limits l
            WHERE l.event_id = u.id AND btrim(l.division_name) = 'Superstar'
         )
      OR EXISTS (
           SELECT 1
             FROM sessions ss
             JOIN session_divisions sd ON sd.session_id = ss.id
            WHERE ss.event_id = u.id AND btrim(sd.division_name) = 'Superstar'
         )
      OR EXISTS (
           SELECT 1
             FROM sessions ss
             JOIN checkins c ON c.session_id = ss.id
            WHERE ss.event_id = u.id AND btrim(c.division_name) = 'Superstar'
         )
      OR EXISTS (
           SELECT 1 FROM runs r
            WHERE btrim(r.division_name) = 'Superstar'
              AND (
                r.event_id = u.id
                OR (
                  r.event_id IS NULL
                  AND r.session_id IN (SELECT id FROM sessions WHERE event_id = u.id)
                )
              )
         )
      OR EXISTS (
           SELECT 1 FROM dj_song_entries j
            WHERE j.event_id = u.id AND btrim(j.division) = 'Superstar'
         )
),
chosen (division_name, is_own) AS (
  VALUES
    ('Classic', false),
    ('Showcase', false),
    ('Rising Star Classic', false),
    ('Rising Star Showcase', false),
    ('ProAm LeaderAm', false),
    ('ProAm FollowerAm', false),
    ('NextGen', false),
    ('Sophisticated', false),
    ('Masters', false),
    ('Juniors', false),
    ('Young Adult', false),
    ('Exhibition', false),
    ('Carolina Shag Divisions', false),
    ('Teams', false),
    ('Cabaret', false),
    ('Superstar', true)
)
INSERT INTO event_divisions
  (id, event_id, division_name, is_own, sort_order, created_at)
SELECT gen_random_uuid()::text, s.event_id, c.division_name, c.is_own, 0,
       (extract(epoch FROM clock_timestamp()) * 1000)::bigint
  FROM superstar s
 CROSS JOIN chosen c
ON CONFLICT (event_id, division_name) DO NOTHING;
