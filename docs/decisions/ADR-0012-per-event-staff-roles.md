# ADR-0012: Per-event staff roles: coordinator, DJ, Routines and event manager

**Date:** 2026-10-28
**Status:** Accepted
**Repo:** api-deejaytools

---

## Context

Authority is all-or-nothing today (ADR-0008): every signed-in person holds
`deejaytools-dancer`, and the organizers hold `deejaytools-admin`, which
reaches every event, every user and the Drive pipeline. Running an event
takes more people than the admins: someone checks the event's entries,
someone DJs the floor trials, and an organizer may run one event without
being trusted with the whole service.

Per-event staff roles are wanted, each given to a person for one event by an
admin, never globally. (Buying an event also gives its buyer the event
manager role on it: [ADR-0017](ADR-0017-buying-an-event.md).) This ADR fixes what each role may do, route by
route, how the grant is stored and checked, and what each role's portal in
deejaytools-com shows. Building it is split into later work. The
[Route additions](#route-additions) section says which rows of ADR-0008's
scope table each part adds.

The identity library already has the mechanism. An explicit grant is a
`(scope, resource)` pair held by a principal outside any role
(`identity_explicit_grants`). `authorize` consults it after roles when the
request names a resource. The store's own documentation offers it as the
alternative to inventing a role per resource.

## Decision

### The roles

Each is granted per event. Each holds its scopes only on the event
`event:<event_id>` it was granted for. The dancer role, the admin role and
their behaviour are unchanged.

| Role | Purpose | Scopes, on the granted event |
|------|---------|------------------------------|
| Coordinator | Sees what has been entered, and keeps the event's registration list | `deejaytools.entries.read`, `deejaytools.registrations.write` |
| DJ | Plays the music | `deejaytools.entries.read`, `deejaytools.fx.read`, `deejaytools.dj-songs.write`, `deejaytools.drive-folder.read`, plus read access to the event's Drive folder |
| Routines | Runs the floor trials: the queue, check-ins and uploads on a dancer's behalf | `deejaytools.entries.read`, `deejaytools.fx.read`, `deejaytools.queue.read`, `deejaytools.queue.manage`, `deejaytools.runs.read`, `deejaytools.delegation.act`, `deejaytools.drive-folder.read`, plus read access to the event's Drive folder |
| Event manager | Admin, limited to the events granted | everything the DJ and Routines have (Drive folder access included), plus `deejaytools.registrations.write`, `deejaytools.sessions.write`, `deejaytools.events.write`, `deejaytools.staff.read` and `deejaytools.staff.write` (and the FX and DJ song list scopes of ADR-0015 and ADR-0016) |

The DJ role ran the floor trials too until migration 039 moved the
floor-trial scopes to Routines: not every DJ on an event works its floor
trials. One person may hold both roles on one event, and then has both
roles' scopes there. The migration gave no DJ a Routines grant; who works
an event's floor trials is granted through the staff routes.

The role definitions live in data, not code. Each is an `identity_roles` row
(`deejaytools-event-coordinator`, `deejaytools-event-dj`,
`deejaytools-event-routines`, `deejaytools-event-manager`) with its scopes in `identity_role_scopes`. They
are never written to `identity_principal_roles`, because that would make
them global.

### What each scope covers when held on an event

- `deejaytools.entries.read`: the event's song submissions, through a new
  non-admin route `GET /v1/events/:id/song-submissions`. It returns what
  `GET /v1/admin/event-song-submissions` returns for that event, which
  includes each submission's song label and division, with the submitter's
  email masked (see "Staff see emails masked" below). The admin route stays
  admin-only. The event's songs are seen through its submissions:
  `deejaytools.library.read` (every user's songs) stays admin-only.
  Staff also find the event's own people by name, with their email masked,
  through `GET /v1/events/:id/people`.
- `deejaytools.registrations.write` (the coordinator and the event manager;
  migration 011 gave it to every staff role, migration 014 took it from the
  DJ): the
  event's registration list, so its staff see who is still missing music and
  keep the list current — import it, add or remove one entry, and link,
  mark handled or scratch an entry, through
  `PUT`/`POST /v1/events/:id/registrations` and
  `PATCH`/`DELETE /v1/events/:id/registrations/:entry_id`. Reading the list
  (`GET /v1/events/:id/registrations`) takes `deejaytools.entries.read`. An
  entry's `note` stays the admin's: staff neither see nor set it.
- `deejaytools.queue.read` and `deejaytools.queue.manage`: the queue views
  and the promote, complete, incomplete, move-down and withdraw actions, for
  sessions of the event. A body or path that names a session or queue entry
  is resolved to its event before the decision.
- `deejaytools.runs.read`: `GET /v1/runs` when `event_id` is given, or
  `session_id` names a session of the event. Without either filter, the
  route needs the global scope.
- `deejaytools.sessions.write` (the event manager only; migration 014 took
  it from the DJ, since not every DJ on an event works its floor trials,
  and Routines does not hold it either):
  create, edit, set status, set divisions, and delete sessions of the
  event. Create resolves the event from the body's `event_id`.
- `deejaytools.delegation.act`: acting for a dancer at the event, on both
  delegated routes. A check-in (`POST /v1/checkins` with
  `on_behalf_of_user_id`) resolves the event from its session. A song upload
  (`POST /v1/songs/upload/chunk` with `on_behalf_of_user_id`) does not belong
  to an event today, so an upload on behalf by a scoped caller must carry an
  `event_id` and is authorized against that event. An admin's upload on
  behalf keeps working without one. The audit record still names the dancer
  acted for. On either route the event's grant reaches only the event's own
  people (the same set `GET /v1/events/:id/people` searches): for anyone
  else the decision is made on roles alone, so only an admin may act.
- `deejaytools.events.write`: `PATCH` and `DELETE /v1/events/:id` for the
  event. An event manager moves its dates at most 30 days (ADR-0017). Creating an event (`POST /v1/events`) names no existing event, so
  it stays admin-only, and an event manager cannot create events. Anyone
  can buy one (ADR-0017).
- `deejaytools.staff.write` (new): grant and revoke coordinator, DJ and
  Routines on the event, and grant event manager. Only an admin revokes event manager, so
  nobody can put out the person who runs the event, or who paid for it
  (ADR-0017). An event has at most 3 event managers, whoever adds them. To add
  someone
  new to the event, whom the name search cannot find, the holder looks them
  up by their exact email (`GET /v1/events/:id/people/by-email`): one
  account or none, never a list, with the email masked.

### Staff see emails masked

An event's staff see the event's people, never their email addresses whole.
Every event-scoped route that returns an email to a caller who is not an
admin returns it masked (`k•••@example.com`): the people search, the
submissions list, the staff list (and a grant's response), and a person's
partners, which also withhold the partner's linked account. Admins see
emails whole on the same routes.

### What stays admin-only

`POST /v1/events`; every `/v1/admin/*` route (users, roles, the song
library, every event's submissions, Drive jobs and test check-ins); acting
on behalf with no event; revoking event manager; and any
global read without an event filter. No staff role gets an admin page or an
`/v1/admin/*` route.

### Granting and revoking

- One table, `event_staff_grants`: `event_id` (references `events`, delete
  cascades), `user_id`, `role` (one of `coordinator`, `dj`, `routines`,
  `event-manager`), `granted_by`, `granted_at`, primary key
  `(event_id, user_id, role)`. It is the record of who is on an event's
  staff.
- Routes, outside `/v1/admin`:
  - `GET /v1/events/:id/staff` (`deejaytools.staff.read`) lists the
    event's staff.
  - `PUT /v1/events/:id/staff/:userId/:role` (`deejaytools.staff.write`)
    grants a role. It is idempotent.
  - `DELETE /v1/events/:id/staff/:userId/:role` (`deejaytools.staff.write`)
    revokes it.

  The admin role gains `deejaytools.staff.read` and
  `deejaytools.staff.write` globally. An event manager holds both on its
  events, and its revoke is refused for the `event-manager` role.
- A grant writes the `event_staff_grants` row and, in the same transaction,
  one `identity_explicit_grants` row per scope of the role, with resource
  `event:<event_id>`. `granted_by` on those rows names the role and the
  granter.
- A revoke deletes the row, and removes each derived explicit grant unless
  another role the same person still holds on that event also carries the
  scope.
- Deleting an event deletes its staff rows and every explicit grant on
  `event:<event_id>` in the same transaction.
- Every grant and revoke is audited through the identity library, like any
  other decision.
- `GET /v1/auth/me` gains `event_roles`, a list of `{event_id, role}` for
  the caller. Its classification is unchanged (it reads only the caller's
  own record). The web app uses it to show a person their portals.

### The DJ's Drive folder

A DJ downloads the event's music from its Drive folder,
`<root>/<season_year>/Events/<event_name>/`. Granting DJ, Routines or event
manager shares that whole folder with the person's email as a reader,
creating the folder if it does not exist yet: one share per person,
whichever of those roles they hold, never a share of one division's
folder. Revoking the last such role on the event unshares it. The folder's
link and its division and FX folders are read through
`GET /v1/events/:id/drive-folder` and its two sub-routes, behind
`deejaytools.drive-folder.read`, which those three roles carry on the event
and the admin role globally. The share and unshare run as durable Drive jobs, like the
event copies, so a Drive failure is retried and visible in the
Drive-jobs view. Renaming an event or changing its season moves where
copies go, so the event patch re-shares the new folder with the event's DJs,
Routines staff and event managers.

### Portals in deejaytools-com

A portal per role, each reached per event from a "My events" list built from
`event_roles`. A person with more than one role on an event sees the
richer portal.

- **Coordinator portal**: the event's submissions, filterable by division,
  with each song's label and who it belongs to. Read-only.
- **DJ portal**: the event's FX, the DJ's own song list, the event's
  submissions and registration list (to read), and a link to the event's
  Drive folder.
- **Routines portal**: the event's sessions (to read), the live floor-trial
  queue with its actions, run history, check in or withdraw a dancer and
  upload a song on their behalf, the event's FX, submissions and
  registration list (to read), and a link to the event's Drive folder.
- **Event-manager portal**: everything in the DJ and Routines portals, plus
  changing the event's sessions (create, edit, status, divisions, delete)
  and its registration list, editing and deleting the event, and the
  event's staff list with grant and revoke for coordinator, DJ and Routines.

### Route additions

These go into ADR-0008's scope table as event-scoped rows (scope held
globally by admin, or on `event:<id>` by staff):

- **Grant model, scoped check and admin grant endpoints**:
  `event_staff_grants`, the role definitions, `deejaytools.staff.read`
  and `deejaytools.staff.write` with the three staff routes, `event_roles`
  on `GET /v1/auth/me`, and the resolution helper that maps a session,
  queue entry or body `event_id` to `event:<id>` for the decision.
- **Coordinator API permissions**: `GET /v1/events/:id/song-submissions`
  (`deejaytools.entries.read`).
- **DJ API permissions**: event-scoped `queue.read`, `queue.manage`,
  `runs.read`, `sessions.write` and `delegation.act` on the routes above,
  `event_id` on uploads on behalf, and the Drive folder share and unshare
  jobs (with the re-share on event rename). Migration 039 moved the
  floor-trial ones to Routines.
- **Event-manager API permissions**: event-scoped `events.write` on
  `PATCH` and `DELETE /v1/events/:id`, and `deejaytools.staff.write`
  limited to coordinator, DJ and Routines.

## Consequences

- An organizer can staff an event without making anyone an admin, and every
  staff grant is a reviewable row plus audited decisions.
- Routes that act on a session or queue entry now resolve its event before
  authorizing: one extra lookup per request for those routes, and the
  helper has to stay correct as routes change.
- Explicit grants are derived from `event_staff_grants`. The two must only
  be written together, by the grant and revoke paths. A grant edited by
  hand in SQL drifts from the staff list.
- Uploads on behalf gain an `event_id` for scoped callers. The admin path is
  unchanged, so existing callers keep working.
- DJs, Routines staff and event managers get Drive access to an event
  folder through a share, which outlives
  the API if the unshare job fails. The Drive-jobs view is where a stuck
  unshare shows.
