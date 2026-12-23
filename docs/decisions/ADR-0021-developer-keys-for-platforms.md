# ADR-0021: Outside platforms use developer keys, made on a deejaytools account

**Date:** 2026-12-23
**Status:** Accepted
**Repo:** api-deejaytools

---

## Context

People are given permissions in deejaytools through roles, and one machine of
the fleet, deejaytools-worker-cog, through its named key (ADR-0008, ADR-0020).
Nothing says how a platform that someone else runs would be let in.
https://circuit.dance/ is the first example; this record is for any platform.

A platform is not the fleet's machine. Its owner has to be able to make, replace
and remove its key without the owner of deejaytools, who has to be able to stop
it at any time. A key in this service's configuration does not allow that: each
change is an edit by the owner of deejaytools and a redeploy.

The `identity` library holds that key material never reaches the principal
store, so a copy of the database exposes no credential. A key its holder
manages has to be kept somewhere this service can write at run time, which is
the database.

## Decision

A platform reaches deejaytools with a **developer key** that belongs to a
deejaytools user account. It reaches it only through this API.

### Asking for access, and approving it

1. The platform's owner signs in to deejaytools.com and, on their account page,
   asks for developer access: the platform's name, its address, and what it is
   for.
2. The owner of deejaytools gets a Discord message, and approves or declines it
   on an admin page. An approval is once for the account, and for no event in
   particular.
3. Approval does two things, in one transaction:
   - the person's own principal gets the role `deejaytools-developer`, whose one
     scope, `deejaytools.keys.write`, lets them manage their account's keys;
   - the platform gets a **principal of its own**: a machine, under the issuer
     `deejaytools-developer-key`, whose subject is the account's user id and
     whose display name is the platform's. It gets the platform role below.

The two are separate on purpose. A key proves the platform's principal and never
the person's, so it can never do what the person can, managing keys included.

### Keys

- **Made and removed by the account**, on its page, with no action by the owner
  of deejaytools. At most two are live at once, so a key is replaced by making
  the second, moving to it, and removing the first.
- **Shown once**, when it is made. It is `djt_<key id>_<secret>`: the secret is
  32 bytes from the system's secure random source, and the `djt_` prefix lets
  secret scanners know one. It has no dots, so it is never taken for a session
  token.
- **Kept as a SHA-256 hash**, in a table of its own, `developer_keys`, apart from
  the `identity_*` tables: key id, account, a label, the hash, when it was made
  and when it was last used. The hash is of the whole key and is compared in
  constant time. A slow password hash is not needed: the secret is random, so
  there is nothing to guess.
- **Last used** is shown to the account for each key, to the hour, so the one
  being replaced is removed once nothing uses it.
- **They do not expire.** A platform runs unattended, and a key that lapsed
  would stop it at a time nobody chose, perhaps during an event. A key is ended
  by removing it, by withdrawing access, or by deleting the account.
- **For servers only.** This API's CORS origins are its own sites, so a key in
  someone's web page does not work there, and it would be public if it did.

### Withdrawing access

The owner removes developer access on the admin page. In one transaction every
key of the account is deleted, `deejaytools-developer` is taken from the person
and the platform's principal is suspended. The next request with any of its keys
is a 401. The person keeps the rest of their account. Deleting the account does
the same.

### What a key may do: the first role

`deejaytools-platform` has one scope, `deejaytools.platform.read`, for
read-only event information. It is accepted on these routes and no others:

| Route | Gives |
|-------|-------|
| `GET /v1/platform/events` | Each event's id, name, dates, time zone, season year, series and status |
| `GET /v1/platform/events/{id}` | The same, for one event |
| `GET /v1/platform/events/{id}/divisions` | The event's divisions, by group |
| `GET /v1/platform/events/{id}/sessions` | Each floor-trial session's id, name, date, times, status and divisions |

**Nothing about a person is in any of them**: not who made an event, who is
checked in, in the queue or entered, nor how many.

They are routes of their own, not the public ones with a key allowed, because:

- the public reads carry `created_by`, a person's id, and the queue's depth;
- their shape follows what the web app needs, and changes with it. A platform's
  owner cannot be told of each change, so a platform route only ever gains
  fields. Removing or changing one takes a new version of the route.

Most of this is public already, on `GET /v1/events` and the reads beside it. So
what the first role adds is a stable shape, a limit and a name of its own for
each platform, and a way in that a later role can widen. That later role, for
entries or music, is its own decision with its own scopes. It is not a wider
`deejaytools.platform.read`.

### Where a key is accepted

`require_platform_scope(scope)` guards the platform routes. It runs the same
contract as `require_scope`: verify, resolve, authorize and audit, once per
request. A developer key is accepted only there. A session or the worker's key is
never accepted there, and a developer key is a 401 on every other route.

Every call is audited as any other decision is, under the platform's principal.
The key's id is logged with it, never the key.

### Rate limit

**120 requests a minute for each platform**, across both of its keys and every
worker (ADR-0014). Over it is a 429 with `Retry-After`, as elsewhere. Event
information changes a few times a day, so a platform that reads it on a schedule
is far below this, and one that calls on each of its own page views is told to
keep a copy. A request whose key does not verify counts against the client's
address, as a forged session does.

## The exception, and the risk taken

The library's rule stands for the fleet's own machines: their keys stay in
configuration. This service makes an exception for developer keys only. The
verifier is this service's, not the library's, so the library still has no way
to read a key from a database. What it gives back is the library's own
`VerifiedSubject`, and everything after that is the library's.

What that risks:

- **A copy of the database gives the hashes.** A key cannot be worked out from
  one: it would take guessing 32 random bytes.
- **Someone who can write to the database could add a key.** They could already
  give themselves any role.
- **A platform can lose its key.** Whoever has it can read the event information
  above, at that platform's limit, until the account removes it.

## Options not chosen

- **A named key per platform in configuration.** Keeps the rule, but every new
  or replaced key needs the owner of deejaytools and a redeploy.
- **Trusting the platform's own Clerk instance, or a signing key it publishes.**
  Nothing secret is stored here, but each platform has to build token signing,
  and this service has to fetch and trust an outside key set.
- **Clerk's API keys for users.** Clerk would keep the keys, but has no
  documented way to limit who creates them, and each check depends on Clerk.
- **Letting the key act as the person.** One principal fewer, but a leaked key
  would then be able to do everything the person can.
- **No key, only the public routes.** They carry most of the data today, but
  a platform would be one more anonymous address, with nothing to widen, limit
  or stop.

## Consequences

- ADR-0008's list of issuers gains a third kind of credential, on
  `/v1/platform/...` only.
- The platform routes are an outside contract, held by tests of their own.
- ecosystem-standards CD-030 has API services verify machines by named keys in
  configuration. The build brings this service's exception to it as an
  exemption that names this record.
