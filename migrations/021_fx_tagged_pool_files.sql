-- Migration 021: the FX pool's files carry their tags
--
-- ADR-0015. Migration 020 kept each FX upload untagged in the pool and wrote
-- the tags into each event's copy. The pool now keeps two files per song:
-- the upload as it arrived (fx_songs.drive_file_id, now under
-- <root>/FX/_originals/) and a tagged file written from it
-- (fx_songs.tagged_file_id, in <root>/FX/), which every event's copy is a
-- Drive copy of. A change to a song's title or category writes a new tagged
-- file from the original, so the tags' comment always records what the
-- upload arrived with.
--
-- fx_songs.tagged_file_id: the tagged file; NULL until a retag_fx_song Drive
--   job has written it.
-- fx_songs.tagged_with: the title and category it was tagged with; a retag
--   with the same does nothing.
-- event_fx_songs.drive_copy_tags becomes drive_copy_source_id: the tagged
--   pool file the event's copy was made from. A copy made from any other
--   (a copy made under migration 020, or from a file since re-tagged) is
--   replaced by the next place_event_fx job.
-- drive_jobs gains no column: retag_fx_song is about an fx_songs row, like
--   build_fx_song, through fx_song_id.
--
-- Every stored song with no tagged file yet gets a retag_fx_song job, which
-- then queues place_event_fx for the events it was added to.
--
-- Idempotent: safe on a database where any of it is there.

ALTER TABLE fx_songs ADD COLUMN IF NOT EXISTS tagged_file_id TEXT;
ALTER TABLE fx_songs ADD COLUMN IF NOT EXISTS tagged_with TEXT;

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_name = 'event_fx_songs' AND column_name = 'drive_copy_tags'
  ) THEN
    ALTER TABLE event_fx_songs RENAME COLUMN drive_copy_tags TO drive_copy_source_id;
  END IF;
END $$;
ALTER TABLE event_fx_songs ADD COLUMN IF NOT EXISTS drive_copy_source_id TEXT;

INSERT INTO drive_jobs
  (id, kind, fx_song_id, status, attempts, next_attempt_at, created_at, updated_at)
SELECT gen_random_uuid()::text, 'retag_fx_song', s.id, 'pending', 0,
       (extract(epoch FROM now()) * 1000)::bigint,
       (extract(epoch FROM now()) * 1000)::bigint,
       (extract(epoch FROM now()) * 1000)::bigint
FROM fx_songs s
WHERE s.drive_file_id IS NOT NULL
  AND s.tagged_file_id IS NULL
  AND s.deleted_at IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM drive_jobs j
    WHERE j.kind = 'retag_fx_song' AND j.fx_song_id = s.id
      AND j.status IN ('pending', 'running')
  );
