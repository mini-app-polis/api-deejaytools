"""The reminder email's text and the one Brevo call that carries them all."""

from __future__ import annotations

from api_deejaytools.models import Event, EventRegistration
from api_deejaytools.routers.admin_registration_emails import (
    entry_line,
    reminder_payload,
    reminder_text,
)

EVENT = Event(id="e1", name="The Open", start_date="2026-11-26", end_date="2026-11-29")
LINK = "https://deejaytools.com/event-submissions/e1"


def test_the_email_names_the_event_the_entries_and_the_link() -> None:
    text = reminder_text(EVENT, "Ada", ["Classic: Ada & Bob", "Teams: Us"], LINK)
    assert text.startswith("Hi Ada,\n")
    assert "The Open (Nov 26–29, 2026)" in text
    assert "\n- Classic: Ada & Bob\n- Teams: Us\n" in text
    assert f"\n{LINK}\n" in text


def test_someone_with_no_name_on_file_is_still_greeted() -> None:
    assert reminder_text(EVENT, "", ["Classic: A"], LINK).startswith("Hi there,\n")


def test_an_entry_names_the_song_on_file_for_it() -> None:
    entry = EventRegistration(division="Classic", dancer_1="Ada", dancer_2="Bob")
    assert entry_line(entry, "Ada & Bob - Classic") == (
        "Classic: Ada & Bob\n  Your song: Ada & Bob - Classic"
    )
    solo = EventRegistration(division="Teams", dancer_1="Us", dancer_2=None)
    assert entry_line(solo, "Us - Teams").startswith("Teams: Us\n")


def test_each_person_has_their_own_version() -> None:
    payload = reminder_payload(
        EVENT,
        "from@example.test",
        "Owner@x.test",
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
    assert [v["bcc"] for v in payload["messageVersions"]] == (
        [[{"email": "Owner@x.test"}]] * 2
    )


def test_nobody_is_copied_on_an_email_to_the_owner_or_with_no_copy_address() -> None:
    people = {"owner@x.test": ("Kay", ["Classic: K"])}
    payload = reminder_payload(EVENT, "from@x.test", "Owner@x.test", LINK, people)
    assert "bcc" not in payload["messageVersions"][0]
    people = {"a@x.test": ("Ada", ["Classic: A"])}
    payload = reminder_payload(EVENT, "from@x.test", None, LINK, people)
    assert "bcc" not in payload["messageVersions"][0]
