"""``POST /v1/admin/events/{id}/registrations/reminder-emails`` (docs/API.md).

Emails the dancers whose registration likely has a song on file, asking them
to submit it to the event. Who they are is
``admin_registration_songs.registration_songs``' answer, the list the admin
has just confirmed; this only sends. Admin only, behind
``deejaytools.registrations.write`` held through a role, like that list: that
someone has a song they have not submitted is not event staff's to know.

One person gets one email, naming each of their entries and the song on file
for it; in production the site owner is blind-copied on every one. All of them
go to Brevo in one call, so either every email is accepted and every entry is
marked, or none is. An entry emailed about within ``REMIND_AGAIN_MS`` is left
out, so a second click, or a retry after an unclear failure, does not write
to anyone twice.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from mini_app_polis.logger import LOG_FAILURE, get_logger, with_log_prefix
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Caller, require_scope
from ..clock import now_ms
from ..config import get_settings
from ..database import get_db_session
from ..domain import event_dates
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    error_body,
    success,
)
from ..models import Event, EventRegistration, Song
from ..services import brevo, change_feed
from ..services.event_purchases import SENDER_NAME, web_app
from ..validation import ZodModel
from ..zod_types import trimmed, zod_body
from .admin_registration_songs import EventId, registration_songs, songs_on_file

logger = get_logger()

router = APIRouter(prefix="/v1/admin", tags=["admin-event-registrations"])

#: Most entries one send may name: Brevo takes up to 1000 emails, and 2000
#: recipients with the blind copies, in one call.
MAX_ENTRIES = 1000


class ReminderEmailsBody(ZodModel):
    """Body of ``POST /v1/admin/events/{id}/registrations/reminder-emails``."""

    registration_ids: list[Annotated[str, trimmed(min_length=1, max_length=64)]] = (
        Field(
            ...,
            min_length=1,
            max_length=MAX_ENTRIES,
            description="The entries to email about, as the admin confirmed them.",
        )
    )


class ReminderEmailsData(BaseModel):
    """What a send did."""

    emailed: int = Field(..., description="People emailed, one email each.")
    entries: int = Field(..., description="Entries those emails were about.")


class ReminderEmailsResponse(Envelope[ReminderEmailsData]):
    """A send's counts."""

    data: ReminderEmailsData = Field(..., description="The counts.")


def entry_line(entry: EventRegistration, song: str) -> str:
    """An entry in an email, with the song on file for it under it."""
    dancers = " & ".join(d for d in (entry.dancer_1, entry.dancer_2) if d)
    return f"{entry.division}: {dancers}\n  Your song: {song}"


def reminder_text(event: Event, name: str, lines: list[str], link: str) -> str:
    """One person's email. ``name`` is their first; ``lines`` are their entries."""
    return (
        f"Hi {name or 'there'},\n\n"
        f"{event.name} ({event_dates(event.start_date, event.end_date)}) has you on its "
        "registration list, but no song has been submitted yet for:\n\n"
        + "\n".join(f"- {line}" for line in lines)
        + "\n\nIt looks like you already have the music on DeejayTools, as named "
        "above. Uploading a song does not enter it in an event, so it still needs to be "
        f"submitted. You can do that here:\n{link}\n\n"
        "If this is not you, or the event already has your music, you can "
        "ignore this email.\n"
    )


def reminder_payload(
    event: Event,
    sender: str,
    copy_to: str | None,
    link: str,
    people: dict[str, tuple[str, list[str]]],
) -> dict[str, Any]:
    """Every email as one Brevo call: a version each, so nobody sees anyone
    else. ``people`` is each address's first name and entries; ``copy_to`` is
    blind-copied on each, except one that is to them anyway; None: nobody is."""
    return {
        "sender": {"name": SENDER_NAME, "email": sender},
        "subject": f"Submit your song for {event.name}",
        # Brevo lets a version carry its own text only when there is one here.
        "textContent": f"Submit your song for {event.name}:\n{link}\n",
        "messageVersions": [
            {
                "to": [{"email": email}],
                **(
                    {"bcc": [{"email": copy_to}]}
                    if copy_to and email.lower() != copy_to.lower()
                    else {}
                ),
                "textContent": reminder_text(event, name, lines, link),
            }
            for email, (name, lines) in people.items()
        ],
    }


@router.post(
    "/events/{id}/registrations/reminder-emails",
    response_model=ReminderEmailsResponse,
    summary="Email dancers who likely have a song on file to submit it",
    description=(
        "Emails the owner of the best candidate song of each entry in "
        "registration_ids, one email a person, naming the event and their "
        "entries and linking to submitting a song. Only entries that GET "
        "/v1/admin/events/{id}/registrations/songs-on-file answers with "
        "reminder_due true are emailed about; any other id is ignored. All "
        "the emails are accepted or none is. Requires "
        "deejaytools.registrations.write (admin only)."
    ),
    responses={
        400: {"model": ErrorResponse, "description": "Invalid body."},
        401: {"model": ErrorResponse, "description": "Missing or invalid token."},
        403: {"model": ErrorResponse, "description": "Lacks the scope."},
        404: {"model": ErrorResponse, "description": "No such event."},
        409: {"model": ErrorResponse, "description": "Email is not set up."},
        502: {"model": ErrorResponse, "description": "Brevo did not take them."},
    },
)
async def send_reminder_emails(
    id: EventId,
    request: Request,
    caller: Caller = Depends(require_scope("deejaytools.registrations.write")),
    body: ReminderEmailsBody = Depends(zod_body(ReminderEmailsBody)),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Email the confirmed entries' dancers."""
    event = await session.get(Event, id)
    if event is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Event not found")
    # One send at a time per event: a double click finds the first one's marks.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:slot))"),
        {"slot": f"registration-reminder-emails:{id}"},
    )
    wanted = set(body.registration_ids)
    due = {
        row["registration_id"]: row
        for row in await registration_songs(session, event)
        if row["reminder_due"] and row["registration_id"] in wanted
    }
    if not due:
        return success({"emailed": 0, "entries": 0})
    settings = get_settings()
    key, addresses = settings.brevo_api_key, settings.feedback_addresses
    if not key or addresses is None:
        raise api_error(409, ErrorCode.BAD_REQUEST, "Email is not set up")

    entries = (
        await session.scalars(
            select(EventRegistration)
            .where(EventRegistration.id.in_(due))
            .order_by(EventRegistration.position)
        )
    ).all()
    best = {id_: row["candidates"][0]["song_id"] for id_, row in due.items()}
    songs = {
        s.song_id: s
        for s in await songs_on_file(session, Song.id.in_(set(best.values())))
    }
    names: dict[str, str] = {}
    lines: dict[str, list[str]] = defaultdict(list)
    for entry in entries:
        recipient = due[entry.id]["recipient"]
        song = songs[best[entry.id]]
        names[recipient["email"]] = song.owner_first or recipient["name"]
        lines[recipient["email"]].append(entry_line(entry, song.own_label))
    people = {email: (names[email], lines[email]) for email in lines}
    link = f"{web_app(request.headers.get('origin'))}/event-submissions/{event.id}"

    sender, owner = addresses
    copy_to = owner if brevo.delivers() else None
    failure = await brevo.send(
        key,
        reminder_payload(event, sender, copy_to, link, people),
        "registration reminder",
    )
    if failure is not None:
        await session.rollback()
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"registration_reminder_emails_failed event={id} "
                f"user={caller.user_id} people={len(people)} {failure}",
            )
        )
        return JSONResponse(
            status_code=502,
            content=error_body(
                ErrorCode.INTERNAL, "The emails could not be sent. Nobody was emailed."
            ),
        )
    now = now_ms()
    for entry in entries:
        entry.reminded_at = now
    change_feed.record(
        session,
        "event_registrations",
        change_feed.SUMMARY,
        {"event_id": id, "kind": "reminder-emails", "emailed": len(people)},
        covers=["event_registrations"],
    )
    await session.commit()
    return success({"emailed": len(people), "entries": len(entries)})
