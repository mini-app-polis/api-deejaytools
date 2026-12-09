# ADR-0018: An event chooses its divisions from the shared list, and can add its own

**Date:** 2026-12-09
**Status:** Accepted
**Repo:** api-deejaytools

---

## Context

Every event uses the same divisions: the shared list in `domain.py`
(`DIVISION_GROUPS`), served by `GET /v1/divisions`. An organizer whose event
runs other divisions, or only some of them, can only send dancers to
"My Division Is Not Listed". The organizer walkthrough of a bought event
(ADR-0017) found this to be a step that still needs an admin.

Divisions are held in two places, and only one of them belongs to an event:

- A song's `division` is its upload division, chosen from the shared list
  when the song is uploaded. It names the song's file and tags.
- A submission's `division` (`event_song_submissions`), a session's
  divisions (`session_divisions`, with their priority and run limits), a
  check-in's and a run's `division_name`, and the event's division run limits
  all belong to the event.

## Decision

### The shared list stays the upload list

The shared list is still the set of choices for uploading a song, on every
song, whatever events it is later entered in.

### An event's divisions are chosen, plus its own

- Setting up an event, its divisions are chosen from the shared list: the
  ones the event accepts submissions for.
- An event can also have divisions of its own that are not on the shared
  list.
- Together these are the event's divisions. They are the only divisions
  offered when submitting a song to the event and when checking in for it,
  and floor-trial sessions use them, priority included.
- An event that has not chosen any uses the whole shared list, as every event
  does today. Existing events need no change.

### Other, with the division typed in

"My Division Is Not Listed" becomes **Other**, on both upload and submission:

- Choosing Other means typing the division. The typed name is what goes in
  the file name and the tags.
- Every Other file is stored in the same Other folder in Drive.
- Other is offered on every event's submissions, whatever divisions the
  event chose.
- In floor trials, Other is one division: every Other entry checks in, runs
  and has priority as "Other". The typed name is shown on the queue but does
  not make a division of its own, so sessions can list Other ahead of time.
- Songs and submissions already stored as "My Division Is Not Listed" are
  shown as Other with no typed name.

### Who changes them

- An event's event managers and admins choose its divisions and add its own,
  at creation and afterwards. DJs and coordinators do not.
- A division cannot be removed from an event while it has submissions,
  check-ins, runs or a session using it. Those have to be moved or withdrawn
  first; the API answers with what still uses it.

### Order

The event's chosen shared divisions keep the shared list's order and groups.
The event's own divisions come after them, in one group, in the order they
were added. Other is last.

## Consequences

- An organizer can set up an event's divisions without an admin, and dancers
  only see divisions the event runs.
- A song keeps one upload division, so a song entered in an event whose
  division has another name (an event's own division) is entered under the
  event's division, not renamed. The event folder copy follows the
  submission's division.
- Registration matching and the Drive division folders read the event's
  divisions instead of the shared list.
- Removal being blocked means a division added by mistake to a busy event
  has to be emptied entry by entry before it can go.
- Other entries in one session share one queue and one priority setting,
  whatever their typed divisions.
