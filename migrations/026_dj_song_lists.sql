-- Migration 026: DJ song lists
--
-- ADR-0016. The songs each DJ plans to play at an event, by division, for
-- planning coordination: a DJ imports the list from their DJ software and
-- sees which of their songs another DJ at the same event also has; the
-- event's managers see every DJ's list and the matches across them.
--
-- dj_song_entries: one song on one person's list for one event and
--   division. level and contest_type are free text as entered (they vary
--   from event to event); matching is across the whole event for now, and
--   they are kept so it can later be limited to the same level or contest
--   type. title, artist and remix are what the person sees and edits.
--   raw_text is the line the song came from, and source_path the song file's
--   path when the list carried one (a VirtualDJ .m3u does). import_key is the
--   entry's identity across re-imports (the path when there is one, else the
--   normalized title and artist as imported); it is not changed by a hand
--   edit, so an edited entry stays the same entry when the list is imported
--   again. match_key is the normalized title and artist as they are now, for
--   finding exact matches without comparing every pair.
--
-- Scopes. deejaytools.dj-songs.write (keep one's own list on the event): the
-- admin role, the DJ and the event manager. deejaytools.dj-songs.read (every
-- list on the event): the admin role and the event manager. A staff role
-- carries its scopes as explicit grants on event:<id> (staff.py), so each
-- person already on an event's staff is given the new ones there, as a grant
-- made from now on gives them.
--
-- Additive only. Idempotent: safe on a database where any of it is there.

CREATE TABLE IF NOT EXISTS dj_song_entries (
  id            TEXT PRIMARY KEY,
  event_id      TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  division      TEXT NOT NULL,
  level         TEXT,
  contest_type  TEXT,
  position      INTEGER NOT NULL,
  title         TEXT NOT NULL,
  artist        TEXT NOT NULL DEFAULT '',
  remix         TEXT NOT NULL DEFAULT '',
  raw_text      TEXT NOT NULL DEFAULT '',
  source_path   TEXT,
  import_key    TEXT NOT NULL,
  match_key     TEXT NOT NULL,
  -- Epoch milliseconds, as everywhere in this schema.
  created_at    BIGINT NOT NULL,
  updated_at    BIGINT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dj_song_entries_event
  ON dj_song_entries (event_id);

CREATE INDEX IF NOT EXISTS idx_dj_song_entries_list
  ON dj_song_entries (event_id, user_id, lower(division), position);

INSERT INTO identity_role_scopes (role_name, scope) VALUES
  ('deejaytools-admin',         'deejaytools.dj-songs.write'),
  ('deejaytools-admin',         'deejaytools.dj-songs.read'),
  ('deejaytools-event-dj',      'deejaytools.dj-songs.write'),
  ('deejaytools-event-manager', 'deejaytools.dj-songs.write'),
  ('deejaytools-event-manager', 'deejaytools.dj-songs.read')
ON CONFLICT (role_name, scope) DO NOTHING;

-- The new scopes for everyone already on an event's staff, on that event,
-- as staff.grant_event_role writes them for a grant made from now on.
INSERT INTO identity_explicit_grants (principal_id, scope, resource, granted_by)
SELECT p.id, rs.scope, 'event:' || g.event_id,
       CASE g.role
         WHEN 'coordinator' THEN 'deejaytools-event-coordinator'
         WHEN 'dj' THEN 'deejaytools-event-dj'
         WHEN 'event-manager' THEN 'deejaytools-event-manager'
       END || ':' || g.granted_by
FROM event_staff_grants g
JOIN identity_principals p ON p.subject = g.user_id
JOIN identity_role_scopes rs
  ON rs.role_name = CASE g.role
       WHEN 'coordinator' THEN 'deejaytools-event-coordinator'
       WHEN 'dj' THEN 'deejaytools-event-dj'
       WHEN 'event-manager' THEN 'deejaytools-event-manager'
     END
 AND rs.scope IN ('deejaytools.dj-songs.write', 'deejaytools.dj-songs.read')
ON CONFLICT (principal_id, scope, resource) DO NOTHING;
