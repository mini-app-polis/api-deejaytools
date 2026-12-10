"""A song given as a link (services/music_links.py): a Spotify track, an ISRC
or a direct audio URL, each read into what SH Labs is sent."""

from __future__ import annotations

import pytest

from api_deejaytools.services.music_links import LINK_MAX, MusicLink, parse_link

TRACK = "2JUDGXTQYGQZrVVUgq40Ke"


@pytest.mark.parametrize(
    "text",
    [
        f"https://open.spotify.com/track/{TRACK}",
        f"https://open.spotify.com/track/{TRACK}?si=abc123",
        f"https://open.spotify.com/intl-de/track/{TRACK}",
        f"http://open.spotify.com/track/{TRACK}/",
        f"spotify:track:{TRACK}",
        f"  https://open.spotify.com/track/{TRACK}  ",
    ],
)
def test_a_spotify_track_gives_its_id(text: str) -> None:
    assert parse_link(text) == MusicLink("spotify", TRACK)


@pytest.mark.parametrize(
    "text",
    [
        "https://open.spotify.com/album/1DFixLWuPkv3KT3TnV35m3",
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "spotify:album:1DFixLWuPkv3KT3TnV35m3",
        "https://open.spotify.com/track/short",
    ],
)
def test_a_spotify_address_that_is_not_a_track_is_refused(text: str) -> None:
    assert parse_link(text) is None


@pytest.mark.parametrize(
    "text", ["USRC17607839", "us-rc1-76-07839", "US RC1 76 07839", "usrc17607839"]
)
def test_an_isrc_is_read_without_hyphens_or_spaces_in_capitals(text: str) -> None:
    assert parse_link(text) == MusicLink("isrc", "USRC17607839")


@pytest.mark.parametrize(
    "text",
    [
        "https://example.com/music/routine.mp3",
        "http://files.example.org/a%20b.wav?download=1",
    ],
)
def test_any_other_web_address_is_an_audio_url_sent_as_typed(text: str) -> None:
    assert parse_link(text) == MusicLink("url", text)


@pytest.mark.parametrize(
    "text",
    [
        "https://example.com/open.spotify.com/album/1DFixLWuPkv3KT3TnV35m3",
        "https://open.spotify.com.example.com/album/1DFixLWuPkv3KT3TnV35m3",
        "https://example.com/?next=open.spotify.com",
    ],
)
def test_spotify_is_judged_by_the_host_not_by_the_text(text: str) -> None:
    assert parse_link(text) == MusicLink("url", text)


@pytest.mark.parametrize(
    "text",
    [
        "https://OPEN.SPOTIFY.COM/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "https://play.spotify.com/album/1DFixLWuPkv3KT3TnV35m3",
        "https://spotify.com/",
    ],
)
def test_any_spotify_page_that_is_not_a_track_is_refused(text: str) -> None:
    assert parse_link(text) is None


@pytest.mark.parametrize(
    "text",
    ["", "   ", "my song", "ftp://example.com/a.mp3", "https://", "USRC1760783"],
)
def test_anything_else_is_not_a_link(text: str) -> None:
    assert parse_link(text) is None


def test_a_link_past_the_limit_is_refused() -> None:
    assert parse_link("https://example.com/" + "a" * LINK_MAX) is None


@pytest.mark.parametrize(
    ("link", "field"),
    [
        (MusicLink("spotify", TRACK), "spotifyTrackId"),
        (MusicLink("isrc", "USRC17607839"), "isrc"),
        (MusicLink("url", "https://example.com/a.mp3"), "audioUrl"),
    ],
)
def test_each_kind_goes_in_its_sh_labs_field(link: MusicLink, field: str) -> None:
    assert link.field == field
