"""The genres written into every song file's tags (docs/AUDIO-TAGGING.md).

deejaytools-worker-cog writes the tags (ADR-0020); the API decides what
they are (``song_builds.pipeline.song_tags``, ``drive_jobs.fx_jobs``), and
the genres are constants of the contract with DJ software.
"""

from __future__ import annotations

#: A competition routine's genre: DJ software selects an event's routines as
#: one set on this value.
SONG_GENRE = "_Routine_"

#: An FX file's genre (ADR-0015), so an event's FX select as one set too.
FX_GENRE = "_FX_"
