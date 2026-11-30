"""The webhook route: ``GET|POST /api/webhooks/{provider}``, mounted like the gate-notification callback.

Opt-in. ``install_from_env(app)`` mounts nothing unless ``AGENTIC_OS_WEBHOOKS=1``. The route is public by signature (no
bearer): it can only append an *observation* to the inbox; it never executes anything, and what a worker later does with
the event goes through the governed capabilities.

Configuration (environment; secrets are never logged and never returned):

* ``AGENTIC_OS_WEBHOOK_DB``                       durable inbox file (default ``<state dir>/webhooks.db``)
* ``AGENTIC_OS_WEBHOOK_SECRET_<PROVIDER>``        the provider's signing secret / app secret / secret token
* ``AGENTIC_OS_WEBHOOK_VERIFY_TOKEN_<PROVIDER>``  Meta only: the ``hub.verify_token`` of the subscription handshake

A provider with no secret answers 503 and stores nothing. Answers: 200 only after the event is committed (accepted or an
already-seen duplicate); 401 bad signature; 413 body too large (checked from ``Content-Length`` and while streaming, before
any MAC work); 400 malformed identity; 404 unknown provider; 500 if the commit failed, so the provider retries.
"""
# No `from __future__ import annotations` here: FastAPI resolves the handlers' annotations (Request) from the enclosing scope.
import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional

from .durable_inbox import DurableEventInbox, Rejected
from .webhook_verifiers import canonical_provider, meta_handshake, provider_spec

ENV_ENABLE = "AGENTIC_OS_WEBHOOKS"
ENV_DB = "AGENTIC_OS_WEBHOOK_DB"
ENV_SECRET = "AGENTIC_OS_WEBHOOK_SECRET_"
ENV_VERIFY = "AGENTIC_OS_WEBHOOK_VERIFY_TOKEN_"
ENV_STATE_DIR = "AGENTIC_OS_STATE_DIR"
#: The write routes this module mounts that carry no bearer sign-in ON PURPOSE (the provider cannot hold one; the signature is the
#: credential). ``tests/test_entrypoint_inventory.py`` holds this set equal to the reviewed open-by-design routes.
OPEN_ROUTES = frozenset({("POST", "/api/webhooks/{provider}")})


@dataclass(frozen=True)
class WebhookResponse:
    status: int
    body: Any = None
    content_type: str = "application/json"


def default_db_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    base = env.get(ENV_STATE_DIR) or os.path.join(os.path.expanduser("~"), ".agentic-os")
    return os.path.join(base, "webhooks.db")


def handle_webhook(inbox: DurableEventInbox, provider: str, method: str, query: Mapping[str, str],
                   headers: Mapping[str, str], body: bytes, *, verify_tokens: Optional[Mapping[str, str]] = None) -> WebhookResponse:
    """The whole route as a pure function of the request (the HTTP framework only moves bytes in and out)."""
    spec = provider_spec(provider)
    if spec is None:
        return WebhookResponse(404, {"error": "unknown provider"})
    if method.upper() == "GET":
        if not spec.handshake:
            return WebhookResponse(405, {"error": "method not allowed"})
        tokens = verify_tokens or {}
        token = str(tokens.get(provider.lower()) or tokens.get(canonical_provider(provider)) or "")
        challenge = meta_handshake(query, token)
        if challenge is None:
            return WebhookResponse(403, {"error": "verification failed"})
        return WebhookResponse(200, challenge, "text/plain")
    if method.upper() != "POST":
        return WebhookResponse(405, {"error": "method not allowed"})
    if spec.validation is not None and "validationToken" in query:        # Microsoft Graph: the subscription is validated before any delivery, by echoing the token
        if not inbox.secret_for(provider):
            return WebhookResponse(503, {"error": "not configured"})
        echo = spec.validation(query)
        if echo is None:
            return WebhookResponse(400, {"error": "bad validation token"})
        return WebhookResponse(200, echo, "text/plain")
    try:
        res = inbox.accept(provider, body, headers, spec=spec)
    except Rejected as e:
        return WebhookResponse(e.status, {"error": _public_reason(e.status)})
    except (sqlite3.Error, OSError):
        return WebhookResponse(500, {"error": "not recorded; retry"})        # no 2xx without a durable commit
    return WebhookResponse(200, {"status": res.status})


def _public_reason(status: int) -> str:
    return {401: "invalid signature", 413: "body too large", 400: "malformed event", 503: "not configured", 404: "unknown provider"}.get(status, "rejected")


def secrets_from_env(env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = os.environ if env is None else env
    return {k[len(ENV_SECRET):].lower(): v for k, v in env.items() if k.startswith(ENV_SECRET) and v}


def verify_tokens_from_env(env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = os.environ if env is None else env
    return {k[len(ENV_VERIFY):].lower(): v for k, v in env.items() if k.startswith(ENV_VERIFY) and v}


_CURRENT: Optional[DurableEventInbox] = None


def current() -> Optional[DurableEventInbox]:
    return _CURRENT


def mount(app: Any, inbox: DurableEventInbox, *, verify_tokens: Optional[Mapping[str, str]] = None) -> None:
    """Add the route to a FastAPI app."""
    from fastapi import HTTPException, Request
    from fastapi.responses import JSONResponse, PlainTextResponse

    async def _read(request: Request, limit: int) -> bytes:
        try:
            declared = int(request.headers.get("content-length", "0") or 0)
        except ValueError:
            raise HTTPException(400, "bad content-length") from None
        if declared > limit:
            raise HTTPException(413, "body too large")
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > limit:
                raise HTTPException(413, "body too large")
        return bytes(raw)

    def _send(r: WebhookResponse):
        if r.content_type == "text/plain":
            return PlainTextResponse(str(r.body), status_code=r.status, headers={"X-Content-Type-Options": "nosniff"})
        return JSONResponse(r.body, status_code=r.status)

    @app.get("/api/webhooks/{provider}")
    async def _webhook_get(provider: str, request: Request):
        return _send(handle_webhook(inbox, provider, "GET", dict(request.query_params), dict(request.headers), b"", verify_tokens=verify_tokens))

    @app.post("/api/webhooks/{provider}")
    async def _webhook_post(provider: str, request: Request):
        spec = provider_spec(provider)
        if spec is None:
            return _send(WebhookResponse(404, {"error": "unknown provider"}))
        body = await _read(request, spec.max_body)
        return _send(handle_webhook(inbox, provider, "POST", dict(request.query_params), dict(request.headers), body, verify_tokens=verify_tokens))


def install_from_env(app: Any, env: Optional[Mapping[str, str]] = None,
                     clock: Optional[Callable[[], float]] = None) -> Optional[DurableEventInbox]:
    """Opt-in wiring: returns ``None`` and mounts nothing unless ``AGENTIC_OS_WEBHOOKS=1``. Refuses a non-durable store."""
    global _CURRENT
    env = os.environ if env is None else env
    if env.get(ENV_ENABLE) != "1":
        return None
    path = env.get(ENV_DB) or default_db_path(env)
    kw: Dict[str, Any] = {"clock": clock} if clock else {}
    try:
        inbox = DurableEventInbox(path, secrets=secrets_from_env(env), **kw)
    except (sqlite3.Error, OSError, ValueError):
        return None                                 # fail closed: the route is simply absent
    mount(app, inbox, verify_tokens=verify_tokens_from_env(env))
    _CURRENT = inbox
    return inbox
