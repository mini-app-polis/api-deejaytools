"""What passes between this service and Stripe (ADR-0017): an event's price, the
Checkout session it is paid on, how a payment stands, and checking that a
webhook request came from Stripe.

Plain HTTPS to Stripe's API, whose requests are form-encoded. Every call raises
:class:`StripeError` when Stripe refuses it, does not answer, or answers
something else than expected, so a caller has one thing to handle. No card
details pass through here: the buyer gives those to Stripe's own page.
"""

from __future__ import annotations

import hashlib
import hmac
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
#: What the webhook endpoint is subscribed to (ADR-0017;
#: scripts/setup_stripe.py).
WEBHOOK_EVENTS = (
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed",
    "checkout.session.expired",
    "charge.refunded",
    "charge.dispute.created",
    "charge.dispute.closed",
)
#: Starting a purchase makes up to five calls inside the request's 30 s.
TIMEOUT_SECONDS = 5.0
#: How long the public offer may show a price read earlier.
PRICE_CACHE_SECONDS = 60.0

#: The last price read, by the settings it was read with. Per worker.
_shown: dict[StripeConfig, tuple[float, Price]] = {}


class StripeError(Exception):
    """Stripe did not do what was asked. Its text says why, for the log."""


@dataclass(frozen=True)
class StripeKeys:
    """What following a payment needs from settings."""

    secret_key: str
    webhook_secret: str


@dataclass(frozen=True)
class StripeConfig(StripeKeys):
    """What buying an event needs from settings: the keys, and a price."""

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


@dataclass(frozen=True)
class Payment:
    """How the payment on a Checkout page stands."""

    page_status: str
    """open, complete or expired."""
    paid: bool
    """Paid, or nothing to pay after a full discount."""
    failed: bool
    """Finished on the page, and then the payment did not go through."""
    refunded: bool
    """Paid and refunded in full."""
    amount: int | None
    """Before discounts, in the currency's smallest unit."""
    amount_paid: int | None
    currency: str | None
    payment_intent_id: str | None


@dataclass(frozen=True)
class Reversal:
    """A refund or a dispute of a payment, as it stands now."""

    outcome: str
    """refunded, disputed (undecided), or paid (it stands)."""
    purchase_id: str | None
    payment_intent_id: str | None


def stripe_keys(settings: Settings) -> StripeKeys | None:
    """The keys, or None when either is missing. Enough to finish a purchase
    already started, when there is no price and so nothing on sale."""
    key = settings.DEEJAYTOOLS_STRIPE_SECRET_KEY
    webhook = settings.DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET
    return StripeKeys(key, webhook) if key and webhook else None


def stripe_config(settings: Settings) -> StripeConfig | None:
    """The Stripe settings, or None when any is missing: buying is off."""
    keys = stripe_keys(settings)
    price = settings.DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID
    if keys is None or not price:
        return None
    return StripeConfig(keys.secret_key, keys.webhook_secret, price)


async def _call(
    config: StripeKeys,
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


#: A finished page's payment that will not go through any more.
_FAILED_PAYMENTS = frozenset({"requires_payment_method", "canceled"})
#: Disputes decided for the seller, or closed without one.
_DISPUTES_WON = frozenset({"won", "warning_closed", "prevented"})


def _object(value: Any) -> dict[str, Any]:
    """An expanded object; empty when there is none."""
    return value if isinstance(value, dict) else {}


async def get_payment(keys: StripeKeys, session_id: str) -> Payment:
    """How the payment on a Checkout page stands now."""
    body = await _call(
        keys,
        "GET",
        f"/checkout/sessions/{quote(session_id, safe='')}"
        "?expand[]=payment_intent.latest_charge",
    )
    page = _session(body)
    intent = _object(body.get("payment_intent"))
    charge = _object(intent.get("latest_charge"))
    paid = page.status == "complete" and body.get("payment_status") in (
        "paid",
        "no_payment_required",
    )
    return Payment(
        page_status=page.status,
        paid=paid,
        failed=page.status == "complete"
        and not paid
        and intent.get("status") in _FAILED_PAYMENTS,
        refunded=paid and charge.get("refunded") is True,
        amount=body.get("amount_subtotal"),
        amount_paid=body.get("amount_total"),
        currency=body.get("currency"),
        payment_intent_id=intent.get("id"),
    )


def _reversal(body: dict[str, Any], outcome: str) -> Reversal:
    intent = _object(body.get("payment_intent"))
    return Reversal(
        outcome=outcome,
        purchase_id=_object(intent.get("metadata")).get("purchase_id"),
        payment_intent_id=intent.get("id"),
    )


async def get_refund(keys: StripeKeys, charge_id: str) -> Reversal:
    """What a charge's refunds come to: only one in full counts."""
    body = await _call(
        keys,
        "GET",
        f"/charges/{quote(charge_id, safe='')}?expand[]=payment_intent",
    )
    return _reversal(body, "refunded" if body.get("refunded") is True else "paid")


async def get_dispute(keys: StripeKeys, dispute_id: str) -> Reversal:
    """How a dispute stands. One that was lost took the money back."""
    body = await _call(
        keys,
        "GET",
        f"/disputes/{quote(dispute_id, safe='')}?expand[]=payment_intent",
    )
    status = body.get("status")
    if status == "lost":
        return _reversal(body, "refunded")
    return _reversal(body, "paid" if status in _DISPUTES_WON else "disputed")


#: How old a webhook request may be. Stripe signs each delivery anew.
SIGNATURE_TOLERANCE_SECONDS = 300


def signature_valid(
    secret: str, header: str | None, body: bytes, *, now: float | None = None
) -> bool:
    """Whether Stripe signed ``body``: its ``Stripe-Signature`` header holds the
    time and one or more signatures (two while a secret is being rolled) over
    the time and the exact bytes sent."""
    stamp, signatures = None, []
    for part in (header or "").split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            stamp = value
        elif name == "v1":
            signatures.append(value.encode())
    if stamp is None or not stamp.isascii() or not stamp.isdigit():
        return False
    current = time.time() if now is None else now
    if abs(current - int(stamp)) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = (
        hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256)
        .hexdigest()
        .encode()
    )
    return any([hmac.compare_digest(expected, given) for given in signatures])
