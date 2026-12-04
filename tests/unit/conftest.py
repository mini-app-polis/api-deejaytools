"""Unit fixtures: nothing provisioned — no database, no network, no app client.

Settings is validated when first read and requires a database URL, so an
inert placeholder is set for the tests that read configuration. Nothing in
this layer imports a database driver, so it is never connected to.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault(
    "DEEJAYTOOLS_DATABASE_URL", "postgresql://unit@localhost:1/never_connected_test"
)
# Request metrics never publish from a test run (no CloudWatch credentials).
os.environ["CLOUDWATCH_METRICS_ENABLED"] = "false"


@pytest.fixture(autouse=True)
def _fresh_drive_clients() -> None:
    """Drop the Drive clients a previous test cached."""
    from api_deejaytools.services import drive

    drive.reset_drive_clients()


@pytest.fixture(autouse=True)
def _drive_as_production(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive files are real users' unless a test says otherwise: no test-file
    tag, and deletes go to ``_deprecated``. ENVIRONMENT is not production
    here, which would make every file a test file."""
    from api_deejaytools.services import drive

    monkeypatch.setattr(drive, "_marks_test_files", lambda: False)
