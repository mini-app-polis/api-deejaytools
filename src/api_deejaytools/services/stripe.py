"""The calls this service makes to Stripe (ADR-0017): an event's price, and the
Checkout session it is paid on.

Plain HTTPS to Stripe's API, whose requests are form-encoded. Every call raises
:class:`StripeError` when Stripe refuses it, does not answer, or answers
something else than expected, so a caller has one thing to handle. No card
details pass through here: the buyer gives those to Stripe's own page.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from ..config import Settings

API = "https://api.stripe.com/v1"
#: The version the answers read here are in, whatever the account's default.
API_VERSION = "2024-06-20"
#: Starting a purchase makes up to five calls inside the request's 30 s.
TIMEOUT_SECONDS = 5.0
#: How long the public offer may show a price read earlier.
PRICE_CACHE_SECONDS = 60.0

#: The last price read, by the settings it was read with. Per worker.
_shown: dict[StripeConfig, tuple[float, Price]] = {}


class StripeError(Exception):
    """Stripe did not do what was asked. Its text says why, for the log."""


@dataclass(frozen=True)
class StripeConfig:
    """What buying an event needs from settings."""

    secret_key: str
    webhook_secret: str
    price_id: str


@dataclass(frozen=True)
class Price:
    """What an event costs."""

    id: str
    amount: int
    """In the currency's smallest unit (cents)."""
    currency: str


@dataclass(frozen=True)
class CheckoutSession:
    """One Checkout page."""

    id: str
    status: str
    """open (can still be paid), complete or expired."""
    url: str | None
    """Where to pay; only while open."""
    expires_at: int
    """Epoch milliseconds."""


def stripe_config(settings: Settings) -> StripeConfig | None:
    """The Stripe settings, or None when any is missing: buying is off."""
    key = settings.DEEJAYTOOLS_STRIPE_SECRET_KEY
    webhook = settings.DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET
    price = settings.DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID
    if not key or not webhook or not price:
        return None
    return StripeConfig(key, webhook, price)


async def _call(
    config: StripeConfig,
    method: str,
    path: str,
    form: Mapping[str, str] | None = None,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {config.secret_key}",
        "Stripe-Version": API_VERSION,
    }
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            res = await client.request(
                method, f"{API}{path}", headers=headers, data=form
            )
        body = res.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise StripeError(f"{method} {path}: {exc!r}") from exc
    if not isinstance(body, dict):
        raise StripeError(f"{method} {path}: not an object")
    if not res.is_success:
        error = body.get("error")
        detail = error if isinstance(error, dict) else {}
        raise StripeError(
            f"{method} {path}: {res.status_code} "
            f"{detail.get('code') or detail.get('type')}: {detail.get('message')}"
        )
    return body


def _session(body: dict[str, Any]) -> CheckoutSession:
    try:
        return CheckoutSession(
            id=str(body["id"]),
            status=str(body["status"]),
            url=body.get("url"),
            expires_at=int(body["expires_at"]) * 1000,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise StripeError(f"not a Checkout session: {exc!r}") from exc


async def get_price(config: StripeConfig) -> Price:
    """The price an event is sold at now. Raises when it is not one fixed,
    one-time amount that is on sale."""
    body = await _call(config, "GET", f"/prices/{quote(config.price_id, safe='')}")
    amount, currency = body.get("unit_amount"), body.get("currency")
    if not body.get("active") or body.get("type") != "one_time":
        raise StripeError(f"price {config.price_id} is not an active one-time price")
    if not isinstance(amount, int) or not isinstance(currency, str):
        raise StripeError(f"price {config.price_id} has no fixed amount")
    return Price(config.price_id, amount, currency)


async def get_shown_price(config: StripeConfig) -> Price:
    """The price to show, at most a minute old: the public offer must not call
    Stripe for every visitor. What is charged is always read fresh."""
    now = time.monotonic()
    held = _shown.get(config)
    if held is not None and now - held[0] <= PRICE_CACHE_SECONDS:
        return held[1]
    price = await get_price(config)
    _shown.clear()
    _shown[config] = (now, price)
    return price


async def create_checkout_session(
    config: StripeConfig,
    *,
    purchase_id: str,
    price: Price,
    email: str | None,
    success_url: str,
    cancel_url: str,
) -> CheckoutSession:
    """A Checkout page for one event, carrying the purchase's id."""
    form = {
        "mode": "payment",
        "line_items[0][price]": price.id,
        "line_items[0][quantity]": "1",
        "client_reference_id": purchase_id,
        "metadata[purchase_id]": purchase_id,
        # On the payment too, so a refund or dispute says which purchase it is.
        "payment_intent_data[metadata][purchase_id]": purchase_id,
        "allow_promotion_codes": "true",
        "success_url": success_url,
        "cancel_url": cancel_url,
    }
    if email:
        form["customer_email"] = email
    session = _session(
        await _call(
            config, "POST", "/checkout/sessions", form, idempotency_key=purchase_id
        )
    )
    if not session.url:
        raise StripeError(f"session {session.id} has no address")
    return session


async def get_checkout_session(
    config: StripeConfig, session_id: str
) -> CheckoutSession:
    """A Checkout page as it stands now."""
    path = f"/checkout/sessions/{quote(session_id, safe='')}"
    return _session(await _call(config, "GET", path))


async def expire_checkout_session(config: StripeConfig, session_id: str) -> None:
    """Close an open Checkout page, so it cannot be paid. Raises when it is not
    open: it was paid, or it expired."""
    path = f"/checkout/sessions/{quote(session_id, safe='')}/expire"
    await _call(config, "POST", path)
