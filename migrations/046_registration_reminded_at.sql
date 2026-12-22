-- Migration 046: when a registration entry was last emailed about
--
-- event_registrations.reminded_at: when an admin last emailed the entry's
--   dancer to submit the song they likely have on file
--   (POST /v1/admin/events/{id}/registrations/reminder-emails), epoch ms.
--   Null until then. Shown to admins only: event staff are never told that
--   someone has a song on file.
--
-- Additive only. Idempotent.

ALTER TABLE event_registrations ADD COLUMN IF NOT EXISTS reminded_at BIGINT;
