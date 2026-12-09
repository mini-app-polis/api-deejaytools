"""/v1/event-purchases: what an event costs, starting to buy one, and reading
one's own purchases.

Stripe is never called for real (TEST-007): every test runs under a respx mock
that refuses unmocked hosts. The mock keeps its Checkout pages, so a page that
was closed or paid is found that way on the next call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qs

import asyncpg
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
        self.price_route = router.get(f"{API}/prices/price_event").mock(
            side_effect=lambda request: self._answer(self.price)
        )
        router.post(f"{API}/checkout/sessions").mock(side_effect=self._create)
        router.get(url__regex=rf"^{API}/checkout/sessions/(?P<sid>\w+)$").mock(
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


async def _start(
    client: httpx.AsyncClient, buyer: Person, **changes: Any
) -> httpx.Response:
    return await client.post(URL, json={**EVENT, **changes}, headers=buyer.headers)


async def _statuses(db: asyncpg.Connection) -> list[tuple[str, str]]:
    rows = await db.fetch(
        "SELECT name, status FROM event_purchases ORDER BY created_at, name"
    )
    return [(r["name"], r["status"]) for r in rows]


# --- the offer -------------------------------------------------------------------


async def test_the_offer_is_public_and_shows_stripes_price(
    client: httpx.AsyncClient, shop: FakeStripe
) -> None:
    res = await client.get(f"{URL}/offer")
    assert res.status_code == 200
    assert res.json()["data"] == {"available": True, "amount": 9900, "currency": "usd"}
    # The next visitor does not cost Stripe another call.
    await client.get(f"{URL}/offer")
    assert shop.price_route.call_count == 1


async def test_the_offer_is_unavailable_while_stripe_does_not_answer(
    client: httpx.AsyncClient, shop: FakeStripe
) -> None:
    unavailable = {"available": False, "amount": None, "currency": None}
    shop.down = True
    assert (await client.get(f"{URL}/offer")).json()["data"] == unavailable
    shop.down = False
    assert (await client.get(f"{URL}/offer")).json()["data"]["available"] is True


@pytest.mark.parametrize(
    "wrong", [{"active": False}, {"type": "recurring"}, {"unit_amount": None}]
)
async def test_a_price_that_cannot_be_sold_is_unavailable(
    client: httpx.AsyncClient, shop: FakeStripe, wrong: dict[str, Any]
) -> None:
    shop.price.update(wrong)
    assert (await client.get(f"{URL}/offer")).json()["data"]["available"] is False


@pytest.mark.parametrize("missing", list(SETTINGS))
async def test_without_every_setting_buying_is_unavailable_and_the_rest_works(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    monkeypatch: pytest.MonkeyPatch,
    db: asyncpg.Connection,
    missing: str,
) -> None:
    monkeypatch.setattr(get_settings(), missing, None)
    buyer = await person()
    assert (await client.get(f"{URL}/offer")).json()["data"]["available"] is False
    res = await _start(client, buyer)
    assert res.status_code == 409
    assert res.json()["error"] == {
        "code": "BAD_REQUEST",
        "message": "Buying an event is not available right now",
    }
    assert await _statuses(db) == []
    res = await client.get(URL, headers=buyer.headers)
    assert (res.status_code, res.json()["data"]) == (200, [])
    assert (await client.get("/v1/events")).status_code == 200
    assert shop.router.calls.call_count == 0


# --- starting --------------------------------------------------------------------


async def test_starting_stores_a_pending_purchase_and_answers_where_to_pay(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    db: asyncpg.Connection,
) -> None:
    buyer = await person()
    # A price in the request is not read.
    res = await _start(client, buyer, amount=1, currency="eur")
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data == {
        "id": data["id"],
        "status": "pending",
        **EVENT,
        "amount": 9900,
        "currency": "usd",
        "amount_paid": None,
        "checkout_url": "https://checkout.stripe.com/c/pay/cs_1",
        "event_id": None,
        "created_at": data["created_at"],
        "updated_at": data["created_at"],
    }
    back = f"http://localhost:5173/add-event?purchase={data['id']}"
    email = await db.fetchval("SELECT email FROM users WHERE id = $1", buyer.id)
    assert shop.form() == {
        "mode": "payment",
        "line_items[0][price]": "price_event",
        "line_items[0][quantity]": "1",
        "client_reference_id": data["id"],
        "metadata[purchase_id]": data["id"],
        "payment_intent_data[metadata][purchase_id]": data["id"],
        "allow_promotion_codes": "true",
        "success_url": back,
        "cancel_url": f"{back}&cancelled=1",
        "customer_email": email,
    }
    headers = shop.created[0].headers
    assert headers["authorization"] == "Bearer sk_test_key"
    assert headers["idempotency-key"] == data["id"]
    # Nothing is public, and nobody has a role, before it is paid.
    assert await db.fetchval("SELECT count(*) FROM events") == 0
    assert await db.fetchval("SELECT count(*) FROM event_staff_grants") == 0


async def test_the_buyer_comes_back_to_the_site_they_started_on(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        get_settings(),
        "DEEJAYTOOLS_CORS_ORIGINS",
        ["https://one.example.test", "https://two.example.test"],
    )
    for origin, expected in (
        ("https://two.example.test", "https://two.example.test/"),
        ("https://elsewhere.example.test", "https://one.example.test/"),
    ):
        buyer = await person()
        res = await client.post(
            URL, json=EVENT, headers={**buyer.headers, "Origin": origin}
        )
        assert res.status_code == 201, res.text
        assert shop.form()["success_url"].startswith(expected)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"name": ""}, "VALIDATION_ERROR"),
        ({"start_date": "June 4"}, "VALIDATION_ERROR"),
        ({"end_date": "2027-06-31"}, "VALIDATION_ERROR"),
        ({"timezone": "Mars/Olympus"}, "VALIDATION_ERROR"),
        ({"start_date": "2027-06-07"}, "BAD_REQUEST"),
    ],
)
async def test_invalid_details_are_refused_before_stripe_is_asked(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    db: asyncpg.Connection,
    changes: dict[str, Any],
    code: str,
) -> None:
    res = await _start(client, await person(), **changes)
    assert (res.status_code, res.json()["error"]["code"]) == (400, code)
    assert shop.router.calls.call_count == 0
    assert await _statuses(db) == []


async def test_stripe_not_answering_is_502_and_stores_nothing(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    db: asyncpg.Connection,
) -> None:
    shop.down = True
    res = await _start(client, await person())
    assert res.status_code == 502
    assert res.json()["error"]["message"] == "Stripe did not answer"
    assert await _statuses(db) == []


# --- starting again ---------------------------------------------------------------


async def test_starting_again_for_the_same_event_answers_the_same_purchase(
    client: httpx.AsyncClient, person: Callable[..., Any], shop: FakeStripe
) -> None:
    buyer = await person()
    first = (await _start(client, buyer)).json()["data"]
    again = await _start(client, buyer)
    assert again.status_code == 201
    assert again.json()["data"] == first
    assert len(shop.created) == 1


async def test_two_starts_at_once_open_one_page(
    client: httpx.AsyncClient, person: Callable[..., Any], shop: FakeStripe
) -> None:
    buyer = await person()
    both = await asyncio.gather(_start(client, buyer), _start(client, buyer))
    assert [res.status_code for res in both] == [201, 201]
    assert both[0].json()["data"]["id"] == both[1].json()["data"]["id"]
    assert len(shop.created) == 1


async def test_another_event_closes_the_unpaid_page_first(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    db: asyncpg.Connection,
) -> None:
    buyer, other = await person(), await person("bob")
    await _start(client, other, name="Bob's")
    await _start(client, buyer)
    res = await _start(client, buyer, name="Autumn Fling")
    assert res.status_code == 201
    assert res.json()["data"]["checkout_url"].endswith("cs_3")
    # Only this person's: someone else's page stays open.
    assert [page["status"] for page in shop.pages.values()] == [
        "open",
        "expired",
        "open",
    ]
    assert await _statuses(db) == [
        ("Bob's", "pending"),
        ("Summer Fling", "expired"),
        ("Autumn Fling", "pending"),
    ]


async def test_a_changed_price_starts_a_new_purchase(
    client: httpx.AsyncClient, person: Callable[..., Any], shop: FakeStripe
) -> None:
    buyer = await person()
    await _start(client, buyer)
    shop.price["unit_amount"] = 12000
    assert (await _start(client, buyer)).json()["data"]["amount"] == 12000
    assert shop.pages["cs_1"]["status"] == "expired"


async def test_a_page_that_ran_out_is_replaced(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    db: asyncpg.Connection,
) -> None:
    buyer = await person()
    await _start(client, buyer)
    shop.finish("cs_1", "expired")
    assert (await _start(client, buyer)).status_code == 201
    assert sorted(status for _, status in await _statuses(db)) == ["expired", "pending"]


@pytest.mark.parametrize("while_closing", [False, True])
async def test_a_payment_being_confirmed_is_not_charged_again(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    db: asyncpg.Connection,
    while_closing: bool,
) -> None:
    buyer = await person()
    await _start(client, buyer)
    if while_closing:
        shop.paid_while_closing = True
    else:
        shop.finish("cs_1", "complete")
    res = await _start(client, buyer, name="Autumn Fling")
    assert res.status_code == 409
    assert "still being confirmed" in res.json()["error"]["message"]
    assert len(shop.created) == 1
    assert await _statuses(db) == [("Summer Fling", "pending")]


# --- reading ----------------------------------------------------------------------


async def test_people_read_only_their_own_purchases(
    client: httpx.AsyncClient, person: Callable[..., Any], shop: FakeStripe
) -> None:
    buyer, other = await person(), await person("bob")
    admin = await person("admin", admin=True)
    first = (await _start(client, buyer)).json()["data"]
    second = (await _start(client, buyer, name="Autumn Fling")).json()["data"]

    listed = (await client.get(URL, headers=buyer.headers)).json()["data"]
    assert {row["id"]: row["status"] for row in listed} == {
        second["id"]: "pending",
        first["id"]: "expired",
    }
    # A closed page is not offered.
    assert {row["id"]: row["checkout_url"] for row in listed}[first["id"]] is None
    one = await client.get(f"{URL}/{second['id']}", headers=buyer.headers)
    assert one.json()["data"] == second

    for someone in (other, admin):
        assert (await client.get(URL, headers=someone.headers)).json()["data"] == []
        res = await client.get(f"{URL}/{second['id']}", headers=someone.headers)
        assert res.status_code == 404
        assert res.json()["error"]["message"] == "Purchase not found"


async def test_a_pending_purchase_past_its_time_shows_no_address(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    db: asyncpg.Connection,
) -> None:
    buyer = await person()
    started = (await _start(client, buyer)).json()["data"]
    await db.execute("UPDATE event_purchases SET checkout_expires_at = 1")
    res = await client.get(f"{URL}/{started['id']}", headers=buyer.headers)
    assert res.json()["data"]["checkout_url"] is None


async def test_the_purchase_outlives_its_event(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,
    db: asyncpg.Connection,
) -> None:
    buyer, admin = await person(), await person("admin", admin=True)
    started = (await _start(client, buyer)).json()["data"]
    event = (await client.post("/v1/events", json=EVENT, headers=admin.headers)).json()[
        "data"
    ]
    await db.execute(
        "UPDATE event_purchases SET status = 'paid', event_id = $1", event["id"]
    )
    url = f"{URL}/{started['id']}"
    read = (await client.get(url, headers=buyer.headers)).json()["data"]
    assert (read["event_id"], read["checkout_url"]) == (event["id"], None)
    res = await client.delete(f"/v1/events/{event['id']}", headers=admin.headers)
    assert res.status_code == 200, res.text
    read = (await client.get(url, headers=buyer.headers)).json()["data"]
    assert (read["status"], read["event_id"]) == ("paid", None)


@pytest.mark.parametrize(
    ("method", "path"), [("POST", URL), ("GET", URL), ("GET", f"{URL}/x")]
)
async def test_everything_but_the_offer_needs_signing_in(
    client: httpx.AsyncClient, method: str, path: str
) -> None:
    assert (await client.request(method, path, json=EVENT)).status_code == 401
