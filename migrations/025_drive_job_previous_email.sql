-- Migration 025: Drive job that moves a person's shares to their new email
--
-- Drive access is shared with an address, not an account. When a person
-- changes the email on their Clerk account, POST /v1/auth/sync stores the
-- new one in users.email and queues a move_user_shares job, which shares
-- their event folders and song files with the new address and removes the
-- old address's reader access. The old address is only known when the job
-- is queued: previous_email holds it until the job succeeds, which clears it.
--
-- Additive: one nullable column on drive_jobs. NULL on every other row.
--
-- Idempotent: safe on a database where the column is already there.

ALTER TABLE drive_jobs ADD COLUMN IF NOT EXISTS previous_email TEXT;
