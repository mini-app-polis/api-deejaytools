"""Sending one email through Brevo, for whoever keeps and retries it."""

from __future__ import annotations

from typing import Any

import httpx
import sentry_sdk

from ..config import get_settings

BREVO_URL = "https://api.brevo.com/v3/smtp/email"

#: How long one Brevo call may take. Bounded: a route may wait on it, and the
#: scheduler's pass holds its batch while it runs.
BREVO_TIMEOUT_SECONDS = 10.0

#: Brevo's sandbox: the request is checked and accepted, and nobody is emailed.
SANDBOX_HEADERS = {"X-Sib-Sandbox": "drop"}


def delivers() -> bool:
    """Whether emails reach anyone: in production only."""
    return get_settings().ENVIRONMENT.lower() == "production"


def backoff_ms(attempts: int) -> int:
    """Delay before the next try, given the attempts made so far:
    ``min(60 s × 2^attempts, 30 min)``."""
    return min(60_000 * 2**attempts, 30 * 60_000)


async def send(key: str, payload: dict[str, Any], what: str) -> str | None:
    """Send ``payload``. None when Brevo took it, else why not. Outside
    production Brevo checks it and delivers nothing (``SANDBOX_HEADERS``).

    Never raises. A refusal or an unreachable Brevo is reported to Sentry here,
    named by ``what``; the caller records the outcome.
    """
    if not delivers():
        payload = {**payload, "headers": SANDBOX_HEADERS}
    try:
        async with httpx.AsyncClient(timeout=BREVO_TIMEOUT_SECONDS) as client:
            res = await client.post(
                BREVO_URL,
                headers={"api-key": key, "Content-Type": "application/json"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        sentry_sdk.capture_exception(exc)
        return f"brevo_unreachable: {exc!r}"
    if not res.is_success:
        sentry_sdk.capture_message(
            f"Brevo refused {what} email: {res.status_code}", level="error"
        )
        return f"brevo_error status={res.status_code} body={res.text!r}"
    return None
