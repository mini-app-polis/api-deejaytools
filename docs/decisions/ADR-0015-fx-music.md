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
- Each song has two files in the pool, flat (the categories are only in
  the database): its upload, **untouched**, in `<root>/FX/_originals/`, and
  a **tagged** file written from it, `<root>/FX/<title>.<ext>`. Every
  event's file is a Drive copy of the tagged one.
- The pool lists songs. It does not hand out their files: no download, no
  Drive share of `<root>/FX/`. (Not needed now; an event's files are how
  DJs get them.)
- Uploads are chunked exactly as routine uploads are (up to 100 MB in at most
  30 chunks), checked by their magic bytes (MP3, WAV, FLAC, M4A). The final
  chunk stages the bytes in `fx_uploads` and answers at once; a
  `build_fx_song` Drive job stores the original, retried like any job, as a
  routine's build is durable (ADR-0001), and queues a `retag_fx_song` job
  that writes the tagged file. A song is `ready` once tagged.
- Tags (docs/AUDIO-TAGGING.md, "FX"): title = the FX title, artist = the
  category, genre `_FX_` (so DJ software selects FX as one set, as it does
  `_Routine_`), no year, and the comment recording the title and artist the
  upload arrived with, as a routine's does.
- The file is tagged at upload and again whenever its title or category
  changes (an edit, or its category renamed), always from the untouched
  original, so the comment never records deejaytools' own earlier tags. A
  new tagged file replaces the old one, which is trashed.
- A song is removed by soft delete (`deleted_at`): it leaves the pool and
  its two files are trashed, but every event it was added to keeps its copy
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
- Adding one queues a `place_event_fx` Drive job, which copies the song's
  tagged file to `<root>/<season>/Events/<event name>/FX/<category>[/<sub-category>]/<title>.<ext>`.
  The event folder is already shared with its DJs and event managers, so
  they get the FX the way they get the routines, with nothing new shared.
- The copy is made once. A later re-tag changes the pool's file only:
  events keep the copy they got, with the tags and folder it had then.
  Pushing changes into events' copies was judged not worth its complexity.
- Removing a song from an event, or deleting the event, trashes its copy.
- The FX folder is not a division: the event's division-folder listing
  leaves it out.

### Sub-categories, and an event's own categories

- A category may have sub-categories, one level deep (Walk-on → Competitor,
  Judge). A song is in the category or in one of its sub-categories; its
  tags carry `Walk-on - Judge` as the artist, and its event copies go in
  `FX/Walk-on/Judge/`. Admins keep the shared ones' sub-categories too.
- An event's managers (and admins) may keep categories of the event's own,
  with their own sub-categories (a "Post spotlight jingle" with its
  options), for the songs uploaded for that event only
  (`/v1/events/{id}/fx/categories`). The pool never sees them, a pool song
  cannot use them, and they are deleted with the event.
- Both are `fx_categories` rows (migration 024): `parent_id` for a
  sub-category, `event_id` for an event's own. Names are unique among
  siblings.
- Renaming a shared category re-tags its pool songs (its sub-categories'
  too); events' copies stay as they are, as for any edit. Renaming an
  event's category re-tags nothing.

### FX for one event only

Not every FX belongs in the pool: a team's walk-on, an event's own sponsor
bumper. An event's managers (and admins) can upload a song straight to the
event (`POST /v1/events/{id}/fx/upload/chunk`, `deejaytools.fx.write` on the
event).

- It is an `fx_songs` row with `event_id` set (migration 022), stored,
  tagged and copied by the same Drive jobs, and added to its event at once.
  Its tagged file is kept in `<root>/FX/_event_only/`, apart from the
  pool's.
- It is never in the pool: not listed there, not counted in a category, not
  addable to another event, not changed through the pool's routes (all
  404). To fix one, remove it and upload it again.
- Removing it from its event removes it, its files trashed; deleting the
  event does the same for all of its event-only songs.
- Promoting one into the pool later is not built; it would be clearing
  `event_id` and moving its tagged file.

## Consequences

- No new Drive sharing: an event's FX ride on the folder share ADR-0012
  already maintains.
- Event managers include people who bought their event
  ([ADR-0017](ADR-0017-buying-an-event.md)), so the pool is open to them as to
  any other: to read and to add to.
- Anyone who has ever been on any event's staff keeps reading the pool. That
  is the access asked for; narrowing it later (to current events, or to a
  separate role) is a change to the guard, not the data.
- Each song is stored twice (original and tagged). An edit costs one
  download and one upload.
- An event the song was added to before an edit keeps the old tags;
  removing the song from the event and adding it again gets the current
  file.
- Renaming an event leaves earlier FX copies in the old folder, as it leaves
  routine copies (docs/DRIVE.md).
- Songs uploaded before migration 021 kept their original in `<root>/FX/`;
  the migration queues their tagging.
