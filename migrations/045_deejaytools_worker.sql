-- Migration 045: deejaytools-worker-cog, the first machine caller
--
-- ADR-0020. The worker reaches the jobs handed to it only through this
-- API, as the named machine deejaytools-worker-cog (CD-030): its key proves
-- it (identity.apikey, the key held in configuration, never here), and the
-- deejaytools-worker role carries the one scope its routes require,
-- deejaytools.worker.run. The machine's principal is provisioned when its
-- key first verifies (auth.require_machine_scope), as a person's is at
-- sync.
--
-- worker_leases holds the lease on work that has no row of its own: the
-- deleted-event folder sweep, claimed by the worker under the name
-- 'folder_sweep'. One row per name; a claim takes the row when it is free
-- or its lease has run out, and completing frees it. Times are epoch ms.
--
-- Additive and idempotent: safe to run again.

INSERT INTO identity_roles (name, description) VALUES
  ('deejaytools-worker',
   'Machine only: deejaytools-worker-cog, which claims the work handed to it.')
ON CONFLICT (name) DO NOTHING;

INSERT INTO identity_role_scopes (role_name, scope) VALUES
  ('deejaytools-worker', 'deejaytools.worker.run')
ON CONFLICT (role_name, scope) DO NOTHING;

CREATE TABLE IF NOT EXISTS worker_leases (
  name        TEXT PRIMARY KEY,
  claim_id    TEXT,
  expires_at  BIGINT NOT NULL DEFAULT 0,
  updated_at  BIGINT NOT NULL DEFAULT 0
);
