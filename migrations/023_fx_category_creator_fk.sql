-- Migration 023: an FX category's creator is a user
--
-- ADR-0015. fx_categories.created_by has always held the users.id of the
-- admin who made the category; it is now declared as a foreign key to
-- users(id), as fx_songs.uploaded_by_user_id and event_fx_songs'
-- added_by_user_id are. NO ACTION on delete, as theirs.
--
-- Idempotent: safe on a database where the constraint is there.

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'fx_categories_created_by_fkey'
  ) THEN
    ALTER TABLE fx_categories
      ADD CONSTRAINT fx_categories_created_by_fkey
      FOREIGN KEY (created_by) REFERENCES users(id);
  END IF;
END
$$;
