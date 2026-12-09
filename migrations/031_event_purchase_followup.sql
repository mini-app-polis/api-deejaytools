-- Migration 031: finishing an event purchase
--
-- ADR-0017. What the scheduler needs to finish a purchase without its webhook,
-- and to email the buyer.
--
-- event_purchases.next_check_at: when the scheduler next asks Stripe about a
--   purchase that is still pending.
-- event_purchases.email_next_at: when the email saying the event is ready is
--   next tried. Null when there is nothing to send: not paid, sent, or given
--   up on.
-- event_purchases.email_attempts, emailed_at: how often it failed, and when it
--   was sent.
--
-- Times are epoch milliseconds. Additive only. Idempotent.

ALTER TABLE event_purchases
  ADD COLUMN IF NOT EXISTS next_check_at BIGINT NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS email_next_at BIGINT,
  ADD COLUMN IF NOT EXISTS email_attempts INTEGER NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS emailed_at BIGINT;
