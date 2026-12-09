"""``POST /v1/webhooks/stripe`` (docs/API.md, ADR-0017): Stripe says that
something happened to a payment.

No credential: the gate is Stripe's signature over the exact bytes sent, checked
before anything else is done with them. It is not rate limited (middleware.py):
Stripe sends from a few addresses, and a refused delivery is a paid event that
waits.

Anything but a 2xx makes Stripe deliver again, for up to three days. So a
delivery this service has no use for is accepted, and one it could not act on is
not.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import sentry_sdk
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from mini_app_polis.logger import (
    LOG_FAILURE,
    LOG_WARNING,
    get_logger,
    with_log_prefix,
)
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..database import get_db_session
from ..errors import Envelope, ErrorCode, ErrorResponse, api_error, error_body, success
from ..services import event_purchases, stripe

logger = get_logger()

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])


class Received(BaseModel):
    """What Stripe is told."""

    received: bool = Field(True, description="Always true: it was dealt with.")


class ReceivedResponse(Envelope[Received]):
    """The success envelope around ``Received``."""

    data: Received = Field(..., description="The answer.")


class StripeDelivery(BaseModel):
    """A delivery whose signature was checked, and the keys it was checked with."""

    keys: stripe.StripeKeys = Field(..., description="The keys it was checked with.")
    event: dict[str, Any] = Field(..., description="The Stripe event, as sent.")


def require_stripe_signature() -> Callable[[Request], Awaitable[StripeDelivery]]:
    """The route's gate as a dependency: 400 unless Stripe signed the body with
    this endpoint's secret. With no Stripe keys set it is always refused."""

    async def _dependency(request: Request) -> StripeDelivery:
        keys = stripe.stripe_keys(get_settings())
        body = await request.body()
        signed = keys is not None and stripe.signature_valid(
            keys.webhook_secret, request.headers.get("stripe-signature"), body
        )
        if keys is None or not signed:
            logger.warning(
                with_log_prefix(
                    LOG_WARNING,
                    "stripe_webhook_refused "
                    + ("invalid signature" if keys else "Stripe is not set up"),
                )
            )
            raise api_error(400, ErrorCode.BAD_REQUEST, "Invalid signature")
        try:
            event = json.loads(body)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            raise api_error(400, ErrorCode.BAD_REQUEST, "Not a Stripe event")
        return StripeDelivery(keys=keys, event=event)

    return _dependency


@router.post(
    "/stripe",
    response_model=ReceivedResponse,
    summary="Stripe says something happened to a payment",
    description=(
        "Called by Stripe only: refused without a valid Stripe-Signature over "
        "the body. Brings the event purchase it is about in line with Stripe: "
        "a confirmed payment creates the event and makes the buyer its event "
        "manager. Safe to deliver more than once. Not rate limited."
    ),
    responses={
        400: {"model": ErrorResponse, "description": "Not signed by Stripe."},
        502: {
            "model": ErrorResponse,
            "description": "Stripe did not answer; it delivers again.",
        },
    },
)
async def stripe_webhook(
    delivery: StripeDelivery = Depends(require_stripe_signature()),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Act on a Stripe webhook delivery."""
    try:
        await event_purchases.handle_event(session, delivery.keys, delivery.event)
    except stripe.StripeError as exc:
        await session.rollback()
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"stripe_webhook_failed event={delivery.event.get('id')} "
                f"type={delivery.event.get('type')}: {exc}",
            )
        )
        return JSONResponse(
            status_code=502,
            content=error_body(ErrorCode.INTERNAL, "Stripe did not answer"),
        )
    return success({"received": True})
