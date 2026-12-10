"""A song given as a link on the Check a song page (ADR-0019).

Three kinds, each sent to SH Labs as it takes it and never fetched by the
API: a Spotify track (``spotifyTrackId``), an ISRC (``isrc``) or a direct
audio URL (``audioUrl``). :func:`parse_link` reads what a person typed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

LINK_MAX = 2048
"""The longest link accepted, in characters."""

Source = Literal["spotify", "isrc", "url"]

_SPOTIFY_ID = r"([0-9A-Za-z]{22})"
_SPOTIFY_URL = re.compile(
    r"https?://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?track/"
    + _SPOTIFY_ID
    + r"(?:[/?#].*)?",
    re.IGNORECASE,
)
_SPOTIFY_URI = re.compile(r"spotify:track:" + _SPOTIFY_ID)
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")


@dataclass(frozen=True, slots=True)
class MusicLink:
    """A parsed link: its kind, and the value SH Labs is sent under
    ``field``."""

    source: Source
    value: str

    @property
    def field(self) -> str:
        """The SH Labs request field this link goes in."""
        return {"spotify": "spotifyTrackId", "isrc": "isrc", "url": "audioUrl"}[
            self.source
        ]


def parse_link(text: str) -> MusicLink | None:
    """The link ``text`` names, or None when it is none of the three.

    A Spotify track link (``open.spotify.com/track/…``, with or without a
    locale, or ``spotify:track:…``) gives its track id. An ISRC is read with
    its hyphens and spaces left out and in capitals. Any other ``http`` or
    ``https`` address with a host is a direct audio URL, sent as typed.
    """
    raw = text.strip()
    if not raw or len(raw) > LINK_MAX:
        return None
    for pattern in (_SPOTIFY_URL, _SPOTIFY_URI):
        match = pattern.fullmatch(raw)
        if match:
            return MusicLink("spotify", match.group(1))
    if raw.lower().startswith("spotify:"):
        # A Spotify URI that is not a track (an album, a playlist).
        return None
    compact = re.sub(r"[\s-]", "", raw).upper()
    if _ISRC.fullmatch(compact):
        return MusicLink("isrc", compact)
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    if host == "spotify.com" or host.endswith(".spotify.com"):
        # A Spotify page that is not a track (an album, a playlist): judged
        # by the address's host, never by where the text appears in it.
        return None
    return MusicLink("url", raw)
