"""``/v1/event-purchases`` (docs/API.md, ADR-0017): buying an event.

A signed-in person enters the event's details and is sent to Stripe's Checkout
page to pay. The purchase holds the details; there is no event until Stripe
confirms the payment (services/event_purchases.py).

A person has one unpaid purchase at a time. Starting again returns the same
Checkout page for the same event, and otherwise closes the old page before it
opens a new one, so one person cannot end up paying twice.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Any, Literal

import sentry_sdk
from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from mini_app_polis.logger import LOG_FAILURE, get_logger, with_log_prefix
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Caller, require_scope
from ..clock import now_ms
from ..config import get_settings
from ..database import get_db_session
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    error_body,
    success,
    success_list,
)
from ..models import EventPurchase, User
from ..services import event_purchases, stripe
from ..zod_types import zod_body
from .events import EventDetailsBody, require_dates_in_order

logger = get_logger()

router = APIRouter(prefix="/v1/event-purchases", tags=["event-purchases"])

#: The web page the buyer starts from and comes back to.
RETURN_PATH = "/add-event"

UNAVAILABLE = "Buying an event is not available right now"
BEING_CONFIRMED = (
    "Your last payment is still being confirmed. Wait for it before starting another."
)

Status = Literal["pending", "paid", "failed", "expired", "refunded", "disputed"]


class StartPurchaseBody(EventDetailsBody):
    """Body of ``POST /v1/event-purchases``: the event, as an admin would
    create it."""

    @field_validator("start_date", "end_date")
    @classmethod
    def _real_date(cls, value: str) -> str:
        # Nobody looks at it before it is paid for, so 2026-02-31 stops here.
        try:
            date.fromisoformat(value)
        except ValueError:
            raise ValueError("Must be a real date") from None
        return value


class OfferData(BaseModel):
    """What buying an event costs, when it can be bought."""

    available: bool = Field(..., description="Whether an event can be bought now.")
    amount: int | None = Field(
        None,
        description="Price in the currency's smallest unit (cents); null: unavailable.",
    )
    currency: str | None = Field(
        None, description="ISO currency code, lower case; null: unavailable."
    )


class OfferResponse(Envelope[OfferData]):
    """The offer."""

    data: OfferData = Field(..., description="The offer.")


class PurchaseData(BaseModel):
    """One of the caller's purchases."""

    id: str = Field(..., description="Purchase id.")
    status: Status = Field(
        ...,
        description=(
            "pending (not paid, or being confirmed), paid, failed, expired, "
            "refunded or disputed."
        ),
    )
    name: str = Field(..., description="Event name.")
    start_date: str = Field(..., description="First day, YYYY-MM-DD, local.")
    end_date: str = Field(..., description="Last day, YYYY-MM-DD, local.")
    timezone: str = Field(..., description="IANA timezone of the dates.")
    amount: int = Field(..., description="Price before discounts, smallest unit.")
    currency: str = Field(..., description="ISO currency code, lower case.")
    amount_paid: int | None = Field(None, description="What was paid; null: not paid.")
    checkout_url: str | None = Field(
        None, description="Where to pay; null once it can no longer be paid there."
    )
    event_id: str | None = Field(
        None, description="The event it made; null until paid, or once deleted."
    )
    created_at: int = Field(..., description="Started, epoch ms.")
    updated_at: int = Field(..., description="Last updated, epoch ms.")


class PurchaseResponse(Envelope[PurchaseData]):
    """One purchase."""

    data: PurchaseData = Field(..., description="The purchase.")


class PurchaseListResponse(Envelope[list[PurchaseData]]):
    """The caller's purchases, newest first."""

    data: list[PurchaseData] = Field(..., description="The purchases.")


AUTH: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks the route's scope."},
}


def map_purchase(row: EventPurchase) -> dict[str, Any]:
    """A purchase on the wire."""
    payable = row.status == "pending" and row.checkout_expires_at > now_ms()
    return {
        "id": row.id,
        "status": row.status,
        "name": row.name,
        "start_date": row.start_date,
        "end_date": row.end_date,
        "timezone": row.timezone,
        "amount": row.amount,
        "currency": row.currency,
        "amount_paid": row.amount_paid,
        "checkout_url": row.checkout_url if payable else None,
        "event_id": row.event_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _site(request: Request) -> str:
    """The web app's address: where the request came from when that is one of
    ours, so a payment started on a site comes back to it."""
    origins = get_settings().DEEJAYTOOLS_CORS_ORIGINS
    origin = request.headers.get("origin")
    return (origin if origin in origins else origins[0]).rstrip("/")


def _report(what: str, exc: stripe.StripeError) -> None:
    sentry_sdk.capture_exception(exc)
    logger.error(with_log_prefix(LOG_FAILURE, f"{what}: {exc}"))


async def _settle_unpaid(
    session: AsyncSession,
    config: stripe.StripeConfig,
    user_id: str,
    body: StartPurchaseBody,
    price: stripe.Price,
) -> EventPurchase | None:
    """The caller's unpaid purchase, when it is for this same event at this
    price and can still be paid. Any other is closed, so that only the next one
    can be; one already paid is refused (409)."""
    row = (
        await session.execute(
            select(EventPurchase)
            .where(EventPurchase.user_id == user_id, EventPurchase.status == "pending")
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    page = await stripe.get_checkout_session(config, row.stripe_session_id)
    if page.status == "complete":
        raise api_error(409, ErrorCode.BAD_REQUEST, BEING_CONFIRMED)
    if page.status == "open":
        same = (
            row.name,
            row.start_date,
            row.end_date,
            row.timezone,
            row.stripe_price_id,
            row.amount,
            row.currency,
        ) == (
            body.name,
            body.start_date,
            body.end_date,
            body.timezone,
            price.id,
            price.amount,
            price.currency,
        )
        if same:
            return row
        try:
            await stripe.expire_checkout_session(config, row.stripe_session_id)
        except stripe.StripeError:
            # Paid between the two calls: say so rather than sell a second one.
            page = await stripe.get_checkout_session(config, row.stripe_session_id)
            if page.status == "complete":
                raise api_error(409, ErrorCode.BAD_REQUEST, BEING_CONFIRMED) from None
            if page.status != "expired":
                raise
    row.status = "expired"
    row.updated_at = now_ms()
    # Before the next one is added: a person has one pending purchase.
    await session.flush()
    return None


@router.get(
    "/offer",
    response_model=OfferResponse,
    summary="What an event costs",
    description=(
        "Intentionally public. The price of an event, and whether one can be "
        "bought now: not while Stripe is not set up or does not answer."
    ),
)
async def get_offer() -> dict[str, Any]:
    """What an event costs. Intentionally public."""
    config = stripe.stripe_config(get_settings())
    if config is not None:
        try:
            price = await stripe.get_shown_price(config)
            return success(
                {
                    "available": True,
                    "amount": price.amount,
                    "currency": price.currency,
                }
            )
        except stripe.StripeError as exc:
            _report("event_offer_failed", exc)
    return success({"available": False, "amount": None, "currency": None})


@router.post(
    "",
    status_code=201,
    response_model=PurchaseResponse,
    summary="Start buying an event",
    description=(
        "Takes the event's details and answers a purchase with the address of "
        "the Stripe page to pay on (checkout_url). There is no event until the "
        "payment is confirmed. The price is Stripe's, never the request's. "
        "Starting again for the same event answers the same purchase while it "
        "can still be paid; for another, the earlier one is closed and expired. "
        "Requires deejaytools.event-purchases.write, which every signed-in "
        "person holds."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid event details."},
        409: {
            "model": ErrorResponse,
            "description": (
                "Buying is unavailable, or the caller's last payment is still "
                "being confirmed."
            ),
        },
        502: {"model": ErrorResponse, "description": "Stripe did not answer."},
    },
)
async def start_purchase(
    request: Request,
    caller: Caller = Depends(require_scope("deejaytools.event-purchases.write")),
    body: StartPurchaseBody = Depends(zod_body(StartPurchaseBody)),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Start buying an event."""
    require_dates_in_order(body.start_date, body.end_date)
    config = stripe.stripe_config(get_settings())
    if config is None:
        raise api_error(409, ErrorCode.BAD_REQUEST, UNAVAILABLE)
    # One start at a time per person: a double click must not open two pages.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:slot))"),
        {"slot": f"event-purchase:{caller.user_id}"},
    )
    try:
        price = await stripe.get_price(config)
        unpaid = await _settle_unpaid(session, config, caller.user_id, body, price)
        if unpaid is not None:
            return success(map_purchase(unpaid))
        purchase_id = str(uuid.uuid4())
        back = f"{_site(request)}{RETURN_PATH}?purchase={purchase_id}"
        # The row is committed only with its page's address. If that fails the
        # buyer never learns the address, so it cannot be paid unrecorded.
        page = await stripe.create_checkout_session(
            config,
            purchase_id=purchase_id,
            price=price,
            email=await session.scalar(
                select(User.email).where(User.id == caller.user_id)
            ),
            success_url=back,
            cancel_url=f"{back}&cancelled=1",
        )
    except stripe.StripeError as exc:
        await session.rollback()
        _report(f"event_purchase_failed user={caller.user_id}", exc)
        return JSONResponse(
            status_code=502,
            content=error_body(ErrorCode.INTERNAL, "Stripe did not answer"),
        )
    now = now_ms()
    row = EventPurchase(
        id=purchase_id,
        user_id=caller.user_id,
        name=body.name,
        start_date=body.start_date,
        end_date=body.end_date,
        timezone=body.timezone,
        amount=price.amount,
        currency=price.currency,
        status="pending",
        stripe_price_id=price.id,
        stripe_session_id=page.id,
        checkout_url=page.url,
        checkout_expires_at=page.expires_at,
        created_at=now,
        updated_at=now,
        next_check_at=now + event_purchases.FIRST_CHECK_MS,
    )
    session.add(row)
    await session.commit()
    return success(map_purchase(row))


@router.get(
    "",
    response_model=PurchaseListResponse,
    summary="The caller's purchases",
    description=(
        "The caller's own purchases, newest first. Requires "
        "deejaytools.event-purchases.read, which every signed-in person holds."
    ),
    responses=AUTH,
)
async def list_purchases(
    caller: Caller = Depends(require_scope("deejaytools.event-purchases.read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """The caller's purchases."""
    rows = await session.scalars(
        select(EventPurchase)
        .where(EventPurchase.user_id == caller.user_id)
        .order_by(EventPurchase.created_at.desc(), EventPurchase.id)
    )
    return success_list([map_purchase(row) for row in rows])


@router.get(
    "/{id}",
    response_model=PurchaseResponse,
    summary="One of the caller's purchases",
    description=(
        "How a purchase stands. Someone else's is 404, as an unknown one. "
        "Requires deejaytools.event-purchases.read, which every signed-in "
        "person holds."
    ),
    responses={**AUTH, 404: {"model": ErrorResponse, "description": "No such one."}},
)
async def get_purchase(
    id: Annotated[str, Path(description="Purchase id.")],
    caller: Caller = Depends(require_scope("deejaytools.event-purchases.read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """One of the caller's purchases."""
    row = await session.get(EventPurchase, id)
    if row is None or row.user_id != caller.user_id:
        raise api_error(404, ErrorCode.NOT_FOUND, "Purchase not found")
    return success(map_purchase(row))
