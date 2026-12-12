"""Who may receive what a person wrote or registered: explicit, per endpoint, per category, revocable. Nothing is implied by configuration.

A model endpoint that is merely CONFIGURED (``SIDEKICK_MODEL_BASE_URL``, a settings file) receives nothing from the installed app. To send anything, the
person authorizes THAT endpoint for named categories of their own content:

    question    the words they typed to Sidekick
    context     entries from "Your context" (their terms, notes, objectives and preferences)
    knowledge   passages from documents they registered
    app_state   records and figures from their applications

The decision (``decide``) is the governed router's (``agentic_os.governance.routing``): fail-closed, no public fallback, in-boundary endpoints first, an
endpoint's classification ceiling (here: the most sensitive category it was authorized for) enforced. Whether an endpoint is INSIDE the person's trust
boundary is CHECKED (``llm._is_in_boundary_host``), never taken from what was typed; an endpoint outside it needs a separate, explicit ``allow_external``.
One attempt, one endpoint: a failure never falls through to another provider. A key is named by an environment variable NAME and read at the moment of use;
no key, URL credential or secret is ever stored here. The audit records the endpoint, the categories, counts, sizes and a digest of what was sent, never
the content.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from agentic_os._platform import files, locks
from agentic_os.governance.classification import DataClassification as DC
from agentic_os.governance.policy import PrivacyMode
from agentic_os.governance.routing import ExecutionBoundary, GovernedModelRouter, ModelEndpoint, ModelRequest, RoutingRefused, TaskClass
from agentic_os.user_context.model import ContextError

SCHEMA = "aos.model-egress/v1"
FILE = "model-egress.json"
AUDIT = "model-egress-audit.jsonl"
CATEGORIES = ("question", "context", "knowledge", "app_state")
CLASSIFICATION = {"question": DC.INTERNAL, "context": DC.CUSTOMER_CONFIDENTIAL, "knowledge": DC.CUSTOMER_CONFIDENTIAL, "app_state": DC.CUSTOMER_CONFIDENTIAL}
CATEGORY_WORDS = {"question": "the words you type to Sidekick", "context": "entries from Your context", "knowledge": "passages from documents you registered",
                  "app_state": "records and figures from your applications"}
MAX_ENDPOINTS = 10
_KEY_ENV = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
ENV_ENDPOINTS = ("SIDEKICK_MODEL_BASE_URL", "REDEVOPS_LLM_BASE_URL")


@dataclass(frozen=True)
class Authorization:
    id: str
    url: str
    model: str
    boundary: str                       # "inside" | "outside": CHECKED when authorized
    categories: Tuple[str, ...]
    key_env: str = ""
    note: str = ""
    authorized_at: float = 0.0
    authorized_by: str = ""

    def public(self) -> Dict[str, Any]:
        return {"id": self.id, "url": self.url, "model": self.model, "boundary": self.boundary, "categories": list(self.categories), "key_env": self.key_env,
                "note": self.note, "authorized_at": self.authorized_at, "authorized_by": self.authorized_by}


@dataclass
class Decision:
    permitted: bool
    reason: str
    authorization: Optional[Authorization] = None
    categories: Tuple[str, ...] = ()


def _boundary_check(url: str) -> bool:
    from agentic_os.app.llm import _is_in_boundary_host
    return _is_in_boundary_host(url)


def normalize_base(url: str) -> str:
    """The base address the app talks to: no trailing slash, and without a trailing ``/v1`` or ``/v1/chat/completions`` (the client adds its own path, so
    ``http://host:8000/v1`` would otherwise become ``/v1/v1/chat/completions`` and fail without a word)."""
    u = (url or "").strip().rstrip("/")
    for tail in ("/chat/completions", "/v1"):
        if u.endswith(tail):
            u = u[: -len(tail)].rstrip("/")
    return u


def _clean_url(raw: Any) -> str:
    u = str(raw or "").strip()
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.query or p.fragment or len(u) > 300 or "\x00" in u:
        raise ContextError("bad_url", "Give the endpoint's base address, like http://127.0.0.1:8000 (no password, query or fragment in it).")
    return normalize_base(u)


class ModelEgress:
    def __init__(self, directory: "str | os.PathLike[str]", *, clock: Callable[[], float] = time.time, in_boundary: Callable[[str], bool] = _boundary_check,
                 environ: Optional[Dict[str, str]] = None):
        self.dir = Path(os.fspath(directory))
        self.path = self.dir / FILE
        self.audit_path = self.dir / AUDIT
        self._lock = self.dir / (FILE + ".lock")
        self._clock, self._in_boundary = clock, in_boundary
        self._environ = environ

    # ── the person's authorizations ───────────────────────────────────────────────────────────────────────
    def _read(self) -> Tuple[List[Authorization], str]:
        if not self.path.exists():
            return [], "empty"
        try:
            doc = json.loads(files.read_regular(self.path).decode("utf-8"))
            if doc.get("schema") != SCHEMA:
                raise ValueError
            out = []
            for d in doc.get("endpoints", []):
                cats = tuple(c for c in d.get("categories", []) if c in CATEGORIES)
                if cats and d.get("boundary") in ("inside", "outside"):
                    out.append(Authorization(str(d["id"]), str(d["url"]), str(d.get("model", "")), d["boundary"], cats, str(d.get("key_env", "")),
                                             str(d.get("note", ""))[:200], float(d.get("authorized_at", 0)), str(d.get("authorized_by", ""))))
            return out, "ok"
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return [], "corrupt"                                                # an unreadable file authorizes nothing

    def list(self) -> List[Authorization]:
        return self._read()[0]

    def state(self) -> str:
        return self._read()[1]

    def _write(self, rows: List[Authorization]) -> None:
        files.atomic_write(self.path, json.dumps({"schema": SCHEMA, "endpoints": [r.public() for r in rows]}, indent=1, sort_keys=True).encode("utf-8"))

    def authorize(self, url: Any, *, categories: Iterable[str], model: str = "", allow_external: bool = False, key_env: str = "", note: str = "",
                  actor: str = "person") -> Authorization:
        u = _clean_url(url)
        cats = tuple(c for c in CATEGORIES if c in set(categories or ()))
        if not cats or set(categories or ()) - set(CATEGORIES):
            raise ContextError("bad_categories", f"Choose what this endpoint may receive: {', '.join(CATEGORIES)}.")
        if key_env and not _KEY_ENV.match(str(key_env)):
            raise ContextError("bad_key_env", "Name the environment variable that holds the key (upper-case letters, digits and underscores), not the key itself.")
        inside = bool(self._in_boundary(u))
        if not inside and not allow_external:
            raise ContextError("external_not_allowed", "That address is outside your trust boundary: what you authorize would leave this computer's network. "
                                                      "Confirm that you want this explicitly.")
        files.ensure_private_dir(self.dir)
        with locks.file_lock(str(self._lock), timeout=10.0):
            rows, st = self._read()
            if st == "corrupt":
                raise ContextError("store_unavailable", "The endpoint settings file cannot be read; nothing was changed.")
            rows = [r for r in rows if not (r.url == u and r.model == model)]
            if len(rows) >= MAX_ENDPOINTS:
                raise ContextError("too_many", f"At most {MAX_ENDPOINTS} endpoints.")
            a = Authorization("me_" + secrets.token_hex(5), u, str(model)[:100], "inside" if inside else "outside", cats, key_env, str(note)[:200], round(self._clock(), 3), actor)
            self._write(rows + [a])
        self.audit("authorize", endpoint=a.id, boundary=a.boundary, categories=",".join(cats), actor=actor)
        return a

    def revoke(self, auth_id: str, *, actor: str = "person") -> bool:
        files.ensure_private_dir(self.dir)
        with locks.file_lock(str(self._lock), timeout=10.0):
            rows, st = self._read()
            keep = [r for r in rows if r.id != auth_id]
            if st == "corrupt" or len(keep) == len(rows):
                return False
            self._write(keep)
        self.audit("revoke", endpoint=auth_id, actor=actor)
        return True

    # ── the decision ──────────────────────────────────────────────────────────────────────────────────────
    def decide(self, categories: Iterable[str], *, data_use: Any = None) -> Decision:
        """``data_use`` (optional): a ``DataUseCheck`` naming provider-labelled data that would go with the request. The person's
        authorization is necessary, not sufficient: the provider's terms must also allow that data to reach this endpoint."""
        need = tuple(c for c in CATEGORIES if c in set(categories))
        if not need:
            return Decision(False, "nothing to send")
        rows = [a for a in self.list() if set(need) <= set(a.categories)]
        if not rows:
            return Decision(False, "no endpoint is authorized to receive: " + ", ".join(CATEGORY_WORDS[c] for c in need), categories=need)
        # Which authorized address serves the question is decided HERE, not left to the router: an address inside the person's network first (as before), then the
        # one the app is configured with, then the most recently authorized (then by id), never an arbitrary one. The others stay authorized but are not used.
        env = os.environ if self._environ is None else self._environ
        configured = {normalize_base(env[n]) for n in ENV_ENDPOINTS if (env.get(n) or "").strip()}
        rows = sorted(rows, key=lambda a: (a.boundary != "inside", a.url not in configured, -a.authorized_at, a.id))[:1]
        endpoints, by_model = [], {}
        for a in rows:
            ceiling = max((CLASSIFICATION[c] for c in a.categories), key=lambda d: d.rank)
            me = ModelEndpoint(model_id=a.id, provider="authorized", boundary=ExecutionBoundary.IN_BOUNDARY if a.boundary == "inside" else ExecutionBoundary.EXTERNAL,
                               accepts=ceiling, network_route=a.url, external_data_processor=a.boundary == "outside")
            endpoints.append(me)
            by_model[a.id] = a
        # the person's authorization of an outside endpoint IS the deliberate choice that "open" mode names; with none, nothing outside is even eligible
        mode = PrivacyMode.OPEN if any(a.boundary == "outside" for a in rows) else PrivacyMode.STRICT_PRIVATE
        router = GovernedModelRouter(endpoints, mode=mode)
        try:
            chosen = router.require_route(ModelRequest(task="sidekick", task_class=TaskClass.BUSINESS_REASONING, classifications=tuple(CLASSIFICATION[c] for c in need)))
        except RoutingRefused as e:
            return Decision(False, str(e), categories=need)
        picked = by_model[chosen.model_id]
        if data_use is not None:                                                # provider terms are checked on top of the person's say-so
            d = data_use.check_model_egress("in_boundary_model" if picked.boundary == "inside" else "external_model", picked.id)
            if not d.allowed:
                return Decision(False, f"the provider's terms do not allow that data to reach this endpoint: {d.reason}", categories=need)
        return Decision(True, "authorized by you", picked, need)

    def environment(self) -> List[Dict[str, str]]:
        env = os.environ if self._environ is None else self._environ
        authorized = {a.url for a in self.list()}
        return [{"name": n, "url": normalize_base(env[n]), "state": "authorized" if normalize_base(env[n]) in authorized else "configured, not authorized: nothing is sent to it"}
                for n in ENV_ENDPOINTS if (env.get(n) or "").strip()]

    # ── the call, audited ─────────────────────────────────────────────────────────────────────────────────
    def chat_model(self, decision: Decision, *, parts: Dict[str, int]):
        """A ChatModel for the authorized endpoint of ``decision``: one attempt, audited, the key read from its named variable only now."""
        from agentic_os.sidekick_assistant import OpenAICompatModel
        a = decision.authorization
        assert a is not None and decision.permitted
        key = (os.environ.get(a.key_env, "") if a.key_env else "")
        try:                                    # a person (or a test) may shorten or lengthen the wait; a bad value keeps the default
            timeout = min(max(float(os.environ.get("AGENTIC_OS_MODEL_TIMEOUT", "") or 60.0), 1.0), 600.0)
        except ValueError:
            timeout = 60.0
        inner = OpenAICompatModel(a.url, a.model, api_key=key, timeout=timeout)
        egress = self

        class _Audited:
            last_call: Dict[str, Any] = {}

            def complete(self, system: str, user: str) -> str:
                payload = (system + "\n\x00\n" + user).encode("utf-8")
                egress.audit("send", endpoint=a.id, boundary=a.boundary, categories=",".join(decision.categories), bytes=len(payload),
                             sha256=hashlib.sha256(payload).hexdigest(), **{f"n_{k}": v for k, v in parts.items()})
                out = inner.complete(system, user)
                self.last_call = dict(getattr(inner, "last_call", {}) or {})
                lc = self.last_call
                egress.audit("reply" if out else "no_reply", endpoint=a.id, reason=str(lc.get("reason", "")), finish=str(lc.get("finish", "")),
                             prompt_tokens=int(lc.get("prompt_tokens", 0) or 0), completion_tokens=int(lc.get("completion_tokens", 0) or 0), ms=int(lc.get("ms", 0) or 0), calls=int(lc.get("calls", 1) or 1))
                return out
        return _Audited()

    def audit(self, event: str, **kw: Any) -> None:
        rec = {"ts": round(self._clock(), 3), "event": event, **{k: v for k, v in kw.items() if isinstance(v, (str, int, float, bool))}}
        try:
            files.locked_append(self.audit_path, json.dumps(rec, sort_keys=True) + "\n")
        except OSError:
            pass


def default_dir() -> str:
    from agentic_os.user_context.store import default_dir as _d
    return _d()


__all__ = ["ModelEgress", "Authorization", "Decision", "CATEGORIES", "CATEGORY_WORDS", "CLASSIFICATION", "default_dir"]
