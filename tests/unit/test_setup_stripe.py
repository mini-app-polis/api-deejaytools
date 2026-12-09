"""scripts/setup_stripe.py: what it makes in Stripe, and what it stores."""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
import respx

from api_deejaytools.services.stripe import API, WEBHOOK_EVENTS

ROOT = Path(__file__).resolve().parents[2]
URL = "https://api-dev.deejaytools.com/v1/webhooks/stripe"
SECRET = "whsec_made"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "setup_stripe", ROOT / "scripts" / "setup_stripe.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Account:
    """A Stripe account and a Doppler config, as far as the script uses them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.env = monkeypatch
        self.products: dict[str, dict[str, Any]] = {}
        self.prices: list[dict[str, Any]] = []
        self.endpoints: list[dict[str, Any]] = []
        self.methods: dict[str, Any] = {
            "id": "pmc_1",
            "is_default": True,
            "application": None,
            "card": {"display_preference": {"value": "on"}},
            "klarna": {"display_preference": {"value": "on"}},
            "affirm": {"display_preference": {"value": "off"}},
        }
        self.stored: dict[str, str] = {}
        self.writes = 0
        self.doppler_works = True
        self.script = _script()
        monkeypatch.setattr(self.script.subprocess, "run", self._doppler)
        monkeypatch.setenv("DOPPLER_PROJECT", "api-deejaytools")
        monkeypatch.setenv("DOPPLER_CONFIG", "dev")
        monkeypatch.setenv("DEEJAYTOOLS_STRIPE_SECRET_KEY", "sk_test_key")
        for name in ("WEBHOOK_SECRET", "EVENT_PRICE_ID"):
            monkeypatch.delenv(f"DEEJAYTOOLS_STRIPE_{name}", raising=False)

    def _doppler(self, command: list[str], *, input: str, **_: Any) -> None:
        assert command[:3] == ["doppler", "secrets", "set"]
        assert command[4:] == ["-p", "api-deejaytools", "-c", "dev"]
        if not self.doppler_works:
            raise subprocess.CalledProcessError(1, command)
        self.stored[command[3]] = input
        self.env.setenv(command[3], input)

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        form = dict(parse_qsl(request.content.decode()))
        if request.method != "GET":
            self.writes += 1
        match request.method, path.strip("/").split("/"):
            case "GET", ["products", pid]:
                found = self.products.get(pid)
                return httpx.Response(
                    200 if found else 404, json=found or {"error": {}}
                )
            case "POST", ["products", *pid]:
                product = self.products.setdefault(pid[0] if pid else form["id"], {})
                product.update(form, active=True)
                return httpx.Response(200, json=product)
            case "GET", ["prices"]:
                return httpx.Response(200, json={"data": self.prices[-1:]})
            case "POST", ["prices"]:
                price = {
                    "id": f"price_{len(self.prices) + 1}",
                    "unit_amount": int(form["unit_amount"]),
                    "currency": form["currency"],
                    "type": "one_time",
                }
                self.prices.append(price)
                return httpx.Response(200, json=price)
            case "GET", ["webhook_endpoints"]:
                return httpx.Response(200, json={"data": self.endpoints})
            case "POST", ["webhook_endpoints", *eid]:
                events = [v for k, v in form.items() if k.startswith("enabled_events")]
                if eid:
                    endpoint = next(e for e in self.endpoints if e["id"] == eid[0])
                    endpoint.update(enabled_events=events, status="enabled")
                    return httpx.Response(200, json=endpoint)
                endpoint = {
                    "id": f"we_{self.writes}",
                    "url": form["url"],
                    "enabled_events": events,
                    "status": "enabled",
                }
                self.endpoints.append(endpoint)
                return httpx.Response(200, json={**endpoint, "secret": SECRET})
            case "DELETE", ["webhook_endpoints", eid]:
                self.endpoints = [e for e in self.endpoints if e["id"] != eid]
                return httpx.Response(200, json={"deleted": True})
            case "GET", ["payment_method_configurations"]:
                return httpx.Response(200, json={"data": [self.methods]})
            case "POST", ["payment_method_configurations", "pmc_1"]:
                for key, value in form.items():
                    self.methods[key.split("[")[0]]["display_preference"]["value"] = (
                        value
                    )
                return httpx.Response(200, json=self.methods)
        raise AssertionError(f"{request.method} {path}")

    def run(self, *args: str) -> int:
        with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
            router.route(url__startswith=API).mock(side_effect=self.answer)
            return int(self.script.main(list(args)))


@pytest.fixture
def account(monkeypatch: pytest.MonkeyPatch) -> Account:
    return Account(monkeypatch)


def test_a_fresh_account_is_set_up_and_its_values_stored(
    account: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    assert account.run("--price", "99") == 0
    assert account.prices[0]["unit_amount"] == 9900
    (endpoint,) = account.endpoints
    assert endpoint["url"] == URL
    assert endpoint["enabled_events"] == list(WEBHOOK_EVENTS)
    assert account.methods["klarna"]["display_preference"]["value"] == "off"
    assert account.methods["card"]["display_preference"]["value"] == "on"
    assert account.stored == {
        "DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET": SECRET,
        "DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID": "price_1",
    }
    out = capsys.readouterr()
    for secret in (SECRET, "sk_test_key"):
        assert secret not in out.out + out.err


def test_running_again_changes_nothing(account: Account) -> None:
    account.run("--price", "99")
    writes = account.writes
    account.stored.clear()
    assert account.run("--price", "99.00") == 0
    assert (account.writes, account.stored) == (writes, {})


def test_a_dry_run_changes_nothing(
    account: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    assert account.run("--price", "99", "--dry-run") == 0
    assert (account.writes, account.stored) == (0, {})
    assert "would create the price, 99.00 USD once" in capsys.readouterr().out


def test_another_price_replaces_the_one_on_sale(account: Account) -> None:
    account.run("--price", "99")
    account.run("--price", "120")
    assert account.stored["DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID"] == "price_2"


def test_a_webhook_whose_secret_is_lost_is_made_again(account: Account) -> None:
    account.run("--price", "99")
    old = account.endpoints[0]["id"]
    account.env.delenv("DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET")
    account.run("--price", "99")
    assert [e["id"] == old for e in account.endpoints] == [False]


def test_a_webhook_changed_by_hand_is_corrected_and_others_left_alone(
    account: Account,
) -> None:
    other = {"id": "we_other", "url": "https://example.test/hook"}
    account.endpoints.append(other)
    account.run("--price", "99")
    ours = account.endpoints[1]
    ours.update(enabled_events=["charge.refunded"], status="disabled")
    account.run("--price", "99")
    assert ours["enabled_events"] == list(WEBHOOK_EVENTS)
    assert account.endpoints == [other, ours]


def test_a_secret_doppler_does_not_take_leaves_no_webhook(account: Account) -> None:
    account.doppler_works = False
    assert account.run("--price", "99") == 1
    assert (account.endpoints, account.prices) == ([], [])


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DEEJAYTOOLS_STRIPE_SECRET_KEY", "sk_live_key"),
        ("DEEJAYTOOLS_STRIPE_SECRET_KEY", ""),
        ("DOPPLER_CONFIG", "prd"),
        ("DOPPLER_CONFIG", ""),
        ("DOPPLER_PROJECT", "another"),
    ],
)
def test_it_refuses_a_key_for_the_other_mode_or_another_config(
    account: Account, name: str, value: str
) -> None:
    account.env.setenv(name, value)
    assert account.run("--price", "99") == 1
    assert account.writes == 0


@pytest.mark.parametrize("price", ["free", "0", "9.999", "-5", "NaN"])
def test_it_refuses_what_is_not_a_price(account: Account, price: str) -> None:
    with pytest.raises(SystemExit):
        account.run("--price", price)


def test_the_webhook_events_are_the_ones_the_decision_names() -> None:
    (adr,) = (ROOT / "docs" / "decisions").glob("ADR-0017-*.md")
    named = re.findall(r"^\| `([a-z_.]+)` \|", adr.read_text(), re.MULTILINE)
    assert named == list(WEBHOOK_EVENTS)
