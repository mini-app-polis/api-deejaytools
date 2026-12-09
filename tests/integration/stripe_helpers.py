"""Stripe, for tests: a mock that keeps its Checkout pages, and buying an event.

Stripe is never called for real (TEST-007): the mock refuses unmocked hosts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.services import stripe

from .conftest import Person

URL = "/v1/event-purchases"
API = "https://api.stripe.com/v1"
EVENT = {
    "name": "Summer Fling",
    "start_date": "2027-06-04",
    "end_date": "2027-06-06",
    "timezone": "America/New_York",
}
SETTINGS = {
    "DEEJAYTOOLS_STRIPE_SECRET_KEY": "sk_test_key",
    "DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET": "whsec_test",
    "DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID": "price_event",
}


class FakeStripe:
    """Stripe, as far as this service uses it."""

    def __init__(self, router: respx.Router) -> None:
        self.router = router
        self.price: dict[str, Any] = {
            "id": "price_event",
            "active": True,
            "type": "one_time",
            "unit_amount": 9900,
            "currency": "usd",
        }
        self.pages: dict[str, dict[str, Any]] = {}
        self.created: list[httpx.Request] = []
        self.down = False
        self.paid_while_closing = False
        self.dispute = "needs_response"
        router.get(url__regex=rf"^{API}/charges/ch_(?P<sid>\w+)\?").mock(
            side_effect=self._charge
        )
        router.get(url__regex=rf"^{API}/disputes/dp_(?P<sid>\w+)\?").mock(
            side_effect=self._dispute
        )
        self.price_route = router.get(f"{API}/prices/price_event").mock(
            side_effect=lambda request: self._answer(self.price)
        )
        router.post(f"{API}/checkout/sessions").mock(side_effect=self._create)
        router.get(url__regex=rf"^{API}/checkout/sessions/(?P<sid>\w+)(\?.*)?$").mock(
            side_effect=lambda request, sid: self._answer(self.pages[sid])
        )
        router.post(url__regex=rf"^{API}/checkout/sessions/(?P<sid>\w+)/expire$").mock(
            side_effect=self._expire
        )

    def _answer(self, body: dict[str, Any]) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json=body)

    def _create(self, request: httpx.Request) -> httpx.Response:
        self.created.append(request)
        sid = f"cs_{len(self.pages) + 1}"
        self.pages[sid] = {
            "id": sid,
            "status": "open",
            "url": f"https://checkout.stripe.com/c/pay/{sid}",
            "expires_at": now_ms() // 1000 + 86400,
            "payment_status": "unpaid",
            "amount_subtotal": self.price["unit_amount"],
            "amount_total": self.price["unit_amount"],
            "currency": self.price["currency"],
            "payment_intent": None,
        }
        return self._answer(self.pages[sid])

    def _expire(self, request: httpx.Request, sid: str) -> httpx.Response:
        page = self.pages[sid]
        if self.paid_while_closing:
            self.finish(sid, "complete")
        if page["status"] != "open":
            return httpx.Response(
                400, json={"error": {"type": "invalid_request_error", "message": "no"}}
            )
        self.finish(sid, "expired")
        return self._answer(page)

    def finish(self, sid: str, status: str) -> None:
        self.pages[sid].update(status=status, url=None)

    def pay(self, sid: str, **changes: Any) -> str:
        """Finish the page with its payment made; the payment's id. ``changes``
        are to the page."""
        purchase_id = self.form(int(sid.removeprefix("cs_")) - 1)["client_reference_id"]
        intent = {
            "id": f"pi_{sid}",
            "status": "succeeded",
            "metadata": {"purchase_id": purchase_id},
            "latest_charge": {"id": f"ch_{sid}", "refunded": False},
        }
        self.finish(sid, "complete")
        self.pages[sid].update(
            {"payment_status": "paid", "payment_intent": intent, **changes}
        )
        return f"pi_{sid}"

    def refund(self, sid: str, *, full: bool = True) -> None:
        self.pages[sid]["payment_intent"]["latest_charge"]["refunded"] = full

    def _charge(self, request: httpx.Request, sid: str) -> httpx.Response:
        intent = self.pages[sid]["payment_intent"]
        return self._answer({**intent["latest_charge"], "payment_intent": intent})

    def _dispute(self, request: httpx.Request, sid: str) -> httpx.Response:
        intent = self.pages[sid]["payment_intent"]
        return self._answer({"status": self.dispute, "payment_intent": intent})

    def form(self, index: int = -1) -> dict[str, str]:
        parsed = parse_qs(self.created[index].content.decode(), strict_parsing=True)
        return {key: value[0] for key, value in parsed.items()}


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeStripe]:
    """Buying set up, with Stripe mocked and nothing else reachable."""
    for name, value in SETTINGS.items():
        monkeypatch.setattr(get_settings(), name, value)
    stripe._shown.clear()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield FakeStripe(router)
    stripe._shown.clear()


async def start(
    client: httpx.AsyncClient, buyer: Person, **changes: Any
) -> httpx.Response:
    """Start buying EVENT, with ``changes`` to it."""
    return await client.post(URL, json={**EVENT, **changes}, headers=buyer.headers)


def signature(body: bytes, *, secret: str = "whsec_test", at: int | None = None) -> str:
    """The Stripe-Signature header Stripe would send with ``body``."""
    stamp = int(time.time()) if at is None else at
    digest = hmac.new(
        secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return f"t={stamp},v1={digest}"


async def deliver(client: httpx.AsyncClient, kind: str, id_: str) -> httpx.Response:
    """Stripe delivering a signed event of ``kind`` about the object ``id_``."""
    body = json.dumps(
        {"id": "evt_1", "type": kind, "data": {"object": {"id": id_}}}
    ).encode()
    return await client.post(
        "/v1/webhooks/stripe",
        content=body,
        headers={
            "Content-Type": "application/json",
            "Stripe-Signature": signature(body),
        },
    )
