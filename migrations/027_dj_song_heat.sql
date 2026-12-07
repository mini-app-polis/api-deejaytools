-- Migration 027: the heat a DJ plans a song for
--
-- ADR-0016. One import may cover several contests and heats, so each song
-- says its own.
--
-- dj_song_entries.heat: the heat's number within the song's division; null
--   when the contest has no heats or none is given.
--
-- Additive only. Idempotent: safe on a database where it is already there.

ALTER TABLE dj_song_entries ADD COLUMN IF NOT EXISTS heat INTEGER;
