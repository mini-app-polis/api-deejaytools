"""Authentication and authorization — an identity enforcement point.

Verification, the decision and the store come from the shared ``identity``
library (AUTH-004); this module is configuration and thin FastAPI adapters,
shaped like api-kaianolevine-com's ``auth.py``. Its answers are the web
app's contract (ADR-0010):

    no or bad credential              401 UNAUTHORIZED   "Authentication required"
    valid credential, no principal    401 USER_NOT_SYNCED "Call POST /v1/auth/sync first"
    principal without the scope       403 FORBIDDEN      "Admin access required"

``require_scope(...)`` is the guard for every scoped route: verify, resolve,
authorize, emit audit, once per request. Every decision is audited, allow and
deny alike. The route-to-scope table is ADR-0008.

``require_scope(scope, any_event=True)`` is for a route open to every
event's staff without being about one event (the FX pool, ADR-0015): a
scope held through a role allows, and so does a grant of it on any event.

``require_event_scope(scope, EventRef(...))`` is the same guard for a route
about one event (ADR-0012). The route says where the request names its event
(a path parameter, a query parameter or a body field) and whether that names
the event itself, a session or a queue entry; the guard resolves it to
``event:<event_id>`` and decides with the caller's explicit grants on it. The
scope held through a role (an admin's) still allows anywhere; a per-event
staff role allows only on the event it was granted for.

Public routes (API-008) — no credential required, none read except where
noted:

    GET  /health
    GET  /v1/divisions
    GET  /v1/events
    GET  /v1/events/{id}
    GET  /v1/events/{id}/divisions
    GET  /v1/event-purchases/offer
    GET  /v1/audio-checks/standard
    GET  /v1/audio-checks/limits
    GET  /v1/sessions               a credential is read, never required
    GET  /v1/sessions/{id}          a credential is read, never required
    GET  /v1/queue/{session_id}/active
    GET  /v1/queue/{session_id}/waiting
    POST /v1/feedback

AI detection: ``GET /v1/audio-check-files/{token}/{filename}``, gated by the token, a
short-lived link the API made for SH Labs (services/audio_links.py, ADR-0019).

Stripe: ``POST /v1/webhooks/stripe``, gated by Stripe's signature over the body
(routers/webhooks.py) and failing closed when the Stripe keys are unset.

Operator: ``GET /internal/tick``, gated by TICK_SECRET (or
TICK_SECRET_PREVIOUS during a rotation) and failing closed when TICK_SECRET is
unset.

Authenticated-only — a verified credential, no scope (AUTH-003). This is the
whole list; a route added to it needs a reason of the same shape:

    POST /v1/auth/sync   where a person becomes a principal. It cannot
                         require one.
    GET  /v1/auth/me     reads only the caller's own record, including
                         whether they have a principal yet.

Machine: ``POST /v1/worker/...`` (routers/worker.py, ADR-0020), called by
deejaytools-worker-cog alone. ``require_machine_scope(scope)`` verifies its
named key through ``identity.apikey`` against
DEEJAYTOOLS_WORKER_COG_API_KEY (or its _PREVIOUS during a rotation), then
resolves, authorizes and audits as ``require_scope`` does (CD-030). The
matched key names the machine; nothing in the request does. With the key
unset every call is a 401. A Clerk session is never accepted there, and the
machine's key is never accepted anywhere else: every other route verifies
Clerk's sessions only, for the one issuer in settings.

Platform: ``GET /v1/platform/...`` (routers/platform.py, ADR-0021), called by
platforms other people run. ``require_platform_scope(scope)`` verifies the
platform's developer key against the hashes in ``developer_keys``
(developer_keys.py), then resolves, authorizes and audits as
``require_scope`` does. The key proves the platform's own principal, never
the person whose account it belongs to. A Clerk session or the worker's key
is never accepted there, and a developer key is never accepted anywhere else.

Header parity (AUTH-002): callers send ``Authorization: Bearer <token>``, the
header common-python-utils' ``KaianoApiClient`` sends: the web app with a
Clerk session JWT, the worker with its named key, a platform with its
developer key.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

from fastapi import Depends, Header, Request
from identity.apikey import API_KEY_ISSUER, ApiKeyVerifier, MachineKey
from identity.clerk import ClerkIssuer, ClerkVerifier
from identity.errors import CredentialInvalid, IssuerUnavailable
from identity.policy import authorize as decide
from identity.store import (
    Issuer,
    PrincipalRole,
    SqlAlchemyAuditSink,
    SqlAlchemyPrincipalStore,
    new_audit_event,
)
from identity.store import Principal as PrincipalRow
from identity.types import Principal, Role, VerifiedSubject
from mini_app_polis.logger import LOG_START, LOG_WARNING, get_logger, with_log_prefix
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .database import get_db_session, get_sessionmaker
from .developer_keys import KEY_ID_CLAIM, read_key, verify_developer_key
from .errors import api_error, forbidden, unauthorized, user_not_synced
from .event_connections import is_connected
from .models import EventStaffGrant, QueueEntry, User
from .models import Session as FloorSession

logger = get_logger()

ENFORCEMENT_POINT = "api-deejaytools"

ROLE_DANCER = "deejaytools-dancer"
ROLE_ADMIN = "deejaytools-admin"

# Per-event staff roles (ADR-0012): the name on the wire and in
# event_staff_grants.role, and the identity role that defines its scopes.
# Granted on one event only, as explicit grants; never a principal role.
StaffRole = Literal["coordinator", "dj", "routines", "event-manager"]
STAFF_ROLES: dict[str, str] = {
    "coordinator": "deejaytools-event-coordinator",
    "dj": "deejaytools-event-dj",
    "routines": "deejaytools-event-routines",
    "event-manager": "deejaytools-event-manager",
}
EVENT_MANAGER = "event-manager"
STAFF_WRITE_SCOPE = "deejaytools.staff.write"

# The one machine caller (ADR-0020) and the role its principal holds.
WORKER_MACHINE = "deejaytools-worker-cog"
ROLE_WORKER = "deejaytools-worker"
#: What an approval of developer access gives (ADR-0021): the person's role,
#: to manage their account's keys, and their platform's, to read events.
ROLE_DEVELOPER = "deejaytools-developer"
ROLE_PLATFORM = "deejaytools-platform"


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


@lru_cache(maxsize=4)
def _verifier(issuer: str, jwks_url: str) -> ClerkVerifier:
    """Cached across requests: the JWKS cache lives inside the verifier."""
    return ClerkVerifier([ClerkIssuer(issuer=issuer, jwks_url=jwks_url)])


def get_verifier() -> ClerkVerifier | None:
    """The verifier for the configured issuer, or None when none is configured."""
    settings = get_settings()
    issuer, jwks_url = settings.clerk_issuer, settings.clerk_jwks_url
    if not (issuer and jwks_url):
        return None
    return _verifier(issuer, jwks_url)


#: The credential verified for the current request and what came of it, kept
#: by ``verified_credential`` so the route's own check does not verify again.
_verified: ContextVar[tuple[str, VerifiedSubject | Exception] | None] = ContextVar(
    "verified_credential", default=None
)


async def _verify(verifier: ClerkVerifier, credential: str) -> VerifiedSubject:
    """``verifier.verify``, or the outcome already reached for this
    request's credential (``verified_credential``)."""
    kept = _verified.get()
    if kept is not None and kept[0] == credential:
        if isinstance(kept[1], Exception):
            raise kept[1]
        return kept[1]
    return await verifier.verify(credential)


@asynccontextmanager
async def verified_credential(
    authorization: str | None,
) -> AsyncIterator[VerifiedSubject | None]:
    """Verify a request's bearer credential ahead of its route.

    For the rate limit (middleware.py), which keys a signed-in request on
    its verified user. Yields the subject, or None when there is no bearer
    credential, no issuer is configured, or it fails verification for any
    reason: the route answers the failure itself. Inside the block,
    ``verify_bearer`` and the optional-caller reads take the outcome for the
    same credential rather than verifying it again.
    """
    if not authorization or not authorization.startswith("Bearer "):
        yield None
        return
    verifier = get_verifier()
    if verifier is None:
        yield None
        return
    credential = authorization[len("Bearer ") :]
    outcome: VerifiedSubject | Exception
    try:
        outcome = await verifier.verify(credential)
    except Exception as exc:  # noqa: BLE001 - kept for the route to answer
        outcome = exc
    token = _verified.set((credential, outcome))
    try:
        yield None if isinstance(outcome, Exception) else outcome
    finally:
        _verified.reset(token)


async def verify_bearer(authorization: str | None) -> VerifiedSubject:
    """Verify ``Authorization: Bearer <Clerk session JWT>``.

    The scheme must be exactly ``Bearer ``. A credential that was judged and
    failed — no header, bad token, untrusted issuer, unconfigured issuer — is
    a 401. An issuer that could not be reached (``IssuerUnavailable``: its
    JWKS did not answer) is a 503: the credential was never judged, and a 401
    would make the web app sign the user out over an outage that heals on the
    next request. The reason is logged with the verifier's own message either
    way.
    """
    if not authorization or not authorization.startswith("Bearer "):
        logger.warning(with_log_prefix(LOG_WARNING, "auth_failed: missing_token"))
        raise unauthorized()
    verifier = get_verifier()
    if verifier is None:
        logger.warning(
            with_log_prefix(
                LOG_WARNING,
                "auth_failed: DEEJAYTOOLS_CLERK_ISSUER / DEEJAYTOOLS_CLERK_JWKS_URL unset",
            )
        )
        raise unauthorized()
    try:
        return await _verify(verifier, authorization[len("Bearer ") :])
    except IssuerUnavailable as exc:
        logger.warning(with_log_prefix(LOG_WARNING, f"auth_unavailable: {exc!r}"))
        raise api_error(
            503, "AUTH_UNAVAILABLE", "Identity provider unreachable; retry shortly"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - every judged failure is a 401
        logger.warning(with_log_prefix(LOG_WARNING, f"auth_failed: {exc!r}"))
        raise unauthorized() from exc


#: As ``_verified``, for a developer key (``verified_platform``). Apart from
#: it, so neither kind of guard can take the other's outcome.
_verified_platform: ContextVar[tuple[str, VerifiedSubject | Exception] | None] = (
    ContextVar("verified_platform", default=None)
)


async def _verify_platform_key(api_key: str) -> VerifiedSubject:
    """The platform a developer key proves, or the outcome already reached
    for this request's key (``verified_platform``)."""
    kept = _verified_platform.get()
    if kept is not None and kept[0] == api_key:
        if isinstance(kept[1], Exception):
            raise kept[1]
        return kept[1]
    presented = read_key(api_key)
    async with get_sessionmaker()() as session:
        return await verify_developer_key(presented, session)


@asynccontextmanager
async def verified_platform(
    authorization: str | None,
) -> AsyncIterator[VerifiedSubject | None]:
    """``verified_credential`` for the platform routes: the platform a
    request's developer key proves, or None. The route's guard takes the
    outcome rather than verifying the key again."""
    if not authorization or not authorization.startswith("Bearer "):
        yield None
        return
    api_key = authorization[len("Bearer ") :]
    outcome: VerifiedSubject | Exception
    try:
        outcome = await _verify_platform_key(api_key)
    except Exception as exc:  # noqa: BLE001 - kept for the route to answer
        outcome = exc
    reset_to = _verified_platform.set((api_key, outcome))
    try:
        yield None if isinstance(outcome, Exception) else outcome
    finally:
        _verified_platform.reset(reset_to)


async def verify_platform(authorization: str | None) -> VerifiedSubject:
    """Verify ``Authorization: Bearer <developer key>``.

    Anything but a live key is a 401, its reason logged and never the key.
    A database that cannot be read is the error it is anywhere else: the key
    was not judged.
    """
    if not authorization or not authorization.startswith("Bearer "):
        logger.warning(
            with_log_prefix(LOG_WARNING, "platform_auth_failed: missing_token")
        )
        raise unauthorized()
    try:
        return await _verify_platform_key(authorization[len("Bearer ") :])
    except CredentialInvalid as exc:
        logger.warning(with_log_prefix(LOG_WARNING, f"platform_auth_failed: {exc}"))
        raise unauthorized() from exc


def get_machine_verifier() -> ApiKeyVerifier:
    """The named-key verifier for the machines this API trusts: the worker.

    Built per call from settings, so a rotation needs only a restart. A
    machine with no key configured is dropped by ``ApiKeyVerifier``, so an
    unset key refuses every credential rather than matching an empty one.
    """
    settings = get_settings()
    return ApiKeyVerifier(
        [
            MachineKey(
                WORKER_MACHINE,
                settings.DEEJAYTOOLS_WORKER_COG_API_KEY or "",
                previous=settings.DEEJAYTOOLS_WORKER_COG_API_KEY_PREVIOUS,
            )
        ]
    )


async def verify_machine(authorization: str | None) -> VerifiedSubject:
    """Verify ``Authorization: Bearer <named key>``; any failure is a 401.

    The reason is logged, never the key. A rotation's old key is logged
    when it matches, so it is retired once nothing presents it.
    """
    if not authorization or not authorization.startswith("Bearer "):
        logger.warning(
            with_log_prefix(LOG_WARNING, "machine_auth_failed: missing_token")
        )
        raise unauthorized()
    try:
        subject = await get_machine_verifier().verify(authorization[len("Bearer ") :])
    except Exception as exc:  # noqa: BLE001 - every failure is a 401
        logger.warning(with_log_prefix(LOG_WARNING, f"machine_auth_failed: {exc!r}"))
        raise unauthorized() from exc
    if subject.key_slot == "previous":
        logger.warning(
            with_log_prefix(
                LOG_WARNING,
                f"machine_auth_previous_key machine={subject.subject}",
            )
        )
    return subject


async def ensure_machine_principal(session: AsyncSession, name: str) -> None:
    """Provision a verified machine's principal with ``deejaytools-worker``.

    As ``ensure_principal`` does for a person at sync: the named-key issuer
    row, the machine principal and its role, each written if missing. Only
    a machine whose key verified reaches here, and the worker is the only
    machine configured. Commits.
    """
    await session.execute(
        insert(Issuer)
        .values(issuer=API_KEY_ISSUER, display_name="Named API keys", jwks_url=None)
        .on_conflict_do_nothing(index_elements=[Issuer.issuer])
    )
    await session.execute(
        insert(PrincipalRow)
        .values(
            kind="machine",
            issuer=API_KEY_ISSUER,
            subject=name,
            display_name=name,
            email=None,
        )
        .on_conflict_do_nothing(
            index_elements=[PrincipalRow.issuer, PrincipalRow.subject]
        )
    )
    principal_id = (
        await session.execute(
            select(PrincipalRow.id).where(
                PrincipalRow.issuer == API_KEY_ISSUER, PrincipalRow.subject == name
            )
        )
    ).scalar_one()
    await session.execute(
        insert(PrincipalRole)
        .values(principal_id=principal_id, role_name=ROLE_WORKER, granted_by="apikey")
        .on_conflict_do_nothing(
            index_elements=[PrincipalRole.principal_id, PrincipalRole.role_name]
        )
    )
    await session.commit()
    logger.info(
        with_log_prefix(LOG_START, f"provisioned machine {name} roles={[ROLE_WORKER]}")
    )


# ---------------------------------------------------------------------------
# Resolve
# ---------------------------------------------------------------------------


def _store(session: AsyncSession) -> SqlAlchemyPrincipalStore:
    return SqlAlchemyPrincipalStore(session, enforcement_point=ENFORCEMENT_POINT)


async def resolve_principal(
    subject: VerifiedSubject, session: AsyncSession
) -> Principal | None:
    """The caller's principal, or None if they have not been provisioned."""
    return await _store(session).resolve(subject)


def is_admin(caller: Caller) -> bool:
    """Whether the caller holds the admin role (and so sees emails whole)."""
    return wire_role(caller.principal) == "admin"


def wire_role(principal: Principal | None) -> Literal["user", "admin"]:
    """The ``role`` the web app sees, derived from the ``deejaytools-admin`` grant."""
    return (
        "admin" if principal is not None and ROLE_ADMIN in principal.roles else "user"
    )


async def provision_principal(subject: VerifiedSubject, session: AsyncSession) -> None:
    """Make sure a signed-in person is a principal with ``deejaytools-dancer``.

    Idempotent, and does not commit: ``POST /v1/auth/sync`` runs it in the
    same transaction as its ``users`` upsert.

    - The configured issuer row is written if missing. Each environment has
      its own Clerk instance, and the conformance suite rebuilds the schema
      under a running service, so the row cannot be relied on to come from a
      migration or from startup.
    - A principal created here is never granted ``deejaytools-admin``:
      admin access is only granted through
      ``PATCH /v1/admin/users/{id}/role``.
    - ``deejaytools-dancer`` is ensured on every call.
    """
    await ensure_principal(
        session,
        issuer=subject.issuer,
        subject=subject.subject,
        email=str(subject.claims.get("email") or "") or None,
        granted_by="auth_sync",
    )


async def ensure_principal(
    session: AsyncSession,
    *,
    issuer: str,
    subject: str,
    email: str | None,
    granted_by: str,
) -> uuid.UUID:
    """The principal for ``(issuer, subject)``, provisioned if missing.

    ``provision_principal``'s rules, for a subject known by its ids rather
    than by a verified credential: the issuer row is written if missing and
    ``deejaytools-dancer`` is ensured on every call, granted by
    ``granted_by``. Idempotent, and does not commit. Returns the principal id.

    Also used by ``PATCH /v1/admin/users/{id}/role`` for a target who has a
    ``users`` row but no principal yet, so the grant has a principal to go
    to.
    """
    settings = get_settings()
    await session.execute(
        insert(Issuer)
        .values(
            issuer=issuer,
            display_name="deejaytools (Clerk)",
            jwks_url=settings.clerk_jwks_url,
        )
        .on_conflict_do_nothing(index_elements=[Issuer.issuer])
    )
    created = (
        await session.execute(
            insert(PrincipalRow)
            .values(
                kind="human",
                issuer=issuer,
                subject=subject,
                display_name=email or "",
                email=email,
            )
            .on_conflict_do_nothing(
                index_elements=[PrincipalRow.issuer, PrincipalRow.subject]
            )
            .returning(PrincipalRow.id)
        )
    ).scalar_one_or_none()
    principal_id: uuid.UUID = (
        created
        or (
            await session.execute(
                select(PrincipalRow.id).where(
                    PrincipalRow.issuer == issuer,
                    PrincipalRow.subject == subject,
                )
            )
        ).scalar_one()
    )

    roles = [ROLE_DANCER]
    await session.execute(
        insert(PrincipalRole)
        .values(
            [
                {
                    "principal_id": principal_id,
                    "role_name": r,
                    "granted_by": granted_by,
                }
                for r in roles
            ]
        )
        .on_conflict_do_nothing(
            index_elements=[PrincipalRole.principal_id, PrincipalRole.role_name]
        )
    )
    if created is not None:
        logger.info(
            with_log_prefix(LOG_START, f"provisioned principal {subject} roles={roles}")
        )
    return principal_id


# ---------------------------------------------------------------------------
# The event a request is about (ADR-0012)
# ---------------------------------------------------------------------------

EVENT_RESOURCE_PREFIX = "event:"


def event_resource(event_id: str) -> str:
    """The identity resource an event's staff grants are held on."""
    return f"{EVENT_RESOURCE_PREFIX}{event_id}"


@dataclass(frozen=True, slots=True)
class EventRef:
    """Where a request names the event it is about.

    ``source`` is ``"path"`` (a path parameter), ``"query"`` (a query
    parameter, sent once) or ``"body"`` (a field of the JSON body); ``name``
    is the parameter or field. ``kind`` says what the value is the id of:
    the event itself, a session of it, or a queue entry in one of its
    sessions. A session or queue entry is looked up to its event before the
    decision.
    """

    source: Literal["path", "query", "body"]
    name: str
    kind: Literal["event", "session", "queue_entry"] = "event"


def ref_value(
    ref: EventRef, path_params: Mapping[str, Any], body: Any, query: Any = None
) -> str | None:
    """The id ``ref`` points at in a request, or None when it is not there.

    Only a non-empty string counts, and a query parameter only when it is
    sent once (``query`` is the request's ``QueryParams``): anything else is
    the validator's to refuse, and decides as if no event were named.
    """
    if ref.source == "path":
        raw = path_params.get(ref.name)
    elif ref.source == "query":
        values = query.getlist(ref.name) if query is not None else []
        raw = values[0] if len(values) == 1 else None
    else:
        raw = body.get(ref.name) if isinstance(body, dict) else None
    return raw if isinstance(raw, str) and raw else None


async def _json_body(request: Request) -> Any:
    """The request's JSON body, or None. Starlette caches the bytes, so the
    route's own body validator reads them again."""
    try:
        raw = await request.body()
        return json.loads(raw) if raw else None
    except ValueError:  # UnicodeDecodeError and JSONDecodeError alike
        return None


async def resolve_event_id(
    ref: EventRef, request: Request, session: AsyncSession
) -> str | None:
    """The id of the event a request names through ``ref``, or None.

    An event id is taken as named, not looked up: no grant can exist on an
    event that does not, and the handler answers 404 for it. A session or
    queue entry that does not exist, or a session with no event, resolves
    to None.
    """
    body = await _json_body(request) if ref.source == "body" else None
    value = ref_value(ref, request.path_params, body, request.query_params)
    if value is None or ref.kind == "event":
        return value
    if ref.kind == "session":
        query = select(FloorSession.event_id).where(FloorSession.id == value)
    else:
        query = (
            select(FloorSession.event_id)
            .join(QueueEntry, QueueEntry.session_id == FloorSession.id)
            .where(QueueEntry.id == value)
        )
    event_id: str | None = (await session.execute(query)).scalar_one_or_none()
    return event_id


async def resolve_first_event_id(
    refs: tuple[EventRef, ...], request: Request, session: AsyncSession
) -> str | None:
    """The event the first of ``refs`` that resolves names, or None."""
    for ref in refs:
        event_id = await resolve_event_id(ref, request, session)
        if event_id is not None:
            return event_id
    return None


# ---------------------------------------------------------------------------
# Authorize + audit
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Caller:
    """Who a scoped request is from, once it has been allowed."""

    principal: Principal
    subject: VerifiedSubject
    # Set by require_event_scope: the event the request was decided for,
    # when it named one that resolved.
    event_id: str | None = None

    @property
    def user_id(self) -> str:
        """The ``users.id`` of the caller: their Clerk subject (API-006 pattern 1)."""
        return self.subject.subject


def require_scope(scope: str, *, any_event: bool = False):
    """Build a FastAPI dependency enforcing one scope.

    Runs the whole contract once per request: verify, resolve, authorize,
    emit audit. The audit event is written for allow and deny alike, with
    the real scope, even though a deny answers the generic
    "Admin access required".

    ``any_event=True`` is for a route that is about no one event but is open
    to every event's staff (the FX pool, ADR-0015): the caller is allowed
    when a role they hold carries the scope, or when they hold an explicit
    grant of it on any event. The decision is made on the first such event,
    and the audit record names it.
    """

    async def _dependency(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
        session: AsyncSession = Depends(get_db_session),
    ) -> Caller:
        return await _authorize_request(
            request, authorization, session, scope, (), any_event=any_event
        )

    return _dependency


def require_event_scope(scope: str, event: EventRef, *fallbacks: EventRef):
    """Build a FastAPI dependency enforcing one scope on the event a request names.

    ``require_scope``'s contract, with the request's event as the decision's
    resource: ``event`` says where the request names it, and each of
    ``fallbacks`` where to look when that does not resolve (the first that
    resolves decides). The caller is allowed when a role they hold carries
    the scope (anywhere), or when they hold an explicit grant of it on
    ``event:<event_id>`` (that event only). An event that cannot be resolved
    (not named, or an unknown session or queue entry) leaves the decision to
    roles alone; the handler then answers its own 404. The audit record
    names the resource.
    """
    refs = (event, *fallbacks)

    async def _dependency(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
        session: AsyncSession = Depends(get_db_session),
    ) -> Caller:
        return await _authorize_request(request, authorization, session, scope, refs)

    return _dependency


def require_machine_scope(scope: str):
    """Build a FastAPI dependency enforcing one scope for a machine caller.

    ``require_scope``'s contract for the worker routes: verify the named key
    (``verify_machine``), resolve the machine's principal (provisioned on
    first sight), authorize and emit audit, allow and deny alike. A Clerk
    session is not a named key, so it is a 401 here.
    """

    async def _dependency(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
        session: AsyncSession = Depends(get_db_session),
    ) -> Caller:
        subject = await verify_machine(authorization)
        principal = await _store(session).resolve(subject)
        if principal is None:
            await ensure_machine_principal(session, subject.subject)
            principal = await _store(session).resolve(subject)
        allowed = await _decide_and_audit(
            session,
            request,
            principal=principal,
            subject=subject,
            scope=scope,
            event_id=None,
            audit_resource=None,
        )
        request.state.caller = subject.subject
        if principal is None or not allowed:
            raise forbidden()
        return Caller(principal=principal, subject=subject)

    return _dependency


def require_platform_scope(scope: str):
    """Build a FastAPI dependency enforcing one scope for a platform.

    ``require_scope``'s contract for the platform routes (ADR-0021): verify
    the developer key (``verify_platform``), resolve the platform's own
    principal, authorize and emit audit, allow and deny alike. The key's id
    is logged with each decision. A platform with no principal is refused:
    only an approval makes one, never the key. No actor is set for the change
    feed: these routes only read, and the key's last use is not news.
    """

    async def _dependency(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
        session: AsyncSession = Depends(get_db_session),
    ) -> Caller:
        subject = await verify_platform(authorization)
        principal = await _store(session).resolve(subject)
        allowed = await _decide_and_audit(
            session,
            request,
            principal=principal,
            subject=subject,
            scope=scope,
            event_id=None,
            audit_resource=None,
        )
        key_id = subject.claims[KEY_ID_CLAIM]
        logger.info(
            with_log_prefix(
                LOG_START,
                f"platform_call platform={subject.subject} key={key_id} "
                f"scope={scope} allowed={allowed}",
            )
        )
        if principal is None or not allowed:
            raise forbidden()
        return Caller(principal=principal, subject=subject)

    return _dependency


async def _decide_and_audit(
    session: AsyncSession,
    request: Request,
    *,
    principal: Principal | None,
    subject: VerifiedSubject,
    scope: str,
    event_id: str | None,
    audit_resource: str | None,
) -> bool:
    """One decision, on ``event:<event_id>`` when an event is given, audited.

    The audit record names ``audit_resource``. Returns whether it allowed.
    """
    store = _store(session)
    resource = event_resource(event_id) if event_id is not None else None
    grants = (
        await store.load_explicit_grants(principal.id)
        if resource is not None and principal is not None
        else None
    )
    decision = decide(
        principal,
        scope,
        await store.load_roles(),
        resource=resource,
        explicit_grants=grants,
    )
    await SqlAlchemyAuditSink(session).emit_audit(
        new_audit_event(
            enforcement_point=ENFORCEMENT_POINT,
            scope=scope,
            allowed=decision.allowed,
            reason=decision.reason,
            principal=principal,
            subject=subject,
            resource=audit_resource,
            request_id=request.headers.get("X-Request-Id"),
        )
    )
    return decision.allowed


async def _any_granted_event(
    session: AsyncSession, principal: Principal | None, scope: str
) -> str | None:
    """The first event (by id) the principal holds ``scope`` on through an
    explicit grant, or None."""
    if principal is None:
        return None
    grants = await _store(session).load_explicit_grants(principal.id)
    events = sorted(
        resource[len(EVENT_RESOURCE_PREFIX) :]
        for granted, resource in grants
        if granted == scope and resource.startswith(EVENT_RESOURCE_PREFIX)
    )
    return events[0] if events else None


async def _authorize_request(
    request: Request,
    authorization: str | None,
    session: AsyncSession,
    scope: str,
    refs: tuple[EventRef, ...],
    *,
    any_event: bool = False,
) -> Caller:
    """Verify, resolve, authorize and emit audit, for one scoped request."""
    subject = await verify_bearer(authorization)
    principal = await _store(session).resolve(subject)
    if any_event:
        event_id = await _any_granted_event(session, principal, scope)
    else:
        event_id = (
            await resolve_first_event_id(refs, request, session) if refs else None
        )
    allowed = await _decide_and_audit(
        session,
        request,
        principal=principal,
        subject=subject,
        scope=scope,
        event_id=event_id,
        audit_resource=event_resource(event_id) if event_id is not None else None,
    )

    if principal is None:
        # The answer for a valid token with no users row.
        raise user_not_synced()
    # The actor the Discord change feed names (services/notifications):
    # what the principal already holds, so no extra query.
    request.state.caller = caller_name(principal)
    if not allowed:
        raise forbidden()
    # A decision made on any event names no event the request is about.
    return Caller(
        principal=principal,
        subject=subject,
        event_id=None if any_event else event_id,
    )


async def authorize_on_event(
    caller: Caller,
    scope: str,
    event_id: str | None,
    session: AsyncSession,
    request: Request,
) -> None:
    """A second decision of ``scope``, on another event than the route's.

    For a change that also lands on a second event: a session moved to
    another event needs the scope there too. ``event_id`` None (no event)
    decides by roles alone, so only a scope held through a role allows it.
    Audited like the route's own decision; a deny is 403 FORBIDDEN.
    """
    if not await _decide_and_audit(
        session,
        request,
        principal=caller.principal,
        subject=caller.subject,
        scope=scope,
        event_id=event_id,
        audit_resource=event_resource(event_id) if event_id is not None else None,
    ):
        raise forbidden()


def caller_name(principal: Principal) -> str:
    """Who the caller is, for the Discord feed (``request.state.caller``).

    The principal's subject — the Clerk user id, their ``users.id`` — and
    never its display name or email: provisioning sets the display name to
    the email, and the feed's channels are shared with the whole fleet. An
    operator who needs the person looks the id up behind auth.
    """
    return principal.subject


# ---------------------------------------------------------------------------
# Optional caller, for the public session list and site feedback
# ---------------------------------------------------------------------------


async def optional_subject(authorization: str | None) -> VerifiedSubject | None:
    """The verified subject of an optional credential, or None for anonymous."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    verifier = get_verifier()
    if verifier is None:
        return None
    try:
        return await _verify(verifier, authorization[len("Bearer ") :])
    except Exception:  # noqa: BLE001 - anonymous on any failure, as today
        return None


@dataclass(frozen=True)
class OptionalCaller:
    """A synced caller on a public read."""

    user_id: str
    #: An admin, or staff on any event: someone who changes sessions and
    #: needs to see their change at once.
    runs_events: bool


async def optional_synced_caller(
    authorization: str | None, session: AsyncSession
) -> OptionalCaller | None:
    """The caller when they send a valid token and have synced, with whether
    they run events.

    Used by GET /v1/sessions, which is public: a credential is read, never
    required. No token, a bad token or an unsynced caller all mean
    anonymous, with no error. Nothing is authorized or audited: the caller
    only learns about their own check-ins, and ``runs_events`` only decides
    whether the read may come from the response cache.
    """
    subject = await optional_subject(authorization)
    if subject is None:
        return None
    row = await session.get(User, subject.subject)
    if row is None:
        return None
    principal = await resolve_principal(subject, session)
    if wire_role(principal) == "admin":
        return OptionalCaller(user_id=row.id, runs_events=True)
    grant = (
        await session.execute(
            select(EventStaffGrant.user_id)
            .where(EventStaffGrant.user_id == row.id)
            .limit(1)
        )
    ).first()
    return OptionalCaller(user_id=row.id, runs_events=grant is not None)


# ---------------------------------------------------------------------------
# Acting for another user (ADR-0008, "Acting on another user's behalf")
# ---------------------------------------------------------------------------

DELEGATION_SCOPE = "deejaytools.delegation.act"


async def authorize_delegation(
    caller: Caller,
    target_user_id: str,
    session: AsyncSession,
    request: Request,
    *,
    event_id: str | None = None,
) -> None:
    """The second decision a handler makes when ``on_behalf_of_user_id`` is sent.

    The route's own scope has already allowed the caller to act at all; this
    decides whether they may act for someone else, through the same
    authorize-and-audit path. With ``event_id`` (the event the action is at)
    the decision is on ``event:<event_id>``, so the event's Routines staff
    and event managers are allowed there (ADR-0012); without one, only the scope held
    through a role (an admin's) allows. The target is the subject of the
    action, never the caller's identity: the audit event's resource names
    it, as ``<target>`` or, with an event,
    ``event:<event_id>/on-behalf-of/<target>``. A deny answers 403 FORBIDDEN
    "Admin access required". Call it before reading the target.

    An event's staff act only for the event's own people: a target who is not
    connected to the event (``event_connections``) is decided as though no
    event were sent, so only the scope held through a role allows it.
    """
    if event_id is not None and not await is_connected(
        session, event_id, target_user_id
    ):
        event_id = None
    audit_resource = (
        f"{event_resource(event_id)}/on-behalf-of/{target_user_id}"
        if event_id is not None
        else target_user_id
    )
    if not await _decide_and_audit(
        session,
        request,
        principal=caller.principal,
        subject=caller.subject,
        scope=DELEGATION_SCOPE,
        event_id=event_id,
        audit_resource=audit_resource,
    ):
        raise forbidden()


# ---------------------------------------------------------------------------
# Staff grants and revokes (ADR-0012)
# ---------------------------------------------------------------------------


async def load_roles(session: AsyncSession) -> dict[str, Role]:
    """The role table, as the decisions here see it."""
    return await _store(session).load_roles()


async def authorize_staff_change(
    caller: Caller,
    *,
    event_id: str,
    user_id: str,
    role: str,
    session: AsyncSession,
    request: Request,
    revoke: bool = False,
) -> None:
    """The second decision a staff grant or revoke makes, on the change itself.

    The route has allowed ``deejaytools.staff.write`` on the event. This
    decides the particular change, through the same authorize-and-audit
    path: revoking ``event-manager`` needs the scope through a role (an
    admin's), not through a grant on the event, so an event manager can add
    another but none can put one out. The audit record's resource names the
    change: ``event:<event_id>/staff/<user_id>/<role>``. A deny is 403
    FORBIDDEN, as for any missing scope. Call it before any write.
    """
    store = _store(session)
    roles = await store.load_roles()
    if role == EVENT_MANAGER and revoke:
        decision = decide(caller.principal, STAFF_WRITE_SCOPE, roles)
    else:
        decision = decide(
            caller.principal,
            STAFF_WRITE_SCOPE,
            roles,
            resource=event_resource(event_id),
            explicit_grants=await store.load_explicit_grants(caller.principal.id),
        )
    await SqlAlchemyAuditSink(session).emit_audit(
        new_audit_event(
            enforcement_point=ENFORCEMENT_POINT,
            scope=STAFF_WRITE_SCOPE,
            allowed=decision.allowed,
            reason=decision.reason,
            principal=caller.principal,
            subject=caller.subject,
            resource=f"{event_resource(event_id)}/staff/{user_id}/{role}",
            request_id=request.headers.get("X-Request-Id"),
        )
    )
    if not decision.allowed:
        raise forbidden()
