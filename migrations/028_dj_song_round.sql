-- Migration 028: the round a DJ plans a song for
--
-- ADR-0016. A contest's prelims, semifinals and finals each have their own
-- heats, so a heat's number alone does not say which one is meant.
--
-- dj_song_entries.round: prelims, quarterfinals, semifinals or finals; null
--   when none is given.
--
-- Additive only. Idempotent: safe on a database where it is already there.

ALTER TABLE dj_song_entries ADD COLUMN IF NOT EXISTS round TEXT;
