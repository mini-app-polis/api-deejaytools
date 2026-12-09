-- Migration 036: admins read every song's audio check
--
-- ADR-0019. A song's audio check is shown to the song's owner and to
-- admins; event staff do not see it. The owner needs no scope: their own
-- song reads carry it. deejaytools.audio-checks.read lets an admin's song
-- reads carry it for every song.
--
-- Idempotent.

INSERT INTO identity_role_scopes (role_name, scope) VALUES
  ('deejaytools-admin', 'deejaytools.audio-checks.read')
ON CONFLICT (role_name, scope) DO NOTHING;
