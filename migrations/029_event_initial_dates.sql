-- Migration 029: the dates an event was first set to
--
-- ADR-0017. An event manager may move an event's dates by a limited number of
-- days from its initial ones; an admin may move it anywhere, and the dates an
-- admin sets become the initial ones.
--
-- events.initial_start_date, events.initial_end_date: YYYY-MM-DD, like
--   start_date and end_date. An event that is already there starts from the
--   dates it has. Null (a row written without them): the dates it has when an
--   event manager first moves it.
--
-- Additive only. Idempotent: safe on a database where it is already there.

ALTER TABLE events ADD COLUMN IF NOT EXISTS initial_start_date TEXT;
ALTER TABLE events ADD COLUMN IF NOT EXISTS initial_end_date TEXT;

UPDATE events
   SET initial_start_date = start_date, initial_end_date = end_date
 WHERE initial_start_date IS NULL OR initial_end_date IS NULL;
