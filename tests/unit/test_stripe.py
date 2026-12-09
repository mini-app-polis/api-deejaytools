"""services/stripe: what is sent to Stripe, and what any other answer becomes."""

from __future__ import annotations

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
