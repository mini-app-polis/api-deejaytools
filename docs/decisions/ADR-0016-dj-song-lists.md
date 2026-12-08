# ADR-0016: DJ song lists — planning coordination across an event's DJs

**Date:** 2026-12-04
**Status:** Accepted
**Repo:** api-deejaytools

---

## Context

Several DJs play an event, each planning their divisions' music in their own
DJ software. Two of them picking the same song for the same weekend is what
the event's organizers want to catch before it happens. Until now the plans
lived only in each DJ's software, and comparing them meant reading lists side
by side.

Getting a plan into deejaytools has to be quick and exact: a DJ who has just
planned in VirtualDJ (or another tool) exports or copies the playlist, and
every song must come through with the right title and artist or be shown as
unreadable. Plans change, so importing again must reconcile with what is
already there, as the registration list import does (`reconcile.py`).

## Decision

### Who

- The event's DJs and event managers each keep their own list
  (`deejaytools.dj-songs.write` on the event; admins through their role).
  Everyone adds songs and edits or removes only their own: no one changes
  another person's entries, managers included.
- The one exception is an admin, who may keep the list of one of the event's
  DJs or event managers for them (a DJ who sends their playlist instead of
  importing it). They name whose list it is on each request
  (`on_behalf_of_user_id`), so they never change someone's by accident; the
  entries are that person's, and the decision is audited like every other
  delegation.
- The event's managers (and admins) see every list
  (`deejaytools.dj-songs.read` on the event). Coordinators have neither.

### What a list holds

- `dj_song_entries`: one row per song, on one person's list for one event and
  division, in order. `level` and `contest_type` are free text as entered:
  their values vary from event to event, so there is no fixed list yet.
  `round` is prelims, quarterfinals, semifinals or finals, and `heat` the
  heat's number within it: each round has its own heat 1. Either may be
  left out. A division is one list, in order, its rounds one after the other
  once they are imported separately.
- `title`, `artist` and `remix` are what the person sees and edits.
  `raw_text` is the line the song came from, `source_path` the song file's
  path when the list carried one.

### Importing

- Parsing is `mini_app_polis.music.parse_playlist` (common-python-utils): a
  VirtualDJ `.m3u` or `.csv` export, another `.m3u`, a CSV with title and
  artist columns, rows pasted from DJ software, or plain `Title - Artist`
  lines (nothing labels the two there; the person can swap them). `POST .../dj-songs/parse` saves nothing; the person reviews and
  fixes the rows first. Formats from other DJ tools are added as samples of
  their exports arrive.
- A DJ plans several contests, rounds and heats in one playlist, so each song of an
  import says its own division, round and heat. The rounds are planned and
  imported at different times, so the import is the person's **whole** list
  for each round of a division it names, and leaves that division's other
  rounds, and other divisions, alone. Each division goes through the shared reconcile engine on its own, so a
  song planned for two contests is two entries. One preview shows what is
  kept, given another round or heat, renamed, added and removed across them, and the
  import refuses (409) when any of those lists changed since that preview.
- Songs with no round are a group like a round: importing the finals leaves
  them alone. The exception is the same song (by its identity, below)
  imported for a round that has no entry for it: the entry with no round is
  given that round, rather than the song being planned twice.
- A song that changes round between two rounds that are both imported is one
  entry given another round. When only its new round is imported, the old one
  still has it, and it shows as planned twice.
- A song that does not say its round at all (the field left out, not null)
  makes the import its division's whole list, and a kept entry keeps its
  round. An import that names a division and has no songs for it empties it.
- An entry's identity across imports (`import_key`) is its file path when
  the list carries one, else its normalized title and artist as imported. A
  hand edit does not change it, so an edited song stays the same entry when
  the list is imported again, and keeps the edit while its line in the
  export is unchanged.
- A rename is the same file with a new title (kept by path, its line
  changed), or a likely match on title and artist. It keeps the entry's id
  and takes the imported values.

### Matching

- `mini_app_polis.music.match_level`: `exact`, `likely` or `possible`
  (common-python-utils, thresholds in one config there). Computed when a
  list is read, never stored.
- Across the **whole event** for now. `level` and `contest_type` are kept so
  matching can later be limited to the same level or contest type (e.g.
  Jack & Jill only); `dj_songs.MATCH_SCOPE` is the one switch.
- A DJ sees, for each of their songs, the match level and the other entry's
  song text (`Title (Remix) - Artist`): never who has it, which division it
  is for, or its file path, which can name the person.
- A song can be checked the same way before it is on a list: by title and, if
  known, artist. The answer is the same match level and song text, and saves
  nothing.
- A person also sees which of their own songs they have planned twice, with
  the division, round and heat of the other. Other DJs never see it.
- Managers see every entry with whose list it is on, every matching pair
  between people, and, apart from those, the songs one person has planned
  twice: each at every level, possible matches included.

### The same round

- Two people with songs for the same round of a division (contest type
  included: Novice JnJ is not Novice Strictly) are both told, so they can
  sort out who plays it. It is a flag and never stops anything: DJs do share
  a round, by heat for instance, and heats are not compared.
- Songs with no round count only against others with no round.
- A DJ learns only that someone else has songs there, never who or which, and
  only about a round they have songs for, are importing or ask about before
  adding. Managers have every list, so they see who shares what.

## Consequences

- Organizers can see duplicates across DJs before the event, and each DJ can
  make their own call from the matching song's text.
- Matching at read time costs a few seconds for thousands of entries; an
  event's lists are well below that. Only pairs sharing an exact key or a
  title word few entries have are compared.
- Level and contest type, entered freely, will need standardizing per event
  before matching is limited by them.
