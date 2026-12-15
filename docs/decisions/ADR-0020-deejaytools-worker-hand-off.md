# ADR-0020: Handing heavy jobs to deejaytools-worker-cog, one job type at a time

**Date:** 2026-12-14
**Status:** Accepted. The hand-off is complete: deejaytools-worker-cog runs
every job type below.
**Repo:** api-deejaytools

---

## Context

ecosystem-standards ADR-0020 moves this service's heavy work (song builds,
Drive jobs, song lengths, audio checks, the waveform backfill and the
deleted-event folder sweep) to deejaytools-worker-cog, a Lambda function
behind its own SQS FIFO queue (`deejaytools-worker-jobs.fifo`). The worker is
its own repository and reaches the jobs only through this API, as a named
machine: it claims a job, does the Drive and FFmpeg work, and posts the
result back. Claims, leases and retries stay here, next to the data, and the
database stays on Railway's private network.

This service had no machine caller until now (ADR-0008 "No machine issuer",
CD-030 exempt).

The Drive job runners (`services/drive_jobs/`) are not all alike. `trash`
makes one Drive call and writes nothing else. Every other kind reads its
context from the database, calls Drive, then writes the outcome with guards,
and some call Drive again or queue follow-up jobs on the outcome (a copy that
lost its submission is discarded; a retagged FX file queues its placements).
A kind like that cannot be handed to a worker as it is.

## Decision

### Machine identity

- deejaytools-worker-cog is verified by its named key through
  `identity.apikey` (CD-030): `DEEJAYTOOLS_WORKER_COG_API_KEY`, with
  `DEEJAYTOOLS_WORKER_COG_API_KEY_PREVIOUS` accepted during a rotation. The
  key names the machine; nothing in the request does. Unset, every call is a
  401.
- `require_machine_scope(scope)` in `auth.py` runs the same contract as
  `require_scope`: verify, resolve, authorize, audit. The machine's principal
  (issuer `apikey`) is provisioned with the role `deejaytools-worker` when its
  key first verifies, as a person's is at sync. The role carries one scope,
  `deejaytools.worker.run` (migration 045), and no person's role carries it.
- The key is accepted only on `/v1/worker/...`, and a Clerk session is never
  accepted there. ADR-0008 is amended; the CD-030 exemption is removed.

### Routes, claims and leases

- `/v1/worker/drive-jobs/claim`, `/{id}/complete` and `/{id}/fail` use the
  queue's claim (`FOR UPDATE SKIP LOCKED`, filtered to `WORKER_KINDS`, which
  is every kind), lease (`LEASE_TIMEOUT_MS`, an expired one reclaimed at the
  next claim), success guard and failure rules (backoff, `MAX_ATTEMPTS`, a
  refused job failed at once).
- `/v1/worker/folder-sweep/claim` and `/{claim_id}/complete`: the sweep has
  no row, so its lease is a row in `worker_leases` (migration 045). The claim
  hands the worker the folders to keep and the limit; the worker does the
  Drive work.
- A claim the worker no longer holds is 409 `LEASE_LOST`.
- Versioned under `/v1`, left out of the OpenAPI snapshot (no browser calls
  them). The worker's side is a consumer-driven contract,
  `tests/fixtures/worker_contract.json`, which this repo's unit and
  integration tests hold the API to and the worker's suite holds its client
  to.

### What the scheduler runs

The scheduler runs session statuses, queue fills, feedback email retries,
the change feed and event purchases. It runs none of the worker's job
types; for those it only wakes the worker (below).

### Waking the worker

- Every message is `{type, version: 1, payload}`, in one message group,
  sent with the fleet's API identity (`EVALUATION_QUEUE_PRODUCER_*`) to
  `DEEJAYTOOLS_WORKER_QUEUE_URL`.
- Adding a Drive job sends `{type: "deejaytools.drive-job", payload:
  {job_type, job_id}}` once its transaction commits, deduplicated on the
  job's id. An upload sends `{type: "deejaytools.song-build", payload:
  {job_type, song_id}}`, deduplicated on the song.
- Each scheduler tick sends one message for the work due first of each
  type: a build due or whose lease ran out, a Drive job due (a retry, a
  lease that ran out, or one whose own message was never sent; deduplicated
  on its id, and its attempts once it has some), and a song due for its
  length, audio check or waveform (`deejaytools.song-length`,
  `deejaytools.audio-check`, `deejaytools.waveform`, deduplicated on the
  step and song). At most once an hour, sooner after a sweep that reached
  its limit, it sends `{type: "deejaytools.folder-sweep"}`.
- Best effort: the row is the job and the message only wakes the worker. A
  failed send, or no URL, leaves the work for the next tick's message.

### Per job type

The worker claims each piece of work, does the Drive and FFmpeg work, and
reports the outcome; the API records it with the code that owns the row.

1. `trash`: one Drive call; the claim carries nothing else.
2. `copy`, `rename`, `move`: the claim returns the submission's context; the
   completion records the copy guarded as `_record_copy` does, and a copy
   that lost is discarded through a `trash` job rather than a second Drive
   call.
3. `share_event_folder`, `unshare_event_folder`, `share_song`,
   `move_user_shares`: the role and email checks before and after the Drive
   call are made in the claim and the completion.
4. `build_fx_song`, `retag_fx_song`, `place_event_fx`: a build's staged
   bytes pass through the API (`GET /v1/worker/drive-jobs/{id}/staged`, for
   the job the worker holds); the claim carries the tag values, the worker
   tags with common-python-utils, and the completion records the stored,
   tagged or copied file, a file that lost being queued for trashing.
5. Song lengths, audio checks and the waveform backfill: the worker
   computes (download, mutagen or the FFmpeg passes) and the API records.
   They have no job rows, so a claimed song is leased in `worker_leases`,
   one row per step and song (`<step>:<song id>`), deleted on completion or
   failure; a failure is retried a day later. An audio check's completion
   is stored under the song's check lock and only while the song is still
   due, with SH Labs' AI detection added here. A recheck runs in the API.
6. Song builds: the build keeps its `song_uploads` row, claim, lease and
   retries here (ADR-0001). The claim (`/v1/worker/song-builds/claim`) takes
   the row with the build's own claim and lease, reserves the filename under
   the slot's lock, records a file already uploaded for the song (found by
   its appProperty), and hands the worker the filename, folder, tags,
   appProperties, addresses to share with and the recorded file. The worker
   fetches the staged bytes (`/{claim_id}/staged`), tags and uploads them,
   records the file id the moment the upload returns
   (`/{claim_id}/drive-file`, only over none: a retry is handed it and never
   uploads again), renews the lease while it works (`/{claim_id}/renew`),
   and completes or fails (`/{claim_id}/complete`, `/{claim_id}/fail`),
   recorded by the build's own code. The song's audio check is the audio
   check step's.

## Consequences

- The service reads `DEEJAYTOOLS_WORKER_COG_API_KEY` (and `_PREVIOUS`) and
  `DEEJAYTOOLS_WORKER_QUEUE_URL`, declared in `.railway/railway.ts`; the
  producer identity needs `sqs:SendMessage` on the worker's queue.
- A job the worker holds past its lease is claimed again: a Drive job after
  `LEASE_TIMEOUT_MS`, a song build after its build lease, reusing any file
  the worker recorded. A worker that stops renewing mid-upload past the
  lease can leave a second copy in Drive if the build is claimed again
  before its upload lands; the renewals are what keep that from happening.
- An audio check completed by the worker makes its SH Labs call inside the
  completion request.
- The worker's sweep reads the events before listing Drive, so an event
  created mid-sweep may lose its empty folder; its next copy or share makes
  it again.
