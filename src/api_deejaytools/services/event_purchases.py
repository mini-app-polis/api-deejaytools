"""Finishing an event purchase (ADR-0017): the event, its manager, the email.

What happened to a payment is always read from Stripe, never taken from what a
webhook says: a delivery names a payment, and the purchase is then brought in
line with how that payment stands. So a delivery that is repeated, late or out
of order does no harm, and the scheduler does the same work (``check_pending``)
for a purchase whose webhook never came.

A purchase's row is locked from before Stripe is asked until the result is
committed, so two deliveries at once make one event. The event, the buyer's
event-manager role and the purchase's status are one transaction. Discord and
the email come after it and cannot undo it.
"""

from __future__ import annotations

from typing import Any

from mini_app_polis.logger import (
    LOG_FAILURE,
    LOG_SUCCESS,
    LOG_WARNING,
    get_logger,
    with_log_prefix,
)
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..clock import now_ms
from ..config import get_settings
from ..event_creation import new_event
from ..models import EventPurchase, User
from ..staff import grant_event_role
from . import brevo, notifications, stripe

logger = get_logger()

FIRST_CHECK_MS = 10 * 60_000
"""How long a new purchase has before the scheduler asks Stripe about it: the
webhook normally settles it long before."""

CHECK_EVERY_MS = 15 * 60_000
"""How often it asks again, until the purchase is settled or its page expires
(within a day)."""

BATCH_SIZE = 5
"""Purchases checked, and emails sent, per pass."""

MAX_EMAIL_ATTEMPTS = 10
"""Tries before the buyer's email is given up on and reported: about three
hours (``brevo.backoff_ms``)."""

EMAIL_FAULT_KEY = "event_purchases.email"
SENDER_NAME = "DeejayTools"

#: Statuses from which a payment found paid makes the event. Not only pending:
#: money taken is honoured however the purchase came to be closed.
_UNPAID = ("pending", "expired", "failed")


class PurchaseMismatch(Exception):
    """Stripe says it is paid, but not at the price it was started with."""


class ConfirmationEmailFailed(Exception):
    """Brevo did not take a buyer's email. Its text is the reason."""


def web_app(origin: str | None) -> str:
    """The web app's address, without a trailing slash: ``origin`` when that is
    one of ours, else the first that is not a developer's own machine."""
    origins = get_settings().DEEJAYTOOLS_CORS_ORIGINS
    if origin not in origins:
        public = (known for known in origins if known.startswith("https://"))
        origin = next(public, origins[0])
    return origin.rstrip("/")


def event_link(row: EventPurchase, event_id: str) -> str:
    """The page the buyer runs their event from, on the site they bought it on."""
    return f"{row.site or web_app(None)}/events/{event_id}/manage"


def _money(amount: int | None, currency: str) -> str:
    return f"{(amount or 0) / 100:.2f} {currency.upper()}"


async def _locked(db: AsyncSession, purchase_id: str) -> EventPurchase | None:
    row: EventPurchase | None = (
        await db.execute(
            select(EventPurchase)
            .where(EventPurchase.id == purchase_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return row


async def _buyer(db: AsyncSession, row: EventPurchase) -> User:
    return (await db.execute(select(User).where(User.id == row.user_id))).scalar_one()


def _about(row: EventPurchase, buyer: User) -> list[str]:
    return [
        f"{row.name} ({row.start_date} – {row.end_date})",
        f"by {notifications.person_name(buyer.first_name, buyer.last_name, row.user_id)}",
        f"{_money(row.amount_paid, row.currency)} paid · purchase {row.id}",
    ]


async def settle(db: AsyncSession, keys: stripe.StripeKeys, purchase_id: str) -> None:
    """Bring an unpaid purchase in line with its Checkout page, and commit.

    Paid: the event, with the buyer as its event manager. Raises
    ``stripe.StripeError`` when Stripe cannot say. Does nothing to a purchase
    that has been paid for already.
    """
    row = await _locked(db, purchase_id)
    if row is None or row.status not in _UNPAID:
        await db.rollback()
        return
    payment = await stripe.get_payment(keys, row.stripe_session_id)
    now = now_ms()
    if not payment.paid:
        outcome = (
            "expired"
            if payment.page_status == "expired"
            else "failed"
            if payment.failed
            else None
        )
        if outcome is not None and row.status == "pending":
            row.status = outcome
            row.updated_at = now
            logger.info(
                with_log_prefix(
                    LOG_SUCCESS, f"event_purchase_{outcome} purchase={row.id}"
                )
            )
        await db.commit()
        return
    matches = (payment.amount, payment.currency) == (row.amount, row.currency)
    # Once refunded its price does not matter: that is how a mismatch is closed.
    if not matches and not payment.refunded:
        await db.rollback()
        _report_mismatch(purchase_id, payment)
        return
    row.amount_paid = payment.amount_paid
    row.stripe_payment_intent_id = payment.payment_intent_id
    row.paid_at = now
    row.updated_at = now
    buyer = await _buyer(db, row)
    if payment.refunded:
        # Paid and given back before this ran: there is nothing to make.
        row.status = "refunded"
        lines = [*_about(row, buyer), "refunded before its event was made"]
        await db.commit()
        notifications.announce_purchase("event purchase refunded", lines, alert=True)
        return
    event = new_event(
        name=row.name,
        start_date=row.start_date,
        end_date=row.end_date,
        timezone=row.timezone,
        created_by=row.user_id,
    )
    db.add(event)
    await db.flush()
    await grant_event_role(
        db,
        event_id=event.id,
        user_id=row.user_id,
        email=buyer.email or None,
        role="event-manager",
        granter=row.user_id,
    )
    row.status = "paid"
    row.event_id = event.id
    row.email_next_at = now
    lines = [*_about(row, buyer), event_link(row, event.id)]
    await db.commit()
    logger.info(
        with_log_prefix(
            LOG_SUCCESS, f"event_purchase_paid purchase={purchase_id} event={event.id}"
        )
    )
    notifications.announce_purchase("event bought", lines)


def _report_mismatch(purchase_id: str, payment: stripe.Payment) -> None:
    logger.error(
        with_log_prefix(
            LOG_FAILURE,
            f"event_purchase_mismatch purchase={purchase_id} "
            f"amount={payment.amount} currency={payment.currency}",
        )
    )
    notifications.report_fault_once(
        f"event_purchases.mismatch.{purchase_id}",
        f"event purchase · paid, but not its price (purchase {purchase_id})",
        PurchaseMismatch(purchase_id),
    )


async def _reverse(
    db: AsyncSession, keys: stripe.StripeKeys, found: stripe.Reversal
) -> None:
    """Record a refund or a dispute on its purchase, and tell the owner. The
    event is left alone: whether it goes is an admin's decision."""
    known = [
        column == value
        for column, value in (
            (EventPurchase.id, found.purchase_id),
            (EventPurchase.stripe_payment_intent_id, found.payment_intent_id),
        )
        if value
    ]
    purchase_id = (
        await db.scalar(select(EventPurchase.id).where(or_(*known))) if known else None
    )
    if purchase_id is None:
        _ignored("payment", found.payment_intent_id)
        return
    # The payment itself may not have been recorded yet.
    await settle(db, keys, purchase_id)
    row = await _locked(db, purchase_id)
    if row is None or row.status not in ("paid", "disputed"):
        await db.rollback()
        return
    if row.status == found.outcome:
        await db.rollback()
        return
    row.status = found.outcome
    row.updated_at = now_ms()
    lines = _about(row, await _buyer(db, row))
    lines.append(
        f"the event is still there: {event_link(row, row.event_id)}"
        if row.event_id
        else "its event has been deleted"
    )
    await db.commit()
    title = {
        "refunded": "event purchase refunded",
        "disputed": "event purchase disputed",
        "paid": "event purchase dispute won",
    }[found.outcome]
    logger.warning(
        with_log_prefix(LOG_WARNING, f"{title.replace(' ', '_')} id={purchase_id}")
    )
    notifications.announce_purchase(title, lines, alert=True)


def _ignored(kind: str, id_: str | None) -> None:
    logger.info(
        with_log_prefix(
            LOG_WARNING, f"stripe_event_ignored no purchase for {kind} {id_}"
        )
    )


async def handle_event(
    db: AsyncSession, keys: stripe.StripeKeys, event: dict[str, Any]
) -> None:
    """Act on one webhook delivery whose signature was checked.

    Only its type and the id it is about are read. Types not listed in
    ADR-0017, and payments for anything but an event, are ignored. Raises
    ``stripe.StripeError`` when Stripe cannot be asked: it delivers again.
    """
    kind = event.get("type")
    data = event.get("data")
    about = data.get("object") if isinstance(data, dict) else None
    id_ = about.get("id") if isinstance(about, dict) else None
    if not isinstance(kind, str) or not isinstance(id_, str):
        return
    if kind.startswith("checkout.session."):
        purchase_id = await db.scalar(
            select(EventPurchase.id).where(EventPurchase.stripe_session_id == id_)
        )
        if purchase_id is None:
            _ignored("session", id_)
            return
        await settle(db, keys, purchase_id)
    elif kind == "charge.refunded":
        refund = await stripe.get_refund(keys, id_)
        # Part of it given back leaves the purchase as it is.
        if refund.outcome == "refunded":
            await _reverse(db, keys, refund)
    elif kind in ("charge.dispute.created", "charge.dispute.closed"):
        await _reverse(db, keys, await stripe.get_dispute(keys, id_))


async def check_pending(db: AsyncSession, *, limit: int = BATCH_SIZE) -> int:
    """Ask Stripe about purchases still pending, and finish those that were
    paid. The number asked about.

    One that Stripe cannot say anything about waits for its next turn and does
    not hold up the others; the first such error is raised at the end, for the
    scheduler to report.
    """
    keys = stripe.stripe_keys(get_settings())
    if keys is None:
        return 0
    now = now_ms()
    rows = (
        await db.scalars(
            select(EventPurchase)
            .where(
                EventPurchase.status == "pending", EventPurchase.next_check_at <= now
            )
            .order_by(EventPurchase.next_check_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    ids = [row.id for row in rows]
    for row in rows:
        row.next_check_at = now + CHECK_EVERY_MS
    await db.commit()
    failure: stripe.StripeError | None = None
    for purchase_id in ids:
        try:
            await settle(db, keys, purchase_id)
        except stripe.StripeError as exc:
            await db.rollback()
            failure = failure or exc
    if failure is not None:
        raise failure
    return len(ids)


def _email(row: EventPurchase, event_id: str, sender: str, to: str) -> dict[str, Any]:
    return {
        "sender": {"name": SENDER_NAME, "email": sender},
        "to": [{"email": to}],
        "subject": f"Your event is ready: {row.name}",
        "textContent": (
            f"{row.name} ({row.start_date} to {row.end_date}) is on DeejayTools, "
            "and you are its event manager.\n\n"
            f"Set it up here:\n{event_link(row, event_id)}\n\n"
            "From there you can add floor trial sessions, bring in your "
            "registration list, and add your DJs and coordinators.\n\n"
            "The event is already public. You can change its name whenever you "
            "like, and move its dates by up to 30 days.\n"
        ),
    }


async def send_confirmations(db: AsyncSession, *, limit: int = BATCH_SIZE) -> int:
    """Email buyers whose event has been made, and retry the emails that
    failed. The number sent. They wait while email is not configured."""
    settings = get_settings()
    key, addresses = settings.brevo_api_key, settings.feedback_addresses
    if not key or addresses is None:
        return 0
    sent = 0
    for _ in range(limit):
        # One at a time, each committed: a failure must not repeat the others.
        row = (
            await db.scalars(
                select(EventPurchase)
                .where(EventPurchase.email_next_at <= now_ms())
                .order_by(EventPurchase.email_next_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        ).one_or_none()
        if row is None:
            break
        email = (await _buyer(db, row)).email
        if row.event_id is None or row.status != "paid" or not email:
            # The event is gone, or the money is: there is nothing to say.
            row.email_next_at = None
            await db.commit()
            continue
        failure = await brevo.send(
            key, _email(row, row.event_id, addresses[0], email), "event purchase"
        )
        now = now_ms()
        if failure is None:
            row.email_next_at = None
            row.emailed_at = now
            sent += 1
            notifications.clear_fault(EMAIL_FAULT_KEY)
        else:
            _email_failed(row, failure, now)
        await db.commit()
    await db.rollback()
    return sent


def _email_failed(row: EventPurchase, failure: str, now: int) -> None:
    row.email_attempts += 1
    logger.error(
        with_log_prefix(
            LOG_FAILURE,
            f"event_purchase_email_failed purchase={row.id} "
            f"attempts={row.email_attempts} {failure}",
        )
    )
    exc = ConfirmationEmailFailed(failure)
    if row.email_attempts >= MAX_EMAIL_ATTEMPTS:
        row.email_next_at = None
        notifications.report_fault(
            f"event purchase · buyer's email (gave up; purchase {row.id})", exc
        )
        return
    row.email_next_at = now + brevo.backoff_ms(row.email_attempts)
    notifications.report_fault_once(
        EMAIL_FAULT_KEY, "event purchase · buyer's email (will retry)", exc
    )
