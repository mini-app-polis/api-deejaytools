# ADR-0018: An event chooses its divisions from the shared list, and can add its own

**Date:** 2026-12-09
**Status:** Accepted; amended 2026-12-12 (session division states, the
event's sessions following its divisions, NextGen and Superstar)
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
  check-ins or runs. Those have to be moved or withdrawn first; the API
  answers with what still uses it, and speaks of entries only when there
  are entries.
- The event's sessions follow its divisions (amended): a session listing a
  division does not keep it on the event. A division taken from the event
  goes from each of its sessions, and one added comes to each as standard.
  A division the event keeps keeps its state and limits in every session.
  So an event's divisions can change after its floor trials exist.

### A division's state in a session (amended)

Each division of a floor-trial session is in one of three states there:

- **priority**: its entries check in to the priority queue, within the
  session's and the event's priority run limits;
- **standard**: its entries check in to the standard queue;
- **not eligible**: its dancers cannot check in to the session. The check-in
  is refused with a message naming the division and the session.

Not eligible is a state of a division the session lists, not a removal: a
session still lists every division it runs, and the state can change back.
The state replaces the session's priority flag (migration 040): a priority
division stayed priority, the rest became standard, each keeping its
priority run limit.

### Changes to the shared list (amended)

- **NovInt Routines is now NextGen.** Every stored use was renamed in place
  (migration 041): songs, submissions, the event's divisions and run limits,
  session divisions, check-ins, runs and DJ song lists keep their rows and
  history under the new name. A registration list keeps the name its own
  export used. An event that already had its own NextGen (case ignored)
  has one NextGen, the shared one; its sessions' two rows became one,
  priority if either was, keeping the priority run limit. Drive folders
  already made stay as they are; songs filed after the rename go to a
  NextGen folder.
- **Superstar is no longer on the shared list.** Data stored as Superstar
  keeps its label. An event that had chosen it keeps it as one of its own
  divisions, and any event can add it as its own.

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
- A session's state replaces its priority flag on the wire: the web app
  reads and writes `state` on `/v1/sessions` in place of `is_priority`.
- Taking a division away from an event takes it out of the event's
  sessions, with their states and limits; adding it back starts it at
  standard.
- After the NextGen rename an event's Drive folder can hold both a
  NovInt Routines folder (songs filed before) and a NextGen folder.
