# ADR-0015: FX music — a shared pool for event staff, copied into events

**Date:** 2026-12-02
**Status:** Accepted
**Repo:** api-deejaytools

---

## Context

DJs at an event play more than routines: stingers, bumpers, walk-ons and
other FX between floor trials and competitions. Today each DJ brings their
own, and there is nowhere to share them across events. deejaytools already
hands a DJ an event's routine music through the event's Drive folder
(ADR-0012, "The DJ's Drive folder"), so the same place is where an event's
FX belongs.

FX are not dancers' music. Normal users never see them; they are for the
people who run events.

## Decision

### A shared pool, in categories

- One pool of FX songs, `fx_songs`, each in one category, `fx_categories`.
- Each file is stored once, **as uploaded**, in `<root>/FX/` in Drive, flat:
  the categories are only in the database, so renaming one moves nothing in
  the pool.
- The pool lists songs. It does not hand out their files: no download, no
  Drive share of `<root>/FX/`. (Not needed now; an event's files are how
  DJs get them.)
- Uploads are chunked exactly as routine uploads are (up to 100 MB in at most
  30 chunks), checked by their magic bytes (MP3, WAV, FLAC, M4A). The final
  chunk stages the bytes in `fx_uploads` and answers at once; a
  `build_fx_song` Drive job stores them in the pool, retried like any job,
  as a routine's build is durable (ADR-0001). A song is `ready` once stored.
- A song is removed by soft delete (`deleted_at`): it leaves the pool and
  its pool file is trashed, but every event it was added to keeps its copy
  until the song is removed from that event.

### Who may do what

Three new scopes:

| Scope | Held by |
|-------|---------|
| `deejaytools.fx.read` | admin (role); coordinator, DJ and event manager (on their events) |
| `deejaytools.fx.write` | admin (role); event manager (on their events) |
| `deejaytools.fx-categories.write` | admin (role) only |

The staff roles carry them as every staff scope is carried: explicit grants
on `event:<id>`, written with the staff row (ADR-0012). Migration 020 adds
them to the role definitions and backfills them for everyone already on an
event's staff.

- **The pool** is about no one event, yet is open to every event's staff:
  anyone holding a staff role on any event, past or future, reads it, and
  the event manager of any event adds to it. Its routes use
  `require_scope(scope, any_event=True)`: a scope held through a role
  allows, and so does a grant of it on any event. The decision is made, and
  audited, on the first such event.
- **Changing or removing a pool song** is its uploader's or an admin's, on
  top of the scope: another event manager is 403.
- **Categories** are an admin's: create, rename, delete (only an empty one).
- **An event's FX** are event-scoped: its event managers (and admins) add
  and remove pool songs (`deejaytools.fx.write` on the event); its staff
  list them (`deejaytools.fx.read` on the event).

### An event's FX, in its Drive folder

- `event_fx_songs` is a pool song added to an event: one row per song per
  event.
- Adding one queues a `place_event_fx` Drive job, which writes the file,
  **tagged**, to `<root>/<season>/Events/<event name>/FX/<category>/<title>.<ext>`.
  The event folder is already shared with its DJs and event managers, so
  they get the FX the way they get the routines, with nothing new shared.
- Tags (docs/AUDIO-TAGGING.md, "FX"): title = the FX title, artist = the
  category, genre `_FX_` (so DJ software selects FX as one set, as it does
  `_Routine_`), no year, and the comment recording the title and artist the
  uploaded file arrived with, as a routine's does.
- Tagging happens when the file is written, from the pool's untouched
  original, so editing a song re-tags it without the comment ever recording
  deejaytools' own earlier tags. Changing a song's title or category, or
  renaming its category, queues the job again: it writes a new file, tagged
  and named to match, in the right folder, and trashes the old one. When
  nothing changed it does nothing.
- Removing a song from an event, or deleting the event, trashes its file.
- The FX folder is not a division: the event's division-folder listing
  leaves it out.

## Consequences

- No new Drive sharing: an event's FX ride on the folder share ADR-0012
  already maintains.
- Anyone who has ever been on any event's staff keeps reading the pool. That
  is the access asked for; narrowing it later (to current events, or to a
  separate role) is a change to the guard, not the data.
- An edit costs one download and one upload per event the song is on. FX
  are on few events, so that is cheap.
- Renaming an event leaves earlier FX files in the old folder, as it leaves
  routine copies (docs/DRIVE.md).
