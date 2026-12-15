"""The Drive layer (services/drive.py) over a real DriveFacade and a fake service.

Covers docs/DRIVE.md "Configuration", "Folder layout" (names, sanitizing,
find-or-create and the 1-hour cache) and
``softDeleteOnDrive``. No network: the Google client is the in-memory fake in
drive_fakes.py.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from api_deejaytools.config import get_settings
from api_deejaytools.services import drive

from ..drive_fakes import FakeDriveService, fake_facade

ROOT = "root"
NOT_CONFIGURED = "Google Drive environment variables are not configured"
# The real switch, before conftest's autouse fixture replaces it.
MARKS_TEST_FILES = drive._marks_test_files


class Clock:
    """A settable monotonic clock for the folder-cache TTL."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(
        settings,
        "GOOGLE_CREDENTIALS_JSON",
        json.dumps({"client_email": "sa@x.iam", "private_key": "KEY"}),
    )
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_PARENT_FOLDER_ID", ROOT)


@pytest.fixture
def svc(configured: None, monkeypatch: pytest.MonkeyPatch) -> FakeDriveService:
    facade, service = fake_facade()
    monkeypatch.setattr(drive, "_build_facade", lambda email, key: facade)
    return service


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(drive, "_clock", c)
    return c


@pytest.fixture(autouse=True)
def _empty_folder_cache() -> Any:
    drive.clear_drive_folder_cache()
    yield
    drive.clear_drive_folder_cache()


def folder_lookups(service: FakeDriveService) -> list[str]:
    return [
        kw["q"] for kw in service.ops("files.list") if "appProperties" not in kw["q"]
    ]


# --- sanitize_folder_name -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Spring Classic", "Spring Classic"),
        ("A/B\\C", "A-B-C"),
        ("  Spring \t\n  Classic  ", "Spring Classic"),
        ("", "unknown"),
        ("   ", "unknown"),
        ("2027", "2027"),
        ("/", "-"),
    ],
)
def test_sanitize_folder_name(raw: str, expected: str) -> None:
    assert drive.sanitize_folder_name(raw) == expected


# --- configuration --------------------------------------------------------------


@pytest.mark.parametrize(
    "missing",
    ["GOOGLE_CREDENTIALS_JSON", "GOOGLE_DRIVE_PARENT_FOLDER_ID"],
)
@pytest.mark.parametrize("value", [None, ""])
async def test_every_operation_fails_fast_when_unconfigured(
    configured: None,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
    value: str | None,
) -> None:
    monkeypatch.setattr(get_settings(), missing, value)

    def no_client(*_: Any) -> Any:
        raise AssertionError("no client may be built")

    monkeypatch.setattr(drive, "_build_facade", no_client)
    assert drive.drive_configured() is False
    calls = [
        drive.song_folder_id(season_year="2027", division="C"),
        drive.find_song_file(key="k", value="v", season_year="2027", division="C"),
        drive.download_file("f"),
        drive.soft_delete("f"),
        drive.list_subfolders("f"),
        drive.trash_test_files(),
    ]
    for call in calls:
        with pytest.raises(drive.DriveNotConfiguredError) as info:
            await call
        assert str(info.value) == NOT_CONFIGURED


def test_drive_configured_when_both_are_set(configured: None) -> None:
    assert drive.drive_configured() is True


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        json.dumps({"private_key": "KEY"}),
        json.dumps({"client_email": "sa@x.iam"}),
        json.dumps({"client_email": "", "private_key": "KEY"}),
    ],
)
def test_unusable_credentials_json_counts_as_unconfigured(
    configured: None, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setattr(get_settings(), "GOOGLE_CREDENTIALS_JSON", raw)
    assert drive.drive_configured() is False


def test_credentials_use_drive_file_scope_and_the_files_key(
    configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Doppler stores the key file with the PEM's line breaks as real
    # newlines inside the JSON string; strict JSON would reject that.
    raw = (
        '{"client_email": "sa@x.iam", '
        '"private_key": "-----BEGIN-----\nabc\n-----END-----\n"}'
    )
    monkeypatch.setattr(get_settings(), "GOOGLE_CREDENTIALS_JSON", raw)
    seen: dict[str, Any] = {}

    class FakeFacade:
        def get_file_name(self, file_id: str) -> str:
            return f"name of {file_id}"

    def fake_from_info(info: dict[str, Any], *, scopes: list[str]) -> FakeFacade:
        seen["info"], seen["scopes"] = info, scopes
        return FakeFacade()

    monkeypatch.setattr(drive.DriveFacade, "from_service_account_info", fake_from_info)
    drive.reset_drive_clients()
    facade, root = drive._drive()
    assert root == ROOT
    assert facade.get_file_name("f1") == "name of f1"
    assert seen["scopes"] == ["https://www.googleapis.com/auth/drive"]
    assert seen["info"]["client_email"] == "sa@x.iam"
    assert seen["info"]["private_key"] == "-----BEGIN-----\nabc\n-----END-----\n"


# --- song folders ---------------------------------------------------------------


async def test_a_songs_folder_is_its_season_and_division(
    svc: FakeDriveService,
) -> None:
    folder_id = await drive.song_folder_id(season_year="2027", division="  Pro/Am  ")
    assert svc.folder_path(folder_id) == ["2027", "Pro-Am"]
    again = await drive.song_folder_id(season_year="2027", division="Pro/Am")
    assert again == folder_id


async def test_an_empty_division_is_the_unknown_folder(svc: FakeDriveService) -> None:
    folder_id = await drive.song_folder_id(season_year="2027", division="")
    assert svc.folder_path(folder_id) == ["2027", "unknown"]


# --- folder cache ---------------------------------------------------------------


async def _song_folder(season: str = "2027") -> str:
    return await drive.song_folder_id(season_year=season, division="C")


async def test_folders_are_cached_within_the_hour(
    svc: FakeDriveService, clock: Clock
) -> None:
    await _song_folder()
    assert len(folder_lookups(svc)) == 2
    clock.now += 3599
    await _song_folder()
    assert len(folder_lookups(svc)) == 2


async def test_folder_cache_expires_after_an_hour(
    svc: FakeDriveService, clock: Clock
) -> None:
    await _song_folder()
    clock.now += 3600
    await _song_folder()
    assert len(folder_lookups(svc)) == 4
    # The facade's own cache was emptied, not just ours.
    clock.now += 10
    await _song_folder()
    assert len(folder_lookups(svc)) == 4


# --- soft delete ----------------------------------------------------------------


async def test_soft_delete_moves_into_deprecated_removing_all_parents(
    svc: FakeDriveService,
) -> None:
    file_id = svc.add_file("song.mp3", ["p1", "p2"])
    await drive.soft_delete(file_id)
    deprecated = svc.folder_id(ROOT, "_deprecated")
    assert deprecated is not None
    assert svc.files_by_id[file_id]["parents"] == [deprecated]
    (update,) = svc.ops("files.update")
    assert update["addParents"] == deprecated
    assert update["removeParents"] == "p1,p2"
    assert update["supportsAllDrives"] is True


async def test_soft_delete_reuses_an_existing_deprecated_folder(
    svc: FakeDriveService,
) -> None:
    a = svc.add_file("a", ["p"])
    b = svc.add_file("b", ["p"])
    await drive.soft_delete(a)
    await drive.soft_delete(b)
    assert svc.files_by_id[a]["parents"] == svc.files_by_id[b]["parents"]
    assert len([c for c in svc.ops("files.create")]) == 1


# --- test files ---------------------------------------------------------------


@pytest.fixture
def test_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process makes test files, as outside production."""
    monkeypatch.setattr(drive, "_marks_test_files", lambda: True)


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ("production", False),
        ("PRODUCTION", False),
        ("development", True),
        ("local", True),
        ("test", True),
    ],
)
def test_files_are_test_files_everywhere_but_production(
    monkeypatch: pytest.MonkeyPatch, environment: str, expected: bool
) -> None:
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", environment)
    assert MARKS_TEST_FILES() is expected


def test_a_song_files_app_properties_carry_the_test_tag_only_for_test_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    props = {"deejaytools_song_id": "song_1"}
    assert drive.song_app_properties(props) == props
    monkeypatch.setattr(drive, "_marks_test_files", lambda: True)
    assert drive.song_app_properties(props) == {
        "deejaytools_song_id": "song_1",
        "deejaytools_test_file": "1",
    }


async def test_a_test_soft_delete_goes_to_the_trash_not_deprecated(
    svc: FakeDriveService, test_files: None
) -> None:
    file_id = svc.add_file("song.mp3", ["p1"])
    await drive.soft_delete(file_id)
    assert svc.trashed(file_id)
    assert svc.files_by_id[file_id]["parents"] == ["p1"]
    assert svc.folder_id(ROOT, "_deprecated") is None


async def test_trash_test_files_trashes_only_tagged_files_anywhere(
    svc: FakeDriveService,
) -> None:
    tag = {"deejaytools_test_file": "1"}
    division = svc.add_path(ROOT, "2027", "Classic")
    finals = svc.add_path(ROOT, "2027", "Events", "E", "Classic", "Finals")
    deprecated = svc.add_path(ROOT, "_deprecated")
    tagged = [
        svc.add_file("a.mp3", [division], app_properties=tag),
        svc.add_file("b.mp3", [finals], app_properties=tag),
        svc.add_file("c.mp3", [deprecated], app_properties=tag),
    ]
    real = [
        svc.add_file("real.mp3", [division], app_properties={"x": "1"}),
        svc.add_file("old.mp3", [deprecated]),
    ]

    assert sorted(await drive.trash_test_files(dry_run=True)) == sorted(tagged)
    assert not any(svc.trashed(f) for f in tagged + real)

    assert sorted(await drive.trash_test_files()) == sorted(tagged)
    assert all(svc.trashed(f) for f in tagged)
    assert not any(svc.trashed(f) for f in real)
    assert not any(svc.trashed(f) for f in (division, finals, deprecated))


async def test_each_worker_thread_gets_its_own_client(
    configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # httplib2 is not thread-safe: concurrent to_thread calls must not share one.
    import asyncio
    import threading

    built: list[int] = []

    class FakeFacade:
        def __init__(self) -> None:
            built.append(threading.get_ident())
            self.thread = threading.get_ident()

        def owner(self) -> int:
            return self.thread

    monkeypatch.setattr(drive, "_build_facade", lambda email, key: FakeFacade())
    drive.reset_drive_clients()
    facade, _ = drive._drive()
    barrier = threading.Barrier(3)

    def call() -> tuple[int, int]:
        barrier.wait(timeout=5)
        return threading.get_ident(), facade.owner()  # type: ignore[attr-defined]

    results = await asyncio.gather(*(asyncio.to_thread(call) for _ in range(3)))
    assert all(thread == owner for thread, owner in results)
    assert len(set(built)) == 3
    assert facade.owner() == facade.owner()  # type: ignore[attr-defined]
    assert built.count(threading.get_ident()) == 1  # reused on the same thread
