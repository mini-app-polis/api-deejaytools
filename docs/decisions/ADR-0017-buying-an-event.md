# ADR-0017: Buying an event: paid through Stripe, run by its event manager

**Date:** 2026-12-08
**Status:** Accepted
**Repo:** api-deejaytools

---

## Context

An event gets onto deejaytools when an admin creates it (`POST /v1/events`)
and makes someone its event manager (ADR-0012). An organizer who wants to use
deejaytools has to ask. They should be able to sign in, pay, and have their
event, with no admin involved.

There are no payments in the service today. Taking them means deciding who
holds the card details, what makes a payment count, and what the person who
paid may then do.

## Decision

Buying an event automates what an admin does by hand: create the event, and
make the person its event manager. The result is the same event and the same
role.

### What is bought

- One payment, once, for one event: one edition, on its dates. Next year's is
  another purchase. There is one price.
- The organizer enters what an event needs: name, first and last day, and
  timezone, checked by the same rules as `POST /v1/events`.
- Admins keep creating events as they do now, free.

### The buyer is the event's event manager

There is no buyer role. The person who paid is an event manager like any
other, with everything ADR-0012 and ADR-0015 give the role: the shared FX
pool, adding staff by exact email, and changing and deleting the event
included. No route asks whether an event was bought.

So the role no longer means an admin chose the person. Anyone who pays holds
it, on their event.

### An event stays near its dates

An event manager can move an event's first and last day at most 30 days,
either way, from its initial ones. Otherwise one payment could be moved to
next year's event, and the year after's.

- It holds for every event and every event manager, bought or not.
- It is measured from the dates the event was created with, not its current
  ones, so small moves do not add up.
- An admin can move an event anywhere, and the dates they set become the
  initial ones. Past 30 days, a manager asks an admin.
- The name can be changed freely.

### Stripe takes the payment

- Payment is on Stripe's hosted Checkout page. No card details reach
  deejaytools: it keeps Stripe's ids, the amount and the currency.
- The price is a Stripe price, named in settings. It never comes from the
  request. Discount codes are Stripe promotion codes, entered on Stripe's
  page.
- Settings: `DEEJAYTOOLS_STRIPE_SECRET_KEY`,
  `DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET` and
  `DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID`. Without all three, buying is
  unavailable: the API says so, and everything else works. Without only the
  price, payments already made are still finished. Development uses
  Stripe's test mode and production its live mode.

### A purchase, then an event

1. Starting a purchase stores it, with the event details, as `pending`, and
   answers with the address of a Checkout session that carries the purchase's
   id. There is no row in `events`, so nothing is public and nothing needs
   hiding. Starting again while one is unpaid replaces it, and its session is
   expired, so the two cannot both be paid.
2. Stripe tells the API the result, at `POST /v1/webhooks/stripe`. **The
   webhook creates the event, never the page the buyer comes back to**: that
   page can be opened without paying, or never be reached after paying. It
   only asks the API how the purchase stands.
3. A confirmed payment creates the event, grants the buyer event manager
   through the same code as any staff grant (Drive share included) and marks
   the purchase `paid`, in one transaction. The event is live at once.
4. The owner gets a Discord message, and the buyer an email with a link to
   the event. Neither can undo or hold up the event.

What makes it safe:

- The webhook is public, and accepts only a request with a valid
  `Stripe-Signature` over its raw body. It is not rate limited by address.
- The payment counts when Stripe says the session is paid (or needs no
  payment, after a full discount) and its currency and price before discounts
  are the ones the purchase was started with.
- A delivery only says which payment to look at. How it stands is then read
  from Stripe, so one that is repeated, late or out of order does no harm, and
  the scheduled check below does the same work.
- Stripe may deliver an event more than once, or out of order. The purchase
  row is locked while it is handled and makes at most one event.
- A scheduled check asks Stripe about purchases still `pending` after a
  while, and finishes any that were paid but whose webhook never arrived.

The webhook endpoint subscribes to:

| Stripe event | What it does |
|--------------|--------------|
| `checkout.session.completed` | Creates the event if paid; otherwise the purchase waits |
| `checkout.session.async_payment_succeeded` | Creates the event |
| `checkout.session.async_payment_failed` | Purchase `failed` |
| `checkout.session.expired` | Purchase `expired` |
| `charge.refunded` | Purchase `refunded` when refunded in full; alerts the owner |
| `charge.dispute.created` | Purchase `disputed`; alerts the owner |
| `charge.dispute.closed` | Purchase back to `paid` if won, `refunded` if lost; alerts the owner |

### Refunds and disputes

- Refunds are made by hand in Stripe. The API records them and tells the
  owner. It does not touch the event: by then dancers may have entered it, so
  whether it goes is an admin's decision.
- A dispute is handled the same way.
- Deleting an event refunds nothing. The purchase is kept, without its event.

### Who may call what

- The price and whether buying is available: public.
- Starting a purchase, and reading one's own: any signed-in person, through
  new dancer scopes `deejaytools.event-purchases.write` and
  `deejaytools.event-purchases.read`. A person sees only their own.
- `POST /v1/events` stays admin-only. A purchase is the one other way an
  event is created. The buyer can then add other event managers, up to 3 on the
  event, but not remove one: that is an admin's (ADR-0012).

## Consequences

- An organizer gets an event in minutes, at any hour, and nobody has to
  approve it. Nobody checks it first either: an event's name is public as
  soon as it is paid for.
- For the price of an event, anyone can read the shared FX pool, copy its
  songs into their event's Drive folder, and add to it. They keep reading it
  afterwards, as all staff do (ADR-0015). Limiting that later would be a
  change to the role, for every event manager.
- The same holds for looking up an account by its exact email, which still
  returns one account or none, with the email masked.
- Stripe being down stops purchases and nothing else.
- Steps that still need an admin, such as an event's own divisions, now stand
  in a paying organizer's way, and are worth closing for every event.
