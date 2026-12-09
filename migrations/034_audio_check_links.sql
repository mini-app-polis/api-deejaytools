-- Migration 034: short-lived links to a file for AI detection
--
-- ADR-0019. SH Labs fetches the audio it checks from a URL and takes no
-- upload, so the API serves the one file at a link that expires within
-- minutes. Drive sharing is never changed.
--
-- audio_check_links: one link. token_sha256 is the SHA-256 of the link's
--   token, hex; the token itself is only ever in the URL. The link serves
--   either a stored song (song_id, streamed from its Drive file) or a file
--   the API holds on its own disk (file_path, a check-page upload), never
--   both. expires_at is in epoch milliseconds; an expired link serves
--   nothing and is deleted by the next link made.
--
-- Additive only. Idempotent.

CREATE TABLE IF NOT EXISTS audio_check_links (
  token_sha256 TEXT PRIMARY KEY,
  song_id      TEXT REFERENCES songs(id) ON DELETE CASCADE,
  file_path    TEXT,
  expires_at   BIGINT NOT NULL,
  created_at   BIGINT NOT NULL,
  CONSTRAINT ck_audio_check_links_one_target
    CHECK ((song_id IS NULL) <> (file_path IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_audio_check_links_expires_at
  ON audio_check_links (expires_at);
