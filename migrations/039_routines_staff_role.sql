-- Migration 039: the Routines staff role takes the floor trials from the DJ
--
-- ADR-0012. The DJ role did two jobs: running the floor trials and playing
-- the music. Not every DJ works the floor trials, so the floor trials become
-- a fourth per-event staff role, routines (deejaytools-event-routines),
-- granted like the others by an event's managers and by admins. Routines
-- carries the floor-trial scopes (queue.read, queue.manage, runs.read,
-- delegation.act) plus fx.read and entries.read; the DJ keeps its music
-- side (dj-songs.write, fx.read, entries.read) and loses the floor-trial
-- scopes. One person may hold both roles on one event.
--
-- Both roles, and the event manager, are shared the event's Drive folder.
-- Reading the folder's links took deejaytools.queue.read, which the DJ no
-- longer holds, so it gets its own scope, deejaytools.drive-folder.read,
-- carried by exactly the roles the folder is shared with (and the admin
-- role, globally).
--
-- Each grant carries its role's scopes as explicit grants on event:<id>
-- (staff.py), so the people already on an event's staff are rewritten here
-- as a grant made from now on would write them:
--   - every DJ and event manager gains drive-folder.read on their event;
--   - every DJ loses the floor-trial scopes on their event, unless another
--     role they hold on the same event still carries the scope, as revoking
--     a role decides it (staff.scopes_to_remove).
-- No one is granted routines here: who works an event's floor trials is
-- the event's own choice, made through the staff routes.
--
-- Idempotent: safe to run again.

ALTER TABLE event_staff_grants
  DROP CONSTRAINT IF EXISTS event_staff_grants_role_check;
ALTER TABLE event_staff_grants
  ADD CONSTRAINT event_staff_grants_role_check
  CHECK (role IN ('coordinator', 'dj', 'routines', 'event-manager'));

INSERT INTO identity_roles (name, description) VALUES
  ('deejaytools-event-routines', 'Per event only: runs the floor trials.')
ON CONFLICT (name) DO NOTHING;

UPDATE identity_roles
SET description = 'Per event only: plays the music.'
WHERE name = 'deejaytools-event-dj';

INSERT INTO identity_role_scopes (role_name, scope) VALUES
  ('deejaytools-admin',          'deejaytools.drive-folder.read'),
  ('deejaytools-event-routines', 'deejaytools.entries.read'),
  ('deejaytools-event-routines', 'deejaytools.fx.read'),
  ('deejaytools-event-routines', 'deejaytools.queue.read'),
  ('deejaytools-event-routines', 'deejaytools.queue.manage'),
  ('deejaytools-event-routines', 'deejaytools.runs.read'),
  ('deejaytools-event-routines', 'deejaytools.delegation.act'),
  ('deejaytools-event-routines', 'deejaytools.drive-folder.read'),
  ('deejaytools-event-dj',       'deejaytools.drive-folder.read'),
  ('deejaytools-event-manager',  'deejaytools.drive-folder.read')
ON CONFLICT (role_name, scope) DO NOTHING;

DELETE FROM identity_role_scopes
WHERE role_name = 'deejaytools-event-dj'
  AND scope IN (
    'deejaytools.queue.read',
    'deejaytools.queue.manage',
    'deejaytools.runs.read',
    'deejaytools.delegation.act'
  );

-- drive-folder.read for everyone already on an event's staff in a role
-- that now carries it, on that event.
INSERT INTO identity_explicit_grants (principal_id, scope, resource, granted_by)
SELECT p.id, rs.scope, 'event:' || g.event_id,
       CASE g.role
         WHEN 'coordinator' THEN 'deejaytools-event-coordinator'
         WHEN 'dj' THEN 'deejaytools-event-dj'
         WHEN 'routines' THEN 'deejaytools-event-routines'
         WHEN 'event-manager' THEN 'deejaytools-event-manager'
       END || ':' || g.granted_by
FROM event_staff_grants g
JOIN identity_principals p ON p.subject = g.user_id
JOIN identity_role_scopes rs
  ON rs.role_name = CASE g.role
       WHEN 'coordinator' THEN 'deejaytools-event-coordinator'
       WHEN 'dj' THEN 'deejaytools-event-dj'
       WHEN 'routines' THEN 'deejaytools-event-routines'
       WHEN 'event-manager' THEN 'deejaytools-event-manager'
     END
 AND rs.scope = 'deejaytools.drive-folder.read'
ON CONFLICT (principal_id, scope, resource) DO NOTHING;

-- The floor-trial scopes a DJ held on their event, unless another role they
-- hold there still carries them.
DELETE FROM identity_explicit_grants g
USING identity_principals p
WHERE g.principal_id = p.id
  AND g.scope IN (
    'deejaytools.queue.read',
    'deejaytools.queue.manage',
    'deejaytools.runs.read',
    'deejaytools.delegation.act'
  )
  AND g.resource LIKE 'event:%'
  -- A DJ on this event...
  AND EXISTS (
    SELECT 1 FROM event_staff_grants dj
    WHERE dj.user_id = p.subject
      AND dj.role = 'dj'
      AND 'event:' || dj.event_id = g.resource
  )
  -- ...with no other role on it that still carries the scope.
  AND NOT EXISTS (
    SELECT 1
    FROM event_staff_grants other
    JOIN identity_role_scopes rs
      ON rs.role_name = CASE other.role
        WHEN 'coordinator' THEN 'deejaytools-event-coordinator'
        WHEN 'dj' THEN 'deejaytools-event-dj'
        WHEN 'routines' THEN 'deejaytools-event-routines'
        WHEN 'event-manager' THEN 'deejaytools-event-manager'
      END
     AND rs.scope = g.scope
    WHERE other.user_id = p.subject
      AND 'event:' || other.event_id = g.resource
  );
