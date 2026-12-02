-- Migration 022: FX uploaded for one event only
--
-- ADR-0015. An event's managers can upload an FX song straight to the event,
-- without adding it to the shared pool. It is an fx_songs row like any other,
-- stored, tagged and copied into the event's Drive folder by the same Drive
-- jobs, with event_id naming the one event it belongs to.
--
-- fx_songs.event_id: the event an FX song was uploaded for; NULL for a song
--   in the pool. Such a song is never listed in the pool and cannot be added
--   to another event; removing it from its event removes it (soft delete),
--   and its tagged file is kept in <root>/FX/_event_only/, not the pool's
--   folder. ON DELETE SET NULL, though deleting an event retires its songs
--   first.
--
-- Additive only. Idempotent: safe on a database where any of it is there.

ALTER TABLE fx_songs
  ADD COLUMN IF NOT EXISTS event_id TEXT REFERENCES events(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_fx_songs_event
  ON fx_songs (event_id)
  WHERE event_id IS NOT NULL;
