"""The import reconcile engine (``reconcile``): kept, renamed, added, removed."""

from __future__ import annotations

from api_deejaytools.reconcile import (
    Incoming,
    Stored,
    fingerprint,
    is_stale,
    plan,
)


def _stored(*keys: str) -> list[Stored[str]]:
    return [
        Stored(id=f"s{i}", key=key, version="1", item=key) for i, key in enumerate(keys)
    ]


def _incoming(*keys: str) -> list[Incoming[str]]:
    return [Incoming(key=key, item=key) for key in keys]


def _same_first_letter(stored: str, incoming: str) -> float | None:
    """A toy rename rule: same first letter, scored by shared length."""
    if stored[:1] != incoming[:1]:
        return None
    return float(len(set(stored) & set(incoming)))


def _never(stored: str, incoming: str) -> float | None:
    return None


def test_kept_added_removed() -> None:
    result = plan(_stored("a", "b", "c"), _incoming("c", "a", "d"), _never)
    assert result.kept == [("s2", 0), ("s0", 1)]
    assert result.added == [2]
    assert result.removed == ["s1"]
    assert result.renamed == []
    assert result.counts() == {"kept": 2, "renamed": 0, "added": 1, "removed": 1}


def test_repeated_keys_are_reused_in_order() -> None:
    result = plan(_stored("a", "a", "b"), _incoming("a", "a", "a"), _never)
    assert result.kept == [("s0", 0), ("s1", 1)]
    assert result.added == [2]
    assert result.removed == ["s2"]


def test_repeated_keys_keep_the_preferred_pair_first() -> None:
    stored = [
        Stored(id=f"s{i}", key="a", version="1", item=p) for i, p in enumerate("xyz")
    ]
    incoming = [Incoming(key="a", item=p) for p in "wzx"]
    result = plan(stored, incoming, _never, prefer=lambda s, i: s == i)
    # z and x meet their own; w takes what is left.
    assert result.kept == [("s1", 0), ("s2", 1), ("s0", 2)]
    assert (result.added, result.removed) == ([], [])


def test_rename_pairs_leftovers_best_score_first() -> None:
    # "apple" was retitled "apples"; "avocado" is new; "banana" was removed.
    result = plan(
        _stored("apple", "banana"),
        _incoming("avocado", "apples"),
        _same_first_letter,
    )
    assert [(r.stored_id, r.index) for r in result.renamed] == [("s0", 1)]
    assert result.added == [0]
    assert result.removed == ["s1"]
    assert result.ambiguous == []


def test_each_item_is_in_at_most_one_rename() -> None:
    result = plan(_stored("ab"), _incoming("abc", "abd"), _same_first_letter)
    assert len(result.renamed) == 1
    assert len(result.added) == 1


def test_tied_rename_is_ambiguous() -> None:
    result = plan(_stored("ax"), _incoming("ay", "az"), _same_first_letter)
    assert [(r.stored_id, r.index) for r in result.renamed] == [("s0", 0)]
    assert result.ambiguous == ["s0"]
    assert result.added == [1]


def test_split_turns_a_rename_into_remove_and_add() -> None:
    result = plan(
        _stored("apple"), _incoming("apples"), _same_first_letter, split=["s0"]
    )
    assert result.renamed == []
    assert result.removed == ["s0"]
    assert result.added == [0]


def test_zero_scores_are_not_renames() -> None:
    result = plan(_stored("a"), _incoming("b"), lambda s, i: 0.0)
    assert result.renamed == []


def test_empty_lists() -> None:
    assert plan([], [], _never).counts() == {
        "kept": 0,
        "renamed": 0,
        "added": 0,
        "removed": 0,
    }
    assert plan(_stored("a"), [], _never).removed == ["s0"]
    assert plan([], _incoming("a"), _never).added == [0]


def test_fingerprint_and_staleness() -> None:
    stored = _stored("a", "b")
    made = plan(stored, _incoming("a"), _never)
    assert made.fingerprint == fingerprint(stored)
    assert not is_stale(made.fingerprint, stored)
    changed = [*stored[:1], Stored(id="s1", key="b", version="2", item="b")]
    assert is_stale(made.fingerprint, changed)
    assert is_stale(made.fingerprint, stored[:1])
    assert is_stale(made.fingerprint, list(reversed(stored)))
