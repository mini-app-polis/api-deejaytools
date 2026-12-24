# API endpoint reference

Mounting and global middleware: [`src/api_deejaytools/main.py`](../src/api_deejaytools/main.py) and [`middleware.py`](../src/api_deejaytools/middleware.py). Route handlers: [`src/api_deejaytools/routers/`](../src/api_deejaytools/routers/). The live OpenAPI schema is served at `/openapi.json` (Swagger UI at `/docs`).

The same document is committed as [`openapi.json`](openapi.json), the contract snapshot. deejaytools.com keeps a copy and checks its endpoint catalog against it, and this repository's CI runs that check against a change's document before it merges. A change to any route or response model changes the snapshot (the machine-only `/v1/worker` routes are left out of it): regenerate it with `uv run python scripts/export_openapi.py` (no database needed) and commit it with the change; the unit tests fail while it is stale.

Request bodies below are written as Zod schemas: that notation is the validation contract, and `src/api_deejaytools/validation.py`, `zod_types.py` and `zod_coerce.py` implement its semantics (trimming, coercion, messages).

Base URL in production is deployment-specific (Railway). All versioned routes live under `/v1`.

---

## Conventions

### Response envelope

Success responses (`success()` / `success_list()` in `src/api_deejaytools/errors.py`):

```json
{
  "data": { },
  "meta": { "version": "v1", "count": 1, "total": 1 }
}
```

Every success response model is common-python-utils' `Envelope`, with its shared `Meta`: `version`, `count` and `total` on every response.

- `success(payload)` — single object in `data`; `count` and `total` are 1.
- `success_list(array)` — array in `data`; `count` and `total` are its length. No route pages, so `total` is the number returned.

Failure responses:

```json
{
  "error": {
    "code": "BAD_REQUEST",
    "message": "Human-readable explanation"
  }
}
```

Validation failures return **400** with `code: "VALIDATION_ERROR"` and a message summarizing field errors ([ADR-0003](decisions/ADR-0003-validation-envelope-shape.md)).

Unhandled exceptions return **500** `INTERNAL` with a generic message.

### Authentication

Send a Clerk session JWT:

```
Authorization: Bearer <clerk_session_token>
```

Three distinct failure modes on protected routes:

| Status | Code | Meaning |
|--------|------|---------|
| 401 | `UNAUTHORIZED` | Missing `Authorization` header, non-`Bearer` prefix, or JWT verification failed |
| 401 | `USER_NOT_SYNCED` | JWT valid but no row in `users` — client must call `POST /v1/auth/sync` first |
| 403 | `FORBIDDEN` | The caller's principal lacks the route's scope; message **"Admin access required"** |

Every protected route requires one permission scope (`require_scope(...)` in [`src/api_deejaytools/auth.py`](../src/api_deejaytools/auth.py); the route-to-scope table is [ADR-0008](decisions/ADR-0008-replacement-api-identity-authorization.md) and the [README](../README.md#endpoints)). Each route's **Auth** line below names its scope. A scope marked **on the event** is decided for the event the request names (`require_event_scope(...)`): a global role carrying it (`deejaytools-admin`) allows on every event, and a per-event staff role (coordinator, DJ, event manager; [ADR-0012](decisions/ADR-0012-per-event-staff-roles.md)) allows on the event it was granted for only. "Admin" below means a caller holding `deejaytools-admin`.

For a caller who holds a scope only through a per-event staff role, a request that names an event through a session or queue entry the API cannot find answers **403** "Admin access required", not 404: with no event to decide on, the decision falls to roles. An admin gets the 404. This is deliberate: staff cannot use the answer to learn which ids exist.

`POST /v1/auth/sync` and `GET /v1/auth/me` are authenticated-only: a valid JWT, no scope. Sync is where the `users` row and the principal are created.

The `/v1/worker/...` routes are the exception: they take deejaytools-worker-cog's named key, never a Clerk session ([Worker routes](#routersworkerpy--v1worker-machine-only)). So are the `/v1/platform/...` routes, which take a platform's developer key ([Platform routes](#routersplatformpy--v1platform-developer-keys-only)).

### Optional-user pattern

`GET /v1/sessions` calls `optional_synced_caller()` ([`src/api_deejaytools/auth.py`](../src/api_deejaytools/auth.py)):

- No token, invalid token, or unsynced user → treated as anonymous; no error.
- Valid token + synced user → `has_active_checkin: boolean` is added on each session row.

Anonymous responses **omit** the key entirely (not `null`). `GET /v1/sessions/:id` has no optional user: it is the same for every caller, so shared caches can hold it ([ADR-0013](./decisions/ADR-0013-event-capacity-target.md)). A caller's own check-in in a session comes from `GET /v1/checkins/mine`.

### Rate limiting and timeouts

Applied in [`src/api_deejaytools/middleware.py`](../src/api_deejaytools/middleware.py):

| Middleware | Scope | Limit |
|------------|-------|-------|
| Body limit | `*` | 11 MiB max body; **413** `payload_too_large` |
| Rate limit | `/v1/*` only | 300 requests / minute per caller: the verified user when signed in, else the client address; anonymous `GET`s of the public cached reads are not counted (see [OPERATIONS.md](./OPERATIONS.md#rate-limit)); **429** `too_many_requests` |
| Rate limit, feedback | `POST /v1/feedback` | **5 requests / minute** per caller, counted as well as the 300 above; **429** `too_many_requests` |
| Rate limit, platforms | `/v1/platform/*` | **30 requests / minute** per platform, across its keys, in place of the 300; a key that does not verify counts against the client address; **429** `too_many_requests` |
| Deadline | `/v1/*` only | **30 s** default; **300 s** for paths starting with `/v1/songs/upload/`; **503** `request_timeout` |

**Exempt from rate limiting and the deadline:** `/health`, `/version`, `/internal/tick` (unversioned). `POST /v1/webhooks/stripe` is exempt from rate limiting.

CORS: origins from `DEEJAYTOOLS_CORS_ORIGINS` (comma-separated), default `http://localhost:5173`. Allowed headers: `Authorization`, `Content-Type`, and Sentry's trace headers `sentry-trace` and `baggage`.

### Frontend polling intervals

| Page | Interval | Endpoints touched |
|------|----------|-------------------|
| `SessionDetailPage` | **60 s** | `GET /v1/sessions/:id`, `GET /v1/queue/:id/active`, `GET /v1/queue/:id/waiting` |
| `ManagerPage` (Active Sessions tab) | **8 s** | `GET /v1/queue/:sessionId/active`, `…/priority`, `…/non-priority` |
| `SessionInfoHeader` | 30 s | Local clock only (no API) |
| `FloorTrialsPage` | none | Loads `GET /v1/sessions` + `GET /v1/events` once on mount |

The public queue reads (`/active`, `/waiting`) are cached server-side for **3 s** (`QUEUE_TTL_SECONDS` in `src/api_deejaytools/cache.py`); session list/detail for **5 s** (`SESSION_TTL_SECONDS`). The staff queue reads (`/active/staff`, `/priority`, `/non-priority`) are not cached. The cache is per worker process; a write clears the affected keys in every worker through Postgres `NOTIFY` (docs/OPERATIONS.md, "Response cache across workers"). Admins and event staff read `GET /v1/sessions` uncached.

### Shared caching (Cache-Control)

The public reads that are the same for every caller tell shared caches (Cloudflare) they may hold them for as long as the server cache does, and serve them stale for as long again while one request refreshes them; browsers revalidate every time:

| Endpoint | `Cache-Control` without `Authorization` |
|----------|------------------------------------------|
| `GET /v1/sessions/:id`, `GET /v1/sessions` | `public, max-age=0, s-maxage=5, stale-while-revalidate=5` |
| `GET /v1/queue/:sessionId/active`, `…/waiting` | `public, max-age=0, s-maxage=3, stale-while-revalidate=3` |

A request that carries `Authorization` gets `Cache-Control: private, no-store` on these, whatever its answer: the session list is personalised (and read fresh by admins and event staff), and nothing answered to a signed-in request is marked shareable. Errors, the staff queue reads, `GET /v1/divisions` (not cached server-side) and every other route carry no `Cache-Control`. A shared cache can hold a read for up to the server's TTL plus `s-maxage` plus `stale-while-revalidate` after it was read from the database, and a write does not clear it there.

### Shared error rows

Many authenticated endpoints also return:

In this table, the third column is the **trigger** (when the error fires), not always the verbatim JSON `error.message`. Per-endpoint tables below use the **Message** column for exact text where it is fixed.

| Status | Code | Trigger |
|--------|------|---------|
| 401 | `UNAUTHORIZED` | Missing/invalid token |
| 401 | `USER_NOT_SYNCED` | Valid token, no principal (not yet synced) |
| 403 | `FORBIDDEN` | The caller lacks the route's scope (on the event, where event-scoped) |
| 400 | `VALIDATION_ERROR` | Body or query validation failed |
| 400 | `MALFORMED_JSON` | A JSON body that does not parse. The old API answered 500 `INTERNAL`; this is deliberate, and it is not sent to Sentry or the Discord fault report |
| 429 | `too_many_requests` | Rate limit exceeded. Please slow down. |
| 499 | `CLIENT_CLOSED_REQUEST` | The client disconnected before its request body was read (a slow upload given up on). The client is gone, so nobody reads it; it is logged, and not sent to Sentry or the Discord fault report |
| 503 | `request_timeout` | Handler exceeded deadline |

Unless noted, assume these apply to every scoped endpoint below.

### Text length limits

Every free-text field a person types is capped (`validation.py`; `VALIDATION_ERROR` `Too big: expected string to have <=N characters` past it): a person's or group's name at 100 characters; an event's or session's name, a routine name, a personal descriptor, a song's display name and a division at 200; an original filename at 255; check-in notes, admin check-in notes and a queue action's reason at 1000; a session's display date and a song's season year at 50. Typed divisions (Other) and an event's own divisions are at most 100, and an event has at most 50 of its own. The chunked upload form applies the same limits to its fields (400 `BAD_REQUEST` `<field> is at most N characters`). Fields capped where they are defined (DJ songs, registrations, FX, feedback, profile) keep their own limits.

---

## App-level routes (`routers/meta.py`, `routers/internal.py`)

### GET /health

**Auth:** public

**Purpose:** Liveness probe for Railway and uptime monitors. No database query: it answers while the process serves. `HEAD /health` answers the same without a body.

**Path params / Query params:** none

**Request body:** none

**Response:** Not wrapped in `{ data, meta }`.

```json
{ "status": "ok" }
```

Always **200**; there are no error responses.

---

### GET /version

**Auth:** public

**Purpose:** The running build: package version and the commit the deploy was built from. Read by the pipeline's verify stage (`version`), by deejaytools.com's live contract suite (which waits for `commit` to be the commit it was asked to test) and by the web app's `useApiVersion` hook.

**Path params / Query params:** none

**Request body:** none

**Response:** Not wrapped in `{ data, meta }`.

```json
{ "version": "…", "commit": "…" }
```

`commit` is `SOURCE_COMMIT`, which the pipeline's build stage bakes into the image; `null` outside a pipeline build.

**Errors:** none.

---

### GET /internal/tick

**Auth:** `x-tick-secret` header equal to `TICK_SECRET` (or `TICK_SECRET_PREVIOUS` while a rotation overlaps), compared in constant time

**Purpose:** Manual trigger for one scheduler pass (`run_tick()` in `services/scheduler.py`): session status advance, active-queue auto-fill, retrying feedback email, posting the change feed, finishing event purchases whose webhook never came and emailing their buyers, then waking deejaytools-worker-cog for the song build, Drive job, song length, audio check or waveform due first, and for the folder sweep at most once an hour ([OPERATIONS.md](./OPERATIONS.md#deejaytools-worker-cog)). Responds after the pass finishes; errors inside the pass are logged, not returned.

**Path params / Query params:** none

**Request body:** none

**Response:**

```json
{
  "data": { "ticked": true },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | `x-tick-secret` missing or matching neither secret, or `TICK_SECRET` unset |

When `TICK_SECRET` is **unset** (an empty value counts as unset), the route refuses every call; `TICK_SECRET_PREVIOUS` alone never opens it.

---

## `routers/worker.py` — `/v1/worker` (machine only)

The routes deejaytools-worker-cog works through ([ADR-0020](decisions/ADR-0020-deejaytools-worker-hand-off.md)): it claims a job, does the Drive work itself, and reports the outcome. Claims, leases and retries stay here. Not in the OpenAPI document (no browser calls them); the worker's side is pinned by [`tests/fixtures/worker_contract.json`](../tests/fixtures/worker_contract.json), which the tests hold this API to.

**Auth (every route):** `Authorization: Bearer <named key>`, matching `DEEJAYTOOLS_WORKER_COG_API_KEY` (or `DEEJAYTOOLS_WORKER_COG_API_KEY_PREVIOUS` while a rotation overlaps), compared through `identity.apikey` (`require_machine_scope("deejaytools.worker.run")` in `auth.py`). The key names the machine; its principal (issuer `apikey`, role `deejaytools-worker`) is provisioned on first use, and every decision is audited. A Clerk session, a wrong key, or any key while `DEEJAYTOOLS_WORKER_COG_API_KEY` is unset is **401** `UNAUTHORIZED`.

**Lost lease:** a claim the worker no longer holds (its lease ran out and the job, sweep, song or song build was claimed again, the job is not running, or the song's or build's claim was completed or failed already) is **409** `LEASE_LOST`. The worker drops its result.

| Route | Body | `data` |
|-------|------|--------|
| `POST /v1/worker/drive-jobs/claim` | none | `{ job: { id, kind, file_id, attempts, lease_expires_at, context? } }`, or `{ job: null }` when none is due. Takes the oldest due job of a kind in `WORKER_KINDS` (`services/worker_queue.py`: every kind), with the queue's claim and lease (`LEASE_TIMEOUT_MS`; `lease_expires_at` is epoch ms). A `copy`, `rename`, `move` or share job carries `context`: `copy` `{ submission_id, source_file_id, filename, season_year, event_name, division, subfolder }`, `rename` `{ submission_id, file_id, filename }`, `move` `{ submission_id, file_id, filename, season_year, event_name, division, subfolder }` (`subfolder` `""` is the division folder itself); `share_event_folder` `{ event_id, user_id, email, season_year, event_name }`, `unshare_event_folder` `{ event_id, user_id, email, folder_ids }`, `share_song` `{ song_id, file_id, email }`, `move_user_shares` `{ user_id, previous_email, email, folder_ids, song_file_ids }`; `build_fx_song` `{ fx_song_id, filename, mime_type }`, `retag_fx_song` `{ fx_song_id, source_file_id, tags: { title, artist, genre }, mime_type, filename, tag, event_only, tagged_with, replaces }` (`replaces` `""` for none), `place_event_fx` `{ event_fx_id, source_file_id, tag, filename, season_year, event_name, category, subcategory }` (`subcategory` `""` is the category folder itself). A job with nothing to do is marked done at the claim and the next one taken ([DRIVE.md](DRIVE.md#handed-to-deejaytools-worker-cog)) |
| `POST /v1/worker/drive-jobs/:id/complete` | none, or the kind's `result` (required: **400** `BAD_REQUEST` without it): `copy` `{ result: { file_id: string, reused?: boolean } }`, `share_event_folder` `{ result: { folder_id: string } }`, `move_user_shares` `{ result: { moved: [{ kind: "folder" \| "song_file", file_id: string, removed: integer ≥ 0, shared?: boolean }] } }`, `build_fx_song` `{ result: { original_file_id: string } }`, `retag_fx_song` `{ result: { file_id: string, tagged_with: string, replaces: string } }` (the claim's `tagged_with` and `replaces`), `place_event_fx` `{ result: { file_id: string, folder_id: string, source_file_id: string } }` (the claim's `source_file_id`) | `{ id, status: "done" }`. A copy is recorded only into a still-empty `drive_copy_file_id`; one that lost is queued as a `trash` job. A folder share's folder is recorded on the job; a move queues the person's folder re-shares and clears `previous_email`. An FX completion is recorded as its runner records it, and a file that lost is queued as a `trash` job ([DRIVE.md](DRIVE.md#handed-to-deejaytools-worker-cog)) |
| `GET /v1/worker/drive-jobs/:id/staged` | none | The bytes an FX upload staged for the `build_fx_song` job the worker holds, as `application/octet-stream` (not the envelope). **404** `NOT_FOUND` for another kind, or when nothing is staged (the song was removed meanwhile: the worker fails the job); **409** `LEASE_LOST` when the worker no longer holds the job |
| `POST /v1/worker/drive-jobs/:id/fail` | `{ error: string (1–2000), refused?: boolean }` | `{ id }`. Recorded under the queue's rules: backoff and `MAX_ATTEMPTS` (`services/drive_jobs/processor.py`); `refused: true` fails the job at once |
| `POST /v1/worker/folder-sweep/claim` | none | `{ claim: { claim_id, lease_expires_at, limit, keep: [{ season, name }] } }`, or `{ claim: null }` while another claim holds the lease. `keep` is every event's folder; `limit` the most folders one sweep trashes |
| `POST /v1/worker/folder-sweep/:claim_id/complete` | `{ trashed: integer ≥ 0 }` | `{ claim_id, trashed }`. Releases the lease; a sweep that reached its limit brings the next one forward |
| `POST /v1/worker/song-lengths/claim` | none | `{ claim: { claim_id, lease_expires_at, song_id, drive_file_id } }`, or `{ claim: null }` when no song is due and free. The next song without a length, those never tried first (`services/song_lengths.py`), leased to the claim (`song_leases.LEASE_MS`) |
| `POST /v1/worker/song-lengths/:claim_id/complete` | `{ duration_ms: integer > 0 }`, read from the file's headers (mutagen) | `{ claim_id, song_id, recorded: true }`. Stored on the song; the lease is released |
| `POST /v1/worker/song-lengths/:claim_id/fail` | `{ error: string (1–2000) }` | `{ claim_id, song_id }`. The song is stamped as tried and waits a day |
| `POST /v1/worker/audio-checks/claim` | none | `{ claim: { claim_id, lease_expires_at, song_id, drive_file_id, extension, peaks } }`, or `{ claim: null }`. The next song due for its audio check, never-checked songs first, newest upload first (`services/audio_checks.py`). `extension` is what the song's names give, null when they give none (read it from the bytes); `peaks` is `DEEJAYTOOLS_WAVEFORM_PEAKS` |
| `POST /v1/worker/audio-checks/:claim_id/complete` | What ffprobe and the ebur128 pass measured: `{ extension, codec, container, sample_rate_hz, bit_depth, bitrate_bps, channels, duration_s, integrated_lufs, true_peak_dbtp, max_short_term_lufs, loudness_range_lu, waveform_peaks, waveform_rms, error }`, each optional and null when not measured; `error` (≤ 500) when the file could not be measured; no other key | `{ claim_id, song_id, recorded }`. Under the song's check lock and only while it is still due, the API adds SH Labs' AI detection and stores the check as the scheduler's does; `recorded: false` when its build or a recheck checked it meanwhile. The lease is released |
| `POST /v1/worker/audio-checks/:claim_id/fail` | `{ error: string (1–2000) }` | `{ claim_id, song_id, recorded }`. The check is stored with the worker's error and tried again a day later |
| `POST /v1/worker/waveforms/claim` | none | `{ claim: { claim_id, lease_expires_at, song_id, drive_file_id, suffix, peaks } }`, or `{ claim: null }`. The next measured song without its waveform, in the backfill's order (`services/song_waveforms.py`); `suffix` is the one to decode the file under |
| `POST /v1/worker/waveforms/:claim_id/complete` | `{ waveform_peaks: number[], waveform_rms: number[] }`, as many of each (1–2000), each from 0 to 1 | `{ claim_id, song_id, recorded }`. Stored as the backfill stores it; `recorded: false` when a check wrote its own waveform meanwhile, which is kept |
| `POST /v1/worker/waveforms/:claim_id/fail` | `{ error: string (1–2000) }` | `{ claim_id, song_id }`. Only the try is stamped (any peaks stay); tried again a day later |
| `POST /v1/worker/song-builds/claim` | none | `{ claim: { claim_id, lease_expires_at, song_id, attempts, filename, mime_type, folder_id, drive_file_id, app_properties, tags: { title, artist, year, genre }, share_with: string[] } }`, or `{ claim: null }` when no build is due and free (or Drive is not configured). The build due first, claimed with the build's own claim and lease on its `song_uploads` row (ADR-0001, `claims.LEASE_MS`); its filename reserved; `folder_id` the division folder to upload into; `app_properties` to store on the file as given; `drive_file_id` the file already recorded or found by its appProperty, null when none (upload one) ([DRIVE.md](DRIVE.md#background-build)) |
| `POST /v1/worker/song-builds/:claim_id/renew` | none | `{ claim_id, song_id, lease_expires_at }`. Renews the lease while the worker works |
| `GET /v1/worker/song-builds/:claim_id/staged` | none | The upload's bytes, as staged, as `application/octet-stream` (not the envelope) |
| `POST /v1/worker/song-builds/:claim_id/drive-file` | `{ file_id: string (1–200) }`, posted as soon as the upload returns | `{ claim_id, song_id, drive_file_id, recorded }`. Recorded only over none, renewing the lease; `recorded: false` when the build had a file already, which is kept (`drive_file_id`), a different one posted being queued for trashing |
| `POST /v1/worker/song-builds/:claim_id/complete` | `{ duration_ms?: integer > 0 }`, the length read from the bytes | `{ claim_id, song_id, built }`. Recorded as the build records it: the song's file, "song added", the event copies re-queued, the staged bytes dropped; `built: false` when the song was deleted meanwhile (its file deprecated). **400** `BAD_REQUEST` before the file is recorded |
| `POST /v1/worker/song-builds/:claim_id/fail` | `{ error: string (1–2000) }` | `{ claim_id, song_id }`. Failed as the build fails: a song nothing references is deleted, with any file recorded; any other is retried with backoff, keeping its file |

A body that fails validation is **400** `VALIDATION_ERROR`.

---

## `routers/platform.py` — `/v1/platform` (developer keys only)

Read-only event information for platforms other people run ([ADR-0021](decisions/ADR-0021-developer-keys-for-platforms.md)). Nothing about a person is in any answer: not who made an event, who is checked in, queued or entered, nor how many.

**Auth (every route):** `Authorization: Bearer djt_<key id>_<secret>`, a developer key, checked against its SHA-256 hash in `developer_keys` (`require_platform_scope("deejaytools.platform.read")` in `auth.py`). It proves the platform's own principal (issuer `deejaytools-developer-key`, role `deejaytools-platform`), never the person whose account it belongs to, and every decision is audited. A missing, wrong or removed key, a Clerk session or the worker's key is **401** `UNAUTHORIZED`; a platform that is suspended or was never approved is **403** `FORBIDDEN`. On every other route a developer key is no credential: **401** where one is required, and anonymous on a public route.

**A stable contract:** a route here only ever gains fields. Removing or changing one takes a new version of the route. [`tests/unit/test_platform_contract.py`](../tests/unit/test_platform_contract.py) holds the fields.

**Limit:** 30 requests a minute for each platform, across its keys; over it is **429** with `Retry-After`. The keys are for servers: CORS admits only deejaytools' own sites.

| Route | `data` |
|-------|--------|
| `GET /v1/platform/events` | `[{ id, name, start_date, end_date, timezone, season_year, series, status }]`, newest start date first. Dates are `YYYY-MM-DD` in the event's `timezone`; `series` is null for none; `status` is `upcoming`, `active` or `completed` |
| `GET /v1/platform/events/:id` | The same, for one event |
| `GET /v1/platform/events/:id/divisions` | `{ groups: string[][] }`: the names of the divisions the event runs, in display groups |
| `GET /v1/platform/events/:id/sessions` | `[{ id, name, date, checkin_opens_at, floor_trial_starts_at, floor_trial_ends_at, status, divisions }]`, first to start first. Times are epoch ms; `date` is the display date, or null; `status` is `scheduled`, `checkin_open`, `in_progress`, `completed` or `cancelled`; `divisions` names those that can check in, leaving out any that is `not_eligible` in the session |

An event that does not exist is **404** `NOT_FOUND`.

---

## `routers/developer_access.py` — `/v1/developer-access`

A person's own developer access and keys ([ADR-0021](decisions/ADR-0021-developer-keys-for-platforms.md)). Every route is about the caller's own account; none takes a user id. A developer key is a **401** on all of them.

| Route | Auth | Body | `data` |
|-------|------|------|--------|
| `GET /v1/developer-access` | `deejaytools.profile.write` (every signed-in person) | none | `{ platform_name, platform_url, purpose, status, requested_at, decided_at }`, or `null` when the caller never asked. `status` is `requested`, `approved`, `declined` or `withdrawn`; times are epoch ms, `decided_at` null while a request waits |
| `POST /v1/developer-access` | `deejaytools.profile.write` | `{ platform_name: string (1–100), platform_url: string (http or https, ≤ 500, no user name or password), purpose: string (1–1000) }`, each trimmed | **201**, as above. The owner gets one Discord message. Allowed again after a request was declined or access withdrawn |
| `GET /v1/developer-access/keys` | `deejaytools.keys.write` (an approved developer) | none | `[{ id, label, created_at, last_used_at }]`, newest first. `id` is the part of the key that is not secret; `last_used_at` is to the hour, null for never |
| `POST /v1/developer-access/keys` | `deejaytools.keys.write` | `{ label: string (1–100) }`, trimmed | **201**, the same with `key`, the key itself. It is in this answer only (`Cache-Control: private, no-store`) and cannot be read again |
| `DELETE /v1/developer-access/keys/:id` | `deejaytools.keys.write` | none | **204**. The next request with the key is a **401** |

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 409 | `conflict` | You have already asked for developer access. | A request is waiting, or access is on |
| 409 | `conflict` | You already have 2 keys. Remove one before making another. | A third key |
| 404 | `NOT_FOUND` | Key not found | Not a key of the caller's |

---

## `routers/admin_developer_access.py` — `/v1/admin/developer-access`

Who has asked for developer access, and the decisions on it. Each route answers with the account as it is now: the fields of `GET /v1/developer-access` and `user_id`, `email`, `first_name`, `last_name`, `key_count` and `last_used_at` (the latest of its live keys). Never a key or its hash.

| Route | Auth | What it does |
|-------|------|--------------|
| `GET /v1/admin/developer-access` | `deejaytools.users.read` | Lists every account that has asked, waiting requests first, then newest request first |
| `POST /v1/admin/developer-access/:user_id/approve` | `deejaytools.users.write` | Gives the person `deejaytools-developer` and their platform a principal of its own with `deejaytools-platform`, in one transaction |
| `POST /v1/admin/developer-access/:user_id/decline` | `deejaytools.users.write` | Refuses a waiting request; the person may ask again |
| `POST /v1/admin/developer-access/:user_id/withdraw` | `deejaytools.users.write` | Deletes every key of the account, takes `deejaytools-developer` from the person and suspends the platform's principal, in one transaction. The rest of the account stays |

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Developer access not found | The account never asked |
| 409 | `conflict` | This request has already been decided. | Approving or declining what is not waiting |
| 409 | `conflict` | This account does not have developer access. | Withdrawing what is not approved |

---

## `routers/auth.py` — `/v1/auth`

### POST /v1/auth/sync

**Auth:** authenticated-only — valid Bearer JWT, no scope (creates the user if missing)

**Purpose:** Upsert the Clerk user into `users` after first sign-in, and provision their principal with the `deejaytools-dancer` role, in one transaction.

In the same transaction, every unlinked partner row (`kind = 'partner'`) in another user's book whose email is the caller's stored email (trimmed, any case) is linked to the caller (`linked_user_id`), so songs a partner added before the caller had an account are shared with them from then on. Rows already linked keep their link; nothing is linked when the email, ignoring case, belongs to more than one account.

When the stored email changes (trimmed, any case), the same transaction queues a `move_user_shares` Drive job: the caller's event folders and song files are shared with the new address and the old address loses its access ([DRIVE.md](./DRIVE.md#per-kind-behaviour)).

**Path params / Query params:** none

**Request body:**

```typescript
const syncBody = z.object({
  email: z.string().email(),
  firstName: z.string().optional(),
  lastName: z.string().optional(),
  displayName: z.string().optional(),
});
```

**Response:**

```json
{
  "data": {
    "id": "user_2abc…",
    "email": "dancer@example.com",
    "display_name": null,
    "first_name": "Ada",
    "last_name": "Lovelace",
    "role": "user",
    "created_at": 1710000000000,
    "updated_at": 1710000000000
  },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

`role` is `admin` when the caller's principal holds `deejaytools-admin`, else `user`; it is derived from the identity store, not stored on `users`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `MALFORMED_JSON` | Malformed JSON in request body | The body does not parse (checked before the token) |
| 400 | `VALIDATION_ERROR` | … | Invalid JSON body (checked before the token) |
| 401 | `UNAUTHORIZED` | Authentication required | Missing or invalid JWT |
| 409 | `EMAIL_BELONGS_TO_ANOTHER_ACCOUNT` | This email address is already linked to a different sign-in. Contact an organizer to have your account moved to this sign-in. | The email is held by another `users` row |
| 500 | `INTERNAL` | Failed to load user | User row missing after upsert |

**Email:** the stored email is the session token's email claim (`email`, then `primary_email_address`, then `email_address`). The body's `email` is used only when the token carries none (and that fallback is logged as `auth_sync_email_from_body`); it is still required and validated.

On conflict, only `email` and `updated_at` are updated — `firstName` / `lastName` / `displayName` are **not** overwritten.

---

### GET /v1/auth/me

**Auth:** authenticated-only — valid Bearer JWT, no scope

**Purpose:** Return the authenticated user's profile.

**Path params / Query params:** none

**Request body:** none

**Response:** Same shape as `POST /sync` `data`, plus `event_roles`: the caller's per-event staff roles, `[{ "event_id": "…", "role": "coordinator" | "dj" | "routines" | "event-manager" }]`, by event, empty when none ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)). `role` stays `user` or `admin`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 401 | `USER_NOT_SYNCED` | Call POST /v1/auth/sync first | Valid token, no `users` row |

---

### PATCH /v1/auth/me

**Auth:** `deejaytools.profile.write`

**Purpose:** Update the caller's first and last name.

**Path params / Query params:** none

**Request body:**

```typescript
const updateProfileBody = z.object({
  firstName: z.string().trim().min(1).max(100),
  lastName: z.string().trim().min(1).max(100),
});
```

**Response:** Same shape as `POST /sync` `data` — **without** `event_roles`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | User not found | Missing row |
| 500 | `INTERNAL` | … | DB update failed |

---

## `routers/events.py` — `/v1/events`

Helper schemas used by create/patch (same file):

```typescript
const dateString = z.string().regex(/^\d{4}-\d{2}-\d{2}$/, "Must be YYYY-MM-DD");

const ianaTimezone = z
  .string()
  .min(1)
  .refine(
    (tz) => {
      try {
        Intl.DateTimeFormat(undefined, { timeZone: tz });
        return true;
      } catch {
        return false;
      }
    },
    { message: "Must be a valid IANA timezone (e.g. 'America/Chicago')" }
  );
```

### GET /v1/events

**Auth:** public

**Purpose:** List all events, newest `start_date` first.

**Path params / Query params:** none

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "evt_…",
      "name": "Rising Star Classic 2026",
      "start_date": "2026-03-01",
      "end_date": "2026-03-03",
      "timezone": "America/Chicago",
      "season_year": "2026",
      "series": "Rising Star Classic",
      "status": "upcoming",
      "created_by": "user_…",
      "created_at": 1710000000000,
      "updated_at": 1710000000000
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

`status` is derived at response time (`upcoming` | `active` | `completed`), not stored. `season_year` is the stored season, or derived from `start_date` (October 1 rollover, [ADR-0011](decisions/ADR-0011-season-year-rolls-over-october-1.md)) when the row has none; never `null`. `series` names the run of events this one is an edition of (migration 017), `null` when none; [`GET /v1/events/:id/submission-timeline`](#get-v1eventsidsubmission-timeline) compares an event with the earlier events of its series.

**Errors:** none (empty list is valid).

---

### GET /v1/events/:id

**Auth:** public

**Purpose:** Fetch one event by id.

**Path params:** `id` — event UUID

**Query params:** none

**Request body:** none

**Response:** Single event object (same fields as list item) in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Event not found | Unknown id |

---

### GET /v1/events/:id/entities

**Auth:** `deejaytools.entities.read`

**Purpose:** List the competing entities that have at least one song submitted to
this event, grouped by division — the read behind the "Entered" section of the
event page.

Unlike the event itself this is **not public**: who is entered is
competitor-visible information. The response carries **no song identity** — no
title, routine name, filename or song id — by design. Multiple songs from the
same entity in the same division collapse into `song_count`.

Entities are grouped by song entity (managed partnership → partner →
solo owner). A division comes from the submission's per-event override when set,
otherwise from the song; submissions with neither fall into `"Unspecified"`.
Submissions hidden by a scratched registration entry
(`event_song_submissions.hidden_by_registration_id`) are left out.

**Path params:** `id` — event UUID

**Query params / Request body:** none

**Response:**

```json
{
  "data": [
    {
      "division": "Classic",
      "entities": [
        { "entity_key": "pt:…", "label": "Alex Kim & Jo Ruiz", "song_count": 2 },
        { "entity_key": "us:…", "label": "Sam Lee", "song_count": 1 }
      ]
    },
    {
      "division": "Teams",
      "entities": [{ "entity_key": "pt:…", "label": "team2026", "song_count": 1 }]
    }
  ],
  "meta": { "version": "…", "count": 2, "total": 2 }
}
```

`entity_key` is prefixed by source table (`mp:` managed partnership, `pt:`
partner, `us:` solo user) so ids from different tables can never collide.
Divisions are in `DIVISIONS` display order, with unknown names and
`"Unspecified"` last; entities within a division sort by `label`.

An entity entered in two divisions appears once in each — the same competitor,
two rows. Callers wanting a headcount should count distinct `entity_key`s rather
than summing group sizes.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 401 | `UNAUTHORIZED` | … | Missing/invalid token |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Query failed |

---

### POST /v1/events

**Auth:** `deejaytools.events.write`, through a role only: a new event names no event to hold a grant on, so an event manager cannot create events

**Purpose:** Create an event.

**Path params / Query params:** none

**Request body:**

```typescript
const createEvent = z.object({
  name: z.string().min(1),
  start_date: dateString,
  end_date: dateString,
  /** IANA timezone for this event. All session times are displayed in this zone. */
  timezone: ianaTimezone.default("America/Chicago"),
  /** Omit to derive from start_date (October 1 rollover). */
  season_year: z.string().regex(/^\d{4}$/, "Must be a 4-digit year").optional(),
  /** The run of events this is an edition of; omit or empty for none. */
  series: z.string().trim().max(100).optional(),
});
```

**Response:** **201** — created event in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | start_date must be on or before end_date | Date ordering |
| 400 | `VALIDATION_ERROR` | … | Invalid body |

---

### PATCH /v1/events/:id

**Auth:** `deejaytools.events.write` on the event in the path: held through a role (an admin's, on any event) or granted on the event (its event manager). An unknown id, through a role only

**Purpose:** Partially update an event. `season_year` is not recomputed when `start_date` changes. A change that moves the event's Drive folder (`<root>/<season_year>/Events/<name>/`: its name or season) queues a `share_event_folder` Drive job for each of the event's DJs, Routines staff and event managers, so they can read the new folder ([DRIVE.md](./DRIVE.md#job-kinds)).

An event manager may move the first and the last day at most 30 days, either way, from the event's initial ones: the dates it was created with. An admin may move them anywhere, and the dates an admin sets become the initial ones ([ADR-0017](./decisions/ADR-0017-buying-an-event.md)).

**Path params:** `id`

**Query params:** none

**Request body:**

```typescript
const patchEvent = z.object({
  name: z.string().min(1).optional(),
  start_date: dateString.optional(),
  end_date: dateString.optional(),
  timezone: ianaTimezone.optional(),
  season_year: z.string().regex(/^\d{4}$/, "Must be a 4-digit year").optional(),
  /** Empty takes the event out of its series. */
  series: z.string().trim().max(100).optional(),
});
```

**Response:** Updated event in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 400 | `BAD_REQUEST` | start_date must be on or before end_date | Combined dates invalid |
| 403 | `FORBIDDEN` | An event can move at most 30 days from its initial dates (… to …). Ask an admin to move it further. | An event manager moves a date too far; nothing is saved |

---

### DELETE /v1/events/:id

**Auth:** `deejaytools.events.write` on the event in the path: held through a role (an admin's, on any event) or granted on the event (its event manager). An unknown id, through a role only

**Purpose:** Delete an event and cascade-delete its sessions and all floor-trial data, its song submissions, its run limits, its divisions, and its staff roles with their explicit grants (queueing an `unshare_event_folder` Drive job for each DJ and event manager). After commit, a `trash` Drive job is enqueued for each submission's event copy ([DRIVE.md](./DRIVE.md#where-jobs-are-enqueued)).

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:**

```json
{ "data": { "deleted": true }, "meta": { "version": "…", "count": 1, "total": 1 } }
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Event not found | Unknown id |

---

## `routers/event_purchases.py` — `/v1/event-purchases`

Buying an event ([ADR-0017](./decisions/ADR-0017-buying-an-event.md)). A signed-in person enters the event's details and pays on Stripe's Checkout page; there is no event until the payment is confirmed. Amounts are in the currency's smallest unit (cents).

A purchase in `data`:

```json
{
  "id": "uuid",
  "status": "pending",
  "name": "Summer Fling",
  "start_date": "2027-06-04",
  "end_date": "2027-06-06",
  "timezone": "America/New_York",
  "amount": 9900,
  "currency": "usd",
  "amount_paid": null,
  "checkout_url": "https://checkout.stripe.com/…",
  "event_id": null,
  "created_at": 1796688000000,
  "updated_at": 1796688000000
}
```

- `status`: `pending` (not paid, or the payment is being confirmed), `paid`, `failed`, `expired` (not paid in time, or replaced by a later purchase), `refunded` or `disputed`.
- `amount` is the price before discounts; `amount_paid` is what was paid, null until then.
- `checkout_url` is where to pay: null once the purchase is not `pending` or its page has run out.
- `event_id` is the event it made: null until paid, and once that event is deleted.

### GET /v1/event-purchases/offer

**Auth:** public

**Purpose:** What an event costs, and whether one can be bought now. Unavailable while any of the three Stripe settings is missing ([OPERATIONS.md](./OPERATIONS.md#buying-events)), or Stripe does not answer. The price is at most a minute old.

**Path params / Query params / Request body:** none

**Response:** `{ "available": true, "amount": 9900, "currency": "usd" }` in `data`. When `available` is false, `amount` and `currency` are null.

---

### POST /v1/event-purchases

**Auth:** `deejaytools.event-purchases.write` (every signed-in person)

**Purpose:** Start buying an event, and get the address to pay at. The price is Stripe's, read for this request, and never comes from the body.

A person has one unpaid purchase at a time. Starting again:

- for the same event at the same price, while its page can still be paid: answers the same purchase;
- otherwise: closes the earlier page on Stripe, marks that purchase `expired` and starts a new one;
- when the earlier one has been paid and is being confirmed: 409.

After paying, Stripe sends the buyer to `<web app>/add-event?purchase=<id>`; after going back without paying, to the same address with `&cancelled=1`. The web app is the request's `Origin` when that is one of `DEEJAYTOOLS_CORS_ORIGINS`, and the first `https` one of those otherwise. The email and the Discord message about the purchase link to the same site. Being sent there does not mean it was paid: read the purchase.

**Path params / Query params:** none

**Request body:**

```typescript
const startPurchase = z.object({
  name: z.string().min(1),
  start_date: dateString, // a real date
  end_date: dateString, // a real date
  timezone: ianaTimezone.default("America/Chicago"),
});
```

**Response:** **201** — the purchase in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 400 | `BAD_REQUEST` | start_date must be on or before end_date | Date ordering |
| 409 | `BAD_REQUEST` | Buying an event is not available right now | A Stripe setting is missing |
| 409 | `BAD_REQUEST` | Your last payment is still being confirmed. Wait for it before starting another. | The caller's unpaid purchase has been paid, and the API has not recorded it yet |
| 502 | `INTERNAL` | Stripe did not answer | Stripe is down, or refused the request; nothing is saved |

---

### GET /v1/event-purchases

**Auth:** `deejaytools.event-purchases.read` (every signed-in person)

**Purpose:** The caller's own purchases, newest first.

**Path params / Query params / Request body:** none

**Response:** Array of purchases in `data`.

---

### GET /v1/event-purchases/:id

**Auth:** `deejaytools.event-purchases.read` (every signed-in person)

**Purpose:** How one of the caller's purchases stands.

**Path params:** `id`

**Query params / Request body:** none

**Response:** The purchase in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Purchase not found | Unknown id, or someone else's (an admin's included) |

---

## `routers/webhooks.py` — `/v1/webhooks`

### POST /v1/webhooks/stripe

**Auth:** Stripe's signature: a `Stripe-Signature` header over the exact body, made with `DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET` at most 5 minutes ago. No other credential is read. Not rate limited

**Purpose:** Stripe says that something happened to a payment ([ADR-0017](./decisions/ADR-0017-buying-an-event.md)). Only the event's type and the id it is about are read; the API then asks Stripe how that payment stands, and brings the purchase in line:

| Stripe event | Purchase |
|--------------|----------|
| `checkout.session.completed`, `checkout.session.async_payment_succeeded` | Paid, at the price it was started with: creates the event, makes the buyer its event manager, and is `paid`. Not paid yet: stays `pending` |
| `checkout.session.async_payment_failed` | `failed` |
| `checkout.session.expired` | `expired` |
| `charge.refunded` | `refunded` when refunded in full; the event stays. Refunded in part: unchanged |
| `charge.dispute.created`, `charge.dispute.closed` | `disputed` until decided, then `paid` (won) or `refunded` (lost); the event stays |

Safe to deliver more than once, at once or out of order: one payment makes one event. Any other event, or one about something else sold on the same Stripe account, is accepted and ignored. Stripe delivers again after any answer but a 2xx.

**Path params / Query params:** none

**Request body:** a Stripe event

**Response:** `{ "received": true }` in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | Invalid signature | Not signed by Stripe with this secret, signed too long ago, or the Stripe keys are unset |
| 400 | `BAD_REQUEST` | Not a Stripe event | Signed, but not a JSON object |
| 502 | `INTERNAL` | Stripe did not answer | The payment could not be read; nothing is saved |

---

## `routers/audio_checks.py` — `/v1/audio-checks`

### POST /v1/audio-checks

**Auth:** `deejaytools.songs.write`: any signed-in user.

**Purpose:** Check a file against the music standard before uploading it ([ADR-0019](./decisions/ADR-0019-audio-checks.md), [AUDIO-CHECKS.md](./AUDIO-CHECKS.md)). The file is measured, judged against the current standard, sent to SH Labs' AI detection unless opted out, answered, and deleted. Nothing goes to Drive, `songs` or `song_audio_checks`; the check is kept as one `audio_checks` row (`source` `file`), never listed back.

**Request body:** `multipart/form-data`, chunked as `POST /v1/songs/upload/chunk`:

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `chunk` | File | yes | At most 10 MB |
| `upload_id` | UUID string | yes | Groups chunks |
| `chunk_index` | integer | yes | 0-based |
| `total_chunks` | integer | yes | 1-30 |
| `total_bytes` | integer | no | When sent, the file must arrive exactly this size |
| `original_filename` | string | no | At most 255 characters; its extension is the one the extension rule compares |
| `ai_detection_opt_out` | `"true"` \| `"false"` | no | `"true"`: not sent to SH Labs (`ai.status` `opted_out`); `"false"`: sent. Left out: not sent (`not_asked`) |

**Response:** chunks before the last: `{ received: true, complete: false }`. The final chunk: the check, shaped as a song's `audio_check` ([Audio checks on song reads](#audio-checks-on-song-reads)) with `status` `checked`.

**Limits:** `DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY` checks a day per user (docs/OPERATIONS.md, [GET /v1/audio-checks/limits](#get-v1audio-checkslimits)), files, links and song re-checks together, counted in `rate_limit_windows` when a file check's first chunk arrives (**429** `RATE_LIMITED`, with `Retry-After`); 2 file checks in progress at once (**429** `TOO_MANY_CHECKS`); the file at most 110 MB, as for song uploads. A check's staging untouched for an hour is swept.

**Errors:** **400** for an invalid field (`Invalid upload_id`, `Invalid chunk_index`, `Invalid total_chunks (max 30)`, `chunk_index out of range`, `Missing chunk field`, `Invalid total_bytes`, `ai_detection_opt_out must be true or false`), `File exceeds 100 MB limit`, a file that arrived short of `total_bytes`, or one that is not audio ("This file could not be read as audio. ..."); **409** `CHUNK_MISSING` when the final chunk arrives without the others.

### GET /v1/audio-checks/standard

**Auth:** none: intentionally public (API-008, listed in `auth.py`). The standard is published for everyone who prepares competition music.

**Purpose:** The current music standard, as `audio_standard.json` defines it ([ADR-0019](./decisions/ADR-0019-audio-checks.md), [AUDIO-CHECKS.md](./AUDIO-CHECKS.md)). The web app's Music standard page is built from it, so changing the file changes the page.

**Response:** `{ version, name, formats: [{ id, kind, extensions }], rules: [{ id, label, applies_to, check, value, tolerance, unit }] }`. `kind` is `lossless` or `lossy`; `applies_to` is `all`, `lossless` or `lossy`; `check` is `known_format`, `extension_matches`, `equals`, `at_least`, `at_most` or `within`. `value`, `tolerance` and `unit` are null where the check has none.

### POST /v1/audio-checks/link

**Auth:** `deejaytools.songs.write`: any signed-in user.

**Purpose:** Check a song given as a link, before there is a file ([ADR-0019](./decisions/ADR-0019-audio-checks.md), [AUDIO-CHECKS.md](./AUDIO-CHECKS.md)). The link goes to SH Labs' AI detection as SH Labs takes it, and the API never fetches it: a Spotify track link (`open.spotify.com/track/…`, with or without a locale, or `spotify:track:…`) as `spotifyTrackId`; an ISRC, read without hyphens or spaces and in capitals, as `isrc`; any other `http` or `https` address as `audioUrl`, as typed. The check is kept as one `audio_checks` row (`source` `spotify`, `isrc` or `url`, `checked` the link as typed), never listed back.

**Request body:** JSON `{ link }`: 1 to 2048 characters.

**Response:** the check, shaped as a song's `audio_check` ([Audio checks on song reads](#audio-checks-on-song-reads)) with `status` `checked`, the AI result, and every standard rule `unmeasured`: the file itself is not measured. `ai.status` is `not_configured` without an SH Labs key.

**Limits:** counted with file checks and song re-checks against `DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY` (**429** `RATE_LIMITED`, with `Retry-After`). A link that is refused is not counted.

**Errors:** **400** for a missing or too long `link`, or one that is none of the three, an album or playlist link included ("Give a Spotify track link, an ISRC or a direct link to an audio file.").

### GET /v1/audio-checks/limits

**Auth:** none: intentionally public (API-008, listed in `auth.py`). The web app shows the limits on the Check a song page.

**Purpose:** The audio check limits as this API is configured (docs/OPERATIONS.md), so the web app never writes a number of its own.

**Response:** `{ checks_per_day, recheck_wait_hours }`: `DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY` and `DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS`.

### POST /v1/audio-checks/songs/{id}

**Auth:** `deejaytools.songs.write`, for the song's owner; for any song when the caller's roles carry `deejaytools.audio-checks.read` (the admin role's). Anyone else, the song's linked partner included, gets **404**.

**Purpose:** Check an uploaded song again ([ADR-0019](./decisions/ADR-0019-audio-checks.md), [AUDIO-CHECKS.md](./AUDIO-CHECKS.md)), whether it was checked before or not. The stored file is downloaded from Drive, never changed, measured and judged as the scheduler does, and sent to SH Labs unless the caller opts out. The new check replaces the song's `song_audio_checks` row.

**Request body:** JSON `{ ai_detection_opt_out }`: a boolean. It replaces the song's stored choice.

**Response:** the new check, shaped as a song's `audio_check` ([Audio checks on song reads](#audio-checks-on-song-reads)), with `recheck_after` set.

**Limits:** a song can be checked again `DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS` after its last check, by the worker or a re-check, for admins too (**409** `RECHECK_TOO_SOON`, saying when). One check of a song at a time (**409** `CHECK_IN_PROGRESS`). Counted against the caller's `DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY` with file and link checks (**429** `RATE_LIMITED`, with `Retry-After`); a refused re-check is not counted.

**Errors:** **400** when the song has no file yet ("This song has no file to check yet."); **404** for a missing or deleted song, or one the caller cannot check.

---

## `routers/audio_check_files.py` — `/v1/audio-check-files`

### GET /v1/audio-check-files/:token/:filename

### GET /v1/audio-check-files/:token

**Auth:** the token: a link the API made for SH Labs' AI detection (`services/audio_links.py`, [ADR-0019](./decisions/ADR-0019-audio-checks.md)) that expires ten minutes after it was made. No other credential is read. Not in the OpenAPI document: the web app never calls it.

**Purpose:** Serves the one file the link was made for, for SH Labs to fetch: a stored song, streamed from its Drive file, or a file on the API's own disk. Drive sharing is never changed. Links end in a filename naming the file's format, such as `audio.m4a`, because SH Labs takes URLs of audio files (MP3, WAV, M4A, MP4 or FLAC); the filename is not read, and a link to a file of unknown format has none.

**Response 200:** the file's bytes, `Cache-Control: no-store`; a song's `Content-Type` is detected from its bytes (`audio_format`).

**Errors:** **400** when the token is shorter than 16 or longer than 128 characters; **404** when no link has the token, the link has expired, the song is deleted or has no Drive file, or the file is gone from disk.

---

## Event staff — `/v1/events/:id/staff`

Per-event staff roles ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)). A role is `coordinator`, `dj`, `routines` or `event-manager`, held on one event. These routes are event-scoped: allowed by the scope held through a role (an admin's, on any event) or granted on the event in the path.

A staff grant on the wire:

```json
{
  "event_id": "…",
  "user_id": "user_2abc…",
  "role": "dj",
  "email": "dj@example.com",
  "first_name": "Ada",
  "last_name": "Lovelace",
  "granted_by": "user_2admin…",
  "granted_at": 1710000000000
}
```

### GET /v1/events/:id/staff

**Auth:** `deejaytools.staff.read` on the event

**Purpose:** The event's staff, ordered by role, then oldest grant first.

**Response:** `success_list` of staff grants. `email` is masked (`k•••@example.com`: the first character of the local part, then `•••@` and the whole domain) for every caller but an admin; admins see it whole.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |

---

### GET /v1/events/:id/drive-folder/divisions

The division folders inside the event's shared Drive folder, so each division's music can be opened, and downloaded, in Google Drive.

**Auth:** `deejaytools.drive-folder.read` on the event, as `GET /v1/events/:id/drive-folder`

**Path params:** `id` — event id

**Query params / Request body:** none

**Response:** The folders directly inside the event folder (`<root>/<season>/Events/<event name>/`, one per division), by name, read from Drive on each call. Empty until a share has recorded the event folder.

| Field | Type | Notes |
|-------|------|-------|
| `name` | string | The folder's name: the division |
| `folder_id` | string | Drive folder id |
| `url` | string | `https://drive.google.com/drive/folders/<folder_id>` |

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 502 | `INTERNAL` | Google Drive did not answer | The Drive listing failed |

---


### GET /v1/events/:id/drive-folder/fx

**Auth:** `deejaytools.drive-folder.read` on the event (its DJs, Routines staff, event managers, admins: the people the folder is shared with). **Response:** `{ folder_id, url }` of the event's `FX/` folder ([ADR-0015](./decisions/ADR-0015-fx-music.md)) inside its shared Drive folder, read from Drive on each call; both null until the folder is shared and an FX song has been copied into it. **Errors:** `404` "Event not found", `502` "Google Drive did not answer".
### PUT /v1/events/:id/staff/:user_id/:role

**Auth:** `deejaytools.staff.write` on the event: its event managers, and admins.

**Purpose:** Grant the role on the event: the staff row plus the role's scopes as explicit grants on `event:<id>`. A person's first `dj`, `routines` or `event-manager` role on the event also queues a `share_event_folder` Drive job, which shares the event's Drive folder with their email as a reader ([DRIVE.md](./DRIVE.md#job-kinds)). Idempotent: a grant already held is returned unchanged.

An event has at most 3 event managers, whoever adds them.

**Request body:** none

**Response:** `success` with the staff grant; `email` masked for non-admin callers, as in `GET`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | `role` is not one of the three |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown event id |
| 404 | `NOT_FOUND` | User not found | No `users` row for `user_id` |
| 409 | `BAD_REQUEST` | An event can have at most 3 event managers | A fourth `event-manager` |

---

### DELETE /v1/events/:id/staff/:user_id/:role

**Auth:** `deejaytools.staff.write` on the event. Revoking `event-manager` needs the scope through a role (admin): an event manager can add another, and none can put one out, or step down alone.

**Purpose:** Revoke the role on the event, with each of its explicit grants no other role the person still holds on the event carries. Revoking their last `dj`, `routines` or `event-manager` role on the event queues an `unshare_event_folder` Drive job. Idempotent.

**Response:**

```json
{ "data": { "deleted": true }, "meta": { "version": "…", "count": 1, "total": 1 } }
```

**Errors:** as `PUT`, without the 409; and 403 for `event-manager` without the scope through a role.

---

### GET /v1/events/:id/drive-folder

The event's shared Drive folder, for the people it is shared with ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md), "The DJ's Drive folder").

**Auth:** `deejaytools.drive-folder.read` on the event: the event's DJs, Routines staff and event managers (granted on the event in the path) and admins (through their role). A coordinator or a dancer does not hold it.

**Purpose:** The link the staff portals' Drive tab opens. The folder is the one recorded in `file_id` by the newest completed `share_event_folder` job for the event ([DRIVE.md](./DRIVE.md#job-kinds)); a rename moves the folder and queues a new share, so the newest completed one is current.

**Path params:** `id` — event id

**Request body:** none

**Response:**

```json
{
  "data": {
    "folder_id": "1AbC…",
    "url": "https://drive.google.com/drive/folders/1AbC…"
  },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

`folder_id` and `url` are both `null` until a share has recorded a folder.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 401 | `UNAUTHORIZED` | … | Missing or invalid token |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |

---

## `routers/sessions.py` — `/v1/sessions`

Shared schemas:

```typescript
const divisionItemSchema = z.object({
  division_name: z.string(),
  // The division's state in this session (ADR-0018); default "standard".
  // "not_eligible": its dancers cannot check in to this session.
  state: z.enum(["priority", "standard", "not_eligible"]).optional(),
  sort_order: z.number().int().optional(),
  priority_run_limit: z.number().int().min(0).optional(),
});

const createSessionBody = z.object({
  event_id: z.string().optional(),
  name: z.string().min(1),
  date: z.string().optional(),
  checkin_opens_at: z.number(),
  floor_trial_starts_at: z.number(),
  floor_trial_ends_at: z.number(),
  active_priority_max: z.number().int().min(0).optional(),
  active_non_priority_max: z.number().int().min(0).optional(),
  divisions: z.array(divisionItemSchema),
});

const patchSessionBody = z.object({
  name: z.string().min(1).optional(),
  date: z.string().nullable().optional(),
  event_id: z.string().nullable().optional(),
  checkin_opens_at: z.number().optional(),
  floor_trial_starts_at: z.number().optional(),
  floor_trial_ends_at: z.number().optional(),
  active_priority_max: z.number().int().min(0).optional(),
  active_non_priority_max: z.number().int().min(0).optional(),
});

const putDivisionsBody = z.object({
  divisions: z.array(divisionItemSchema),
});

const listQuery = z.object({
  event_id: z.string().optional(),
});

const statusBody = z.object({
  status: SessionStatusSchema,
});
```

Session status values:

```typescript
export const SessionStatusSchema = z.enum([
  "scheduled",
  "checkin_open",
  "in_progress",
  "completed",
  "cancelled",
]);
```

### GET /v1/sessions

**Auth:** optional-user

**Purpose:** List sessions with divisions, queue depths, and optional per-user check-in flag. `Cache-Control` as in [Shared caching](#shared-caching-cache-control).

**Path params:** none

**Query params:**

| Param | Type | Notes |
|-------|------|-------|
| `event_id` | string | Optional filter |

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "sess_…",
      "event_id": "evt_…",
      "name": "Saturday AM Floor Trials",
      "date": "2026-03-01",
      "checkin_opens_at": 1710000000000,
      "floor_trial_starts_at": 1710003600000,
      "floor_trial_ends_at": 1710010800000,
      "active_priority_max": 6,
      "active_non_priority_max": 4,
      "status": "checkin_open",
      "created_by": "user_…",
      "created_at": 1710000000000,
      "event_timezone": "America/Chicago",
      "divisions": [
        {
          "id": "…",
          "division_name": "Classic",
          "state": "priority",
          "sort_order": 0,
          "priority_run_limit": 2
        }
      ],
      "queue_depth": { "priority": 3, "non_priority": 1, "active": 2 },
      "has_active_checkin": true
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

`status` is derived from wall clock unless DB status is `cancelled`. `has_active_checkin` only when authenticated.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid query |

---

### GET /v1/sessions/:id

**Auth:** public

**Purpose:** Fetch one session with event name, divisions and queue depth. The same for every caller; `Cache-Control` as in [Shared caching](#shared-caching-cache-control). `status` is as of the cached read.

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** Session object as in list, without `has_active_checkin`, plus:

```json
{
  "event_name": "Rising Star Classic 2026"
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Session not found | Unknown id |

---

### POST /v1/sessions

**Auth:** `deejaytools.sessions.write` on the body's `event_id`: held through a role (an admin's, on any event) or granted on the event (its event manager; not its DJ). Without `event_id`, through a role only

**Purpose:** Create a session and its division rows.

**Path params / Query params:** none

**Request body:** `createSessionBody` (above)

**Response:** **201** — full session + `divisions` + `queue_depth` in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | Missing or invalid required fields… | Zero/negative timestamps or empty name |
| 400 | `BAD_REQUEST` | floor_trial_starts_at must be after checkin_opens_at | Time ordering |
| 400 | `BAD_REQUEST` | floor_trial_ends_at must be after floor_trial_starts_at | Time ordering |
| 400 | `BAD_REQUEST` | active_non_priority_max must be <= active_priority_max | Cap constraint |
| 400 | `BAD_REQUEST` | Session floor-trial window overlaps… | Overlap in same event |
| 400 | `BAD_REQUEST` | Session starts (…) before event start date… | Outside event date range |

---

### PUT /v1/sessions/:id/divisions

**Auth:** `deejaytools.sessions.write` on the session's event: held through a role (an admin's, on any event) or granted on the event (its event manager; not its DJ). A session with no event, or an unknown id, through a role only

**Purpose:** Upsert session divisions (states and run limits). Each division's `state` is `priority`, `standard` or `not_eligible`; a division not eligible for the session stays listed, and a check-in to it is refused (`POST /v1/checkins`). When the session's event chose its divisions, each name must be one of them (400 `This event doesn't run <name>. Choose one of its divisions.`); otherwise any name is kept, as before. `Other` is a division like the rest (it was skipped before [ADR-0018](decisions/ADR-0018-event-divisions.md)); blank names are skipped. `POST /v1/sessions` checks its divisions the same way.

**Path params:** `id`

**Query params:** none

**Request body:** `putDivisionsBody`

**Response:** Updated session + divisions + queue_depth.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | divisions.`<n>`: Value error, is_priority is no longer accepted; send state (priority, standard or not_eligible) instead | A division carries the retired `is_priority` flag (also on `POST /v1/sessions`): refused rather than dropped, so an old client is not silently made standard |
| 404 | `NOT_FOUND` | Session not found | Unknown id |
| 500 | `DIVISIONS_UPDATE_FAILED` | Failed to update divisions | Transaction failed (always this message; the cause is logged, never returned) |

---

### PATCH /v1/sessions/:id/status

**Auth:** `deejaytools.sessions.write` on the session's event: held through a role (an admin's, on any event) or granted on the event (its event manager; not its DJ). A session with no event, or an unknown id, through a role only

**Purpose:** Manually set persisted session status (e.g. `cancelled`).

**Path params:** `id`

**Query params:** none

**Request body:** `statusBody`

**Response:** Updated session + divisions + queue_depth.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Session not found | Unknown id |

---

### PATCH /v1/sessions/:id

**Auth:** `deejaytools.sessions.write` on the session's event: held through a role (an admin's, on any event) or granted on the event (its event manager; not its DJ). Changing `event_id` also needs the scope on the event it moves to (`null`, out of every event: through a role only); both decisions are audited

**Purpose:** Update session metadata and time window.

**Path params:** `id`

**Query params:** none

**Request body:** `patchSessionBody`

**Response:** Updated session + divisions + queue_depth.

**Errors:** Same validation family as `POST /v1/sessions` plus 404 not found.

---

### DELETE /v1/sessions/:id

**Auth:** `deejaytools.sessions.write` on the session's event: held through a role (an admin's, on any event) or granted on the event (its event manager; not its DJ). A session with no event, or an unknown id, through a role only

**Purpose:** Delete session and all queue/check-in/run data.

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** `{ "data": { "deleted": true }, … }`

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Session not found | Unknown id |

---

## `routers/checkins/` — `/v1/checkins`

### POST /v1/checkins

**Auth:** `deejaytools.checkins.write`. `on_behalf_of_user_id` also needs `deejaytools.delegation.act` on the session's event: through a role (admins, for anyone) or granted on that event (its Routines staff or event manager), and then only for a person **connected to that event** — on a song submitted to it (submitter, song owner, or the account linked to the song's partner), checked in at or queued in one of its sessions (solo dancer, either side of the pair, or the managed partnership's owner), or on its staff. For anyone else the decision falls back to roles alone, so the event's Routines staff or event manager gets 403

**Purpose:** Check in an entity for a session; creates `checkins`, `queue_entries`, and `queue_events` rows.

A song shared with the caller as its linked partner may be checked in too, unless it belongs to a managed partnership. Its entity is the owner's pair with that partner (created if missing), whichever partner checks in, so the two cannot both hold an entry; `entityPairId` must name that pair or one the caller leads.

A couple holds one live entry per session, whichever partner's pair it is. A partner row stands for an account when its `linked_user_id` is that account or, with no link, when its `email` matches the account's `users.email` (trimmed, case-insensitive). While a pair led by A whose partner row stands for B has a live entry in the session, a pair led by B whose partner row stands for A is refused with the single-entry 409, and the other way round. This applies to every check-in that ends with a pair entity (own pair, shared song, on behalf). The email match is used for this rule only, never for access to songs or check-ins.

**Path params / Query params:** none

**Request body:**

```typescript
export const createCheckinBodySchema = z
  .object({
    sessionId: z.string().min(1),
    divisionName: z.string().min(1),
    entityPairId: z.string().nullish(),
    entitySoloUserId: z.string().nullish(),
    entityManagedPartnershipId: z.string().nullish(),
    on_behalf_of_user_id: z.string().trim().nullish(),
    songId: z.string().min(1),
    notes: z.string().nullish(),
  })
  .refine(
    (b) => {
      const entityCount = [b.entityPairId, b.entitySoloUserId, b.entityManagedPartnershipId].filter(
        Boolean
      ).length;
      // On-behalf check-ins let the server derive the entity from the song.
      if (b.on_behalf_of_user_id) return entityCount === 0;
      return entityCount === 1;
    },
    { message: "Exactly one entity must be provided (or none when checking in on behalf)" }
  );
```

**Response:** **201**

```json
{
  "data": {
    "id": "chk_…",
    "sessionId": "sess_…",
    "divisionName": "Classic",
    "initialQueue": "priority"
  },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | `on_behalf_of_user_id` without `deejaytools.delegation.act` on the session's event, or for a person not connected to that event (unless held through a role) |
| 400 | `BAD_REQUEST` | Target user not found | Invalid on-behalf user |
| 404 | `NOT_FOUND` | Session not found | |
| 400 | `BAD_REQUEST` | Check-in has not opened yet | Before `checkin_opens_at` |
| 400 | `BAD_REQUEST` | Check-in is closed for this session | After `floor_trial_ends_at` |
| 404 | `NOT_FOUND` | Song not found | Neither owned nor shared with the caller / soft-deleted |
| 400 | `BAD_REQUEST` | Managed partnership not found | Invalid managed song |
| 400 | `BAD_REQUEST` | Pair not found / You are not a member… | Invalid pair |
| 400 | `BAD_REQUEST` | This song is not associated with a managed partnership | `entityManagedPartnershipId` sent incorrectly |
| 400 | `BAD_REQUEST` | You may only submit a solo check-in for yourself | Solo user mismatch |
| 409 | `conflict` | This entity already has a live queue entry… | Single-entry rule, or the couple rule (the other partner's pair for the same couple has one) |
| 400 | `BAD_REQUEST` | This song hasn't been submitted to this event… | Missing `event_song_submissions` row |
| 400 | `BAD_REQUEST` | Session not found / Division not configured… / `<division>` is not eligible for `<session name>`: its dancers cannot check in to this session | Admission context; the last when the division's state in the session is `not_eligible` |
| 409 | `conflict` | Check-in conflicted with concurrent activity… | Transaction failure |

---

### GET /v1/checkins/mine

**Auth:** `deejaytools.checkins.read`

**Purpose:** List the caller's active check-ins (must have live `queue_entries` row): solo, pairs they lead, managed partnerships they own, and pairs led by another user whose partner row in that leader's own address book has `linked_user_id` = the caller (the link only, not the email). Queue position, overall position and run count are computed the same way for all of them.

`canWithdraw` is true where the caller is the solo user, leads the pair or owns the managed partnership, and false for a linked partner's view of the leader's pair: only those may withdraw (`DELETE /v1/checkins/:id` answers 403 otherwise).

**Path params / Query params:** none

**Request body:** none

**Response:** Array in `data`, with `meta.count` and `meta.total`:

```json
{
  "data": [
    {
      "id": "chk_…",
      "sessionId": "sess_…",
      "eventName": "RSC 2026",
      "sessionName": "Saturday AM",
      "sessionFloorTrialStartsAt": 1710003600000,
      "sessionStatus": "in_progress",
      "eventTimezone": "America/Chicago",
      "divisionName": "Classic",
      "entityLabel": "Ada Lovelace & Bob Jones",
      "songDisplayName": "Our Routine",
      "songProcessedFilename": "Ada_Bob_Classic_2026_Routine_v01.mp3",
      "notes": null,
      "checkedInAt": 1710004000000,
      "queueEntryId": "qe_…",
      "queueType": "priority",
      "queuePosition": 2,
      "overallPosition": 4,
      "runCount": 0,
      "canWithdraw": true
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:** none (empty array valid).

---

### DELETE /v1/checkins/:id

**Auth:** `deejaytools.checkins.write`

**Purpose:** Self-service withdraw (same effect as admin withdraw).

**Path params:** `id` — check-in id

**Query params:** none

**Request body:** none

**Response:**

```json
{ "data": { "withdrawn": true }, "meta": { "version": "…", "count": 1, "total": 1 } }
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Check-in not found | No row or no live queue entry, or the entry left the queue (ran, withdrew) before the session lock was taken |
| 403 | `FORBIDDEN` | Admin access required | Not entity owner |
| 409 | `conflict` | Withdraw conflicted with concurrent activity… | Transaction failure |

---

## `routers/queue/` — `/v1/queue`

Schemas:

```typescript
const promoteBody = z.object({ queueEntryId: z.string().min(1) });
const entryActionBody = z.object({
  queueEntryId: z.string().min(1),
  reason: z.string().nullish(),
});
const withdrawBody = z.object({
  queueEntryId: z.string().min(1),
  reason: z.string().nullish(),
});
```

Queue entry item shape (all GET queue endpoints; `notes` is always `null` on the two public reads, `active` and `waiting`):

```json
{
  "queueEntryId": "qe_…",
  "checkinId": "chk_…",
  "position": 1,
  "enteredQueueAt": 1710004000000,
  "entityPairId": "pair_…",
  "entitySoloUserId": null,
  "entityManagedPartnershipId": null,
  "entityLabel": "Ada Lovelace & Bob Jones",
  "divisionName": "Classic",
  "otherDivision": null,
  "songId": "song_…",
  "songDisplayName": "Our Routine",
  "songProcessedFilename": "Ada_Bob_Classic_2026_Routine_v01.mp3",
  "notes": null,
  "initialQueue": "priority",
  "checkedInAt": 1710004000000
}
```

`otherDivision`: for an Other entry, the division typed in, taken at check-in from the event entry (else the song) and shown beside Other. Other entries run, and have priority, together as one division ([ADR-0018](decisions/ADR-0018-event-divisions.md)).

### POST /v1/queue/promote

**Auth:** `deejaytools.queue.manage` on the event of the body's `queueEntryId`: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). An unknown entry, through a role only

**Purpose:** Move a priority or non-priority entry into the active queue.

**Path params / Query params:** none

**Request body:** `promoteBody`

**Response:** `{ "data": { "promoted": true }, … }`

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Queue entry not found | |
| 400 | `BAD_REQUEST` | Entry is already active | |
| 404 | `NOT_FOUND` | Session not found | Inside transaction |
| 400 | `BAD_REQUEST` | Active queue is at its priority cap (N/M active). | Priority cap |
| 400 | `BAD_REQUEST` | Active queue is at its standard cap… | Non-priority cap |
| 400 | `BAD_REQUEST` | Cannot promote a standard entry while the priority queue has N waiting… | Priority queue non-empty |
| 409 | `conflict` | Promotion conflicted with concurrent activity… | |

---

### POST /v1/queue/complete

**Auth:** `deejaytools.queue.manage` on the event of the body's `queueEntryId`: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). An unknown entry, through a role only

**Purpose:** Mark active slot complete; record a `runs` row.

**Path params / Query params:** none

**Request body:** `entryActionBody`

**Response:** `{ "data": { "completed": true }, … }`

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | Active queue entry not found | |
| 404 | `NOT_FOUND` | Check-in not found | |
| 409 | `conflict` | Completion conflicted with concurrent activity… | |

---

### POST /v1/queue/incomplete

**Auth:** `deejaytools.queue.manage` on the event of the body's `queueEntryId`: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). An unknown entry, through a role only

**Purpose:** Rotate active slot-1 entry to bottom of active queue.

**Path params / Query params:** none

**Request body:** `entryActionBody`

**Response:** `{ "data": { "rotated": true }, … }`

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | Active queue entry not found | |
| 409 | `conflict` | Rotation conflicted with concurrent activity… | |

---

### POST /v1/queue/move-down

**Auth:** `deejaytools.queue.manage` on the event of the body's `queueEntryId`: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). An unknown entry, through a role only

**Purpose:** Swap entry with the one at `position + 1` within the same queue.

**Path params / Query params:** none

**Request body:**

```typescript
z.object({ queueEntryId: z.string().min(1) })
```

**Response:** `{ "data": { "moved": true }, … }`

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Queue entry not found | |
| 400 | `BAD_REQUEST` | Entry is already at the bottom of its queue | |
| 409 | `conflict` | Move conflicted with concurrent activity… | |

---

### POST /v1/queue/withdraw

**Auth:** `deejaytools.queue.manage` on the event of the body's `queueEntryId`: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). An unknown entry, through a role only

**Purpose:** Remove any queue entry without recording a run.

**Path params / Query params:** none

**Request body:** `withdrawBody`

**Response:** `{ "data": { "withdrawn": true }, … }`

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Queue entry not found | Unknown id, or the entry left the queue (ran, withdrew) before the session lock was taken |
| 409 | `conflict` | Withdraw conflicted with concurrent activity… | |

---

### GET /v1/queue/:sessionId/active

**Auth:** public

**Purpose:** List active-queue entries (position 1 = currently running), for the dancer-facing session page.

**Path params:** `sessionId`

**Query params:** none

**Request body:** none

**Response:** Array of queue entry objects in `data`, with `notes` always `null`: check-in notes are for the event's staff, who read them through `GET /v1/queue/:sessionId/active/staff`. `Cache-Control` as in [Shared caching](#shared-caching-cache-control).

**Errors:** none (empty array valid).

---

### GET /v1/queue/:sessionId/active/staff

**Auth:** `deejaytools.queue.read` on the session's event: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). An unknown session, through a role only

**Purpose:** The active queue as `GET /v1/queue/:sessionId/active` gives it, with each entry's check-in `notes` (dancer instructions for the DJ).

**Path params:** `sessionId`

**Query params:** none

**Request body:** none

**Response:** Array of queue entry objects in `data`, `notes` included.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |

---

### GET /v1/queue/:sessionId/waiting

**Auth:** public

**Purpose:** Combined priority + non-priority waiting queues.

**Path params:** `sessionId`

**Query params:** none

**Request body:** none

**Response:** Same as active entries (`notes` always `null`) plus `"subQueue": "priority" | "non_priority"` on each row. `Cache-Control` as in [Shared caching](#shared-caching-cache-control).

**Errors:** none.

---

### GET /v1/queue/:sessionId/priority

**Auth:** `deejaytools.queue.read` on the session's event: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). An unknown session, through a role only

**Purpose:** Priority queue only (admin Manager page).

**Path params:** `sessionId`

**Query params:** none

**Request body:** none

**Response:** Array of queue entry objects in `data`.

**Errors:** none.

---

### GET /v1/queue/:sessionId/non-priority

**Auth:** `deejaytools.queue.read` on the session's event: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). An unknown session, through a role only

**Purpose:** Non-priority queue only.

**Path params:** `sessionId`

**Query params:** none

**Request body:** none

**Response:** Array of queue entry objects in `data`.

**Errors:** none.

---

## `routers/runs.py` — `/v1/runs`

### GET /v1/runs

**Auth:** `deejaytools.runs.read`, on the event `event_id` names, or else on `session_id`'s session's event: held through a role (an admin's, on any event) or granted on the event (its Routines staff or event manager). With neither filter (every event's runs), through a role only

**Purpose:** Admin run history with display labels.

**Path params:** none

**Query params:**

```typescript
const listQuery = z.object({
  session_id: z.string().optional(),
  event_id: z.string().optional(),
  limit: z.coerce.number().int().min(1).max(500).optional(),
});
```

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "run_…",
      "completed_at": 1710005000000,
      "division_name": "Classic",
      "session_id": "sess_…",
      "session_floor_trial_starts_at": 1710003600000,
      "event_id": "evt_…",
      "event_name": "RSC 2026",
      "song_id": "song_…",
      "song_label": "Ada Lovelace & Bob Jones · Classic · 2026 · Routine v01",
      "entity_label": "Ada Lovelace & Bob Jones",
      "entity_key": "pair:pair_…",
      "completed_by_label": "Admin Name"
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

Default `limit` 200.

**`entity_key`:** stable grouping id for the run's entity — `managed:{id}`, `pair:{id}`, `solo:{userId}`, or `unknown`. Branch order matches `entity_label` resolution (managed → pair → solo).

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid query |

---

## `routers/pairs.py` — `/v1/pairs`

### POST /v1/pairs/find-or-create

**Auth:** `deejaytools.partners.write`

**Purpose:** Return or create `pairs` row for `(current user, partner_id)`.

When `partner_id` names a row in another user's address book whose `linked_user_id` is the caller (the linked-partner rule songs use), the pair returned or created is that owner's: `(row's user_id, partner_id)`, the same pair a song shared with the caller checks in as. The link is required; a matching email alone does not count.

**Path params / Query params:** none

**Request body:**

```typescript
const findOrCreateBody = z.object({
  partner_id: z.string().min(1),
});
```

**Response:**

```json
{ "data": { "id": "pair_…" }, "meta": { "version": "…", "count": 1, "total": 1 } }
```

**201** when newly created; **200** when existing.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Partner not found | Partner neither owned by the user nor linked to their account |

---

## `routers/partners.py` — `/v1/partners`

Schemas:

```typescript
const createBody = z.object({
  first_name: z.string().min(1),
  last_name: z.string().min(1),
  partner_role: PartnerRoleSchema,
  email: z.string().email().optional(),
});

const patchBody = z.object({
  first_name: z.string().min(1).optional(),
  last_name: z.string().min(1).optional(),
  partner_role: PartnerRoleSchema.optional(),
  email: z.string().email().nullable().optional(),
});
```

`PartnerRoleSchema`: `z.enum(["leader", "follower"])`

### GET /v1/partners/leading-pairs

**Auth:** `deejaytools.partners.read`

**Purpose:** Pairs where caller is `user_a` (check-in entity picker).

**Path params / Query params:** none

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "pair_…",
      "partner_b_id": "part_…",
      "display_name": "Bob Jones"
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:** none.

---

### GET /v1/partners

**Auth:** `deejaytools.partners.read`

**Purpose:** List caller's partners (`kind = 'partner'` only).

**Path params / Query params:** none

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "part_…",
      "user_id": "user_…",
      "first_name": "Bob",
      "last_name": "Jones",
      "partner_role": "follower",
      "email": null,
      "linked_user_id": null,
      "created_at": 1710000000000,
      "updated_at": 1710000000000,
      "display_name": "Bob Jones"
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:** none.

---

### POST /v1/partners

**Auth:** `deejaytools.partners.write`

**Purpose:** Create a partner record. When the email is an account's `users.email` (trimmed, any case), other than the caller's own and held by no other account, the row is linked to that account (`linked_user_id`): the caller's songs with this partner are shared with it (`shared_with_me`). Otherwise `linked_user_id` is `null`.

**Path params / Query params:** none

**Request body:** `createBody`

**Response:** **201** — partner object in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |

---

### GET /v1/partners/:id/associations

**Auth:** `deejaytools.partners.read`

**Purpose:** Count live songs and check-in usage before delete. `song_count` is the caller's songs with the partner that are not deleted; the delete is refused while it is above 0.

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:**

```json
{
  "data": {
    "song_count": 2,
    "has_active_checkin": false,
    "has_checkin_history": true
  },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Partner not found | Not owned |

---

### GET /v1/partners/:id

**Auth:** `deejaytools.partners.read`

**Purpose:** Fetch one partner.

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** Partner object in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Partner not found | |

---

### PATCH /v1/partners/:id

**Auth:** `deejaytools.partners.write`

**Purpose:** Update partner fields. An `email` that differs from the stored one relinks the row by the same rule as create: to the account the new email is, or to none (a cleared email unlinks it). Sending the stored email again, or changing other fields only, keeps the link.

**Path params:** `id`

**Query params:** none

**Request body:** `patchBody`

**Response:** Updated partner in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Partner not found | |
| 400 | `BAD_REQUEST` | first_name cannot be empty | Trimmed empty name |
| 400 | `BAD_REQUEST` | last_name cannot be empty | |

---

### DELETE /v1/partners/:id

**Auth:** `deejaytools.partners.write`

**Purpose:** Delete partner; orphan pairs with history, delete pairs without. Refused while the caller has songs with the partner (every song needs a partner); deleted songs are detached.

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** **204** empty body

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Partner not found | |
| 409 | `PARTNER_IN_ACTIVE_CHECKIN` | This partner is linked to a pair with an active check-in… | Live queue entry |
| 409 | `PARTNER_HAS_SONGS` | This partner is on N songs. Move them to another partner, or delete them, first. | Caller has live songs with the partner |

---

## `routers/teams.py` — `/v1/teams`

Schema:

```typescript
export const teamIdentifierSchema = z
  .string()
  .trim()
  .regex(/^[A-Za-z0-9 ]+$/, "Team name may only contain letters, numbers, and spaces")
  .min(1)
  .max(100);

export const createTeamBodySchema = z.object({
  identifier: teamIdentifierSchema,
});
```

### GET /v1/teams

**Auth:** `deejaytools.teams.read`

**Purpose:** List caller's teams.

**Path params / Query params:** none

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "team_…",
      "user_id": "user_…",
      "identifier": "Team Alpha",
      "created_at": 1710000000000,
      "updated_at": 1710000000000
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:** none.

---

### POST /v1/teams

**Auth:** `deejaytools.teams.write`

**Purpose:** Create a team.

**Path params / Query params:** none

**Request body:** `createTeamBodySchema`

**Response:** **201** — team in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 409 | `conflict` | You already have a team with that name. | Unique `(user_id, identifier)` |
| 500 | `INTERNAL` | … | Other DB error |

---

### PATCH /v1/teams/:id

**Auth:** `deejaytools.teams.write`

**Purpose:** Rename a team.

**Path params:** `id`

**Query params:** none

**Request body:** `createTeamBodySchema`

**Response:** Updated team in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Team not found | |
| 409 | `conflict` | You already have a team with that name. | Duplicate identifier |

---

### DELETE /v1/teams/:id

**Auth:** `deejaytools.teams.write`

**Purpose:** Delete a team.

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** **204**

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Team not found | |

---

## `routers/managed_partnerships.py` — `/v1/managed-partnerships`

Schema:

```typescript
export const createManagedPartnershipBodySchema = z.object({
  leader_first_name: z.string().trim().min(1).max(100),
  leader_last_name: z.string().trim().min(1).max(100),
  follower_first_name: z.string().trim().min(1).max(100),
  follower_last_name: z.string().trim().min(1).max(100),
});
```

### GET /v1/managed-partnerships

**Auth:** `deejaytools.partnerships.read`

**Purpose:** List active managed partnerships for caller.

**Path params / Query params:** none

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "mp_…",
      "user_id": "user_…",
      "leader_first_name": "Ada",
      "leader_last_name": "Lovelace",
      "follower_first_name": "Bob",
      "follower_last_name": "Jones",
      "created_at": 1710000000000,
      "updated_at": 1710000000000
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:** none.

---

### POST /v1/managed-partnerships

**Auth:** `deejaytools.partnerships.write`

**Purpose:** Create a managed partnership.

**Path params / Query params:** none

**Request body:** `createManagedPartnershipBodySchema`

**Response:** **201** — partnership in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 500 | `INTERNAL` | … | Insert failed |

---

### PATCH /v1/managed-partnerships/:id

**Auth:** `deejaytools.partnerships.write`

**Purpose:** Update names on a managed partnership.

**Path params:** `id`

**Query params:** none

**Request body:** `createManagedPartnershipBodySchema`

**Response:** Updated partnership in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Managed partnership not found | Soft-deleted or not owned |
| 500 | `INTERNAL` | … | Update failed |

---

### DELETE /v1/managed-partnerships/:id

**Auth:** `deejaytools.partnerships.write`

**Purpose:** Soft-delete partnership and its songs. Their event submissions are deleted; after commit, a `trash` Drive job is enqueued for each submission's event copy ([DRIVE.md](./DRIVE.md#where-jobs-are-enqueued)).

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** **204**

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Managed partnership not found | |
| 409 | `MANAGED_PARTNERSHIP_IN_ACTIVE_CHECKIN` | This partnership has an active check-in… | Live queue in non-terminal session |
| 500 | `INTERNAL` | Failed to delete managed partnership | Transaction error |

---

## `routers/fx.py` — FX music

[ADR-0015](./decisions/ADR-0015-fx-music.md). A pool of FX songs for event staff, in categories, each kept tagged in Drive, and the FX an event's managers add to the event, copied into the event's Drive folder.

**Auth, the pool** (`/v1/fx/...`): `deejaytools.fx.read` / `deejaytools.fx.write` held through a role (an admin's) or granted on **any** event (`require_scope(..., any_event=True)`): every event's coordinators, DJs, Routines staff and event managers read; every event's managers add. Changing or removing a pool song is also limited to its uploader and admins (`403 FORBIDDEN` "Only its uploader or an admin may change it"). Shared categories: `deejaytools.fx-categories.write`, admins only.

**Categories** are shared, or one event's own (`event_id`), and top-level or a sub-category of one (`parent_id`, one level deep). A song's `category_id` names either a top-level category or a sub-category; on the wire it also carries `category_name` (the top-level one) and `subcategory_name` (null when directly in the category). Its tags carry `Walk-on - Judge` as the artist and its event copies go in `FX/Walk-on/Judge/` ([DRIVE.md](./DRIVE.md#fx-music)). Pool songs take shared categories only; a song uploaded for one event takes a shared one or that event's.

**Auth, an event's FX** (`/v1/events/:id/fx`): event-scoped, as the staff routes: `deejaytools.fx.read` on the event to list, `deejaytools.fx.write` on the event (its event managers, admins) to add, upload for the event only, and remove.

**Event-only FX** are uploaded to one event (`POST /v1/events/:id/fx/upload/chunk`) and never join the pool: `GET /v1/fx/songs` and the category counts leave them out, and the pool's song routes and `POST /v1/events/:id/fx` answer `404` for them.

A pool song on the wire:

```json
{
  "id": "…", "title": "Air Horn", "category_id": "…", "category_name": "Stingers", "subcategory_name": null,
  "original_filename": "horn.mp3", "mime_type": "audio/mpeg", "size_bytes": 81234, "ready": true,
  "uploaded_by_user_id": "user_2abc…", "uploaded_by_name": "Ada Lovelace",
  "editable": true, "event_count": 2,
  "created_at": 1710000000000, "updated_at": 1710000000000
}
```

An event's FX song on the wire:

```json
{
  "id": "…", "event_id": "…", "fx_song_id": "…", "title": "Air Horn",
  "category_name": "Stingers", "subcategory_name": null, "in_pool": true, "event_only": false,
  "added_by_user_id": "user_2abc…", "added_by_name": "Ada Lovelace",
  "copied": true, "folder_url": "https://drive.google.com/drive/folders/…",
  "created_at": 1710000000000
}
```

### GET /v1/fx/categories

**Auth:** `deejaytools.fx.read`, any event. **Response:** every shared category by name, each top-level one followed by its sub-categories: `id`, `name`, `parent_id`, `event_id` (null), `song_count` (live pool songs directly in it), `created_at`, `updated_at`.

### POST /v1/fx/categories

**Auth:** `deejaytools.fx-categories.write`. **Body:** `{ "name": string, "parent_id"?: string }`, name trimmed, 1-60 characters; with `parent_id`, a sub-category of that shared top-level category. **Response:** the category.

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | A sub-category cannot have sub-categories | `parent_id` names a sub-category |
| 404 | `NOT_FOUND` | Category not found | `parent_id` unknown, or an event's |
| 409 | `conflict` | A category with that name already exists there | Same name among its siblings, ignoring case |

### PATCH /v1/fx/categories/:id

**Auth:** as `POST`. **Body:** `{ "name": string }`. Renaming queues a `retag_fx_song` job for each of its pool songs and its sub-categories' pool songs, which re-tags their pool files with the new name. Events' copies stay as they are. Errors as `POST`, plus `404 NOT_FOUND` "Category not found".

### DELETE /v1/fx/categories/:id

**Auth:** as `POST`. Only an empty category: `409 conflict` "Delete its sub-categories first" while it has any, "Move or remove the category's songs first" while live pool songs are in it. Deleted songs in it keep their event copies, with no category.

### GET /v1/events/:id/fx/categories

**Auth:** `deejaytools.fx.read` on the event. **Response:** the event's own categories, as `GET /v1/fx/categories` lists the shared ones; `song_count` counts the event's own songs. **Errors:** `404` "Event not found".

### POST /v1/events/:id/fx/categories, PATCH/DELETE /v1/events/:id/fx/categories/:category_id

**Auth:** `deejaytools.fx.write` on the event (its event managers, admins). As the shared routes, for categories kept for this event only (the pool never sees them; deleted with the event); `parent_id` must be one of the event's top-level categories. Renaming re-tags nothing: songs already copied into the event's folder stay where they are. **Errors:** `404` "Category not found" for a category that is not the event's.

### GET /v1/fx/songs

**Auth:** `deejaytools.fx.read`, any event. **Query:** `category_id` (optional). **Response:** live pool songs, by category name then title. `editable` is whether the caller may change it; `ready` whether its tagged file is written yet.

### POST /v1/fx/songs/upload/chunk

**Auth:** `deejaytools.fx.write`, any event. **Body:** `multipart/form-data`, chunked as `POST /v1/songs/upload/chunk`: `upload_id` (UUID), `chunk_index`, `total_chunks` (1-30), `chunk` (at most 10 MB), optional `total_bytes` and `original_filename` on every chunk; the final chunk also needs `title` (trimmed, 1-120) and `category_id`. Non-final chunks answer `{ received: true, complete: false }`. The final chunk answers `{ received: true, complete: true, song }` with `song.ready` false; the file is stored by a `build_fx_song` Drive job and tagged by a `retag_fx_song` one ([DRIVE.md](./DRIVE.md#fx-music)). A resent chunk of a finished upload answers as before.

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | Invalid upload_id / Invalid chunk_index / Invalid total_chunks (max 30) / chunk_index out of range / Missing chunk field / Invalid total_bytes | A chunk field |
| 400 | `BAD_REQUEST` | Chunk exceeds 10 MB limit / File exceeds 100 MB limit | Size |
| 400 | `BAD_REQUEST` | title must be 1-120 characters / category_id is required | Final chunk |
| 400 | `BAD_REQUEST` | The uploaded file didn't arrive complete. Please retry the upload. | Assembled size ≠ `total_bytes` |
| 400 | `UNSUPPORTED_FORMAT` | That file doesn't look like a supported audio format. … | Magic bytes not recognised |
| 404 | `NOT_FOUND` | Category not found | Unknown `category_id` (final chunk) |
| 409 | `CHUNK_MISSING` / `UPLOAD_IN_PROGRESS` | … | As for routine uploads |
| 429 | `TOO_MANY_UPLOADS` | … | Three FX uploads already staged |

### POST /v1/events/:id/fx/upload/chunk

**Auth:** `deejaytools.fx.write` on the event. **Body:** as `POST /v1/fx/songs/upload/chunk`. The final chunk makes an FX song for this event only (`fx_songs.event_id`) and adds it to the event at once, answering `{ received: true, complete: true, fx }` with `fx.event_only` true and `fx.copied` false; it is stored, tagged into `<root>/FX/_event_only/` and copied into `<event>/FX/<category>/` by the same Drive jobs. **Errors:** as the pool upload, plus `404` "Event not found" (final chunk).

### PATCH /v1/fx/songs/:id

**Auth:** `deejaytools.fx.write`, any event; its uploader or an admin. **Body:** `{ "title"?: string, "category_id"?: string }`. A change queues a `retag_fx_song` job, which writes its tagged pool file again from the original. Events' copies stay as they are. **Errors:** `403` (not the uploader), `404` "FX song not found" (unknown or removed), `404` "Category not found".

### DELETE /v1/fx/songs/:id

**Auth:** as `PATCH`. Removes it from the pool (`deleted_at`) and queues `trash` jobs for its original and tagged file (those stored). Events it was added to keep their copies, shown with `in_pool: false`, until it is removed from each.

### GET /v1/events/:id/fx

**Auth:** `deejaytools.fx.read` on the event. **Response:** the event's FX songs (pool songs added to it and songs uploaded for it only, `event_only`), by category then title. `copied` is false and `folder_url` null until the Drive job has made the copy. **Errors:** `404 NOT_FOUND` "Event not found".

### POST /v1/events/:id/fx

**Auth:** `deejaytools.fx.write` on the event. **Body:** `{ "fx_song_id": string }`. Adds the song and queues its `place_event_fx` job, which copies its tagged file into `<event>/FX/<category>/`. Idempotent: a song already on the event is returned as it is. **Errors:** `404` "Event not found", `404` "FX song not found" (unknown or removed from the pool).

### DELETE /v1/events/:id/fx/:event_fx_id

**Auth:** as `POST`. Takes it off the event and queues a `trash` job for its copy. A song uploaded for this event only is removed too (`deleted_at`), with `trash` jobs for its original and tagged file. **Errors:** `404 NOT_FOUND` "Event FX song not found".

---

## `routers/dj_songs.py` — DJ song lists

ADR-0016. Each DJ and event manager at an event keeps a list of the songs they plan to play, by division, and sees which of them another person at the event also has. Matching is across the whole event (`mini_app_polis.music.match_level`: `exact`, `likely` or `possible`) and is worked out when a list is read.

**Auth:** `deejaytools.dj-songs.write` on the event (its DJs and event managers, admins through their role) for one's own list; `deejaytools.dj-songs.read` on the event (its event managers, admins) for `GET /v1/events/:id/dj-songs`. Every route answers 404 `Event not found` for an unknown event, after authorization.

**On behalf of a DJ:** every route about one's own list but `parse` takes the query parameter `on_behalf_of_user_id`, for admins only (`deejaytools.delegation.act` held through a role; 403 for anyone else, the event's managers included). It names whose list the request is about, one of the event's DJs or event managers (404 `Not a DJ or event manager at this event` otherwise), and "the caller's" below then means theirs. The activity feed says whose list an admin imported.

### POST /v1/events/:id/dj-songs/parse

```typescript
const parseBody = z.object({
  text: z.string().trim().min(1).max(2000000),
  filename: z.string().trim().max(300).nullable().optional(),
  format: z.string().trim().max(20).nullable().optional(), // vdj_m3u | m3u | csv | tsv | text
});
```

Reads a song list exported or copied from DJ software (`mini_app_polis.music.parse_playlist`): a VirtualDJ `.m3u` or `.csv` export, another `.m3u`, a CSV with title and artist columns, rows pasted from DJ software, or plain `Title - Artist` / `Title by Artist` lines. The format is detected from the text and `filename` unless `format` names one. Saves nothing.

**Response:** `{ format, entries: [{ line, raw, title, artist, remix, path }], unreadable: [{ line, text, reason }], skipped, notes }`. `skipped` counts placeholders (silence, dash-only rows); `notes` says when the order of title and artist was assumed.

**Errors:** 400 `VALIDATION_ERROR` for an invalid body or an unknown `format`.

### GET /v1/events/:id/dj-songs/mine

The caller's entries at the event, by division then position: `{ id, event_id, division, level, contest_type, round, heat, position, title, artist, remix, matches, own_matches, round_shared, created_at, updated_at }`. `matches` lists other people's entries at the event that may be the same song, as `{ level, text }`: only the match level and the other entry's song text (`Title (Remix) - Artist`), never who has it, its division or its file path. `own_matches` lists the caller's own other entries at the event that may be the same song, as `{ level, id, text, division, round, heat }`: a song planned twice, in the same list or another. `round_shared` is true when someone else at the event has songs for the same division (compared ignoring case) and round, whatever the heat; songs with no round count only against others with none.

### GET /v1/events/:id/dj-songs/check?title=&artist=

Whether a song is already on a list at the event, for the caller to know before planning it; saves nothing. `{ matches, own_matches }`, each as `GET .../mine` lists them, strongest first: other people's entries as `{ level, text }` only, and the caller's own with the division, round and heat. `artist` may be left out; a song with the same or nearly the same title is then a possible match. **Errors:** 400 `VALIDATION_ERROR` for a blank `title`.

### GET /v1/events/:id/dj-songs/round-shared?division=&round=

Whether someone else at the event has songs for a division and round, for the caller to know before adding some: `{ shared }`, as `round_shared` above and nothing about who or which songs. Without `round`, songs with no round. It stops nothing.

### POST /v1/events/:id/dj-songs/import/preview, PUT /v1/events/:id/dj-songs/import

```typescript
const importBody = z.object({
  division: z.string().trim().min(1).max(200).optional(), // of every song that names none
  level: z.string().trim().max(100).nullable().optional(),
  contest_type: z.string().trim().max(100).nullable().optional(),
  entries: z.array(z.object({
    division: z.string().trim().min(1).max(200).optional(),
    level: z.string().trim().max(100).optional(), // read with division
    contest_type: z.string().trim().max(100).optional(),
    round: z.enum(["prelims", "quarterfinals", "semifinals", "finals"]).nullable().optional(),
    heat: z.number().int().min(1).max(999).nullable().optional(),
    title: z.string().trim().min(1).max(300),
    artist: z.string().trim().max(300).optional(),
    remix: z.string().trim().max(200).optional(),
    raw: z.string().trim().max(4000).optional(),
    path: z.string().trim().max(1000).optional(),
  })).max(2000),
  fingerprint: z.string().trim().max(128).nullable().optional(),
  split: z.array(z.string().trim().min(1).max(64)).max(2000).optional(),
});
```

Each song says the division, round and heat it is for (heats are numbered within a round), so one import may cover several; a song that names no division takes the import's, and one or the other is required (400). `entries` is the caller's **whole** list, in order, for each round of a division it names (divisions are compared ignoring case); the division's other rounds, and divisions not named, are left alone. Those songs are reconciled with the caller's entries for the same rounds (the shared reconcile engine), as the preview shows below.

- **No round:** songs with `round: null` are a group like a round. The exception: an entry with no round whose song is imported for a round that has no entry for it is given that round (**moved**).
- **`round` left out** of any of a division's songs: the import is the division's whole list, every round of it. So is the import's own `division` with no songs, which empties that list.
- **Order:** the import's, or, when some of the division's rounds are left alone, round by round (prelims to finals, then songs with no round), each in its own order.

What happens to each entry and song:

- **Kept:** an entry whose identity matches (its file path when the list carries one, else its normalized title and artist as imported) keeps its id and its hand edits, as long as its line is unchanged. It takes the song's `round` and `heat`: one given another of either is counted as **moved** rather than kept, `null` clears it, and one not sent stays as it is. A song in several rounds keeps the entry of each.
- **Renamed:** the same file whose line changed (retitled in the DJ software), or, among what is left, a likely match on title and artist: it keeps its id and takes the imported values.
- **Added** and **removed:** the rest. Every entry takes the `level` and `contest_type` its division was first named with (empty is null).

The preview answers `{ fingerprint, counts: { kept, moved, renamed, added, removed }, moved: [{ id, from_round, from_heat, ...song }], renamed: [{ id, position, from: song, to: song, ambiguous }], added: [{ position, ...song }], removed: [{ id, ...song }], shared_rounds: [{ division, round }] }`, where `song` is `{ title, artist, remix, division, round, heat }` and `position` the song's place in `entries`, and changes nothing. `shared_rounds` are the rounds the import's songs go to that someone else has songs for; they do not stop the import. The import answers the caller's whole list at the event, as `GET .../mine`; sent with the preview's `fingerprint`, it is refused when any round it covers changed since (409 `conflict`). `split` names proposed renames to remove and add instead. The activity feed records the import's counts.

### POST /v1/events/:id/dj-songs

```typescript
const addBody = z.object({
  division: z.string().trim().min(1).max(200),
  level: z.string().trim().max(100).nullable().optional(),
  contest_type: z.string().trim().max(100).nullable().optional(),
  round: z.enum(["prelims", "quarterfinals", "semifinals", "finals"]).nullable().optional(),
  heat: z.number().int().min(1).max(999).nullable().optional(),
  title: z.string().trim().min(1).max(300),
  artist: z.string().trim().max(300).optional(),
  remix: z.string().trim().max(200).optional(),
});
```

Adds one song by hand at the end of the caller's list for the division. **Response:** `201`, the entry as `GET .../mine` lists it.

### PATCH /v1/events/:id/dj-songs/:entry_id, DELETE /v1/events/:id/dj-songs/:entry_id

Edits (the fields of `addBody`, all optional; an empty `level` or `contest_type`, or a null `round` or `heat`, clears it; another `division` puts the song at the end of that list) or removes one of the caller's own songs. Anyone else's song is 403 `Only its owner can change this song`, event managers' included, and an admin's unless `on_behalf_of_user_id` names its owner; an unknown entry is 404 `Song not found`. A hand edit keeps the entry's identity across re-imports. PATCH answers the entry as `GET .../mine` lists it; DELETE answers `{ deleted: true }`.

### GET /v1/events/:id/dj-songs

For the event's managers: `{ entries: [{ id, dj: { id, name }, division, level, contest_type, round, heat, position, title, artist, remix, updated_at }], matches: [{ level, a, b }], own_matches: [{ level, a, b }] }`. `entries` are every list at the event, by person, division and position; `matches` every pair of entries by different people that may be the same song, strongest first; `own_matches` the same for pairs on one person's own lists, a song planned twice. `name` is the person's display name, else their first and last name.

---

## `routers/event_song_submissions.py` — `/v1/event-song-submissions`

Schema:

```typescript
export const createEventSongSubmissionBodySchema = z.object({
  event_id: z.string().min(1),
  song_id: z.string().min(1),
  // Default false. True: the caller's own submission holding the entity's
  // slot is withdrawn and this song entered, in one transaction.
  replace: z.boolean().optional(),
});
```

### GET /v1/event-song-submissions

**Auth:** `deejaytools.submissions.read`

**Purpose:** List the caller's event song submissions, plus those of live songs the caller owns or shares as linked partner, whoever submitted them. Newest first. `can_withdraw` is `true` only for the submitter, the only caller `DELETE` accepts.

**Path params:** none

**Query params:**

```typescript
const listQuery = z.object({
  event_id: z.string().optional(),
});
```

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "ess_…",
      "event_id": "evt_…",
      "event_name": "RSC 2026",
      "event_start_date": "2026-03-01",
      "event_status": "upcoming",
      "song_id": "song_…",
      "song_label": "Ada Lovelace & Bob Jones · Classic · 2026 · Routine v01",
      "division": "Classic",
      "created_at": 1710000000000
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 500 | `INTERNAL` | … | Query failed |

---

### POST /v1/event-song-submissions

**Auth:** `deejaytools.submissions.write`

**Purpose:** Link a song the caller owns, or one shared with them as its linked partner, to an event. A deleted song cannot be submitted. Both partners fill the same entity slot; the caller who submits is the one who lists and withdraws the submission. On success a `copy` Drive job is enqueued to put the file in the event folder; an enqueue failure is reported to Sentry but does not fail the request ([DRIVE.md](./DRIVE.md#where-jobs-are-enqueued)).

**Path params / Query params:** none

**Request body:** `createEventSongSubmissionBodySchema`

**Response:** **201** — submission row in `data` (same shape as GET item, without `can_withdraw`).

**Divisions ([ADR-0018](decisions/ADR-0018-event-divisions.md)):** `division`, when sent, must be one of the event's divisions (`GET /v1/events/:id/divisions`), exactly as spelled. When it is not sent, the song's own division is used; an event that chose its divisions refuses a song whose division it does not run. With `division` Other, `other_division` (the division typed in, at most 100 characters) is required and stored; an Other song entered without an override takes the song's typed division. Every submission's wire shape carries `other_division` (null unless its division is Other), and its `song_label` reads the typed division. One entity has one song per division per event, an Other entry's typed division being its division for that rule.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | This event doesn't run `<division>`. Choose one of its divisions. | See Divisions above |
| 400 | `BAD_REQUEST` | other_division is required when the division is Other | |
| 404 | `NOT_FOUND` | Song not found | Deleted, or neither owned nor shared with the caller |
| 404 | `NOT_FOUND` | Event not found | |
| 409 | `conflict` | That song is already submitted to this event. | Unique violation |
| 409 | `ENTITY_SLOT_TAKEN` | This entity already has a song submitted for `<division>`. Remove it before adding another. | The entity already has a song in that division at the event (for Classic at The Open, in an overlapping round), and `replace` is not true or the caller did not submit it. `error.details.submission` is the submission holding the slot (the oldest when two do): `{ id, song_id, song_label, can_replace }`, `can_replace` true when the caller submitted it (every one of them, when two do) |
| 500 | `INTERNAL` | … | Insert failed |

**Replacing:** with `replace: true` and a slot held only by submissions the caller made, those submissions are withdrawn and the new one entered in the same transaction, under the slot's lock, so two replaces at once leave one submission. Each withdrawn submission's Drive copy is queued for trashing after the commit, as `DELETE` does, and the activity feed says a withdrawal and then a submission. A slot held by anyone else's submission (a linked partner's) is still 409: only who submitted a submission withdraws it.

---

### DELETE /v1/event-song-submissions/:id

**Auth:** `deejaytools.submissions.write`

**Purpose:** Remove caller's submission. If it had an event copy, a `trash` Drive job is enqueued for it after the delete ([DRIVE.md](./DRIVE.md#where-jobs-are-enqueued)).

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** **204**

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Event song submission not found | Not owned |
| 500 | `INTERNAL` | … | Delete failed |

---

## `routers/registration_reminders.py` — `/v1/registration-reminders`

The caller's own entries on events' registration lists with no music in yet, or that only nearly name them, for the notice on My Content.

### GET /v1/registration-reminders

**Auth:** `deejaytools.submissions.read`

**Purpose:** Tell a dancer an event's registration list names them but no song is in for that entry, with the song of theirs they likely mean to send; and let them confirm an entry whose spelling of a name is off.

**Path params / Query params / Request body:** none

**Response:**

```json
{
  "data": [
    {
      "registration_id": "…",
      "event_id": "…",
      "event_name": "The Open 2026",
      "event_start_date": "2026-11-26",
      "event_status": "upcoming",
      "division": "Classic (NASDE)",
      "dancer_1": "Ada Lovelace",
      "dancer_2": "Kris Wallace",
      "match": "possible",
      "partnership_label": "Ada Lovelace & Kristen Wallace",
      "has_music": false,
      "song": {
        "song_id": "…",
        "match": "strong",
        "song_label": "Ada Lovelace & Kristen Wallace Classic 2026 Routine v01",
        "partnership_label": "Ada Lovelace & Kristen Wallace",
        "division": "Classic",
        "season_year": "2026",
        "added_at": 1794000000000,
        "same_division": true,
        "submitted_this_season": ["DCSX 2026"]
      }
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

By event start date, then list order. The caller's pairs are: the caller with a partner in their address book, the owner of a partner row linked to the caller (with that row's names), one of their managed partnerships, and the names of one of their own or shared songs, each with the partnership label its songs carry (`partnership_label`). Names compare with case, accents and spacing ignored. An entry is the caller's:

- `exact`: its dancers are exactly one of the caller's pairs, in either order, or it is linked (`linked_label`) to one of their labels. Left out once music is in: a song submitted to the event names its dancers exactly, or carries its linked label.
- `possible`: one name is exact and the other close (a typo, or a shortened first name such as "Kris" for "Kristen"), as the admin's look-alike match has it. One shared name alone is never a match. Shown until the caller confirms (`POST …/:id/confirm`) or dismisses it; `has_music` is true when that partnership already has a song in the event, so confirming settles it.

Left out: events that are completed; entries scratched, handled, or linked to a label that is not the caller's; entries the caller dismissed (`POST …/:id/dismiss`).

`song` is the caller's best strong candidate not yet submitted to the event, ranked as `GET /v1/admin/events/:id/registrations/songs-on-file` ranks them (for a linked or possible entry, by its pair's own names), or `null` when they have none on file or music is already in. Never anyone else's song.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 500 | `INTERNAL` | … | Query failed |

---

### POST /v1/registration-reminders/:id/confirm

**Auth:** `deejaytools.submissions.write`

**Purpose:** "That's me": the caller says a `possible` entry is theirs. It is linked to their `partnership_label` (`event_registrations.linked_label`), as an admin's link on the Registrations page would, so their music counts for it there and on the event page.

**Path params:** `id` — registration entry id

**Request body:** none

**Response:** **204**

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | No possible registration match to confirm | Not one of the caller's `possible` reminders (an exact one, someone else's, or an unknown id) |
| 500 | `INTERNAL` | … | Write failed |

---

### POST /v1/registration-reminders/:id/dismiss

**Auth:** `deejaytools.submissions.write`

**Purpose:** "Not me": the caller says the entry is not theirs, and their reminders leave it out from then on (stored in `registration_reminder_dismissals`). Other people's reminders are unaffected. Idempotent.

**Path params:** `id` — registration entry id

**Request body:** none

**Response:** **204**

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Registration not found | Unknown id |
| 500 | `INTERNAL` | … | Write failed |

---

## `routers/songs.py`, `routers/song_uploads.py` — `/v1/songs`

Schemas:

```typescript
const listQuery = z.object({
  partner_id: z.string().optional(),
});

const createBody = z.object({
  partner_id: z.string().optional(),
  display_name: z.string().optional(),
  original_filename: z.string().optional(),
  division: z.string().min(1, "division is required"),
  routine_name: z.string().nullable().optional(),
  personal_descriptor: z.string().nullable().optional(),
  season_year: z.string().optional(),
});

const patchBody = z.object({
  partner_id: z.string().nullable().optional(),
  display_name: z.string().optional(),
  original_filename: z.string().nullable().optional(),
  division: z.string().nullable().optional(),
  routine_name: z.string().nullable().optional(),
  personal_descriptor: z.string().nullable().optional(),
  season_year: z.string().nullable().optional(),
});
```

Song object in responses:

```json
{
  "id": "song_…",
  "user_id": "user_…",
  "partner_id": "part_…",
  "display_name": "Our Routine",
  "original_filename": "routine.mp3",
  "drive_file_id": "1abc…",
  "drive_folder_id": "folder_…",
  "processed_filename": "Ada_Bob_Classic_2026_Routine_v01.mp3",
  "division": "Classic",
  "routine_name": "Routine",
  "personal_descriptor": null,
  "season_year": "2026",
  "is_legacy": false,
  "created_at": 1710000000000,
  "updated_at": 1710000000000,
  "partner_first_name": "Bob",
  "partner_last_name": "Jones",
  "partner_kind": "partner",
  "managed_partnership_id": null,
  "managed_leader_first_name": null,
  "managed_leader_last_name": null,
  "managed_follower_first_name": null,
  "managed_follower_last_name": null,
  "partnership_label": "Ada Lovelace & Bob Jones",
  "shared_with_me": false
}
```

The partner and `managed_*` name fields are filled only where the route joins them, and are `null` otherwise: `GET /v1/songs` joins both; the single-song routes join the partner only, so their `managed_*` names are `null` even when `managed_partnership_id` is set. `partnership_label` is who the song is for, ready to show (the managed partnership's leader & follower, a placeholder partner's own name, or owner and partner, leader first); it is computed by `GET /v1/songs` only, `null` elsewhere and for a song with neither a partner nor a managed partnership.

`shared_with_me` is true when the caller is not the song's owner but its
partner: the song's `partner_id` names a row in the owner's address book whose
`linked_user_id` is the caller's account. Such a partner may read the song,
submit it to events and check it in; only the owner may change or delete it.
It is false on every song the caller owns, and on routes that do not compute
it.

### GET /v1/songs

**Auth:** `deejaytools.songs.read`

**Purpose:** List caller's non-deleted songs, and non-deleted songs shared with the caller as the song's linked partner (`shared_with_me: true`). Each song carries `audio_check` for the caller's own songs, and for every song when the caller's roles hold `deejaytools.audio-checks.read` (admins); null otherwise, including on a song shared with the caller ([Audio checks](#audio-checks-on-song-reads)).

**Path params:** none

**Query params:** `listQuery` — optional `partner_id`: one of the caller's own partners; with it, only the caller's own songs with that partner

**Request body:** none

**Response:** Array of song objects in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid query |

---

### POST /v1/songs

**Auth:** `deejaytools.songs.write`

**Purpose:** Create a song metadata row without file upload (legacy path; prefer chunked upload).

**Path params / Query params:** none

**Request body:** `createBody`. `partner_id` is required: every song is for a partner (a real one or a solo, team or other placeholder) or a managed partnership. With `division` Other, `other_division` (the division typed in) is required ([ADR-0018](decisions/ADR-0018-event-divisions.md)).

**Response:** **201** — song in `data` (Drive fields null). Every song on the wire carries `other_division`: the typed division when `division` is Other, else null.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | A song needs a partner or a managed partnership | `partner_id` missing or empty |
| 400 | `BAD_REQUEST` | Partner not found or does not belong to you | Invalid `partner_id` |

---

### GET /v1/songs/:id

**Auth:** `deejaytools.songs.read`

**Purpose:** Fetch one owned song, or one shared with the caller as its linked partner (`shared_with_me: true`). Each song carries `audio_check` for the caller's own songs, and for every song when the caller's roles hold `deejaytools.audio-checks.read` (admins); null otherwise, including on a song shared with the caller ([Audio checks](#audio-checks-on-song-reads)).

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** Song object in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Song not found | Neither owned nor shared with the caller, or soft-deleted |

---

### PATCH /v1/songs/:id

**Auth:** `deejaytools.songs.write`

**Purpose:** Update song metadata. Owner only: a linked partner gets 404.

**Path params:** `id`

**Query params:** none

**Request body:** `patchBody`. Sending `division` or `other_division` sets the typed division: required when the division is (or stays) Other, dropped for any other division. `partner_id` null or empty is refused unless the song is a managed partnership's: a song keeps a partner. The file is not renamed.

**Response:** Updated song in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Song not found | |
| 400 | `BAD_REQUEST` | Partner not found or does not belong to you | |
| 400 | `BAD_REQUEST` | A song needs a partner or a managed partnership | `partner_id` null or empty on a song with no managed partnership; nothing changes |

---

### DELETE /v1/songs/:id

**Auth:** `deejaytools.songs.write`

**Purpose:** Soft-delete song and remove event submissions. Owner only: a linked partner gets 404. The song's own Drive file is moved to `_deprecated` inline (best-effort; failure is logged and ignored), and after commit a `trash` Drive job is enqueued for each submission's event copy ([DRIVE.md](./DRIVE.md#song-deletion)).

**Path params:** `id`

**Query params:** none

**Request body:** none

**Response:** **204**

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Song not found | |
| 409 | `SONG_IN_ACTIVE_CHECKIN` | This song is referenced by an active check-in… | Live queue in non-terminal session |
| 500 | `INTERNAL` | Failed to delete song | Transaction error |

---

### POST /v1/songs/upload/chunk

**Auth:** `deejaytools.songs.write`. `on_behalf_of_user_id` also needs `deejaytools.delegation.act`: through a role (admins, for anyone, `event_id` not needed), or granted on the event `event_id` names (its Routines staff or event manager), and then only for a person connected to that event (as for `POST /v1/checkins`); for anyone else they get 403. Checked on every chunk

**Purpose:** Chunked upload. The song row is created when the final chunk arrives and returned at once; tagging, the Drive upload and the row's Drive fields happen in the background afterwards, staged in `song_uploads` ([ADR-0001](decisions/ADR-0001-durable-song-builds.md)). A failed build is retried; a song nothing references yet is deleted again instead. The song's `season_year` is the upload's season by its **UTC** date: it rolls over at 00:00 UTC on October 1 ([ADR-0011](decisions/ADR-0011-season-year-rolls-over-october-1.md)). Staging, filename construction and the background steps are specified in [DRIVE.md](./DRIVE.md#upload-pipeline).

**Path params / Query params:** none

**Request body:** `multipart/form-data` (no Zod schema — validated manually):

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `chunk` | File | yes | Max 10 MB per chunk |
| `upload_id` | UUID string | yes | Groups chunks |
| `chunk_index` | integer | yes | 0-based |
| `total_chunks` | integer | yes | 1–30 |
| `total_bytes` | integer | no | The size in bytes of the file the dancer picked. When sent, the final chunk's assembled file must be exactly this size, or nothing is saved. Send the same value on every chunk |
| `original_filename` | string | no | Defaults to `"song.mp3"` when omitted or empty |
| `mime_type` | string | no | Ignored. The format comes from the assembled file's magic bytes |
| `division` | string | yes | One of `GET /v1/divisions` (400 `<division> is not a division`); with `submit_to_event`, one of the event's divisions instead, checked on the final chunk ([ADR-0018](decisions/ADR-0018-event-divisions.md)). One of the event's own divisions makes the song an Other song typed as that division, entered in the event under the division itself |
| `other_division` | string | with Other | The division, typed in, at most 100 characters: names the processed file and its tags; the file goes in the Other folder |
| `partner_id` | string | portal: empty | XOR with `managed_partnership_id` |
| `managed_partnership_id` | string | optional | |
| `routine_name` | string | optional | |
| `personal_descriptor` | string | optional | |
| `on_behalf_of_user_id` | string | admin, or event DJ / event manager | Target owner |
| `event_id` | string | staff on behalf | The event an upload on behalf is for: the delegation is decided on it ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)). Needed by the event's Routines staff or event manager, optional for an admin; not stored, and ignored without `on_behalf_of_user_id` |
| `entity_type` | `team` \| `other` | portal uploads | Creates placeholder partner. Any other non-empty value, including `solo`, is rejected with `Invalid entity_type` (the handler's solo branch is unreachable) |
| `entity_name` | string | `other` / optional solo | |
| `team_id` | string | team uploads | Must own team |
| `submit_to_event` | `"true"` | optional | With `on_behalf_of_user_id` and `event_id`: also submits the song to that event in the same request, the dancer as submitter and the caller as uploader, with the song's own division (no override, unless it is one of the event's own) and `round` if sent. `partner_id`, if sent, must be one of the dancer's partners of kind `partner` (`GET /v1/events/:id/people/:user_id/partners`). Not for portal uploads |
| `replace` | `"true"` / `"false"` | optional | With `submit_to_event`: when the entity's slot is held only by submissions the dancer made, withdraw them and enter the new song in the same transaction (as `replace` on `POST /v1/event-song-submissions`). Default false |
| `ai_detection_opt_out` | `"true"` \| `"false"` | optional | The AI detection choice ([ADR-0019](decisions/ADR-0019-audio-checks.md)): `"true"` opts this upload out of SH Labs, `"false"` sends it. Left out, the file is never sent, as for songs uploaded before the choice was offered. Anything else: 400 `ai_detection_opt_out must be true or false`. Stored on the song; not changeable later |
| `round` | `prelims_and_finals` \| `prelims_only` \| `finals_only` | optional | Only with `submit_to_event`: the rounds the entry is for, as `POST /v1/event-song-submissions` takes them. Default `prelims_and_finals`; the others only for `Classic` at The Open. Stored only when sent |

**Response (non-final chunk):**

```json
{ "data": { "received": true, "complete": false }, "meta": { "version": "…", "count": 1, "total": 1 } }
```

**Response (final chunk):**

```json
{
  "data": {
    "received": true,
    "complete": true,
    "song": { },
    "submission": { }
  },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Retries:** resending a chunk with the same `upload_id` and `chunk_index` is safe. A staged chunk is overwritten. Once the final chunk has made the song, for the 2-hour staging TTL, the final chunk resent answers the final-chunk response again with the same song (and submission), as it stands now, and saves nothing; an earlier chunk resent answers the non-final response and is not staged. A request the client dropped mid-body stages nothing and is answered `499 CLIENT_CLOSED_REQUEST`.

`submission` is there only with `submit_to_event`: the submission as `POST /v1/event-song-submissions` answers it. Its Drive copy follows once the song's build has a file.

In this response `processed_filename`, `season_year`, `drive_file_id` and `drive_folder_id` are always null, and the partner name fields are null. They are filled in when the background build finishes; poll `GET /v1/songs/:id` (it 404s if the build failed and the unreferenced row was removed).

**Errors:** listed in the order the handler checks them. The first group applies to every chunk; the rest only to the final chunk.

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | Invalid upload_id | Not a UUID (any case) |
| 400 | `BAD_REQUEST` | division is required | Missing or blank |
| 400 | `BAD_REQUEST` | Invalid chunk_index | Not an integer ≥ 0 after JavaScript `Number()` (so `""` → 0 is accepted) |
| 400 | `BAD_REQUEST` | Invalid total_chunks (max 30) | Not an integer in 1–30 |
| 400 | `BAD_REQUEST` | chunk_index out of range | `chunk_index >= total_chunks` |
| 400 | `BAD_REQUEST` | Missing chunk field | `chunk` absent or not a file |
| 400 | `BAD_REQUEST` | Invalid total_bytes | `total_bytes` sent but not a non-negative integer (digits only; empty is refused) |
| 400 | `BAD_REQUEST` | submit_to_event needs on_behalf_of_user_id and event_id | `submit_to_event` without either |
| 400 | `BAD_REQUEST` | round needs submit_to_event | `round` without `submit_to_event` |
| 400 | `BAD_REQUEST` | replace must be true or false | `replace` sent as anything else |
| 400 | `BAD_REQUEST` | Invalid round | `round` not one of the three |
| 400 | `BAD_REQUEST` | Round selection is only available for the Classic division | A round other than `prelims_and_finals` for another division |
| 403 | `FORBIDDEN` | Admin access required | `on_behalf_of_user_id` without `deejaytools.delegation.act` through a role or on `event_id`'s event (a DJ without `event_id` included), or for a person not connected to that event |
| 400 | `BAD_REQUEST` | Chunk exceeds 10 MB limit | Chunk > 10 MiB |
| 400 | `BAD_REQUEST` | File exceeds 100 MB limit | A chunk other than the last whose size × (`total_chunks` − 1), plus the last chunk's byte at least, is over 110 MiB: chunks before the last are all one size, so the file would be. Refused before the chunk is staged; anything already staged for the upload is removed |
| 409 | `UPLOAD_IN_PROGRESS` | This upload's final chunk is still being processed. Please retry. | A chunk resent while another request is still assembling the upload's final chunk, after waiting up to 30 s for it. Retry it: once that finishes, the resend gets the finished answer |
| 429 | `TOO_MANY_UPLOADS` | You have 3 uploads in progress. Finish or wait for one before starting another. | First chunk of a new upload while the caller already has 3 uploads staged (counted per caller, also when uploading on behalf) |
| 400 | `BAD_REQUEST` | File exceeds 100 MB limit | Any chunk that takes the upload's staged chunks past 110 MiB; the staged chunks are removed |
| 400 | `BAD_REQUEST` | Portal uploads cannot specify partner_id or managed_partnership_id | Final chunk: `entity_type` with a partner field |
| 400 | `BAD_REQUEST` | Invalid entity_type | Not `team` / `other` |
| 400 | `BAD_REQUEST` | Target user not found | On-behalf user missing |
| 400 | `BAD_REQUEST` | team_id is required for team uploads | |
| 400 | `BAD_REQUEST` | Team not found | Not the effective user's team |
| 400 | `BAD_REQUEST` | entity_name is required for other uploads | |
| 400 | `BAD_REQUEST` | User not found / Set your name on My Profile or provide entity_name | Unreachable today (solo branch; `solo` is rejected earlier) |
| 400 | `BAD_REQUEST` | Specify either partner_id or managed_partnership_id, not both | |
| 400 | `BAD_REQUEST` | Managed partnership not found or does not belong to you | |
| 400 | `BAD_REQUEST` | Partner not found or does not belong to you | |
| 400 | `BAD_REQUEST` | A song needs a partner or a managed partnership | Final chunk: no `entity_type`, `partner_id` or `managed_partnership_id`, also uploading on behalf; nothing is saved |
| 400 | `BAD_REQUEST` | submit_to_event is not available for portal uploads | `submit_to_event` with `entity_type` (checked before the partner fields) |
| 400 | `BAD_REQUEST` | Partner is not on the dancer's partner list | `submit_to_event`: the partner is the dancer's but not of kind `partner` |
| 404 | `NOT_FOUND` | Event not found | `submit_to_event`: unknown `event_id` |
| 400 | `BAD_REQUEST` | Round selection is only available for The Open | `submit_to_event`: a round other than `prelims_and_finals` at another event |
| 409 | `ENTITY_SLOT_TAKEN` | This entity already has a song submitted for … | `submit_to_event`: the entity already has a song in that division at the event, in a round that overlaps, and the form's `replace` is not `true` or the dancer did not submit it. `error.details.submission` as for `POST /v1/event-song-submissions`, `can_replace` for the dancer. With `replace=true` and `can_replace`, the dancer's submission is withdrawn and the new song entered in the same transaction. Nothing is saved on the 409 |
| 500 | `CHUNK_ERROR` | Failed to read uploaded chunks | Upload directory can't be listed (directory is left in place) |
| 409 | `CHUNK_MISSING` | Expected N chunks but only received M. Please retry the upload. | Chunk count ≠ `total_chunks` |
| 400 | `BAD_REQUEST` | The uploaded file didn't arrive complete. Please retry the upload. | `total_bytes` sent and the assembled file's size differs: a chunk was cut short on the way in. No song, upload or submission is saved, no build starts, and the staged chunks are removed |
| 400 | `BAD_REQUEST` | File exceeds 100 MB limit | Assembled size > 110 MiB |
| 400 | `UNSUPPORTED_FORMAT` | That file doesn't look like a supported audio format. Please upload an MP3, WAV, FLAC, or M4A. | Magic-byte check |
| 500 | `INTERNAL` | … | Unhandled error (e.g. song insert) |

Also from global middleware: `413 payload_too_large` for a request body over 11 MiB, `429 too_many_requests`, and the shared auth rows.

**Timeout:** 300 s (upload path).

---

## `routers/feedback.py` — `/v1/feedback`

### POST /v1/feedback

**Auth:** public. A bearer token is read, never required: when it verifies, the sender's user id is kept with the feedback; no token or a bad one is anonymous.

**Purpose:** Submit site feedback. It is saved to `site_feedback` first, then emailed through Brevo when `BREVO_API_KEY`, `FEEDBACK_FROM_EMAIL` and `FEEDBACK_TO_EMAIL` are all set. The email names a signed-in sender by their name and email from `users`, with the user id after them (just the id when no such user is on file).

**Path params / Query params:** none

**Request body:**

```typescript
const feedbackBodySchema = z
  .object({
    type: z.enum(["bug", "feature", "general"]),
    subject: z.string().min(1).max(255),
    message: z.string().min(1).max(20_000),
    contactName: z.preprocess(
      (v) => (v === "" || v === undefined || v === null ? undefined : v),
      z.string().max(255).optional(),
    ),
    contactEmail: z.preprocess(
      (v) => (v === "" || v === undefined || v === null ? undefined : v),
      z.string().email().optional(),
    ),
    screenshot: z.string().max(3 * 1024 * 1024).optional(),
  })
  .superRefine((val, ctx) => {
    const s = val.screenshot;
    if (s !== undefined && s.length > 0 && !DATA_URL_PREFIX.test(s)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["screenshot"],
        message: "Screenshot must be a PNG or JPEG data URL",
      });
    }
  });
```

(`DATA_URL_PREFIX = /^data:image\/(png|jpeg);base64,/i`)

**Response:** **201** — `{ "data": null, "meta": { … } }`

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body / screenshot format |

Accepted once saved. If Brevo refuses the email, cannot be reached, or does not answer within the call's 10 s timeout, the feedback is still **201**: the row stays `pending` and the scheduler retries it with backoff (`services/feedback_delivery.py`), up to 10 tries, then marks it `failed` and reports a fault. If `BREVO_API_KEY` or either feedback address is unset, feedback is saved, not emailed, and **201** still returned; it is emailed once both are set. Production refuses to start without both addresses.

---

## Divisions — `/v1/divisions`

### GET /v1/divisions

**Auth:** public

**Purpose:** The shared divisions, in their display groups and flat in the same order, from `DIVISION_GROUPS` in `src/api_deejaytools/domain.py` (the single source of truth). These are the choices for uploading a song. Other is last: choosing it means typing the division (`other_division`), which names the file and its tags ([ADR-0018](decisions/ADR-0018-event-divisions.md)). An event's own list is `GET /v1/events/:id/divisions`.

**Path params / Query params:** none

**Request body:** none

**Response:** **200**

```json
{
  "data": {
    "groups": [["Classic", "Showcase", "…"], ["ProAm LeaderAm", "…"]],
    "divisions": ["Classic", "Showcase", "…"]
  },
  "meta": { "version": "v1", "count": 1, "total": 1 }
}
```

**Errors:** none of its own.

---

## Event divisions — `/v1/events/:id/divisions` (`routers/event_divisions.py`)

The divisions an event runs ([ADR-0018](decisions/ADR-0018-event-divisions.md)): the shared divisions it chose, in the shared list's groups and order, then its own in the order they were added, then Other. An event that chose none runs the whole shared list. They are what song submissions, admin moves, staff uploads submitted to the event, session divisions and the event's entry list use (`event_divisions.load_event_divisions`, the single definition).

### GET /v1/events/:id/divisions

**Auth:** public

**Purpose:** The event's divisions, for the submission, check-in and session pickers.

**Path params:** `id`

**Response:** **200**

```json
{
  "data": {
    "groups": [["Classic", "Showcase"], ["Masters"], ["Pro Showcase"], ["Other"]],
    "divisions": ["Classic", "Showcase", "Masters", "Pro Showcase", "Other"],
    "shared": ["Classic", "Showcase", "Masters"],
    "own": ["Pro Showcase"],
    "chosen": true
  },
  "meta": { "version": "v1", "count": 1, "total": 1 }
}
```

`chosen` false: `shared` is the whole shared list (Other aside) and `own` is empty.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Event not found | Unknown id |

### PUT /v1/events/:id/divisions

**Auth:** `deejaytools.events.write` on the event: held through a role (an admin's, on any event) or granted on the event (its event manager). Not its DJs or coordinators.

**Purpose:** Replace the shared divisions the event runs and its own. Both empty: the whole shared list again. Other is always offered and is never sent. The event's sessions follow the change: a division taken away goes from each of them, one added comes to each as `standard` (after the divisions the session has), and one kept keeps its state and run limit in every session. Sessions that are over (completed by the clock) or cancelled are left as they ran. The event's sessions are locked first, as a check-in locks its session, so a check-in made meanwhile either lands before the in-use check (and is counted) or after the change (and is refused).

**Request body:**

```typescript
const putEventDivisionsBody = z.object({
  shared: z.array(z.string()), // names from GET /v1/divisions, Other aside
  own: z.array(z.string()),    // in order; not a shared name (case ignored), at most 100 characters each, at most 50
});
```

**Response:** **200** — the event's divisions, as `GET`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `BAD_REQUEST` | Other is always offered; do not send it | `Other` in `shared` |
| 400 | `BAD_REQUEST` | `<name>` is not a shared division | Unknown name in `shared` |
| 400 | `BAD_REQUEST` | `<name>` is already a shared division; choose it from the list | An `own` name that is a shared one (or Other), case ignored |
| 400 | `BAD_REQUEST` | An event's own division needs a name / `<name>` is listed twice / Division names are at most 100 characters | |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 409 | `DIVISION_IN_USE` | Still in use, so they can't be removed: `<name>` (song submissions, check-ins, runs); …. Then, only for what can be moved or withdrawn: Move or withdraw those entries (song submissions) and check-ins first. | A division the change takes away is the division one of the event's submissions counts as, or is used by one of its sessions' check-ins or runs. A session listing it does not count |

---

## `routers/admin_checkins.py` — `/v1/admin/checkins`

### POST /v1/admin/checkins

**Auth:** `deejaytools.testdata.write`

**Purpose:** Inject synthetic test check-in (stub user/partner/pair/song).

**Path params / Query params:** none

**Request body:**

```typescript
const injectBody = z.object({
  sessionId: z.string().min(1),
  divisionName: z.string().min(1),
  leaderFirstName: z.string().min(1),
  leaderLastName: z.string().min(1),
  followerFirstName: z.string().min(1),
  followerLastName: z.string().min(1),
  notes: z.string().nullish(),
});
```

**Response:** **201**

```json
{
  "data": {
    "id": "chk_…",
    "sessionId": "sess_…",
    "divisionName": "Classic",
    "initialQueue": "priority",
    "pair": {
      "id": "pair_…",
      "partner_b_id": "part_…",
      "display_name": "Leader Name & Follower Name"
    }
  },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Session not found | |
| 400 | `BAD_REQUEST` | … | Admission / division errors |
| 409 | `conflict` | This entity already has a live queue entry… / Check-in conflicted… | |

Bypasses check-in time window.

---

### GET /v1/admin/checkins/test

**Auth:** `deejaytools.testdata.read`

**Purpose:** List synthetic test injections (`admin-injected-*@test.local` users).

**Path params / Query params:** none

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "pair_id": "pair_…",
      "created_at": 1710000000000,
      "leader_name": "Test Leader",
      "follower_name": "Test Follower",
      "session_id": "sess_…",
      "session_name": "Saturday AM",
      "division_name": "Classic",
      "queue_status": "priority",
      "position": 1
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

`queue_status`: `active` | `priority` | `non_priority` | `off_queue`

**Errors:** none.

---

### DELETE /v1/admin/checkins/test

**Auth:** `deejaytools.testdata.write`

**Purpose:** Hard-delete synthetic test injection data: all of it, or one session's.

**Query params:** `session_id` (optional) — only the injections checked in to this session, so callers working on different sessions do not delete each other's.

**Request body:** none

**Response:**

```json
{ "data": { "deleted": 3 }, "meta": { "version": "…", "count": 1, "total": 1 } }
```

(`deleted` = count of synthetic users removed)

**Errors:** 400 when `session_id` is empty. 0 deletions is valid.

---

### Audio checks on song reads

[ADR-0019](decisions/ADR-0019-audio-checks.md), [AUDIO-CHECKS.md](AUDIO-CHECKS.md). `audio_check` is the song's check against the music standard, judged when read, so a new standard applies to every stored song at once. Event staff never see it, and no other song route carries it (null):

| Field | Meaning |
|-------|---------|
| `status` | `pending` (not checked yet: a new upload is checked as soon as its background build records it), `checked`, or `error` (the file could not be measured) |
| `checked_at`, `error` | When it was checked; why it could not be measured |
| `standard_version` | The standard the results were judged against |
| `format_id`, `flagged` | The standard's format, if known; how many rules flag the file |
| `rules[]` | Each rule that applies: `rule_id`, `label`, `status` (`pass`, `flag`, `unmeasured`), `severity`, `check`, `measured`, and the standard's `value`, `tolerance` and `unit` |
| `measurements` | What was measured, as measured |
| `ai` | SH Labs' AI detection as it reported it: `status` (`checked`, `opted_out`, `not_asked`, `not_configured`, `error`), `response`, `error`. Information, never a flag |
| `waveform_peaks` | The song's waveform, to draw: `DEEJAYTOOLS_WAVEFORM_PEAKS` numbers (fewer for a very short file), each from 0 to 1, the loudest sample of one equal stretch of the song in play order, as a fraction of full scale and not normalised. Computed when the song is measured ([AUDIO-CHECKS.md](AUDIO-CHECKS.md#waveforms)). Null when it has none yet (not checked, measured before waveforms were kept and not yet filled in, or unreadable): draw nothing. Null on a Check a song answer |
| `waveform_rms` | The body of the same waveform: as many numbers as `waveform_peaks`, each the RMS level of the same stretch, 0 to 1, linear as a fraction of full scale (not normalised, not in dB). Null when it has none yet (measured before RMS was kept and not yet redone, or unreadable), so a client draws peaks alone. Null on a Check a song answer |
| `recheck_after` | When the song can be checked again ([POST /v1/audio-checks/songs/{id}](#post-v1audio-checkssongsid)), epoch ms: its last check plus `DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS`. Null when not checked yet, and on a Check a song answer |

---

## `routers/admin_songs.py` — `/v1/admin/songs`

### GET /v1/admin/songs

**Auth:** `deejaytools.library.read`

**Purpose:** Searchable directory of all songs. With `deejaytools.audio-checks.read` (the admin role's), every song carries `audio_check`; without it, only the caller's own songs do ([Audio checks](#audio-checks-on-song-reads)).

**Path params:** none

**Query params:**

```typescript
const listQuery = z.object({
  q: z.string().optional(),
  include_deleted: z.enum(["true", "false"]).optional(),
});
```

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "song_…",
      "song_label": "Ada Lovelace & Bob Jones · Classic · 2026 · Routine v01",
      "display_name": "Routine",
      "division": "Classic",
      "routine_name": "Routine",
      "personal_descriptor": null,
      "season_year": "2026",
      "is_legacy": false,
      "created_at": 1710000000000,
      "deleted_at": null,
      "owner": {
        "id": "user_…",
        "email": "dancer@example.com",
        "full_name": "Ada Lovelace"
      },
      "partner": {
        "id": "part_…",
        "full_name": "Bob Jones",
        "linked_user_email": null
      }
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid query |

---

## `routers/admin_drive_jobs.py` — `/v1/admin/drive-jobs`

Operator view of the `drive_jobs` queue: the background Drive copy / rename /
deprecate work. What the jobs do, when they are enqueued, and the state machine
are in [DRIVE.md](./DRIVE.md#drive_jobs-queue). Table: [`drive_jobs`](./SCHEMA.md#drive_jobs).

`GET /` and `GET /summary` are both registered; `/summary` is a static segment and
matches before the list route would ever see it.

### GET /v1/admin/drive-jobs/summary

**Auth:** `deejaytools.drivejobs.read`

**Purpose:** Queue health in one call — job counts by status, plus how many
submissions still have no event copy.

**Path params / Query params:** none

**Request body:** none

**Response:** **200**

```json
{
  "data": {
    "by_status": { "pending": 2, "done": 140, "failed": 1 },
    "submissions_without_copy": 3
  },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

- `by_status` has a key only for statuses with at least one row (an empty table
  gives `{}`); counts are integers.
- `submissions_without_copy` counts every `event_song_submissions` row with a null
  `drive_copy_file_id`, including ones whose copy is legitimately skipped (song
  with no Drive file).

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 500 | `INTERNAL` | Internal server error | Query failed |

---

### GET /v1/admin/drive-jobs

**Auth:** `deejaytools.drivejobs.read`

**Purpose:** Recent jobs, most recently updated first, with the last error.

**Path params:** none

**Query params:**

```typescript
const listQuery = z.object({
  status: z.enum(["pending", "running", "done", "failed"]).optional(),
  limit: z.coerce.number().int().min(1).max(200).default(50),
});
```

**Request body:** none

**Response:** **200**

```json
{
  "data": [
    {
      "id": "6f1c…",
      "kind": "copy",
      "status": "failed",
      "attempts": 10,
      "last_error": "Google Drive environment variables are not configured",
      "next_attempt_at": 1759360000000,
      "created_at": 1759349000000,
      "updated_at": 1759358200000,
      "submission_id": "sub_…",
      "file_id": null,
      "event_id": null,
      "user_id": null,
      "event_name": "Swingtacular 2027"
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

- Ordered by `updated_at` descending, then truncated to `limit`.
- `kind` is `copy` | `rename` | `move` | `trash` | `share_event_folder` |
  `unshare_event_folder` | `share_song` ([DRIVE.md](./DRIVE.md#job-kinds)).
  `submission_id` is set for copy, rename and move, `file_id` for trash and
  `share_song`. `event_id` and `user_id` are set for the two folder kinds,
  and a share's `file_id` is the folder it shared once it ran.
- `event_name` comes from a left join through the submission, or else through
  the job's `event_id`: `null` for trash jobs and for jobs whose submission or
  event has since been deleted.
- Timestamps are epoch ms. `next_attempt_at` keeps its last value after a job
  reaches `done` or `failed` and means nothing there.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Unknown `status`, `limit` outside 1–200 |
| 500 | `INTERNAL` | Internal server error | Query failed |

---

### POST /v1/admin/drive-jobs/backfill-renames

**Auth:** `deejaytools.drivejobs.write`

**Purpose:** Enqueue a `rename` job for every submission that has an event copy,
re-applying the current naming rule. Run after any change to
`resolve_submission_filename()` (`src/api_deejaytools/submissions.py`). Safe to repeat: a rename whose name already matches
makes no Drive write.

**Path params / Query params:** none

**Request body:** none (ignored)

**Response:** **200**

```json
{ "data": { "enqueued": 42 }, "meta": { "version": "…", "count": 1, "total": 1 } }
```

Jobs are inserted one at a time, not in a transaction; a failure part-way returns
500 with the earlier jobs already queued (harmless, since renames are idempotent).
deejaytools-worker-cog runs them, woken as each is added.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 500 | `INTERNAL` | Internal server error | Select or insert failed |

---

### POST /v1/admin/drive-jobs/:id/retry

**Auth:** `deejaytools.drivejobs.write`

**Purpose:** Return an exhausted (`failed`) job to the queue: `status = 'pending'`,
`attempts = 0`, `next_attempt_at = updated_at = now`. `last_error` is kept until the
next attempt overwrites or clears it.

**Path params:** `id` — the job id

**Query params:** none

**Request body:** none (ignored)

**Response:** **200** — the row as updated

```json
{ "data": { "id": "6f1c…", "status": "pending" }, "meta": { "version": "…", "count": 1, "total": 1 } }
```

The update repeats the `status = 'failed'` condition, so a concurrent change
between the read and the write is reported as a conflict rather than overwritten.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Drive job not found | No row with that id |
| 409 | `conflict` | Job is `<status>`, not failed — only exhausted jobs can be retried. | Job is `pending`, `running` or `done` (`<status>` is the actual value) |
| 409 | `conflict` | Job changed state before it could be retried — re-check and try again. | Status changed between the read and the update |

Unlike the other three routes this handler catches nothing: a database error
goes to the app's unhandled-exception handler (500 `INTERNAL`, reported to
Sentry, with the raw error message outside production).

---

## `routers/admin_event_submissions.py` — `/v1/admin/event-song-submissions`

### GET /v1/admin/event-song-submissions

**Auth:** `deejaytools.entries.read`

**Purpose:** All submissions for one event (Manager Event Songs tab).

**Path params:** none

**Query params:**

```typescript
const listQuery = z.object({
  event_id: z.string().min(1),
});
```

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "ess_…",
      "event_id": "evt_…",
      "event_name": "RSC 2026",
      "division": "Classic",
      "round": "prelims_and_finals",
      "song_id": "song_…",
      "owner_user_id": "user_…",
      "song_label": "…",
      "partnership_label": "Ada Lovelace & Bob Jones",
      "duration_ms": 185000,
      "submitter_email": "dancer@example.com",
      "created_at": 1710000000000
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

`division` is the division the song is entered under: the submission's override, else the song's own; the partnership and song labels use it too. `round` is the rounds it is entered for (`prelims_and_finals` when none was chosen).

`owner_user_id` is the song owner's user id, the `on_behalf_of_user_id` that `POST /v1/checkins` takes to check in for that song.

`duration_ms` is how long the song's file plays, in milliseconds, read from the file at upload, or later by deejaytools-worker-cog ([DRIVE.md "Song lengths"](DRIVE.md#song-lengths)); `null` until it has been read, and for a file that cannot be read.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Missing `event_id` |
| 500 | `INTERNAL` | … | Query failed |

---

### PATCH /v1/admin/event-song-submissions/:id

**Auth:** `deejaytools.entries.write` (the admin role only; no per-event staff role carries it)

**Purpose:** Move one song submission to another division of the same event, in one action: an entry submitted under the wrong division. The submission is changed in place (same id, song, submitter and Drive copy), never deleted and re-added. Its per-event `division` is set to the new one and its `round` to the one sent (none: `prelims_and_finals`); the song's own division is not changed, so its other events and its entries to come keep it. The hide a scratched registration entry put on it (`hidden_by_registration_id`) is dropped. In the same transaction one `move` Drive job is queued: it moves the event copy into the new division's folder, renamed for the new division, leaving nothing in the old folder ([DRIVE.md](./DRIVE.md#where-jobs-are-enqueued)). No registration entry is linked: the web app matches the entry to the new division's registrations by name, as it does any submission. The dancer is not notified.

**Path params:** `id` — the submission

**Query params:** none

**Request body:**

```typescript
const moveSubmissionBody = z.object({
  division: z.string().min(1), // one of the event's divisions (GET /v1/events/:id/divisions)
  other_division: z.string().optional(), // required when division is Other
  // Classic at The Open only.
  round: z.enum(["prelims_and_finals", "prelims_only", "finals_only"]).optional(),
});
```

**Response:** **200** — the moved submission in `data`, the shape of a `GET /v1/admin/event-song-submissions` item.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | `division` missing; bad `round` |
| 400 | `BAD_REQUEST` | This event doesn't run `<division>`. Choose one of its divisions. | Not one of the event's divisions, exactly as spelled |
| 400 | `BAD_REQUEST` | other_division is required when the division is Other | Other with no typed division |
| 400 | `BAD_REQUEST` | This entry is already in `<division>`. | The new division (an Other entry's typed division) is the one it is entered under |
| 400 | `BAD_REQUEST` | Round selection is only available for the Classic division at The Open | A `round` other than `prelims_and_finals` outside Classic at The Open |
| 404 | `NOT_FOUND` | Event song submission not found | No such submission |
| 409 | `SUBMISSION_CHECKED_IN` | This entry is checked in to a session in `<old division>`. Complete or withdraw the check-in before moving it. | The song has a check-in with a live queue entry in a session of the event, in the old division, and the session is not `completed` or `cancelled` |
| 409 | `ENTITY_SLOT_TAKEN` | This entity already has a song submitted for `<division>`. Remove it before adding another. | The entity already has a song in the new division for the event (for Classic at The Open, in an overlapping round), as for `POST /v1/event-song-submissions`. Unlike there, the error carries no `details`: it does not name the submission holding the slot, and a move never replaces it |
| 500 | `INTERNAL` | … | Update failed |

---

### GET /v1/events/:id/song-submissions

The same list for an event's staff, outside `/v1/admin` ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)).

**Auth:** `deejaytools.entries.read` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Purpose:** Every submission to the event, for the coordinator portal.

**Path params:** `id` — event id

**Query params:** none

**Request body:** none

**Response:** As `GET /v1/admin/event-song-submissions` for `event_id` = `id`, `owner_user_id` included, except that `submitter_email` is masked (`d•••@example.com`) for every caller but an admin; admins see it whole.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Query failed |

---

### GET /v1/events/:id/registrations

The event's registration list for its staff, outside `/v1/admin` ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)), so the event page can show how many registered entries per division are still missing music.

**Auth:** `deejaytools.entries.read` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Path params:** `id` — event id

**Query params / Request body:** none

**Response:** As `GET /v1/admin/events/:id/registrations`, except that `note` is `null` for every caller but an admin. Empty when no list was imported.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Query failed |

---

### PUT /v1/events/:id/registrations

Import the event's registration list, for its staff ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)).

**Auth:** `deejaytools.registrations.write` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Path params:** `id` — event id

**Request body:** As `PUT /v1/admin/events/:id/registrations`.

**Response:** As `PUT /v1/admin/events/:id/registrations`, except that `note` is `null` for every caller but an admin. Marks on entries kept or renamed, the admin's notes included, are kept.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 409 | `conflict` | The registration list changed since this import was previewed; preview it again. | `fingerprint` no longer fits the list |
| 500 | `INTERNAL` | … | Write failed |

---

### POST /v1/events/:id/registrations/preview

What replacing the event's registration list would do, for its staff ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)): as `POST /v1/admin/events/:id/registrations/preview`.

**Auth:** `deejaytools.registrations.write` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Path params:** `id` — event id

**Request body:** As `PUT /v1/admin/events/:id/registrations`.

**Response:** As `POST /v1/admin/events/:id/registrations/preview`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Read failed |

---

### POST /v1/events/:id/registrations/append

Add-only import of the event's registration list, for its staff ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)): appends the entries not on the list yet, and never removes or changes the entries already there.

**Auth:** `deejaytools.registrations.write` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Path params:** `id` — event id

**Request body:** As `PUT /v1/admin/events/:id/registrations`.

An entry whose division and dancers match one already on the list (case, accents and spacing ignored, as the replace import matches them) is skipped, and so is one repeating an entry earlier in `entries`. The rest are appended, unmarked, in the order sent, after the entries already there. Entries already on the list keep their `id`, position and marks (`linked_label`, `handled`, `scratched`, `note` and the submissions they hide). An empty `dancer_2` is stored as null; an empty `entries` adds nothing.

**Response:**

```json
{
  "data": { "added": 3, "skipped": 2 },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

| Field | Type | Notes |
|-------|------|-------|
| `added` | number | Entries appended |
| `skipped` | number | Entries sent but not added: already on the list, or repeating one earlier in `entries` |

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Write failed |

---

### POST /v1/events/:id/registrations

Add one entry at the end of the event's registration list, unmarked: someone who registered after the list was imported, or one the import missed.

**Auth:** `deejaytools.registrations.write` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Path params:** `id` — event id

**Request body:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `division` | string | yes | 1–200 characters, trimmed; the registration's own name for it |
| `dancer_1` | string | yes | 1–200 characters, trimmed; first dancer or team name |
| `dancer_2` | string | no | Up to 200 characters; omit or empty for none |

**Response:** `201`, the new entry as `GET /v1/admin/events/:id/registrations` lists it.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Write failed |

---

### PATCH /v1/events/:id/registrations/:entry_id

Mark one entry on the event's list: as `PATCH /v1/admin/event-registrations/:id`.

**Auth:** `deejaytools.registrations.write` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Path params:** `id` — event id; `entry_id` — entry id

**Request body:** As `PATCH /v1/admin/event-registrations/:id`. Only an admin may send `note`.

**Response:** The entry, with `note` `null` for every caller but an admin.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` / `BAD_REQUEST` | … | Invalid body; `hide_submission_ids` on an entry not scratched |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 403 | `FORBIDDEN` | Only an admin can set the note | `note` sent by anyone but an admin |
| 404 | `NOT_FOUND` | Registration not found | Unknown entry, or one on another event's list |
| 500 | `INTERNAL` | … | Write failed |

---

### DELETE /v1/events/:id/registrations/:entry_id

Remove one entry from the event's list. Submissions it hid from the event's public entry list are unhidden.

**Auth:** `deejaytools.registrations.write` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Path params:** `id` — event id; `entry_id` — entry id

**Response:** `{ "deleted": true }`

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Registration not found | Unknown entry, or one on another event's list |
| 500 | `INTERNAL` | … | Write failed |

---

### GET /v1/events/:id/submission-timeline

How far along the event's music is against earlier editions of it, for the event page's submissions chart. Counts only, never who.

**Auth:** `deejaytools.entries.read` on the event: held through a role (an admin's, on any event) or granted on the event in the path

**Path params:** `id` — event id

**Query params / Request body:** none

**Purpose:** The event's entries with music in, per day, counted from its `start_date` (day 0) in its own timezone, with the size of its registration list (entries not scratched; 0 when no list was imported). When the event has a `series`, the same for the latest five earlier events of that series (matched case-insensitively, `start_date` before this one's), newest first. An entry is a competing entity (the song's managed partnership, else partner, else owner) in a division: it counts once, on the day of its first submission, however many rounds it has songs for (Classic at The Open has one per round), so the counts compare with the registration list, which has one entry per couple and division. The app keeps only an entry's current submission per round, so one that replaced its music counts on the day of its latest version.

**Response:**

```json
{
  "data": {
    "series": "The Open",
    "today": -8,
    "events": [
      {
        "id": "evt_…",
        "name": "The Open 2026",
        "start_date": "2026-11-25",
        "end_date": "2026-11-29",
        "registrations": 164,
        "submissions": 3,
        "entries": 2,
        "days": [{ "day": -55, "count": 1 }, { "day": -50, "count": 1 }],
        "song_added_days": [{ "day": -300, "count": 1 }, { "day": -50, "count": 1 }],
        "likely_on_file_days": [{ "day": -20, "count": 1 }]
      }
    ]
  },
  "meta": { "version": "…" }
}
```

`today` is today, in days from the event's `start_date` in its timezone. `submissions` counts every submission; `entries` counts the entries they make up. `days` lists only days on which entries got their first music, in order. `song_added_days` counts the same entries by the day the first of their songs was added to deejaytools (`songs.created_at`, in the event's timezone), so the chart can show when the music came in beside when it was entered; a song uploaded a season earlier and reused counts on its upload day, long before day 0. `likely_on_file_days` is for an admin only, and only on the event itself (empty for staff and for earlier editions): its registration entries with no music in that likely have a song on file, as `GET /v1/admin/events/:id/registrations/songs-on-file` finds them, each counted once on the day its best candidate song was added, so the chart can project how much music is already in deejaytools.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Query failed |

---

### GET /v1/events/:id/people

The staff portals' person picker ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)).

**Auth:** `deejaytools.entries.read` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its coordinator or event manager; not its DJ)

**Purpose:** Find a person connected to the event by name. Only the event's own people are searched, never every user:

- on a song submitted to it: the submitter, the song's owner, and the account linked to the song's partner;
- checked in at, or with a queue entry in, one of its sessions: the solo dancer, the pair's leader and the account linked to its partner, or the user who manages the managed partnership;
- on its staff.

A person connected in several ways is listed once. Emails are never matched and never returned in full.

**Path params:** `id` — event id

**Query params:**

```typescript
const query = z.object({
  q: z.string().trim().min(2), // part of the name, case-insensitive
});
```

`q` is matched as a substring of the person's display name or their first and last name.

**Request body:** none

**Response:** at most 20 people, ordered by name. `display_name` is the person's display name, or else their first and last name. `email_masked` is the first character of the email's local part, `•••`, then `@` and the domain; null when there is nothing to mask.

```json
{
  "data": [
    {
      "user_id": "user_2abc…",
      "display_name": "Ada Lovelace",
      "email_masked": "a•••@example.com"
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | `q` missing, repeated, or shorter than 2 characters once trimmed |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |

---

### GET /v1/events/:id/people/by-email

Find one person by their exact email, so whoever may grant the event's staff roles can add someone new to the event ([ADR-0012](./decisions/ADR-0012-per-event-staff-roles.md)).

**Auth:** `deejaytools.staff.write` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its event manager)

**Path params:** `id` — event id

**Query params:** `email` — the person's whole email address, 3–320 characters; case and surrounding spaces are ignored

**Response:** The one person whose account has exactly that email, connected to the event or not: `{ user_id, display_name, email_masked }`, as `GET /v1/events/:id/people` lists people (`display_name` empty when the account has no name). Nothing is listed or partly matched.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Missing, short, or not an email address |
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 404 | `NOT_FOUND` | No account with that email | No account has that email |

---

### GET /v1/events/:id/people/:user_id/partners

The partner list for a staff upload on behalf.

**Auth:** `deejaytools.delegation.act` on the event: held through a role (an admin's, on any event) or granted on the event in the path (its Routines staff or event manager). The admin-wide `GET /v1/admin/users/:id/partners` stays admin-only.

**Purpose:** One person's partners of kind `partner`, by last then first name, to pick `partner_id` from for `POST /v1/songs/upload/chunk` with `submit_to_event`. Only for a person connected to the event, as `GET /v1/events/:id/people` finds them.

**Path params:** `id` — event id; `user_id` — the person

**Query params / Request body:** none

**Response:** the partners, as `GET /v1/partners` returns them, except for a non-admin caller: each `email` is masked (`b•••@example.com`) and `linked_user_id` is `null`. Admins see both whole.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `FORBIDDEN` | Admin access required | Scope not held on this event |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 404 | `NOT_FOUND` | Person not found at this event | The person is not connected to the event |

---

## `routers/admin_event_registrations.py` — event registration lists

An event's registration list, as an admin imported it from the event's own registration export, so the admin page can show who has not submitted music yet. Optional per event: most events have none. The API stores the list and the admin's marks; matching it against the event's submissions is the web app's job.

### GET /v1/admin/events/:id/registrations

**Auth:** `deejaytools.registrations.read`

**Path params:** `id` — event id

**Query params / Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "…",
      "event_id": "evt_…",
      "position": 0,
      "division": "Classic (NASDE)",
      "dancer_1": "Ada Lovelace",
      "dancer_2": "Bob Jones",
      "linked_label": null,
      "handled": false,
      "note": null,
      "scratched": false,
      "hidden_submission_ids": [],
      "created_at": 1710000000000,
      "updated_at": 1710000000000
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

In `position` order; empty when no list was imported. `division` is the registration's own name for it, not one of `GET /v1/divisions`. `dancer_2` is null for a single name (a team, say). `scratched` marks an entry that signed up but will no longer compete; `hidden_submission_ids` are the event's submissions it hides from `GET /v1/events/:id/entities` (sorted).

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Query failed |

---

### PUT /v1/admin/events/:id/registrations

**Auth:** `deejaytools.registrations.write`

**Path params:** `id` — event id

**Request body:**

```typescript
const putRegistrationsBody = z.object({
  entries: z.array(z.object({
    division: z.string().trim().min(1).max(200),
    dancer_1: z.string().trim().min(1).max(200),
    dancer_2: z.string().trim().max(200).optional(),
  })).max(2000),
  fingerprint: z.string().trim().max(128).nullable().optional(),
  split: z.array(z.string().trim().min(1).max(64)).max(2000).optional(),
});
```

Replaces the event's list with `entries`, in order, as [the preview](#post-v1adminevents-idregistrationspreview) plans it (the shared reconcile engine, `src/api_deejaytools/reconcile.py`):

- **Kept:** an entry whose division and dancers match one already on the list (case, accents and spacing ignored) keeps its `id`, `linked_label`, `handled`, `scratched`, `note` and the submissions it hides. A key that repeats is matched in order.
- **Renamed:** of the entries left on both sides, one in the same division whose dancers are each the same or close to one on the list entry (a typo or a shortened first name, as the web app's `nameCloseness` has it; in either order) is that entry with its names corrected: it keeps its `id` and marks and takes the new names. Each entry is in at most one rename, the surest first.
- **Added** and **removed:** the rest. Removing an entry unhides the submissions it hid.

`fingerprint`, from the preview, refuses the import (409) when the list changed since that preview. `split` names entries the preview proposed as renamed that are to be removed instead, the incoming entry added as new. An empty `dancer_2` is stored as null; an empty `entries` clears the list. The change feed records how many were added, renamed, removed and kept.

**Response:** the new list, as `GET` returns it.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 409 | `conflict` | The registration list changed since this import was previewed; preview it again. | `fingerprint` no longer fits the list |
| 500 | `INTERNAL` | … | Write failed |

---

### POST /v1/admin/events/:id/registrations/preview

**Auth:** `deejaytools.registrations.write`

**Path params:** `id` — event id

**Request body:** As `PUT /v1/admin/events/:id/registrations` (`fingerprint` is ignored; `split` is applied).

What the import with the same body would do, without changing anything.

**Response:**

```json
{
  "data": {
    "fingerprint": "…",
    "counts": { "kept": 40, "renamed": 1, "added": 2, "removed": 1 },
    "renamed": [
      {
        "id": "…",
        "position": 3,
        "from": { "division": "Classic", "dancer_1": "Ada Lovelace", "dancer_2": "Bob Jones" },
        "to": { "division": "Classic", "dancer_1": "Ada Lovelace", "dancer_2": "Bob Jonnes" },
        "ambiguous": false
      }
    ],
    "added": [{ "position": 7, "division": "Showcase", "dancer_1": "Cy Dee", "dancer_2": null }],
    "removed": [
      {
        "id": "…", "division": "Teams", "dancer_1": "Future WOW", "dancer_2": null,
        "linked_label": null, "handled": true, "scratched": false, "hidden_submission_count": 0
      }
    ]
  },
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

| Field | Notes |
|-------|-------|
| `fingerprint` | Send it with the import: a list changed since is refused (409) |
| `renamed[].ambiguous` | Another entry was as close a match: worth a look before confirming |
| `removed[]` | With the marks and hidden submissions that go with the entry |

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Read failed |

---

### PATCH /v1/admin/event-registrations/:id

**Auth:** `deejaytools.registrations.write`

**Path params:** `id` — registration entry id

**Request body:**

```typescript
const patchRegistrationBody = z.object({
  linked_label: z.string().trim().max(200).nullable().optional(),
  handled: z.boolean().optional(),
  note: z.string().trim().max(1000).nullable().optional(),
  scratched: z.boolean().optional(),
  hide_submission_ids: z.array(z.string().trim().min(1)).max(50).optional(),
});
```

Sets the admin's marks; fields not sent are left as they are. `scratched` marks an entry that signed up but will no longer compete: its songs stay submitted to the event (Drive folder, check-in), and `hide_submission_ids` (the submissions the web app matched to it) are left out of the event's public entry list, replacing any it hid before; ids of another event's submissions are ignored. Unscratching unhides them all. Sending `hide_submission_ids` for an entry that is not, and does not become, scratched is a 400. `linked_label` is a submission's `partnership_label` the admin linked the entry to by hand; `handled` marks it as needing no submission here. Null or empty clears `linked_label` and `note`.

**Response:** the entry, as in the list.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 400 | `BAD_REQUEST` | hide_submission_ids needs a scratched entry | `hide_submission_ids` on an entry that is not scratched |
| 404 | `NOT_FOUND` | Registration not found | Unknown id |
| 500 | `INTERNAL` | … | Write failed |

---

### GET /v1/admin/events/:id/registrations/songs-on-file

`routers/admin_registration_songs.py`.

**Auth:** `deejaytools.registrations.read`, held through a role (admin only). Event staff never get this: a song someone has not submitted is theirs, not the event's.

**Purpose:** The event's registration entries with no music in that look like they already have a song in deejaytools, so the admin can ask them to submit it (sent to one event, not yet to this one). Read only: it suggests, and never links or submits.

**Path params:** `id` — event id

**Query params / Request body:** none

**Response:**

```json
{
  "data": [
    {
      "registration_id": "…",
      "candidates": [
        {
          "song_id": "…",
          "match": "strong",
          "song_label": "Ada Lovelace & Bob Jones Classic 2026 Routine v01",
          "partnership_label": "Ada Lovelace & Bob Jones",
          "division": "Classic",
          "season_year": "2026",
          "added_at": 1794000000000,
          "same_division": true,
          "submitted_this_season": ["DCSX 2026"]
        }
      ],
      "recipient": { "name": "Ada Lovelace", "email": "ada@example.com" },
      "reminded_at": null,
      "reminder_due": true
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

Only entries with at least one candidate, in list order. A song's names (its managed partnership's leader and follower, else its owner and partner) are compared with the entry's dancers with case, accents and spacing ignored, as `entry_key` compares them: `strong` when they are the entry's dancers exactly, in either order; `possible` when one name is exact and the other close (a typo, or a shortened first name such as "Kris" for "Kristen") and the song's division shares a word with the entry's ("Rising Star (NASDE)" and "Rising Star Classic"). One shared name alone is never a candidate, so a pro's songs with other partners are not suggested. Left out:

- entries scratched, handled or linked by hand (`linked_label`);
- entries whose dancers a song already submitted to the event names exactly;
- deleted songs, legacy songs, and songs already submitted to the event.

Candidates, at most 5 per entry, are ranked strong before possible, then same division (`same_division`: the song's division is the entry's, ignoring a trailing parenthetical such as "(NASDE)"), then the event's season year, then submitted to another event of the same season (`submitted_this_season`, their names), then most recently changed.

`recipient` is whom a reminder email about the entry goes to: the owner of its best candidate, or `null` when their account has no email. `reminded_at` is when it was last emailed about (`null`: never). `reminder_due` is whether one can be sent now: there is a recipient, and none was sent in the last 24 hours.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 500 | `INTERNAL` | … | Query failed |

---

### POST /v1/admin/events/:id/registrations/reminder-emails

`routers/admin_registration_emails.py`.

**Auth:** `deejaytools.registrations.write`, held through a role (admin only), for the same reason as `songs-on-file` above.

**Purpose:** Email the dancers who likely have a song on file, asking them to submit it to the event.

**Path params:** `id` — event id

**Request body:**

```json
{ "registration_ids": ["…"] }
```

The entries the admin confirmed, 1 to 1000. Only those `songs-on-file` answers with `reminder_due` true when the request arrives are emailed about; any other id is ignored, so someone who has submitted since is not written to.

**Response:** `{ "data": { "emailed": 2, "entries": 3 } }`: the people emailed, and the entries it was about. Both 0 when none was due.

Each person gets one email, greeting them by first name, naming the event, its dates and each of their entries (division, dancers, and the best candidate song as they see it on the site: no season year), and linking to `/event-submissions/:id` on the site the admin is using. They come from `FEEDBACK_FROM_EMAIL`, with the same Brevo key as feedback, and in production `FEEDBACK_TO_EMAIL` is blind-copied on each. Outside production Brevo checks the call and delivers nothing (its sandbox), as for every email this API sends. All of them go to Brevo in one call, each person their own version, so nobody sees anyone else's address; either all are accepted and every entry's `reminded_at` is set, or none is. Nothing is retried: the admin sends again.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid body |
| 404 | `NOT_FOUND` | Event not found | Unknown id |
| 409 | `BAD_REQUEST` | Email is not set up | No Brevo key or feedback addresses |
| 502 | `INTERNAL` | The emails could not be sent. Nobody was emailed. | Brevo refused the call or did not answer |

---

## `routers/admin_users.py` — `/v1/admin/users`

### GET /v1/admin/users

**Auth:** `deejaytools.users.read`

**Purpose:** User directory with counts of each user's songs, partners,
events entered (distinct events their songs are submitted to), managed
partnerships and teams, and each user's per-event staff roles (coordinator,
dj, event-manager), newest event first. `role` is the site-wide role only:
`admin` or `user`.

**Path params:** none

**Query params:**

```typescript
const listQuery = z.object({
  q: z.string().optional(),
  role: z.enum(["user", "admin"]).optional(),
});
```

**Request body:** none

**Response:**

```json
{
  "data": [
    {
      "id": "user_…",
      "email": "dancer@example.com",
      "first_name": "Ada",
      "last_name": "Lovelace",
      "role": "user",
      "created_at": 1710000000000,
      "song_count": 3,
      "partner_count": 2,
      "event_count": 1,
      "managed_partnership_count": 0,
      "team_count": 1,
      "staff_roles": [
        {
          "event_id": "…",
          "event_name": "The Open",
          "event_start_date": "2026-11-26",
          "role": "dj"
        }
      ]
    }
  ],
  "meta": { "version": "…", "count": 1, "total": 1 }
}
```

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 400 | `VALIDATION_ERROR` | … | Invalid query |

---

### PATCH /v1/admin/users/:id/role

**Auth:** `deejaytools.users.write`

**Purpose:** Promote or demote a user.

**Path params:** `id`

**Query params:** none

**Request body:**

```typescript
const updateRoleParam = z.object({ id: z.string().min(1) });
const updateRoleBody = z.object({ role: z.enum(["user", "admin"]) });
```

**Response:** User object (same shape as GET list item) in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 403 | `forbidden` | You cannot change your own admin role. | Self-demote |
| 404 | `NOT_FOUND` | Not found | Unknown user id |

---

### GET /v1/admin/users/:id/partners

**Auth:** `deejaytools.users.read`

**Purpose:** Partner roster for a user (Upload For flow).

**Path params:** `id` — target user id

**Query params:** none

**Request body:** none

**Response:** Array of partner objects (same as `GET /v1/partners`) in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | User not found | |

---

### GET /v1/admin/users/:id/event-song-submissions

**Auth:** `deejaytools.users.read`

**Purpose:** Event submissions for a specific user and event.

**Path params:** `id` — target user id

**Query params:**

```typescript
const submissionsQuery = z.object({ event_id: z.string().min(1) });
```

**Request body:** none

**Response:** Same submission shape as `GET /v1/event-song-submissions` in `data`.

**Errors:**

| Status | Code | Message | Trigger |
|--------|------|---------|---------|
| 404 | `NOT_FOUND` | User not found | |
| 400 | `VALIDATION_ERROR` | … | Missing `event_id` |

---

## Routes without a web-app caller

The web app does not call these. They are kept as part of the API, for direct use (scripts, operators, a future screen), and are tested like every other route:

| Route | What it is for |
|-------|----------------|
| `POST /v1/queue/promote` | Moving one waiting entry to the active queue by hand; the scheduler's auto-fill does this in normal running |
| `GET /v1/partners/:id` | Reading one partner; the web app reads the list |
| `POST /v1/songs` | Creating a song record without a file; the web app creates songs through the chunked upload |
| `GET /v1/songs/:id` | Reading one song; the web app reads the list |
| `PATCH /v1/songs/:id` | Editing a song's fields (owner only); the web app has no song-edit screen yet |

## Not implemented

These routes appear in older docs, comments, or migration history but **do not exist** in the current API:

| Route | Notes |
|-------|-------|
| `GET /v1/legacy-songs` | No handler; the `legacy_songs` table exists but nothing reads it |
| `POST /v1/songs/claim-legacy` | Legacy metadata lives in `songs` rows whose `processed_filename` starts with `[Legacy] ` |
| `/v1/music-history` | No such route |
| `/v1/floor-slots` / slot fill routes | The queue is `/v1/queue/*` ([ADR-0006](decisions/ADR-0006-floor-trial-queue-model-as-built.md)) |
| `GET /v1/queue-events` | Audit log is written but has no read API |
| `GET /v1/event-registrations` | No such table |

Unknown paths, and a known path with an unsupported method, return **404** `NOT_FOUND` "Not found".
