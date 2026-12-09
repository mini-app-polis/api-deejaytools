-- Migration 030: event purchases
--
-- ADR-0017. An organizer buys an event on Stripe's Checkout page. The purchase
-- holds what they entered until Stripe confirms the payment; only then is
-- there a row in events.
--
-- event_purchases: one purchase of one event, with the event's details as the
--   buyer entered them. amount is the price before any discount, in the
--   currency's smallest unit (cents), as it was when the purchase was started;
--   amount_paid is what was paid, once it is. event_id is the event the
--   payment made, null before that and after the event is deleted: the record
--   of the payment outlives it.
--   status: pending (not paid, or the payment is being confirmed), paid,
--   failed, expired (not paid in time, or replaced by a later purchase),
--   refunded, disputed.
--   A person has at most one pending purchase, so two cannot both be paid.
--
-- Scopes. deejaytools.event-purchases.read and .write: every signed-in person
-- (the dancer role), on their own purchases.
--
-- Additive only. Idempotent: safe on a database where any of it is there.

CREATE TABLE IF NOT EXISTS event_purchases (
  id                        TEXT PRIMARY KEY,
  user_id                   TEXT NOT NULL REFERENCES users(id),
  name                      TEXT NOT NULL,
  start_date                TEXT NOT NULL,
  end_date                  TEXT NOT NULL,
  timezone                  TEXT NOT NULL,
  amount                    BIGINT NOT NULL,
  currency                  TEXT NOT NULL,
  amount_paid               BIGINT,
  status                    TEXT NOT NULL DEFAULT 'pending',
  stripe_price_id           TEXT NOT NULL,
  stripe_session_id         TEXT NOT NULL UNIQUE,
  stripe_payment_intent_id  TEXT UNIQUE,
  checkout_url              TEXT NOT NULL,
  -- Epoch milliseconds, as everywhere in this schema.
  checkout_expires_at       BIGINT NOT NULL,
  event_id                  TEXT UNIQUE REFERENCES events(id) ON DELETE SET NULL,
  created_at                BIGINT NOT NULL,
  updated_at                BIGINT NOT NULL,
  paid_at                   BIGINT,
  CONSTRAINT ck_event_purchases_status CHECK (
    status IN ('pending', 'paid', 'failed', 'expired', 'refunded', 'disputed')
  )
);

CREATE INDEX IF NOT EXISTS idx_event_purchases_user
  ON event_purchases (user_id, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_event_purchases_pending
  ON event_purchases (user_id)
  WHERE status = 'pending';

INSERT INTO identity_role_scopes (role_name, scope) VALUES
  ('deejaytools-dancer', 'deejaytools.event-purchases.read'),
  ('deejaytools-dancer', 'deejaytools.event-purchases.write')
ON CONFLICT (role_name, scope) DO NOTHING;
