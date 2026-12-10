-- Migration 038: each measured song's waveform
--
-- ADR-0019, docs/AUDIO-CHECKS.md.
--
-- song_audio_checks.waveform_peaks: the song's waveform, for My Content to
--   draw without fetching the audio: a JSON array of numbers from 0 to 1,
--   each the loudest sample of one equal stretch of the song. Written by the
--   same FFmpeg pass that measures the song; for songs measured before this
--   migration, by the scheduler's waveform backfill
--   (services/song_waveforms.py), which never calls SH Labs and never counts
--   against anyone's checks. Null until written, or when the file could not
--   be read.
-- song_audio_checks.waveform_checked_at: when the waveform was last tried,
--   epoch ms, so a file whose waveform cannot be read is tried again only a
--   day later. Null for songs measured before this migration.
--
-- Additive only. Idempotent.

ALTER TABLE song_audio_checks ADD COLUMN IF NOT EXISTS waveform_peaks JSONB;
ALTER TABLE song_audio_checks ADD COLUMN IF NOT EXISTS waveform_checked_at BIGINT;
