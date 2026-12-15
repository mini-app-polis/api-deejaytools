"""The Google Drive layer (docs/DRIVE.md).

Every Drive call in this service goes through ``mini_app_polis.google.drive.
DriveFacade`` (ADR-0010 "Reuse from the ecosystem"); nothing here or elsewhere
calls googleapiclient directly. The facade is synchronous, so each call runs
in a worker thread with ``asyncio.to_thread`` and the event loop never blocks
on Google.

Folder layout, as docs/DRIVE.md "Folder layout"::

    <root>/
    ├── <seasonYear>/<division>/<processed_filename>          uploads
    ├── <seasonYear>/Events/<event>/<division>[/Finals|/Prelims]/<filename>
    ├── <seasonYear>/Events/<event>/FX/<category>/<filename>  event FX (copies)
    ├── FX/<title>.<ext>                                      the FX pool, tagged
    ├── FX/_originals/<filename>                              its uploads, untouched
    └── _deprecated/                                          soft deletes

Season year, division, event name and round subfolder go through
``sanitize_folder_name``; ``Events`` and ``_deprecated`` are literal.

deejaytools-worker-cog makes every file (ADR-0020): song builds, event
copies, the FX pool and its event copies, shares and folder trashing. What
is left here is what the API itself does in Drive: the folder a song's file
goes in and a file already uploaded for it (a build's claim), downloads,
soft deletes, an event's FX subfolders, and the test-file cleanup.

Credentials are the deejaytools service account's, from three
environment variables, with the ``drive`` scope: the account sees and changes
what is shared with it, the root folder and everything below it, whoever put
a file there. If any of the three is missing or empty, every operation raises
``DriveNotConfiguredError`` with the message
``Google Drive environment variables are not configured`` before touching
the network (nothing checks this at boot).

**Folder cache.** Resolved folder ids are reused for at most an hour, keyed by
``(parent, name)``. The ids actually live in DriveFacade's process-wide
``FOLDER_CACHE``, which has no expiry of its own (its key is
``"<parent>/<name>"``, i.e. the same ``(parent, name)``). The TTL is imposed
from here as a cache *generation*: the first lookup after a clear starts the
generation, and the first lookup an hour or more after that start empties
``FOLDER_CACHE`` (``clear_folder_cache()``) and starts a new one. Every
cached id was resolved inside the current generation, so none is ever reused
more than an hour after it was looked up; some are dropped earlier than an
hour, which costs one extra lookup each. This module is the only user of
``ensure_folder`` in this process, so nothing else fills or relies on that
cache.

**Test files.** Outside production every file made for this deployment is a
test file (development is contract-suite runs and manual testing, not real
users). Each carries the appProperty ``deejaytools_test_file=1``
(``song_app_properties`` for songs), and ``soft_delete`` puts the file in
the Drive trash instead of ``_deprecated``. ``trash_test_files`` trashes
every tagged file still in the tree, for the ones a test run never deleted
(``scripts/trash_test_drive_files.py``). Production tags nothing and keeps
moving deleted files to ``_deprecated``.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from mini_app_polis.google.drive import DriveFacade, clear_folder_cache
from mini_app_polis.logger import get_logger

from ..config import get_settings
from ..zod_coerce import js_words

logger = get_logger()

__all__ = [
    "DRIVE_SCOPE",
    "DriveNotConfiguredError",
    "FX_FOLDER",
    "NOT_CONFIGURED_MESSAGE",
    "Subfolder",
    "TEST_FILE_APP_PROPERTY",
    "clear_drive_folder_cache",
    "download_file",
    "drive_configured",
    "find_song_file",
    "is_test_address",
    "list_subfolders",
    "sanitize_folder_name",
    "soft_delete",
    "song_app_properties",
    "song_folder_id",
    "trash_test_files",
]

NOT_CONFIGURED_MESSAGE = "Google Drive environment variables are not configured"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
_TOKEN_URI = "https://oauth2.googleapis.com/token"

FX_FOLDER = "FX"
"""The FX pool's folder under the root, and the folder of an event's FX inside
the event's folder (ADR-0015)."""

DEPRECATED_FOLDER = "_deprecated"

TEST_ADDRESS_MARKER = "+clerk_test@"
"""What marks a Clerk test address (``name+clerk_test@domain``): the e2e and
contract suites' accounts. No Google account sits behind one, so Drive
refuses every share to it (``invalidSharingRequest``)."""

TEST_FILE_APP_PROPERTY = "deejaytools_test_file"
"""Drive appProperty, valued ``1``, on every file a non-production process
creates: how test files are told apart from real users' wherever they sit."""
_TEST_FILE_VALUE = "1"

FOLDER_CACHE_TTL_SECONDS = 60 * 60


class DriveNotConfiguredError(RuntimeError):
    """A Drive call was made with a service-account variable missing."""

    def __init__(self) -> None:
        super().__init__(NOT_CONFIGURED_MESSAGE)


def sanitize_folder_name(name: str) -> str:
    """A folder name as docs/DRIVE.md specifies: ``/`` and ``\\`` become ``-``, runs
    of whitespace collapse to one space, the ends are trimmed, and an empty
    result becomes ``unknown``.

    Removing backslashes also means no folder name needs the backslash escape
    the Drive query would otherwise want (``ensure_folder`` escapes only
    quotes).
    """
    cleaned = " ".join(js_words(name.replace("/", "-").replace("\\", "-")))
    return cleaned or "unknown"


# --- configuration and client ------------------------------------------------


@dataclass(frozen=True)
class _DriveConfig:
    email: str
    private_key: str
    root_folder_id: str


def _config() -> _DriveConfig:
    settings = get_settings()
    account = settings.google_service_account
    root = settings.GOOGLE_DRIVE_PARENT_FOLDER_ID
    if account is None or not root:
        raise DriveNotConfiguredError()
    email, key = account
    return _DriveConfig(email, key, root)


def _marks_test_files() -> bool:
    """Whether files this process creates are test files: everywhere but
    production. Tests replace it to pick a side."""
    return get_settings().ENVIRONMENT.lower() != "production"


def _with_test_tag(app_properties: dict[str, str] | None) -> dict[str, str] | None:
    """``app_properties`` plus the test-file tag when this process makes test
    files; unchanged otherwise."""
    if not _marks_test_files():
        return app_properties
    return {**(app_properties or {}), TEST_FILE_APP_PROPERTY: _TEST_FILE_VALUE}


def drive_configured() -> bool:
    """Whether the service account and the parent folder are both configured."""
    try:
        _config()
    except DriveNotConfiguredError:
        return False
    return True


def _build_facade(email: str, private_key: str) -> DriveFacade:
    return DriveFacade.from_service_account_info(
        {
            "type": "service_account",
            "client_email": email,
            "private_key": private_key,
            "token_uri": _TOKEN_URI,
        },
        scopes=[DRIVE_SCOPE],
    )


_thread_local = threading.local()
_client_generation = 0


def reset_drive_clients() -> None:
    """Make every thread build a fresh facade on its next call (tests)."""
    global _client_generation
    _client_generation += 1


def _thread_facade(email: str, private_key: str) -> DriveFacade:
    """This thread's facade, built on first use.

    One per thread, not one per process: googleapiclient's HTTP transport
    (httplib2) is not thread-safe, and every Drive call runs in a worker
    thread through ``asyncio.to_thread``. A shared client lets concurrent
    calls interleave on one connection and read each other's responses.
    """
    cache: dict[tuple[int, str, str], DriveFacade] = getattr(
        _thread_local, "facades", {}
    )
    _thread_local.facades = cache
    key = (_client_generation, email, private_key)
    for stale in [k for k in cache if k[0] != _client_generation]:
        del cache[stale]
    if key not in cache:
        cache[key] = _build_facade(email, private_key)
    return cache[key]


class _PerThreadFacade:
    """Looks like a DriveFacade; each method call runs on the calling
    thread's own facade. Resolve methods on the event loop, call them in the
    worker thread: ``await asyncio.to_thread(facade.copy_file, ...)``."""

    def __init__(self, email: str, private_key: str) -> None:
        self._email = email
        self._private_key = private_key

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            facade = _thread_facade(self._email, self._private_key)
            return getattr(facade, name)(*args, **kwargs)

        return call


def _drive() -> tuple[DriveFacade, str]:
    """The facade and the root folder id, or ``DriveNotConfiguredError``."""
    config = _config()
    facade = cast(DriveFacade, _PerThreadFacade(config.email, config.private_key))
    return facade, config.root_folder_id


# --- folder cache -------------------------------------------------------------

_clock: Callable[[], float] = time.monotonic
_generation_started_at: float | None = None


def clear_drive_folder_cache() -> None:
    """Drop every cached folder id (DriveFacade's ``FOLDER_CACHE``) and end
    the current cache generation."""
    global _generation_started_at
    clear_folder_cache()
    _generation_started_at = None


def _expire_folder_cache_if_due() -> None:
    global _generation_started_at
    now = _clock()
    if _generation_started_at is None:
        _generation_started_at = now
    elif now - _generation_started_at >= FOLDER_CACHE_TTL_SECONDS:
        clear_folder_cache()
        _generation_started_at = now


async def _ensure_folder(facade: DriveFacade, parent_id: str, name: str) -> str:
    """Find-or-create ``name`` under ``parent_id`` through the 1-hour cache."""
    _expire_folder_cache_if_due()
    return await asyncio.to_thread(facade.ensure_folder, parent_id, name)


# --- operations ---------------------------------------------------------------


async def _song_folder(
    facade: DriveFacade, root: str, season_year: str, division: str
) -> str:
    """``<root>/<season_year>/<division>/``, created on demand; an empty
    division gives the ``unknown`` folder."""
    year_id = await _ensure_folder(facade, root, sanitize_folder_name(season_year))
    return await _ensure_folder(facade, year_id, sanitize_folder_name(division))


async def song_folder_id(*, season_year: str, division: str) -> str:
    """The id of the folder a song's file goes in, created on demand
    (deejaytools-worker-cog uploads into it, ADR-0020)."""
    facade, root = _drive()
    return await _song_folder(facade, root, season_year, division)


def song_app_properties(app_properties: dict[str, str]) -> dict[str, str]:
    """The appProperties a song's file is stored with: these, with the
    test-file tag where files are marked as tests."""
    return _with_test_tag(app_properties) or {}


async def find_song_file(
    *, key: str, value: str, season_year: str, division: str
) -> tuple[str, str] | None:
    """A file already uploaded to ``<root>/<season_year>/<division>/`` with the
    appProperty ``key=value``, as ``(file_id, division_folder_id)``, or None.

    Lets a build interrupted between its Drive upload and recording the file
    id find that file again instead of uploading a second copy.
    """
    facade, root = _drive()
    division_id = await _song_folder(facade, root, season_year, division)
    ids = await asyncio.to_thread(
        facade.find_files_by_app_property, division_id, key=key, value=value
    )
    return (ids[0], division_id) if ids else None


async def download_file(file_id: str) -> bytes:
    """A file's bytes, read into memory (songs run to ~110 MiB).

    Every song's upload is below the root, which the service account reaches.
    """
    facade, _root = _drive()
    downloaded = await asyncio.to_thread(facade.download_file_bytes, file_id)
    return downloaded.data


def is_test_address(email: str | None) -> bool:
    """Whether ``email`` is a Clerk test address (``TEST_ADDRESS_MARKER``)."""
    return TEST_ADDRESS_MARKER in (email or "").lower()


async def soft_delete(file_id: str) -> None:
    """Move a file into ``<root>/_deprecated``, removing all its current parents.

    Nothing is permanently deleted. ``_deprecated`` is created if missing.
    (docs/DRIVE.md "softDeleteOnDrive".) Outside production the file goes to
    the Drive trash instead (recoverable), so test runs leave nothing in
    ``_deprecated``.
    """
    facade, root = _drive()
    if _marks_test_files():
        await asyncio.to_thread(facade.trash_file, file_id)
        return
    deprecated_id = await _ensure_folder(facade, root, DEPRECATED_FOLDER)
    await asyncio.to_thread(
        facade.move_file,
        file_id,
        new_parent_id=deprecated_id,
        remove_from_parents=True,
    )


@dataclass(frozen=True)
class Subfolder:
    """A folder directly inside another, with the name Drive has."""

    folder_id: str
    name: str


async def list_subfolders(folder_id: str) -> list[Subfolder]:
    """The untrashed folders directly inside ``folder_id``, by name.

    Only lists; nothing is created. Every folder below the root is listed,
    whoever created it. Drive errors propagate.
    """
    facade, _root = _drive()
    children = await asyncio.to_thread(facade.get_all_subfolders, folder_id)
    return sorted(
        (Subfolder(c.id, c.name) for c in children), key=lambda f: f.name.casefold()
    )


async def trash_test_files(*, dry_run: bool = False) -> list[str]:
    """Every untrashed file tagged ``deejaytools_test_file=1`` anywhere under
    the root, ``_deprecated`` included, moved to the Drive trash
    (recoverable); their ids. With ``dry_run`` nothing is trashed.

    Only tagged files are touched, so real users' files are left alone even
    when production shares the root. Folders are not trashed here; the event
    folder sweep trashes event folders once they hold nothing.
    """
    facade, root = _drive()
    found: list[str] = []
    pending = [root]
    while pending:
        folder = pending.pop()
        found.extend(
            await asyncio.to_thread(
                facade.find_files_by_app_property,
                folder,
                key=TEST_FILE_APP_PROPERTY,
                value=_TEST_FILE_VALUE,
            )
        )
        children = await asyncio.to_thread(facade.get_all_subfolders, folder)
        pending.extend(child.id for child in children)
    if not dry_run:
        for file_id in found:
            await asyncio.to_thread(facade.trash_file, file_id)
    return found
