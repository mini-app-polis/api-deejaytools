-- Migration 048: developer access, asked for and decided
--
-- ADR-0021. One row per account that has asked for developer access, with
-- what it said of its platform and where that stands. Approval, in the app,
-- gives the person deejaytools-developer and the platform a principal of its
-- own; withdrawal takes both back and deletes the account's keys.
--
-- Deleting an account does what withdrawal does. Its rows here and in
-- developer_keys cascade; the identity store has no foreign key to users, so
-- the trigger suspends the platform and takes the person's role in the same
-- transaction, however the account is deleted.
--
-- Additive and idempotent: safe to run again.

CREATE TABLE IF NOT EXISTS developer_access (
  user_id        TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  platform_name  TEXT NOT NULL,
  platform_url   TEXT NOT NULL,
  purpose        TEXT NOT NULL,
  status         TEXT NOT NULL
                   CHECK (status IN ('requested', 'approved', 'declined', 'withdrawn')),
  -- Epoch ms. decided_at and decided_by (the admin's users.id) are the last
  -- decision's, null while a request waits for one.
  requested_at   BIGINT NOT NULL,
  decided_at     BIGINT,
  decided_by     TEXT
);

CREATE OR REPLACE FUNCTION end_developer_access() RETURNS trigger AS $$
BEGIN
  UPDATE identity_principals SET status = 'suspended'
   WHERE issuer = 'deejaytools-developer-key' AND subject = OLD.id;
  DELETE FROM identity_principal_roles pr USING identity_principals p
   WHERE pr.principal_id = p.id AND p.subject = OLD.id
     AND pr.role_name = 'deejaytools-developer';
  RETURN OLD;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_users_end_developer_access ON users;
CREATE TRIGGER trg_users_end_developer_access
  BEFORE DELETE ON users
  FOR EACH ROW EXECUTE FUNCTION end_developer_access();
