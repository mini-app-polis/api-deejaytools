# ADR-0020: Handing heavy jobs to deejaytools-worker-cog, one job type at a time

**Date:** 2026-12-14
**Status:** Accepted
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
database stays on Railway's private network. Running events must never be
disrupted, so each job type moves on its own switch, flipped only when no
event is running.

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

- `/v1/worker/drive-jobs/claim`, `/{id}/complete` and `/{id}/fail` reuse the
  scheduler's own claim (`FOR UPDATE SKIP LOCKED`, filtered to the worker's
  kinds), lease (`LEASE_TIMEOUT_MS`, reclaimed as for the scheduler), success
  guard and failure rules (backoff, `MAX_ATTEMPTS`, a refused job failed at
  once). The scheduler's claim leaves the worker's kinds out.
- `/v1/worker/folder-sweep/claim` and `/{claim_id}/complete`: the sweep has
  no row, so its lease is a row in `worker_leases` (migration 045). The claim
  hands the worker the folders to keep and the limit; the worker does the
  Drive work.
- A claim the worker no longer holds is 409 `LEASE_LOST`; a type that is not
  handed over is 409 `NOT_HANDED_TO_WORKER`.
- Versioned under `/v1`, left out of the OpenAPI snapshot (no browser calls
  them). The worker's side is a consumer-driven contract,
  `tests/fixtures/worker_contract.json`, which this repo's unit and
  integration tests hold the API to and the worker's suite holds its client
  to.

### Switches

- One setting per job type, off by default: `WORKER_DRIVE_JOBS`,
  `WORKER_FOLDER_SWEEP`, `WORKER_SONG_LENGTHS`, `WORKER_AUDIO_CHECKS`,
  `WORKER_WAVEFORMS`. Off, the scheduler runs the type exactly as before
  and nothing is sent. On, the scheduler leaves it to the worker. Flipping a
  switch back is the rollback: held jobs are reclaimed when their lease runs
  out.
- Settings, as the rest of this service's runtime switches
  (`DISABLE_SCHEDULER`, `NOTIFY_DATA_CHANGES`), not the API's feature flags:
  this service has no flag mechanism, and the switch is read in the
  scheduler's pass as well as in requests.

### Waking the worker

- Adding a job of a worker kind with the switch on sends one message,
  `{type: "deejaytools.drive-job", version: 1, payload: {job_type, job_id}}`,
  once its transaction commits. A due sweep with its switch on sends
  `{type: "deejaytools.folder-sweep", ...}` instead of running. One message
  group, deduplicated on the job's id, sent with the fleet's API identity
  (`EVALUATION_QUEUE_PRODUCER_*`) to `DEEJAYTOOLS_WORKER_QUEUE_URL`.
- Best effort: the row is the job and the message only wakes the worker. A
  failed send, or no URL, leaves the work for the worker's next claim.

### Per kind group

`WORKER_KINDS` starts as `{trash}`. Each other group joins it once its runner
is split into the context the claim hands the worker and the outcome the
completion records, each in its own change:

1. `copy`, `rename`, `move` (done: in `WORKER_KINDS`): the claim returns the
   submission's context; the completion records the copy guarded as
   `_record_copy` does, and a copy that lost is discarded through a `trash`
   job rather than a second Drive call.
2. `share_event_folder`, `unshare_event_folder`, `share_song`,
   `move_user_shares` (done: in `WORKER_KINDS`): the role and email checks
   before and after the Drive call move into claim and completion.
3. `build_fx_song`, `retag_fx_song`, `place_event_fx` (done: in
   `WORKER_KINDS`): a build's staged bytes pass through the API
   (`GET /v1/worker/drive-jobs/{id}/staged`, for the job the worker holds),
   as a song build's will; the claim carries the tag values the runner
   computes, the worker tags with common-python-utils, and the completion
   records the stored, tagged or copied file as the runner does, a file that
   lost being queued for trashing.

4. Song lengths, audio checks and the waveform backfill (done: each on its
   own switch, `WORKER_SONG_LENGTHS`, `WORKER_AUDIO_CHECKS`,
   `WORKER_WAVEFORMS`): each step is split into what the worker computes
   (download, mutagen or the FFmpeg passes) and what the API records, the
   tick's own code recording both the tick's results and the worker's. They
   have no job rows, so a claimed song is leased in `worker_leases`, one row
   per step and song (`<step>:<song id>`), deleted on completion or failure;
   a failure is retried a day later, as the tick retries. With a switch on,
   the tick skips the step and, when a song is due, sends
   `{type: "deejaytools.song-length" | "deejaytools.audio-check" |
   "deejaytools.waveform", version: 1, payload: {job_type, song_id}}`,
   deduplicated on the step and song. An audio check's completion is stored
   under the song's check lock and only while the song is still due, with SH
   Labs' AI detection added here; the build's check and a recheck stay in
   the API.

5. Song builds (done: on their own switch, `WORKER_SONG_BUILDS`): the build
   keeps its `song_uploads` row, claim, lease and retries here (ADR-0001).
   The claim (`/v1/worker/song-builds/claim`) takes the row with the build's
   own claim and lease, reserves the filename under the slot's lock, records
   a file already uploaded for the song (found by its appProperty), and hands
   the worker the filename, folder, tags, appProperties, addresses to share
   with and the recorded file. The worker fetches the staged bytes
   (`/{claim_id}/staged`), tags and uploads them, records the file id the
   moment the upload returns (`/{claim_id}/drive-file`, only over none: a
   retry is handed it and never uploads again), renews the lease while it
   works (`/{claim_id}/renew`), and completes or fails
   (`/{claim_id}/complete`, `/{claim_id}/fail`), recorded by the build's own
   code. With the switch on, an upload and a due build send
   `{type: "deejaytools.song-build", version: 1, payload: {job_type, song_id}}`,
   deduplicated on the song, and the tick starts no builds; the audio check
   after a build is left to the scheduler's step.

## Consequences

- The worker can start on `trash` and the folder sweep with nothing else
  changed; production behaves exactly as before until a switch is set.
- Three new settings reach the service: `WORKER_DRIVE_JOBS`,
  `WORKER_FOLDER_SWEEP` and `DEEJAYTOOLS_WORKER_QUEUE_URL`, declared in
  `.railway/railway.ts`;
  the queue URL needs a value in the service's Doppler config (infra), and
  the producer identity needs `sqs:SendMessage` on the worker's queue.
- Three more for the song steps, `WORKER_SONG_LENGTHS`,
  `WORKER_AUDIO_CHECKS` and `WORKER_WAVEFORMS`, declared there too. Rolling
  one back leaves the worker's held songs leased, but the tick does not read
  song leases, so it runs the step at once; a late completion of a song the
  tick recorded meanwhile stores the same file's length again, and leaves a
  waveform or an audio check the tick stored as it is.
- One more for song builds, `WORKER_SONG_BUILDS`, declared there too.
  Rolling it back leaves held builds running until their lease runs out; the
  tick then takes each over, reusing any file the worker recorded. A worker
  that stops renewing mid-upload past the lease can leave a second copy in
  Drive if the build is taken over before its upload lands; the renewals
  are what keep that from happening.
- An audio check completed by the worker makes its SH Labs call inside the
  completion request, as the tick makes it inside its pass.
- The worker's sweep reads the events before listing Drive, the other way
  round from the tick's sweep, so an event created mid-sweep may lose its
  empty folder; its next copy or share makes it again.
