"""The Drive layer (services/drive.py) over a real DriveFacade and a fake service.

Covers docs/DRIVE.md "Configuration", "Folder layout" (names, sanitizing,
find-or-create, the 1-hour cache and its clearing on a failed event copy) and
``softDeleteOnDrive``. No network: the Google client is the in-memory fake in
drive_fakes.py.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from mini_app_polis.google import drive as facade_module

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
        drive.upload_song_file(
            b"x", filename="f", mime_type="audio/mpeg", season_year="2027", division="C"
        ),
        drive.share_song_file("f", ["a@b.co"]),
        drive.soft_delete("f"),
        drive.rename_file("f", "n"),
        drive.copy_song_to_event_folder(
            "s",
            submission_id="sub",
            filename="f",
            season_year="2027",
            event_name="E",
            division="C",
        ),
        drive.ensure_event_folder(season_year="2027", event_name="E"),
        drive.share_with_reader("f", "a@b.co"),
        drive.remove_reader("f", "a@b.co"),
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


# --- upload ---------------------------------------------------------------------


async def test_upload_goes_to_season_and_division_folders(
    svc: FakeDriveService,
) -> None:
    file_id, folder_id = await drive.upload_song_file(
        b"bytes",
        filename="Ada_Classic_2027_v01.mp3",
        mime_type="audio/mpeg",
        season_year="2027",
        division="  Pro/Am  ",
        app_properties={"deejaytools_song_id": "song_1"},
    )
    assert svc.folder_path(folder_id) == ["2027", "Pro-Am"]
    f = svc.files_by_id[file_id]
    assert f["name"] == "Ada_Classic_2027_v01.mp3"
    assert f["parents"] == [folder_id]
    assert f["appProperties"] == {"deejaytools_song_id": "song_1"}
    (create,) = (c for c in svc.ops("files.create") if "media_body" in c)
    assert create["supportsAllDrives"] is True


async def test_the_song_folder_is_the_one_an_upload_goes_into(
    svc: FakeDriveService,
) -> None:
    folder_id = await drive.song_folder_id(season_year="2027", division="  Pro/Am  ")
    assert svc.folder_path(folder_id) == ["2027", "Pro-Am"]
    _, uploaded_into = await drive.upload_song_file(
        b"x",
        filename="f.mp3",
        mime_type="audio/mpeg",
        season_year="2027",
        division="Pro/Am",
    )
    assert uploaded_into == folder_id


async def test_upload_with_empty_division_uses_unknown(svc: FakeDriveService) -> None:
    _, folder_id = await drive.upload_song_file(
        b"x", filename="f.mp3", mime_type="audio/mpeg", season_year="2027", division=""
    )
    assert svc.folder_path(folder_id) == ["2027", "unknown"]


async def test_share_delegates_to_the_facade(svc: FakeDriveService) -> None:
    result = await drive.share_song_file(
        "file_1", (e for e in [" A@B.co ", None, "a@b.co", "bad"])
    )
    assert result.shared == ["a@b.co"]
    assert result.failed == []
    (perm,) = svc.ops("permissions.create")
    assert perm["body"] == {"role": "reader", "type": "user", "emailAddress": "a@b.co"}
    assert perm["sendNotificationEmail"] is False


async def test_share_leaves_out_clerk_test_addresses(svc: FakeDriveService) -> None:
    result = await drive.share_song_file(
        "file_1", ["E2E-Dancer+Clerk_Test@deejaytools.com", "a@b.co"]
    )
    assert result.shared == ["a@b.co"]
    assert result.failed == []
    (perm,) = svc.ops("permissions.create")
    assert perm["body"]["emailAddress"] == "a@b.co"


async def test_share_to_only_test_addresses_calls_drive_not_at_all(
    svc: FakeDriveService,
) -> None:
    result = await drive.share_with_reader("folder_1", "e2e-staff+clerk_test@x.com")
    assert (result.shared, result.failed) == ([], [])
    assert svc.ops("permissions.create") == []


# --- event folder access ---------------------------------------------------------


async def test_event_folder_is_created_where_copies_go(svc: FakeDriveService) -> None:
    folder_id = await drive.ensure_event_folder(
        season_year="2027", event_name="Swing / Fling"
    )
    assert svc.folder_path(folder_id) == ["2027", "Events", "Swing - Fling"]
    # Found again, not made twice.
    drive.clear_drive_folder_cache()
    assert (
        await drive.ensure_event_folder(season_year="2027", event_name="Swing / Fling")
        == folder_id
    )


async def test_failed_event_folder_resolution_drops_the_cache(
    svc: FakeDriveService,
) -> None:
    await drive.ensure_event_folder(season_year="2027", event_name="E")
    svc.fail_list = RuntimeError("drive down")
    with pytest.raises(RuntimeError):
        await drive.ensure_event_folder(season_year="2028", event_name="E")
    svc.fail_list = None
    lookups = len(svc.ops("files.list"))
    await drive.ensure_event_folder(season_year="2027", event_name="E")
    assert len(svc.ops("files.list")) > lookups  # looked up again, not cached


async def test_share_with_reader_shares_one_address(svc: FakeDriveService) -> None:
    result = await drive.share_with_reader("folder_1", " DJ@Example.com ")
    assert result.shared == ["dj@example.com"]
    (perm,) = svc.ops("permissions.create")
    assert perm["fileId"] == "folder_1"
    assert perm["body"] == {
        "role": "reader",
        "type": "user",
        "emailAddress": "dj@example.com",
    }


async def test_remove_reader_removes_only_that_readers_permission(
    svc: FakeDriveService,
) -> None:
    svc.permissions_page_size = 2  # the permissions come back over pages
    svc.permissions_by_file["folder_1"] = [
        {"id": "p1", "type": "user", "role": "reader", "emailAddress": "dj@x.co"},
        {"id": "p2", "type": "user", "role": "writer", "emailAddress": "dj@x.co"},
        {"id": "p3", "type": "user", "role": "reader", "emailAddress": "other@x.co"},
        {"id": "p4", "type": "domain", "role": "reader"},
        {"id": "p5", "type": "user", "role": "reader", "emailAddress": "DJ@x.co"},
    ]
    assert await drive.remove_reader("folder_1", " dj@X.co") == 2
    assert [p["id"] for p in svc.permissions_by_file["folder_1"]] == ["p2", "p3", "p4"]
    assert {d["permissionId"] for d in svc.ops("permissions.delete")} == {"p1", "p5"}
    assert all(d["supportsAllDrives"] for d in svc.ops("permissions.delete"))
    # Nothing left to remove: safe to repeat.
    assert await drive.remove_reader("folder_1", "dj@x.co") == 0


# --- event copy -----------------------------------------------------------------


async def test_event_copy_folder_chain_and_tag(svc: FakeDriveService) -> None:
    source = svc.add_file("orig.mp3", ["x"])
    result = await drive.copy_song_to_event_folder(
        source,
        submission_id="sub_1",
        filename="Ada_Classic_2027_v01.mp3",
        season_year="2027",
        event_name="Spring / Classic ",
        division="Classic",
        subfolder="Finals",
    )
    assert result.reused is False
    assert svc.folder_path(result.folder_id) == [
        "2027",
        "Events",
        "Spring - Classic",
        "Classic",
        "Finals",
    ]
    (copy,) = svc.ops("files.copy")
    assert copy["fileId"] == source
    assert copy["body"] == {
        "parents": [result.folder_id],
        "name": "Ada_Classic_2027_v01.mp3",
        "appProperties": {"deejaytools_submission_id": "sub_1"},
    }


async def test_event_copy_without_subfolder_sits_in_division(
    svc: FakeDriveService,
) -> None:
    result = await drive.copy_song_to_event_folder(
        "src",
        submission_id="sub_1",
        filename="f.mp3",
        season_year="2027",
        event_name="E",
        division="Classic",
    )
    assert svc.folder_path(result.folder_id) == ["2027", "Events", "E", "Classic"]


async def test_event_copy_reuses_a_tagged_copy(svc: FakeDriveService) -> None:
    first = await drive.copy_song_to_event_folder(
        "src",
        submission_id="sub_1",
        filename="f.mp3",
        season_year="2027",
        event_name="E",
        division="Classic",
    )
    second = await drive.copy_song_to_event_folder(
        "src",
        submission_id="sub_1",
        filename="f.mp3",
        season_year="2027",
        event_name="E",
        division="Classic",
    )
    assert second.reused is True
    assert second.file_id == first.file_id
    assert len(svc.ops("files.copy")) == 1


# --- folder cache ---------------------------------------------------------------


async def _upload(season: str = "2027") -> str:
    _, folder = await drive.upload_song_file(
        b"x", filename="f", mime_type="audio/mpeg", season_year=season, division="C"
    )
    return folder


async def test_folders_are_cached_within_the_hour(
    svc: FakeDriveService, clock: Clock
) -> None:
    await _upload()
    assert len(folder_lookups(svc)) == 2
    clock.now += 3599
    await _upload()
    assert len(folder_lookups(svc)) == 2


async def test_folder_cache_expires_after_an_hour(
    svc: FakeDriveService, clock: Clock
) -> None:
    await _upload()
    clock.now += 3600
    await _upload()
    assert len(folder_lookups(svc)) == 4
    # The facade's own cache was emptied, not just ours.
    clock.now += 10
    await _upload()
    assert len(folder_lookups(svc)) == 4


async def test_failed_event_copy_drops_the_whole_cache(
    svc: FakeDriveService, clock: Clock
) -> None:
    await _upload()  # caches 2027 and 2027/C
    assert facade_module.FOLDER_CACHE
    svc.fail_copy = RuntimeError("Drive down")
    with pytest.raises(RuntimeError, match="Drive down"):
        await drive.copy_song_to_event_folder(
            "src",
            submission_id="s",
            filename="f",
            season_year="2027",
            event_name="E",
            division="C",
        )
    assert facade_module.FOLDER_CACHE == {}
    before = len(folder_lookups(svc))
    await _upload()
    assert len(folder_lookups(svc)) == before + 2


async def test_failed_folder_resolution_in_a_copy_also_drops_the_cache(
    svc: FakeDriveService, clock: Clock
) -> None:
    await _upload()
    svc.fail_list = RuntimeError("stale parent")
    with pytest.raises(RuntimeError, match="stale parent"):
        await drive.copy_song_to_event_folder(
            "src",
            submission_id="s",
            filename="f",
            season_year="2027",
            event_name="E",
            division="C",
        )
    assert facade_module.FOLDER_CACHE == {}


async def test_failed_upload_does_not_drop_the_cache(
    svc: FakeDriveService, clock: Clock
) -> None:
    await _upload()
    cached = dict(facade_module.FOLDER_CACHE)
    svc.fail_list = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await _upload("2028")
    assert facade_module.FOLDER_CACHE == cached


async def test_a_folder_deleted_under_the_cache_recovers_after_a_failed_copy(
    svc: FakeDriveService, clock: Clock
) -> None:
    first = await drive.copy_song_to_event_folder(
        "src",
        submission_id="a",
        filename="f",
        season_year="2027",
        event_name="E",
        division="C",
    )
    # Someone deletes the event folder chain in Drive; the cached ids are dead.
    for fid in list(svc.files_by_id):
        if svc.files_by_id[fid]["name"] in {"Events", "E", "C"}:
            del svc.files_by_id[fid]
    svc.fail_copy = RuntimeError("parent not found")
    with pytest.raises(RuntimeError):
        await drive.copy_song_to_event_folder(
            "src",
            submission_id="b",
            filename="f",
            season_year="2027",
            event_name="E",
            division="C",
        )
    svc.fail_copy = None
    retry = await drive.copy_song_to_event_folder(
        "src",
        submission_id="b",
        filename="f",
        season_year="2027",
        event_name="E",
        division="C",
    )
    assert retry.folder_id != first.folder_id
    assert retry.folder_id in svc.files_by_id


# --- soft delete and rename -------------------------------------------------------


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


async def test_a_test_upload_carries_the_test_tag(
    svc: FakeDriveService, test_files: None
) -> None:
    file_id, _ = await drive.upload_song_file(
        b"bytes",
        filename="f.mp3",
        mime_type="audio/mpeg",
        season_year="2027",
        division="Classic",
        app_properties={"deejaytools_song_id": "song_1"},
    )
    assert svc.files_by_id[file_id]["appProperties"] == {
        "deejaytools_song_id": "song_1",
        "deejaytools_test_file": "1",
    }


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


async def test_a_test_event_copy_carries_both_tags(
    svc: FakeDriveService, test_files: None
) -> None:
    await drive.copy_song_to_event_folder(
        "src",
        submission_id="sub_1",
        filename="f.mp3",
        season_year="2027",
        event_name="E",
        division="Classic",
    )
    (copy,) = svc.ops("files.copy")
    assert copy["body"]["appProperties"] == {
        "deejaytools_submission_id": "sub_1",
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


async def test_rename_is_a_noop_when_the_name_matches(svc: FakeDriveService) -> None:
    file_id = svc.add_file("same.mp3", ["p"])
    assert await drive.rename_file(file_id, "same.mp3") is False
    assert svc.ops("files.update") == []


async def test_rename_updates_a_different_name(svc: FakeDriveService) -> None:
    file_id = svc.add_file("old.mp3", ["p"])
    assert await drive.rename_file(file_id, "new.mp3") is True
    assert svc.files_by_id[file_id]["name"] == "new.mp3"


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
