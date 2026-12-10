-- Migration 037: keep every Check a song check, and rate windows of any length
--
-- ADR-0019, docs/AUDIO-CHECKS.md.
--
-- audio_checks: one row per check made on the Check a song page
--   (routers/audio_checks.py), of a file or of a link, kept indefinitely as
--   history and data. Never listed back to the user. user_id is who checked;
--   deleting the user deletes their checks. source is how the song was
--   given: file, spotify, isrc or url. checked is what was checked: the
--   file's name, or the link as it was typed. A file check keeps its
--   measurements, as measured; a link check is sent to SH Labs only and has
--   none. The AI result is kept as song_audio_checks keeps it.
--
-- rate_limit_windows.window_seconds: how long each window lasts. Pruning
--   deleted every window older than the pruning limiter's own window, so the
--   per-minute request limit cleared the audio-check windows every minute.
--   A window is now pruned only once its own length has passed. Existing
--   rows take 60, the request limit's.
--
-- Additive only. Idempotent.

CREATE TABLE IF NOT EXISTS audio_checks (
  id                  TEXT PRIMARY KEY,
  user_id             TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  source              TEXT NOT NULL,
  checked             TEXT,
  extension           TEXT,
  codec               TEXT,
  container           TEXT,
  sample_rate_hz      INTEGER,
  bit_depth           INTEGER,
  bitrate_bps         BIGINT,
  channels            INTEGER,
  duration_s          DOUBLE PRECISION,
  integrated_lufs     DOUBLE PRECISION,
  true_peak_dbtp      DOUBLE PRECISION,
  max_short_term_lufs DOUBLE PRECISION,
  loudness_range_lu   DOUBLE PRECISION,
  ai_status           TEXT NOT NULL,
  ai_response         JSONB,
  ai_error            TEXT,
  checked_at          BIGINT NOT NULL,
  CONSTRAINT ck_audio_checks_source CHECK (
    source IN ('file', 'spotify', 'isrc', 'url')
  ),
  CONSTRAINT ck_audio_checks_ai_status CHECK (
    ai_status IN ('checked', 'opted_out', 'not_asked', 'not_configured', 'error')
  )
);

CREATE INDEX IF NOT EXISTS idx_audio_checks_user
  ON audio_checks (user_id, checked_at);

ALTER TABLE rate_limit_windows
  ADD COLUMN IF NOT EXISTS window_seconds DOUBLE PRECISION NOT NULL DEFAULT 60;
