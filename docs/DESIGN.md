# Design

The settled decisions are ADR-0007 to ADR-0010 and ADR-0012, in
[decisions/](decisions/). This file records how this repository carries them
out, and the places where it decides something they leave open.

## Shape

Copied from api-kaianolevine-com: FastAPI, SQLAlchemy async with asyncpg,
pydantic-settings, uv, Sentry, `mini_app_polis.logger`, the request-metrics
middleware, Railway (declared in `.railway/railway.ts`), and its raw-SQL
migration runner.
Not its routes, and not its error style: this service answers in the codes
and shapes of [API.md](API.md) (`errors.py`).

## Decisions made here

- **Configuration names.** Settings read `DEEJAYTOOLS_`-prefixed names
  (`.env.example`). The shared Doppler config holds the other Clerk
  tenant's `CLERK_*` values, so the bare names would point this service at
  the wrong issuer.
- **The issuer is per environment.** Each environment has its own Clerk
  instance, so neither the issuer row nor the principal backfill is in
  migration 002 (ADR-0008 put them there). `scripts/backfill_principals.py`
  writes both from settings on every deploy, and `POST /v1/auth/sync` writes
  the issuer row if it is missing (the conformance suite rebuilds the schema
  under a running service).
- **Admin is a grant, never a column.** `deejaytools-admin` on the
  person's principal is the only source of `role`; `users` has no role
  column. Sync and the backfill grant only `deejaytools-dancer`, so admin
  is given and taken only through `PATCH /v1/admin/users/{id}/role`.
- **`/internal/tick` fails closed** with `403 FORBIDDEN` "Admin access
  required" when `TICK_SECRET` is unset, the same answer as a wrong secret
  (ADR-0008 leaves the status open).
- **Bootstrap needs an exclude list.** The runner has no default
  `BOOTSTRAP_EXCLUDE` (ADR-0009) and refuses a bootstrap without one when
  there is more than one migration, which would otherwise mark the identity
  store applied without creating it.
- **Wire details.** `meta.version` is `"v1"`; errors carry `code` and
  `message`, and `details` only where a route documents it
  (`ENTITY_SLOT_TAKEN` names the submission holding the slot); validation failures are `400 VALIDATION_ERROR`; a wrong
  method is `404 NOT_FOUND`; `/v1/auth/sync` validates its body
  before its token; a missing scope answers `403 FORBIDDEN` "Admin access
  required" while the audit row records the real scope.
- **`/v1/auth/me`** answers `401 USER_NOT_SYNCED` when there is no `users`
  row. A `users` row with no principal yet answers with
  `role: "user"`.

- **Request validation follows zod, not pydantic's defaults**
  (`validation.py`, `zod_types.py`, `zod_coerce.py`): no type coercion,
  optional fields refuse `null` unless zod said `.nullable()`, email
  addresses use zod's own pattern (pydantic's refuses reserved domains such
  as `.test`), and Infinity is not a number. Where Python and JavaScript
  disagree on a primitive, the JavaScript behaviour is reproduced: `trim()`
  and `\s` use JavaScript's whitespace set (`js_trim`), patterns are matched
  whole with ASCII digits, `Number()` coerces query values, `localeCompare`
  orders labels (`domain.locale_key`, checked against Node 22), and event
  timezones are what `Intl` accepts: IANA names case-insensitively and
  `+HH:MM` offsets, stored as sent.
- **Bodies are parsed by a dependency** (`zod_types.zod_body`), declared
  after the auth dependency, so a missing token wins over a bad body; a body
  without a JSON content type is `{}`, and malformed JSON answers
  `400 MALFORMED_JSON` (an `ApiError`, so not reported to Sentry or Discord).
  `document_zod_bodies` puts those bodies back into the OpenAPI schema.
- **Durable song builds** (`services/song_builds/`, migration 003). The
  uploaded bytes wait in `song_uploads` until the Drive build finishes, so a
  restart or a failure resumes the build instead of losing it. A build holds
  a lease it renews every minute and identifies itself with a `claim_id`; a
  build that stops renewing is taken over, and its later writes match
  nothing. deejaytools-worker-cog runs each build, woken by the upload and
  by the tick when one is due (ADR-0020). A song already submitted or checked in is
  retried rather than lost; one nothing references still vanishes when its
  build fails ([DRIVE.md](DRIVE.md#background-build)).
- **Drive clients are per thread** (`services/drive.py`): Drive calls run in
  worker threads, and googleapiclient's transport is not thread-safe.
- **Deletes take Drive file ids from the rows they delete**
  (`DELETE … RETURNING`, `UPDATE … RETURNING`), so a copy or build finishing
  concurrently is never left behind in Drive.
- **Request limits** (`middleware.py`): 11 MiB bodies, 300 requests a minute
  per signed-in user or anonymous client address on `/v1/*` (5 a minute on `POST /v1/feedback`; 120 per platform on `/v1/platform/*`; anonymous public cached reads not counted), counted in Postgres so they hold across workers (ADR-0014), a 30 s deadline (300 s for uploads). The
  deadline does not cancel the handler: it runs on and its writes land, only
  its response is discarded.
- **Discord notifications** (`services/notifications.py`): request faults
  on common-python-utils' `activity`, as api-kaianolevine-com has them, and
  a change feed of this service's own — one message per person, in words —
  kept in `activity_feed` (migration 016) in each change's own transaction
  and posted by the scheduler once the person has been quiet for a minute,
  so the grouping holds across workers (`services/change_feed.py`,
  `services/activity_feed.py`). "Song added" is kept on the commit of a
  successful Drive build. The build can run long after the upload (a
  retry, a restart), so whoever uploaded a song for someone else is staged
  with the bytes (`song_uploads.uploaded_by_user_id`, migration 004)
  rather than kept in memory. What posts where: docs/OPERATIONS.md.
- **Who a song belongs to reads leader first** (`domain.entity_name_pair`),
  never simply owner first. A managed partnership is its leader and follower, a team or other
  placeholder partner is its own name alone, and a real partner is ordered
  leader then follower by `partner_role`. ProAm reads amateur then pro, so
  ProAm FollowerAm swaps the pair. One rule names the event's entered
  entities, submission and run labels, the processed filename, and the
  queue, check-in and run entity labels.
- **No prepared-statement caching** (`database.py`): the service survives
  its schema being rebuilt underneath it, which
  [CONFORMANCE.md](CONFORMANCE.md) requires of a target, for one extra round
  trip per query.

## Testing

Tests build a real Postgres database from `migrations/` with the runner, so
the baseline is exercised on every run. `scripts/check_baseline.sh` checks
the baseline against drizzle's result in CI. The conformance suite in
`conformance/` (with ADR-0010's three harness changes) runs in CI against
this service over HTTP; its tick test sends `x-tick-secret`, since
`/internal/tick` fails closed. How to run it: [CONFORMANCE.md](CONFORMANCE.md).
