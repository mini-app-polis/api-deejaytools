-- Migration 020: FX music
--
-- ADR-0015. A shared pool of FX songs (stingers, bumpers, walk-ons), each in
-- one category, and the FX an event's managers pick from the pool for the
-- event. The pool is for event staff only: anyone holding a staff role on any
-- event (and admins) sees it; event managers (of any event) and admins add to
-- it; only admins keep its categories. An FX song added to an event is
-- written, tagged, into the event's Drive folder, <event>/FX/<category>/,
-- which is already shared with its DJs and event managers.
--
-- fx_categories: the pool's categories. Names are unique ignoring case.
-- fx_songs: the pool. Each file is kept as uploaded in <root>/FX/ in Drive
--   (drive_file_id, NULL until the build_fx_song Drive job has stored it).
--   Soft-deleted (deleted_at): a deleted song leaves the pool, but the events
--   it was added to keep their files until it is removed from them.
--   category_id is NULL only for a deleted song whose category was then
--   deleted.
-- fx_uploads: an uploaded FX file's bytes, until build_fx_song has stored
--   them in Drive (as song_uploads holds a routine's).
-- event_fx_songs: an FX song added to an event, with its tagged file in the
--   event's Drive folder (drive_copy_file_id), the category folder it is in
--   (drive_folder_id) and the title and category it was tagged with
--   (drive_copy_tags), all set by the place_event_fx Drive job, which writes
--   the file again when the song's title or category changes. One row per
--   song per event.
-- drive_jobs.event_fx_id, drive_jobs.fx_song_id: the row a place_event_fx or
--   build_fx_song job is about. Not foreign keys: like submission_id, a job
--   outlives its row.
--
-- Scopes. deejaytools.fx.read: the admin role and all three staff roles.
-- deejaytools.fx.write: the admin role and the event manager.
-- deejaytools.fx-categories.write: the admin role only. A staff role carries
-- its scopes as explicit grants on event:<id> (staff.py), so each person
-- already on an event's staff is given the new ones there, as a grant made
-- from now on gives them.
--
-- Additive only. Idempotent: safe on a database where any of it is there.

CREATE TABLE IF NOT EXISTS fx_categories (
  id          TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  created_by  TEXT NOT NULL,
  -- Epoch milliseconds, as everywhere in this schema.
  created_at  BIGINT NOT NULL,
  updated_at  BIGINT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_fx_categories_name
  ON fx_categories (lower(name));

CREATE TABLE IF NOT EXISTS fx_songs (
  id                   TEXT PRIMARY KEY,
  category_id          TEXT REFERENCES fx_categories(id) ON DELETE SET NULL,
  title                TEXT NOT NULL,
  original_filename    TEXT NOT NULL,
  mime_type            TEXT NOT NULL,
  size_bytes           BIGINT NOT NULL,
  drive_file_id        TEXT,
  uploaded_by_user_id  TEXT NOT NULL REFERENCES users(id),
  created_at           BIGINT NOT NULL,
  updated_at           BIGINT NOT NULL,
  deleted_at           BIGINT
);

CREATE INDEX IF NOT EXISTS idx_fx_songs_category
  ON fx_songs (category_id)
  WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS fx_uploads (
  fx_song_id  TEXT PRIMARY KEY REFERENCES fx_songs(id) ON DELETE CASCADE,
  data        BYTEA NOT NULL,
  created_at  BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_fx_songs (
  id                  TEXT PRIMARY KEY,
  event_id            TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  fx_song_id          TEXT NOT NULL REFERENCES fx_songs(id),
  added_by_user_id    TEXT NOT NULL REFERENCES users(id),
  drive_copy_file_id  TEXT,
  drive_folder_id     TEXT,
  drive_copy_tags     TEXT,
  created_at          BIGINT NOT NULL,
  UNIQUE (event_id, fx_song_id)
);

CREATE INDEX IF NOT EXISTS idx_event_fx_songs_song
  ON event_fx_songs (fx_song_id);

ALTER TABLE drive_jobs ADD COLUMN IF NOT EXISTS event_fx_id TEXT;
ALTER TABLE drive_jobs ADD COLUMN IF NOT EXISTS fx_song_id TEXT;

INSERT INTO identity_role_scopes (role_name, scope) VALUES
  ('deejaytools-admin',             'deejaytools.fx.read'),
  ('deejaytools-admin',             'deejaytools.fx.write'),
  ('deejaytools-admin',             'deejaytools.fx-categories.write'),
  ('deejaytools-event-coordinator', 'deejaytools.fx.read'),
  ('deejaytools-event-dj',          'deejaytools.fx.read'),
  ('deejaytools-event-manager',     'deejaytools.fx.read'),
  ('deejaytools-event-manager',     'deejaytools.fx.write')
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
 AND rs.scope IN ('deejaytools.fx.read', 'deejaytools.fx.write')
ON CONFLICT (principal_id, scope, resource) DO NOTHING;
