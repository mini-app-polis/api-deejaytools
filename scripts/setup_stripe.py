"""Set Stripe up for selling events (ADR-0017), and store what it answers.

In the Stripe account whose key is in this Doppler config, makes sure there is:

- the event product, with one active one-time price of the amount given;
- a webhook endpoint for this environment's API, subscribed to what the API
  acts on (``stripe.WEBHOOK_EVENTS``);
- no buy now, pay later method on the payment page: they cost the most in fees.
  This is the account's default, so it holds for anything else sold there too.

The webhook's signing secret and the price's id go from Stripe straight into
the same Doppler config. Neither they nor the key are printed.

    doppler run -- uv run python scripts/setup_stripe.py --price 99 --dry-run
    doppler run -- uv run python scripts/setup_stripe.py --price 99

Safe to run again: what is right already is left alone. A different --price
makes a new price and puts it on sale; Stripe does not let an amount be edited.

Reads DEEJAYTOOLS_STRIPE_SECRET_KEY and what ``doppler run`` sets
(DOPPLER_PROJECT, DOPPLER_CONFIG). dev takes only a test key, and prd only a
live one. The key needs write access to products, prices, webhook endpoints and
payment method configurations, which the key the service runs with does not.
Exits non-zero when anything could not be done.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from api_deejaytools.services.stripe import API, API_VERSION, WEBHOOK_EVENTS

KEY = "DEEJAYTOOLS_STRIPE_SECRET_KEY"
WEBHOOK_SECRET = "DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET"
PRICE_ID = "DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID"

PROJECT = "api-deejaytools"
#: Per Doppler config: the API it runs, and how a key for it starts.
ENVIRONMENTS = {
    "dev": ("https://api-dev.deejaytools.com", ("sk_test_", "rk_test_")),
    "prd": ("https://api.deejaytools.com", ("sk_live_", "rk_live_")),
}

PRODUCT_ID = "deejaytools_event"
PRODUCT_NAME = "DeejayTools event"
LOOKUP_KEY = "deejaytools_event"
CURRENCY = "usd"
PAY_LATER = ("affirm", "afterpay_clearpay", "klarna")


class SetupError(Exception):
    """Something could not be done. Its text says what, and holds no secret."""


class Setup:
    """One run against one Stripe account."""

    def __init__(
        self,
        key: str,
        store: Callable[[str, str], None],
        *,
        dry_run: bool,
    ) -> None:
        self.store = store
        self.dry_run = dry_run
        self.http = httpx.Client(
            timeout=20.0,
            headers={"Authorization": f"Bearer {key}", "Stripe-Version": API_VERSION},
        )

    def call(
        self,
        method: str,
        path: str,
        form: dict[str, Any] | None = None,
        *,
        missing_ok: bool = False,
    ) -> dict[str, Any]:
        """One call; {} for a 404 that is ``missing_ok``."""
        try:
            res = self.http.request(method, f"{API}{path}", data=form)
            body: dict[str, Any] = res.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SetupError(f"{method} {path}: Stripe did not answer") from exc
        if res.status_code == 404 and missing_ok:
            return {}
        if not res.is_success:
            reason = (body.get("error") or {}).get("message")
            raise SetupError(f"{method} {path}: {res.status_code} {reason}")
        return body

    def change(self, what: str) -> bool:
        """Say what is about to be done; whether to do it."""
        print(f"{'would ' if self.dry_run else ''}{what}")
        return not self.dry_run

    def product(self) -> None:
        """The event product, on sale."""
        found = self.call("GET", f"/products/{PRODUCT_ID}", missing_ok=True)
        if not found:
            if self.change(f"create the product {PRODUCT_NAME!r}"):
                self.call("POST", "/products", {"id": PRODUCT_ID, "name": PRODUCT_NAME})
        elif not found.get("active"):
            if self.change(f"activate the product {PRODUCT_NAME!r}"):
                self.call("POST", f"/products/{PRODUCT_ID}", {"active": "true"})
        else:
            print("ok: the product is there")

    def price(self, amount: int, stored: str | None) -> None:
        """The price, and its id in Doppler."""
        found = self.call(
            "GET", f"/prices?active=true&limit=1&lookup_keys[]={LOOKUP_KEY}"
        )["data"]
        shown = f"{amount / 100:.2f} {CURRENCY.upper()}"
        current = found[0] if found else None
        if current is not None and (
            current.get("unit_amount") == amount
            and current.get("currency") == CURRENCY
            and current.get("type") == "one_time"
        ):
            price_id = str(current["id"])
            print(f"ok: the price is {shown}")
        elif self.change(f"create the price, {shown} once"):
            price_id = str(
                self.call(
                    "POST",
                    "/prices",
                    {
                        "product": PRODUCT_ID,
                        "currency": CURRENCY,
                        "unit_amount": str(amount),
                        "lookup_key": LOOKUP_KEY,
                        # Taken over from the price it replaces.
                        "transfer_lookup_key": "true",
                    },
                )["id"]
            )
        else:
            price_id = ""
        if price_id and price_id == stored:
            print(f"ok: {PRICE_ID} is stored")
        elif self.change(f"store {PRICE_ID}"):
            self.store(PRICE_ID, price_id)

    def webhook(self, url: str, *, stored: bool) -> None:
        """The webhook endpoint, and its signing secret in Doppler. Stripe tells
        the secret only when an endpoint is made, so one whose secret is not
        stored is made again."""
        endpoints = self.call("GET", "/webhook_endpoints?limit=100")["data"]
        ours = [e for e in endpoints if e.get("url") == url]
        events = {
            f"enabled_events[{i}]": event for i, event in enumerate(WEBHOOK_EVENTS)
        }
        if len(ours) == 1 and stored:
            endpoint = ours[0]
            right = set(endpoint.get("enabled_events") or []) == set(WEBHOOK_EVENTS)
            if right and endpoint.get("status") == "enabled":
                print(f"ok: the webhook for {url} is there, and its signing secret is stored")
            elif self.change(f"correct the webhook for {url}"):
                self.call(
                    "POST",
                    f"/webhook_endpoints/{endpoint['id']}",
                    {**events, "disabled": "false"},
                )
            return
        for endpoint in ours:
            if self.change(f"delete the webhook for {url}, its secret is not known"):
                self.call("DELETE", f"/webhook_endpoints/{endpoint['id']}")
        if not self.change(f"create the webhook for {url}, and store the webhook secret"):
            return
        made = self.call(
            "POST",
            "/webhook_endpoints",
            {
                "url": url,
                "description": "DeejayTools event purchases",
                "api_version": API_VERSION,
                **events,
            },
        )
        try:
            self.store(WEBHOOK_SECRET, str(made["secret"]))
        except SetupError:
            # Nobody can learn its secret now.
            self.call("DELETE", f"/webhook_endpoints/{made['id']}")
            raise

    def payment_methods(self) -> None:
        """No buy now, pay later on the account's own payment page."""
        configs = self.call("GET", "/payment_method_configurations?limit=100")["data"]
        default = next(
            (c for c in configs if c.get("is_default") and not c.get("application")),
            None,
        )
        if default is None:
            raise SetupError("the account has no default payment method settings")
        on = [
            method
            for method in PAY_LATER
            if ((default.get(method) or {}).get("display_preference") or {}).get(
                "value"
            )
            == "on"
        ]
        if not on:
            print("ok: buy now, pay later is off")
        elif self.change(f"turn off {', '.join(on)}"):
            self.call(
                "POST",
                f"/payment_method_configurations/{default['id']}",
                {f"{method}[display_preference][preference]": "off" for method in on},
            )


def doppler_store(config: str) -> Callable[[str, str], None]:
    """Writes a value into this project's ``config``, through stdin so it is
    never an argument another process could read."""

    def store(name: str, value: str) -> None:
        command = ["doppler", "secrets", "set", name, "-p", PROJECT, "-c", config]
        try:
            subprocess.run(
                command, input=value, text=True, check=True, capture_output=True
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise SetupError(f"Doppler did not take {name}") from exc

    return store


def cents(text: str) -> int:
    """A price in dollars, as cents."""
    try:
        amount = Decimal(text) * 100
    except InvalidOperation:
        raise argparse.ArgumentTypeError("not an amount, such as 99 or 99.50") from None
    if not amount.is_finite() or amount != int(amount) or amount < 50:
        raise argparse.ArgumentTypeError("at least 0.50, in whole cents")
    return int(amount)


def main(argv: list[str] | None = None) -> int:
    """Run the setup; the process's exit code."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--price", type=cents, required=True, help="what an event costs, in dollars"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="say what would change, change nothing"
    )
    args = parser.parse_args(argv)
    config = os.environ.get("DOPPLER_CONFIG", "")
    key = os.environ.get(KEY, "").strip()
    if os.environ.get("DOPPLER_PROJECT") != PROJECT or config not in ENVIRONMENTS:
        print(f"run it under `doppler run`, in {PROJECT}'s dev or prd", file=sys.stderr)
        return 1
    api, prefixes = ENVIRONMENTS[config]
    if not key.startswith(prefixes):
        print(
            f"{KEY} in {config} must start with {' or '.join(prefixes)}",
            file=sys.stderr,
        )
        return 1
    setup = Setup(key, doppler_store(config), dry_run=args.dry_run)
    try:
        setup.product()
        setup.webhook(
            f"{api}/v1/webhooks/stripe", stored=bool(os.environ.get(WEBHOOK_SECRET))
        )
        setup.payment_methods()
        # Last: storing the price is what puts events on sale.
        setup.price(args.price, os.environ.get(PRICE_ID))
    except SetupError as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
