"""POST /v1/webhooks/stripe and the scheduler's half of it: what a payment, a
refund or a dispute does to an event purchase.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx
import pytest
from mini_app_polis import discord

from api_deejaytools import middleware
from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.database import get_sessionmaker
from api_deejaytools.services import event_purchases, stripe

from .stripe_helpers import (
    EVENT,
    URL,
    FakeStripe,
    deliver,
    shop,  # noqa: F401 - fixture
    signature,
    start,
)
from .test_notifications import Posts, discord_posts  # noqa: F401 - fixture

HOOK = "/v1/webhooks/stripe"
PAID = "checkout.session.completed"
BREVO = "https://api.brevo.com/v3/smtp/email"


async def _purchase(db: asyncpg.Connection) -> dict[str, Any]:
    return dict(await db.fetchrow("SELECT * FROM event_purchases"))


async def _count(db: asyncpg.Connection, table: str) -> int:
    return int(await db.fetchval(f"SELECT count(*) FROM {table}"))


async def _check() -> int:
    async with get_sessionmaker()() as session:
        return await event_purchases.check_pending(session)


async def _send() -> int:
    async with get_sessionmaker()() as session:
        return await event_purchases.send_confirmations(session)


async def _due(db: asyncpg.Connection) -> None:
    await db.execute("UPDATE event_purchases SET next_check_at = 0")


async def _bought(
    client: httpx.AsyncClient, buyer: Any, stripe_: FakeStripe
) -> dict[str, Any]:
    """An event bought and paid for; the purchase."""
    started = (await start(client, buyer)).json()["data"]
    stripe_.pay("cs_1")
    res = await deliver(client, PAID, "cs_1")
    assert res.status_code == 200, res.text
    read = await client.get(f"{URL}/{started['id']}", headers=buyer.headers)
    return dict(read.json()["data"])


# --- a payment -------------------------------------------------------------------


async def test_a_payment_makes_the_event_and_the_buyer_its_manager(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    buyer = await person()
    purchase = await _bought(client, buyer, shop)
    assert purchase["status"] == "paid"
    assert purchase["amount_paid"] == 9900
    assert purchase["checkout_url"] is None

    event = (await client.get(f"/v1/events/{purchase['event_id']}")).json()["data"]
    assert {key: event[key] for key in EVENT} == EVENT
    assert event["season_year"] == "2027"
    row = await db.fetchrow("SELECT * FROM events")
    assert (row["created_by"], row["initial_start_date"], row["initial_end_date"]) == (
        buyer.id,
        EVENT["start_date"],
        EVENT["end_date"],
    )

    # An event manager like any other: on the staff list, with the role's
    # scopes on this event, and the Drive folder shared with them.
    url = f"/v1/events/{purchase['event_id']}"
    staff = (await client.get(f"{url}/staff", headers=buyer.headers)).json()["data"]
    assert [(s["user_id"], s["role"]) for s in staff] == [(buyer.id, "event-manager")]
    res = await client.patch(url, json={"name": "Fling"}, headers=buyer.headers)
    assert res.status_code == 200, res.text
    share = "SELECT count(*) FROM drive_jobs WHERE kind = 'share_event_folder'"
    assert await db.fetchval(share + " AND user_id = $1", buyer.id) >= 1

    # And nobody else is.
    other = await person("bob")
    res = await client.patch(url, json={"name": "X"}, headers=other.headers)
    assert res.status_code == 403


async def test_the_same_payment_twice_makes_one_event(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await _bought(client, await person(), shop)
    assert (await deliver(client, PAID, "cs_1")).status_code == 200
    assert await _count(db, "events") == 1


async def test_two_deliveries_at_once_and_a_check_make_one_event(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await start(client, await person())
    shop.pay("cs_1")
    await _due(db)
    first, second, _ = await asyncio.gather(
        deliver(client, PAID, "cs_1"), deliver(client, PAID, "cs_1"), _check()
    )
    assert (first.status_code, second.status_code) == (200, 200)
    assert await _count(db, "events") == 1
    assert (await _purchase(db))["status"] == "paid"


async def test_a_full_discount_makes_the_event_with_nothing_paid(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await start(client, await person())
    shop.pay(
        "cs_1",
        payment_status="no_payment_required",
        amount_total=0,
        payment_intent=None,
    )
    await deliver(client, PAID, "cs_1")
    row = await _purchase(db)
    assert (row["status"], row["amount_paid"]) == ("paid", 0)
    assert await _count(db, "events") == 1


async def test_what_the_delivery_claims_is_not_believed(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    """Completed, but Stripe says unpaid: a payment still on its way."""
    await start(client, await person())
    shop.pay("cs_1", payment_status="unpaid")
    shop.pages["cs_1"]["payment_intent"]["status"] = "processing"
    assert (await deliver(client, PAID, "cs_1")).status_code == 200
    assert (await _purchase(db))["status"] == "pending"
    assert await _count(db, "events") == 0

    # It comes through days later.
    shop.pages["cs_1"]["payment_status"] = "paid"
    await deliver(client, "checkout.session.async_payment_succeeded", "cs_1")
    assert (await _purchase(db))["status"] == "paid"


@pytest.mark.parametrize("wrong", [{"amount_subtotal": 100}, {"currency": "eur"}])
async def test_paid_at_another_price_makes_no_event_and_is_reported(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    discord_posts: Posts,  # noqa: F811
    wrong: dict[str, Any],
) -> None:
    await start(client, await person())
    shop.pay("cs_1", **wrong)
    assert (await deliver(client, PAID, "cs_1")).status_code == 200
    assert await _count(db, "events") == 0
    row = await _purchase(db)
    assert row["status"] == "pending"
    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert row["id"] in str(fault)

    # Refunding it closes it.
    shop.refund("cs_1")
    await deliver(client, "charge.refunded", "ch_cs_1")
    assert (await _purchase(db))["status"] == "refunded"
    assert await _count(db, "events") == 0


async def test_a_failed_grant_leaves_no_event_and_the_next_delivery_finishes_it(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await start(client, await person())
    shop.pay("cs_1")

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("no")

    with monkeypatch.context() as patch:
        patch.setattr(event_purchases, "grant_event_role", broken)
        assert (await deliver(client, PAID, "cs_1")).status_code == 500
    assert await _count(db, "events") == 0
    assert (await _purchase(db))["status"] == "pending"
    assert (await deliver(client, PAID, "cs_1")).status_code == 200
    assert await _count(db, "events") == 1


# --- no payment ------------------------------------------------------------------


async def test_an_expired_page_expires_the_purchase(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await start(client, await person())
    shop.finish("cs_1", "expired")
    await deliver(client, "checkout.session.expired", "cs_1")
    assert (await _purchase(db))["status"] == "expired"


async def test_a_payment_that_does_not_go_through_fails_it(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    buyer = await person()
    await start(client, buyer)
    shop.pay("cs_1", payment_status="unpaid")
    shop.pages["cs_1"]["payment_intent"]["status"] = "requires_payment_method"
    await deliver(client, "checkout.session.async_payment_failed", "cs_1")
    assert (await _purchase(db))["status"] == "failed"
    # They can try again.
    assert (await start(client, buyer)).status_code == 201


# --- refunds and disputes ----------------------------------------------------------


async def test_a_full_refund_is_recorded_and_the_event_stays(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    discord_posts: Posts,  # noqa: F811
) -> None:
    await _bought(client, await person(), shop)
    shop.refund("cs_1", full=False)
    await deliver(client, "charge.refunded", "ch_cs_1")
    assert (await _purchase(db))["status"] == "paid"

    shop.refund("cs_1")
    await deliver(client, "charge.refunded", "ch_cs_1")
    await deliver(client, "charge.refunded", "ch_cs_1")
    assert (await _purchase(db))["status"] == "refunded"
    assert await _count(db, "events") == 1
    # The owner hears once, where faults go.
    (alert,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert alert["title"] == "event purchase refunded"
    assert "Summer Fling" in alert["description"]


async def test_refunded_before_the_payment_was_recorded_makes_no_event(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    discord_posts: Posts,  # noqa: F811
) -> None:
    await start(client, await person())
    shop.pay("cs_1")
    shop.refund("cs_1")
    await deliver(client, "charge.refunded", "ch_cs_1")
    await deliver(client, PAID, "cs_1")
    assert (await _purchase(db))["status"] == "refunded"
    assert await _count(db, "events") == 0
    assert len(await discord_posts.channel(discord.CHANNEL_ERRORS)) == 1


@pytest.mark.parametrize(("decided", "status"), [("won", "paid"), ("lost", "refunded")])
async def test_a_dispute_is_followed_to_its_end(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    discord_posts: Posts,  # noqa: F811
    decided: str,
    status: str,
) -> None:
    await _bought(client, await person(), shop)
    await deliver(client, "charge.dispute.created", "dp_cs_1")
    assert (await _purchase(db))["status"] == "disputed"
    shop.dispute = decided
    await deliver(client, "charge.dispute.closed", "dp_cs_1")
    assert (await _purchase(db))["status"] == status
    # "Created" arriving last does not open it again.
    await deliver(client, "charge.dispute.created", "dp_cs_1")
    assert (await _purchase(db))["status"] == status
    assert await _count(db, "events") == 1
    assert len(await discord_posts.channel(discord.CHANNEL_ERRORS)) == 2


# --- who may call it ----------------------------------------------------------------


BODY = json.dumps({"type": PAID, "data": {"object": {"id": "cs_1"}}}).encode()


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "nonsense",
        signature(BODY, secret="whsec_other"),
        signature(BODY + b" "),
        signature(BODY, at=int(time.time()) - 3600),
    ],
    ids=["none", "empty", "nonsense", "other secret", "other body", "old"],
)
async def test_anything_stripe_did_not_sign_is_refused(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    header: str | None,
) -> None:
    admin = await person("admin", admin=True)
    await start(client, admin)
    shop.pay("cs_1")
    # Being signed in, even as an admin, is no substitute.
    headers = dict(admin.headers)
    if header is not None:
        headers["Stripe-Signature"] = header
    res = await client.post(HOOK, content=BODY, headers=headers)
    assert (res.status_code, res.json()["error"]["message"]) == (
        400,
        "Invalid signature",
    )
    assert await _count(db, "events") == 0


@pytest.mark.parametrize(
    "missing", ["DEEJAYTOOLS_STRIPE_SECRET_KEY", "DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET"]
)
async def test_without_keys_everything_is_refused(
    client: httpx.AsyncClient,
    shop: FakeStripe,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    monkeypatch.setattr(get_settings(), missing, None)
    res = await client.post(
        HOOK, content=BODY, headers={"Stripe-Signature": signature(BODY, secret="")}
    )
    assert res.status_code == 400
    assert await _check() == 0


async def test_with_nothing_on_sale_a_payment_already_made_still_counts(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await start(client, await person())
    shop.pay("cs_1")
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID", None)
    await deliver(client, PAID, "cs_1")
    assert (await _purchase(db))["status"] == "paid"


@pytest.mark.parametrize(
    ("kind", "id_"),
    [
        (PAID, "cs_someone_elses"),
        ("customer.created", "cus_1"),
        ("checkout.session.completed", ""),
    ],
)
async def test_what_is_not_about_an_event_is_accepted_and_ignored(
    client: httpx.AsyncClient,
    shop: FakeStripe,  # noqa: F811
    kind: str,
    id_: str,
) -> None:
    res = await deliver(client, kind, id_)
    assert (res.status_code, res.json()["data"]) == (200, {"received": True})
    assert shop.router.calls.call_count == 0


async def test_stripe_not_answering_asks_for_another_delivery(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await start(client, await person())
    shop.pay("cs_1")
    shop.down = True
    assert (await deliver(client, PAID, "cs_1")).status_code == 502
    shop.down = False
    assert (await deliver(client, PAID, "cs_1")).status_code == 200
    assert await _count(db, "events") == 1


async def test_deliveries_are_not_rate_limited(
    client: httpx.AsyncClient,
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    assert HOOK in middleware.UNLIMITED_PATHS
    before = await _count(db, "rate_limit_windows")
    assert (await deliver(client, "customer.created", "cus_1")).status_code == 200
    assert await _count(db, "rate_limit_windows") == before


# --- the scheduled check --------------------------------------------------------------


async def test_a_payment_whose_webhook_never_came_is_finished(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await start(client, await person())
    shop.pay("cs_1")
    # Left to the webhook at first.
    assert await _check() == 0
    assert (await _purchase(db))["next_check_at"] > now_ms()
    await _due(db)
    assert await _check() == 1
    assert (await _purchase(db))["status"] == "paid"
    assert await _count(db, "events") == 1
    await _due(db)
    assert await _check() == 0


async def test_an_unpaid_purchase_is_asked_about_again_later(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await start(client, await person())
    await _due(db)
    assert await _check() == 1
    row = await _purchase(db)
    assert row["status"] == "pending"
    assert row["next_check_at"] > now_ms()


async def test_one_that_stripe_cannot_answer_for_does_not_hold_up_the_rest(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await start(client, await person())
    await start(client, await person("bob"), name="Bob's")
    shop.pages["cs_1"] = {"id": "cs_1"}
    shop.pay("cs_2")
    await _due(db)
    with pytest.raises(stripe.StripeError):
        await _check()
    assert dict(await db.fetch("SELECT name, status FROM event_purchases")) == {
        "Summer Fling": "pending",
        "Bob's": "paid",
    }
    assert await _check() == 0


# --- telling people --------------------------------------------------------------------


@pytest.fixture
def brevo(shop: FakeStripe, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    for name, value in (
        ("BREVO_API_KEY", "key"),
        ("FEEDBACK_FROM_EMAIL", "from@example.test"),
        ("FEEDBACK_TO_EMAIL", "owner@example.test"),
    ):
        monkeypatch.setattr(get_settings(), name, value)
    return shop.router.post(BREVO).mock(return_value=httpx.Response(201, json={}))


async def test_the_buyer_is_emailed_a_link_to_their_event_once(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    brevo: Any,
) -> None:
    buyer = await person()
    purchase = await _bought(client, buyer, shop)
    assert await _send() == 1
    assert await _send() == 0
    assert brevo.call_count == 1
    email = json.loads(brevo.calls.last.request.content)
    address = await db.fetchval("SELECT email FROM users WHERE id = $1", buyer.id)
    assert email["to"] == [{"email": address}]
    assert email["subject"] == "Your event is ready: Summer Fling"
    link = f"http://localhost:5173/events/{purchase['event_id']}/manage"
    assert link in email["textContent"]
    # It ends with what to do next; it does not invite renaming or moving the
    # event.
    assert email["textContent"].endswith("add your DJs and coordinators.\n")
    assert "dates" not in email["textContent"].split("Set it up here")[1]
    assert (await _purchase(db))["emailed_at"] is not None


async def test_the_buyers_links_go_to_the_site_they_bought_on(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    brevo: Any,
    discord_posts: Posts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not to whichever is listed first, a developer's own machine included."""
    monkeypatch.setattr(
        get_settings(),
        "DEEJAYTOOLS_CORS_ORIGINS",
        [
            "http://localhost:5173",
            "https://one.example.test",
            "https://two.example.test",
        ],
    )
    buyer = await person()
    buyer.headers["Origin"] = "https://two.example.test"
    purchase = await _bought(client, buyer, shop)
    path = f"/events/{purchase['event_id']}/manage"
    await _send()
    email = json.loads(brevo.calls.last.request.content)
    assert f"https://two.example.test{path}" in email["textContent"]
    (post,) = await discord_posts.channel(discord.CHANNEL_ACTIVITY)
    assert f"https://two.example.test{path}" in post["description"]

    # One from before the site was kept.
    await db.execute("UPDATE event_purchases SET site = NULL, email_next_at = 0")
    await _send()
    email = json.loads(brevo.calls.last.request.content)
    assert f"https://one.example.test{path}" in email["textContent"]


async def test_a_refused_email_is_retried_and_given_up_on(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    brevo: Any,
) -> None:
    await _bought(client, await person(), shop)
    brevo.mock(return_value=httpx.Response(500, json={}))
    assert await _send() == 0
    row = await _purchase(db)
    assert (row["status"], row["email_attempts"]) == ("paid", 1)
    assert row["email_next_at"] > now_ms()

    last = event_purchases.MAX_EMAIL_ATTEMPTS - 1
    await db.execute(
        "UPDATE event_purchases SET email_next_at = 0, email_attempts = $1", last
    )
    assert await _send() == 0
    row = await _purchase(db)
    assert (row["email_next_at"], row["emailed_at"]) == (None, None)


async def test_the_email_waits_while_email_is_not_set_up(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
) -> None:
    await _bought(client, await person(), shop)
    assert await _send() == 0
    assert (await _purchase(db))["email_next_at"] is not None


async def test_no_email_about_an_event_that_is_gone(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    brevo: Any,
) -> None:
    buyer = await person()
    purchase = await _bought(client, buyer, shop)
    res = await client.delete(
        f"/v1/events/{purchase['event_id']}", headers=buyer.headers
    )
    assert res.status_code == 200, res.text
    assert await _send() == 0
    assert brevo.call_count == 0


async def test_an_event_bought_is_posted_without_the_buyers_email(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    shop: FakeStripe,  # noqa: F811
    db: asyncpg.Connection,
    discord_posts: Posts,  # noqa: F811
) -> None:
    buyer = await person()
    purchase = await _bought(client, buyer, shop)
    (post,) = await discord_posts.channel(discord.CHANNEL_ACTIVITY)
    assert post["title"] == "event bought"
    for said in ("Summer Fling", "Ada", "99.00 USD", purchase["event_id"]):
        assert said in post["description"]
    assert "@" not in post["description"]
