"""DJ song lists (``dj_songs``): import keys, the rename rule and matching."""

from __future__ import annotations

import pytest
from mini_app_polis.music import MatchLevel

from api_deejaytools.dj_songs import (
    MatchEntry,
    SongRef,
    find_matches,
    import_key,
    matches_by_entry,
    matches_of,
    rename_score,
    song_text,
)


def test_import_key_prefers_the_file_path() -> None:
    assert import_key("Neon", "Juno", "/Music/A.mp3") == import_key(
        "Retitled", "Someone", "/music/a.mp3"
    )
    assert import_key("Neon", "Juno", "C:\\Music\\A.mp3") == import_key(
        "x", "y", "c:/music/a.mp3"
    )
    assert import_key("Neon Harbor", "Juno Park", None) == import_key(
        "neon harbor!", "JUNO PARK", "  "
    )
    assert import_key("Neon", "Juno", None) != import_key("Neon", "Juno", "/a.mp3")


def test_rename_score() -> None:
    same_file = rename_score(
        SongRef("Old", "A", "/m/a.mp3"), SongRef("New", "B", "/M/A.mp3")
    )
    assert same_file == 10.0
    assert (
        rename_score(SongRef("Neon Harbor", "Juno"), SongRef("neon harbor", "juno"))
        == 3.0
    )
    assert (
        rename_score(
            SongRef("Neon Harbor", "Juno"), SongRef("Neon Harbor (Club Mix)", "Juno")
        )
        == 2.0
    )
    assert (
        rename_score(SongRef("Neon Harbor", "Juno"), SongRef("Danger", "Blake")) is None
    )
    # A different path is no rename on its own.
    assert (
        rename_score(SongRef("A", "B", "/1.mp3"), SongRef("C", "D", "/2.mp3")) is None
    )


def _entry(id: str, user: str, title: str, artist: str, **kw: str) -> MatchEntry:
    return MatchEntry(id=id, user_id=user, title=title, artist=artist, **kw)


def test_find_matches_across_people_only() -> None:
    entries = [
        _entry("a1", "ann", "Neon Harbor", "Juno Park"),
        _entry("a2", "ann", "Neon Harbor", "Juno Park"),  # her own repeat: no match
        _entry("b1", "bob", "neon harbor", "juno park"),
        _entry("b2", "bob", "Stand By Me", "Ben King"),
        _entry("c1", "cy", "Stand By Me", "Florence Bright"),
        _entry("c2", "cy", "Neon Harbour", "Juno Parks"),
        _entry("c3", "cy", "Danger", "Blake Hart"),
    ]
    found = {(m.a, m.b): m.level for m in find_matches(entries)}
    assert found[("a1", "b1")] is MatchLevel.EXACT
    assert found[("a2", "b1")] is MatchLevel.EXACT
    assert found[("b2", "c1")] is MatchLevel.POSSIBLE
    assert found[("b1", "c2")] is MatchLevel.POSSIBLE
    assert ("a1", "a2") not in found
    assert not any("c3" in pair for pair in found)
    # Strongest first.
    levels = [m.level for m in find_matches(entries)]
    assert levels == sorted(levels, key=["exact", "likely", "possible"].index)


def test_find_matches_within_one_persons_songs() -> None:
    entries = [
        _entry("a1", "ann", "Neon Harbor", "Juno Park"),
        _entry("a2", "ann", "neon harbor", "Juno Park"),
        _entry("a3", "ann", "Danger", "Blake Hart"),
        _entry("b1", "bob", "Neon Harbor", "Juno Park"),
    ]
    (match,) = find_matches(entries, own=True)
    assert ((match.a, match.b), match.level) == (("a1", "a2"), MatchLevel.EXACT)


def test_find_matches_scope_can_be_narrowed() -> None:
    entries = [
        _entry("a", "ann", "Neon Harbor", "Juno Park", level="Novice"),
        _entry("b", "bob", "Neon Harbor", "Juno Park", level="Advanced"),
    ]
    assert len(find_matches(entries)) == 1
    assert find_matches(entries, scope="level") == []
    assert find_matches(entries, scope="contest_type") != []


def test_matches_by_entry_and_song_text() -> None:
    entries = [
        _entry("a", "ann", "Neon Harbor", "Juno Park"),
        _entry("b", "bob", "Neon Harbor", "Juno Park"),
    ]
    by_entry = matches_by_entry(find_matches(entries))
    assert by_entry["a"] == [("b", MatchLevel.EXACT)]
    assert by_entry["b"] == [("a", MatchLevel.EXACT)]
    assert song_text("Neon", "Juno") == "Neon - Juno"
    assert song_text("Neon", "Juno", "Club Mix") == "Neon (Club Mix) - Juno"
    assert song_text("Neon", "", "Club Mix") == "Neon (Club Mix)"


def test_matches_of_one_song_strongest_first() -> None:
    entries = [
        _entry("cover", "ann", "Neon Harbor", "Someone Else"),
        _entry("mix", "bob", "Neon Harbor (Club Mix)", "Juno Park"),
        _entry("same", "bob", "neon harbor", "JUNO PARK"),
        _entry("none", "ann", "Fade", "Kit Marlowe"),
    ]
    assert matches_of("Neon Harbor", "Juno Park", entries) == [
        ("same", MatchLevel.EXACT),
        ("mix", MatchLevel.LIKELY),
        ("cover", MatchLevel.POSSIBLE),
    ]
    # With no artist the title alone makes it possible, a typo in it included.
    for title in ("Neon Harbor", "Neon Harbr"):
        assert matches_of(title, "", entries) == [
            ("cover", MatchLevel.POSSIBLE),
            ("mix", MatchLevel.POSSIBLE),
            ("same", MatchLevel.POSSIBLE),
        ]
    no_artist = [_entry("bare", "ann", "Neon Harbor", "")]
    assert matches_of("Neon Harbor", "", no_artist) == [("bare", MatchLevel.EXACT)]
    assert matches_of("Danger", "Blake Hart", entries) == []


def test_many_entries_compare_few_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    import random

    import api_deejaytools.dj_songs as dj_songs

    # Counted, not timed: a clock bound fails on a slow or traced runner.
    compared = 0
    real = dj_songs.match_level

    def counting(a: tuple[str, str], b: tuple[str, str]) -> MatchLevel:
        nonlocal compared
        compared += 1
        return real(a, b)

    monkeypatch.setattr(dj_songs, "match_level", counting)
    rng = random.Random(7)
    words = [f"word{n}" for n in range(400)] + ["love", "you", "the", "night"] * 20
    entries = [
        _entry(
            f"e{i}",
            f"dj{i % 8}",
            " ".join(rng.choice(words) for _ in range(3)),
            f"Artist {i % 120}",
        )
        for i in range(2400)
    ]
    # Every list plays a few of the same songs.
    entries += [_entry(f"x{d}", f"dj{d}", "Neon Harbor", "Juno Park") for d in range(8)]
    found = find_matches(entries)
    every_pair = len(entries) * (len(entries) - 1) // 2
    assert compared < every_pair // 20
    exact = {(m.a, m.b) for m in found if m.level is MatchLevel.EXACT}
    assert ("x0", "x1") in exact
