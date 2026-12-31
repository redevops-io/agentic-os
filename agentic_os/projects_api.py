"""Projects API — the thin read/action HTTP surface the Projects UI (redevops-projects)
renders.

It serves **UI-facing projections** (overview · missions · workflows · attention ·
discovery · apps · activity) at the exact paths the front-end's ``HttpDataClient`` calls,
plus a ``POST /api/sidekick`` for the conversational surface. Each projection carries
provenance (``source_runtime`` + ``source_refs``) so advanced views can drill down without
the UI knowing Runtime internals — Runtime storage can evolve without a frontend rewrite.

Projections come from a pluggable :class:`ProjectionProvider`. A :class:`SampleProjectionProvider`
ships so the API (and the UI against it) runs end-to-end today; bind real Runtime stores by
implementing the same protocol. The **apps** projection prefers the live connector setup
guides (``redevops_connectors.SETUP_GUIDES`` + ``verify_setup``) when the ``[connectors]``
plugin is installed, and falls back to the sample otherwise — so "what apps can this Project
use, and are they connected?" reflects the real Integration Plane when it's present.
"""
from __future__ import annotations

import re

import html as _html

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Set, Tuple

try:
    from fastapi import FastAPI, Header, HTTPException, Request
    from fastapi.middleware.cors import CORSMiddleware
    from pydantic import BaseModel, Field
except ImportError as e:  # pragma: no cover
    raise ImportError("the Projects API needs fastapi (a base dependency)") from e


def _prov(runtime: str, *refs: str) -> Dict[str, Any]:
    return {"source_runtime": runtime, "source_refs": list(refs)}


# ── outcome input limits / tenant normalisation (shared by the demo and authoritative lanes) ────
MAX_REWARD_ABS = 1e6
MAX_DELAY_SECONDS = 10 * 365 * 24 * 3600.0       # 10 years
MAX_REWARD_DIMS = 16
MAX_DIM_KEY_LEN = 64
MAX_BODY_BYTES = 16 * 1024


def norm_tenant(t: Optional[str]) -> Optional[str]:
    """None, '' and whitespace are all 'untenanted' (None) so they can never collide with a real tenant."""
    t = (t or "").strip()
    return t or None


def validate_outcome_numbers(*, observed_reward, reward_dimensions, delay, attribution_confidence) -> None:
    """Raise OutcomeRejected(422) for non-finite / out-of-bound numbers or an oversized reward_dimensions."""
    import math

    def _ok(x, lo, hi):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and lo <= x <= hi
    if observed_reward is not None and not _ok(observed_reward, -MAX_REWARD_ABS, MAX_REWARD_ABS):
        raise OutcomeRejected(422, f"observed_reward must be finite and within +/-{MAX_REWARD_ABS:g}")
    dims = reward_dimensions or {}
    if len(dims) > MAX_REWARD_DIMS:
        raise OutcomeRejected(422, f"reward_dimensions is limited to {MAX_REWARD_DIMS} keys")
    for k, v in dims.items():
        if not isinstance(k, str) or not k or len(k) > MAX_DIM_KEY_LEN:
            raise OutcomeRejected(422, f"reward_dimensions keys must be 1..{MAX_DIM_KEY_LEN} chars")
        if not _ok(v, -MAX_REWARD_ABS, MAX_REWARD_ABS):
            raise OutcomeRejected(422, f"reward_dimensions[{k!r}] must be finite and within +/-{MAX_REWARD_ABS:g}")
    if not _ok(delay, 0.0, MAX_DELAY_SECONDS):
        raise OutcomeRejected(422, "delay must be finite, >= 0 and <= 10 years (seconds)")
    if attribution_confidence is not None and not _ok(attribution_confidence, 0.0, 1.0):
        raise OutcomeRejected(422, "attribution_confidence must be finite and within [0, 1]")



#: Serialises the first use of a provider's per-tenant ledger and of its capture store (requests are served from a thread pool).
_FIRST_USE = __import__("threading").RLock()

class BodyLimitMiddleware:
    """Pure-ASGI request-body cap for the outcome / promotion routes. Counts bytes as they stream in and
    aborts with 413 at ``limit`` (Content-Length is only a fast path), so a chunked body without a length
    is never buffered beyond ~limit."""

    def __init__(self, app, limit: int = 16 * 1024) -> None:
        self.app, self.limit = app, limit

    @staticmethod
    def _guarded(path: str) -> bool:
        return path == "/api/outcomes" or path.endswith("/policy/promotion-cycle")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or not self._guarded(scope.get("path", "")):
            return await self.app(scope, receive, send)
        started = False
        rejected = False

        async def _send(msg):
            nonlocal started
            if rejected:
                return                      # the 413 is already out; drop whatever the app tries next
            started = started or msg["type"] == "http.response.start"
            await send(msg)

        async def _reject():
            nonlocal rejected
            if started or rejected:
                return
            rejected = True
            body = b'{"detail":"request body too large"}'
            await send({"type": "http.response.start", "status": 413,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})

        cl = dict(scope.get("headers") or []).get(b"content-length", b"")
        if cl.isdigit() and int(cl) > self.limit:
            return await _reject()
        total = 0

        async def _receive():
            nonlocal total
            msg = await receive()
            if msg["type"] == "http.request":
                total += len(msg.get("body", b""))
                if total > self.limit:
                    await _reject()         # answer 413 now, then tell the app the client is gone
                    return {"type": "http.disconnect"}
            return msg
        try:
            await self.app(scope, _receive, _send)
        except _BodyTooLarge:
            await _reject()


def demo_client_key(request) -> str:
    """The identity demo caps are keyed on. Default: the socket peer. ``OUTCOMES_TRUSTED_PROXY_HEADER``
    (``cf-connecting-ip`` | ``x-forwarded-for``, default OFF) is honoured ONLY when the peer is listed in
    ``OUTCOMES_TRUSTED_PROXY_IPS`` (comma-separated), so a direct caller cannot spoof it. For
    ``x-forwarded-for`` the LAST entry (appended by the trusted proxy) is used."""
    import os as _o
    peer = request.client.host if request.client else "anon"
    hdr = _o.environ.get("OUTCOMES_TRUSTED_PROXY_HEADER", "").strip().lower()
    trusted = {x.strip() for x in _o.environ.get("OUTCOMES_TRUSTED_PROXY_IPS", "").split(",") if x.strip()}
    if hdr in ("cf-connecting-ip", "x-forwarded-for") and peer in trusted:
        v = request.headers.get(hdr, "")
        v = v.split(",")[-1].strip() if hdr == "x-forwarded-for" else v.strip()
        if v:
            return v[:64]
    return peer


# ── enabled-app selection (a deployment offers only a subset of apps) ────────────
def enabled_selection() -> Optional[Set[str]]:
    """The set of enabled provider ids from ``$PROJECTS_APPS`` (comma-separated, e.g.
    ``google,slack,stripe``). Empty or unset → ``None``, meaning *no filter* — every app is
    offered, so the default behaviour is unchanged. Whitespace around ids is trimmed."""
    import os
    raw = os.environ.get("PROJECTS_APPS", "")
    ids = {p.strip() for p in raw.split(",") if p.strip()}
    return ids or None


def enabled_apps(apps: List[dict], selection: Optional[Set[str]]) -> List[dict]:
    """Filter an apps projection down to the enabled ``selection`` (matched on each app's
    ``provider`` id). A falsy selection (``None``/empty) means no filter and returns the apps
    unchanged. Ids in ``selection`` that match no app are ignored — the filter never invents
    apps, it only removes the ones a deployment hasn't enabled."""
    if not selection:
        return list(apps)
    return [a for a in apps if a.get("provider") in selection]


# ── hosted OAuth (click-only Connect for the served deployment) ──────────────────
_HOSTED: Any = None
_HOSTED_TRIED = False
_HOSTED_BROKEN = False      # OAuth client credentials are present but the hosted flow could not be built

# ── Sidekick's grounded LLM fallback (out-of-KB questions; None when no model configured) ──
_SIDEKICK: Any = None
_SIDEKICK_TRIED = False


def _get_sidekick_assistant() -> Any:
    """The deployment's grounded Sidekick fallback, built once from env. Its model is None (a
    no-op fallback) unless SIDEKICK_MODEL_BASE_URL points at an OpenAI-compatible endpoint."""
    global _SIDEKICK, _SIDEKICK_TRIED
    if _SIDEKICK_TRIED:
        return _SIDEKICK
    _SIDEKICK_TRIED = True
    try:
        from .sidekick_assistant import make_grounded_sidekick
        _SIDEKICK = make_grounded_sidekick()
    except Exception:
        _SIDEKICK = None
    return _SIDEKICK


def _get_hosted() -> Any:
    """The deployment's :class:`HostedConnect`, built once from env. Returns None when the
    connector plugin isn't installed or no OAuth app's client creds are set (Connect then falls
    back to the simulated path)."""
    global _HOSTED, _HOSTED_TRIED, _HOSTED_BROKEN
    if _HOSTED_TRIED:
        return _HOSTED
    _HOSTED_TRIED = True
    import os
    base = os.environ.get("PROJECTS_BASE_URL", "http://127.0.0.1:8787")
    try:
        from .integrations.hosted_oauth import HostedConnect, oauth_apps_from_env
        if oauth_apps_from_env(base):           # any provider's client creds present?
            _HOSTED = HostedConnect.from_env(base)
    except Exception:
        _HOSTED = None
        try:
            _HOSTED_BROKEN = bool(oauth_apps_from_env(base))
        except Exception:
            _HOSTED_BROKEN = False
    return _HOSTED


def _callback_page(body: str) -> str:
    return ("<!doctype html><meta charset=utf-8><title>ReDevOps Connect</title>"
            "<body style='font:16px system-ui;margin:4rem;text-align:center'>" + body + "</body>")


# ── the projection contract ─────────────────────────────────────────────────────
class ProjectionProvider(Protocol):
    def projects(self) -> List[dict]: ...
    def overview(self, project_id: str) -> dict: ...
    def missions(self, project_id: str) -> List[dict]: ...
    def mission_detail(self, project_id: str, mission_id: str) -> dict: ...
    def workflows(self, project_id: str) -> List[dict]: ...
    def attention(self, project_id: str) -> List[dict]: ...
    def priorities(self, project_id: str) -> dict: ...
    def discovery(self, project_id: str) -> List[dict]: ...
    def apps(self, project_id: str) -> List[dict]: ...
    def connect_app(self, provider: str) -> dict: ...
    def sources(self, project_id: str) -> List[dict]: ...
    def runtime(self, project_id: str) -> dict: ...
    def templates(self, project_id: str) -> List[dict]: ...
    def activity(self, project_id: str) -> List[dict]: ...


# ── live producer sources + provider selection ─────────────────────────────────────
#: (app name, producer name) -> a zero-arg callable returning this producer's LIVE decision output: a list
#: of InterventionCandidates, or a DecisionOpportunity (the loop then selects among its actions). An app
#: registers its manifest producers' live-state sources here at boot, beside
#: ``agentic_os.app_kit.boot.register_app_manifest``.
LIVE_PRODUCER_SOURCES: Dict[Tuple[str, str], Callable[[], Any]] = {}


def register_live_producer_source(app: str, producer: str, source: Callable[[], Any]) -> None:
    LIVE_PRODUCER_SOURCES[(app, producer)] = source


def unregister_live_producer_source(app: str, producer: str) -> None:
    LIVE_PRODUCER_SOURCES.pop((app, producer), None)


def registered_live_sources(registry: Any = None) -> List[Tuple[str, str, Callable[[], Any]]]:
    """Live-state sources for producers DECLARED in apps registered with the app_kit boot registry. A
    producer in a manifest with no registered source contributes nothing (it has no live state)."""
    if registry is None:
        from agentic_os.app_kit.boot import default_registry
        registry = default_registry()
    out = []
    for reg_app in registry:
        for prod in reg_app.manifest.producers:
            fn = LIVE_PRODUCER_SOURCES.get((reg_app.manifest.name, prod.name))
            if fn is not None:
                out.append((reg_app.manifest.name, prod.name, fn))
    return out


@dataclass
class SampleProjectionProvider:
    """Deterministic projections matching the UI's shapes — the API runs end-to-end with no
    Runtime wiring. Replace method-by-method with real projections; each already carries the
    provenance the UI drill-down expects."""

    project_id: str = "customer-ops"
    project_name: str = "Customer Operations"
    #: This provider's own projections are demo fixtures; anything built on them says so (the dashboards label them "sample").
    serves_fixtures = True
    #: Today's sandbox cases + simulated sends exist ONLY on the pure sample provider. A provider backed by real
    #: producers (RegisteredProducersProvider) sets this False: its Today is the read-only feed of real signals.
    today_sample_cases: bool = True
    #: providers currently connected — mutated by connect_app so apps() and template
    #: readiness reflect real connection state (seeded from the sample's connected apps).
    connected: Set[str] = field(
        default_factory=lambda: {a["provider"] for a in _sample_apps() if a["state"] != "NOT_CONNECTED"} | {"polar", "apollo"})
    #: recorded OutcomeEvents feeding the learning loop. A deployment persists these; the sample keeps
    #: them in memory so the demo can show cross-app action selection ADAPT as real outcomes arrive.
    outcome_events: List[Any] = field(default_factory=list)
    #: optional durable backing for the outcome log ($OUTCOME_STORE_PATH). When set, recorded outcomes
    #: are appended to a JSONL file and reloaded on start — so learned selection survives a restart.
    persist_path: Optional[str] = None
    #: the PolicyRegistry the request path consults for the PROMOTED policy. Selection never refits a
    #: model from the raw outcome log: the only way the active policy changes is
    #: :meth:`run_promotion_cycle` (``apply=True`` AND a passed gate). Default: persistent when
    #: ``policy_store_path`` / ``$POLICY_STORE_PATH`` / ``$AOS_DATA_DIR`` configure a store, else in-memory.
    policy_registry: Any = None
    policy_store_path: Optional[str] = None
    #: InterventionStore holding the executed-intervention receipts an AUTHORITATIVE outcome must link to.
    #: None => no receipts resolvable => every authoritative write is rejected (fail closed).
    intervention_store: Any = None
    #: serialises dedupe-check + append of the in-memory working copy and the durable file
    _outcome_lock: Any = field(default_factory=__import__("threading").Lock, repr=False, compare=False)
    #: sources a user confirmed in this process, by project id. IN MEMORY ONLY: nothing is written anywhere and a restart
    #: forgets them (persistence beyond the process is an owner decision, limitation L-1 of the macOS report: the desktop app persists no data). Listed with a "(this session only)" marker.
    session_sources: Dict[str, List[dict]] = field(default_factory=dict)
    #: Set by ``create_app`` behind the desktop gate: ``view(project_id)`` returns the registrations of the REQUEST'S OWN session, judged at the
    #: moment of the call (agentic_os/desktop_sources.py). The sources a desktop session registers live there, never in ``session_sources``.
    session_source_view: Optional[Callable[[str], List[dict]]] = field(default=None, repr=False, compare=False)
    # The installed desktop app's own models and connections (agentic_os/installation_config.py), set behind the desktop gate only: what
    # Summary and "Your stack" report (audit TF-1). None elsewhere.
    model_view: Optional[Callable[[], List[dict]]] = field(default=None, repr=False, compare=False)
    connections_view: Optional[Callable[[], List[dict]]] = field(default=None, repr=False, compare=False)
    #: Set by ``create_app`` behind the desktop gate: the ONE reader of what waits in Approvals (agentic_os/projects/pending.py), as seen by the
    #: caller of THIS request. The live provider's 'what needs me?', Today and Attention read it, as the Approvals screen does, so they agree.
    pending_decisions: Optional[Callable[[], Any]] = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.policy_registry is None:
            from agentic_os.policy_promotion import PolicyRegistry, open_policy_store
            self.policy_registry = PolicyRegistry(store=open_policy_store(self.policy_store_path))
        # rehydrate the in-memory working copy from durable storage, so learning resumes where it left off
        if self.persist_path:
            from agentic_os.outcome_store import FileOutcomeStore
            self.outcome_events = list(FileOutcomeStore(self.persist_path).load())

    def projects(self) -> List[dict]:
        # ``sample`` tells the UI whether this deployment serves demo fixtures, so it shows its illustrative content only there. Only a
        # demo may show a health it did not check; anything else says that no check ran.
        shown = {"health": "ok"} if self.serves_fixtures else {"health": "unknown", "health_detail": "no health check has run on this deployment",
                                                              "health_check": {"state": "unchecked", "result": None, "detail": "no health check has run on this deployment"}}
        return [{"id": self.project_id, "name": self.project_name, **shown, "sample": bool(self.serves_fixtures)}]

    def missions(self, _pid: str) -> List[dict]:
        m = [
            ("4821", "Refund Sarah Chen", "Customer Refunds", "needs", "4/7", "mission:4821",
             ["HubSpot customer record", "Support Postgres", "WhatsApp conversation", "Refund policy PDF"]),
            ("triage", "Daily support triage", "Support Triage", "running", "84%", "mission:triage", []),
            ("vti", "Review VTI exposure", "Portfolio Review", "completed", "Verified", "mission:vti", []),
            ("rel24", "Deploy release 2.4", "Release Workflow", "failed", "Verify step", "mission:rel24", []),
            ("prospect", "Weekly prospecting", "Prospecting", "scheduled", "—", "mission:prospect", []),
            ("outreach", "Outreach — Tasha at Nutrients.tech", "Cold Outreach", "needs", "5/8", "mission:outreach",
             ["Generated copy", "Generated hero asset"]),
        ]
        return [{"id": i, "title": t, "workflow": w, "state": s, "progress": p,
                 "context_used": ctx, **_prov("mission", r)}
                for i, t, w, s, p, r, ctx in m]

    def mission_detail(self, project_id: str, mission_id: str) -> dict:
        summary = next((m for m in self.missions(project_id) if m["id"] == mission_id), None)
        if summary is None:
            return {}
        return {"summary": summary, **_mission_evidence(mission_id)}

    def workflows(self, _pid: str) -> List[dict]:
        return [
            {"id": "refund", "name": "Customer Refund Handling",
             "steps": ["Find customer", "Find charge", "Request approval", "Refund", "Verify", "Reply"],
             "cadence": "Event-driven", "state": "active",
             "runsNote": "12 runs · 11 completed · 1 needs attention", **_prov("mission", "workflow:refund")},
            {"id": "triage", "name": "Daily Support Triage",
             "steps": ["Ingest", "Classify", "CRM", "Route", "Escalate"], "cadence": "Weekdays 08:00",
             "state": "scheduled", "runsNote": "runs daily", **_prov("mission", "workflow:triage")},
            {"id": "prospect", "name": "Weekly Prospecting",
             "steps": ["Discover", "Enrich", "Sequence", "Approve", "Activate"], "cadence": "Weekly",
             "state": "paused", "runsNote": "approval before activation", **_prov("mission", "workflow:prospect")},
        ]

    def attention(self, _pid: str) -> List[dict]:
        return [
            {"id": "a1", "kind": "approval", "title": "Approve refund · $129",
             "reason": "Sarah Chen · duplicate charge", "consequence": "Executes a Stripe refund (tier 4)",
             "available_actions": ["Review", "Approve", "Reject"], "priority": 90, **_prov("governance", "mission:4821")},
            {"id": "a2", "kind": "reconnect", "title": "Reconnect WhatsApp", "reason": "Token expires soon",
             "consequence": "Customer channel stops receiving", "available_actions": ["Connect"], "priority": 70,
             **_prov("connector", "app:whatsapp_business")},
            {"id": "a3", "kind": "discovery_review", "title": "Refund policy changed",
             "reason": "Stripe documentation", "consequence": "May affect the Customer Refund workflow",
             "available_actions": ["Review"], "priority": 60, **_prov("discovery", "finding:918")},
        ]

    def deployment_inspection(self, _pid: str) -> dict:
        """Phase 9 Deployment Inspection card. Offline sample snapshot by default; ``$PROJECTS_INSPECTION_TARGET``
        (an operator opt-in, never request-supplied) switches to a live read-only inspection of that deployment."""
        import os
        from agentic_os.agent_gateway.external.sample_projections import deployment_inspection_view
        return deployment_inspection_view(os.environ.get("PROJECTS_INSPECTION_TARGET", "").strip())

    # ── Today: the outcome-first feed (agentic_os.today). Per-session sandboxed sample ledger; a real
    # provider supplies its own implementation of these methods against the governed runtime.
    #: The tenant of a caller who is not a tenant credential (the operator, the desktop owner, the anonymous sandbox).
    deployment_tenant: str = "demo"

    def _caller(self) -> "tuple[Optional[str], str]":
        """(actor, tenant) of the request being served, from the credential the SERVER validated; ``(None, deployment tenant)``
        for an anonymous caller. A tenant credential (``requester:<t>`` / ``approver:<t>``) acts in its own tenant and nowhere else."""
        from agentic_os.products.principal import current_principal
        hub = getattr(self, "products_hub", None)
        p = current_principal(hub.registry.single_owner if hub is not None else "")
        if p and ":" in p and p.split(":", 1)[0] in ("requester", "approver"):
            return p, p.split(":", 1)[1]
        return p, self.deployment_tenant

    def _capture_store(self):
        """The durable intake's file: ``$AGENTIC_OS_CAPTURE_DB``. Unset = no durable intake (the sample sandbox stays in memory)."""
        import os
        if getattr(self, "_cstore", None) is None:
            path = os.environ.get("AGENTIC_OS_CAPTURE_DB", "").strip()
            if not path:
                return None
            from agentic_os.capture import CaptureStore
            with _FIRST_USE:                              # one store per provider, whichever request gets here first
                if getattr(self, "_cstore", None) is None:
                    self._cstore = CaptureStore(path)
        return self._cstore

    def notes_kept(self) -> Optional[int]:
        """How many notes the durable intake holds (Settings, Retention); None when this deployment keeps none."""
        store = self._capture_store()
        return None if store is None else store.count()

    def clear_notes(self) -> int:
        """Settings, Retention, the person's own choice: every saved note and reminder is deleted, and Today is made again without them
        (the ledgers built from the file are dropped). Returns how many notes were deleted."""
        store = self._capture_store()
        if store is None:
            return 0
        with _FIRST_USE:
            n = store.clear_all()
            self._tenant_today = {}
        return n

    def _today(self, pid: str, session: str):
        from agentic_os.today import Today, TodaySessions
        actor, tenant = self._caller()
        if actor and not self.today_sample_cases:
            # An authenticated caller on a real deployment: ONE ledger per tenant and project (not a per-browser sandbox), kept for
            # the life of the process, with a durable intake when a capture store is configured.
            state = self.capture_state()
            if state["state"] == "unavailable":
                # The saved notes cannot be read (or are gone): Today is still answered (the feed says so in ``captures``, and never gives an
                # all-clear) from a ledger that is NOT kept, so that the same Today, with its notes, is made the moment the file can be used again.
                gone = Today(tenant=tenant, project=pid, sample_cases=False)
                gone.store_state = state
                return gone
            store = self._capture_store()
            with _FIRST_USE:                              # ONE ledger per tenant and project, also when two requests arrive together
                if getattr(self, "_tenant_today", None) is None:
                    self._tenant_today = {}
                t = self._tenant_today.get((tenant, pid))
                if t is None:
                    t = Today(tenant=tenant, project=pid, sample_cases=False)
                    t.capture_store = store
                    self._tenant_today[(tenant, pid)] = t
            t.store_state = state
            return t
        if getattr(self, "_today_sessions", None) is None:
            self._today_sessions = TodaySessions()
        # the sandbox is keyed by tenant as well, so two tenants on one address never share a ledger
        return self._today_sessions.get(f"{tenant}|{session or 'anon'}", tenant=tenant, project=pid,
                                        sample_cases=self.today_sample_cases)

    def today(self, pid: str, session: str = "") -> dict:
        feed = self._today(pid, session).feed(self.priorities(pid), self.attention(pid))
        # What Today can do here, so the UI offers only that. Without a governed case source Today is read-only: capture and the item detail
        # both answer 501, and a UI that was not told would show a dead Quick Capture box and request both on every load.
        state = feed.setdefault("captures", self.capture_state())
        feed["supports"] = {"capture": state["state"] == "ok", "detail": bool(self.today_sample_cases)}
        return feed

    def today_item(self, pid: str, item_id: str, session: str = "", targets=None, identity_id=None) -> dict:
        """One item of the Today feed, in detail. Every item the feed lists has a detail here: a governed case in full (sample Today), and any
        other item (a priority, an attention row, an approval waiting for the person) as the read-only record it is, with, for an approval, the
        authoritative card from the pending reader. Anything else, including an approval that was decided or is not this caller's, is the same 404."""
        from agentic_os.today import TodayError
        missing = TodayError(404, "not_found", "no such work item")
        if pid not in {str(p.get("id")) for p in self.projects()}:
            raise missing                                         # a project this deployment does not have has no items
        if item_id.startswith("approval:"):
            card = self._approval_card(item_id)
            if card is None:
                raise missing
            hit = next((i for i in self.today(pid, session)["items"] if item_id in (i.get("source_refs") or [])), None)
            return self._approval_detail(hit or {"id": item_id, "user_title": f"{card.application}: {card.title}", "state": "needs_action", "kind": "signal",
                                                 "reason": card.state_words, "source_refs": [item_id], "source_app": "Approvals"}, card)
        t = self._today(pid, session)
        try:
            return t.item(item_id, targets=targets, identity_id=identity_id)
        except TodayError as e:
            if e.status not in (404, 501):                        # 501: this Today has no governed cases, so it is read-only: its items are still listed
                raise
        hit = next((i for i in self.today(pid, session)["items"] if i["id"] == item_id), None)
        if hit is None:
            raise missing
        ref = next((r for r in (hit.get("source_refs") or []) if isinstance(r, str) and r.startswith("approval:")), "")
        return self._approval_detail(hit, self._approval_card(ref) if ref else None, approval_item=bool(ref))

    def _approval_card(self, item_id: str):
        """The card an ``approval:`` item names, among those the caller of this request may see (the pending reader); None otherwise."""
        from agentic_os.projects.approval_center import find_by_item_id
        read = getattr(self, "pending", None)
        if read is None:
            return None
        pending = read()
        if pending.state == "ok":
            return find_by_item_id(pending.cards, item_id)
        if pending.state == "stale":
            return find_by_item_id(pending.last_known, item_id)
        return None

    @staticmethod
    def _approval_detail(hit: dict, card: Any, approval_item: bool = True) -> dict:
        detail = {**hit, "why": hit.get("reason", ""), "evidence": [], "action": None, "history": [], "receipt": None}
        if approval_item:
            from agentic_os.projects.desktop_api import _card
            detail["approval"] = _card(card) if card is not None else None
        return detail

    def _require_decider(self) -> None:
        """A requester whose tenant has an approver is identified and keeps its access, but does not decide."""
        from agentic_os.products.principal import SEPARATED, may_decide
        actor = self._caller()[0]
        if actor and not may_decide(actor):
            from agentic_os.today import TodayError
            raise TodayError(403, "separation_of_duties", SEPARATED)

    def today_approve(self, pid: str, item_id: str, session: str = "", **kw) -> dict:
        self._require_decider()
        actor = self._caller()[0]
        if actor and kw.get("approver", "user:operator") == "user:operator":
            kw["approver"] = actor                # the decision record names who the server authenticated, never the built-in label
        return self._today(pid, session).approve(item_id, **kw)

    def today_reconcile(self, pid: str, item_id: str, session: str = "", manual: Optional[str] = None,
                        by: str = "user:operator") -> dict:
        if manual is not None:
            self._require_decider()                              # a person's own statement closes the question: a decision
        actor = self._caller()[0]
        if actor and by == "user:operator":
            by = actor
        return self._today(pid, session).reconcile(item_id, manual=manual, by=by)

    def today_snooze(self, pid: str, item_id: str, session: str = "", seconds: float = 0) -> dict:
        return self._today(pid, session).snooze(item_id, seconds=seconds)

    def today_dismiss(self, pid: str, item_id: str, session: str = "") -> dict:
        return self._today(pid, session).dismiss(item_id, actor=self._caller()[0])

    def today_batch(self, pid: str, session: str = "", **kw) -> dict:
        return self._today(pid, session).batch(**kw)

    def today_undo(self, pid: str, session: str = "", token: str = "") -> dict:
        return self._today(pid, session).undo(token)

    def today_notifications(self, pid: str, session: str = "") -> dict:
        return self._today(pid, session).notifications(self.priorities(pid), self.attention(pid))

    def today_ack(self, pid: str, session: str = "", keys=None) -> dict:
        return self._today(pid, session).ack_notifications(keys or [])

    def today_prefs(self, pid: str, session: str = "", **kw) -> dict:
        return self._today(pid, session).set_notification_prefs(**kw)

    def today_simulate_outcome(self, pid: str, item_id: str, session: str = "") -> dict:
        return self._today(pid, session).observe_outcome(item_id)

    def capture_state(self) -> dict:
        """What the intake behind "Track in Today" is, as a state (the same words and fields as the pending reader's ``as_dict``):
        ``ok`` (it answers, and ``authoritative`` is true), ``unsupported`` (this deployment or caller has none), or ``unavailable`` (it is
        configured and cannot be read: saved notes and reminders are NOT shown, and nothing can be said about them)."""
        from agentic_os.capture import UNAVAILABLE_TEXT, CaptureStoreError
        if self.today_sample_cases:
            return {"state": "ok", "authoritative": True, "reason": "", "cannot_tell": ""}
        if not self._caller()[0]:
            return {"state": "unsupported", "authoritative": False, "reason": "capture is not enabled for this deployment",
                    "cannot_tell": "I cannot tell here (capture is not enabled for this deployment)"}
        try:
            if self._capture_store() is None:
                return {"state": "unsupported", "authoritative": False, "reason": "capture is not enabled for this deployment",
                        "cannot_tell": "I cannot tell here (capture is not enabled for this deployment)"}
            store = self._capture_store()
            if store is not None:
                store.check()                              # the file as it is on disk now, not as this process remembers it
            if store is not None and store.lost():
                return {"state": "unavailable", "authoritative": False, "cannot_tell": UNAVAILABLE_TEXT,
                        "reason": "notes were saved here before, and the file holds none now"}
        except CaptureStoreError as e:
            return {"state": "unavailable", "authoritative": False, "reason": e.reason, "cannot_tell": UNAVAILABLE_TEXT}
        return {"state": "ok", "authoritative": True, "reason": "", "cannot_tell": ""}

    def capture_supported(self) -> bool:
        """The sample sandbox always has an intake. A real deployment has one only for a caller the server authenticated AND with a
        durable store configured: an intake that cannot name its actor and tenant, or forgets on restart, is not offered."""
        return self.capture_state()["state"] == "ok"

    def _intake(self, pid: str, session: str):
        from agentic_os.capture import CaptureError, CaptureStoreError
        state = self.capture_state()
        if state["state"] == "unavailable":
            raise CaptureStoreError(state["reason"])
        if state["state"] != "ok":                            # fail closed: durable intake needs tenant+actor binding
            raise CaptureError(501, "unsupported", "capture is not enabled for this deployment")
        return self._today(pid, session).intake

    def capture(self, pid: str, session: str = "", **kw) -> dict:
        return self._intake(pid, session).capture(actor=self._caller()[0], **kw)

    def capture_list(self, pid: str, session: str = "", status=None) -> list:
        return self._intake(pid, session).list(status=status)

    def capture_resolve(self, pid: str, capture_id: str, session: str = "", case_id: str = "") -> dict:
        return self._intake(pid, session).resolve(capture_id, case_id, actor=self._caller()[0])

    def capture_archive(self, pid: str, capture_id: str, session: str = "") -> dict:
        return self._intake(pid, session).archive(capture_id, actor=self._caller()[0])

    def social_intelligence(self, _pid: str) -> dict:
        """Phase 9 Social Intelligence card over the offline replay corpus (no live social provider)."""
        from agentic_os.agent_gateway.external.sample_projections import social_intelligence_view
        return social_intelligence_view()

    def priorities(self, _pid: str) -> dict:
        """The Priority Engine's cross-app 'what needs me?' surface (plan §2), driven by the SHIPPED
        detectors over this sample's example scenario. Growth trend scoring, Support follow-up, the
        Projects Execution Risk Radar and the Research Information-Gain Planner all produce real
        candidates through their own kernels; the refund approval and KB cleanup are direct candidates.
        A live deployment swaps in a provider whose sources read real data — hence ``basis`` is honest
        about what fed this ('sample' here, not a real deployment's signals)."""
        import time
        from agentic_os.agent_gateway.contracts import RiskTier
        from agentic_os.priority_engine import (
            InterventionCandidate, OutcomeLog, PriorityPolicy, collect_priorities, from_research_plan,
            from_risk_report, from_support_thread, from_trend_report, select_action)
        from agentic_os.crm_nba import DealSignals, next_best_action
        from agentic_os.outreach_nba import ProspectSignals, outreach_opportunity
        from agentic_os.analytics_anomaly import MetricAnomaly, anomaly_opportunity
        from agentic_os.wealth_drift import PlanAssumption, drift_opportunity
        from agentic_os.execution_risk import IsotonicCalibrator as _RiskCal
        from agentic_os.execution_risk import Mode as RiskMode
        from agentic_os.execution_risk import ProjectSignals, raw_risk
        from agentic_os.execution_risk import assess as risk_assess
        from agentic_os.research_planner import Belief, Investigation, ResearchPolicy
        from agentic_os.research_planner import plan as research_plan
        from agentic_os.support_autonomy import FollowUpPolicy, ThreadState, qualify_lead
        from agentic_os.trend_intelligence import Mode, TrendCandidate, assess
        now = time.time()

        # the shared learning loop, GATED: selection reads the registry's PROMOTED policy (static prior until
        # a promotion cycle has passed the gate). It does NOT refit from the raw log per request.
        learn_fn = self._learn_fn()

        def crm_nba_source():
            # CRM Next-Best-Action as a producer: the loop selects WHICH action for this deal, learning
            # from recorded outcomes; the chosen (outbound) action then competes for attention.
            opp = next_best_action(DealSignals("Acme", stage="engaged", buying_signal=True, engagement=0.6))
            sel = select_action(opp, utility_fn=learn_fn)
            return [] if sel.action.risk_tier == RiskTier.READ else [sel.action]

        def outreach_source():
            opp = outreach_opportunity(ProspectSignals("Tasha@Nutrients.tech", fresh_trigger=True))
            sel = select_action(opp, utility_fn=learn_fn)
            return [] if sel.action.risk_tier == RiskTier.READ else [sel.action]

        def analytics_source():
            # a material adverse drop in a good metric (activation rate)
            opp = anomaly_opportunity(MetricAnomaly("activation_rate", observed=0.38, baseline_mean=0.52,
                                                    baseline_std=0.04, higher_is_better=True))
            sel = select_action(opp, utility_fn=learn_fn)
            return [] if sel.action.risk_tier == RiskTier.READ else [sel.action]

        def wealth_source():
            opp = drift_opportunity(PlanAssumption("Retirement 2045", "long-run inflation ~2%",
                                                   assumed_value=2.0, current_value=3.6, tolerance=0.8))
            sel = select_action(opp, utility_fn=learn_fn)
            return [] if sel.action.risk_tier == RiskTier.READ else [sel.action]

        def growth_source():
            rising = [1, 1.5, 2.3, 3.6, 5.6, 8.7, 13.5, 21.0]
            report = assess(TrendCandidate(
                entity="agentic RAG for support",
                series={s: list(rising) for s in ("reddit", "youtube", "search")},
                creator_outliers=(8.0, 6.0), question_growth=1.0, geo_count=4), mode=Mode.EXPLORATORY)
            c = from_trend_report(report)
            return [c] if c else []

        def support_source():
            lead = qualify_lead(message="what's your pricing for the team plan?", has_email=True,
                                has_company=True, message_count=3)
            thread = ThreadState(last_inbound_at=now - 4000, status="awaiting_customer")
            c = from_support_thread(thread, FollowUpPolicy(clock=lambda: now).assess(thread), lead,
                                    thread_ref="sample:acme-pricing")      # a stable identity, not an object address
            return [c] if c else []

        def risk_source():
            signals = ProjectSignals(
                "Production pilot", days_remaining=12, work_remaining=0.7,
                progress_series=(0.10, 0.14, 0.17, 0.19, 0.20, 0.205), dependency_lags=(0.9,),
                blocked_dependencies=2, open_critical_decisions=1, oldest_decision_age_days=12)
            # raw risk is compressed; the radar runs with a calibrator (as in the backtest) — seed a
            # small one so this strong risk surfaces the way it would against real history.
            cal = _RiskCal().fit([0.05, 0.1, 0.2, raw_risk(signals), 0.5], [0, 0, 0, 1, 1])
            c = from_risk_report(risk_assess(signals, calibrator=cal, mode=RiskMode.BALANCED))
            return [c] if c else []

        def research_source():
            hyps = ("temporal graph helps", "no effect", "hurts recall")
            step = research_plan(
                Belief.uniform(hyps),
                [Investigation("temporal-benchmark", cost=1.0,
                               pos_likelihoods={"temporal graph helps": 0.9, "no effect": 0.3, "hurts recall": 0.1},
                               question="does temporal graph retrieval improve historical chat recall?"),
                 Investigation("false-negative-analysis", cost=1.5,
                               pos_likelihoods={"temporal graph helps": 0.7, "no effect": 0.5, "hurts recall": 0.4})],
                budget_remaining=5.0, policy=ResearchPolicy())
            c = from_research_plan(step, question="does temporal graph retrieval improve chat recall?")
            return [c] if c else []

        def direct_source():
            return [
                InterventionCandidate(
                    source_app="CRM", subject="Sarah Chen — duplicate charge",
                    proposed_action="Approve the $129 Stripe refund", expected_value=0.7,
                    confidence=0.95, urgency=0.8, risk_tier=RiskTier.CRITICAL, reversibility=0.2,
                    required_capabilities=("billing.refund.execute",), candidate_id="crm:refund:4821"),
                InterventionCandidate(
                    source_app="Knowledge", subject="Refund-policy article is stale",
                    proposed_action="Draft a corrected KB article for review", expected_value=0.4,
                    confidence=0.72, urgency=0.3, risk_tier=RiskTier.READ, candidate_id="kb:refund-policy"),
                InterventionCandidate(
                    source_app="CRM", subject="MaybeCorp — faint signal", proposed_action="Reach out",
                    expected_value=0.5, confidence=0.3, risk_tier=RiskTier.CONSEQUENTIAL,
                    candidate_id="crm:maybe"),
            ]

        summary = collect_priorities(
            [growth_source, support_source, risk_source, research_source, crm_nba_source,
             outreach_source, analytics_source, wealth_source, direct_source],
            PriorityPolicy(attention_budget=5), now=now)
        out = summary.as_dict()
        out["basis"] = "sample"    # honest: example detectors/data, not a live deployment's signals
        # the closed loop, honestly labelled: selection adapts to recorded outcomes (in simulation here)
        out["learning"] = self._learning_status(learn_fn)
        return out

    def _learn_fn(self):
        """The utility_fn of the registry's PROMOTED policy (None ⇒ static producer priors)."""
        reg = self.policy_registry
        reg.refresh()                       # see a promotion made by another process / a restart
        return reg.active.utility_fn()

    def _learning_status(self, learn_fn) -> dict:
        reg = self.policy_registry
        return {"outcomes_recorded": len(self.outcome_events), "selection_adjusted": learn_fn is not None,
                "policy_version": reg.active.version, "policy_kind": reg.active.kind}

    def run_promotion_cycle(self, *, apply: bool = False, gate=None, tenant_id: Optional[str] = None, **kwargs):
        """The ONLY path that changes the learned policy: collect → evaluate (held-out) → promote through
        the gate. ``apply=False`` is a dry run (returns the report, changes nothing). Wraps
        :func:`agentic_os.policy_promotion.run_promotion_cycle` over this provider's outcomes + registry."""
        from agentic_os.outcome_store import InMemoryOutcomeStore
        from agentic_os.policy_promotion import run_promotion_cycle
        store = InMemoryOutcomeStore()
        for ev in self.outcome_events:
            if getattr(ev, "simulated", False):       # defence in depth: synthetic data is never evidence
                continue
            if norm_tenant(ev.tenant_id) != norm_tenant(tenant_id):
                continue          # tenant isolation: ONLY this tenant's evidence (None => untenanted only)
            store.append(ev)
        return run_promotion_cycle(store, gate=gate, registry=self.policy_registry, apply=apply, **kwargs)

    def record_outcome_event(self, *, source_app: str, action_kind: str, candidate_id: str = "",
                             observed_reward: Optional[float] = None,
                             reward_dimensions: Optional[Dict[str, float]] = None,
                             attribution_confidence: float = 1.0, delay: float = 0.0,
                             tenant_id: Optional[str] = None, event_id: str = "",
                             selected_intervention_id: str = "", note: str = "") -> dict:
        """TRUSTED in-process write (app/connector code). NOT reachable anonymously: the HTTP surface goes
        through :meth:`record_authoritative_outcome` (token + receipt) or the demo sandbox.
        Record an observed outcome into the shared log — this is how a deployment closes the loop.
        ``delay`` is in SECONDS. The outcome feeds the NEXT promotion cycle (:meth:`run_promotion_cycle`); it
        does not change selection by itself (governance is untouched)."""
        from agentic_os.priority_engine import OutcomeEvent
        ev = OutcomeEvent(
            candidate_id=candidate_id, source_app=source_app, action_kind=action_kind,
            observed_reward=observed_reward, reward_dimensions=dict(reward_dimensions or {}),
            attribution_confidence=attribution_confidence, delay=delay, tenant_id=tenant_id,
            event_id=event_id, selected_intervention_id=selected_intervention_id, note=note)
        from agentic_os.outcome_store import dedupe_key
        k = dedupe_key(ev)
        with self._outcome_lock:                    # check-then-append is atomic
            prior = next((e for e in self.outcome_events if k and dedupe_key(e) == k), None)
            if prior is not None:
                if event_id and note and prior.note != note:
                    raise OutcomeRejected(409, "idempotency_key was already used with a different payload")
                return {"recorded": len(self.outcome_events), "durable": bool(self.persist_path),
                        "duplicate": True}
            self.outcome_events.append(ev)
            if self.persist_path:                   # durably append so it survives a restart
                from agentic_os.outcome_store import FileOutcomeStore
                FileOutcomeStore(self.persist_path).append(ev)
        return {"recorded": len(self.outcome_events), "durable": bool(self.persist_path), "duplicate": False}

    def record_authoritative_outcome(self, *, intervention_id: str, idempotency_key: str,
                                     attribution_confidence: Optional[float],
                                     observed_reward: Optional[float] = None,
                                     reward_dimensions: Optional[Dict[str, float]] = None,
                                     delay: float = 0.0, tenant_id: Optional[str] = None,
                                     execution_ref: str = "", mission_id: str = "",
                                     source_app: str = "", action_kind: str = "") -> dict:
        """Authenticated evidence write. The outcome must link to an EXECUTED InterventionRecord in
        :attr:`intervention_store`; producer identity (source_app/action_kind/candidate) is taken from that
        record, never from the caller. Raises :class:`OutcomeRejected` (4xx) and appends nothing otherwise."""
        if not intervention_id:
            raise OutcomeRejected(422, "intervention_id (decision_ref) is required")
        if not idempotency_key:
            raise OutcomeRejected(422, "idempotency_key is required")
        if attribution_confidence is None:
            raise OutcomeRejected(422, "attribution_confidence is required and must be within [0, 1]")
        validate_outcome_numbers(observed_reward=observed_reward, reward_dimensions=reward_dimensions,
                                 delay=delay, attribution_confidence=attribution_confidence)
        if observed_reward is None and not reward_dimensions:
            raise OutcomeRejected(422, "observed_reward or reward_dimensions is required")
        if len(idempotency_key) > 128 or len(intervention_id) > 256:
            raise OutcomeRejected(422, "idempotency_key/intervention_id too long")
        tenant_id = norm_tenant(tenant_id)
        rec = None
        if self.intervention_store is not None:
            rec = next((r for r in self.intervention_store.all() if r.intervention_id == intervention_id), None)
        if rec is None:
            raise OutcomeRejected(404, f"unknown intervention {intervention_id!r}")
        if rec.shadow or rec.executed_at is None or not rec.execution_ref:
            raise OutcomeRejected(409, f"intervention {intervention_id!r} was not executed (no receipt)")
        if execution_ref and execution_ref != rec.execution_ref:
            raise OutcomeRejected(409, "execution_ref does not match the intervention receipt")
        if mission_id and mission_id != rec.mission_id:
            raise OutcomeRejected(409, "mission_id does not match the intervention receipt")
        if (source_app and source_app != rec.source_app) or (
                action_kind and action_kind != (rec.action_kind or rec.selected_action)):
            raise OutcomeRejected(409, "source_app/action_kind do not match the intervention receipt")
        if norm_tenant(getattr(rec, "tenant_id", None)) != tenant_id:
            raise OutcomeRejected(409, "tenant does not match the intervention receipt")
        import hashlib
        import json as _json
        phash = hashlib.sha256(_json.dumps({
            "i": intervention_id, "r": observed_reward, "d": dict(reward_dimensions or {}),
            "c": attribution_confidence, "t": delay, "n": tenant_id, "e": rec.execution_ref, "m": rec.mission_id},
            sort_keys=True).encode()).hexdigest()
        return self.record_outcome_event(
            source_app=rec.source_app, action_kind=rec.action_kind or rec.selected_action,
            candidate_id=rec.candidate_id, observed_reward=observed_reward,
            reward_dimensions=reward_dimensions, attribution_confidence=attribution_confidence, delay=delay,
            tenant_id=tenant_id, event_id=f"idem:{idempotency_key}", selected_intervention_id=intervention_id,
            note=f"payload_sha256:{phash}")

    def discovery(self, _pid: str) -> List[dict]:
        return [
            {"id": "918", "title": "Stripe refund API behavior changed", "detail": "Source: Stripe documentation",
             "confidence": "High", "needsReview": True,
             "affects": {"workflows": ["Customer Refund Handling"], "missions": ["4821"], "scheduled": 4},
             **_prov("discovery", "finding:918")},
            {"id": "919", "title": "HubSpot property schema changed", "detail": "Affects CRM reconciliation",
             "confidence": "Medium", "needsReview": False,
             "affects": {"workflows": ["CRM reconciliation"], "missions": [], "scheduled": 0}, **_prov("discovery")},
            {"id": "920", "title": "Contradictory evidence detected", "detail": "Mission: Portfolio Review #221",
             "confidence": "", "needsReview": False,
             "affects": {"workflows": [], "missions": ["221"], "scheduled": 0}, **_prov("discovery")},
        ]

    def activity(self, _pid: str) -> List[dict]:
        rows = [
            ("e1", "18:42", "Mission #4821 requested approval in Slack", "governance"),
            ("e2", "18:40", "Stripe charge ch_3Q… matched · $129", "connector"),
            ("e3", "18:39", "Discovery linked customer evidence · Sarah Chen", "discovery"),
            ("e4", "18:38", "WhatsApp request received · \"I was charged twice\"", "mission"),
            ("e5", "18:30", "Slack connection verified", "connector"),
            ("e6", "18:24", "Workflow policy updated · Customer Refund Handling", "project"),
        ]
        return [{"id": i, "time": t, "text": x, **_prov(rt)} for i, t, x, rt in rows]

    def apps(self, _pid: str) -> List[dict]:
        apps = _sample_apps()
        for a in apps:  # reflect the live connection set
            if a["provider"] in self.connected:
                if a["state"] == "NOT_CONNECTED":
                    a.update(state="VERIFIED_READ", health="ok", verified="Verified just now (sample)")
            else:
                a.update(state="NOT_CONNECTED", health="mut")
        # A deployment can offer only a subset of apps via $PROJECTS_APPS; unset = all.
        return enabled_apps(apps, enabled_selection())

    def connect_app(self, provider: str) -> dict:
        """Mark a provider connected (a served-app deployment plugs a real HostedConnectSession
        here; the sample simulates the outcome so Connect → readiness updates end to end)."""
        self.connected.add(provider)
        return {"provider": provider, "state": "VERIFIED_READ", "connected": True,
                "detail": "connected (sample: simulated hosted OAuth)"}

    def sources(self, pid: str) -> List[dict]:
        view = self.session_source_view
        return _sample_sources() + [dict(s) for s in self.session_sources.get(pid, [])] + (view(pid) if view is not None else [])

    def remember_sources(self, pid: str, projections: List[dict]) -> None:
        """Keep confirmed sources for the life of this process (in memory; the same source id replaces its earlier entry)."""
        kept = self.session_sources.setdefault(pid, [])
        for p in projections:
            mark = dict(p, session_only=True)
            if not str(mark.get("name", "")).endswith(SESSION_ONLY):
                mark["name"] = f"{mark.get('name', '')}{SESSION_ONLY}"
            kept[:] = [k for k in kept if k.get("source_id") != mark.get("source_id")] + [mark]

    def forget_source(self, pid: str, source_id: str) -> bool:
        """Forget a session source (a user's removal, or the end of the session that registered it). The sample sources are not removable."""
        kept = self.session_sources.get(pid, [])
        left = [k for k in kept if k.get("source_id") != source_id]
        if len(left) == len(kept):
            return False
        self.session_sources[pid] = left
        return True

    def runtime(self, _pid: str) -> dict:
        return _sample_runtime()

    def templates(self, _pid: str) -> List[dict]:
        source_ids = {s["source_id"] for s in _sample_sources()}
        out: List[dict] = []
        for t in _sample_templates():
            deps = t.pop("_deps")
            t["readiness"] = [
                {"label": lbl, "ready": (key in self.connected) if kind == "app" else (key in source_ids)}
                for (lbl, kind, key) in deps
            ]
            out.append(t)
        return out

    def overview(self, project_id: str) -> dict:
        return {
            "project": self.projects()[0],
            "attention": self.attention(project_id),
            "missions": self.missions(project_id),
            "workflows": self.workflows(project_id),
            "discovery": self.discovery(project_id),
            "apps": self.apps(project_id),
            "sources": self.sources(project_id),
            "runtime": self.runtime(project_id),
        }


SESSION_ONLY = " (this session only)"


def _app(provider: str, display_name: str, used_for: str, state: str, health: str,
         caps: List[str], **extra: Any) -> Dict[str, Any]:
    return {"provider": provider, "display_name": display_name, "used_for": used_for,
            "state": state, "health": health, "verified": extra.get("verified", ""),
            "capabilities": caps, "setup_url": extra.get("setup_url", ""),
            "manual_steps": extra.get("manual_steps", []), "required_scopes": extra.get("required_scopes", []),
            "credential_fields": extra.get("credential_fields", []), **_prov("connector", f"app:{provider}")}


def _sample_apps() -> List[dict]:
    return [
        _app("whatsapp_business", "WhatsApp Business", "Receive customer messages and reply.",
             "MISSION_READY", "warn", ["chat.message.send"], verified="Verified 2 days ago (sample)"),
        _app("hubspot", "HubSpot", "Find the customer and record the conversation.",
             "MISSION_READY", "ok", ["crm.contact.upsert", "crm.note.create"], verified="Verified 11 min ago (sample)"),
        _app("slack", "Slack", "Notifications, approvals, replies in threads.",
             "MISSION_READY", "ok", ["chat.message.send", "approval.request", "chat.message.read"], verified="Verified 3 min ago (sample)"),
        _app("stripe", "Stripe", "Find charges and execute approved refunds.",
             "MISSION_READY", "ok", ["billing.charge.find", "billing.refund.execute"], verified="Verified 5 min ago (sample)"),
        _app("gmail", "Gmail", "Send email confirmations (optional).",
             "NOT_CONNECTED", "mut", ["email.message.send"]),
        _app("ayrshare", "Ayrshare", "Publish content to many venues in one call.",
             "NOT_CONNECTED", "mut", ["content.publish"]),
    ]


def _source(source_id: str, name: str, kind: str, location: str, health_state: str, detail: str,
            stats: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {"source_id": source_id, "name": name, "kind": kind, "provider": extra.get("provider", ""),
            "location": location, "access_mode": extra.get("access_mode", "read_only"),
            "indexing_policy": extra.get("indexing_policy", "automatic"),
            "refresh_policy": extra.get("refresh_policy", "on_change"),
            "exposure_class": extra.get("exposure_class", "internal"),
            "health": {"state": health_state, "detail": detail, "last_observed_at": extra.get("last", "")},
            "stats": stats, "allowed_paths": extra.get("allowed_paths", []),
            "allowed_schemas": extra.get("allowed_schemas", []), "allowed_tables": extra.get("allowed_tables", []),
            "allowed_content_types": extra.get("allowed_content_types", []), "denied": extra.get("denied", []),
            "last_verified": extra.get("last", ""), "source_fingerprint": extra.get("fp", ""),
            **_prov("context", f"source:{source_id}")}


def _remember_places(app: Any, registered: Any) -> None:
    """Keep the PLACE of a folder the person just registered, so the app can offer to register it again after a restart. A place is a hint: it grants nothing,
    and registering it again goes through the same proposal and confirmation as the first time. Best effort: it never affects the registration."""
    svc = getattr(app.state, "user_context", None)
    if svc is None or not isinstance(registered, list):
        return
    for src in registered:
        try:
            if isinstance(src, dict) and src.get("kind") == "files" and src.get("location"):
                svc.store.remember_location(str(src["location"]), str(src.get("name", "")).replace(SESSION_ONLY, ""), actor="registration")
        except Exception:  # noqa: BLE001
            continue


def filter_source_references(rows: List[dict], query: str) -> List[dict]:
    """The sources whose name, kind or location contains a word of ``query`` (words of three letters or more, case-insensitive), best match first.
    An empty query, or one with no such word, is "list them all". This finds a source; reading inside it is ``knowledge.search``."""
    words = [w for w in re.findall(r"[a-z0-9]+", str(query or "").lower()) if len(w) >= 3]
    if not words:
        return list(rows)

    def score(r: dict) -> int:
        hay = " ".join(str(r.get(k, "")) for k in ("name", "kind", "location", "provider")).lower()
        return sum(1 for w in words if w in hay)

    scored = [(score(r), i, r) for i, r in enumerate(rows)]
    return [r for s, _, r in sorted((t for t in scored if t[0] > 0), key=lambda t: (-t[0], t[1]))]


def _sample_sources() -> List[dict]:
    return [
        _source("pdfs", "Customer policy docs", "files", "~/company-docs", "healthy",
                "391 indexed", {"discovered": 428, "indexed": 391, "skipped": 37},
                allowed_content_types=["pdf", "docx", "markdown"], last="2 min ago", fp="a1b2c3"),
        _source("crm", "CRM database", "database", "postgres · localhost/customer_ops", "healthy",
                "Sample connection", {"schemas": 2, "tables": 42}, provider="postgres",
                allowed_schemas=["public", "support"], denied=["billing.card_data", "hr.*"], last="sample"),
        _source("gdrive", "Google Drive", "cloud_files", "Drive · Policies", "healthy",
                "Synced 4 min ago", {"files": 1842, "indexed": 1842}, provider="google_drive", last="4 min ago"),
        _source("s3", "Support archive", "cloud_files", "s3://support-archive", "stale",
                "Credentials expired · last sync 2 days ago", {"files": 12045}, provider="s3", last="2 days ago"),
    ]


def _sample_runtime() -> dict:
    h = lambda name, state, detail: {"name": name, "state": state, "detail": detail}
    return {
        "runtimes": [h("Mission Runtime", "ok", "Healthy"), h("Context Runtime", "ok", "Healthy"),
                     h("Discovery Runtime", "ok", "Healthy")],
        "models": [{"name": "Local model", "role": "primary", "state": "ok"},
                   {"name": "Cloud fallback", "role": "fallback", "state": "mut"}],
        "security": {"credential_broker": "ok", "policy": "ok"},
        "apps": [{"name": "WhatsApp", "state": "warn"}, {"name": "HubSpot", "state": "ok"},
                 {"name": "Slack", "state": "ok"}, {"name": "Polar", "state": "ok"}],
        "sources": [{"name": "Customer PDFs", "state": "ok"}, {"name": "CRM Postgres", "state": "ok"},
                    {"name": "Google Drive", "state": "ok"}, {"name": "S3 archive", "state": "warn"}],
        **_prov("project", "runtime:health"),
    }


def _sample_templates() -> List[dict]:
    # deps are (label, kind, key): kind "app" keys a provider id, "source" keys a source id.
    # readiness is computed against the live connection state in SampleProjectionProvider.templates.
    A, S = "app", "source"

    def tpl(tid, goal, caps, srcs, auth, wf, deps):
        return {"id": tid, "goal": goal, "required_capabilities": caps, "required_sources": srcs,
                "authority_requirements": auth, "suggested_workflow": wf, "_deps": deps}
    return [
        tpl("refunds", "Handle customer refunds",
            ["chat.message.send", "crm.contact.upsert", "approval.request", "billing.refund.execute"],
            ["Customer policy docs", "CRM database"], ["Approval required before refund"],
            "Customer Refund Handling",
            [("WhatsApp", A, "whatsapp_business"), ("HubSpot", A, "hubspot"), ("Slack", A, "slack"),
             ("Polar", A, "polar"), ("Customer policy docs", S, "pdfs"), ("CRM database", S, "crm")]),
        tpl("prospect", "Run weekly prospecting",
            ["crm.contact.upsert", "email.message.send"], ["CRM database"], [],
            "Weekly Prospecting",
            [("Apollo", A, "apollo"), ("Gmail", A, "gmail"), ("HubSpot", A, "hubspot"), ("CRM database", S, "crm")]),
        tpl("triage", "Review support queue", ["chat.message.read", "crm.contact.upsert"],
            ["CRM database"], [], "Daily Support Triage",
            [("Slack", A, "slack"), ("HubSpot", A, "hubspot"), ("CRM database", S, "crm")]),
        tpl("reconcile", "Reconcile CRM", ["crm.contact.upsert", "crm.note.create"], ["CRM database"], [],
            "CRM Reconciliation", [("HubSpot", A, "hubspot"), ("CRM database", S, "crm")]),
        tpl("outreach", "Run cold outreach for the agentic-apps stack",
            ["generate.copy", "generate.asset", "outreach.sequence.configure", "outreach.enroll"],
            [], ["Sequence activation is provider-UI-only (a human toggles it on)"],
            "Cold Outreach",
            [("Apollo", A, "apollo")]),
    ]


def _mission_evidence(mission_id: str) -> Dict[str, Any]:
    """The Mission's ACTIONS-used and EVIDENCE-used, each with a 'why' — the Used+Why half of
    the Available/Used/Why symmetry (Available comes from /apps and /sources). Evidence
    distinguishes QUERY evidence (records retrieved live, with count + observed time) from
    CATALOG/FILE evidence (identity: fingerprint/version), matching sources_postgres."""
    if mission_id == "outreach":
        return _outreach_evidence()
    if mission_id != "4821":
        return {"steps": [], "context_used": [], "context_plan_note": ""}
    steps = [  # ACTIONS used · provider chosen · why (EXPLAIN)
        {"n": 1, "capability": "chat.message.read", "provider": "whatsapp_business", "tier": 2,
         "status": "done", "why": "inbound channel the request arrived on"},
        {"n": 2, "capability": "crm.contact.upsert", "provider": "hubspot", "tier": 2,
         "status": "done", "why": "named CRM; only connected contact store"},
        {"n": 3, "capability": "billing.order.find", "provider": "polar", "tier": 1,
         "status": "done", "why": "billing provider of record for this account"},
        {"n": 4, "capability": "approval.request", "provider": "slack", "tier": 3,
         "status": "waiting", "why": "policy requires human approval before a refund"},
        {"n": 5, "capability": "billing.refund.execute", "provider": "polar", "tier": 4,
         "status": "todo", "why": "moves money — runs only after approval, then verified"},
    ]
    context_used = [  # EVIDENCE used · how retrieved · why (Context Plan)
        {"source_id": "crm", "source_name": "CRM database", "provider": "postgres", "kind": "database",
         "evidence_kind": "query",
         "retrieved": {"count": 3, "observed_at": "2026-09-09T11:31:00Z"}, "identity": None,
         "refs": [{"ref": "postgres:customers#0", "summary": "id=8821 · email=sarah@…"},
                  {"ref": "postgres:support.tickets#0", "summary": "subject=Billed twice · status=open"}],
         "why": "scoped SQL against the live source — Context Runtime queried in place rather than ingesting the DB"},
        {"source_id": "pdfs", "source_name": "Refund Policies", "provider": "google_drive", "kind": "cloud_files",
         "evidence_kind": "file",
         "retrieved": None, "identity": {"fingerprint": "a1b2c3", "version": "v19"},
         "refs": [{"ref": "gdrive:f1", "summary": "Refund Policy.pdf"}],
         "why": "vector retrieval over indexed policy PDFs — the right representation for prose"},
    ]
    return {"steps": steps, "context_used": context_used,
            "context_plan_note": "Sources define what evidence is available; Context Runtime chose SQL-in-place "
                                 "for the structured customer data and vector retrieval for the policy prose."}


def _outreach_evidence() -> Dict[str, Any]:
    """The outreach Mission (synthesis → configure → boundary → verify). Logical steps are
    portable; the ACTIVATE_SEQUENCE step is a PHYSICAL capability result — Apollo activation is
    provider-UI-only, so it waits on a human. Generated copy + hero image are the created
    artifacts (creative asset is optional)."""
    steps = [
        {"n": 1, "capability": "prepare.outreach", "provider": "runtime", "tier": 0,
         "status": "done", "why": "target Tasha · Nutrients.tech · cold outreach"},
        {"n": 2, "capability": "generate.copy", "provider": "claude", "tier": 0,
         "status": "done", "why": "grounded in a nutrition-tech ops example; subject prefixed [test]"},
        {"n": 3, "capability": "generate.asset", "provider": "fal.ai", "tier": 0,
         "status": "done", "why": "optional creative asset — multimodal composition"},
        {"n": 4, "capability": "outreach.sequence.configure", "provider": "apollo", "tier": 3,
         "status": "done", "why": "built the sequence step + email template (wait_mode day; template endpoint)"},
        {"n": 5, "capability": "outreach.enroll", "provider": "apollo", "tier": 3,
         "status": "done", "why": "enrolled tasha@nutrients.tech from the warmed mailbox"},
        {"n": 6, "capability": "outreach.sequence.activate", "provider": "apollo", "tier": 4,
         "status": "waiting", "why": "PROVIDER_UI_REQUIRED — Apollo activation is UI-only (capability advertises "
                                     "automatable=false); a human flips the sequence on"},
        {"n": 7, "capability": "outreach.observe", "provider": "apollo", "tier": 1,
         "status": "todo", "why": "after activation, observe the send through the mailbox"},
        {"n": 8, "capability": "verify.delivery", "provider": "apollo", "tier": 1,
         "status": "todo", "why": "confirm delivery and produce an ExecutionReceipt"},
    ]
    context_used = [
        {"source_id": "copy", "source_name": "Generated copy", "provider": "claude", "kind": "artifact",
         "evidence_kind": "file", "retrieved": None, "identity": {"version": "v1"},
         "refs": [{"ref": "artifact:copy", "summary": "[test] One governed system for Nutrients.tech's apps + data"}],
         "why": "synthesized from the goal + target context"},
        {"source_id": "asset", "source_name": "Generated hero asset", "provider": "fal.ai", "kind": "artifact",
         "evidence_kind": "file", "retrieved": None, "identity": {"version": "v1"},
         "refs": [{"ref": "artifact:hero", "summary": "conceptual hero — apps + DB + doc → one governed system"}],
         "preview": None, "why": "optional creative asset (copy is required; asset is not); no image ships with the product"},
    ]
    return {"steps": steps, "context_used": context_used,
            "context_plan_note": "Logical outreach workflow is provider-independent; activation is a physical "
                                 "capability result — Apollo is provider-UI-only, so the Mission pauses for a human."}


def propose_sources(project_id: str, text: str, *, demo_defaults: bool = True):
    """Deterministic 'use X as context' interpreter → an editable SourceConnectionProposal.
    Mirrors the integration wizard: infers reversible choices (read-only, content types),
    asks only what can't be safely guessed (which tables). The real Sidekick uses an LLM read.

    ``demo_defaults``: a database the text does not locate is the hosted demo's sample CRM (``localhost/customer_ops``). A deployment that serves real
    data (the route passes ``serves_fixtures``) never proposes that place: it asks where the database is."""
    from .sources import AccessMode, IndexingPolicy, ProposedSource, SourceConnectionProposal, SourceKind
    import re

    t = (text or "")
    tl = t.lower()
    proposed: List[Any] = []
    assumptions: List[str] = []
    questions: List[str] = []

    # any unix-ish path, a Windows drive path (C:\dir or C:/dir) or a UNC path (\\server\share\dir). One alternation, so the tail of a
    # Windows path ("/dir" of C:/dir) is never read again as a unix path; trailing sentence punctuation is not part of a Windows path.
    # A path with a space in it (macOS "Application Support", Windows "My Documents", "OneDrive - Company") is written in quotes: a quoted text that STARTS like a
    # path is that path, spaces included, and is not read again as anything else. Unquoted paths are read exactly as before.
    _QUOTED = r"(?:\"([^\"\n]{1,1024})\"|'([^'\n]{1,1024})')"
    for m in re.finditer(_QUOTED + r"|([A-Za-z]:[\\/][^\s\"'<>|?*]*|\\\\[^\s\\\"'<>|?*]+\\[^\s\"'<>|?*]+|~?/[\w./\-]+)", t):
        quoted = m.group(1) or m.group(2)
        if quoted is not None:
            q = quoted.strip()
            if not re.match(r"(?:~?/|[A-Za-z]:[\\/]|\\\\)", q) or "\x00" in q:
                continue                                              # a quoted word that is not a path
            loc = q
        else:
            raw = m.group(3)
            loc = raw.rstrip(".,;:)") if (raw[1:2] == ":" or raw.startswith("\\\\")) else raw
        proposed.append(ProposedSource(kind=SourceKind.FILES, location=loc,
                                       access_mode=AccessMode.READ_ONLY, indexing_policy=IndexingPolicy.AUTOMATIC))
        assumptions.append(f"{loc} — read-only, automatic indexing, common document types")
    if "postgres" in tl or "database" in tl or "db " in tl:
        loc = "localhost/customer_ops" if demo_defaults else ""
        mm = re.search(r"database on ([\w.:/\-]+)", tl)
        if mm:
            loc = mm.group(1)
        if loc:
            proposed.append(ProposedSource(kind=SourceKind.DATABASE, location=loc, provider="postgres",
                                           access_mode=AccessMode.READ_ONLY))
            assumptions.append(f"{loc} — read-only connection")
            questions.append("Which schemas/tables may be used as context?")
        else:
            questions.append("Where is the database? Say its address, for example \"the database on db.example.com/mydb\". Nothing was assumed.")
    if "google drive" in tl or "gdrive" in tl:
        proposed.append(ProposedSource(kind=SourceKind.CLOUD_FILES, location="Google Drive",
                                       provider="google_drive", access_mode=AccessMode.READ_ONLY))
        assumptions.append("Google Drive — connect via provider OAuth, then pick folders")
    if "onedrive" in tl or "sharepoint" in tl:
        proposed.append(ProposedSource(kind=SourceKind.CLOUD_FILES, location="OneDrive",
                                       provider="microsoft_onedrive", access_mode=AccessMode.READ_ONLY))
        assumptions.append("Microsoft OneDrive/SharePoint — connect via Microsoft OAuth, then pick folders")

    return SourceConnectionProposal(project_id=project_id, sources=proposed,
                                    assumptions=assumptions, questions=questions)


def build_source_registry(resolver: Optional[Any] = None, *, use_rag: Optional[bool] = None) -> Any:
    """A registry routing each source kind to its real connector. Files are always real
    (stdlib LocalFilesConnector). Database (PostgreSQL) and cloud files (Google Drive) are
    registered — and connect for real — only when a credential ``resolver`` is provided (a
    deployment binds its CredentialBroker here). Without one they stay 'pending' rather than
    attempting a live connection during a demo.

    ``use_rag`` (or ``$PROJECTS_RAG``) binds the live Context-Runtime/RAG indexer to the files
    connector so file/drive content is actually indexed + retrievable — needs ``[rag]``."""
    import os
    from .sources import LocalFilesConnector, SourceConnectorRegistry
    if use_rag is None:
        use_rag = os.environ.get("PROJECTS_RAG", "").lower() in ("1", "true", "yes")

    reg = SourceConnectorRegistry()
    if use_rag:
        from .sources_rag import RagIndexer
        reg.register(LocalFilesConnector(indexer=RagIndexer()))  # real indexing + retrieval
    else:
        reg.register(LocalFilesConnector())  # stdlib scan (CountingIndexer)
    if resolver is not None:
        from .sources_drive import GoogleDriveSourceConnector
        from .sources_onedrive import MicrosoftGraphSourceConnector
        from .sources_postgres import PostgresSourceConnector
        indexer_kw = {}
        if use_rag:
            from .sources_rag import RagIndexer
            indexer_kw = {"indexer": RagIndexer()}
        reg.register(PostgresSourceConnector(resolver=resolver))
        # Two cloud_files providers coexist via the registry's provider index (routing on the
        # spec's ``provider``): Google Drive and Microsoft OneDrive/SharePoint.
        reg.register(GoogleDriveSourceConnector(resolver=resolver, **indexer_kw))
        reg.register(MicrosoftGraphSourceConnector(resolver=resolver, **indexer_kw))
    return reg


ENV_SOURCE_ROOTS = "PROJECTS_SOURCE_ROOTS"   # os.pathsep-separated folders anonymous callers may confirm


def _source_roots() -> List[str]:
    """The configured allow-list. Only absolute, non-filesystem-root folders count: a relative entry depends on the
    process's working directory and ``/`` would allow everything, so both are ignored (and logged)."""
    import logging
    import os
    out: List[str] = []
    for r in os.environ.get(ENV_SOURCE_ROOTS, "").split(os.pathsep):
        if not r.strip():
            continue
        expanded = os.path.expanduser(r.strip())
        if "\x00" in expanded or not os.path.isabs(expanded):
            logging.getLogger(__name__).warning("%s: ignoring non-absolute entry", ENV_SOURCE_ROOTS)
            continue
        real = os.path.realpath(expanded)
        if real == os.path.dirname(real):
            logging.getLogger(__name__).warning("%s: ignoring filesystem root entry", ENV_SOURCE_ROOTS)
            continue
        out.append(real)
    return out


def authorize_source_locations(source_specs: List[dict], authorization: Optional[str]) -> List[dict]:
    """HTTP guard for ``confirm_and_connect_sources``: a ``files`` source is scanned from the SERVER's
    filesystem, so every one must resolve (symlinks and ``..`` included) under ``$PROJECTS_SOURCE_ROOTS``;
    otherwise the caller must present the control token (``require_control_token``: 503 unset, 401 wrong).

    Returns the specs with every file location replaced by the path that was checked (the realpath), so the
    connector scans exactly what was authorised. A location containing a NUL byte is a 422."""
    import os
    roots = _source_roots()
    resolved: List[dict] = []
    token_checked = False
    for s in source_specs or []:
        s = dict(s or {})
        kind = str(s.get("kind", "files") or "files").lower()
        if kind not in ("files", "file", "folder"):
            resolved.append(s)
            continue
        raw = str(s.get("location", "") or "")
        if "\x00" in raw:
            raise HTTPException(422, "invalid location")
        loc = os.path.realpath(os.path.expanduser(raw))
        s["location"] = loc
        resolved.append(s)
        if any(loc == r or loc.startswith(r.rstrip(os.sep) + os.sep) for r in roots):
            continue
        if not token_checked:
            from agentic_os.mission.control_auth import require_control_token
            require_control_token(authorization)
            token_checked = True
    return resolved


def confirm_and_connect_sources(project_id: str, source_specs: List[dict], confirmed_by: str,
                                registry: Optional[Any] = None) -> List[dict]:
    """Confirm an (already-answered) proposal and actually connect the sources through the
    right connector. Files are scanned for real by the stdlib LocalFilesConnector; database/
    cloud route to PostgresSourceConnector/GoogleDriveSourceConnector when the ``registry``
    carries them (see :func:`build_source_registry`), else report 'pending'. Returns
    ContextSource projections for the UI."""
    from .sources import (AccessMode, ConfirmedSourceIntent, IndexingPolicy, ProposedSource,
                          SourceConnectorRegistry, SourceKind)

    specs = []
    for s in source_specs:
        specs.append(ProposedSource(
            kind=SourceKind(s.get("kind", "files")), location=s.get("location", ""),
            name=s.get("name", ""), provider=s.get("provider", ""),
            access_mode=AccessMode(s.get("access_mode", "read_only")),
            allowed_content_types=list(s.get("allowed_content_types", [])),
            allowed_schemas=list(s.get("allowed_schemas", [])),
            indexing_policy=IndexingPolicy(s.get("indexing_policy", "automatic")),
        ))
    intent = ConfirmedSourceIntent(project_id=project_id, sources=tuple(specs),
                                   confirmed_by=confirmed_by, confirmed_at="")
    reg = registry if registry is not None else SourceConnectorRegistry.default()
    return [cs.to_projection() for cs in reg.connect(intent)]


def apps_from_setup_guides(connected: Optional[Set[str]] = None) -> Optional[List[dict]]:
    """Build the apps projection from the live connector setup guides when the ``[connectors]``
    plugin is installed — so the UI shows the real Integration Plane's providers, capabilities
    and setup steps. Connection *state* is not the guide's to know: it comes from ``connected``
    (the provider's live set), so Connect flips a provider here too. Returns ``None`` when the
    plugin is absent (caller uses the sample)."""
    try:
        from redevops_connectors import SETUP_GUIDES  # type: ignore
    except ImportError:
        return None
    connected = connected or set()
    out: List[dict] = []
    for g in SETUP_GUIDES.values():
        is_on = g.provider in connected
        out.append({
            "provider": g.provider, "display_name": g.display_name, "used_for": g.used_for,
            "state": "VERIFIED_READ" if is_on else "NOT_CONNECTED",
            "health": "ok" if is_on else "mut", "verified": "Verified just now" if is_on else "",
            "capabilities": [], "setup_url": g.setup_url,
            "manual_steps": list(g.manual_steps), "required_scopes": list(g.required_scopes),
            "credential_fields": [{"name": c.name, "label": c.label, "secret": c.secret}
                                  for c in g.credential_fields],
            **_prov("connector", f"app:{g.provider}", f"guide:{g.provider}"),
        })
    return out


# A short question about what waits for the person, as a whole message: "what's waiting?", "what's pending?", "What is pending my approval?",
# "anything waiting for me?", "is anything pending?". Read after _is_priorities_query has dropped the "is" of "what is waiting…". The whole
# message has to be that question, so "what is waiting in the onboarding doc?" or "anything pending on the Field survey ticket?" are not it.
_WAITING_QUESTION = re.compile(
    r"^(?:(?:so|and|ok|okay|hey|hi|sidekick)[,!]?\s+)?"
    r"(?:what|whats|anything|is anything|is there anything|are there any|any)\s+(?:else\s+)?(?:still\s+)?"
    r"(?:(?:is|are)\s+)?(?:still\s+)?(?:waiting|pending|awaiting)"
    r"(?:\s+(?:approvals?|decisions?))?"
    r"(?:\s+(?:on|for)\s+(?:me|you|my\s+(?:approval|decision|review|sign-?off|ok))|\s+my\s+(?:approval|decision|review|sign-?off|ok)"
    r"|\s+(?:for\s+)?(?:approval|a\s+decision|review))?"
    r"(?:\s+(?:today|now|right now|here|at the moment))?\s*[?.!]*$")


def _is_priorities_query(t: str) -> bool:
    """An ACTIONABLE 'what needs me?' — wants the live prioritised surface, not an explanation of the
    feature. Explanatory phrasings ('how does…', 'what is…') fall through to the KB roadmap explainer. 'What is waiting…' and
    'what is pending…' ask for the list itself, not what the feature is, so they are read without their 'what is'."""
    t = re.sub(r"\bwhat(?: is|'s|’s) (?=(?:still )?(?:waiting|pending|awaiting)\b)", "what ", t.strip())
    if any(x in t for x in ("how does", "how do", "what is", "what's the", "explain", "roadmap", "how long", "why ")):
        return False
    if _WAITING_QUESTION.match(t):
        return True
    return any(k in t for k in (
        "what needs me", "what needs my attention", "what should i work on", "what should i do next",
        "on my plate", "anything need me", "anything need my attention", "what needs doing",
        "what do i need to look at", "my priorities", "what needs approval", "what needs my sign",
        "approvals are pending", "approvals pending", "pending approval", "awaiting my approval", "waiting for my approval",
        "approvals are waiting", "approvals waiting", "waiting for me", "needs my decision", "need my decision", "waiting on me"))


def _followup_reply(context: Any, text: str) -> Optional[Dict[str, Any]]:
    from agentic_os.knowledge import answer as answer_mod
    """The person's own follow-up workflow, when they ask for it (their words are read as THEY defined them). None: not about that, or not set up here.
    Read-only: it proposes; the person applies each step themselves."""
    if context is None or getattr(context, "app_store", None) is None or not context.store.usable:
        return None
    from agentic_os.sidekick import followup
    terms = {}
    try:
        terms = resolve_terms(context.store.list())
    except Exception:  # noqa: BLE001  (a context problem must never break the reply)
        terms = {}
    if not followup.is_followup_intent(text, terms):
        return None
    if not followup.is_explicit_followup_intent(text, terms):
        # only loosely worded: it means the workflow only for a person who has defined one (otherwise it may be a question about a clause in their own documents)
        try:
            has_rules = bool(followup._entries_in_force(context.store.list()))
        except Exception:  # noqa: BLE001
            has_rules = False
        if not has_rules:
            return None
    out = context.followups()
    props = out["proposals"]
    live = [p for p in props if p["skipped"] is None]
    if not props:
        msg = out["notes"][0] if out["notes"] else "No record matches a follow-up workflow of yours right now."
        return {"text": msg, "topic": "Follow-ups", "followups": out, "context": out["context"]}
    lines = [f"{len(live)} follow-up{'s' if len(live) != 1 else ''} to review" + (f", {len(props) - len(live)} skipped by your rules" if len(props) != len(live) else "") + ":"]
    for p in props[:5]:
        if p["skipped"] is not None:
            lines.append(f"- {p['source']['summary'] or p['source']['record_id']}: skipped. {p['skipped']['why']}")
            continue
        lines.append(f"- {p['source']['summary'] or p['source']['record_id']}: " + "; ".join(f"{s['collection']} in {s['app']}" + (" (needs your explicit OK)" if s["needs_acknowledgement"] else "")
                                                                                     for s in p["steps"]))
    used = out["context"]["applied"]
    if used:
        from agentic_os.sidekick.followup import money

        def val(v: Any) -> str:
            if isinstance(v, dict):
                return str(v.get("title") or v.get("id") or "your workflow")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return money(float(v))
            return str(v)
        seen = []
        for a in used:
            line = f"{a.get('label') or a['key']}: {val(a['value'])}" if a["key"] != "followup.rules" else str(a.get("label") or val(a["value"]))
            if line not in seen:
                seen.append(line)
        lines.append("Shaped by your: " + "; ".join(seen[:8]) + ".")
    for n in out["notes"]:
        lines.append(n)
    lines.append("Nothing has been written. Review each step and apply the ones you want.")
    return {"text": "\n".join(lines), "topic": "Follow-ups", "followups": out, "context": out["context"], "provenance": answer_mod.provenance("deterministic"),
            "actions": [{"label": "Review follow-ups", "kind": "navigate", "ref": "followups"}]}


_ASKS_ABOUT_THEIR_CONTENT = re.compile(r"\b(my|our)\s+(notes?|docs?|documents?|files?|folders?|policy|policies|pricing|rules?|handbook|wiki)\b|"
                                      r"\b(in|from|according to|check|search|look (in|through|at))\s+(my|our|the)\s+(notes?|docs?|documents?|files?|folders?|sources?)\b", re.I)


def _unreadable_folders(context: Any, ctx: Dict[str, Any], provider: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The registered folders of this session the app can no longer read (``DesktopSourceAuthority.unreadable_for``), and a sentence for
    each: not searched, why, and what to do."""
    authority = context.authority() if context is not None else None
    if authority is None or not hasattr(authority, "unreadable_for"):
        return [], []
    from agentic_os.desktop_sources import current_session
    pid = str(ctx.get("project") or ((provider.projects() or [{}])[0].get("id") if provider is not None else "") or "main")
    sess = current_session.get()
    lost = authority.unreadable_for(sess, pid) if sess is not None else []
    return lost, [f"Not searched: {f['name'] or f['location']}, because the app cannot read it now. {f['message']}" for f in lost]


def _knowledge_reply(context: Any, text: str, ctx: Dict[str, Any], provider: Any) -> Optional[Dict[str, Any]]:
    """:func:`_documents_reply`, plus what the person must know about the registered folders the app can no longer read: they were not
    searched, why, and what to do (``DesktopSourceAuthority.unreadable_for``). Such a folder never holds up the answer from the others."""
    reply = _documents_reply(context, text, ctx, provider)
    lost, words = _unreadable_folders(context, ctx, provider)
    if not lost and not (reply and any(p.get("kind") == "folder" for p in ((reply.get("coverage") or {}).get("not_read") or []))):
        return reply
    if reply is None:
        if not _ASKS_ABOUT_THEIR_CONTENT.search(text or ""):
            return None
        return {"text": "\n".join(["I could not look in the documents you registered."] + words), "topic": "Your documents", "citations": [],
                "unreadable_folders": lost}
    reply = dict(reply, unreadable_folders=lost)
    # a folder the answer itself could not read, that a later look found readable again: still said, as the figures' lines say it
    named = {f["name"] for f in lost}
    words += [f"Not searched: {p['folder']}, because the app could not read it while this answer was prepared. {p.get('message', '')}".rstrip()
              for p in ((reply.get("coverage") or {}).get("not_read") or []) if p.get("kind") == "folder" and p.get("folder") not in named]
    reply["text"] = str(reply.get("text", "")) + "\n\n" + "\n".join(words)
    return reply


def _documents_reply(context: Any, text: str, ctx: Dict[str, Any], provider: Any) -> Optional[Dict[str, Any]]:
    """An answer from the documents the person registered, with where each passage came from. None: not about them, or nothing to read here.
    Extractive unless the person authorized a model endpoint for their question and their passages (agentic_os/model_egress.py).

    Every line shown carries the status Context Runtime resolved for the contract fact it states, over the person's own reader scope
    (agentic_os/knowledge/facts.py, rendered by agentic_os/knowledge/facts_render.py): a value later documents replaced is never shown as
    current, a line of an incompletely read contract is withheld. Document answers are on; AGENTIC_OS_DOCUMENT_ANSWERS=0 is the
    operator's kill switch (agentic_os/knowledge/facts.py document_answers_enabled)."""
    authority = context.authority() if context is not None else None
    if authority is None:
        return None
    from agentic_os.desktop_sources import current_session
    from agentic_os.knowledge import answer, coverage, facts, facts_render, search
    from agentic_os.projects import app_state
    pid = str(ctx.get("project") or ((provider.projects() or [{}])[0].get("id") if provider is not None else "") or "main")
    if not search.has_sources(authority, pid):
        return None
    passages = search.search_as_person(authority, pid, text)
    if not passages:
        if _ASKS_ABOUT_THEIR_CONTENT.search(text or ""):
            if not facts.document_answers_enabled():
                return {"text": DOCUMENT_ANSWERS_OFF, "topic": "Your documents", "citations": [], "document_answers": "off"}
            return {"text": "I looked in the documents you registered and found nothing about that. Nothing was guessed.", "topic": "Your documents", "citations": []}
        return None
    if not facts.document_answers_enabled():
        return {"text": DOCUMENT_ANSWERS_OFF, "topic": "Your documents", "citations": [], "document_answers": "off"}
    scope = coverage.person_scope(authority, current_session.get(), pid)
    readable = scope.readable
    res, closest = facts_render.resolve_and_render(authority.indexer, readable, text, passages, scope=scope)
    held = set(closest.facts_withheld_for)
    if held:                                                    # a folder with an unread file: none of its passages is offered, shown or noted
        passages = [p for p in passages if getattr(p, "registration_id", "") not in held]
    notes = answer.notes_for(text, passages)
    sentence, state = app_state.statement(provider, zone=app_state.zone_of(ctx))
    lead = [sentence, app_state.ONE_VOICE]
    facts_block = ([FACTS_HEAD.format(as_of=(closest.context or {}).get("as_of", ""))] + closest.fact_lines) if closest.fact_lines else []
    if res is None or closest.all_withheld:
        # nothing may be shown: decided before any model call (the model is never offered lines the app would withhold)
        reason = closest.unavailable or "incomplete"
        words = facts.FactsUnavailable.WORDS.get(reason, "the figures could not be checked")
        recovery = facts.FactsUnavailable.RECOVERY.get(reason, "")
        withheld_all = {"reason": reason, "before_any_model_call": True, "words": words, "recovery": recovery}
        why = [f"From your documents: nothing is quoted, because {words}."]
        unread = facts.unread_in(authority.indexer, readable) if reason == "not_indexed" else []
        judged = getattr(res, "judgement", None) if res is not None else None
        if unread:
            withheld_all["unread"] = unread
            why += facts.unread_sentences(unread, quoted=False)
            withheld_all["recovery"] = " ".join(why[1 + len(unread):])
        elif judged is not None and judged.parts and reason == "not_indexed":
            withheld_all["recovery"] = " ".join(coverage.remedies(judged, folders=True)) or recovery
        elif recovery:
            why.append(recovery)
        if judged is not None and judged.parts:                 # what was searched in full, and each folder not read at all
            names = coverage.searched(authority.indexer, readable, held)
            why += [f"Searched in full: {', '.join(dict.fromkeys(names))}."] if names else []
            withheld_all["unread"] = list(withheld_all.get("unread") or []) + coverage.unread_folders(judged)
        body = answer.document_text(lead, "\n".join(why), [*facts_block, *notes])
        out = {"text": body, "topic": "Your documents", "grounded": False, "extractive": True, "model_selected": False, "citations": [], "notes": notes,
               "provenance": answer.provenance("evidence"), "app_state": state, "contract_facts": closest.summary(), "resolution": closest.resolution(), "verdict": closest.verdict(),
               "contract_facts_withheld": withheld_all}
        if closest.coverage:
            out["coverage"] = closest.coverage
        return out
    model, lines = context.knowledge_model()
    # A model only CHOOSES lines of the person's passages (it answers with their numbers; nothing else it writes is read or shown). What the app says about
    # approvals is read AFTER the model has answered, so a change during a slow answer is what the person sees, and it is the app's own sentence from the one
    # reader of what waits. No document text and no model text is in ``text``: the quotations are only in ``citations``, where a screen shows them as quotations.
    chosen = answer.select_lines(model, text, passages, lines, closest.fact_lines) if model is not None else None
    sentence, state = app_state.statement(provider, zone=app_state.zone_of(ctx))
    lead = [sentence, app_state.ONE_VOICE]
    withheld, picked = None, bool(chosen is not None and chosen.lines)
    if picked:
        shown: Dict[int, list] = {}
        for ln in chosen.lines:
            shown.setdefault(ln.n, []).append(ln)
        rendered = facts_render.render(res, passages, shown, _facts_sources(authority, readable), text)
        body, kind = answer.selected_text(chosen, passages, text, lead), "model_selection"
    else:
        rendered = closest
        extra = [chosen.note] if chosen is not None else []
        if chosen is not None:
            withheld = {"reason": chosen.reason, "note": chosen.note, "figures": []}
        body, kind = answer.extractive_text(passages, text, extra=extra, lead=lead), "evidence"
    if facts_block:
        body = body + "\n\n" + "\n".join(facts_block)
    partial = None
    judged = getattr(res, "judgement", None)
    if judged is not None and judged.parts:
        # owner decision D6: what was searched, what was not read and why, which figures are withheld and why, which are shown despite it
        # and why, and what to do (coverage.sentences). A figure a part that was not read may bear on is withheld; one it demonstrably
        # cannot bear on is shown. Passages of a folder with a part that was not read are not quoted (KN-5, unchanged).
        labels = {f["fact_ref"]: f["slot"] for f in rendered.facts}
        words = coverage.sentences(judged, labels, coverage.searched(authority.indexer, readable, held))
        body = body + "\n\n" + "\n".join(words)
        if (held or judged.withheld) and not any(f.get("presentable") for f in rendered.facts):
            # no figure is shown: the reply's own record of it (passages quoted only from folders read in full), with each folder the app
            # cannot read now listed as not read at all, and what to do about each
            unread = facts.unread_in(authority.indexer, readable) + coverage.unread_folders(judged)
            partial = {"reason": "not_indexed", "unread": unread, "quoted": _quoted_sources(rendered.citations),
                       "recovery": " ".join(coverage.remedies(judged, folders=True))}
    reply = {"text": body, "topic": "Your documents", "grounded": False, "extractive": True, "model_selected": picked, "citations": rendered.citations, "notes": notes,
             "provenance": answer.provenance(kind), "app_state": state, "contract_facts": rendered.summary(), "resolution": rendered.resolution(), "verdict": rendered.verdict(),
             "actions": [{"label": "Where this came from", "kind": "explain", "ref": passages[0].locator or passages[0].source_name}]}
    if picked:
        reply["model_selection"] = {"offered": chosen.offered, "lines": chosen.ids}
    if withheld:
        reply["model_answer_withheld"] = withheld
    if partial:
        reply["contract_facts_partial"] = partial
    if rendered.coverage:
        reply["coverage"] = rendered.coverage
    return reply


def _quoted_sources(citations: list) -> list:
    """The registrations a reply quotes from: ``{"folder", "source_id"}`` each, in order."""
    out, seen = [], set()
    for c in citations or []:
        key = (c.get("source_id") or "", c.get("source") or "")
        if key not in seen and any(key):
            seen.add(key)
            out.append({"folder": key[1], "source_id": key[0]})
    return out


DOCUMENT_ANSWERS_OFF = ("Answers from the documents you registered are turned off on this installation. Your folders stay "
                        "registered; nothing from them was shown or sent anywhere.")
FACTS_HEAD = ("Checked against the later documents in the folders you registered, as of {as_of} (a quoted line that a later document replaced is "
              "marked, and is not the current value):")


def _facts_sources(authority: Any, readable: list) -> Dict[str, tuple]:
    out = {}
    facts_of = getattr(authority.indexer, "facts_of", None)
    for _s, pid, sid, name in readable:
        fi = facts_of(pid, sid) if callable(facts_of) else None
        if fi is not None:
            out[fi.registration_id] = (sid, name)
    return out


def resolve_terms(entries: Any) -> Dict[str, str]:
    from agentic_os.sidekick import followup
    from agentic_os.user_context import resolve as _resolve
    return _resolve(followup.SUPPORT, entries, workflow_id=followup.CAPABILITY_ID).terms


def sidekick_reply(ctx: Dict[str, Any], text: str,
                   provider: Optional["ProjectionProvider"] = None, context: Any = None) -> Dict[str, Any]:
    """A governed conversational stand-in honouring the context contract — 'this' resolves to
    ``ctx.objectRef``. The real Sidekick compiles requests through the wizard + Mission Runtime;
    this keeps the surface live meanwhile. ``context`` is the person's own context service
    (the installed app only): when they ask about their follow-up workflow it is answered from their rules."""
    if "interactive" in ctx:
        from agentic_os.products import hub_for
        from agentic_os.products.interactive import UNAVAILABLE
        views = getattr(hub_for(provider), "views", None)
        return views.answer(ctx, text) if views else UNAVAILABLE
    t = (text or "").lower()
    obj = ctx.get("objectRef") or "this"
    # The person's own documents come before the app's built-in explainers: a question about their contract that happens to contain a word the explainers key on
    # ("licence", "token") is answered from the contract, with its source. The explainers still answer when no passage of theirs matches. The same holds for the
    # follow-up workflow unless the person named it (a specific phrase, or their own word for it): "follow up on the record within 5 days" is a contract clause.
    kn_first = _knowledge_reply(context, text, ctx, provider) if context is not None else None
    docs_hit = kn_first is not None and bool(kn_first.get("citations"))
    named = False
    if context is not None and docs_hit:
        from agentic_os.sidekick import followup as _fu
        try:
            named = _fu.is_explicit_followup_intent(text, resolve_terms(context.store.list()))
        except Exception:  # noqa: BLE001
            named = False
    if docs_hit and not named:
        return kn_first
    fu = _followup_reply(context, text)
    if fu is not None:
        return fu
    if docs_hit:
        return kn_first
    # Cross-app attention surface (plan §2): an actionable 'what needs me?' returns the live Priority
    # Engine surface. Checked before the KB so the real list wins over the roadmap explainer.
    if provider is not None and _is_priorities_query(t):
        fn = getattr(provider, "priorities", None)
        if fn is not None:
            surf = fn(ctx.get("project") or "customer-ops")
            import time as _time
            return {"text": surf.get("summary", ""), "topic": "Priorities",
                    "items": surf.get("surfaced", []),
                    **({"app_state": {**surf["pending"], "read_at": _time.time()}} if isinstance(surf.get("pending"), dict) else {}),
                    "actions": ([{"label": "Open Approvals", "kind": "navigate", "ref": "approvals"}]
                                if any(i.get("action_kind") == "approval" for i in surf.get("surfaced", []))
                                else []) + [{"label": "Open Projects", "kind": "navigate", "ref": "attention"}]}
    # Standalone products: a product-related message becomes a typed tool call (read, or a proposal that awaits a
    # person), or a question for the missing input. None => unchanged behaviour (no products, or not about one).
    if provider is not None:
        # A question asked from a dashboard is answered from the evidence behind that number (never from a script).
        from agentic_os.dashboards import sidekick_hook as _dashboard_hook
        reply = _dashboard_hook(provider, ctx, text)
        if reply is not None:
            return reply
    if provider is not None:
        from agentic_os.products import sidekick_hook as _product_hook
        reply = _product_hook(provider, ctx, text)
        if reply is not None:
            return reply
    # The scripted stand-in replies below are for the hosted demo. The installed desktop app answers from the person's own records, documents and context only:
    # a scripted reply about a refund or a Mission that does not exist in this installation is an invented answer.
    # Defense in depth: the scripts also need a provider that serves the sample fixtures. A provider backed by a real deployment (serves_fixtures False)
    # never answers from them, whatever else is or is not mounted.
    if context is None and (provider is None or getattr(provider, "serves_fixtures", True)):
        if "two approver" in t or "$500" in t:
            return {"text": f"Proposed on {obj}: refunds above $500 require two approvers. Governed policy change — confirm to commit.",
                    "actions": [{"label": "Confirm", "kind": "commit"}]}
        if "why" in t and "approv" in t and not any(w in t for w in ("stay", "staged", "pending", "executing")):
            return {"text": "This is billing.refund.execute — a tier-4 action that moves money, so policy requires your approval. It runs under a GovernedEnvelope and is verified by re-reading the refund."}
        if "affected" in t or "which active mission" in t:
            return {"text": "The Stripe refund-API finding affects 1 workflow, 1 active Mission (#4821), and 4 scheduled Missions.",
                    "actions": [{"label": "Pause scheduled", "kind": "pause"}]}
        if ("refund" in t and "whatsapp" in t) or "connect whatever" in t or "handle refund" in t:
            return {"text": "I'd wire WhatsApp → HubSpot → Stripe → Slack approval → refund → verify → reply. Slack/HubSpot/Stripe are connected; still needed: WhatsApp. Refund needs approval; Stripe test mode first.",
                    "actions": [{"label": "Set this up", "kind": "setup"}, {"label": "Change something", "kind": "edit"}]}
    # Sidekick → a REAL Mission: an actionable goal (not a question) becomes durable Mission state instead
    # of a scripted reply, WHEN the deployment binds a Mission Runtime (provider.mission_runtime). Creating
    # the mission is planning — its consequential steps stay approval-gated; prose never authorizes
    # execution (mission.from_sidekick / from_intent). No runtime bound ⇒ this is skipped and the demo is
    # unchanged.
    runtime = getattr(provider, "mission_runtime", None) if provider is not None else None
    if runtime is not None:
        from agentic_os.mission.from_sidekick import SidekickMissionBridge, is_actionable_goal
        from agentic_os.mission.path_grants import MissionGrantsNotConfigured
        if is_actionable_goal(text):
            try:
                m = SidekickMissionBridge(runtime).compile(
                    text, actor=str(ctx.get("actor", "")), project_id=str(ctx.get("project", "")))
                tail = " It's waiting on your approval before any consequential step." if m.needs_approval \
                    else f" It's {m.state.lower()}."
                return {"text": f"I turned that into a governed Mission ({m.kind.replace('_', ' ')}).{tail}",
                        "topic": "Mission", "mission_id": m.mission_id,
                        "actions": [{"label": "Open Mission", "kind": "navigate", "ref": "missions"}]}
            except MissionGrantsNotConfigured as e:
                # said plainly instead of falling through: no mission was created, and the operator learns which setting to add
                return {"text": f"I can't turn that into a Mission here: this deployment has not configured the grants for Sidekick "
                                f"missions ({e.setting}). No Mission was created.", "topic": "Mission",
                        "mission_grants_setting": e.setting}
            except Exception:
                pass   # any runtime error → fall through to the curated KB / fallback, never a hard failure

    # Sidekick is also the stack's in-product expert: authoritative, curated answers about how
    # credentials are handled, where data is processed (local vs cloud), and how execution is
    # governed — so nobody has to read a manual. Consulted before the generic fallback.
    from agentic_os.stack_knowledge import answer_stack_question
    kb = answer_stack_question(text)
    if kb is not None:
        reply: Dict[str, Any] = {"text": kb.answer, "topic": kb.topic,
                "actions": [{"label": "Where this is enforced", "kind": "explain", "ref": kb.source}]}
        detail = getattr(kb, "detail", "")   # tiered topics (e.g. component explainers) carry a deeper tier
        if detail:
            reply["detail"] = detail
        return reply
    # No confident curated match. If a model is wired, answer STRICTLY GROUNDED on the KB corpus
    # (it may cover paraphrases and the long tail, but only from verified facts, and it declines to
    # the team when the facts don't cover the question). No model configured → generic fallback.
    kn = kn_first if context is not None else _knowledge_reply(context, text, ctx, provider)
    if kn is not None:
        return kn
    # The installed app sends a question to a model only through an endpoint the person authorized for it (agentic_os/model_egress.py); a configured
    # address (SIDEKICK_MODEL_BASE_URL) alone sends nothing. Hosted deployments keep their operator-configured model.
    assistant = context.model_assistant({"question"}) if context is not None else _get_sidekick_assistant()
    consult = assistant.consult(text, ctx) if assistant is not None else None
    if consult is not None and consult.status == "failed":
        # The model was asked and gave no usable answer: say so, why, and what to do. The generic text below is never shown as if a model had answered.
        return _model_failure_reply(consult, desktop=context is not None, context=context)
    if consult is not None and consult.status == "answered":
        ga = consult.answer
        if ga is not None:
            # A model only CHOSE which entry of the app's own built-in help answers; the text is that entry's, as the app wrote it (agentic_os/sidekick_assistant.py).
            # The model was given none of the installation's state and has no channel to say anything about it. What the app says about approvals is its own sentence
            # from the one reader, read now, after the model has answered (agentic_os/projects/app_state.py).
            # The app's sentence about approvals comes first only when the question is about what waits: any other question (how do I connect a model?) got a
            # line about approvals that nobody asked for (audit NEW-2). Which it is, is decided from the question's own words, not by the model.
            from agentic_os.knowledge import answer as _answer
            from agentic_os.projects import app_state
            if app_state.asks_about_state(text):
                sentence, state = app_state.statement(provider, zone=app_state.zone_of(ctx))
                reply: Dict[str, Any] = {"text": "\n".join([sentence, app_state.ONE_VOICE_HELP, "", ga.text]), "app_state": state}
            else:
                reply = {"text": "\n".join([app_state.HELP_PICKED, "", ga.text])}
            reply.update({"topic": ga.topic or "Sidekick", "grounded": False, "model_selected": True, "provenance": _answer.provenance("app_help"),
                          "model_selection": {"entries": list(ga.entry_ids)}, "model_context": _context_note(consult)})
            if ga.sources:
                reply["actions"] = [{"label": "Where this is enforced", "kind": "explain",
                                     "ref": ga.sources[0]}]
            return reply
    # Here the model was asked and chose no entry (said in the reply), or no model is set up for Sidekick (said too, with how to set one up).
    no_model = consult is None or consult.status == "no_model"
    if context is not None:
        out = _desktop_fallback(context, text, ctx, provider)
        return (_with_model_setup(out, desktop=True, why=_desktop_model_refusal(context), status=_desktop_model_status(context)) if no_model
                else _with_no_choice(out, consult))
    if provider is not None and not getattr(provider, "serves_fixtures", True) and runtime is None:
        # A deployment that serves real data and binds no Mission Runtime cannot turn anything into a Mission, and has no "connected apps" of the demo's: it offers nothing it cannot do.
        out = {"text": "I do not have an answer to that here, and no Mission Runtime is bound to this deployment to turn it into a Mission. I can answer how this deployment handles "
                       "credentials and your data. Nothing was guessed.", "topic": "Sidekick"}
    else:
        out = {"text": "I can turn that into a governed Mission across your connected apps. Want me to propose the steps? "
                       "You can also ask me how your credentials are handled or whether your data stays local."}
    return _with_model_setup(out, desktop=False) if no_model else _with_no_choice(out, consult)


# ── what Sidekick says about its model ───────────────────────────────────────────────────────────────────────────────────────────────
#: where the person sets up a model in the installed app (Settings, Models tab)
_MODELS_ACTION = {"label": "Open Settings", "kind": "navigate", "ref": "settings"}
#: what a hosted deployment's operator sets for Sidekick's model
_HOSTED_SETUP = ("an operator sets SIDEKICK_MODEL_BASE_URL (an OpenAI-compatible address), and SIDEKICK_MODEL_NAME, SIDEKICK_MODEL_API_KEY and "
                 "SIDEKICK_MODEL_CONTEXT_WINDOW where needed")


def _context_note(consult: Any) -> Dict[str, Any]:
    """How the model's prompt was made, for anyone who asks (no content: counts, identifiers and the window)."""
    d = getattr(consult, "detail", None) or {}
    return {k: d[k] for k in ("window", "budget", "shown", "omitted", "ranked_by", "estimated_prompt_tokens", "prompt_tokens") if k in d}


def _desktop_model_refusal(context: Any) -> str:
    try:
        d = context.egress.decide({"question"}, role="sidekick")
        return "" if d.permitted else str(d.reason or "")
    except Exception:  # noqa: BLE001
        return ""


def _desktop_model_status(context: Any) -> Dict[str, Any]:
    """The one model status every screen shows (B8-01, ModelEgress.model_status), or {} when it cannot be read."""
    try:
        return context.egress.model_status("sidekick")
    except Exception:  # noqa: BLE001
        return {}


def _with_model_setup(out: Dict[str, Any], *, desktop: bool, why: str = "", status: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """No model is set up for Sidekick: the answer came only from the app's own information, and this says how to add a model. A model the
    person selected that needs confirming again is said as such, never as "no model is set up" (B8-01)."""
    if desktop and (status or {}).get("problem") == "needs_consent":
        words = ("Sidekick's model cannot be used now, so this came only from the app's own information and nothing was sent to a model. "
                 + str(status.get("words") or ""))
        actions = list(out.get("actions") or [])
        if _MODELS_ACTION not in actions:
            actions.append(dict(_MODELS_ACTION))
        return {**out, "text": f"{out.get('text', '')}\n\n{words}".strip(), "actions": actions,
                "model_status": {"configured": True, "consulted": False, "problem": "needs_consent"}}
    if desktop:
        words = ("No model is set up for Sidekick's questions, so this came only from the app's own information and nothing was sent to a model"
                 + (f" ({why})" if why else "") + ". To ask a model, open Settings › Models and add one: an API key for a provider, or the address of a "
                 "model server on this computer or your network that speaks the OpenAI API. Test it there, and tick that it may receive questions.")
        actions = list(out.get("actions") or [])
        if _MODELS_ACTION not in actions:
            actions.append(dict(_MODELS_ACTION))
        return {**out, "text": f"{out.get('text', '')}\n\n{words}".strip(), "actions": actions, "model_status": {"configured": False}}
    words = f"No model is configured for Sidekick on this deployment, so nothing was sent to a model; {_HOSTED_SETUP}."
    return {**out, "text": f"{out.get('text', '')}\n\n{words}".strip(), "model_status": {"configured": False}}


def _with_no_choice(out: Dict[str, Any], consult: Any) -> Dict[str, Any]:
    """The model answered and chose none of the help entries it was shown: the reply says so, and is not presented as the model's."""
    return {**out, "model_selected": False, "model_status": {"configured": True, "consulted": True, "chose": []}, "model_context": _context_note(consult)}


#: per failure reason: what happened, and what the person can do (the installed app; a hosted deployment names its operator's settings instead)
_FAILURE_WORDS: Dict[str, Tuple[str, str]] = {
    "unreachable": ("Sidekick could not reach its model at the configured address.",
                    "Check that the model server is running (for a server on this computer or your network) or that this computer can reach the provider, then ask again."),
    "timeout": ("The model did not answer in time.",
                "Ask again. A large local model may need longer: AGENTIC_OS_MODEL_TIMEOUT sets the wait in seconds."),
    "credentials": ("The model provider refused the key.",
                    "Enter a valid key for this provider and test it, then ask again."),
    # said by the key's state when the status can be read (_model_failure_reply): never the words of a closed store for a missing key, nor the reverse
    "key_unavailable": ("The key kept for the model could not be used, so nothing was sent to it.",
                        "Open Settings › Models to see why, then ask again."),
    "https_required": ("A key is sent only over https:// to an address outside this computer and its private network, so nothing was sent to "
                       "the model.", "Use the https:// address of that server in Settings › Models, then ask again."),
    "model_not_found": ("The model address answered, but not for the model that is set.",
                        "Choose a model the server lists (List models) and test it."),
    "rate_limited": ("The model provider is limiting requests right now.",
                     "Ask again in a moment, or check the limits of your plan with the provider."),
    "server_error": ("The model server failed while answering.",
                     "Ask again; if it keeps failing, check the model server's log or choose another model."),
    "refused": ("The model server refused the request.",
                "Test the model; if the test passes, choose another model."),
    "context_too_small": ("The model's context window is too small for the question and even the most relevant help entry.",
                          "Give the model a larger context (llama.cpp -c, Ollama num_ctx, LM Studio's context length) or choose a model with a larger window."),
    "unusable_reply": ("The model answered, but its reply could not be used.",
                       "Ask again, or choose another model. Nothing was guessed."),
}


def _selected_endpoint(context: Any, status: Dict[str, Any]) -> Any:
    """The selected endpoint's saved row (no key), or None."""
    try:
        return context.egress.find(str(status.get("selected") or ""))
    except Exception:  # noqa: BLE001
        return None


def _model_failure_reply(consult: Any, *, desktop: bool, context: Any = None) -> Dict[str, Any]:
    """Sidekick asked its model and got no usable answer: what failed, in plain words, and how to recover. Nothing else is said in its place."""
    reason = str(getattr(consult, "reason", "") or "unusable_reply")
    what, fix = _FAILURE_WORDS.get(reason, _FAILURE_WORDS["unusable_reply"])
    if reason == "https_required" and context is not None:
        # the status's remedy: the https:// address, or the address without its key for a server that needs none (B8-01 N-A1)
        status = _desktop_model_status(context)
        if status.get("problem") == "https_required" and status.get("remedy"):
            fix = f"{status['remedy']} Then ask again."
    if reason in ("key_unavailable", "credentials") and context is not None:
        # a closed credential store is not a missing key (B8-01): its advice is the store's remedy, never "enter the key again"; a missing key
        # says it is missing, never that it "cannot be read" (N3); and a 401 to a request sent without any key is not a refused key (N4)
        status = _desktop_model_status(context)
        sel = (status.get("endpoints") or {}).get(str(status.get("selected") or "")) or {}
        if reason == "key_unavailable" and status.get("problem") == "key_inaccessible":
            what = "The key kept for the model cannot be read now: the app's credential store is not open."
            # true also when the app's item in the computer's secret store is missing or replaced (B8-01 N-D2): never "nothing needs to be entered"
            fix = (str(status.get("remedy") or "") + " The key is not removed: once the app's credential store opens again, it is used without "
                   "being entered again. Then ask again.").strip()
        elif reason == "key_unavailable" and status.get("problem") == "key_missing":
            a = _selected_endpoint(context, status)
            if a is not None and a.key_env and not a.key_stored:
                # its key is to come from a variable that is not set: nothing was sent, and the variable is named (B8-01 F1)
                what = f"The model's key is missing: the variable {a.key_env} is not set for this app, so nothing was sent to it."
                fix = context.egress.env_key_remedy(where="Settings › Models", then="test it there, then ask again")
            else:
                what = "The key kept for the model is missing, so nothing was sent to it."
                fix = (str(status.get("remedy") or "") + " Test it there, then ask again.").strip()
        elif reason == "credentials" and sel.get("key") == "none_needed":
            what = "The model server asks for a key."
            from agentic_os.model_egress import KEY_ONLY_OVER_HTTPS, key_may_travel
            a = _selected_endpoint(context, status)
            if a is not None and not key_may_travel(a.url):
                # a key typed for this address would be refused (plain http:// outside this computer's network): only its https:// one (B8-01 N-A3)
                fix = f"None is saved for it, so none was sent. {KEY_ONLY_OVER_HTTPS} Use that address in Settings › Models and test it, then ask again."
            else:
                fix = "None is saved for it, so none was sent: enter its key in Settings › Models and test it, then ask again."
        elif reason == "credentials" and sel.get("key") == "missing":
            what = "The model server asks for a key."
            fix = (str(status.get("words") or "") + " " + str(status.get("remedy") or "") + " Then ask again.").strip()
    d = getattr(consult, "detail", None) or {}
    bits = []
    if d.get("http_status"):
        bits.append(f"HTTP {int(d['http_status'])}")
    if reason == "context_too_small" and d.get("window"):
        bits.append(f"window {int(d['window'])} tokens" + (f", about {int(d['needed'])} needed" if d.get("needed") else ""))
    what = what[:-1] + f" ({', '.join(bits)})." if bits else what
    where = "Settings › Models" if desktop else f"the deployment's Sidekick model settings ({_HOSTED_SETUP})"
    text = f"{what} {fix} You can check the model in {where}. No answer was made up in its place."
    out: Dict[str, Any] = {"text": text, "topic": "Model", "model_status": {"configured": True, "consulted": True, "failed": reason},
                           "model_error": {"reason": reason, **{k: d[k] for k in ("http_status", "window", "needed") if k in d}}}
    if desktop:
        out["actions"] = [dict(_MODELS_ACTION)]
    return out


def _desktop_fallback(context: Any, text: str, ctx: Dict[str, Any], provider: Any) -> Dict[str, Any]:
    """What the installed app says when nothing it can read answers the question: what it looked in and what it did not, never an invented answer."""
    authority = context.authority()
    pid = str(ctx.get("project") or "main")
    registered = False
    if authority is not None:
        from agentic_os.knowledge import search
        registered = search.has_sources(authority, pid)
    lost, words = _unreadable_folders(context, ctx, provider)      # registered, but the app cannot read them now: never "no folder is registered"
    if registered:
        return {"text": "I searched the documents you registered and found no passage about that, and I have no other source for it here. Nothing was guessed. "
                        "Ask \"what can I ask?\" to see what else I can answer." + ("\n\n" + "\n".join(words) if words else ""), "topic": "Sidekick",
                **({"unreadable_folders": lost} if lost else {})}
    if lost:
        return {"text": "\n".join(["I could not look in the documents you registered."] + words), "topic": "Your documents", "citations": [],
                "unreadable_folders": lost}
    places = []
    try:
        places = [p for p in (context.store.locations() or [])]
    except Exception:  # noqa: BLE001
        places = []
    if places:
        return {"text": "No folder is registered in this session, so I cannot read your documents. Register one again in Your context, under Your folders "
                        "(access to a folder is never remembered; the place is).", "topic": "Your documents",
                "actions": [{"label": "Your folders", "kind": "navigate", "ref": "context"}]}
    return {"text": NOTHING_MATCHED, "topic": "Sidekick", "help": [q["question"] for q in _setup_questions()]}


#: What Sidekick says when nothing it can read answers a question: that it did not guess, and what it CAN answer (audit NEW-2: it used to
#: name three abilities and stop there, and with a model authorized it answered with a line about approvals instead).
NOTHING_MATCHED = ("I do not have an answer to that here. Nothing was guessed. I can answer: how to set up a model, connect an app, connect an "
                   "AI agent, and install the app or the community suite; how your keys and your data are kept, and what may reach a model; "
                   "what needs you (ask \"what needs me?\"); and questions about the documents in the folders you register, with the passages "
                   "they come from. Ask \"what can I ask?\" for the whole list.")


def _setup_questions() -> List[Dict[str, Any]]:
    from agentic_os.stack_knowledge import help_questions
    return [q for q in help_questions() if q["topic"] == "Getting started"][:6]


class _TodayApproveReq(BaseModel):
    payload_digest: str
    targets: Optional[List[str]] = None
    identity_id: Optional[str] = None


class _CaptureReq(BaseModel):
    content: str
    source: str = "manual"
    observed_at: Optional[float] = None
    attachments: List[Any] = []
    # the person's own clock, as their browser reports it (agentic_os.local_time): an IANA zone name and the offset east of UTC in minutes
    tz: Optional[str] = Field(default=None, max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+)*$")
    tz_offset_minutes: Optional[int] = Field(default=None, ge=-840, le=840)


class _CaptureResolveReq(BaseModel):
    case_id: str


class _TodayBatchReq(BaseModel):
    action: str
    item_ids: List[str]
    seconds: Optional[float] = None
    assignee: Optional[str] = None
    category: Optional[str] = None


class _TodayUndoReq(BaseModel):
    token: str


class _TodayAckReq(BaseModel):
    keys: List[str]


class _TodayPrefsReq(BaseModel):
    enabled: Optional[bool] = None
    quiet_start: Optional[int] = None
    quiet_end: Optional[int] = None
    tz_offset_minutes: Optional[int] = None
    clear_quiet: bool = False


class _TodaySnoozeReq(BaseModel):
    seconds: float


class _SidekickReq(BaseModel):
    ctx: Dict[str, Any] = {}
    text: str = ""


class OutcomeRejected(Exception):
    """An authoritative outcome write that fails validation/receipt resolution (maps to an HTTP 4xx)."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


class _OutcomeReq(BaseModel):
    source_app: str = Field(default="", max_length=256)
    action_kind: str = Field(default="", max_length=256)
    candidate_id: str = Field(default="", max_length=256)
    observed_reward: Optional[float] = None
    reward_dimensions: Dict[str, float] = {}
    attribution_confidence: Optional[float] = None   # authoritative path: REQUIRED, within [0, 1]
    delay: float = 0.0               # SECONDS between the action and the outcome
    # authoritative (operator) path only — requires a bearer token AND an executed-intervention receipt:
    authoritative: bool = False
    intervention_id: str = Field(default="", max_length=256)        # a.k.a. decision_ref
    decision_ref: str = Field(default="", max_length=256)
    execution_ref: str = Field(default="", max_length=256)
    mission_id: str = Field(default="", max_length=256)
    idempotency_key: str = Field(default="", max_length=128)
    tenant_id: Optional[str] = Field(default=None, max_length=128)


class DemoOutcomeSandbox:
    """In-memory, bounded, TTL'd store for SYNTHETIC outcomes from anonymous callers (namespace ``demo``).
    It holds plain dict records (never OutcomeEvents), is never persisted, and has no reader in the
    promotion / correlation / export paths. Bounds: per session, per ``group`` (client IP), sessions, and a
    GLOBAL event budget, so a caller cannot widen its allowance by rotating the session header."""
    NAMESPACE = "demo"

    def __init__(self, *, cap_per_session: int = 50, max_sessions: int = 500, ttl_seconds: float = 900.0,
                 cap_per_group: int = 100, global_cap: int = 5000, clock=None) -> None:
        import time as _t
        self.cap, self.max_sessions, self.ttl = cap_per_session, max_sessions, ttl_seconds
        self.cap_per_group, self.global_cap = cap_per_group, global_cap
        self._clock = clock or _t.time
        self._sessions: Dict[str, List[dict]] = {}
        self._group: Dict[str, str] = {}
        import threading
        self._lock = threading.Lock()

    def _expire(self) -> None:
        now = self._clock()
        for sid in [k for k, v in self._sessions.items() if not v or now - v[-1]["ts"] > self.ttl]:
            del self._sessions[sid]
            self._group.pop(sid, None)

    def add(self, session: str, record: dict, group: str = "") -> dict:
        with self._lock:
            self._expire()
            # graceful degradation: when sessions / the global budget are exhausted evict the OLDEST other
            # sessions instead of refusing everyone, so one client cannot disable the sandbox for all.
            while ((session not in self._sessions and len(self._sessions) >= self.max_sessions)
                   or sum(len(v) for v in self._sessions.values()) >= self.global_cap):
                others = [k for k in self._sessions if k != session]
                if not others:
                    return {"stored": False, "reason": "demo capacity reached"}
                oldest = min(others, key=lambda k: self._sessions[k][-1]["ts"] if self._sessions[k] else 0)
                del self._sessions[oldest]
                self._group.pop(oldest, None)
            if group and sum(len(v) for k, v in self._sessions.items()
                             if self._group.get(k) == group) >= self.cap_per_group:
                return {"stored": False, "reason": f"demo cap of {self.cap_per_group} events per client reached"}
            evs = self._sessions.setdefault(session, [])
            self._group[session] = group
            if len(evs) >= self.cap:
                return {"stored": False, "reason": f"demo cap of {self.cap} events per session reached"}
            evs.append({**record, "ts": self._clock(), "demo": True, "simulated": True,
                        "namespace": self.NAMESPACE})
            return {"stored": True, "count": len(evs)}

    def events(self, session: str) -> List[dict]:
        with self._lock:
            self._expire()
            return [dict(e) for e in self._sessions.get(session, [])]


class _ProposeSourcesReq(BaseModel):
    project_id: str = "customer-ops"
    text: str = ""


class _ConfirmSourcesReq(BaseModel):
    project_id: str = "customer-ops"
    sources: List[Dict[str, Any]] = []
    confirmed_by: str = ""


def _mount_mcp_server(app: "FastAPI", gateway: Any, verifier: Any) -> None:
    """A real MCP server over the gateway, mounted beside the REST routes: same registry, same governed path, same
    tokens. Asked for and unavailable stops startup: a deployment that believes it serves MCP must not silently not."""
    import contextlib
    import os
    from agentic_os.agent_gateway import build_fastmcp_server
    try:
        server = build_fastmcp_server(gateway, verifier)
    except ImportError as exc:
        raise RuntimeError("AGENT_GATEWAY_MCP is set but the optional MCP server is not installed: pip install 'agentic-os[mcp]'") from exc
    options: Dict[str, Any] = {"path": "/"}
    hosts = [h.strip() for h in os.environ.get("AGENT_GATEWAY_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if hosts:                                              # the names this server is reached by (DNS-rebinding protection)
        options["allowed_hosts"] = hosts
    mcp_app = server.http_app(**options)
    app.mount("/api/agent-gateway/mcp-server", mcp_app)
    outer = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def _lifespan(a):
        async with mcp_app.lifespan(a):                    # the MCP session manager runs for as long as the app does
            async with outer(a) as state:
                yield state
    app.router.lifespan_context = _lifespan
    app.state.agent_gateway_mcp_server = True


def _approvals_public_base() -> str:
    """The address a person opens this Projects at: ``PROJECTS_PUBLIC_URL``, else the OAuth issuer (the same public base)."""
    import os
    return (os.environ.get("PROJECTS_PUBLIC_URL", "").strip() or os.environ.get("AGENTIC_OS_OAUTH_ISSUER", "").strip()).rstrip("/")


def _approval_link(source: str, record_id: str) -> str:
    """The deep link to one approval card. Without a public address it is the path under this deployment."""
    import os
    from agentic_os.projects.approval_pages import link
    return link(_approvals_public_base() or os.environ.get("PROJECTS_BASE_PATH", "").strip().rstrip("/"), source, record_id)


def _proposals(app: "FastAPI") -> Any:
    """Who proposed each product record, kept beside the governed writes when those have a state directory."""
    import os
    if getattr(app.state, "approval_proposals", None) is None:
        from agentic_os.projects.approval_center import Proposals
        directory = os.environ.get("AGENTIC_OS_WRITES_DIR", "").strip()
        app.state.approval_proposals = Proposals(os.path.join(directory, "proposals.sqlite") if directory else None)
    return app.state.approval_proposals


def _pending_for_local_person(pending: Any) -> Callable[[], Any]:
    """What waits for the person at the installed app, through the one reader: for the local owner's live session and nobody else. A request
    that is not that person (no session, an agent's token) is ``forbidden``: it is told it cannot see them, and none of them is counted for it."""
    from agentic_os.desktop_sources import current_session
    from agentic_os.products.principal import LOCAL_OWNER, current_principal
    from agentic_os.projects.approval_center import Person

    def view() -> Any:
        session = current_session.get()
        if current_principal("") != LOCAL_OWNER or session is None:
            return pending.read(None)
        return pending.read(Person(LOCAL_OWNER), session=session)
    return view


def _pending_for_signed_in_person(pages: Any, prov: Any, writes: Any) -> Callable[[], Any]:
    """What waits for the person making this request on a hosted server: the same list, for the same person, as the approval pages and
    ``/api/writes`` show them. The person is who the request's own credential names, else who is signed in on the approval pages, else the
    declared single owner. Anyone else, and an agent on the gateway, is told that it cannot be told here: nothing is counted for them."""
    from agentic_os.products import principal
    from agentic_os.projects.approval_center import Person
    from agentic_os.projects.pending import PendingDecisions, unsupported
    reader = PendingDecisions(pages.center, health=writes.records_problem if writes is not None else (lambda: ""), keep=False)

    def person() -> Optional[str]:
        scope = principal.current_request()
        if scope is None or "/api/agent-gateway/" in scope.get("path", ""):
            return None
        headers = [k.lower() for k, _v in scope.get("headers", [])]
        signed_in = pages.principal_of(scope) if b"authorization" not in headers else None
        hub = getattr(prov, "products_hub", None)
        return signed_in or principal.current_principal(hub.registry.single_owner if hub is not None else "")

    def view() -> Any:
        who = person()
        if who:
            return reader.read(Person(who))
        return unsupported(f"you are not signed in: sign in at {((principal.current_request() or {}).get('root_path') or '').rstrip('/')}/approvals to see what waits for you")
    return view


def _authorization_epoch() -> str:
    """What the person's connected agents and their grants are right now, as one string: it changes when an agent is connected, revoked or
    given other grants, so what the pending reader kept from before is not shown after."""
    import hashlib
    from agentic_os.local_agents import LocalAgentStore
    store = LocalAgentStore.from_env()
    rows = sorted((r.id, r.revoked_at is not None, tuple(sorted(r.grants))) for r in (store.list() if store is not None else []))
    return hashlib.sha256(repr(rows).encode()).hexdigest()


def mount_approvals(app: "FastAPI", prov: "ProjectionProvider") -> Dict[str, Any]:
    """The sign-in and approval pages, wherever something here can await a person: governed writes, a registered product,
    or an agent asking for access (OAuth consent). Returns their route policies ({} when there is nothing to decide here)."""
    writes, hub = getattr(app.state, "governed_writes", None), getattr(prov, "products_hub", None)
    if writes is None and hub is None and getattr(app.state, "oauth_gateway", None) is None:
        return {}
    from agentic_os.projects.approval_center import ApprovalCenter
    from agentic_os.projects.approval_pages import ApprovalPages
    labels = getattr(app.state, "agent_label", None)
    center = ApprovalCenter(writes=writes, hub=hub, proposals=_proposals(app), agent_label=labels or (lambda principal: ""))
    extensions = []
    store = getattr(app.state, "app_store", None)
    if store is not None and writes is not None:
        from agentic_os.projects import app_pages
        extensions.append(lambda pages_, app_: app_pages.mount(pages_, app_, store, writes))
    pages = ApprovalPages(center, public_base=_approvals_public_base(), extensions=extensions)
    app.state.approval_pages = pages
    return pages.mount(app)


class _RemoveSourceReq(BaseModel):
    project_id: str = "customer-ops"
    source_id: str = ""


def mount_agent_gateway(app: "FastAPI", prov: "ProjectionProvider") -> bool:
    """Expose a read-only, governed slice of this deployment to external agents over MCP + REST
    (the Governed Agent Gateway). Opt-in: does nothing unless ``AGENT_GATEWAY_TOKEN`` is set — the
    static bearer an external client presents (fine for a read-only surface over sample/scoped data;
    production wires the OAuth 2.1 + PKCE AuthorizationServer instead). Returns True if mounted.

    The bearer is compared in constant time (``hmac.compare_digest``). Every holder is the same read-only
    principal in tenant ``demo``. Audit records are kept in memory (lost on restart) unless
    ``AGENT_GATEWAY_AUDIT_PATH`` names a file: then each call is appended to that hash-chained JSONL event
    log (``EventStoreAuditSink``), and a path that cannot be written stops startup.

    PER-AGENT TOKENS (``AGENT_GATEWAY_AGENTS_FILE``, see ``agent_gateway/agent_tokens.py``): each agent has its own
    token, read grants, expiry and revocation, and the audit names it. With the file set the gateway is mounted even
    without the shared bearer. Prefer it; the shared bearer remains for the single-agent, sample-data case.

    ``POST /api/agent-gateway/mcp`` below is MCP-SHAPED, not the MCP protocol (no ``initialize``, no JSON-RPC). With
    ``AGENT_GATEWAY_MCP=1`` and the ``mcp`` extra installed, a real MCP Streamable-HTTP server over the SAME gateway is
    served at ``/api/agent-gateway/mcp-server/`` for standard MCP clients.

    On a deployment with tenants (``AGENTIC_OS_TENANT_LIMITS``) every read is limited to what the caller's tenant is
    granted (``agent_gateway/scope.py``). ``dashboards.read`` belongs to per-agent tokens that name it; the shared bearer
    never has it.

    Wired: the reads (projects/missions/sources/dashboards, application records) and, for agents with their own identity
    and a named grant, product tools and PROPOSALS (Edge Sentinel, test runs, ERP/support/CRM writes). Every call runs the
    one governed path with PolicyEgressEngine on the way out. Nothing here decides: a person approves in Projects or in the
    product. Mission delegation and the sandbox are intentionally NOT exposed on this surface.
    """
    import hmac
    import json
    import logging
    import os
    from agentic_os.local_agents import LocalAgentStore
    token = os.environ.get("AGENT_GATEWAY_TOKEN", "").strip()
    # A locally installed app mounts the gateway for the agents its user has connected (agentic_os/local_agents.py): each has its own
    # token and its own grants, read from the store on every call, so a revocation holds from the next request. With no agent
    # connected the routes exist and admit nobody.
    local_agents = LocalAgentStore.from_env()
    agents_file = os.environ.get("AGENT_GATEWAY_AGENTS_FILE", "").strip()
    from agentic_os.agent_gateway import oauth_http
    oauth = oauth_http.from_env(audit=lambda event: logging.getLogger("agentic_os.agent_gateway.oauth").info("%s", json.dumps(event, default=str)))
    if not token and not agents_file and oauth is None and local_agents is None:
        return False
    token_bytes = token.encode("utf-8")
    from agentic_os.agent_gateway.agent_tokens import AgentTokenStore
    agents = AgentTokenStore(agents_file) if agents_file else None
    # Customers' agents acting under a delegation (agent_gateway/delegation.py): only where durable authority is configured too. The
    # service is built below, on the gateway's own authority store and ledger; the closures here read it at call time.
    delegations = None
    delegations_db = (os.environ.get("AGENT_GATEWAY_DELEGATIONS_DB", "").strip()
                      if os.environ.get("AGENTIC_OS_AUTHORITY_DB", "").strip() else "")
    from fastapi import Body, Header, HTTPException
    from agentic_os.overlays import Principal
    from agentic_os.agent_gateway import (
        AgentGateway, GatewayPrincipal, InMemoryAuditSink, MCPEndpoint, McpGatewayBridge,
        PolicyEgressEngine, RestGatewayAdapter, build_read_registry)
    from agentic_os.agent_gateway.auth import GatewayAuthError

    default_pid = (prov.projects() or [{"id": "customer-ops"}])[0].get("id", "customer-ops")
    _GRANTS = {"projects.read", "missions.read", "sources.read"} | ({"dashboards.read", "knowledge.read"} if local_agents is not None else set())
    _SHARED_GRANTS = _GRANTS - {"dashboards.read", "knowledge.read"}          # the shared bearer never reads the dashboards or a person's documents
    _LOCAL_GRANTS = set(_GRANTS)             # an installed app's own agents: also what its screen may give, once known (below)
    # the installed app: its own screen, behind the local session, is where a person connects agents and decides
    desktop_ui = bool(getattr(app.state, "desktop_ui", False))
    writes_link = ((lambda rid: f"/#/approvals/writes:{rid}") if desktop_ui else (lambda rid: _approval_link("writes", rid)))

    def _writer_authority_key(requester: str) -> str:
        """Where a requester's stored authority is, named as the gateway names it."""
        from agentic_os.agent_gateway.agent_tokens import envelope_key_for_requester
        if local_agents is not None and any(r.id == requester for r in local_agents.list()):
            from agentic_os.local_agents import envelope_key as local_envelope_key
            return local_envelope_key(requester)
        return envelope_key_for_requester(requester)

    class _Projections:
        def projects(self): return prov.projects()
        def overview(self, pid): return _agent_overview(prov.overview(pid or default_pid))

    class _Missions:
        def list(self): return prov.missions(default_pid)
        def get(self, mid): return prov.mission_detail(default_pid, mid)
        def explain(self, mid): return prov.mission_detail(default_pid, mid)
        def pending_approvals(self): return prov.attention(default_pid)

    class _Sources:
        """``sources.search`` finds REFERENCES (a source's name and place), never content: content passages are ``knowledge.search``, behind its own
        grant. The query narrows by the words of a source's name, kind and location. A connected agent calls with its bearer token and has NO session,
        so it is shown, besides what the deployment itself lists, only the sources the PERSON authorized for THIS agent (``agent_projections``): none
        by default, and each authorization ends with the registration it was made for. A call that carries a session sees that session's
        registrations and no one else's (tests/test_desktop_sources_revocation.py, tests/test_agent_source_authorization.py pin it)."""
        def search(self, query, limit=10, agent=""):
            rows = list(prov.sources(default_pid))
            desktop = getattr(app.state, "desktop_sources", None)
            if desktop is not None:
                from agentic_os.desktop_sources import current_session
                if current_session.get() is None:
                    seen = {r.get("source_id") for r in rows}
                    rows += [r for r in desktop.agent_projections(default_pid, agent) if r.get("source_id") not in seen]
            return filter_source_references(rows, query)[: max(0, min(int(limit), 50))]

    class _Knowledge:
        """Passages of the documents the person authorized for THIS agent, for a connected agent that holds knowledge.read (agentic_os/knowledge/search.py)."""
        NONE_AUTHORIZED = "no source is authorized for this agent; the person chooses which of their sources an agent may read, in the app"

        OFF = "answers from the person's documents are turned off on this installation"

        def search(self, query, limit=4, agent=""):
            """Passages, each line with the status of the contract fact it states, and the resolved facts, over THIS agent's reader scope
            (the registrations the person authorized for it): agentic_os/knowledge/facts.py, rendered by facts_render. A value later documents
            replaced is marked, never presented as current; lines of an incompletely read contract are withheld."""
            empty = {"passages": [], "facts": [], "contract_facts": None, "resolution": None, "verdict": None}
            desktop = getattr(app.state, "desktop_sources", None)
            if desktop is None:
                return empty
            from agentic_os.knowledge import facts as _facts
            from agentic_os.knowledge import facts_render as _render
            from agentic_os.knowledge import search as _ks
            passages = _ks.search_as_agent(desktop, default_pid, query, agent, k=int(limit))
            if not passages or not _facts.document_answers_enabled():
                return empty
            from agentic_os.knowledge import coverage as _coverage
            scope = _coverage.agent_scope(desktop, default_pid, agent)
            readable = scope.readable
            _res, rendered = _render.resolve_and_render(desktop.indexer, readable, query, passages, scope=scope)
            judged = getattr(_res, "judgement", None) if _res is not None else None
            out = {"passages": rendered.citations, "facts": rendered.fact_lines, "contract_facts": rendered.summary(),
                   "resolution": rendered.resolution(), "verdict": rendered.verdict()}
            if rendered.all_withheld:                       # passages matched but none may be shown: say so, distinct from "nothing matched"
                reason = rendered.unavailable or "incomplete"
                w = {"reason": reason, "words": _facts.FactsUnavailable.WORDS.get(reason, "the figures could not be checked"),
                     "recovery": _facts.FactsUnavailable.RECOVERY.get(reason, "")}
                unread = _facts.unread_in(desktop.indexer, readable) if reason == "not_indexed" else []
                if unread:
                    w["unread"], w["recovery"], w["quoted"] = unread, " ".join(_facts.unread_sentences(unread, quoted=False)[len(unread):]), []
                elif judged is not None and judged.parts and reason == "not_indexed":
                    w["recovery"], w["quoted"] = " ".join(p.message for p in judged.parts if p.message) or w["recovery"], []
                out["withheld"] = w
            elif rendered.facts_withheld_for or (judged is not None and judged.withheld):
                # owner decision D6: quoted from the folders read in full; a folder with a part that was not read is not quoted, and each
                # figure that what was not read may bear on is withheld (coverage.py); a figure it demonstrably cannot bear on is shown
                unread = _facts.unread_in(desktop.indexer, readable)
                labels = {f["fact_ref"]: f["slot"] for f in rendered.facts}
                out["withheld"] = {"reason": "not_indexed", "scope": "folders_with_unread_parts_and_the_figures_they_may_bear_on",
                                   "words": _facts.FactsUnavailable.WORDS["not_indexed"], "unread": unread,
                                   "quoted": _quoted_sources(rendered.citations),
                                   "recovery": " ".join(_coverage.sentences(judged, labels, _coverage.searched(desktop.indexer, readable, rendered.facts_withheld_for))
                                                        + _coverage.not_searched(judged)) if judged is not None else ""}
            if rendered.coverage:
                out["coverage"] = rendered.coverage
            return out

        def note(self, agent=""):
            desktop = getattr(app.state, "desktop_sources", None)
            if desktop is not None and not desktop.agent_projections(default_pid, agent):
                return self.NONE_AUTHORIZED
            from agentic_os.knowledge import facts as _facts
            return "" if _facts.document_answers_enabled() else self.OFF

    class _StaticVerifier:
        """Maps the configured bearer to a read-only principal, or a connected local agent's token to that agent; anything else →
        None (deny)."""
        def verify(self, t):
            if delegations is not None and isinstance(t, str) and t.startswith("cdg_"):
                return delegations.verify(t)               # a customer's agent: its live grant, or nobody
            if agents is not None:
                own = agents.verify(t)
                if own is not None:
                    return own
            if oauth is not None:
                connected = oauth.verify(t)
                if connected is not None:
                    return connected
            if token and t and hmac.compare_digest(t.encode("utf-8"), token_bytes):
                return GatewayPrincipal(Principal("external-agent", "service", (), "demo"),
                                        client_id="external-agent", workspace="demo",
                                        scopes=tuple(_SHARED_GRANTS))
            if local_agents is not None and t:
                rec = local_agents.verify(t)
                if rec is not None:
                    held = tuple(g for g in rec.grants if g in _LOCAL_GRANTS)
                    gone = getattr(app.state, "desktop_sources", None)
                    if gone is not None:                  # what the person let this agent read stands only under the grants it had then
                        gone.sync_agent(rec.id, tuple(rec.grants))
                    # the person's explicit knowledge.read IS the egress decision for their own documents: without it the engine would redact them
                    return GatewayPrincipal(Principal(rec.id, "service", (), "local"), client_id=rec.id, workspace="local",
                                            scopes=held + (("egress:customer",) if "knowledge.read" in held else ()))
            return None

    def _is_local_agent(pid: str) -> bool:
        return local_agents is not None and any(r.id == pid and r.active for r in local_agents.list())

    class _Dashboards:
        """The dashboards the app builds, read for an agent that was granted ``dashboards.read`` by name: the figures and their
        sources, never the records behind a number. They are built with the access of the AGENT'S TENANT, exactly as for that
        tenant's own sign-in, so one tenant's agent cannot count another's records. Money needs the financial-data grant on
        BOTH the agent and its tenant (``agentic_os/financial_access.py``)."""
        @staticmethod
        def _access(svc, principal):
            from agentic_os.agent_gateway.scope import tenant_is_current
            if _is_local_agent(principal.principal.id):
                # an agent the user connected in the installed app, granted dashboards.read by name: the installation's owner is
                # the person it reads for. Money still needs the financial grant, which a local agent is never given.
                if "dashboards.read" not in local_agents.grants_of(principal.principal.id):
                    return None
                acc = svc.access("local-owner")
            else:
                if not (principal.principal.id.startswith("agent:") and tenant_is_current(principal.tenant)):
                    return None
                acc = svc.access(f"requester:{principal.tenant}")
                if acc.basis == "deployment":
                    return None                                        # never the unscoped fallback
            from dataclasses import replace
            from agentic_os import financial_access as fa
            tenant_holds = None if acc.grant.financial is None else frozenset(fa.name_of(s) for s in acc.grant.financial)
            held = fa.both(tenant_holds, fa.covered(principal.scopes, svc.config.synthetic_sources()))
            return replace(acc, grant=replace(acc.grant, financial=None if held is None else tuple(sorted(held))))

        def catalog(self, principal):
            svc = getattr(prov, "dashboards_service", None)
            acc = self._access(svc, principal) if svc is not None else None
            if acc is None:
                return {"dashboards": [], "not_connected": [], "projects": []}
            c = svc.catalog(acc)
            return {"dashboards": c["dashboards"], "projects": c.get("projects", []),
                    "needs_financial_grant": c.get("needs_financial_grant", []),
                    "not_connected": [{k: d.get(k) for k in ("id", "title", "why")} for d in c["not_connected"]]}

        def get(self, principal, dashboard_id, days=30, project=""):
            from agentic_os.dashboards.contracts import Filters
            from agentic_os.dashboards.service import Forbidden, NeedsFinancialGrant, NotFound
            svc = getattr(prov, "dashboards_service", None)
            if svc is None:
                return {"error": "the dashboards are not available in this build"}
            acc = self._access(svc, principal)
            if acc is None or (acc.grant.sources is not None and not acc.grant.sources):
                return {"error": "not permitted"}
            try:
                return svc.build(dashboard_id, Filters(project=project, days=max(1, min(366, int(days)))), acc).to_dict()
            except NotFound:
                return {"error": "no such dashboard or project"}
            except NeedsFinancialGrant as e:
                return {"error": str(e)}
            except Forbidden:
                return {"error": "not permitted"}

    from agentic_os.agent_gateway.scope import tenant_project_scope
    registry = build_read_registry(projections=_Projections(), missions=_Missions(), sources=_Sources(),
                                   dashboards=_Dashboards() if (agents is not None or oauth is not None or local_agents is not None) else None,
                                   knowledge=_Knowledge() if local_agents is not None else None,
                                   scope=tenant_project_scope)
    hub = getattr(prov, "products_hub", None)
    if hub is not None and (agents is not None or oauth is not None):
        # the integrated products' tools, for agents with their own identity only; each behind a named grant
        from agentic_os.agent_gateway import product_capabilities
        from agentic_os.products.tools import ProductTools
        product_capabilities.register(registry, ProductTools(hub), proposals=_proposals(app),
                                      approval_url=_approval_link)
    app_writers, app_writes = {}, None
    if agents is not None or oauth is not None or (local_agents is not None and desktop_ui):
        # ERP, support and CRM: lookups behind named grants; proposals only where a state directory is configured, and each
        # one waits in the Mission Runtime's gate for a person (agentic_os.governed_writes). The installed app's own agents
        # count only where its screen exists to decide.
        from agentic_os.agent_gateway import app_record_capabilities
        from agentic_os.governed_writes.apps import writers_from_env
        app_writers = writers_from_env()
        # portable application definitions (agentic_os.app_definitions): off unless asked for, and their state lives with
        # the governed writes, which is also where installing one is decided
        app_store = None
        _apps_dir = os.environ.get("AGENTIC_OS_WRITES_DIR", "").strip()
        if _apps_dir and os.environ.get("AGENTIC_OS_APPS", "").strip() == "1":
            from agentic_os.app_definitions import AppStore
            app_store = AppStore(_apps_dir, catalog=lambda: {m.name: m for m in registry.all()})
            if desktop_ui:                                   # the one person here, and the agents they connect, see all of their own
                from agentic_os.projects.owner_apps import OwnerApps
                app_store = OwnerApps(app_store)
            app_writers = {**app_writers, "apps": app_store}
        app.state.app_store = app_store
        from agentic_os import app_gate as _app_gate
        if app_writers and _app_gate.permissions_requested():
            # permissions were requested: this plane joins them like an app (it refuses to start if the gate cannot be
            # installed), and the request is made visible so enterprise permissions judge the person who approves
            from agentic_os.governed_writes.authorization import APP as _WRITES_APP
            _app_gate.install_gate(_WRITES_APP)
            app.add_middleware(_app_gate.RequestContext)
        writes_dir = os.environ.get("AGENTIC_OS_WRITES_DIR", "").strip()
        if writes_dir and (app_writers or desktop_ui):        # the installed app: also the apps the person connects there
            from agentic_os.governed_writes.apps import ConnectedWriters
            from agentic_os.governed_writes.routes import WRITE_ROUTE_POLICIES, make_router
            from agentic_os.governed_writes.service import GovernedWrites
            from agentic_os.products.principal import current_identification, current_principal
            def _single_owner() -> bool:
                if desktop_ui:
                    return True                                  # the person at the installed app decides its changes
                hub_ = getattr(prov, "products_hub", None)
                return bool(hub_ is not None and hub_.registry.single_owner)
            app_writes = GovernedWrites(writes_dir, ConnectedWriters(app_writers, lambda: getattr(app.state, "app_connections", None)),
                                        single_owner=_single_owner, authority_key_of=_writer_authority_key,
                                        retention_s=float(os.environ.get("AGENTIC_OS_WRITES_RETENTION_S", "") or 7 * 86400),
                                        ttl_s=max(60.0, float(os.environ.get("AGENTIC_OS_WRITES_TTL_S", "") or 86400)))

            if desktop_ui:
                from agentic_os.projects.owner_apps import owner_tenants
                app_writes.owner_tenants = owner_tenants()

            def _person():
                hub_ = getattr(prov, "products_hub", None)
                return current_principal(hub_.registry.single_owner if hub_ is not None else "")
            def _identified_by():
                hub_ = getattr(prov, "products_hub", None)
                return current_identification(hub_.registry.single_owner if hub_ is not None else "")
            app.include_router(make_router(app_writes, _person, _identified_by))
            app.state.governed_writes = app_writes
            # Workflows (agentic_os/workflows): cross-application templates whose every change is one of these governed writes
            from agentic_os.workflows import routes as _workflow_routes
            if desktop_ui:
                from agentic_os.projects.desktop_api import require_local_person
                from agentic_os.projects.owner_apps import OWNER as _OWNER
                _wf_person, _wf_tenant = (lambda request: require_local_person(request).principal), _OWNER
            else:
                from agentic_os.projects.owner_apps import deployment_tenant as _deployment_tenant
                _wf_person, _wf_tenant = (lambda request: _person()), _deployment_tenant()
            app.state.workflow_policies = _workflow_routes.install(app, app_writes, desktop=desktop_ui, person=_wf_person, tenant=_wf_tenant,
                                                                   approvals_link=writes_link)
        app_record_capabilities.register(registry, app_writers, app_writes,
                                         approval_url=writes_link if app_writes is not None else None)
        if "vibexgen" in app_writers or "postiz" in app_writers:
            from agentic_os.agent_gateway import media_capabilities
            media_capabilities.register(registry, app_writers, app_writes,
                                        approval_url=writes_link if app_writes is not None else None)
        if "market-radar" in app_writers:
            from agentic_os.agent_gateway import market_capabilities
            market_capabilities.register(registry, app_writers, app_writes,
                                         approval_url=writes_link if app_writes is not None else None)
        if app_store is not None:
            from agentic_os.agent_gateway import app_definition_capabilities
            app_definition_capabilities.register(registry, app_store, app_writes,
                                                 approval_url=writes_link if app_writes is not None else None)
        if "erpnext" in app_writers:
            from agentic_os.agent_gateway import economics_capabilities
            from agentic_os.integrations.chatwoot import chatwoot_from_env
            from agentic_os.integrations.twenty import twenty_from_env
            from agentic_os.agent_gateway import economics_sources
            readers = {k: v for k, v in (("chatwoot", chatwoot_from_env()), ("twenty", twenty_from_env())) if v is not None}
            readers.update(economics_sources.from_env())
            app.state.economics_readers = readers
            economics_capabilities.register(registry, app_writers, readers=readers, writes=app_writes,
                                            approval_url=writes_link if app_writes is not None else None)

    def _agent_label(principal: str, tenant: Optional[str] = None) -> str:
        """For a card or a record: the name the person gave an agent when connecting it, what the operator labelled its token, or what a
        connected client calls itself (its ``client_name``, which it chose at registration), marked as its own choice with the recorded
        id (``self_chosen``) so it cannot pass for the owner, a person or another agent. With ``tenant``, a connection of another tenant
        gives no name. Read-only: nothing of the client or the connection is changed."""
        from agentic_os.projects.approval_center import self_chosen  # noqa: PLC0415
        ident = principal.split("projects:", 1)[-1]
        name = ident[len("agent:"):]
        try:
            if not ident.startswith("agent:"):
                # the name the person gave it; with its id appended when another local agent's name reads the same (a store from before
                # duplicate names were refused), so two of them are never shown as one
                return local_agents.label_of(ident) if local_agents is not None else ""
            if oauth is not None:
                made = oauth.server.store.get_connection(name)
                if made is not None:
                    if tenant is not None and made.get("tenant") != tenant:
                        return ""
                    return self_chosen((oauth.server.store.get_client(made.get("client_id", "")) or {}).get("name", ""), principal)
            if agents is not None:
                return agents.label_of(name)
        except Exception:  # noqa: BLE001 - a label is decoration; its store failing must not hide a card
            return ""
        return ""
    app.state.agent_label = _agent_label
    audit_path = os.environ.get("AGENT_GATEWAY_AUDIT_PATH", "").strip()
    if audit_path:
        from agentic_os.agent_gateway.audit_store import EventStoreAuditSink
        audit = EventStoreAuditSink.from_path(audit_path)
    else:
        audit = InMemoryAuditSink()
    app.state.gateway_audit = audit
    def _is_connection(p) -> bool:
        return (oauth is not None and p.id.startswith(oauth_http.PREFIX)
                and oauth.server.store.get_connection(p.id[len("agent:"):]) is not None)

    def _authorize(p, perm):
        if p.id.startswith("agent:dlg:"):                  # a customer's agent: its live grant's customer-facing actions only
            return delegations is not None and delegations.authorize(p, perm)
        if _is_local_agent(p.id):                          # connected in the installed app: its grants as they are now
            return perm in _LOCAL_GRANTS and perm in local_agents.grants_of(p.id)
        if p.id.startswith("agent:"):                      # a per-agent principal has exactly its own grants
            if _is_connection(p):
                return oauth.authorize(p, perm)
            return agents is not None and agents.authorize(p, perm)
        return perm in _SHARED_GRANTS

    class _Rates:
        """Calls a minute: a connected (OAuth) agent has the default; a file token has what its entry sets."""
        @staticmethod
        def rate_of(p):
            if _is_connection(p):
                return oauth.rate_of(p)
            return agents.rate_of(p) if agents is not None else None
    limits = {}
    if agents is not None or oauth is not None:
        from agentic_os.agent_gateway.agent_tokens import AgentRateLimit
        limits["budget"] = AgentRateLimit(_Rates())
    from agentic_os.mission.profile import is_production
    # The production profile refuses a gateway without durable authority; an installation with locally connected agents is
    # fail-closed in every profile: an agent whose envelope is missing, expired or revoked is denied even with a valid token.
    if (is_production() or local_agents is not None) and os.environ.get("AGENTIC_OS_AUTHORITY_DB", "").strip():
        # The production profile refuses a gateway without durable authority (and with none configured it still does).
        # Each per-agent token needs its stored record (agent_tokens issue --authority-db); the shared bearer has none.
        from agentic_os.agent_gateway.agent_tokens import envelope_key_of
        from agentic_os.mission.authority import authority_from_env
        limits["authority"] = authority_from_env()
        def _authority_key(gp):
            if _is_local_agent(gp.subject):
                from agentic_os.local_agents import envelope_key as local_envelope_key
                return local_envelope_key(gp.subject)
            return envelope_key_of(gp)
        limits["authority_key"] = _authority_key
    if delegations_db:
        # Customers' agents (agent_gateway/delegation.py): only with durable authority, which then applies to every caller (fail closed). The
        # service shares the guard's envelope store and ledger (narrowing reads the calls a grant has used), and checks people against the
        # deployment's local role registry (AGENT_GATEWAY_DELEGATION_ROLES_FILE) or the directory_identity extension point. Only the roles
        # named in AGENT_GATEWAY_DELEGATION_ADMIN_ROLES (comma-separated) may set or revoke a ceiling; unset, nobody may.
        if "authority" not in limits:
            from agentic_os.agent_gateway.agent_tokens import envelope_key_of
            from agentic_os.mission.authority import authority_from_env
            limits["authority"], limits["authority_key"] = authority_from_env(), envelope_key_of
        from agentic_os.agent_gateway.delegation import DelegationService, admin_roles_from_env, roles_from_file
        delegations = DelegationService(delegations_db, limits["authority"].envelopes, ledger=limits["authority"].ledger,
                                        roles=roles_from_file(os.environ.get("AGENT_GATEWAY_DELEGATION_ROLES_FILE", "").strip()),
                                        admin_roles=admin_roles_from_env(os.environ.get("AGENT_GATEWAY_DELEGATION_ADMIN_ROLES"))).install()
        limits["delegations"] = delegations
    if limits.get("authority") is not None:
        # Business keys (agent_gateway/business_keys.py) on the same durable ledger. A tenant person is verified against the same role
        # registry as delegation (a person with a role at the tenant); the owning workflow installs its decision-seal and evidence verifiers
        # once, through app.state.agent_gateway_business_keys.configure(...). Without a verifier nothing it would verify is accepted (fail
        # closed: the action stays open). AGENT_GATEWAY_BUSINESS_HANDLER_DEADLINE_S (seconds, at least 60; default 3600) is how long an
        # unanswered dispatched action counts as possibly still running: set it at or above the longest a business-keyed handler can run.
        from agentic_os.agent_gateway.business_keys import BusinessKeys, handler_deadline_from_env, person_verifier_from_roles
        if delegations is not None:
            people = delegations.roles
        else:
            from agentic_os.agent_gateway.delegation import roles_from_file
            from agentic_os.agent_gateway.delegation_ports import PersonRolePort
            people = PersonRolePort(roles_from_file(os.environ.get("AGENT_GATEWAY_DELEGATION_ROLES_FILE", "").strip()))
        limits["business_keys"] = BusinessKeys(
            limits["authority"], person_verifier=person_verifier_from_roles(people),
            handler_deadline_s=handler_deadline_from_env(os.environ.get("AGENT_GATEWAY_BUSINESS_HANDLER_DEADLINE_S")))
    gateway = AgentGateway(registry=registry, authorize=_authorize, egress=PolicyEgressEngine(), audit=audit, **limits)
    verifier = _StaticVerifier()
    rest = RestGatewayAdapter(gateway, verifier)
    endpoint = MCPEndpoint(McpGatewayBridge(gateway, verifier))

    # an MCP client learns where to get a token from this challenge (RFC 9728)
    challenge = f'Bearer resource_metadata="{oauth.issuer}/.well-known/oauth-protected-resource"' if oauth is not None else ""

    def _unauthorized() -> HTTPException:
        return HTTPException(status_code=401, detail="unauthorized", headers={"WWW-Authenticate": challenge} if challenge else None)

    @app.get("/api/agent-gateway/capabilities")
    def _agw_caps(authorization: str = Header(default="")):
        try:
            return rest.list_capabilities(authorization)
        except GatewayAuthError:
            raise _unauthorized()

    @app.post("/api/agent-gateway/capabilities/{name}/invoke")
    def _agw_invoke(name: str, body: Dict[str, Any] = Body(default={}),
                    authorization: str = Header(default="")):
        try:
            return rest.invoke(authorization, name, body or {})
        except GatewayAuthError:
            raise _unauthorized()

    @app.post("/api/agent-gateway/mcp")
    def _agw_mcp(body: Dict[str, Any] = Body(default={}), authorization: str = Header(default="")):
        try:
            return endpoint.handle(authorization, str((body or {}).get("method", "")),
                                   (body or {}).get("params") or {})
        except GatewayAuthError:
            raise _unauthorized()

    # MCP over Streamable HTTP, standard library only (agent_gateway/protocols/streamable.py): what standard MCP clients and the Store
    # app's stdio helper speak. The same gateway, verifier and grants as the two routes above; nothing new decides.
    from fastapi.responses import JSONResponse as _JSONResponse, Response as _Response
    from starlette.concurrency import run_in_threadpool
    from agentic_os.agent_gateway.auth import bearer_token
    from agentic_os.agent_gateway.protocols.streamable import StreamableMcp
    streamable = StreamableMcp(gateway, verifier)
    _MCP_HTTP_MAX = 1024 * 1024

    @app.post("/api/agent-gateway/mcp-http")
    async def _agw_mcp_http(request: Request):
        # MCP messages are JSON (the spec has clients send application/json). Any other declared type is refused before the body is
        # read: the JSON depth limit (JsonDepthMiddleware) inspects JSON, text and untyped bodies only, so a body declared as
        # something else would reach the parser unchecked.
        ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if ctype not in ("", "application/json"):
            return _JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "send MCP messages as application/json"}},
                                 status_code=415)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > _MCP_HTTP_MAX:
                return _JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "message too large"}}, status_code=413)
        try:
            status, out = await run_in_threadpool(streamable.handle, bearer_token(request.headers.get("authorization")) or "", body)
        except GatewayAuthError:
            raise _unauthorized()
        return _Response(status_code=202) if out is None else _JSONResponse(out, status_code=status)

    @app.get("/api/agent-gateway/mcp-http")
    @app.delete("/api/agent-gateway/mcp-http")
    def _agw_mcp_http_other():
        # no server-initiated stream and no session to end: the simple form of Streamable HTTP (one JSON answer per POST)
        return _Response(status_code=405, headers={"Allow": "POST"})

    if os.environ.get("AGENT_GATEWAY_MCP", "").strip().lower() in ("1", "true", "yes", "on"):
        _mount_mcp_server(app, gateway, verifier)

    # The route layer refuses a write METHOD that has no declared policy - on any real network request, in every profile -
    # and these had none, so over a socket both ways of invoking a capability answered 403 (only the in-process tests,
    # which the layer treats as advisory, ever reached them). They are queries: this surface registers read capabilities
    # only (held by a test), and the gateway authenticates and authorizes every call itself.
    from agentic_os.app_kit.route_authz import RoutePolicy
    # "operator_boundary": the gateway is the authorizing boundary. It authenticates the agent's bearer and authorizes
    # every call by grant, tenant, authority record and rate. Most capabilities only read; the product tools can stage a
    # proposal or start a test run (held to a pinned list by a test), and nothing here can decide or execute.
    query = RoutePolicy("projects.agent_gateway_invoke", "operator_boundary",
                        rationale="the gateway authenticates the agent and authorizes each capability call")
    policies = {"POST /api/agent-gateway/capabilities/{name}/invoke": query, "POST /api/agent-gateway/mcp": query,
                "POST /api/agent-gateway/mcp-http": query, "DELETE /api/agent-gateway/mcp-http": query}
    if app_writes is not None:
        policies.update(WRITE_ROUTE_POLICIES)
        policies.update(getattr(app.state, "workflow_policies", None) or {})
    if getattr(app.state, "agent_gateway_mcp_server", False):
        for method in ("POST", "DELETE"):                  # DELETE ends the client's own MCP session
            policies[f"{method} /api/agent-gateway/mcp-server/{{rest:path}}"] = query
    if oauth is not None:
        hub = getattr(prov, "products_hub", None)
        def _cannot_grant(tenant: str) -> Dict[str, str]:
            from agentic_os.agent_gateway.scope import tenant_is_current
            svc = getattr(prov, "dashboards_service", None)
            acc = svc.access(f"requester:{tenant}") if svc is not None and tenant_is_current(tenant) else None
            cannot: Dict[str, str] = {}
            if not (acc is not None and acc.basis != "deployment" and (acc.grant.sources is None or acc.grant.sources)):
                cannot["dashboards.read"] = f"the tenant {tenant} is not granted any dashboard source here (AGENTIC_OS_TENANT_LIMITS)"
            from agentic_os.agent_gateway.contracts import GatewayPrincipal as _GP
            from agentic_os.agent_gateway.product_capabilities import GRANTS, tenant_may_use
            probe = _GP(Principal("consent", "service", (), tenant), client_id="consent", workspace=tenant)
            specs = hub.specs() if hub is not None else []
            for grant in GRANTS:
                kind = grant.split(".", 1)[0]
                mine = [s for s in specs if s.kind == kind]
                if not mine:
                    cannot[grant] = f"no {kind} product is registered on this deployment"
                elif not any(tenant_may_use(probe, s.id) for s in mine):
                    cannot[grant] = f"the tenant {tenant} is not granted that product here (products:<id> in AGENTIC_OS_TENANT_LIMITS)"
            from agentic_os.agent_gateway import app_record_capabilities as records
            from agentic_os import financial_access as fa
            for grant in (fa.GRANT, fa.DEMO_GRANT):
                reaches = acc is not None and acc.basis != "deployment" and (acc.grant.financial is None or acc.grant.financial)
                if not reaches and not records.tenant_holds_financial(probe, "erpnext"):
                    cannot[grant] = f"the tenant {tenant} is not granted any financial data here (egress:financial in AGENTIC_OS_TENANT_LIMITS)"
            from agentic_os.agent_gateway import economics_capabilities as economics
            from agentic_os.governed_writes import payment_correction
            for grant in economics.GRANTS:
                if "erpnext" not in app_writers:
                    cannot[grant] = "ERPNext is not connected on this deployment"
                elif grant == economics.PROPOSE and not (app_writes is not None and payment_correction.enabled()):
                    cannot[grant] = (f"payment corrections are not enabled on this deployment (AGENTIC_OS_WRITES_DIR, "
                                     f"{payment_correction.ENV_ENABLED}=1 and {payment_correction.ENV_STATEMENTS})")
                elif not records.tenant_may_use_app(probe, "erpnext") or not records.tenant_holds_financial(probe, "erpnext"):
                    cannot[grant] = f"the tenant {tenant} is not granted ERPNext and its financial data here (app:erpnext, egress:financial)"
            for source in sorted(economics.OWN_SCOPES):             # a mailbox or channels: connected, granted, and this tenant's
                app_name, grant = economics.SOURCES[source]
                reader = getattr(app.state, "economics_readers", {}).get(source)
                if grant in cannot:
                    continue
                if reader is None:
                    cannot[grant] = f"no {source} source is connected on this deployment"
                elif not records.tenant_may_use_app(probe, app_name) or not reader.serves(tenant):
                    cannot[grant] = f"the {source} source here is not the tenant {tenant}'s (app:{app_name}, and the source names its tenant)"
            from agentic_os.agent_gateway import app_definition_capabilities as app_tools
            for grant in app_tools.GRANTS:
                if "apps" not in app_writers or app_writes is None:
                    cannot[grant] = "applications are not enabled on this deployment (AGENTIC_OS_APPS=1 with AGENTIC_OS_WRITES_DIR)"
                elif not records.tenant_may_use_app(probe, "apps"):
                    cannot[grant] = f"the tenant {tenant} is not granted applications here (app:apps in AGENTIC_OS_TENANT_LIMITS)"
            from agentic_os.agent_gateway import market_capabilities as market_tools
            from agentic_os.agent_gateway import media_capabilities as media_tools
            for grant, app_name in {**media_tools.GRANT_APP, **market_tools.GRANT_APP}.items():
                if app_name not in app_writers:
                    named = {"vibexgen": "VibeXGen", "postiz": "Postiz", "market-radar": "Market Radar"}[app_name]
                    cannot[grant] = f"{named} is not connected on this deployment"
                elif app_writes is None:
                    cannot[grant] = "governed writes are not enabled on this deployment (AGENTIC_OS_WRITES_DIR)"
                elif not records.tenant_may_use_app(probe, app_name):
                    cannot[grant] = f"the tenant {tenant} is not granted that application here (app:{app_name} in AGENTIC_OS_TENANT_LIMITS)"
            for grant, app_name in records.GRANT_APP.items():
                if app_name not in app_writers:
                    cannot[grant] = f"{records.APP_NAMES[app_name]} is not connected on this deployment"
                elif grant.endswith(".propose") and app_writes is None:
                    cannot[grant] = "governed writes are not enabled on this deployment (AGENTIC_OS_WRITES_DIR)"
                elif not records.tenant_may_use_app(probe, app_name):
                    cannot[grant] = f"the tenant {tenant} is not granted that application here (app:{app_name} in AGENTIC_OS_TENANT_LIMITS)"
            return cannot

        def _signed_in(request):
            pages = getattr(app.state, "approval_pages", None)       # mounted after the gateway: looked up per request
            return pages.signed_in(request) if pages is not None else None

        def _sign_in(request, then):
            pages = getattr(app.state, "approval_pages", None)
            return pages.sign_in_url(request, then) if pages is not None else None

        policies.update(oauth_http.mount(app, oauth, single_owner=lambda: hub.registry.single_owner if hub is not None else "",
                                         unavailable=_cannot_grant, session_person=_signed_in, sign_in=_sign_in))
        app.state.agent_gateway_open_routes = oauth_http.OPEN_ROUTES
        app.state.agent_gateway_challenge = challenge
        app.state.oauth_gateway = oauth
    app.state.agent_gateway_policies = policies
    app.state.agent_gateway_registry = registry
    if local_agents is not None:
        from agentic_os import local_agents as _local
        from agentic_os.agent_gateway.oauth_http import GRANT_TEXT
        served = {perm for m in registry.all() for perm in m.permissions} if desktop_ui else set()
        acting = [g for g in _local.ACTING if g in served]
        _LOCAL_GRANTS.update(acting)
        app.state.local_grantable = {g: GRANT_TEXT.get(g, g) for g in (*_local.GRANTABLE, *acting)}

    # what the sign-in gate may let through to this surface: a PER-AGENT credential only (a connected agent's, an OAuth connection's, a
    # customer's agent's live delegation), never the shared bearer
    app.state.agent_gateway_gate_check = ((lambda t: (agents is not None and agents.verify(t) is not None)
                                           or (oauth is not None and oauth.verify(t) is not None)
                                           or (delegations is not None and isinstance(t, str) and t.startswith("cdg_")
                                               and delegations.verify(t) is not None))
                                          if (agents is not None or oauth is not None or delegations is not None) else None)
    app.state.agent_gateway_delegations = delegations     # for the application glue: ports, grants (never a route of its own)
    app.state.agent_gateway_business_keys = gateway.business_keys    # the workflow installs its seal/evidence verifiers once (never a route)
    return True


@dataclass
class RegisteredProducersProvider(SampleProjectionProvider):
    """A provider whose 'what needs me?' surface aggregates the producers registered through the app_kit
    boot registry (those with a live-state source — see :func:`register_live_producer_source`), selecting
    with the PROMOTED policy. Every other projection is inherited. When no registered producer has a live
    source it falls back to the sample surface WITH the ``basis: "sample"`` label — never silently."""

    registry: Any = None
    today_sample_cases: bool = False

    def priorities(self, project_id: str) -> dict:
        import time
        from agentic_os.priority_engine import (
            DecisionOpportunity, PriorityPolicy, collect_priorities, select_action)
        from agentic_os.agent_gateway.contracts import RiskTier
        live = registered_live_sources(self.registry)
        if not live:
            return super().priorities(project_id)           # basis "sample", honestly labelled
        learn_fn = self._learn_fn()

        def _wrap(fn):
            def _source():
                got = fn()
                if isinstance(got, DecisionOpportunity):
                    sel = select_action(got, utility_fn=learn_fn)
                    return [] if sel.action.risk_tier == RiskTier.READ else [sel.action]
                return list(got or [])
            return _source

        summary = collect_priorities([_wrap(fn) for _, _, fn in live], PriorityPolicy(attention_budget=5),
                                     now=time.time())
        out = summary.as_dict()
        out["basis"] = "registered"
        out["producers"] = [f"{a}/{p}" for a, p, _ in live]
        out["learning"] = self._learning_status(learn_fn)
        return out


def open_intervention_store_from_env():
    """The receipt store authoritative outcomes resolve against: a durable FileInterventionStore at
    ``$INTERVENTION_STORE_PATH`` (mirrors ``$OUTCOME_STORE_PATH``). Unset => None => authoritative writes
    stay fail-closed (404 unknown intervention)."""
    import os as _os
    p = _os.environ.get("INTERVENTION_STORE_PATH", "").strip()
    if not p:
        return None
    from agentic_os.intervention_record import FileInterventionStore
    return FileInterventionStore(p)


def production_profile() -> bool:
    import os as _os
    return _os.environ.get("AGENTIC_OS_PROFILE", "").strip().lower() == "production"


_APPROVALS_SHOWN = 5       # how many waiting approvals the sentence lists; the items carry all of them


def _shown(pending: Any) -> "tuple[tuple, tuple]":
    """(what can be decided, what can only be dismissed) that a surface may list: an answer's, or a stale answer's last known; else none."""
    if pending.state == "ok":
        return tuple(pending.waiting), tuple(pending.dismissals)
    if pending.state == "stale":
        known = tuple(pending.last_known)
        return tuple(c for c in known if not c.requires_dismissal), tuple(c for c in known if c.requires_dismissal)
    return (), ()


def _approval_items(decide: Any, dismiss: Any) -> List[dict]:
    rows = []
    for c, dismissal in [(c, False) for c in decide] + [(c, True) for c in dismiss]:
        who = f" (proposed by {c.requester_label})" if c.requester_label else ""
        rows.append({"source_app": "Approvals", "subject": f"{c.application}: {c.title}"[:200],
                     "proposed_action": "Open Approvals and dismiss" if dismissal else "Open Approvals and decide", "action": "request_approval",
                     "rationale": (c.dismissal_reason if dismissal else (c.state_words or "Waiting for a decision") + who),
                     "confidence": 1.0, "priority": 1.0, "risk_tier": "", "requires_approval": True, "candidate_id": c.item_id,
                     "dedupe_key": c.item_id, "action_kind": "approval", "requires_dismissal": dismissal})
    return rows


def _count_words(nd: int, nx: int) -> str:
    from agentic_os.projects.app_state import count_words
    return count_words(nd, nx)


def _read_pending(pending_decisions: Optional[Callable[[], Any]]) -> Any:
    """What the reader says; a deployment with no reader says so (``unsupported``) instead of looking empty."""
    if pending_decisions is None:
        from agentic_os.projects.pending import unsupported
        return unsupported()
    return pending_decisions()


def _with_waiting_approvals(base: dict, pending_decisions: Optional[Callable[[], Any]]) -> dict:
    """``base`` (the registered producers' surface) plus what waits for the person in Approvals, read through the one reader
    (agentic_os/projects/pending.py) that the Approvals screen and the Attention view read too. This counts nothing of its own, and it says
    "Nothing needs you" only when that reader answered and nothing waits: otherwise it says it cannot tell, and why."""
    pending = _read_pending(pending_decisions)
    out = {**base, "pending": pending.as_dict()}
    if pending.nothing:
        return out
    decide, dismiss = _shown(pending)
    items = _approval_items(decide, dismiss)
    sentence = pending.cannot_tell()
    lines: List[str] = []
    if items:
        count = _count_words(len(decide), len(dismiss))
        lines = [f"{sentence}: {count}" if sentence else count, ""]
        # What an agent wrote (a proposal's title, its name) is named inside this sentence of the app as a quoted label on one line, never as part of the sentence.
        from agentic_os.quoting import quoted
        for i, c in enumerate((list(decide) + list(dismiss))[:_APPROVALS_SHOWN], 1):
            why = c.dismissal_reason if c.requires_dismissal else (c.state_words or "Waiting for a decision")
            who = f" (proposed by {quoted(c.requester_label, 140)})" if c.requester_label and not c.requires_dismissal else ""
            lines += [f"{i}. {c.application}: {quoted(c.title, 200)}", f"   {why}{who}."]
        if len(items) > _APPROVALS_SHOWN:
            lines.append(f"…and {len(items) - _APPROVALS_SHOWN} more in Approvals.")
        if pending.notes:
            lines += ["", "Not shown: " + "; ".join(pending.notes) + "."]
    elif sentence:
        lines = [sentence[0].upper() + sentence[1:] + "."]
    if base.get("surfaced"):                               # the producers' own items follow, under their own summary
        lines += ["", base.get("summary", "")]
    out["summary"] = "\n".join(lines).strip()
    out["surfaced"] = items + list(base.get("surfaced") or [])
    return out


def _approval_attention(pending_decisions: Optional[Callable[[], Any]]) -> List[dict]:
    """The Attention view's rows for what waits in Approvals (the same reader). A state that is not an answer is one row saying so
    (not for ``forbidden``: that caller is told nothing about the person's approvals)."""
    pending = _read_pending(pending_decisions)
    decide, dismiss = _shown(pending)
    rows = [{"id": c.item_id, "kind": "approval", "title": f"{c.application}: {c.title}"[:200],
             "reason": (c.dismissal_reason if c.requires_dismissal else c.state_words or "Waiting for a decision"),
             "consequence": "Nothing changes until you decide." if not c.requires_dismissal else "It will not be done: you can only dismiss it.",
             "available_actions": ["Open Approvals"], "priority": 90, "requires_dismissal": c.requires_dismissal,
             "dedupe_key": c.item_id, **_prov("project", c.item_id)} for c in decide + dismiss]
    if pending.state in ("unavailable", "stale", "unsupported"):
        rows.append({"id": "approvals:unavailable", "kind": "unavailable", "title": pending.cannot_tell()[:200], "reason": pending.reason,
                     "consequence": "What waits for you in Approvals may not be shown here.", "available_actions": ["Open Approvals"], "priority": 95,
                     **_prov("project", "approvals:state")})
    return rows


_EMPTY_PRIORITIES = {"summary": "Nothing needs you right now.", "surfaced": [], "deferred": [], "handled_automatically": 0, "abstained": 0}


@dataclass
class LiveProjectionProvider(RegisteredProducersProvider):
    """The provider of a PRODUCTION deployment: nothing it serves is a fixture.

    Every projection is either read from a real system (registered producers, the products registry mixed in front of this
    class, a Mission Plane named by ``MISSION_PLANE_URL``, a deployment named by ``PROJECTS_INSPECTION_TARGET``) or is the
    honest empty state. The sample provider's customers, missions, workflows, findings, sources, runtime health, templates
    and "needs you" cases never appear here, so a number on this deployment cannot be a demo number."""

    project_id: str = field(default_factory=lambda: __import__("os").environ.get("PROJECTS_PROJECT_ID", "").strip() or "main")
    project_name: str = field(default_factory=lambda: __import__("os").environ.get("PROJECTS_PROJECT_NAME", "").strip() or "Operations")
    deployment_tenant: str = field(default_factory=lambda: __import__("os").environ.get("PROJECTS_TENANT", "").strip() or "default")
    connected: Set[str] = field(default_factory=set)
    serves_fixtures = False
    today_sample_cases: bool = False

    _STATE = {"succeeded": "completed", "completed": "completed", "failed": "failed", "running": "running", "executing": "running",
              "waiting_approval": "needs", "awaiting_approval": "needs", "paused": "needs", "pending": "scheduled", "planned": "scheduled"}

    def _plane(self):
        import os as _os
        url = _os.environ.get("MISSION_PLANE_URL", "").strip()
        if not url:
            return None
        from agentic_os.dashboards.sources import RemoteMissionPlane
        return RemoteMissionPlane(url, _os.environ.get("MISSION_PLANE_TOKEN", "").strip())

    def _plane_missions(self) -> "tuple[List[dict], str]":
        """(rows, error). Cached for a few seconds: the UI asks for missions on most views."""
        import time as _time
        hit = getattr(self, "_pm", None)
        if hit and _time.time() - hit[0] < 15:
            return hit[1], hit[2]
        plane, rows, err = self._plane(), [], ""
        if plane is not None:
            try:
                rows = plane.missions()
            except Exception as e:  # noqa: BLE001  (an unreachable plane is a stated outage, not an empty portfolio)
                err = type(e).__name__
        self._pm = (_time.time(), rows, err)
        return rows, err

    def missions(self, _pid: str) -> List[dict]:
        rows, _ = self._plane_missions()
        out = []
        for m in rows:
            st = str(m.get("state") or m.get("status") or "").lower()
            out.append({"id": str(m["id"]), "title": str(m.get("title") or m.get("goal") or m["id"])[:200],
                        "workflow": str(m.get("template") or ""), "state": self._STATE.get(st, "running" if st else "scheduled"),
                        "progress": st or "—", "context_used": [], **_prov("mission", f"mission:{m['id']}")})
        return out

    def mission_detail(self, project_id: str, mission_id: str) -> dict:
        summary = next((m for m in self.missions(project_id) if m["id"] == mission_id), None)
        return {"summary": summary, "steps": [], "context_used": [], "context_plan_note": ""} if summary else {}

    def workflows(self, _pid: str) -> List[dict]:
        return []

    #: A host check that has not reported for this long is itself a finding: silence must not read as health.
    HOST_STATUS_MAX_AGE_S = 1800.0

    def _host_status(self) -> List[dict]:
        """What the deployment's own host checks last reported (``PROJECTS_STATUS_DIR``: one small JSON file per check, written
        by the operator's timers, e.g. the Vault seal check). Read-only, bounded, and never trusted for more than display:
        ``{"name", "state": ok|warn|bad, "detail", "observed_at": <epoch>, "remedy"?}``. A file that is unreadable, or whose
        check has gone quiet, is reported as such."""
        import json as _json
        import os as _os
        import time as _time
        d = _os.environ.get("PROJECTS_STATUS_DIR", "").strip()
        if not d or not _os.path.isdir(d):
            return []
        out, now = [], _time.time()
        for fn in sorted(_os.listdir(d))[:50]:
            if not fn.endswith(".json"):
                continue
            name = fn[:-5]
            try:
                with open(_os.path.join(d, fn), "rb") as fh:
                    doc = _json.loads(fh.read(8192))
                state = doc.get("state") if doc.get("state") in ("ok", "warn", "bad") else "bad"
                at = float(doc.get("observed_at") or 0)
                row = {"id": name, "name": str(doc.get("name") or name)[:80], "state": state, "detail": str(doc.get("detail") or "")[:300],
                       "observed_at": at, "remedy": str(doc.get("remedy") or "")[:300]}
                if now - at > self.HOST_STATUS_MAX_AGE_S:
                    row.update(state="bad", detail=f"this check has not reported since {_time.strftime('%Y-%m-%d %H:%M UTC', _time.gmtime(at))}; "
                                                   f"its last word was: {row['detail'] or state}")
            except Exception:  # noqa: BLE001  (a broken status file is a finding, not a crash)
                row = {"id": name, "name": name, "state": "bad", "detail": "the status file could not be read", "observed_at": 0.0, "remedy": ""}
            out.append(row)
        return out

    def attention(self, _pid: str) -> List[dict]:
        return _approval_attention(self.pending_decisions) + [{"id": f"host:{r['id']}", "kind": "reconnect", "title": f"{r['name']}: {r['detail']}"[:200], "reason": "reported by this deployment's host check",
                 "consequence": r["remedy"] or "this part of the deployment is not working until someone acts", "available_actions": ["Review"], "priority": 95,
                 **_prov("project", f"host-status:{r['id']}")} for r in self._host_status() if r["state"] == "bad"]

    def discovery(self, _pid: str) -> List[dict]:
        return []

    def activity(self, _pid: str) -> List[dict]:
        return []

    def templates(self, _pid: str) -> List[dict]:
        return []

    def sources(self, _pid: str) -> List[dict]:
        # A source a person registered in the desktop app is real data, not a fixture, so it belongs here. ``session_source_view`` is set only
        # behind the desktop gate and answers for the REQUEST'S OWN session (agentic_os/desktop_sources.py); elsewhere it is None and the
        # honest answer stays the empty list. (This method returned [] unconditionally, so a confirmed folder never appeared in the listing,
        # in the overview, or to a connected agent.)
        view = self.session_source_view
        return list(view(_pid)) if view is not None else []

    def apps(self, _pid: str) -> List[dict]:
        # The installed desktop app: the apps the person connected here, each checked with the app itself (agentic_os/app_connections.py).
        view = self.connections_view
        return list(view()) if view is not None else []

    def connect_app(self, provider: str) -> dict:
        return {"provider": provider, "state": "NOT_CONNECTED", "connected": False,
                "detail": "connections on this deployment are configured by its operator, not from this screen"}

    def pending(self) -> Any:
        """What waits for the person making this request, through the one reader (agentic_os/projects/pending.py): a ``Pending`` of any state,
        ``unsupported`` on a deployment that has no reader. The dashboards read it per request, as Sidekick, Today and Attention do."""
        return _read_pending(self.pending_decisions)

    def priorities(self, project_id: str) -> dict:
        if not registered_live_sources(self.registry):
            base = {**_EMPTY_PRIORITIES, "basis": "none"}
        else:
            base = super().priorities(project_id)
        return _with_waiting_approvals(base, self.pending_decisions)

    def social_intelligence(self, _pid: str) -> dict:
        return {"mission": "Social Intelligence", "sources": [], "observations": 0,
                "opportunities": {"total": 0, "problem_signals": 0, "solution_seeking": 0, "commercial_intent_evidence": 0, "unknown_commercial_intent": 0},
                "market_signals": 0, "proposed_actions": [], "opportunity_cards": [], "data_source": "none (no social provider is connected)"}

    #: the last live inspection (when, view): what the project health reads, so a page of ``/api/projects`` never waits on a deployment
    _inspection_seen: Any = field(default=None, repr=False, compare=False)
    _inspection_busy: Any = field(default=False, repr=False, compare=False)
    INSPECTION_FRESH_S = 120.0

    def deployment_inspection(self, _pid: str) -> dict:
        import os as _os
        import time as _time
        target = _os.environ.get("PROJECTS_INSPECTION_TARGET", "").strip()
        if target:
            from agentic_os.agent_gateway.external.sample_projections import deployment_inspection_view
            view = deployment_inspection_view(target, demonstrate_remediation=False)
            self._inspection_seen = (_time.time(), view)
            return view
        # no target is named: nothing was inspected, so no count is given (a 0 here would read as "inspected, nothing found")
        return {"mission": "Deployment Inspection", "target": "", "connected": False,
                "boundary": {"inspection": "unavailable", "remediation": "none: this app does not change a deployment"}, "kpis": [], "findings": [],
                "findings_by_severity": {}, "finding_count": None, "proposed_actions": [], "governed_action": None}

    def _inspection_signal(self) -> "tuple[str, str] | None":
        """What the inspection says about health, or None when no deployment is named. ``pass``: a live read that reached the deployment and found no
        critical or high finding; ``warn``: it found one; ``unknown``: it was named and has not (yet) produced a read that succeeded. A read in progress
        never holds a request: the first call starts it and says so."""
        import os as _os
        import threading as _threading
        import time as _time
        if not _os.environ.get("PROJECTS_INSPECTION_TARGET", "").strip():
            return None
        seen = self._inspection_seen
        if seen is None or _time.time() - seen[0] > self.INSPECTION_FRESH_S:
            if not self._inspection_busy:
                self._inspection_busy = True

                def refresh() -> None:
                    try:
                        self.deployment_inspection(self.project_id)
                    except Exception as e:  # noqa: BLE001  (a check that failed is a finished check without a result: never "still checking")
                        self._inspection_seen = (_time.time(), {"connected": False, "boundary": {"inspection": f"unavailable (the check failed: {type(e).__name__})"}})
                    finally:
                        self._inspection_busy = False
                _threading.Thread(target=refresh, name="inspection-refresh", daemon=True).start()
            if seen is None:
                return "unknown", "the deployment inspection has not completed yet"
        view = (seen or (0, {}))[1]
        said = str((view.get("boundary") or {}).get("inspection") or "")
        if said == "live" and view.get("connected") is True:
            if any(f.get("severity") in ("critical", "high") for f in view.get("findings") or []):
                return "warn", "the deployment inspection reports a critical or high finding"
            return "pass", "the deployment inspection reached the deployment"
        return "unknown", f"the deployment inspection did not complete ({view.get('reason') or said or 'no answer'})"

    #: The values of ``project.health`` on a real installation, and of ``project.health_check.state``.
    HEALTH_VALUES = ("ok", "degraded", "error", "unknown")
    CHECK_STATES = ("unchecked", "checking", "unavailable", "checked")

    def health_check(self, health: str, detail: str, inspection: "tuple[str, str] | None") -> dict:
        """What was checked, said as one of four states, so that no indicator has to guess what "unknown" means: ``unchecked`` (nothing has
        been checked), ``checking`` (the named deployment's first read is running; a read is bounded, see ``INSPECTION_LIMIT_S``),
        ``unavailable`` (a check that did not complete), or ``checked``, which carries the ``result`` (``ok``, ``degraded`` or ``error``)."""
        if health in ("ok", "degraded", "error"):
            return {"state": "checked", "result": health, "detail": detail}
        if inspection and inspection[0] == "unknown":
            return {"state": "checking" if self._inspection_busy and self._inspection_seen is None else "unavailable", "result": None, "detail": detail}
        return {"state": "unchecked", "result": None, "detail": detail}

    def health(self) -> "tuple[str, str]":
        """(health, detail) of this installation from checks that really ran, never from a constant.

        * the checks are the runtime units :meth:`runtime` reports: the Mission Plane when one is configured (read now, cached for a few seconds) and each
          host check an operator's timer reported (``PROJECTS_STATUS_DIR``; a check that has gone quiet is itself ``bad``);
        * ``error``: some check failed (a unit is ``bad``); ``degraded``: a check warns, or the approvals could not be read (a real read that failed);
        * ``ok``: at least one check ran, every one passed, and the approvals (when this deployment has a reader) are not unreadable;
        * ``unknown``: no check has run. An empty installation has nothing to check, and says so, rather than call itself healthy.
        The approvals reader can only lower this: reading an empty store is not evidence that anything works."""
        health, detail, _ = self._health_with_inspection()
        return health, detail

    def _health_with_inspection(self) -> "tuple[str, str, tuple[str, str] | None]":
        units = self.runtime(self.project_id)["runtimes"]
        failed = [u["name"] for u in units if u.get("state") == "bad"]
        warned = [u["name"] for u in units if u.get("state") == "warn"]
        passed = [u["name"] for u in units if u.get("state") == "ok"]
        pending = self.pending()
        unreadable = pending.state in ("unavailable", "stale")
        inspection = self._inspection_signal()
        if failed:
            return "error", "failing: " + ", ".join(failed), inspection
        if warned or unreadable or (inspection and inspection[0] == "warn"):
            return "degraded", ("warning: " + ", ".join(warned) if warned else inspection[1] if inspection and inspection[0] == "warn"
                                else "the approvals cannot be read right now"), inspection
        if inspection and inspection[0] == "unknown":            # a deployment was named for inspection and it was not read: nothing relevant may be unavailable for ok
            return "unknown", inspection[1], inspection
        if inspection and inspection[0] == "pass":
            passed = passed + ["Deployment inspection"]
        if passed:
            return "ok", f"{len(passed)} check(s) ran and passed: " + ", ".join(passed), inspection
        return "unknown", "no health check has run on this installation", inspection

    def projects(self) -> List[dict]:
        health, detail, inspection = self._health_with_inspection()
        return [{"id": self.project_id, "name": self.project_name, "health": health, "health_detail": detail,
                 "health_check": self.health_check(health, detail, inspection), "sample": False}]

    def runtime(self, _pid: str) -> dict:
        """What this deployment can actually say about itself: the Mission Plane it reads (answering or not) and the model
        Sidekick is configured to use (configured, not probed). No invented units."""
        import os as _os
        units, models = [], []
        if self._plane() is not None:
            _, err = self._plane_missions()
            units.append({"name": "Mission Plane", "state": "bad" if err else "ok", "detail": f"not answering ({err})" if err else "answering"})
        if self.model_view is not None:
            # the installed desktop app: the endpoints the person authorized, the one selected for questions first (agentic_os/model_egress.py
            # model_status: "ok" only when it can be used now, "warn" when its key cannot be used)
            models = list(self.model_view())
        else:
            # a hosted deployment, as before: the hosted Sidekick's own names (configured by the operator, not probed)
            name = _os.environ.get("SIDEKICK_MODEL_NAME", "").strip()
            if name and _os.environ.get("SIDEKICK_MODEL_BASE_URL", "").strip():
                models.append({"name": name, "role": "primary", "state": "mut"})
        for r in self._host_status():
            units.append({"name": r["name"], "state": r["state"], "detail": r["detail"]})
        apps = [{"name": a.get("display_name") or a.get("provider", ""), "state": a.get("health") if a.get("health") in ("ok", "warn", "bad") else "ok"}
                for a in self.apps(_pid)]
        sources = [{"name": s.get("name", ""), "state": "ok" if (s.get("health") or {}).get("state", "healthy") == "healthy" else "warn"}
                   for s in self.sources(_pid)]
        return {"runtimes": units, "models": models, "security": {}, "apps": apps, "sources": sources, **_prov("project", "runtime:health")}

    def overview(self, project_id: str) -> dict:
        return {"project": self.projects()[0], "attention": self.attention(project_id), "missions": self.missions(project_id),
                "workflows": [], "discovery": [], "apps": self.apps(project_id), "sources": self.sources(project_id), "runtime": self.runtime(project_id)}


def _agent_overview(ov: Any) -> Any:
    """What a connected agent sees of the overview (``projects.get_status``): the installation's models and connected apps by state only. Their
    addresses, boundaries and roles, and the apps' accounts and fields, stay with the person (GET /api/model-egress, /api/installation-config)."""
    if not isinstance(ov, dict):
        return ov
    out = dict(ov)
    rt = out.get("runtime")
    if isinstance(rt, dict):
        out["runtime"] = {**rt, "models": [{"state": m.get("state", "")} for m in rt.get("models") or [] if isinstance(m, dict)],
                          "apps": [{"name": a.get("name", ""), "state": a.get("state", "")} for a in rt.get("apps") or [] if isinstance(a, dict)]}
    if isinstance(out.get("apps"), list):
        out["apps"] = [{"name": a.get("display_name") or a.get("name") or a.get("provider", ""), "state": a.get("state", "")}
                       for a in out["apps"] if isinstance(a, dict)]
    return out


def select_provider(*, persist_path: Optional[str] = None) -> ProjectionProvider:
    """Choose the default provider explicitly. ``$PROJECTS_PROVIDER``: ``sample`` -> the sample provider;
    ``registered`` -> the registered-producers provider; ``live`` -> the provider that serves no fixtures; unset/``auto`` ->
    registered when some registered producer has a live-state source, else the sample provider (whose surface is labelled
    ``basis: "sample"``). With ``AGENTIC_OS_PROFILE=production`` the provider is always the live one and ``sample`` is refused."""
    import os as _os
    choice = _os.environ.get("PROJECTS_PROVIDER", "").strip().lower()
    istore = open_intervention_store_from_env()
    if production_profile():
        # A production deployment never serves fixtures. Asking for the sample provider there is a configuration error, not a
        # preference: its customers, missions and "needs you" cases would sit next to real records and read as real.
        if choice == "sample":
            raise ValueError("PROJECTS_PROVIDER=sample is refused with AGENTIC_OS_PROFILE=production: a production deployment serves "
                             "no sample data. Use the development profile for an evaluation deployment.")
        if choice not in ("", "auto", "registered", "live"):
            raise ValueError(f"PROJECTS_PROVIDER must be 'live', 'registered' or unset in the production profile (got {choice!r})")
        return LiveProjectionProvider(persist_path=persist_path, intervention_store=istore)
    if choice == "live":
        return LiveProjectionProvider(persist_path=persist_path, intervention_store=istore)
    if choice == "sample":
        return SampleProjectionProvider(persist_path=persist_path, intervention_store=istore)
    if choice not in ("", "auto", "registered"):
        raise ValueError(f"PROJECTS_PROVIDER must be 'sample', 'registered', 'live' or unset (got {choice!r})")
    if choice == "registered" or registered_live_sources():
        return RegisteredProducersProvider(persist_path=persist_path, intervention_store=istore)
    return SampleProjectionProvider(persist_path=persist_path, intervention_store=istore)


class _RecordLinkReq(BaseModel):
    model_config = {"extra": "forbid"}          # a caller cannot smuggle in a url / host / redirect target
    app: str = Field(max_length=64)
    kind: str = Field(max_length=64)
    params: Dict[str, Any] = Field(default_factory=dict, max_length=16)


class _RefLinkReq(BaseModel):
    model_config = {"extra": "forbid"}
    ref: str = Field(max_length=300)


_DIRECTORY_NOTICE = ("The application directory needs an authenticated principal and a configured directory; "
                     "none is available to this request, so nothing is listed.")
_MISSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def create_app(provider: Optional[ProjectionProvider] = None, *, allow_origins: Optional[List[str]] = None,
               capability: Optional[Any] = None, base_path: str = "",
               app_directory: Optional[Any] = None, ceiling: Optional[Any] = None,
               principal_resolver: Optional[Any] = None, drilldown: Optional[Any] = None) -> FastAPI:
    """Build the Projects app.

    ``capability`` (an :class:`agentic_os.local_capability.LocalCapability`) is the desktop/sidecar addition:
    it puts the whole app behind the local capability gate (deny by default: every route, /docs, /redoc,
    /openapi.json and the agent gateway need a session; only the static UI is public) and forbids CORS.
    The gate is OUTERMOST: it wraps the route-authorization layer, so an unauthenticated caller is refused
    before any route policy runs. ``capability=None`` (the default) leaves the app exactly as ``origin/main``
    builds it (hosted/library/test use: token gating and route authorization are unchanged); never run that on
    a desktop. ``allow_origins`` / ``$PROJECTS_CORS_ORIGINS`` is an explicit opt-in to CORS (no wildcard
    default; refused together with a capability). ``base_path`` is set by :func:`mounted_app`, which then
    installs the gate on the outermost app itself.

    ``drilldown`` (a :class:`agentic_os.drilldown.mount.DrilldownConfig`; default: built from the ``PROJECTS_DRILLDOWN_*`` environment,
    which is unset unless an operator sets it) mounts the read-only mission drill-down routes ahead of the UI. Without it the routes do
    not exist and ``GET /api/ui-config`` reports ``data_source: "sample"``. Behind the capability gate the caller is the local owner
    (a gate-validated session, bridged to a principal that still needs the ``evidence.<project>.inspect`` grant); without the gate it
    is a Bearer credential through ``control_auth``. See ``agentic_os/drilldown/mount.py``."""
    # a deployment sets $OUTCOME_STORE_PATH to persist the learning loop's outcomes across restarts
    import os as _os_env
    prov: ProjectionProvider = provider or select_provider(
        persist_path=(_os_env.environ.get("OUTCOME_STORE_PATH", "").strip() or None))
    from fastapi import Body
    from fastapi.responses import HTMLResponse, JSONResponse
    app = FastAPI(title="ReDevOps Projects API", version="0.1.0")
    # Standalone products (Edge Sentinel, redevops-qa): a pure addition, active only when $AGENTIC_OS_PRODUCTS names a
    # registry. It layers real product rows over the provider and adds the product routes (before the UI mount below).
    from agentic_os.products import mount_products as _mount_products
    prov, _product_policies = _mount_products(app, prov)
    # The desktop sidecar's own control authority for registering a source folder (agentic_os/desktop_sources.py): only when the app is behind the
    # local capability gate. A hosted app (no gate) has none and behaves exactly as origin/main.
    from .desktop_sources import DesktopSourceAuthority
    desktop = DesktopSourceAuthority(capability) if capability is not None else None
    app.state.desktop_sources = desktop
    if desktop is not None:
        from .desktop_sources import SessionContextMiddleware, close_on_shutdown
        app.add_middleware(SessionContextMiddleware)            # the request's gate-validated session, for code that has no Request
        close_on_shutdown(app, desktop)                         # the end of the process revokes every registration
        if hasattr(prov, "session_source_view"):
            prov.session_source_view = desktop.current_projections
    # Dashboards: native analytical projections over what is connected (agentic_os/dashboards). Read routes plus the
    # caller's own saved views; they need the acting principal, so the principal middleware is mounted when products did not.
    from agentic_os.dashboards import mount_dashboards as _mount_dashboards
    if getattr(prov, "products_hub", None) is None:
        from agentic_os.products.principal import PrincipalMiddleware as _PrincipalMiddleware
        app.add_middleware(_PrincipalMiddleware)
    _dash, _dashboard_policies = _mount_dashboards(app, prov)
    # The apps a person connects in the desktop app (agentic_os/app_connections.py): the credential is checked with the app itself and kept
    # in the credential store only if the app accepted it. Behind the desktop gate only; a hosted app keeps its own connect paths below.
    connections = None
    if capability is not None and not getattr(prov, "serves_fixtures", True):   # a real desktop installation; the sample keeps its sample apps
        try:
            from .app_connections import build_desktop_connections
            connections = build_desktop_connections()
        except Exception as e:  # noqa: BLE001 - Apps then offers nothing to connect (never the simulated connect); the rest of the app is unaffected
            __import__("logging").getLogger(__name__).warning("app connections are unavailable (%s)", type(e).__name__)
            from .app_connections import AppConnections
            connections = AppConnections(specs=[], records_path=None)
        _dash.attach_connections(connections)              # the business applications connected here feed the dashboards
    app.state.app_connections = connections
    # Same-origin only by default (the bundled UI is served from this app, so it needs no CORS). Cross-origin
    # access is opt-in: `allow_origins=` or $PROJECTS_CORS_ORIGINS (comma-separated origins).
    origins = allow_origins or [o.strip() for o in _os_env.environ.get("PROJECTS_CORS_ORIGINS", "").split(",")
                                if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware, allow_origins=origins,
            allow_methods=["*"], allow_headers=["*"])
    if capability is not None and origins:
        raise ValueError("allow_origins / PROJECTS_CORS_ORIGINS (CORS) cannot be combined with the local capability gate")

    @app.get("/healthz")
    def _healthz():
        try:                                                  # agents' calls are refused while their audit log cannot be written
            getattr(getattr(app.state, "gateway_audit", None), "ready", lambda: None)()
        except Exception:  # noqa: BLE001 - the reason is in the server's log
            return JSONResponse({"status": "unhealthy", "reason": "the agent gateway's audit log cannot be written"}, status_code=503)
        return {"status": "ok"}

    @app.get("/api/projects")
    def _projects() -> List[dict]:
        return prov.projects()

    @app.get("/api/projects/{project_id}/overview")
    def _overview(project_id: str) -> dict:
        return prov.overview(project_id)

    @app.get("/api/projects/{project_id}/missions")
    def _missions(project_id: str) -> List[dict]:
        return prov.missions(project_id)

    @app.get("/api/projects/{project_id}/missions/{mission_id}")
    def _mission_detail(project_id: str, mission_id: str) -> dict:
        return prov.mission_detail(project_id, mission_id)

    @app.get("/api/projects/{project_id}/workflows")
    def _workflows(project_id: str) -> List[dict]:
        return prov.workflows(project_id)

    @app.get("/api/projects/{project_id}/attention")
    def _attention(project_id: str) -> List[dict]:
        return prov.attention(project_id)

    @app.get("/api/projects/{project_id}/priorities")
    def _priorities(project_id: str) -> dict:
        # The Priority Engine's cross-app 'what needs me?' surface. Optional on the provider — a
        # provider without it yields the honest empty state rather than an error.
        fn = getattr(prov, "priorities", None)
        if fn is None:
            from agentic_os.projects.pending import unsupported
            gone = unsupported()
            return {"summary": gone.cannot_tell() + ".", "surfaced": [], "deferred": [], "handled_automatically": 0, "abstained": 0,
                    "basis": "unavailable", "pending": gone.as_dict()}
        return fn(project_id)

    # ── Today (outcome-first AttentionItem feed). Anonymous callers get a per-session SIMULATED sandbox; the
    # approve path is the governed external-action path (exact-payload binding, single use, verified send).
    def _today_session(request: Request, x_demo_session: Optional[str]) -> str:
        return f"{demo_client_key(request)}|{(x_demo_session or '').strip()[:32]}"

    def _today_call(name: str, *args, **kw):
        from agentic_os.today import TodayError
        fn = getattr(prov, name, None)
        if fn is None:
            raise HTTPException(501, {"error": "unsupported", "detail": "this deployment does not provide Today"})
        from agentic_os.capture import CaptureError
        try:
            return fn(*args, **kw)
        except TodayError as e:
            raise HTTPException(e.status, e.as_dict())
        except CaptureError as e:                   # marking a reminder done saves its note first: the saved notes may be unusable (503)
            raise HTTPException(e.status, e.as_dict())

    def _capture_call(name: str, *args, **kw):
        from agentic_os.capture import CaptureError
        fn = getattr(prov, name, None)
        if fn is None:
            raise HTTPException(501, {"error": "unsupported", "detail": "this deployment does not provide capture"})
        try:
            return fn(*args, **kw)
        except CaptureError as e:
            raise HTTPException(e.status, e.as_dict())
        except Exception as e:                      # a Today refusal while linking (e.g. case vanished)
            from agentic_os.today import TodayError
            if isinstance(e, TodayError):
                raise HTTPException(e.status, e.as_dict())
            raise

    @app.post("/api/projects/{project_id}/capture")
    def _capture(project_id: str, req: _CaptureReq, request: Request,
                 x_demo_session: Optional[str] = Header(default=None)) -> dict:
        from agentic_os.capture import CaptureStoreError
        try:
            # the zone is passed only when the browser gave one, so that a provider that predates it is called as before
            clock = {k: v for k, v in (("tz", req.tz), ("tz_offset_minutes", req.tz_offset_minutes)) if v is not None}
            return _capture_call("capture", project_id, session=_today_session(request, x_demo_session),
                                 content=req.content, source=req.source, observed_at=req.observed_at,
                                 attachments=req.attachments, **clock)
        except HTTPException as e:
            # a note that could not be saved comes back with the answer, so that the person can send it again
            if e.status_code == 503 and isinstance(e.detail, dict) and e.detail.get("error") == "capture_unavailable" and "draft" not in e.detail:
                e.detail = {**e.detail, "draft": {"content": req.content, "source": req.source}}
            raise

    @app.get("/api/projects/{project_id}/capture")
    def _capture_list(project_id: str, request: Request, status: Optional[str] = None,
                      x_demo_session: Optional[str] = Header(default=None)) -> list:
        return _capture_call("capture_list", project_id, session=_today_session(request, x_demo_session), status=status)

    @app.post("/api/projects/{project_id}/capture/{capture_id}/resolve")
    def _capture_resolve(project_id: str, capture_id: str, req: _CaptureResolveReq, request: Request,
                         x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _capture_call("capture_resolve", project_id, capture_id, session=_today_session(request, x_demo_session),
                             case_id=req.case_id)

    @app.post("/api/projects/{project_id}/capture/{capture_id}/archive")
    def _capture_archive(project_id: str, capture_id: str, request: Request,
                         x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _capture_call("capture_archive", project_id, capture_id, session=_today_session(request, x_demo_session))

    @app.get("/api/projects/{project_id}/today")
    def _today(project_id: str, request: Request, x_demo_session: Optional[str] = Header(default=None)) -> dict:
        if getattr(prov, "today", None) is None:
            return {"project_id": project_id, "generated_at": 0, "basis": "unavailable", "simulated_actions": False,
                    "headline": "Today isn't available on this deployment.", "counts": {}, "items": [],
                    "handled_automatically": 0, "abstained": 0}
        return _today_call("today", project_id, session=_today_session(request, x_demo_session))

    @app.get("/api/projects/{project_id}/today/notifications")
    def _today_notifications(project_id: str, request: Request, x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_notifications", project_id, session=_today_session(request, x_demo_session))

    @app.post("/api/projects/{project_id}/today/notifications/ack")
    def _today_ack(project_id: str, req: _TodayAckReq, request: Request,
                   x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_ack", project_id, session=_today_session(request, x_demo_session), keys=req.keys)

    @app.put("/api/projects/{project_id}/today/notification-prefs")
    def _today_prefs(project_id: str, req: _TodayPrefsReq, request: Request,
                     x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_prefs", project_id, session=_today_session(request, x_demo_session),
                           **req.model_dump())

    @app.post("/api/projects/{project_id}/today/batch")
    def _today_batch(project_id: str, req: _TodayBatchReq, request: Request,
                     x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_batch", project_id, session=_today_session(request, x_demo_session),
                           action=req.action, item_ids=req.item_ids, seconds=req.seconds,
                           assignee=req.assignee, category=req.category)

    @app.post("/api/projects/{project_id}/today/batch/undo")
    def _today_undo(project_id: str, req: _TodayUndoReq, request: Request,
                    x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_undo", project_id, session=_today_session(request, x_demo_session), token=req.token)

    @app.get("/api/projects/{project_id}/today/{item_id}")
    def _today_item(project_id: str, item_id: str, request: Request, targets: Optional[str] = None,
                    identity_id: Optional[str] = None, x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_item", project_id, item_id, session=_today_session(request, x_demo_session),
                           targets=[t for t in (targets or "").split(",") if t] or None, identity_id=identity_id)

    @app.post("/api/projects/{project_id}/today/{item_id}/approve")
    def _today_approve(project_id: str, item_id: str, req: _TodayApproveReq, request: Request,
                       x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_approve", project_id, item_id, session=_today_session(request, x_demo_session),
                           expected_digest=req.payload_digest, targets=req.targets, identity_id=req.identity_id)

    @app.post("/api/projects/{project_id}/today/{item_id}/reconcile")
    def _today_reconcile(project_id: str, item_id: str, request: Request, manual: Optional[str] = None,
                         x_demo_session: Optional[str] = Header(default=None),
                         authorization: Optional[str] = Header(default=None)) -> dict:
        """Settle an unconfirmed send from a read (provider lookup + independent check). ``manual`` is a person's
        own statement ("delivered" | "not_delivered"). Never sends anything."""
        by = "user:operator"
        if manual is not None:
            # A person's own statement that it was / was not delivered closes the question, so it is accepted only
            # from an authenticated, authorised approver when real sends are possible. A provider wired to a real
            # adapter advertises that with ``today_live``; the sample/simulated Today has nothing real to settle.
            from agentic_os.projects.approver_auth import approving_actor  # noqa: PLC0415
            live = bool(getattr(prov, "today_live", lambda pid: False)(project_id))
            by = approving_actor(authorization, live=live, claimed="user:operator", publishing=False)
        return _today_call("today_reconcile", project_id, item_id,
                           session=_today_session(request, x_demo_session), manual=manual, by=by)

    @app.post("/api/projects/{project_id}/today/{item_id}/snooze")
    def _today_snooze(project_id: str, item_id: str, req: _TodaySnoozeReq, request: Request,
                      x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_snooze", project_id, item_id, session=_today_session(request, x_demo_session),
                           seconds=req.seconds)

    @app.post("/api/projects/{project_id}/today/{item_id}/dismiss")
    def _today_dismiss(project_id: str, item_id: str, request: Request,
                       x_demo_session: Optional[str] = Header(default=None)) -> dict:
        return _today_call("today_dismiss", project_id, item_id, session=_today_session(request, x_demo_session))

    @app.post("/api/projects/{project_id}/today/{item_id}/simulate-outcome")
    def _today_outcome(project_id: str, item_id: str, request: Request,
                       x_demo_session: Optional[str] = Header(default=None)) -> dict:
        # SAMPLE ONLY: lets the demo show a business outcome closing an item. A real provider observes
        # outcomes from the systems of record and does not implement this method.
        return _today_call("today_simulate_outcome", project_id, item_id,
                           session=_today_session(request, x_demo_session))

    @app.get("/api/projects/{project_id}/deployment-inspection")
    def _deployment_inspection(project_id: str) -> dict:
        # Phase 9 card. Optional on the provider — absent means the honest "not connected" state, not an error.
        fn = getattr(prov, "deployment_inspection", None)
        if fn is None:
            return {"mission": "Deployment Inspection", "target": "", "connected": False,
                    "boundary": {"inspection": "unavailable", "remediation": "unavailable"}, "kpis": [],
                    "findings": [], "findings_by_severity": {}, "finding_count": None,
                    "proposed_actions": [], "governed_action": None}
        return fn(project_id)

    @app.get("/api/projects/{project_id}/social-intelligence")
    def _social_intelligence(project_id: str) -> dict:
        fn = getattr(prov, "social_intelligence", None)
        if fn is None:
            return {"mission": "Social Intelligence", "sources": [], "observations": 0,
                    "opportunities": {"total": 0, "problem_signals": 0, "solution_seeking": 0,
                                      "commercial_intent_evidence": 0, "unknown_commercial_intent": 0},
                    "market_signals": 0, "proposed_actions": [], "opportunity_cards": [],
                    "data_source": "unavailable"}
        return fn(project_id)

    app.add_middleware(BodyLimitMiddleware, limit=MAX_BODY_BYTES)
    demo_outcomes = DemoOutcomeSandbox()
    app.state.demo_outcomes = demo_outcomes

    def _outcome_tenant(authorization: Optional[str], requested: Optional[str]) -> Optional[str]:
        """THE single tenant resolver for outcome + promotion routes. Today the tenant is taken from the
        request body (the control token is global, so it is a CLAIM, enforced only against the receipt's
        tenant). Swap this one function for a tenant-bound-token lookup to make it caller-derived."""
        return norm_tenant(requested)

    def _check_body_size(request: Request) -> None:
        cl = request.headers.get("content-length", "")
        if cl.isdigit() and int(cl) > MAX_BODY_BYTES:
            raise HTTPException(413, f"request body exceeds {MAX_BODY_BYTES} bytes")

    @app.post("/api/outcomes")
    def _record_outcome(req: _OutcomeReq, request: Request,
                        authorization: Optional[str] = Header(default=None),
                        x_demo_session: Optional[str] = Header(default=None)) -> dict:
        # Two lanes. AUTHORITATIVE (``Authorization`` header or ``authoritative: true``): bearer token
        # (503 unset / 401 wrong) + executed-intervention receipt + idempotency key; the only HTTP path into
        # the learning pipeline. Everything else is an anonymous DEMO write: sandboxed, labelled
        # demo/simulated, in memory, bounded; it never reaches OutcomeStore or the promotion cycle.
        _check_body_size(request)
        fn = getattr(prov, "record_outcome_event", None)
        if fn is None:
            return {"recorded": 0, "supported": False}
        if authorization is not None or req.authoritative:
            from agentic_os.mission.control_auth import require_control_token
            require_control_token(authorization)
            rec_fn = getattr(prov, "record_authoritative_outcome", None)
            if rec_fn is None:
                return {"recorded": 0, "supported": False}
            try:
                out = rec_fn(
                    intervention_id=req.intervention_id or req.decision_ref,
                    idempotency_key=req.idempotency_key, attribution_confidence=req.attribution_confidence,
                    observed_reward=req.observed_reward, reward_dimensions=req.reward_dimensions,
                    delay=req.delay, tenant_id=_outcome_tenant(authorization, req.tenant_id),
                    execution_ref=req.execution_ref,
                    mission_id=req.mission_id, source_app=req.source_app, action_kind=req.action_kind)
            except OutcomeRejected as e:
                raise HTTPException(e.status, e.detail)
            return {**out, "supported": True, "demo": False, "simulated": False, "authoritative": True}
        try:
            validate_outcome_numbers(observed_reward=req.observed_reward, reward_dimensions=req.reward_dimensions,
                                     delay=req.delay, attribution_confidence=req.attribution_confidence)
        except OutcomeRejected as e:
            raise HTTPException(e.status, e.detail)
        conf = 0.5 if req.attribution_confidence is None else req.attribution_confidence
        ip = demo_client_key(request)      # primary key; X-Demo-Session is only a sub-key
        sub = (x_demo_session or "").strip()[:32]
        res = demo_outcomes.add(f"{ip}|{sub}", group=ip, record={
            "source_app": req.source_app, "action_kind": req.action_kind, "candidate_id": req.candidate_id,
            "observed_reward": req.observed_reward, "reward_dimensions": dict(req.reward_dimensions),
            "attribution_confidence": conf, "delay": req.delay})
        return {"supported": True, "demo": True, "simulated": True, "namespace": "demo", "authoritative": False,
                "durable": False, "recorded": res.get("count", 0), "stored": res["stored"],
                "reason": res.get("reason", ""),
                "note": "anonymous demo event: sandboxed per session, never used as learning evidence"}

    @app.post("/api/projects/{project_id}/policy/promotion-cycle")
    def _promotion_cycle(project_id: str, body: Dict[str, Any] = Body(default={}),
                         authorization: Optional[str] = Header(default=None)) -> dict:
        # Evaluate the candidate policy against the held-out outcomes. DRY RUN by default; the active
        # policy changes only when the caller asks apply=true AND the deployment allows it
        # ($PROJECTS_ALLOW_POLICY_APPLY) AND the gate passes.
        fn = getattr(prov, "run_promotion_cycle", None)
        if fn is None:
            return {"supported": False}
        import os as _os
        allowed = _os.environ.get("PROJECTS_ALLOW_POLICY_APPLY", "").lower() in ("1", "true", "yes")
        want = bool((body or {}).get("apply", False))
        tenant = _outcome_tenant(authorization, (body or {}).get("tenant_id"))
        if want or tenant is not None:
            # applying mutates policy state; a tenant-scoped read exposes that tenant's evidence
            from agentic_os.mission.control_auth import require_control_token
            require_control_token(authorization)
        rep = fn(apply=bool(want and allowed), tenant_id=tenant)
        return {"supported": True, "promote": rep.decision.promote, "reasons": list(rep.decision.reasons),
                "promoted": rep.promoted, "apply_requested": want, "apply_allowed": allowed,
                "active_version": rep.active.version, "candidate_version": rep.candidate.version,
                "n_test": rep.result.n_test, "relative_improvement": rep.result.relative_improvement,
                "baseline": rep.result.baseline}

    @app.get("/api/projects/{project_id}/discovery")
    def _discovery(project_id: str) -> List[dict]:
        return prov.discovery(project_id)

    @app.get("/api/projects/{project_id}/apps")
    def _apps(project_id: str) -> List[dict]:
        if connections is not None:
            # The desktop app: what can be connected here and what is, from the connections the person made (never a simulated state).
            from agentic_os.products import extend_apps as _extend_desktop_apps
            return enabled_apps(_extend_desktop_apps(prov, connections.catalogue_rows()), enabled_selection())
        # Prefer the live Integration Plane guides when the connector plugin is installed,
        # overlaying the provider's live connection set; else the sample provider (also stateful).
        guided = apps_from_setup_guides(getattr(prov, "connected", None))
        apps = guided if guided is not None else prov.apps(project_id)
        from agentic_os.products import extend_apps as _extend_apps
        apps = _extend_apps(prov, apps)             # product rows (health, capabilities, why-unavailable); a no-op without products
        # Offer only the deployment's enabled apps ($PROJECTS_APPS); unset = all. Applies to the
        # live-guide path too (prov.apps already filters, so the sample path stays idempotent).
        return enabled_apps(apps, enabled_selection())

    def _connections_call(fn: Callable[[], dict]) -> dict:
        from .app_connections import ConnectionsError
        try:
            return fn()
        except ConnectionsError as e:
            raise HTTPException(e.status, e.text)

    @app.post("/api/apps/{provider}/connect")
    def _connect_app(provider: str, body: Optional[Dict[str, Any]] = Body(default=None)) -> dict:
        if connections is not None:
            # The desktop app: check the submitted credential with the app, keep it only if it was accepted (agentic_os/app_connections.py).
            return _connections_call(lambda: connections.connect(provider, (body or {}).get("fields")))
        # Simulated connect (no hosted OAuth app configured) — flips readiness for the demo. Once hosted OAuth is
        # configured (or was meant to be), the connected flag may only be set by the real flow.
        if _get_hosted() is not None or _HOSTED_BROKEN:
            raise HTTPException(403, "use the hosted connect flow")
        return prov.connect_app(provider)

    @app.get("/api/apps/connect-info")
    def _apps_connect_info() -> dict:
        """The desktop app: where a key is kept and what a connection does in this version, and the business applications the dashboards read."""
        if connections is None:
            raise HTTPException(404, "connections on this deployment are configured by its operator")
        return connections.connect_info()

    @app.post("/api/apps/{provider}/disconnect")
    def _disconnect_app(provider: str) -> dict:
        """The desktop app: delete the stored credential of a connected app and forget the connection."""
        if connections is None:
            raise HTTPException(404, "connections on this deployment are configured by its operator")
        return _connections_call(lambda: connections.disconnect(provider))

    @app.post("/api/apps/{provider}/check")
    def _check_app(provider: str) -> dict:
        """The desktop app: check the stored credential of a connected app with the app again."""
        if connections is None:
            raise HTTPException(404, "connections on this deployment are configured by its operator")
        return _connections_call(lambda: connections.check(provider))

    @app.post("/api/apps/{provider}/connect/start")
    def _connect_start(provider: str, authorization: Optional[str] = Header(default=None)) -> dict:
        """Begin hosted OAuth: return the provider consent URL the browser should open. Falls
        back to the simulated connect when no ReDevOps OAuth app is registered for the provider."""
        if connections is not None:
            raise HTTPException(409, "Enter the key on the app's card and press Connect & verify.")
        hosted = _get_hosted()
        if hosted is None and _HOSTED_BROKEN:
            # credentials are configured: never degrade to the simulated flag
            raise HTTPException(503, "hosted OAuth is configured but unavailable")
        if hosted is not None and hosted.available(provider):
            from agentic_os.mission.control_auth import require_control_token
            require_control_token(authorization)
            try:
                import hashlib as _hl
                started = hosted.start(provider, principal=_hl.sha256((authorization or "").encode()).hexdigest())
            except RuntimeError as e:
                raise HTTPException(429, str(e))
            return {"hosted": True, "authorize_url": started["authorize_url"], "state": started["state"]}
        if hosted is not None:
            raise HTTPException(403, "use the hosted connect flow")
        return {"hosted": False, "authorize_url": None, "connected": prov.connect_app(provider)}

    @app.get("/api/apps/connect/callback", response_class=HTMLResponse)
    def _connect_callback(code: str = "", state: str = "", realmId: str = ""):
        """The hosted redirect target: exchange the code, store the token, verify, and reflect
        the connection in the projections. Returns a small page the user closes."""
        hosted = _get_hosted()
        if hosted is None:
            return HTMLResponse("<p>Hosted OAuth is not configured on this deployment.</p>", status_code=400)
        outcome = hosted.callback(code, state, {"realmId": realmId}) if realmId else hosted.callback(code, state)
        if outcome.connected:
            prov.connect_app(outcome.provider)  # reflect in /apps + template readiness
            body = (f"<h2>&#10003; Connected {_html.escape(str(outcome.provider))}</h2>"
                    f"<p>{_html.escape(str(outcome.state))} · you can close this tab and return to Projects.</p>")
            return HTMLResponse(_callback_page(body))
        return HTMLResponse(_callback_page(f"<h2>Couldn't connect</h2><p>{_html.escape(str(outcome.detail))}</p>"), status_code=400)

    @app.get("/api/projects/{project_id}/sources")
    def _sources(project_id: str) -> List[dict]:
        if desktop is not None:
            desktop.sweep()
        return prov.sources(project_id)

    @app.get("/api/projects/{project_id}/runtime")
    def _runtime(project_id: str) -> dict:
        return prov.runtime(project_id)

    @app.get("/api/projects/{project_id}/templates")
    def _templates(project_id: str) -> List[dict]:
        return prov.templates(project_id)

    @app.get("/api/projects/{project_id}/activity")
    def _activity(project_id: str) -> List[dict]:
        if connections is not None:                  # the desktop app: apps connected, checked and disconnected here are real events
            return connections.activity() + list(prov.activity(project_id))
        return prov.activity(project_id)

    @app.post("/api/sidekick")
    def _sidekick(req: _SidekickReq, request: Request) -> dict:
        return sidekick_reply(req.ctx, req.text, prov, context=getattr(request.app.state, "user_context", None))

    @app.get("/api/sidekick/help")
    def _sidekick_help() -> List[dict]:
        # The canonical stack questions Sidekick can answer authoritatively — for a "what can I
        # ask" surface (how creds are handled, is my data local/cloud, what can a connected app see…).
        from agentic_os.stack_knowledge import help_questions
        return list(help_questions())

    # ── application directory: Open App / Open Record / Inspect Execution LINKS from configured routes ──
    # Links only: no proxy, no redirect, no credential, session or launch code is ever forwarded. What a caller
    # sees is computed here from its permission ceiling; an app outside it is indistinguishable from a missing one.
    from .app_directory import DirectoryNotFound, ceiling_from_env, directory_from_env
    directory = app_directory if app_directory is not None else directory_from_env()
    dir_ceiling = ceiling if ceiling is not None else ceiling_from_env()
    gate_on = capability is not None

    def _principal(request: Request) -> Any:
        try:
            if principal_resolver is not None:
                return principal_resolver(request)
            if gate_on:      # the capability gate already authenticated the (single, local) session holder
                from .overlays import identity_provider
                return identity_provider().authenticate("")
        except Exception:    # noqa: BLE001 - an identity failure is "no principal", never "everyone"
            return None
        return None          # the legacy open surface has no authenticated principal: fail closed

    def _not_found() -> HTTPException:
        return HTTPException(status_code=404, detail="not found")

    def _invalid() -> HTTPException:
        return HTTPException(status_code=422, detail={"code": "invalid_record_reference"})   # never echoes the value

    @app.get("/api/app-directory")
    def _app_directory(request: Request) -> dict:
        who = _principal(request)
        if who is None:
            return {"apps": [], "notice": _DIRECTORY_NOTICE}
        return {"apps": directory.listing(who, dir_ceiling)}

    async def _body(request: Request, model: Any) -> Any:
        """Parse the JSON body ourselves: FastAPI's default 422 echoes the offending input, and these requests
        carry the references being validated. Small bodies only; anything malformed is one generic 422."""
        raw = await request.body()
        if len(raw) > 8192:
            raise _invalid()
        try:
            return model.model_validate_json(raw)
        except Exception:    # noqa: BLE001 - pydantic ValidationError / bad JSON: never reflected back
            raise _invalid() from None

    @app.post("/api/app-directory/record-link")
    async def _app_directory_record(request: Request) -> dict:
        req = await _body(request, _RecordLinkReq)
        who = _principal(request)
        if who is None:
            raise _not_found()
        try:
            return directory.record_link(who, dir_ceiling, req.app, req.kind, req.params)
        except DirectoryNotFound:
            raise _not_found() from None
        except ValueError:
            raise _invalid() from None

    @app.post("/api/app-directory/ref-link")
    async def _app_directory_ref(request: Request) -> dict:
        req = await _body(request, _RefLinkReq)
        who = _principal(request)
        if who is None:
            raise _not_found()
        try:
            return directory.ref_link(who, dir_ceiling, req.ref)
        except DirectoryNotFound:
            raise _not_found() from None
        except ValueError:
            raise _invalid() from None

    @app.get("/api/app-directory/receipts/{mission_id}")
    def _app_directory_receipt(mission_id: str, request: Request) -> dict:
        if not _MISSION_ID.fullmatch(mission_id):
            raise _not_found()
        who = _principal(request)
        if who is None:
            return {"records": [], "inspect": [], "notice": _DIRECTORY_NOTICE}
        fn = getattr(prov, "mission_receipt", None)
        if fn is None:
            return {"records": [], "inspect": [],
                    "notice": "This deployment's provider does not expose runtime receipts, so there is nothing to link."}
        receipt = fn(mission_id)
        if not receipt:
            raise _not_found()
        return directory.links_for_receipt(who, dir_ceiling, receipt)

    @app.post("/api/sources/propose")
    def _propose(req: _ProposeSourcesReq, request: Request) -> dict:
        out = propose_sources(req.project_id, req.text, demo_defaults=bool(getattr(prov, "serves_fixtures", True))).to_dict()
        if desktop is not None:         # remember which folders THIS session was offered: the user's pick that a later confirm must match
            desktop.note_proposal(request, req.project_id, out.get("sources", []))
        return out

    @app.post("/api/sources/confirm")
    def _confirm(req: _ConfirmSourcesReq, request: Request, authorization: Optional[str] = Header(default=None)) -> List[dict]:
        # A ``files`` source makes THIS server walk a client-chosen path, so an anonymous caller may only
        # confirm folders under an operator-allowed root ($PROJECTS_SOURCE_ROOTS); anything else needs the
        # control token (fail closed: 503 when unset, 401 when wrong).
        # Behind the desktop gate with no control token configured, the sidecar's own authority decides instead (the validated launch session,
        # a folder picked in a proposal, the folder policy, an audit record); see agentic_os/desktop_sources.py.
        try:
            if desktop is not None and desktop.available():
                out = desktop.confirm(request, project_id=req.project_id, confirmed_by=req.confirmed_by, sources=req.sources, prov=prov,
                                      connect=lambda *a, **k: confirm_and_connect_sources(*a, **k), roots=_source_roots())
                _remember_places(app, out)
                return out
            specs = authorize_source_locations(req.sources, authorization)
            out = confirm_and_connect_sources(req.project_id, specs, req.confirmed_by)
            keep = getattr(prov, "remember_sources", None)       # the sample provider lists what was confirmed, this session only
            if keep is not None:
                keep(req.project_id, out)
            return out
        except ValueError as e:     # an unknown kind / access_mode / indexing_policy / embedded NUL is the caller's mistake (422), not a server fault (UIA-05)
            raise HTTPException(status_code=422, detail=[{"loc": ["body", "sources"], "msg": str(e)[:200], "type": "value_error"}]) from None

    @app.post("/api/sources/remove")
    def _remove_source(req: _RemoveSourceReq, request: Request, authorization: Optional[str] = Header(default=None)) -> dict:
        # Forget a source that was registered in this process. Desktop: the validated launch session (it takes effect on the next request).
        # Hosted: the control token, like a confirm outside the allowed roots.
        if desktop is not None and desktop.available():
            return desktop.remove(request, project_id=req.project_id, source_id=req.source_id, prov=prov)
        from agentic_os.mission.control_auth import require_control_token
        require_control_token(authorization)
        forget = getattr(prov, "forget_source", None)
        if forget is None or not forget(req.project_id, req.source_id):
            raise HTTPException(404, detail={"code": "source_not_found", "message": "No such registered source.", "path": ""})
        return {"removed": True, "source_id": req.source_id}

    # ── mission drill-down + the data-source report. Registered here, ahead of the UI's catch-all mount below. Read-only GET routes
    # (no write route, so no entry in PROJECTS_ROUTE_POLICIES); absent entirely when no runtime-backed store is configured.
    from .drilldown.mount import DrilldownMount, drilldown_from_env, sample_report
    dd_cfg = drilldown if drilldown is not None else drilldown_from_env()
    dd = DrilldownMount(dd_cfg, capability) if dd_cfg is not None else None
    if dd is not None:
        dd.install(app)

    @app.get("/api/ui-config")
    def _ui_config(request: Request) -> dict:
        """Where this server's data comes from (aos.ui-config/v1). The UI takes its Sample chip and every sample-versus-recorded
        decision from this, never from a build flag."""
        return dd.report(request, prov) if dd is not None else sample_report(prov)

    # Governed Agent Gateway — let an EXTERNAL agent (Claude/ChatGPT/Cursor) reach a read-only,
    # governed slice of this deployment over MCP + REST. Opt-in: mounted only when
    # AGENT_GATEWAY_TOKEN is set. Every call runs the one governed path (permissions → egress →
    # audit); writes/mission-delegation are NOT exposed here (read-only surface).
    app.state.desktop_ui = capability is not None
    gateway_mounted = mount_agent_gateway(app, prov)
    _approval_policies = mount_approvals(app, prov)
    if capability is not None:                       # the installed app's screen: approvals, agents and applications as JSON
        from agentic_os.local_agents import LocalAgentStore
        from agentic_os.projects import desktop_api
        _pages = getattr(app.state, "approval_pages", None)
        from agentic_os.projects.pending import PendingDecisions
        _writes = getattr(app.state, "governed_writes", None)
        _pending = PendingDecisions(_pages.center, epoch=_authorization_epoch,
                                    health=_writes.records_problem if _writes is not None else (lambda: "")) if _pages is not None else None
        app.state.pending_decisions = _pending
        if _pending is not None:                       # a session that ends (sign-out, expiry) takes what was kept for it
            capability.add_session_end_listener(_pending.forget)
        _approval_policies = {**_approval_policies, **desktop_api.mount(
            app, center=_pages.center if _pages is not None else None, pending=_pending, agents=LocalAgentStore.from_env(),
            app_store=getattr(app.state, "app_store", None), grantable=lambda: getattr(app.state, "local_grantable", {}))}
        if _pages is not None and hasattr(prov, "pending_decisions"):
            prov.pending_decisions = _pending_for_local_person(_pending)
        # Settings for the one person at the app: Members, Security and Retention from what this process sees (agentic_os/projects/local_settings.py)
        from agentic_os.projects import local_settings
        import os as _os_ls

        def _settings_context_dir() -> str:
            try:
                from agentic_os.user_context import store as _ucs_ls
                return str(_ucs_ls.from_env().dir)
            except Exception:  # noqa: BLE001 - no context store: the item is not listed
                return ""

        def _settings_data_root() -> str:
            _d = getattr(app.state, "desktop_sources", None)
            _a = getattr(getattr(_d, "audit", None), "path", "")
            return _os_ls.path.dirname(_os_ls.path.dirname(_os_ls.path.abspath(_a))) if _a else ""
        _approval_policies = {**_approval_policies, **local_settings.mount(
            app, provider=prov, capability=capability, agents=LocalAgentStore.from_env(), context_dir=_settings_context_dir,
            data_root=_settings_data_root)}
        # "Your context": what the person tells Sidekick and their applications about how they work (agentic_os/user_context)
        from agentic_os.projects import context_api
        from agentic_os.sidekick import followup as _followup
        from agentic_os.sidekick.capability import default_registry as _caps
        from agentic_os.user_context import store as _ucs
        _followup.register(_caps)
        if LocalAgentStore.from_env() is not None:                  # an installed desktop (its per-user directory is set), as for the agent routes above
            _approval_policies = {**_approval_policies, **context_api.mount(
                app, store=_ucs.from_env(), app_store=getattr(app.state, "app_store", None), registry=_caps)}
            # one view of the installation's models, connected apps and linked suite services (agentic_os/installation_config.py), and what Summary
            # and "Your stack" report from it (audit TF-1)
            from agentic_os import installation_config as _ic
            from agentic_os.projects import config_api
            _egress = app.state.user_context.egress
            _cfg = _ic.for_desktop(connections=connections, egress=_egress)
            _ic.watch(_cfg)
            _approval_policies = {**_approval_policies, **config_api.mount(app, config=_cfg)}
            if hasattr(prov, "model_view"):
                prov.model_view = lambda: _ic.runtime_models(_egress)
                prov.connections_view = lambda: _ic.connected_apps(connections)
        # a person confirms or rejects a model-proposed contract figure (owner decision D-A7); off with document answers, and offered only
        # where a confirmation backend exists (agentic_os/knowledge/confirmations.py, TODO(P5))
        from agentic_os.knowledge import confirmations as _confirmations
        from agentic_os.projects import facts_api
        import os as _os_fc
        _desk = getattr(app.state, "desktop_sources", None)
        _audit = getattr(_desk, "audit", None)
        _approval_policies = {**_approval_policies, **facts_api.mount(app, backend=_confirmations.default_backend(
            _os_fc.path.join(_os_fc.path.dirname(_os_fc.path.abspath(_audit.path)), "fact-decisions.jsonl") if _audit is not None else None, _audit))}

    else:
        _pages = getattr(app.state, "approval_pages", None)
        if _pages is not None and hasattr(prov, "pending_decisions"):
            prov.pending_decisions = _pending_for_signed_in_person(_pages, prov, getattr(app.state, "governed_writes", None))

        @app.get("/api/desktop")
        def _not_the_desktop_app() -> dict:
            """The UI asks every server whether it is the installed app; this one is not, so it offers none of that app's own screens."""
            return {"desktop": False}

    # Serve the bundled Projects UI at the SAME origin as the API (no CORS) — mounted LAST so
    # the /api routes above always win. The UI is built with VITE_PROJECTS_API="/", so it calls
    # this service's /api directly. `pip install 'agentic-os[projects]'` ships the bundle.
    ui = _ui_dir()
    public: Any = frozenset()
    if ui is not None:
        if capability is not None:
            from .local_capability_ui import install_ui_bootstrap
            public = install_ui_bootstrap(app, ui, base_path)   # index.html + shim + About pages, ahead of the mount
        else:
            # hosted deployment without the gate: the About pages are static and public anyway; register them so the UI's link works
            from .about_ui import install_about
            install_about(app, base_path)
        from agentic_os.safe_static import SafeStaticFiles as StaticFiles

        from agentic_os.projects.operator_gate import gate_enabled as _gate_enabled
        _gated = _gate_enabled()

        class _UiFiles(StaticFiles):
            """The UI bundle with the cache lifetimes its files can honestly have. A build names its scripts and styles by content
            hash (``assets/index-<hash>.js``): the same name is the same bytes forever, so a browser and an edge keep them for a
            year without asking. The page itself names those files, so it is revalidated on every visit and a new build shows at
            once. Without this every visit re-asked for each file through the whole network path before drawing anything."""

            async def get_response(self, path, scope):
                resp = await super().get_response(path, scope)
                if resp.status_code == 200:
                    hashed = path.replace("\\", "/").startswith("assets/") and re.search(r"-[A-Za-z0-9_-]{8,}\.(?:js|css|woff2?|png|jpg|svg)$", path)
                    # Behind the sign-in gate NOTHING may be kept by a shared cache: an edge that stored a "public" file would hand
                    # it to the next caller without asking this server, i.e. without the gate. There the files are cacheable by the
                    # signed-in person's own browser only.
                    scope_ = "private" if _gated else "public"
                    resp.headers["Cache-Control"] = f"{scope_}, max-age=31536000, immutable" if hashed else "no-cache"
                return resp
        app.mount("/", _UiFiles(directory=str(ui), html=True), name="projects-ui")
    if capability is not None:
        app.state.local_public_paths = public

    # F22: the same enforcement layer the apps use. In the production profile a write route with no policy, or without an authenticated
    # context, is refused before the handler runs; elsewhere nothing is blocked (the demo keeps working).
    from agentic_os.app_kit import route_authz as _route_authz
    from agentic_os.projects_route_policy import AGENT_GATEWAY_ROUTE_POLICIES, APP as _APP, PROJECTS_ROUTE_POLICIES
    _route_authz.install(app, _APP, {**PROJECTS_ROUTE_POLICIES, **(AGENT_GATEWAY_ROUTE_POLICIES if gateway_mounted else {}),
                                     **_product_policies, **_dashboard_policies, **_approval_policies,
                                     **getattr(app.state, "agent_gateway_policies", {})})

    # The local capability gate is installed LAST so it is the OUTERMOST middleware (Starlette runs the last-added first):
    # an unauthenticated desktop caller is refused before route authorization runs. With a base path, mounted_app gates
    # the OUTER app instead.
    if capability is not None and not base_path:
        from .local_capability import install
        install(app, capability, public_paths=public)

    # An optional sign-in in front of everything (PROJECTS_OPERATOR_GATE=1): added last, so it is the outermost layer and a
    # refused request reaches no route, no static file and no other middleware. See agentic_os/projects/operator_gate.py.
    from agentic_os.projects.operator_gate import OperatorGateMiddleware as _OperatorGate, gate_enabled as _gate_enabled
    if _gate_enabled():
        _pages = getattr(app.state, "approval_pages", None)
        _open = frozenset(getattr(app.state, "agent_gateway_open_routes", frozenset()))
        if _pages is not None:
            from agentic_os.projects.approval_pages import OPEN_ROUTES as _APPROVAL_OPEN
            _open |= _APPROVAL_OPEN
        app.add_middleware(_OperatorGate, agent_check=getattr(app.state, "agent_gateway_gate_check", None),
                           open_routes=_open, session_check=_pages.gate_admits if _pages is not None else None,
                           agent_challenge=getattr(app.state, "agent_gateway_challenge", ""))

    return app


def _ui_dir() -> Optional["Path"]:
    """The built Projects UI directory: ``$PROJECTS_UI_DIR`` if set, else the bundle vendored at
    ``agentic_os/projects_ui/``. Returns None when no build is present (API-only)."""
    import os
    from pathlib import Path
    candidates = []
    env = os.environ.get("PROJECTS_UI_DIR")
    if env:
        candidates.append(Path(env))
    candidates.append(Path(__file__).resolve().parent / "projects_ui")
    for c in candidates:
        if (c / "index.html").is_file():
            return c
    return None


def mounted_app(base_path: str = "", provider: Optional[ProjectionProvider] = None, **kw) -> FastAPI:
    """Build the app, optionally under a base path (e.g. ``/projects``) so it can be fronted at
    a URL sub-path — cloudflared routes ``demo.redevops.io/projects`` → this service without
    stripping, so the app serves ``/projects/api`` + ``/projects/`` (the UI must be built with a
    matching ``base``). Without ``base_path`` the app serves at the origin root."""
    base = (base_path or "").rstrip("/")
    inner = create_app(provider, base_path=base, **kw)
    if not base:
        return inner
    import contextlib

    @contextlib.asynccontextmanager
    async def _lifespan(_outer):
        # a parent never runs a mounted application's own lifespan, and the app's lives there (the MCP session manager)
        async with inner.router.lifespan_context(inner) as state:
            yield state

    outer = FastAPI(title="ReDevOps Projects", version="0.1.0", lifespan=_lifespan)
    outer.mount(base, inner)   # Starlette strips the prefix before the inner app sees it
    if getattr(inner.state, "desktop_sources", None) is not None:      # a mounted app's own lifespan is not run: the outer one closes it
        from .desktop_sources import close_on_shutdown
        close_on_shutdown(outer, inner.state.desktop_sources)
    if kw.get("capability") is not None:     # the gate must wrap the outermost app (its /docs too)
        from .local_capability import install
        install(outer, kw["capability"], base_path=base, public_paths=inner.state.local_public_paths)
    return outer


def main() -> None:
    """Console entrypoint (``agentic-os-projects`` / the sidecar's ``serve``): serve the Projects UI + API
    on one origin behind the local capability gate. See :mod:`agentic_os.local_serve`.

    Hosted deployments (the container image, the chart) that sit behind their own control-plane token gating
    and edge controls opt out explicitly with ``AGENTIC_OS_LOCAL_CAPABILITY=off``; that path is exactly what
    ``origin/main`` ran (secrets bootstrap, ``PROJECTS_HOST``/``PROJECTS_PORT``/``PROJECTS_BASE_PATH``)."""
    from .local_serve import serve
    serve()


# Module-level app for `uvicorn agentic_os.projects_api:app` (honours $PROJECTS_BASE_PATH).
import os as _os
app = mounted_app(_os.environ.get("PROJECTS_BASE_PATH", ""))
