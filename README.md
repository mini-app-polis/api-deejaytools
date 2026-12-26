# api-deejaytools

The FastAPI service behind [deejaytools.com](https://deejaytools.com): events,
floor-trial sessions and their queues, check-ins, songs and their Google Drive
files.

The decisions behind it are in [docs/decisions/](docs/decisions/):
ADR-0007 (the service), ADR-0008 (authorization), ADR-0009 (migrations),
ADR-0010 (wire contract and testing), ADR-0012 (per-event staff roles), ADR-0016 (DJ song lists), ADR-0017 (buying an event), ADR-0018 (an event's divisions), ADR-0019 (audio checks) and ADR-0021 (developer keys for platforms).
The behavior spec is ADR-0006 and [docs/API.md](docs/API.md),
[docs/SCHEMA.md](docs/SCHEMA.md), [docs/DRIVE.md](docs/DRIVE.md) and
[docs/AUDIO-TAGGING.md](docs/AUDIO-TAGGING.md), with the audio checks in
[docs/AUDIO-CHECKS.md](docs/AUDIO-CHECKS.md). See
[docs/DESIGN.md](docs/DESIGN.md) for how this repo is laid out against them.

## Inputs and outputs

- **In:** HTTPS requests from the deejaytools.com web app, authenticated with
  Clerk session JWTs from this environment's Clerk instance.
- **Out:** JSON in the envelope
  `{ data, meta: { version, count, total } }` / `{ error: { code, message } }` — and rows
  in the shared deejaytools Postgres database.

## Endpoints

Every route of [docs/API.md](docs/API.md), at the same path, with the
scope ADR-0008 maps it to (`require_scope(...)` or
`require_event_scope(...)` in `src/api_deejaytools/auth.py`). "public" routes
need no token. "On the event" means the scope is decided for the event the
request names: a global role carrying it allows on every event, an explicit
grant from a per-event staff role (ADR-0012) on that event only.

| Route | Auth |
|-------|------|
| `GET /` | public — redirects to `/docs` (Swagger UI); the OpenAPI schema is at `/openapi.json` |
| `GET /health` | public — always `200 {"status":"ok"}`, liveness only |
| `GET /version` | public — package version and the commit the image was built from, for the pipeline's verify stage, deejaytools.com's live contract suite and the web app's `useApiVersion` hook |
| `GET /internal/tick` | `x-tick-secret` header matching `TICK_SECRET` (or `TICK_SECRET_PREVIOUS` while a rotation overlaps); `403` when `TICK_SECRET` is unset |
| `POST /v1/worker/...` | `deejaytools.worker.run`, held only by the machine `deejaytools-worker-cog`, proven by its named key (`DEEJAYTOOLS_WORKER_COG_API_KEY`); `401` when the key is unset. See [docs/API.md](docs/API.md), "Worker routes" |
| `GET /v1/platform/events`, `GET /v1/platform/events/{id}`, `GET /v1/platform/events/{id}/divisions`, `GET /v1/platform/events/{id}/sessions` | `deejaytools.platform.read`, held only by a platform's own principal, proven by its developer key (ADR-0021); a session is a `401`. See [docs/API.md](docs/API.md), "Platform routes" |
| `GET`/`POST /v1/developer-access` | `deejaytools.profile.write`, the caller's own (ADR-0021) |
| `GET`/`POST /v1/developer-access/keys`, `DELETE /v1/developer-access/keys/{id}` | `deejaytools.keys.write`, held by an approved developer; the caller's own keys |
| `GET /v1/admin/developer-access` | `deejaytools.users.read` |
| `POST /v1/admin/developer-access/{user_id}/approve`, `.../decline`, `.../withdraw` | `deejaytools.users.write` |
| `POST /v1/auth/sync` | authenticated-only — upserts the `users` row and provisions the principal |
| `GET /v1/auth/me` | authenticated-only — the caller's record, `role` derived from their grants |
| `PATCH /v1/auth/me` | `deejaytools.profile.write` |
| `GET /v1/events`, `GET /v1/events/{id}` | public |
| `GET /v1/events/{id}/divisions` | public |
| `PUT /v1/events/{id}/divisions` | `deejaytools.events.write` on the event |
| `GET /v1/event-purchases/offer` | public |
| `POST /v1/event-purchases` | `deejaytools.event-purchases.write` |
| `GET /v1/event-purchases`, `GET /v1/event-purchases/{id}` | `deejaytools.event-purchases.read`, the caller's own |
| `GET /v1/events/{id}/entities` | `deejaytools.entities.read` |
| `POST /v1/events` | `deejaytools.events.write` |
| `PATCH`/`DELETE /v1/events/{id}` | `deejaytools.events.write` on the event |
| `GET /v1/events/{id}/staff` | `deejaytools.staff.read` on the event |
| `PUT`/`DELETE /v1/events/{id}/staff/{user_id}/{role}` | `deejaytools.staff.write` on the event |
| `GET /v1/events/{id}/drive-folder`, `GET /v1/events/{id}/drive-folder/divisions`, `GET /v1/events/{id}/drive-folder/fx` | `deejaytools.drive-folder.read` on the event: the staff the folder is shared with, and admins |
| `GET /v1/events/{id}/people/by-email` | `deejaytools.staff.write` on the event |
| `GET /v1/events/{id}/song-submissions`, `GET /v1/events/{id}/registrations`, `GET /v1/events/{id}/people` | `deejaytools.entries.read` on the event |
| `PUT`/`POST /v1/events/{id}/registrations`, `POST /v1/events/{id}/registrations/preview`, `POST /v1/events/{id}/registrations/append`, `PATCH`/`DELETE /v1/events/{id}/registrations/{entry_id}` | `deejaytools.registrations.write` on the event |
| `GET /v1/events/{id}/people/{user_id}/partners` | `deejaytools.delegation.act` on the event |
| `GET /v1/events/{id}/fx` | `deejaytools.fx.read` on the event |
| `GET /v1/events/{id}/fx/categories` | `deejaytools.fx.read` on the event |
| `POST /v1/events/{id}/fx`, `POST /v1/events/{id}/fx/upload/chunk`, `DELETE /v1/events/{id}/fx/{event_fx_id}`, `POST /v1/events/{id}/fx/categories`, `PATCH`/`DELETE /v1/events/{id}/fx/categories/{category_id}` | `deejaytools.fx.write` on the event |
| `POST /v1/events/{id}/dj-songs/parse`, `GET /v1/events/{id}/dj-songs/mine`, `GET /v1/events/{id}/dj-songs/round-shared`, `GET /v1/events/{id}/dj-songs/check`, `POST /v1/events/{id}/dj-songs/import/preview`, `PUT /v1/events/{id}/dj-songs/import`, `POST /v1/events/{id}/dj-songs`, `PATCH`/`DELETE /v1/events/{id}/dj-songs/{entry_id}` | `deejaytools.dj-songs.write` on the event (ADR-0016): its DJs and event managers, and admins; changing or removing a song also needs its owner |
| `GET /v1/events/{id}/dj-songs` | `deejaytools.dj-songs.read` on the event: its event managers, and admins |
| `GET /v1/fx/categories`, `GET /v1/fx/songs` | `deejaytools.fx.read` on any event (ADR-0015): every event's staff, and admins |
| `POST /v1/fx/songs/upload/chunk`, `PATCH`/`DELETE /v1/fx/songs/{id}` | `deejaytools.fx.write` on any event: every event's managers, and admins; changing or removing a song also needs its uploader or an admin |
| `POST /v1/fx/categories`, `PATCH`/`DELETE /v1/fx/categories/{id}` | `deejaytools.fx-categories.write` |
| `GET /v1/sessions`, `GET /v1/sessions/{id}` | public; a valid synced caller also gets their check-in fields |
| `POST /v1/sessions`, `PATCH`/`DELETE /v1/sessions/{id}`, `PUT /v1/sessions/{id}/divisions`, `PATCH /v1/sessions/{id}/status` | `deejaytools.sessions.write` on the session's event |
| `GET /v1/partners`, `GET /v1/partners/leading-pairs`, `GET /v1/partners/{id}`, `GET /v1/partners/{id}/associations` | `deejaytools.partners.read` |
| `POST /v1/partners`, `PATCH`/`DELETE /v1/partners/{id}`, `POST /v1/pairs/find-or-create` | `deejaytools.partners.write` |
| `GET /v1/teams` | `deejaytools.teams.read` |
| `POST /v1/teams`, `PATCH`/`DELETE /v1/teams/{id}` | `deejaytools.teams.write` |
| `GET /v1/managed-partnerships` | `deejaytools.partnerships.read` |
| `POST /v1/managed-partnerships`, `PATCH`/`DELETE /v1/managed-partnerships/{id}` | `deejaytools.partnerships.write` |
| `GET /v1/event-song-submissions` | `deejaytools.submissions.read` |
| `POST /v1/event-song-submissions`, `DELETE /v1/event-song-submissions/{id}` | `deejaytools.submissions.write` |
| `GET /v1/songs`, `GET /v1/songs/{id}` | `deejaytools.songs.read` |
| `POST /v1/songs`, `PATCH`/`DELETE /v1/songs/{id}` | `deejaytools.songs.write` |
| `POST /v1/audio-checks` | `deejaytools.songs.write`: any signed-in user checks a file without saving it (ADR-0019) |
| `POST /v1/songs/upload/chunk` | `deejaytools.songs.write`; acting for another user (`on_behalf_of_user_id`) also needs `deejaytools.delegation.act` (an event's Routines staff or event manager only for people connected to that event) |
| `POST /v1/checkins` | `deejaytools.checkins.write`; on behalf of another user also `deejaytools.delegation.act` (an event's Routines staff or event manager only for people connected to that event) |
| `DELETE /v1/checkins/{id}` | `deejaytools.checkins.write`; withdraws the caller's own check-in only |
| `GET /v1/checkins/mine` | `deejaytools.checkins.read` |
| `GET /v1/queue/{session_id}/active`, `GET /v1/queue/{session_id}/waiting` | public; `notes` always null |
| `GET /v1/queue/{session_id}/active/staff`, `GET /v1/queue/{session_id}/priority`, `GET /v1/queue/{session_id}/non-priority` | `deejaytools.queue.read` on the session's event |
| `POST /v1/queue/promote`, `/complete`, `/incomplete`, `/move-down`, `/withdraw` | `deejaytools.queue.manage` on the entry's event |
| `GET /v1/runs` | `deejaytools.runs.read` (on the event named by `event_id`, when given) |
| `POST /v1/feedback` | public |
| `POST /v1/webhooks/stripe` | Stripe's signature over the body; `400` without it, or when the Stripe keys are unset |
| `GET /v1/divisions` | public |
| `GET /v1/admin/users`, `GET /v1/admin/users/{id}/partners`, `GET /v1/admin/users/{id}/event-song-submissions` | `deejaytools.users.read` |
| `PATCH /v1/admin/users/{id}/role` | `deejaytools.users.write` |
| `GET /v1/admin/songs` | `deejaytools.library.read`; each song's `audio_check` also needs `deejaytools.audio-checks.read` (admins, ADR-0019) |
| `GET /v1/admin/event-song-submissions` | `deejaytools.entries.read` |
| `PATCH /v1/admin/event-song-submissions/{id}` | `deejaytools.entries.write` — moves an entry to another division of its event |
| `GET /v1/admin/events/{id}/registrations` | `deejaytools.registrations.read` |
| `PUT /v1/admin/events/{id}/registrations`, `POST /v1/admin/events/{id}/registrations/preview`, `PATCH /v1/admin/event-registrations/{id}` | `deejaytools.registrations.write` |
| `GET /v1/admin/drive-jobs`, `GET /v1/admin/drive-jobs/summary` | `deejaytools.drivejobs.read` |
| `POST /v1/admin/drive-jobs/{id}/retry`, `POST /v1/admin/drive-jobs/backfill-renames` | `deejaytools.drivejobs.write` |
| `POST /v1/admin/checkins`, `DELETE /v1/admin/checkins/test` | `deejaytools.testdata.write` |
| `GET /v1/admin/checkins/test` | `deejaytools.testdata.read` |

Requests are limited by `src/api_deejaytools/middleware.py`: 11 MiB bodies, 300 requests a minute
per signed-in user or anonymous client address on `/v1/*`, 30 per platform on `/v1/platform/*` (docs/OPERATIONS.md, "Rate limit"), and a 30 s deadline (300 s for uploads).

The full contract is checked by the conformance suite
([docs/CONFORMANCE.md](docs/CONFORMANCE.md)). Background work (session
statuses, queue fill, feedback email, the change feed, event purchases) runs
on the in-process scheduler every `TICK_INTERVAL_MS`, or once per
`GET /internal/tick`. Song builds, Drive jobs, song lengths, audio checks,
waveforms and the folder sweep run in deejaytools-worker-cog, which the
scheduler wakes (docs/OPERATIONS.md, "deejaytools-worker-cog").

## Running locally

Prerequisites: Python 3.14, [uv](https://docs.astral.sh/uv/), Postgres 16,
and the [Doppler CLI](https://docs.doppler.com/docs/install-cli). Secrets come
from this repo's own Doppler `dev` config — nothing reads a `.env` file, and local
runs never use `prd`. `DEEJAYTOOLS_DATABASE_URL` is not in Doppler: set it in
the shell for your local database. `doppler run` passes it through because
Doppler holds no value for that name (if it did, Doppler's would win). The
same goes for `DISABLE_SCHEDULER=1`, which keeps the scheduler off locally.

```bash
brew install gnupg dopplerhq/cli/doppler && doppler login   # once per machine
doppler setup                   # once per clone: reads doppler.yaml
uv sync --all-extras
uv run pre-commit install
uv run check-doppler-keys       # every required .env.example name is in dev
export DEEJAYTOOLS_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/deejaytools

# Schema: apply migrations/ to an empty database, then provision principals
doppler run -- uv run python scripts/apply_migrations.py
doppler run -- uv run python scripts/backfill_principals.py

DISABLE_SCHEDULER=1 doppler run -- uv run uvicorn src.api_deejaytools.main:app --reload --port 3001
```

Tests run against a real local Postgres database whose name ends in `_test`
(the fixtures drop its `public` schema):

```bash
createdb deejaytools_test
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/deejaytools_test \
  uv run pytest --cov=src
uv run pre-commit run --all-files
uv run ruff check src tests scripts && uv run ruff format src tests scripts
uv run mypy src/
PGURL=postgres://postgres:postgres@localhost:5432 bash scripts/check_baseline.sh
```

Who may call each scope-guarded route is pinned in
[docs/permissions.json](docs/permissions.json):
`tests/integration/test_permission_matrix.py` calls every such route as
someone with no roles, a dancer, an event's coordinator, DJ and event
manager, staff of another event, an admin, and a platform, and fails when what happens
differs from the table or from the identity store. After a deliberate
permission change, regenerate the table and commit it with the change:

```bash
UPDATE_PERMISSIONS=1 TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/deejaytools_test \
  uv run pytest tests/integration/test_permission_matrix.py
```

## Database and migrations

[docs/SCHEMA.md](docs/SCHEMA.md) describes the schema these files build.

- `migrations/001_baseline.sql` is the schema drizzle's `0000`–`0015` build,
  generated by `REGENERATE=1 scripts/check_baseline.sh`, never by hand.
  `conformance/drizzle/` is a frozen copy of those drizzle migrations; CI
  rebuilds both and fails on any difference.
- `migrations/002_identity_store.sql` adds the identity tables, roles and
  scopes. It changes no existing table.
- `migrations/003_song_uploads.sql` adds `song_uploads`, where an uploaded
  song waits until its Drive build finishes.
- `migrations/004_song_upload_uploader.sql` adds a nullable
  `song_uploads.uploaded_by_user_id`, so the "song added" notification can
  name both people when a song was uploaded on someone's behalf.
- `migrations/005_drop_users_role.sql` drops `users.role` and its
  `user_role` enum. Admin access is the `deejaytools-admin` grant in the
  identity store only.
- `migrations/006_identity_audit_key_slot.sql` adds a nullable
  `identity_audit_events.key_slot`, where miniapppolis-identity records
  whether a machine's current or previous key proved it.
- `migrations/007_event_staff_grants.sql` adds `event_staff_grants` and the
  three per-event staff roles with their scopes (ADR-0012).
- `migrations/008_drive_job_event_folder_access.sql` adds nullable
  `drive_jobs.event_id` and `drive_jobs.user_id`, for the jobs that share and
  unshare an event's Drive folder with its staff.
- `migrations/009_event_registrations.sql` adds `event_registrations`, an
  event's imported registration list, and the admin's two registration
  scopes.
- `migrations/010_registration_scratch.sql` adds
  `event_registrations.scratched` and
  `event_song_submissions.hidden_by_registration_id`, so a scratched entry's
  songs stay submitted but leave the event's public entry list.
- `migrations/011_staff_registrations_write.sql` gives the coordinator, DJ
  and event-manager roles `deejaytools.registrations.write`, and grants it on
  their events to people already on an event's staff.
- `migrations/012_admin_entries_write.sql` gives the admin role
  `deejaytools.entries.write`, which moving an event entry to another
  division takes.
- `migrations/014_dj_no_session_or_registration_writes.sql` takes
  `deejaytools.sessions.write` and `deejaytools.registrations.write` from the
  DJ role, and from DJs already on an event's staff unless another role they
  hold on that event still carries it.
- `migrations/015_song_duration.sql` adds `songs.duration_ms` and
  `songs.duration_checked_at`: each song's length, read from the upload when
  it is built, or by deejaytools-worker-cog from its Drive file.
- `migrations/016_activity_feed.sql` adds `activity_feed`: the Discord change
  feed's outbox, one row per change, written in the change's own
  transaction and posted by the scheduler, one message per person.
- `migrations/018_registration_reminder_dismissals.sql` adds
  `registration_reminder_dismissals`: a dancer's "Not me" on a registration
  entry their My Content reminders named, so it is left out for them.
- `migrations/047_developer_keys.sql` adds `developer_keys`, the hashes of
  the keys platforms present, and the roles `deejaytools-platform` and
  `deejaytools-developer` with their scopes (ADR-0021).
- `migrations/048_developer_access.sql` adds `developer_access`, who asked for
  developer access and what was decided, and a trigger on `users` that ends a
  deleted account's access with it (ADR-0021).
- `scripts/apply_migrations.py` applies pending files on every deploy,
  tracked in `schema_migrations`, before the app starts.
- `scripts/backfill_principals.py` runs next, on every deploy: it writes this
  environment's issuer row, makes every `users` row a principal, and grants
  each `deejaytools-dancer`. It never grants `deejaytools-admin`. Idempotent.
- Both scripts wait up to 60 seconds for a database that is still waking
  from sleep or restarting, and fail at once on any other connect error
  (docs/OPERATIONS.md, "Sleeping when idle").

**First deploy against an existing database** (once per environment): set
`BOOTSTRAP_MIGRATIONS=true` and `BOOTSTRAP_EXCLUDE` to every migration after
the baseline (today:
`002_identity_store.sql,003_song_uploads.sql,004_song_upload_uploader.sql,005_drop_users_role.sql,006_identity_audit_key_slot.sql,007_event_staff_grants.sql,008_drive_job_event_folder_access.sql,009_event_registrations.sql,010_registration_scratch.sql,011_staff_registrations_write.sql,012_admin_entries_write.sql`).
The runner records `001_baseline.sql` as applied without running it and
runs the rest. Remove
both variables after that deploy. A bootstrap without `BOOTSTRAP_EXCLUDE` is
refused.

## Deployment

The canonical pipeline in mini-app-polis/.github builds, tests, releases
and deploys this service, called from `.github/workflows/ci.yml` with the
`api-service` profile. It builds the root Dockerfile, whose CMD runs
migrations, then the principal backfill, then uvicorn, into an image and
tests it; a push to `dev` deploys to development, and a release on `main`
deploys to production behind the `production` GitHub Environment. The
deploy pushes that image to GHCR (`ghcr.io/mini-app-polis/api-deejaytools`)
as the record of what runs, and uploads the same commit to the Railway
service, which builds it from the Dockerfile; Railway does not deploy from
a branch. The pipeline's
verify stage then checks `/health` and `/version`, and two jobs after it in
`ci.yml` check that an authenticated route refuses without a token and, on
`dev`, ask deejaytools-com and deejaytools-worker-cog to run their live
contract suites. The checks that
need the database beyond pytest (the drizzle baseline, the web app's
schemas against `docs/openapi.json`, the conformance suite) run in the
pipeline's integration stage, from `scripts/integration_checks.sh`.

The service's settings — its healthcheck, restart policy,
limits, and the variables it reads — are declared in `.railway/railway.ts`
and applied to production by CI, as infra applies Terraform: the `dev` →
`main` pull request is planned and, once merged, applied — removals only
with the `allow-destroy` label. Development keeps its dashboard settings
(`.railway/README.md`).
Configuration comes from this repo's own Doppler project, whose configs
hold the names in `.env.example`.
Discord notifications (`DISCORD_WEBHOOK_URL`, optionally
`DISCORD_WEBHOOK_URL_ERRORS`, `DISCORD_WEBHOOK_URL_ACTIVITY` and this
service's own activity channel `DEEJAYTOOLS_DISCORD_WEBHOOK_URL_ACTIVITY`;
off when unset), the change-feed switch `NOTIFY_DATA_CHANGES` and the
per-environment event allow-list `DISCORD_NOTIFY_EVENTS` (events
`data_changed` and `fault`: production posts both, development posts faults only) are described in [docs/OPERATIONS.md](docs/OPERATIONS.md), with
retrying failed song builds.
Symptoms and their fixes (failed deploys, 401s on every call, Drive,
email, the scheduler, CORS) and the log events to grep for are in
[docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

## Versioning

semantic-release on `main` from Conventional Commits. It writes
`src/api_deejaytools/_version.py` and `CHANGELOG.md`; neither is edited by
hand.
