-- Migration 042: each measured song's waveform RMS beside its peaks
--
-- ADR-0019, docs/AUDIO-CHECKS.md.
--
-- song_audio_checks.waveform_rms: the body of the song's waveform, for My
--   Content to draw under its peaks: a JSON array as long as waveform_peaks,
--   each the RMS level of the same stretch of the song, from 0 to 1 as a
--   fraction of full scale (linear: not normalised, not in dB). Written by
--   the FFmpeg pass that measures the song, with the peaks. Songs that have
--   peaks and no RMS are measured again for both by the scheduler's waveform
--   backfill (services/song_waveforms.py), one a tick, from their stored
--   file. Null until written, or when the file could not be read.
--
-- Additive only. Idempotent.

ALTER TABLE song_audio_checks ADD COLUMN IF NOT EXISTS waveform_rms JSONB;
