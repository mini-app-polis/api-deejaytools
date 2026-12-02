-- Migration 024: FX sub-categories, and categories for one event
--
-- ADR-0015. A category may have sub-categories, one level deep (Walk-on →
-- Competitor, Judge); a song is in a category or in one of its
-- sub-categories (fx_songs.category_id names either). And an event's managers
-- may keep categories of the event's own (with their sub-categories), for the
-- songs uploaded for that event only; the pool never sees them.
--
-- fx_categories.parent_id: the category a sub-category is under; NULL for a
--   top-level category. A sub-category has none of its own.
-- fx_categories.event_id: the one event a category belongs to; NULL for the
--   shared categories. A sub-category has its parent's.
-- Names are unique ignoring case among siblings: per event (or shared) and
-- parent, replacing the one name index for all.
--
-- Additive only. Idempotent: safe on a database where any of it is there.

ALTER TABLE fx_categories
  ADD COLUMN IF NOT EXISTS parent_id TEXT REFERENCES fx_categories(id) ON DELETE CASCADE;
ALTER TABLE fx_categories
  ADD COLUMN IF NOT EXISTS event_id TEXT REFERENCES events(id) ON DELETE CASCADE;

DROP INDEX IF EXISTS uq_fx_categories_name;
CREATE UNIQUE INDEX IF NOT EXISTS uq_fx_categories_sibling_name
  ON fx_categories (coalesce(event_id, ''), coalesce(parent_id, ''), lower(name));

CREATE INDEX IF NOT EXISTS idx_fx_categories_parent
  ON fx_categories (parent_id)
  WHERE parent_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_fx_categories_event
  ON fx_categories (event_id)
  WHERE event_id IS NOT NULL;
