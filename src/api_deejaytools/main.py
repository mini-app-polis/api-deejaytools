"""The api-deejaytools FastAPI app.

Serves the web app over the deejaytools database, on the wire contract it
expects (ADR-0007, ADR-0010). Package
identity (DOC-009): the repository is api-deejaytools, the distribution is
``api-deejaytools`` and the import package is ``api_deejaytools``.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from mini_app_polis import activity
from mini_app_polis.environment import log_settings
from mini_app_polis.logger import LOG_START, LOG_WARNING, get_logger, with_log_prefix
from mini_app_polis.request_metrics import RequestMetricsMiddleware
from mini_app_polis.sentry import init_sentry
from sentry_sdk.integrations.fastapi import FastApiIntegration

from . import __version__, cache_bus, idle
from .cache import drop_local
from .config import get_settings
from .errors import ignore_client_disconnects, install_error_handlers
from .middleware import (
    BodyLimitMiddleware,
    DeadlineMiddleware,
    PostgresWindows,
    RateLimitMiddleware,
)
from .routers import (
    admin_checkins,
    admin_developer_access,
    admin_drive_jobs,
    admin_event_registrations,
    admin_event_submissions,
    admin_registration_emails,
    admin_registration_songs,
    admin_songs,
    admin_users,
    audio_check_files,
    audio_checks,
    auth,
    checkins,
    developer_access,
    divisions,
    dj_songs,
    event_divisions,
    event_entries,
    event_people,
    event_purchases,
    event_song_submissions,
    event_staff,
    events,
    feedback,
    fx,
    fx_uploads,
    internal,
    managed_partnerships,
    meta,
    pairs,
    partners,
    platform,
    queue,
    registration_reminders,
    runs,
    sessions,
    song_uploads,
    songs,
    teams,
    webhooks,
    worker,
)
from .services import cloudwatch, notifications
from .services.scheduler import start_scheduler
from .zod_types import document_zod_bodies

logger = get_logger()

NOTIFICATION_DRAIN_SECONDS = 5.0
"""How long shutdown waits for Discord messages still in flight."""

METRICS_ROUTES = (
    "/v1/checkins",
    "/v1/queue/promote",
    "/v1/queue/{session_id}/active",
    "/v1/queue/{session_id}/waiting",
)
"""Route templates that get their own Latency series in CloudWatch.

Each is a billed metric, so this is the event floor only: check-in and
promote, the two queue transactions that lock the session row (ADR-0006),
and the two public queue reads the floor screens poll. Must match the API
routes charted on the infra repo's CloudWatch dashboard.
"""


GZIP_MINIMUM_BYTES = 1000
"""Answers smaller than this are sent uncompressed: below it gzip saves too
little to be worth the work."""


#: The share of production requests traced to Sentry. Every query in a traced
#: request is a span, and the fleet's Sentry plan holds 5M spans a month across
#: both APIs: at every request they used it up in ten days. Errors are reported
#: whatever this is.
PRODUCTION_TRACES_SAMPLE_RATE = 0.1


def traces_sample_rate(environment: str) -> float:
    """How many requests are traced: a sample in production, none elsewhere,
    where the test suites would spend the quota."""
    return PRODUCTION_TRACES_SAMPLE_RATE if environment.lower() == "production" else 0.0


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize and tear down process-level app resources."""
    settings = get_settings()
    # An empty DSN in production logs an ERROR rather than passing silently
    # (CD-038).
    sentry_on = init_sentry(
        "api-deejaytools",
        dsn_var="SENTRY_DSN_APIS",
        dsn=settings.SENTRY_DSN_APIS or "",
        integrations=[FastApiIntegration()],
        traces_sample_rate=traces_sample_rate(settings.ENVIRONMENT),
    )
    if sentry_on:
        # A client that went away mid-request is not an error (errors.py).
        ignore_client_disconnects()
    logger.info(
        with_log_prefix(
            LOG_START,
            f"api-deejaytools starting (env={settings.ENVIRONMENT}, "
            f"sentry={'on' if sentry_on else 'off'}, "
            f"sleep_when_idle={'on' if idle.enabled(settings) else 'off'})",
        )
    )
    # One line per setting; a value only for names on SETTINGS_ALLOWLIST.
    log_settings(settings)
    # Off under DISABLE_SCHEDULER=1 and ENVIRONMENT=test (services/scheduler.py).
    scheduler = start_scheduler(settings)
    # Drops other workers' cached reads when this one writes (cache_bus.py).
    cache_bus.start(
        settings.DEEJAYTOOLS_DATABASE_URL,
        drop_local,
        quiet=lambda: idle.quiet(settings),
    )
    yield
    await cache_bus.stop()
    if scheduler is not None:
        await scheduler.stop()
    # Let Discord messages already dispatched (a last fault, a song added)
    # go out, briefly: a deploy must not wait on Discord.
    with suppress(TimeoutError):
        await asyncio.wait_for(
            activity.wait_for_deliveries(), NOTIFICATION_DRAIN_SECONDS
        )
    logger.info(with_log_prefix(LOG_WARNING, "api-deejaytools shutting down"))


def _build_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="api-deejaytools",
        version=__version__,
        lifespan=lifespan,
        # /v1/events/ is a 404, not a redirect to /v1/events.
        redirect_slashes=False,
    )

    # First, so its 500 handling sits inside every middleware below.
    install_error_handlers(app)

    # Starlette runs the last-added middleware first. Inside out: gzip, the
    # deadline, the rate limit (both /v1/* only), the body limit, then CORS
    # around all of them so its headers reach every answer.
    #
    # Gzip compresses answers of GZIP_MINIMUM_BYTES or more for a client that
    # accepts it (GET /v1/songs carries each song's waveform). It touches only
    # the answer's encoding, length and Vary: Cache-Control is kept, and the
    # response cache holds the uncompressed bytes. Audio, partial (206) and
    # already-encoded answers pass through as they are.
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MINIMUM_BYTES)
    app.add_middleware(DeadlineMiddleware)
    # Windows in Postgres, so the limits hold across workers (ADR-0014).
    app.add_middleware(RateLimitMiddleware, store=PostgresWindows())
    app.add_middleware(BodyLimitMiddleware)

    # Origins from DEEJAYTOOLS_CORS_ORIGINS, these
    # methods and headers, no credentials (the web app sends a bearer token).
    # sentry-trace and baggage carry the browser's Sentry trace into the API.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.DEEJAYTOOLS_CORS_ORIGINS,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "sentry-trace", "baggage"],
    )

    # Discord: the request's committed changes to activity, a 5xx or an
    # unhandled exception to errors. Added after CORS so it wraps every
    # layer above, and sees the status that went on the wire (a deadline's
    # 503 included) with the fault detail the error middleware recorded.
    # Importing notifications registered the listeners that do the tally.
    app.middleware("http")(notifications.activity_middleware)

    # Every request tells the background work the service is in use, so it
    # holds off only while nobody is (idle.py).
    app.add_middleware(idle.ActivityMiddleware)

    # Outermost, so its clock covers everything the client waits for.
    app.add_middleware(
        RequestMetricsMiddleware,
        service="api-deejaytools",
        client_factory=lambda: cloudwatch.client_factory(settings),
        exclude_paths=["/health", "/version"],
        routes=METRICS_ROUTES,
    )

    routers = (
        meta.router,
        internal.router,
        auth.router,
        events.router,
        event_staff.router,
        event_entries.router,
        event_people.router,
        event_purchases.router,
        sessions.router,
        partners.router,
        pairs.router,
        teams.router,
        managed_partnerships.router,
        event_song_submissions.router,
        fx.router,
        fx_uploads.router,
        dj_songs.router,
        song_uploads.router,
        songs.router,
        feedback.router,
        divisions.router,
        event_divisions.router,
        admin_users.router,
        admin_songs.router,
        admin_event_submissions.router,
        admin_event_registrations.router,
        admin_registration_songs.router,
        admin_registration_emails.router,
        registration_reminders.router,
        admin_drive_jobs.router,
        checkins.router,
        queue.router,
        runs.router,
        admin_checkins.router,
        webhooks.router,
        audio_check_files.router,
        audio_checks.router,
        worker.router,
        platform.router,
        developer_access.router,
        admin_developer_access.router,
    )
    for router in routers:
        app.include_router(router)
    document_zod_bodies(app, routers)
    return app


app = _build_app()
