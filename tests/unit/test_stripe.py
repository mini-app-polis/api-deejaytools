"""services/stripe: what is sent to Stripe, and what any other answer becomes."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx

from api_deejaytools.services import stripe

CONFIG = stripe.StripeConfig("sk_test_key", "whsec_test", "price_event")
PRICE = {"active": True, "type": "one_time", "unit_amount": 9900, "currency": "usd"}


@pytest.fixture
def router() -> Iterator[respx.Router]:
    stripe._shown.clear()
    with respx.mock(assert_all_mocked=True) as mock:
        yield mock
    stripe._shown.clear()


async def test_a_refusal_carries_stripes_reason_and_not_the_key(
    router: respx.Router,
) -> None:
    error = {"code": "resource_missing", "message": "No such price"}
    router.get(f"{stripe.API}/prices/price_event").respond(404, json={"error": error})
    with pytest.raises(stripe.StripeError) as caught:
        await stripe.get_price(CONFIG)
    assert "404 resource_missing: No such price" in str(caught.value)
    assert CONFIG.secret_key not in str(caught.value)


@pytest.mark.parametrize(
    "answer",
    [
        {"text": "<html>bad gateway</html>"},
        {"json": ["not", "an", "object"]},
        {"json": {**PRICE, "currency": None}},
    ],
)
async def test_an_unexpected_answer_is_a_stripe_error(
    router: respx.Router, answer: dict[str, Any]
) -> None:
    router.get(f"{stripe.API}/prices/price_event").respond(200, **answer)
    with pytest.raises(stripe.StripeError):
        await stripe.get_price(CONFIG)


async def test_no_answer_is_a_stripe_error(router: respx.Router) -> None:
    router.get(f"{stripe.API}/checkout/sessions/cs_1").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    with pytest.raises(stripe.StripeError):
        await stripe.get_checkout_session(CONFIG, "cs_1")


async def test_every_call_names_the_version_its_answer_is_read_in(
    router: respx.Router,
) -> None:
    route = router.get(f"{stripe.API}/checkout/sessions/cs_1").respond(
        200, json={"id": "cs_1", "status": "open", "url": "https://x", "expires_at": 5}
    )
    page = await stripe.get_checkout_session(CONFIG, "cs_1")
    assert page == stripe.CheckoutSession("cs_1", "open", "https://x", 5000)
    assert route.calls.last.request.headers["stripe-version"] == stripe.API_VERSION


async def test_the_shown_price_is_read_again_after_a_minute(
    router: respx.Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(stripe.time, "monotonic", lambda: clock[0])
    route = router.get(f"{stripe.API}/prices/price_event").respond(200, json=PRICE)
    await stripe.get_shown_price(CONFIG)
    clock[0] += stripe.PRICE_CACHE_SECONDS
    await stripe.get_shown_price(CONFIG)
    assert route.call_count == 1
    clock[0] += 1
    await stripe.get_shown_price(CONFIG)
    assert route.call_count == 2


def _signed(secret: str, stamp: int, body: bytes) -> str:
    message = f"{stamp}.".encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def test_either_secrets_signature_will_do_while_one_is_rolled() -> None:
    old, new = _signed("old", 1000, b"{}"), _signed("new", 1000, b"{}")
    header = f"t=1000,v1={old},v1={new},v0=ignored"
    for secret in ("old", "new"):
        assert stripe.signature_valid(secret, header, b"{}", now=1001)
    assert not stripe.signature_valid("other", header, b"{}", now=1001)


@pytest.mark.parametrize(
    ("at", "valid"), [(1300, True), (1301, False), (700, True), (699, False)]
)
def test_a_signature_is_good_for_five_minutes(at: int, valid: bool) -> None:
    header = f"t=1000,v1={_signed('s', 1000, b'{}')}"
    assert stripe.signature_valid("s", header, b"{}", now=at) is valid


@pytest.mark.parametrize(
    "header", ["t=1000", "v1=abc", "t=,v1=abc", "t=²,v1=abc", "t=1000,v1=é"]
)
def test_a_malformed_signature_is_refused(header: str) -> None:
    assert not stripe.signature_valid("s", header, b"{}", now=1000)


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        ("needs_response", "disputed"),
        ("under_review", "disputed"),
        ("warning_needs_response", "disputed"),
        ("won", "paid"),
        ("warning_closed", "paid"),
        ("lost", "refunded"),
    ],
)
async def test_what_a_dispute_comes_to(
    router: respx.Router, status: str, outcome: str
) -> None:
    intent = {"id": "pi_1", "metadata": {"purchase_id": "p1"}}
    router.get(url__startswith=f"{stripe.API}/disputes/dp_1").respond(
        200, json={"status": status, "payment_intent": intent}
    )
    found = await stripe.get_dispute(CONFIG, "dp_1")
    assert found == stripe.Reversal(outcome, "p1", "pi_1")
