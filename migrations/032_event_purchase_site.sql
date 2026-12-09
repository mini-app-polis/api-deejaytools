-- Migration 032: the site an event purchase was started on
--
-- ADR-0017. One API serves several addresses of the web app. The buyer comes
-- back to the one they started on, and the links sent to them go there too.
--
-- event_purchases.site: that address, such as https://deejaytools.com, with no
--   trailing slash. Null when the purchase predates this column.
--
-- Additive only. Idempotent.

ALTER TABLE event_purchases ADD COLUMN IF NOT EXISTS site TEXT;
