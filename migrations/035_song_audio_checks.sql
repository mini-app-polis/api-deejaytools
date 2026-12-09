-- Migration 035: each song's audio check, and its AI detection choice
--
-- ADR-0019, docs/AUDIO-CHECKS.md.
--
-- songs.ai_detection_opt_out: the choice made at upload. True: the file is
--   never sent to SH Labs. False: it is. Null: uploaded before the choice
--   was offered, so never sent either, and its AI result says "not asked".
--
-- song_audio_checks: one row per measured song, written by the scheduler
--   (services/audio_checks.py, check_songs). The measurements are stored as
--   measured; whether they meet the standard is worked out when they are
--   read, against the current standard. error is set when the file could not
--   be measured. extension is the stored file's, which the extension rule
--   compares with the detected format. The AI result is kept apart:
--   ai_status is checked, opted_out, not_asked, not_configured or error,
--   ai_response is SH Labs' answer as it gave it, ai_error why there is
--   none. A row with an error, or with an AI result of error or
--   not_configured, is checked again a day after checked_at. Deleting the
--   song deletes its row.
--
-- Additive only. Idempotent.

ALTER TABLE songs ADD COLUMN IF NOT EXISTS ai_detection_opt_out BOOLEAN;

CREATE TABLE IF NOT EXISTS song_audio_checks (
  song_id             TEXT PRIMARY KEY REFERENCES songs(id) ON DELETE CASCADE,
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
  error               TEXT,
  ai_status           TEXT NOT NULL,
  ai_response         JSONB,
  ai_error            TEXT,
  checked_at          BIGINT NOT NULL,
  CONSTRAINT ck_song_audio_checks_ai_status CHECK (
    ai_status IN ('checked', 'opted_out', 'not_asked', 'not_configured', 'error')
  )
);

CREATE INDEX IF NOT EXISTS idx_song_audio_checks_checked_at
  ON song_audio_checks (checked_at);
