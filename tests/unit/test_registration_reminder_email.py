"""The reminder email's text and the one Brevo call that carries them all."""

from __future__ import annotations

from api_deejaytools.models import Event
from api_deejaytools.routers.admin_registration_emails import (
    reminder_payload,
    reminder_text,
)

EVENT = Event(id="e1", name="The Open", start_date="2026-11-26", end_date="2026-11-29")
LINK = "https://deejaytools.com/event-submissions/e1"


def test_the_email_names_the_event_the_entries_and_the_link() -> None:
    text = reminder_text(EVENT, "Ada", ["Classic: Ada & Bob", "Teams: Us"], LINK)
    assert text.startswith("Hi Ada,\n")
    assert "The Open (2026-11-26 to 2026-11-29)" in text
    assert "\n- Classic: Ada & Bob\n- Teams: Us\n" in text
    assert f"\n{LINK}\n" in text


def test_someone_with_no_name_on_file_is_still_greeted() -> None:
    assert reminder_text(EVENT, "", ["Classic: A"], LINK).startswith("Hi there,\n")


def test_each_person_has_their_own_version() -> None:
    payload = reminder_payload(
        EVENT,
        "from@example.test",
        LINK,
        {"a@x.test": ("Ada", ["Classic: A"]), "c@x.test": ("Cy", ["Masters: C"])},
    )
    assert "to" not in payload
    # Brevo ignores a version's text unless the call has one of its own.
    assert payload["textContent"]
    first, second = payload["messageVersions"]
    assert first["to"] == [{"email": "a@x.test"}]
    assert "Masters" not in first["textContent"]
    assert "Hi Cy," in second["textContent"]
