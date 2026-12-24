-- Migration 047: developer keys, for platforms other people run
--
-- ADR-0021. A platform reaches /v1/platform/... with a developer key that
-- belongs to a deejaytools account. developer_keys keeps each key's SHA-256
-- hash, never the key, apart from the identity_* tables, which hold no key
-- material. The key proves the platform's own machine principal, under the
-- issuer 'deejaytools-developer-key' with the account's id as its subject.
-- Deleting an account deletes its keys.
--
-- Two roles: deejaytools-platform, a platform's, whose one scope reads event
-- information; and deejaytools-developer, a person's, whose one scope lets
-- them manage their account's keys.
--
-- Additive and idempotent: safe to run again.

INSERT INTO identity_roles (name, description) VALUES
  ('deejaytools-platform',
   'Machine only: a platform someone else runs, reading event information with its developer key.'),
  ('deejaytools-developer',
   'A person approved for developer access, who manages their account''s developer keys.')
ON CONFLICT (name) DO NOTHING;

INSERT INTO identity_role_scopes (role_name, scope) VALUES
  ('deejaytools-platform', 'deejaytools.platform.read'),
  ('deejaytools-developer', 'deejaytools.keys.write')
ON CONFLICT (role_name, scope) DO NOTHING;

CREATE TABLE IF NOT EXISTS developer_keys (
  -- The key id, the part of the key that is not secret.
  id            TEXT PRIMARY KEY,
  user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  label         TEXT NOT NULL,
  -- SHA-256 of the whole key, in hex.
  key_hash      TEXT NOT NULL CHECK (key_hash ~ '^[0-9a-f]{64}$'),
  -- Epoch ms; last_used_at to the hour, null until the key is first used.
  created_at    BIGINT NOT NULL,
  last_used_at  BIGINT
);

CREATE INDEX IF NOT EXISTS idx_developer_keys_user
  ON developer_keys (user_id);
