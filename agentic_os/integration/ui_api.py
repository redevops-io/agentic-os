"""The generic routes of the integration UI contract (``docs/integrations/UI_CONTRACTS.md``, ``aos.integration-ui/v1``).

``IntegrationHub`` is the logic: it reads and acts on the stores a workflow service hands it (its *backend*: bindings, the standing authorizer, the
outbound boundary and approvals, the outbox, the consent store, the provider status service) and answers in the contract's JSON. ``mount`` is the
HTTP layer: every route needs the person's own session, every route that changes something is registered ``human_only``, and every POST accepts an
``Idempotency-Key``. Nothing here knows a workflow by name: a workflow's own routes (the lead follow-up's, for one) call the same hub methods.

The hub adds no authority of its own. It calls the same functions the boundary, the standing authorizer and the binding store already have
(``revoke``, ``kill``, ``reconcile``, ``release_for_retry``, ``put``, ...), so every refusal and every record in their hash-chained logs is theirs.
"""
# No ``from __future__ import annotations``: FastAPI resolves the route handlers' annotations (Request, Body) from the enclosing scope.
import dataclasses
import hashlib
import json
import re
import secrets as _secrets
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import ui_contract as C
from .ui_contract import UiError, field_error

TENANT_ACTOR = "person:"
OPERATION_TITLES = {
    "crm.person.upsert": "Add or update a person in your CRM", "crm.opportunity.create": "Create an opportunity in your CRM",
    "crm.opportunity.update_stage": "Move an opportunity to a new stage", "email.message.send": "Send an email", "chat.message.send": "Send a chat message",
    "support.note.create": "Write a private note in your inbox", "support.conversation.assign": "Hand a conversation to a person",
    "support.conversation.set_status": "Open, resolve or snooze a conversation",
}
CAPABILITY_LABELS = {
    "comms.send": ("Send a message", "external_communication", "external_communication", "standing_policy", ["messaging"]),
    "crm.person.upsert": ("Add or update a person in your CRM", "record_write", "generic", "terms_grant", ["crm"]),
    "crm.opportunity.create": ("Create an opportunity in your CRM", "record_write", "generic", "terms_grant", ["crm"]),
    "crm.opportunity.update_stage": ("Move an opportunity to a new stage", "record_write", "generic", "terms_grant", ["crm"]),
    "support.note.create": ("Write a private note in your inbox", "record_write", "generic", "terms_grant", ["chat"]),
    "support.conversation.assign": ("Hand a conversation to a person", "record_write", "generic", "terms_grant", ["chat"]),
    "support.conversation.set_status": ("Open, resolve or snooze a conversation", "record_write", "generic", None, ["chat"]),
}
IDEMPOTENCY_TTL_S = 24 * 3600
_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
_REASON_MIN, _REASON_MAX = 3, 200


def _now(c: Callable[[], float]) -> float:
    return float(c())


def _doc(kind: str, **fields: Any) -> Dict[str, Any]:
    return {"schema": C.SCHEMA, "kind": kind, **fields}


def _need_body(body: Any, allowed: "set[str]", required: "set[str]" = frozenset()) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise UiError(422, "invalid", "The request body must be a JSON object.")
    extra = sorted(set(body) - allowed)
    if extra:
        raise UiError(422, "unknown_field", "These fields are not accepted here: " + ", ".join(extra) + ".",
                      fields=[field_error(f"/{k}", "unknown_field", "This is not something that can be set here.") for k in extra])
    missing = sorted(k for k in required if body.get(k) in (None, ""))
    if missing:
        raise UiError(422, "invalid", "Some required fields are missing.", fields=[field_error(f"/{k}", "required", "This is needed.") for k in missing])
    return body


def _reason(body: Mapping[str, Any], *, required: bool) -> str:
    r = body.get("reason", "")
    if r in (None, ""):
        if required:
            raise UiError(422, "invalid", "Say why: a reason is recorded with this.", fields=[field_error("/reason", "required", "Give a reason of a few words; it is kept with the record.")])
        return ""
    if not isinstance(r, str) or not (_REASON_MIN <= len(r.strip()) <= _REASON_MAX):
        raise UiError(422, "invalid", "The reason is too short or too long.",
                      fields=[field_error("/reason", "minLength" if isinstance(r, str) and len(r.strip()) < _REASON_MIN else "maxLength",
                                          f"A reason is {_REASON_MIN} to {_REASON_MAX} characters.")])
    return r.strip()


def _page(items: List[Any], limit: Any, cursor: Any) -> Tuple[List[Any], Optional[str], int]:
    try:
        n = 50 if limit in (None, "") else int(limit)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= 200:
        raise UiError(422, "invalid", "limit is from 1 to 200.", fields=[field_error("/limit", "range", "limit is from 1 to 200.")])
    start = 0
    if cursor not in (None, ""):
        if not (isinstance(cursor, str) and re.fullmatch(r"c\d{1,9}", cursor)):
            raise UiError(422, "invalid", "That page marker is not valid.", fields=[field_error("/cursor", "bad_cursor", "That page marker is not valid; start again from the first page.")])
        start = int(cursor[1:])
    page = items[start:start + n]
    return page, (f"c{start + n}" if start + n < len(items) else None), len(items)


def _listing(items: List[Any], limit: Any, cursor: Any, clock: Callable[[], float], **extra: Any) -> Dict[str, Any]:
    page, nxt, total = _page(items, limit, cursor)
    return _doc("list", items=page, next_cursor=nxt, total=total, as_of=_now(clock), **extra)


class _Idempotency:
    """``(route, key) -> (body hash, status, payload)`` kept 24 hours. Durable when the backend gives a path, in memory otherwise."""

    def __init__(self, path: Optional[str], clock: Callable[[], float]) -> None:
        self.clock = clock
        self._mem: Dict[Tuple[str, str], Tuple[str, int, str, float]] = {}
        self._db = None
        if path:
            from ._sqlite import SqliteFile   # noqa: PLC0415
            self._db = SqliteFile(path, "CREATE TABLE IF NOT EXISTS ui_idempotency(route TEXT NOT NULL, key TEXT NOT NULL, body_hash TEXT NOT NULL, status INTEGER NOT NULL, "
                                       "payload TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(route, key));", what="integration UI idempotency store")

    def get(self, route: str, key: str) -> Optional[Tuple[str, int, str]]:
        now = self.clock()
        if self._db is None:
            v = self._mem.get((route, key))
            return (v[0], v[1], v[2]) if v and now - v[3] < IDEMPOTENCY_TTL_S else None
        with self._db.tx() as c:
            r = c.execute("SELECT body_hash, status, payload, at FROM ui_idempotency WHERE route=? AND key=?", (route, key)).fetchone()
        return (r["body_hash"], int(r["status"]), r["payload"]) if r and now - r["at"] < IDEMPOTENCY_TTL_S else None

    def put(self, route: str, key: str, body_hash: str, status: int, payload: str) -> None:
        now = self.clock()
        if self._db is None:
            self._mem[(route, key)] = (body_hash, status, payload, now)
            return
        with self._db.tx() as c:
            c.execute("DELETE FROM ui_idempotency WHERE at<?", (now - IDEMPOTENCY_TTL_S,))
            c.execute("INSERT OR REPLACE INTO ui_idempotency(route,key,body_hash,status,payload,at) VALUES(?,?,?,?,?,?)", (route, key, body_hash, status, payload, now))


class IntegrationHub:
    """The contract's logic over one workflow service's stores. ``backend`` is duck-typed (docs/integrations/UI_CONTRACTS.md section 9)."""

    def __init__(self, backend: Any, *, clock: Optional[Callable[[], float]] = None) -> None:
        self.b = backend
        self.t = backend.tenant
        self.clock = clock or getattr(backend, "clock", time.time)
        self._idem = _Idempotency(getattr(backend, "idempotency_path", None), self.clock)

    # ── idempotency ──────────────────────────────────────────────────────────────────────────────────
    def run(self, route: str, key: Optional[str], body: Any, fn: Callable[[], Tuple[int, Dict[str, Any]]]) -> Tuple[int, Dict[str, Any], bool]:
        """Run a mutation once per (route, key, body). Returns ``(status, payload, replayed)``. A refused attempt (UiError) is not stored."""
        if key is None:
            status, payload = fn()
            return status, payload, False
        if not _KEY.match(key):
            raise UiError(422, "invalid", "The Idempotency-Key is 8 to 128 letters, digits or . _ : -.")
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
        seen = self._idem.get(route, key)
        if seen is not None:
            if seen[0] != digest:
                raise UiError(409, "idempotency_conflict", "That Idempotency-Key was already used for a different request.")
            return seen[1], json.loads(seen[2]), True
        status, payload = fn()
        self._idem.put(route, key, digest, status, json.dumps(payload, default=str))
        return status, payload, False

    # ── small readers ────────────────────────────────────────────────────────────────────────────────
    def _labels(self) -> Dict[str, str]:
        try:
            return {c["provider"]: c["display_name"] for c in self.b.status.catalog()}
        except Exception:  # noqa: BLE001
            return {}

    def _summary(self, bid: str) -> Dict[str, Any]:
        b = self.b.bindings.get(self.t, bid)
        if b is None:
            return {"binding_id": bid, "provider": "", "provider_label": "", "mode": "", "environment": "", "known": False}
        return {"binding_id": b.binding_id, "provider": b.provider, "provider_label": self._labels().get(b.provider, b.provider), "mode": b.mode.value,
                "environment": b.environment.value, "known": True}

    def _currency(self, provider: str) -> str:
        for p in getattr(self.b.status, "policies", ()):
            if p.provider == provider:
                return p.cost.currency
        return "USD"

    def _roles(self) -> List[Dict[str, Any]]:
        return list(self.b.roles())

    def _has(self, name: str) -> bool:
        return getattr(self.b, name, None) is not None

    # ── descriptors ──────────────────────────────────────────────────────────────────────────────────
    def features(self) -> Dict[str, bool]:
        ctx = False
        try:
            from . import context_keys   # noqa: PLC0415
            context_keys.declared_keys()
            ctx = True
        except Exception:  # noqa: BLE001 - the user-context module is not on this tree
            pass
        secrets = getattr(self.b, "secrets", None)
        return {"policies": True, "grants": True, "kill_switch": True, "receipts": True, "reconcile": True, "bindings": True,
                "credential_write": callable(getattr(secrets, "put", None)), "routes": bool(self._roles()), "paid_authorizations": True, "provider_status": True,
                "timelines": bool(getattr(self.b, "timelines", None)), "context_schemas": ctx}

    def capabilities(self) -> List[Dict[str, Any]]:
        custom = getattr(self.b, "capability_descriptors", None)
        if callable(custom):
            return list(custom())
        out = []
        try:
            from agentic_os.agent_gateway import outbound_capabilities as oc   # noqa: PLC0415
            names = oc.OUTBOUND_CAPABILITIES
            summaries = {m.name: m.description for m in oc.MANIFESTS}
        except Exception:  # noqa: BLE001
            names, summaries = (), {}
        roles = self._roles()
        for n in names:
            label, effect, card, standing, kinds = CAPABILITY_LABELS.get(n, (n, "record_write", "generic", None, []))
            out.append({"id": n, "label": label, "summary": summaries.get(n, "").split(". ")[0], "effect": effect, "approval": "mandatory", "card": card,
                        "standing_authority": standing, "roles": [r["id"] for r in roles if n in (r.get("capabilities") or [])]})
        return out

    @staticmethod
    def _authorities(provider: str, ops: List[str], channels: List[str]) -> List[str]:
        """Which kinds of standing authority this provider can ever be given: ``standing_policy`` (routine messages: it has a channel and a verified send) and ``terms_grant``
        (record writes: a verified write that is not a send and that an allowance may cover). A screen offers a provider under each kind it lists, rather than guessing from its channels."""
        from .outbound import OPS as _OPS   # noqa: PLC0415
        from .standing_authorization import MAX_STANDING_TIER, registry_operation   # noqa: PLC0415
        each_time = {o.operation for o in _OPS.values() if not o.grants}
        out = []
        verified = [(o, registry_operation(provider, o)) for o in ops]
        if channels and any(o.endswith(".send") and i and i.verified and i.write and not i.human_required and i.gateway_tier <= MAX_STANDING_TIER for o, i in verified):
            out.append("standing_policy")
        if any(not o.endswith((".send", ".read", ".find")) and o not in each_time and i and i.verified and i.write and not i.human_required and i.gateway_tier <= MAX_STANDING_TIER
               for o, i in verified):
            out.append("terms_grant")
        return out

    def providers(self) -> List[Dict[str, Any]]:
        out = []
        for c in self.b.status.catalog():
            ops = c["operations"]
            channels = list(c.get("channels") or ()) or sorted({"email" if o.startswith("email.") else c["provider"].split("_")[0] for o in ops if o.startswith(("email.", "chat."))})
            out.append({"id": c["provider"], "label": c["display_name"], "channels": channels, "operations": ops, "modes": c["connectivity_modes"],
                        "authorities": self._authorities(c["provider"], ops, channels),
                        "environments": c["environments"], "has_connectivity_check": c["has_connectivity_check"],
                        "onboarding": {"required_scopes": c["required_scopes"], "approvals": c["approvals"], "scopes_note": c["scopes_note"], "sandbox": c["sandbox"]},
                        "integration_class": (c.get("capability_class") or {}).get("overall")})
        return out

    def descriptors(self) -> Dict[str, Any]:
        from .standing_authorization import NEVER_AUTOMATIC, RECIPIENT_SELECTORS, ROUTINE_CLASSES   # noqa: PLC0415
        providers = self.providers()
        used = sorted({c for p in providers for c in p["channels"]} & set(C.CHANNELS))
        return _doc("descriptors", tenant=self.t, features=self.features(), capabilities=self.capabilities(), providers=providers,
                    channels=[{"id": c, **C.CHANNELS[c]} for c in used],
                    roles=[{"id": r["id"], "label": r.get("label", r["id"]), "capabilities": list(r.get("capabilities") or []), "providers": list(r.get("providers") or [])}
                           for r in self._roles()],
                    message_classes=[{"id": c, "label": C.MESSAGE_CLASS_LABELS.get(c, c), "description": ROUTINE_CLASSES[c].description, "purposes": list(ROUTINE_CLASSES[c].purposes)}
                                     for c in sorted(ROUTINE_CLASSES)],
                    never_automatic=[{"id": c, "label": C.NEVER_AUTOMATIC_LABELS.get(c, c)} for c in NEVER_AUTOMATIC],
                    recipient_selectors=[{"id": s, "label": C.SELECTOR_LABELS.get(s, (s, ""))[0], "description": C.SELECTOR_LABELS.get(s, (s, ""))[1]} for s in RECIPIENT_SELECTORS],
                    connectivity_modes=C.CONNECTIVITY_MODES,
                    timelines=[{"kind": k, "label": getattr(p, "label", k), "subject_label": getattr(p, "subject_label", "Item")} for k, p in (getattr(self.b, "timelines", None) or {}).items()],
                    vocabularies={**C.VOCABULARIES, "codes": C.code_vocabulary()})

    # ── context keys ─────────────────────────────────────────────────────────────────────────────────
    def context_schemas(self) -> Dict[str, Any]:
        try:
            from . import context_keys   # noqa: PLC0415
            declared = context_keys.declared_keys()
        except Exception:  # noqa: BLE001
            raise UiError(404, "not_found", "Context keys are not available in this installation.") from None
        caps: Dict[str, List[str]] = {}
        for cid, names in context_keys._SUPPORT_KEYS.items():            # noqa: SLF001 - the declaration's own table
            for n in names:
                caps.setdefault(n, []).append(cid)
        return _doc("context_schemas", keys=C.context_schemas(declared, caps))

    def validate_context_value(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        body = _need_body(body, {"key", "value"}, {"key"})
        schemas = {k["key"]: k for k in self.context_schemas()["keys"]}
        k = schemas.get(body["key"])
        if k is None:
            raise UiError(404, "not_found", "No form is defined for that key.")
        if not k["editable"]:
            raise UiError(422, "refused", "That is a fact read from your applications; it cannot be set.", extra={"code": "fact_not_settable"})
        errors = C.check(k["value"], body.get("value"))
        value = body.get("value")
        if not errors:
            from . import context_keys   # noqa: PLC0415
            declared = context_keys.declared_keys()[body["key"]]
            try:
                if declared.validate is not None:
                    value = declared.validate(body.get("value"))
            except Exception as e:  # noqa: BLE001 - the capability's own refusal, in its own words
                errors = [field_error("/", getattr(e, "code", "invalid"), str(getattr(e, "message", e))[:300])]
        return _doc("validation", ok=not errors, value=value if not errors else None, errors=errors)

    # ── standing authorization ───────────────────────────────────────────────────────────────────────
    def _policy_state(self, p: Any) -> Tuple[str, Dict[str, Any]]:
        st = self.b.standing.status(self.t, p.policy_id) or {}
        raw = self.b.standing.store.state(self.t, p.policy_id)
        if raw["revoked"]:
            return "revoked", st
        if raw["tenant_killed"] or self.b.approvals.halted(self.t):
            return "halted", st
        if raw["killed"]:
            return "paused", st
        return st.get("state", "active"), st

    def _policy_obj(self, p: Any) -> Dict[str, Any]:
        state, st = self._policy_state(p)
        events = self.b.standing.store.events(self.t, p.policy_id)
        reg = next((e["at"] for e in events if e["event"] == "registered"), None)
        replaced_by = next((json.loads(e["detail"]).get("replaced_by") for e in reversed(events) if e["event"] == "revised_to"), None)
        replaces = next((json.loads(e["detail"]).get("replaces") for e in events if e["event"] == "revised_from"), None)
        return {"policy_id": p.policy_id, "authority": "standing_policy", "state": state, "mode": st.get("mode", p.mode),
                "binding": self._summary(p.binding_id), "channel": p.channel, "recipient_selector": p.recipient_selector, "message_classes": list(p.message_classes),
                "operations": list(p.operations),
                "limits": {"max_calls": p.max_calls, "calls_used": st.get("calls_used", 0), "calls_left": st.get("calls_left", p.max_calls), "spend_limit_minor": p.spend_limit_minor,
                           "spent_minor": st.get("spent_minor", 0), "spend_left_minor": st.get("spend_left_minor", p.spend_limit_minor), "currency": p.currency,
                           "per_action_cap_minor": p.cap_minor, "rate_calls": p.rate_calls, "rate_window_s": p.rate_window_s},
                "quiet_hours": p.quiet_hours.canonical_form() if p.quiet_hours else None, "expires_at": p.expires_at, "granted_by": p.granted_by, "created_at": reg,
                "note": p.note, "needs_reauthorization": bool(st.get("needs_reauthorization")), "replaced_by": replaced_by, "replaces": replaces}

    def _grant_obj(self, g: Any) -> Dict[str, Any]:
        from runtime_contracts.integration._common import instant   # noqa: PLC0415
        rev = self.b.bindings.grant_revocation(self.t, g.grant_id)
        b = self.b.bindings.get(self.t, g.binding_id)
        changed = b is None or b.authority_fingerprint() != g.binding_fingerprint
        expired = instant(g.expires_at, what="expires_at").timestamp() <= self.clock()
        state = ("revoked" if rev else "halted" if self.b.approvals.halted(self.t) else "expired" if expired else "needs_reauthorization" if changed else "active")
        spent, calls = self.b.bindings.usage(self.t, g.grant_id)
        rec = self.b.bindings.grant_recorded(self.t, g.grant_id) or {}
        return {"policy_id": g.grant_id, "authority": "terms_grant", "state": state, "mode": "enforce", "binding": self._summary(g.binding_id), "operations": list(g.operations),
                "limits": {"max_calls": g.max_calls, "calls_used": calls, "calls_left": max(0, g.max_calls - calls), "spend_limit_minor": g.spend_limit_minor, "spent_minor": spent,
                           "spend_left_minor": max(0, g.spend_limit_minor - spent), "currency": g.currency, "per_action_cap_minor": None, "rate_calls": None, "rate_window_s": None},
                "quiet_hours": None, "expires_at": g.expires_at, "granted_by": g.granted_by, "created_at": rec.get("at"), "note": "", "needs_reauthorization": changed,
                "replaced_by": None, "replaces": None}

    def _all_authorizations(self) -> List[Dict[str, Any]]:
        out = [self._policy_obj(p) for p in self.b.standing.store.policies(self.t)]
        out += [self._grant_obj(g) for g in self.b.bindings.grants(self.t)]
        return sorted(out, key=lambda x: (x["created_at"] or 0, x["policy_id"]), reverse=True)

    def list_policies(self, *, binding_id: str = "", state: str = "", authority: str = "", limit: Any = None, cursor: Any = None) -> Dict[str, Any]:
        items = [x for x in self._all_authorizations() if (not binding_id or x["binding"]["binding_id"] == binding_id) and (not state or x["state"] == state)
                 and (not authority or x["authority"] == authority)]
        return _listing(items, limit, cursor, self.clock)

    def _find(self, policy_id: str) -> Tuple[str, Any]:
        p = self.b.standing.store.policy(self.t, policy_id)
        if p is not None:
            return "standing_policy", p
        g = self.b.bindings.get_grant(self.t, policy_id)
        if g is not None:
            return "terms_grant", g
        raise UiError(404, "not_found", "There is no such permission.")

    def get_policy(self, policy_id: str) -> Dict[str, Any]:
        kind, x = self._find(policy_id)
        obj = self._policy_obj(x) if kind == "standing_policy" else self._grant_obj(x)
        events = [{"seq": e["seq"], "event": e["event"], "actor": e["actor"], "reason": e["reason"], "at": e["at"]}
                  for e in self.b.standing.store.events(self.t, policy_id)] if kind == "standing_policy" else []
        return _doc("policy", policy=obj, events=events)

    def policy_form(self, binding_id: str, authority: str = "standing_policy") -> Dict[str, Any]:
        b = self.b.bindings.get(self.t, binding_id)
        if b is None:
            raise UiError(404, "not_found", "There is no such connection.")
        prov = next((p for p in self.providers() if p["id"] == b.provider), None)
        ops = [o for o in (prov["operations"] if prov else [])]
        currency = self._currency(b.provider)
        if authority == "terms_grant":
            from .outbound import OPS as _OPS   # noqa: PLC0415
            approved_each_time = {o.operation for o in _OPS.values() if not o.grants}                  # a post, a refund, a status change: a person approves each, no allowance covers it
            return _doc("form", form=C.grant_form(binding=self._summary(binding_id), operations=[o for o in ops if not o.endswith((".send", ".read", ".find")) and o not in approved_each_time] or ops,
                                                  currency=currency, op_labels=OPERATION_TITLES))
        if authority != "standing_policy":
            raise UiError(422, "invalid", "authority is standing_policy or terms_grant.", fields=[field_error("/authority", "enum", "Choose standing_policy or terms_grant.")])
        from .standing_authorization import MAX_STANDING_TIER, registry_operation   # noqa: PLC0415
        eligible = []
        for o in ops:
            info = registry_operation(b.provider, o)
            if info and info.verified and info.write and not info.human_required and info.gateway_tier <= MAX_STANDING_TIER and (o.endswith(".send") or not (prov or {}).get("channels")):
                eligible.append(o)             # a standing policy covers messages; a provider that also holds records (an inbox) offers its record writes as an allowance, not here
        return _doc("form", form=C.policy_form(binding=self._summary(binding_id), channels=(prov or {}).get("channels") or [], operations=eligible, currency=currency, op_labels=OPERATION_TITLES),
                    notes=[] if eligible else ["Nothing this connection can do may run on its own: every message needs your approval."])

    _POLICY_FIELDS = {"binding_id", "authority", "policy_id", "channel", "recipient_selector", "message_classes", "operations", "max_calls", "spend_limit_minor",
                      "per_action_cap_minor", "currency", "rate_calls", "rate_window_s", "quiet_hours", "expires_at", "mode", "note"}
    _GRANT_FIELDS = {"binding_id", "authority", "policy_id", "operations", "max_calls", "spend_limit_minor", "currency", "expires_at"}

    def create_policy(self, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = dict(_need_body(body, self._POLICY_FIELDS, {"binding_id"}))
        authority = body.pop("authority", "standing_policy")
        pid = body.pop("policy_id", None)
        if authority not in ("standing_policy", "terms_grant"):
            raise UiError(422, "invalid", "authority is standing_policy or terms_grant.", fields=[field_error("/authority", "enum", "Choose standing_policy or terms_grant.")])
        if authority == "terms_grant":
            _need_body(body, self._GRANT_FIELDS - {"authority", "policy_id"})
        if pid is not None and not (isinstance(pid, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{1,63}", pid)):
            raise UiError(422, "invalid", "The permission's id is letters, digits and . _ : -.", fields=[field_error("/policy_id", "pattern", "Letters, digits and . _ : - only.")])
        b = self.b.bindings.get(self.t, str(body.get("binding_id", "")))
        if b is None:
            raise UiError(422, "invalid", "There is no such connection.", fields=[field_error("/binding_id", "enum", "Choose one of your connections.")])
        form = self.policy_form(b.binding_id, authority)["form"]
        errs = C.check(form, body)
        if errs:
            raise UiError(422, "invalid", "Some answers need another look.", fields=errs)
        pid = pid or (("pol_" if authority == "standing_policy" else "grant_") + _secrets.token_hex(5))
        return self._create_standing(b, pid, body, actor) if authority == "standing_policy" else self._create_grant(b, pid, body, actor)

    def _create_standing(self, b: Any, pid: str, body: Mapping[str, Any], actor: str) -> Tuple[int, Dict[str, Any]]:
        from runtime_contracts.integration._common import IntegrationContractError   # noqa: PLC0415
        from .standing_authorization import PolicyRefused, QuietHours, StandingPolicy   # noqa: PLC0415
        try:
            qh = body.get("quiet_hours")
            kw = {k: body[k] for k in ("channel", "recipient_selector", "max_calls", "currency", "expires_at") if k in body}
            p = StandingPolicy.for_binding(
                b, policy_id=pid, message_classes=tuple(body.get("message_classes") or ()), operations=tuple(body.get("operations") or ()),
                spend_limit_minor=int(body.get("spend_limit_minor", 0)), per_action_cap_minor=body.get("per_action_cap_minor"), rate_calls=body.get("rate_calls"),
                rate_window_s=int(body.get("rate_window_s", 3600)), quiet_hours=QuietHours(**qh) if qh else None, mode=body.get("mode", "enforce"),
                note=str(body.get("note", ""))[:200], granted_by=actor, **kw)
        except (IntegrationContractError, TypeError, ValueError) as e:
            raise UiError(422, "refused", str(e)[:300], extra={"code": "refused"}) from None
        existing = self.b.standing.store.policy(self.t, pid)
        if existing is not None:
            if existing.digest == p.digest:
                return 200, _doc("policy", policy=self._policy_obj(existing), created=False)
            raise UiError(409, "policy_exists", "A permission with that id already exists with different terms. A changed permission is a new one with a new id.")
        try:
            self.b.standing.register(p, actor=actor)
        except PolicyRefused as e:
            raise UiError(409 if e.code == "policy_exists" else 422, "policy_exists" if e.code == "policy_exists" else "refused", str(e)[:300], extra={"code": e.code}) from None
        except (IntegrationContractError, ValueError) as e:
            raise UiError(422, "refused", str(e)[:300], extra={"code": "refused"}) from None
        return 201, _doc("policy", policy=self._policy_obj(p), created=True)

    def _create_grant(self, b: Any, gid: str, body: Mapping[str, Any], actor: str) -> Tuple[int, Dict[str, Any]]:
        from runtime_contracts.integration import StandingGrantTerms   # noqa: PLC0415
        from runtime_contracts.integration._common import IntegrationContractError   # noqa: PLC0415
        try:
            terms = StandingGrantTerms(grant_id=gid, tenant=self.t, binding_id=b.binding_id, binding_fingerprint=b.authority_fingerprint(), operations=tuple(body["operations"]),
                                       spend_limit_minor=int(body.get("spend_limit_minor", 0)), currency=body["currency"], expires_at=body["expires_at"], granted_by=actor,
                                       max_calls=int(body["max_calls"]))
        except (IntegrationContractError, TypeError, ValueError, KeyError) as e:
            raise UiError(422, "refused", str(e)[:300], extra={"code": "refused"}) from None
        existing = self.b.bindings.get_grant(self.t, gid)
        if existing is not None:
            if existing == terms:
                return 200, _doc("policy", policy=self._grant_obj(existing), created=False)
            raise UiError(409, "policy_exists", "An allowance with that id already exists with different terms. A changed allowance is a new one with a new id.")
        try:
            self.b.bindings.grant(terms, actor=actor)
        except Exception as e:  # noqa: BLE001 - the store's own refusal (binding changed, no binding)
            raise UiError(422, "refused", str(e)[:300], extra={"code": "refused"}) from None
        return 201, _doc("policy", policy=self._grant_obj(terms), created=True)

    def revise_policy(self, policy_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        kind, cur = self._find(policy_id)
        body = dict(_need_body(body, (self._POLICY_FIELDS - {"authority", "policy_id"}) | {"reason"}))
        reason = _reason(body, required=False)
        body.pop("reason", None)
        old = self._policy_obj(cur) if kind == "standing_policy" else self._grant_obj(cur)
        if old["state"] == "revoked":
            raise UiError(409, "conflict", "That permission was already taken back; give a new one instead.")
        if "binding_id" in body and body["binding_id"] != old["binding"]["binding_id"]:
            raise UiError(422, "invalid", "A revised permission stays on the same connection. To use another connection, give a new permission there.",
                          fields=[field_error("/binding_id", "readOnly", "This cannot change when revising.")])
        if kind == "standing_policy":
            base = {k: v for k, v in cur.canonical_form().items() if k in self._POLICY_FIELDS - {"policy_id", "binding_id"} and v is not None}
        else:
            base = {"operations": list(cur.operations), "max_calls": cur.max_calls, "spend_limit_minor": cur.spend_limit_minor, "currency": cur.currency, "expires_at": cur.expires_at}
        merged = {**base, **body, "binding_id": old["binding"]["binding_id"], "authority": kind}
        status, new = self.create_policy(merged, actor)
        new_id = new["policy"]["policy_id"]
        if kind == "standing_policy":
            self.b.standing.store.append(self.t, new_id, "revised_from", actor=actor, reason=reason, detail={"replaces": policy_id})
            self.b.standing.store.append(self.t, policy_id, "revised_to", actor=actor, reason=reason, detail={"replaced_by": new_id})
            self.b.standing.revoke(self.t, policy_id, actor=actor, reason=(reason or f"replaced by {new_id}")[:200])
            replaced = self._policy_obj(self.b.standing.store.policy(self.t, policy_id))
            new = _doc("policy", policy=self._policy_obj(self.b.standing.store.policy(self.t, new_id)), created=True)
        else:
            self.b.bindings.revoke_grant(self.t, policy_id, actor=actor, reason=(reason or f"replaced by {new_id}")[:200])
            replaced = self._grant_obj(cur)
        return 201, {**new, "replaced": replaced}

    def revoke_policy(self, policy_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = _need_body(body, {"reason"})
        reason = _reason(body, required=False) or "revoked on the screen"
        kind, cur = self._find(policy_id)
        if kind == "standing_policy":
            if not self.b.standing.store.state(self.t, policy_id)["revoked"]:
                self.b.standing.revoke(self.t, policy_id, actor=actor, reason=reason)
        else:
            self.b.bindings.revoke_grant(self.t, policy_id, actor=actor, reason=reason)
        return 200, self.get_policy(policy_id)

    def _standing_only(self, policy_id: str) -> Any:
        kind, cur = self._find(policy_id)
        if kind != "standing_policy":
            raise UiError(422, "refused", "An allowance for record changes cannot be paused one by one; use the stop-everything switch or take it back.", extra={"code": "not_supported"})
        if self.b.standing.store.state(self.t, policy_id)["revoked"]:
            raise UiError(409, "conflict", "That permission was taken back; it cannot be changed.")
        return cur

    def pause_policy(self, policy_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        reason = _reason(_need_body(body, {"reason"}), required=False) or "paused on the screen"
        self._standing_only(policy_id)
        if not self.b.standing.store.state(self.t, policy_id)["killed"]:
            self.b.standing.kill(self.t, policy_id, actor=actor, reason=reason)
        return 200, self.get_policy(policy_id)

    def resume_policy(self, policy_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        reason = _reason(_need_body(body, {"reason"}), required=False) or "resumed on the screen"
        self._standing_only(policy_id)
        if self.b.standing.store.state(self.t, policy_id)["killed"]:
            self.b.standing.resume(self.t, policy_id, actor=actor, reason=reason)
        return 200, self.get_policy(policy_id)

    def set_policy_mode(self, policy_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = _need_body(body, {"mode", "reason"}, {"mode"})
        if body["mode"] not in ("shadow", "enforce"):
            raise UiError(422, "invalid", "mode is shadow or enforce.", fields=[field_error("/mode", "enum", "Choose watching only or on.")])
        reason = _reason(body, required=True)
        self._standing_only(policy_id)
        if self.b.standing.store.state(self.t, policy_id)["mode"] != body["mode"]:
            self.b.standing.set_mode(self.t, policy_id, body["mode"], actor=actor, reason=reason)
        return 200, self.get_policy(policy_id)

    def policy_activity(self, policy_id: str, *, limit: Any = None, cursor: Any = None) -> Dict[str, Any]:
        kind, cur = self._find(policy_id)
        rows: List[Dict[str, Any]] = []
        if kind == "standing_policy":
            last: Dict[str, Dict[str, Any]] = {}                          # one row per effect: the check before approval and the one at execution say one thing, the last
            for r in self.b.standing.store.decisions(self.t, policy_id):
                last[r["effect_id"]] = r
            for r in last.values():
                rows.append({"effect_id": r["effect_id"], "at": r["at"], "outcome": {"allow": "allowed", "deny": "refused"}.get(r["outcome"], r["outcome"]), "phase": r["phase"], "code": r["code"], "cost_minor": r["cost_minor"],
                             "currency": cur.currency, "message_class": r["message_class"]})
        else:
            for r in self.b.bindings.grant_uses(self.t, policy_id):
                rows.append({"effect_id": r["effect_id"], "at": r["at"], "outcome": "allowed", "phase": "execute", "code": "ok", "cost_minor": r["cost_minor"],
                             "currency": cur.currency, "message_class": ""})
        out = []
        for r in sorted(rows, key=lambda x: x["at"], reverse=True):
            row = self.b.outbox.get(r["effect_id"])
            r["receipt_state"] = None
            r["recipient"] = None
            if row is not None:
                try:
                    rc = self._receipt_obj(r["effect_id"], light=True)
                    r["receipt_state"], r["recipient"] = rc["state"], rc["recipient"]
                except KeyError:
                    pass
            out.append(r)
        return _listing(out, limit, cursor, self.clock, policy_id=policy_id)

    def shadow_report(self, policy_id: str) -> Dict[str, Any]:
        self._standing_only(policy_id)
        return _doc("shadow_report", **self.b.standing.shadow_report(self.t, policy_id))

    # ── kill switch and usage ────────────────────────────────────────────────────────────────────────
    def kill_switch(self) -> Dict[str, Any]:
        info = self.b.approvals.halt_info(self.t)
        live = [x for x in self._all_authorizations() if x["state"] in ("active", "shadow", "halted", "paused")]
        return _doc("kill_switch", halted=info["halted"], since=info["at"] if info["halted"] else None, by=info["by"] if info["halted"] else "", reason=info["reason"] if info["halted"] else "",
                    last_changed_at=info["at"], affects={"active_policies": sum(1 for x in live if x["authority"] == "standing_policy"),
                                                         "grants": sum(1 for x in live if x["authority"] == "terms_grant"), "waiting_approvals": len(self.b.approvals.pending(self.t))})

    def set_kill_switch(self, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = _need_body(body, {"on", "reason"}, set())
        if not isinstance(body.get("on"), bool):
            raise UiError(422, "invalid", "on is true or false.", fields=[field_error("/on", "type", "Say whether to turn it on or off.")])
        reason = _reason(body, required=False) or ("stop-everything switch turned on" if body["on"] else "stop-everything switch turned off")
        if body["on"] != self.b.approvals.halted(self.t):
            (self.b.boundary.kill if body["on"] else self.b.boundary.lift_halt)(self.t, actor=actor, reason=reason)
        return 200, self.kill_switch()

    def usage(self) -> Dict[str, Any]:
        groups: Dict[str, Dict[str, Any]] = {}
        soon, reauth = [], []
        now = self.clock()
        for x in self._all_authorizations():
            if x["state"] == "needs_reauthorization":
                reauth.append(x["policy_id"])
            if x["state"] not in ("active", "shadow", "paused", "halted"):
                continue
            lim = x["limits"]
            g = groups.setdefault(lim["currency"], {"currency": lim["currency"], "spent_minor": 0, "spend_limit_minor": 0, "calls_used": 0, "max_calls": 0, "policies": 0})
            g["spent_minor"] += lim["spent_minor"]
            g["spend_limit_minor"] += lim["spend_limit_minor"]
            g["calls_used"] += lim["calls_used"]
            g["max_calls"] += lim["max_calls"]
            g["policies"] += 1
            try:
                from runtime_contracts.integration._common import instant   # noqa: PLC0415
                if instant(x["expires_at"], what="expires_at").timestamp() - now < 7 * 86400:
                    soon.append({"policy_id": x["policy_id"], "expires_at": x["expires_at"]})
            except Exception:  # noqa: BLE001
                pass
        return _doc("usage", groups=sorted(groups.values(), key=lambda g: g["currency"]), halted=self.b.approvals.halted(self.t), expiring_soon=soon, needs_reauthorization=reauth,
                    as_of=now)

    # ── receipts ─────────────────────────────────────────────────────────────────────────────────────
    def _receipt_obj(self, effect_id: str, *, light: bool = False) -> Dict[str, Any]:
        rc = self.b.boundary.receipt(self.t, effect_id)
        row = self.b.outbox.get(effect_id) or {}
        effect = self.b.outbox.effect_of(effect_id)
        audit = self.b.approvals.audit_rows(self.t, effect_id)
        cap = next((r["capability"] for r in audit if r["capability"]), "")
        kind, aid = rc["authority"]["kind"], rc["authority"]["id"]
        authority = {"kind": kind, "id": aid, "label": {"approval": "Your approval", "standing_policy": f"Standing permission {aid}", "terms_grant": f"Standing allowance {aid}"}.get(kind, kind)}
        allowed = ["reconcile"] if rc["state"] == "unknown_outcome" else ["release"] if (rc["state"] == "failed" and rc["code"] == "absent_at_reconcile") else []
        title = (f"Message to {rc['recipient']}" if rc.get("recipient") else OPERATION_TITLES.get(effect.operation, effect.operation))
        out = {"effect_id": effect_id, "state": rc["state"], "code": rc["code"], "executed": rc["executed"], "outcome_known": rc["outcome_known"], "operation": rc["operation"],
               "capability": cap, "binding": self._summary(rc["binding_id"]), "recipient": rc.get("recipient"), "channel": rc.get("channel"), "provider_ref": rc["provider_ref"],
               "authority": authority, "cost": {"amount_minor": int(effect.cost_minor or 0), "currency": self._currency(effect.provider)}, "attempts": rc.get("attempts", 0),
               "entry_point": rc.get("entry_point", ""), "created_at": row.get("created_at"), "as_of": rc["as_of"], "allowed_actions": allowed, "next": rc.get("next"), "title": title,
               "message_class": effect.message_class or None}
        if not light:
            out["_audit"], out["_log"] = audit, rc.get("log", [])
        return out

    def list_receipts(self, *, state: str = "", binding_id: str = "", authority_kind: str = "", policy_id: str = "", limit: Any = None, cursor: Any = None) -> Dict[str, Any]:
        allrows = []
        for eid in self.b.outbox.list_ids(self.t, limit=1000):
            try:
                allrows.append(self._receipt_obj(eid, light=True))
            except KeyError:
                continue
        pre = [r for r in allrows if (not binding_id or r["binding"]["binding_id"] == binding_id) and (not authority_kind or r["authority"]["kind"] == authority_kind)
               and (not policy_id or r["authority"]["id"] == policy_id)]
        counts: Dict[str, int] = {}
        for r in pre:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        items = [r for r in pre if not state or r["state"] == state]
        return _listing(items, limit, cursor, self.clock, counts=counts)

    def get_receipt(self, effect_id: str) -> Dict[str, Any]:
        try:
            r = self._receipt_obj(effect_id)
        except KeyError:
            raise UiError(404, "not_found", "There is no such record.") from None
        audit, log = r.pop("_audit"), r.pop("_log")
        trail = [{"seq": a["seq"], "at": a["at"], "phase": a["phase"], "code": a["code"], "entry_point": a["entry_point"], "principal": a["principal"]} for a in audit]
        return _doc("receipt", receipt=r, trail=trail, log=log)

    def reconcile(self, effect_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        _need_body(body, set())
        before = self.get_receipt(effect_id)["receipt"]
        if before["state"] != "unknown_outcome":
            raise UiError(409, "nothing_to_reconcile", "Only a message whose outcome is not known can be checked with the provider.", extra={"state": before["state"]})
        try:
            self.b.boundary.reconcile(self.t, effect_id, actor=actor)
        except KeyError:
            raise UiError(422, "refused", "This connection has no way to ask the provider what happened.", extra={"code": "no_lookup_available"}) from None
        except Exception as e:  # noqa: BLE001 - the provider could not be asked; the effect stays as it was and nothing was resent
            raise UiError(502, "reconcile_failed", f"The provider could not be asked ({type(e).__name__}). Nothing was sent again.", retryable=True) from None
        after = self.get_receipt(effect_id)
        changed = after["receipt"]["state"] != before["state"]
        words = ("The provider has no trace of it, so it was probably never sent. You can let it be tried again." if after["receipt"]["code"] == "absent_at_reconcile"
                 else "The provider confirms it went out." if changed else "The provider could not say. Nothing was sent again.")
        return 200, {**after, "changed": changed, "outcome_words": words}

    def release(self, effect_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = _need_body(body, {"reason"}, {"reason"})
        reason = _reason(body, required=True)
        cur = self.get_receipt(effect_id)["receipt"]
        if not (cur["state"] == "failed" and cur["code"] == "absent_at_reconcile"):
            raise UiError(409, "not_releasable", "Only a message the provider has no trace of can be let go for another try. Check it with the provider first.", extra={"state": cur["state"], "code": cur["code"]})
        if not self.b.boundary.release_for_retry(self.t, effect_id, actor=actor, reason=reason):
            raise UiError(409, "not_releasable", "That could not be released: it may already have been.")
        return 200, {**self.get_receipt(effect_id), "released": True, "next": "Nothing was sent. The workflow can ask again; it takes a fresh check of everything."}

    def reconcile_all(self, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        _need_body(body, set())
        return 200, _doc("reconcile_all", reconciled=self.b.boundary.reconcile_pending(self.t, actor=actor))

    # ── timelines ────────────────────────────────────────────────────────────────────────────────────
    def _timeline(self, kind: str) -> Any:
        p = (getattr(self.b, "timelines", None) or {}).get(kind)
        if p is None:
            raise UiError(404, "not_found", "There is no timeline of that kind.")
        return p

    def timeline_subjects(self, kind: str, *, q: str = "", limit: Any = None, cursor: Any = None) -> Dict[str, Any]:
        return _listing(self._timeline(kind).subjects(q), limit, cursor, self.clock, timeline=kind)

    def timeline(self, kind: str, subject_id: str) -> Dict[str, Any]:
        got = self._timeline(kind).events(subject_id)
        if got is None:
            raise UiError(404, "not_found", "There is no such item.")
        return _doc("timeline", timeline=kind, **got)

    # ── bindings ─────────────────────────────────────────────────────────────────────────────────────
    def _auth_counts(self, bid: str) -> Dict[str, int]:
        xs = [x for x in self._all_authorizations() if x["binding"]["binding_id"] == bid and x["state"] not in ("revoked", "expired")]
        return {"policies": sum(1 for x in xs if x["authority"] == "standing_policy"), "grants": sum(1 for x in xs if x["authority"] == "terms_grant"),
                "needs_reauthorization": sum(1 for x in xs if x["state"] == "needs_reauthorization")}

    def _binding_obj(self, b: Any, *, full: bool = True) -> Dict[str, Any]:
        from .provider_status import is_metered_connectivity   # noqa: PLC0415
        st = self.b.status.status(self.t, b.binding_id)
        out = {"binding_id": b.binding_id, "provider": b.provider, "provider_label": self._labels().get(b.provider, b.provider), "mode": b.mode.value,
               "environment": b.environment.value, "holder": {"kind": b.holder_kind.value, "id": b.holder_id}, "base_url": b.base_url,
               "credential": {"present": bool(self.b.secrets.get(b.credential_ref)), "ref": b.credential_ref}, "metered": is_metered_connectivity(b),
               "cost_model_ref": b.cost_model_ref, "fingerprint": b.authority_fingerprint()[:20], "roles": [r["id"] for r in self._roles() if self.b.route(r["id"]) == b.binding_id],
               "authorizations": self._auth_counts(b.binding_id), "setup": st["setup"]}
        if full:
            out["status"] = st
        return out

    def list_bindings(self) -> Dict[str, Any]:
        return _doc("list", items=[self._binding_obj(b, full=False) for b in self.b.bindings.list(self.t)], next_cursor=None, total=len(self.b.bindings.list(self.t)), as_of=self.clock())

    def get_binding(self, binding_id: str) -> Dict[str, Any]:
        b = self.b.bindings.get(self.t, binding_id)
        if b is None:
            raise UiError(404, "not_found", "There is no such connection.")
        return _doc("binding", binding=self._binding_obj(b))

    def binding_form(self, provider: str = "", binding_id: str = "") -> Dict[str, Any]:
        existing = None
        if binding_id:
            b = self.b.bindings.get(self.t, binding_id)
            if b is None:
                raise UiError(404, "not_found", "There is no such connection.")
            existing = {"binding_id": binding_id}
        return _doc("form", form=C.binding_form(providers=[{"id": p["id"], "label": p["label"]} for p in self.providers()], existing=existing,
                                                credential_write=self.features()["credential_write"]))

    _BINDING_FIELDS = {"binding_id", "provider", "mode", "environment", "holder_kind", "holder_id", "base_url", "credential_ref", "cost_model_ref"}
    _BINDING_EDITABLE = {"holder_kind", "holder_id", "base_url", "credential_ref", "cost_model_ref"}

    def _build_binding(self, d: Mapping[str, Any]) -> Any:
        from runtime_contracts.integration import ConnectivityBinding, ConnectivityMode, Environment, HolderKind   # noqa: PLC0415
        from runtime_contracts.integration._common import IntegrationContractError   # noqa: PLC0415
        try:
            return ConnectivityBinding(binding_id=d["binding_id"], tenant=self.t, provider=d["provider"], mode=ConnectivityMode(d["mode"]), credential_ref=d["credential_ref"],
                                       holder_kind=HolderKind(d.get("holder_kind", "customer")), holder_id=d.get("holder_id", "owner") or "owner",
                                       environment=Environment(d["environment"]), base_url=d.get("base_url", "") or "", cost_model_ref=d.get("cost_model_ref", "") or "")
        except (IntegrationContractError, ValueError, TypeError, KeyError) as e:
            raise UiError(422, "refused", str(e)[:300], extra={"code": "refused"}) from None

    def create_binding(self, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = dict(_need_body(body, self._BINDING_FIELDS, {"provider", "mode", "environment", "credential_ref"}))
        errs = C.check(self.binding_form()["form"], {k: v for k, v in body.items() if k != "binding_id"} | ({"binding_id": body["binding_id"]} if "binding_id" in body else {}))
        errs = [e for e in errs if e["code"] != "required" or e["path"] != "/binding_id"]
        if errs:
            raise UiError(422, "invalid", "Some answers need another look.", fields=errs)
        body.setdefault("binding_id", f"{body['provider']}-{body['mode']}-{_secrets.token_hex(2)}".replace("_", "-"))
        new = self._build_binding(body)
        existing = self.b.bindings.get(self.t, new.binding_id)
        if existing is not None:
            if existing == new:
                return 200, _doc("binding", binding=self._binding_obj(existing), created=False)
            raise UiError(409, "binding_exists", "A connection with that name already exists. Choose another name, or change the existing one.")
        try:
            self.b.bindings.put(new, actor=actor)
        except Exception as e:  # noqa: BLE001
            raise UiError(422, "refused", str(e)[:300], extra={"code": "refused"}) from None
        return 201, _doc("binding", binding=self._binding_obj(new), created=True)

    def update_binding(self, binding_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = dict(_need_body(body, self._BINDING_EDITABLE | {"confirm_voids"}))
        confirm = bool(body.pop("confirm_voids", False))
        old = self.b.bindings.get(self.t, binding_id)
        if old is None:
            raise UiError(404, "not_found", "There is no such connection.")
        errs = [e for e in C.check(self.binding_form(binding_id=binding_id)["form"], {**{"provider": old.provider, "mode": old.mode.value, "environment": old.environment.value,
                                                                                         "credential_ref": old.credential_ref}, **body}) if e["code"] != "required"]
        if errs:
            raise UiError(422, "invalid", "Some answers need another look.", fields=errs)
        merged = {"binding_id": binding_id, "provider": old.provider, "mode": old.mode.value, "environment": old.environment.value, "holder_kind": old.holder_kind.value,
                  "holder_id": old.holder_id, "base_url": old.base_url, "credential_ref": old.credential_ref, "cost_model_ref": old.cost_model_ref, **body}
        new = self._build_binding(merged)
        if new == old:
            return 200, _doc("binding", binding=self._binding_obj(old), voids=[])
        voids = []
        if new.authority_fingerprint() != old.authority_fingerprint():
            voids = [{"kind": x["authority"], "id": x["policy_id"], "label": self._auth_label(x)} for x in self._all_authorizations()
                     if x["binding"]["binding_id"] == binding_id and x["state"] in ("active", "shadow", "paused", "halted")]
        if voids and not confirm:
            raise UiError(409, "confirmation_required", "Changing this connection ends the permissions given for it. They would need to be given again.",
                          extra={"voids": voids})
        try:
            self.b.bindings.put(new, actor=actor)
        except Exception as e:  # noqa: BLE001 - BindingChangeRefused (provider, mode and environment cannot change) and the store's other refusals
            raise UiError(409 if "cannot change" in str(e) else 422, "binding_exists" if "cannot change" in str(e) else "refused", str(e)[:300], extra={"code": "refused"}) from None
        return 200, _doc("binding", binding=self._binding_obj(new), voids=voids)

    def set_credential(self, binding_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = _need_body(body, {"value"}, {"value"})
        put = getattr(getattr(self.b, "secrets", None), "put", None)
        if not callable(put):
            raise UiError(404, "not_found", "This installation does not store credentials here.")
        b = self.b.bindings.get(self.t, binding_id)
        if b is None:
            raise UiError(404, "not_found", "There is no such connection.")
        v = body["value"]
        if not isinstance(v, str) or not (1 <= len(v) <= 8192) or "\n" in v or "\r" in v:
            raise UiError(422, "invalid", "The credential is one line of text.", fields=[field_error("/value", "format", "Paste the credential as one line.")])
        put(b.credential_ref, v)
        self.b.approvals.audit(tenant=self.t, principal=actor, phase="credential_set", code="ok", detail={"binding_id": binding_id, "ref": b.credential_ref})
        return 200, _doc("credential", credential={"present": True, "ref": b.credential_ref})

    def check_binding(self, binding_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        _need_body(body, set())
        if self.b.bindings.get(self.t, binding_id) is None:
            raise UiError(404, "not_found", "There is no such connection.")
        self.b.status.check(self.t, binding_id, actor=actor)
        return 200, self.get_binding(binding_id)

    def attest(self, binding_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        from .provider_status import APPROVAL_STATES   # noqa: PLC0415
        body = _need_body(body, {"item", "state", "evidence_ref"}, {"item", "state"})
        if body["state"] not in APPROVAL_STATES:
            raise UiError(422, "invalid", "state is one of " + ", ".join(APPROVAL_STATES) + ".", fields=[field_error("/state", "enum", "Choose one of: " + ", ".join(APPROVAL_STATES) + ".")])
        if self.b.bindings.get(self.t, binding_id) is None:
            raise UiError(404, "not_found", "There is no such connection.")
        try:
            self.b.status.attest(self.t, binding_id, str(body["item"]), body["state"], actor=actor, evidence_ref=str(body.get("evidence_ref", ""))[:200])
        except ValueError as e:
            raise UiError(422, "refused", str(e)[:300], extra={"code": "refused"}) from None
        return 200, self.get_binding(binding_id)

    @staticmethod
    def _auth_label(x: Mapping[str, Any]) -> str:
        what = ", ".join(x.get("message_classes") or x.get("operations") or [])
        return f"{'Standing permission' if x['authority'] == 'standing_policy' else 'Standing allowance'} {x['policy_id']} ({what})"

    # ── roles, switching, consent carry-over ─────────────────────────────────────────────────────────
    def _role(self, role: str) -> Dict[str, Any]:
        r = next((r for r in self._roles() if r["id"] == role), None)
        if r is None:
            raise UiError(404, "not_found", "There is no such role.")
        return r

    def list_roles(self) -> Dict[str, Any]:
        items = []
        for r in self._roles():
            cands = []
            for b in self.b.bindings.list(self.t):
                if b.provider in (r.get("providers") or []):
                    o = self._binding_obj(b, full=False)
                    cands.append({"binding_id": b.binding_id, "provider": b.provider, "provider_label": o["provider_label"], "mode": o["mode"], "environment": o["environment"],
                                  "metered": o["metered"], "setup_state": o["setup"]["state"], "authorizations": o["authorizations"]})
            items.append({"role": r["id"], "label": r.get("label", r["id"]), "capabilities": list(r.get("capabilities") or []), "providers": list(r.get("providers") or []),
                          "binding_id": self.b.route(r["id"]) or None, "candidates": cands, "history": self.b.route_history(r["id"])})
        return _doc("list", items=items, next_cursor=None, total=len(items), as_of=self.clock())

    def switch_preview(self, role: str, body: Any) -> Dict[str, Any]:
        from .provider_status import is_metered_connectivity   # noqa: PLC0415
        body = _need_body(body, {"to_binding_id"}, {"to_binding_id"})
        r = self._role(role)
        to = self.b.bindings.get(self.t, str(body["to_binding_id"]))
        if to is None:
            raise UiError(422, "invalid", "There is no such connection.", fields=[field_error("/to_binding_id", "enum", "Choose one of your connections.")])
        if to.provider not in (r.get("providers") or []):
            raise UiError(422, "invalid", "That connection cannot do this job.", fields=[field_error("/to_binding_id", "enum", "Choose a connection for this role.")])
        cur_id = self.b.route(role)
        if cur_id == to.binding_id:
            raise UiError(409, "conflict", "That is already the connection used for this.")
        voids: List[Dict[str, Any]] = []
        reauth: List[Dict[str, Any]] = []
        if cur_id:
            for x in self._all_authorizations():
                if x["binding"]["binding_id"] == cur_id and x["state"] not in ("revoked", "expired"):
                    voids.append({"kind": x["authority"], "id": x["policy_id"], "label": self._auth_label(x)})
                    reauth.append({"kind": x["authority"], "id": x["policy_id"], "suggested": self._suggest(x, to)})
            for a in self.b.approvals.with_status(self.t, "approved"):
                from .outbound import effect_from_json   # noqa: PLC0415
                e = effect_from_json(a["effect"])
                if e.binding_id == cur_id:
                    from .approval_card import mask_subject   # noqa: PLC0415
                    voids.append({"kind": "approval", "id": e.effect_id, "label": f"Approved, not yet sent: {OPERATION_TITLES.get(e.operation, e.operation)}"
                                  + (f" to {mask_subject(e.subject)}" if e.subject else "")})
        queued = list(getattr(self.b, "queued_for", lambda *_: [])(role, cur_id)) if cur_id else []
        records = self.b.consent.captured_via_count(self.t, cur_id) if cur_id else 0
        carried = bool(cur_id) and self.b.consent.carried_over(self.t, cur_id, to.binding_id)
        metered = is_metered_connectivity(to)
        setup = self.b.status.status(self.t, to.binding_id)["setup"]
        doc = _doc("switch_preview", role=role, **{"from": self._summary(cur_id) if cur_id else None}, to=self._summary(to.binding_id) | {"metered": metered}, voids=voids,
                   reauthorization_required=reauth, queued=queued, consent={"carry_over_required": records > 0 and not carried, "records": records, "carried_over": carried},
                   metered=metered, needs_paid_authorization=bool(metered and cur_id), paid_authorization_form=C.paid_authorization_form(self._currency(to.provider)) if metered and cur_id else None,
                   setup={"state": setup["state"], "needed": setup["needed"]}, warnings=["setup_needed"] if setup["state"] != "ready" else [])
        doc["preview_digest"] = hashlib.sha256(json.dumps({k: doc[k] for k in ("role", "from", "to", "voids", "queued", "metered", "needs_paid_authorization")}, sort_keys=True, default=str).encode()).hexdigest()
        return doc

    def _suggest(self, x: Mapping[str, Any], to: Any) -> Optional[Dict[str, Any]]:
        """A create body for the same permission on the new connection, when the new connection is the same provider (otherwise what it may do differs and nothing is suggested)."""
        if x["binding"]["provider"] != to.provider:
            return None
        _, cur = self._find(x["policy_id"])
        if x["authority"] == "standing_policy":
            c = cur.canonical_form()
            body = {k: c[k] for k in ("channel", "recipient_selector", "message_classes", "operations", "max_calls", "spend_limit_minor", "currency", "per_action_cap_minor",
                                      "rate_calls", "rate_window_s", "quiet_hours", "note") if c.get(k) is not None}
            return {"authority": "standing_policy", "binding_id": to.binding_id, **body}
        return {"authority": "terms_grant", "binding_id": to.binding_id, "operations": list(cur.operations), "max_calls": cur.max_calls, "spend_limit_minor": cur.spend_limit_minor,
                "currency": cur.currency}

    def switch(self, role: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = _need_body(body, {"to_binding_id", "preview_digest", "paid_authorization", "reason"}, {"to_binding_id", "preview_digest"})
        reason = _reason(body, required=False)
        preview = self.switch_preview(role, {"to_binding_id": body["to_binding_id"]})
        if body["preview_digest"] != preview["preview_digest"]:
            raise UiError(409, "stale_preview", "What you confirmed is not what would happen now. Look at it again.", extra={"preview": preview})
        cur_id, to_id = self.b.route(role), body["to_binding_id"]
        paid_id = None
        if preview["needs_paid_authorization"]:
            pa = body.get("paid_authorization")
            if not isinstance(pa, dict):
                raise UiError(422, "paid_connectivity_not_authorized", "This connection is metered: switching to it needs an authorization with a spending cap.",
                              extra={"code": "paid_connectivity_not_authorized", "form": preview["paid_authorization_form"]})
            if "authorization_id" in pa:
                match = next((a for a in self.b.status.paid_authorizations(self.t) if a["authorization_id"] == pa["authorization_id"]), None)
                if not match or match["state"] != "active" or (match["from_binding_id"], match["to_binding_id"]) != (cur_id, to_id):
                    raise UiError(422, "paid_connectivity_not_authorized", "That authorization is not active for exactly this switch.", extra={"code": "paid_connectivity_not_authorized"})
                paid_id = match["authorization_id"]
            else:
                errs = C.check(preview["paid_authorization_form"], pa)
                if errs:
                    raise UiError(422, "invalid", "Some answers need another look.", fields=[dict(e, path="/paid_authorization" + e["path"]) for e in errs])
                paid_id = self._create_paid(cur_id, to_id, pa, actor)
        for v in preview["voids"]:                                    # end what was given for the old connection first: the safe order if anything fails after this
            if v["kind"] == "standing_policy":
                if not self.b.standing.store.state(self.t, v["id"])["revoked"]:
                    self.b.standing.revoke(self.t, v["id"], actor=actor, reason=f"connection switched ({role})")
            elif v["kind"] == "terms_grant":
                self.b.bindings.revoke_grant(self.t, v["id"], actor=actor, reason=f"connection switched ({role})")
            else:
                self.b.approvals.revoke(self.t, v["id"], actor=actor, reason=f"connection switched ({role})")
        self.b.set_route(role, to_id, actor)
        self.b.approvals.audit(tenant=self.t, principal=actor, phase="route_switched", code="ok",
                               detail={"role": role, "from": cur_id, "to": to_id, "voided": len(preview["voids"]), "reason": reason, "paid_authorization": paid_id})
        hook = getattr(self.b, "on_switched", None)
        if callable(hook):
            hook(role, cur_id, to_id)
        item = next(i for i in self.list_roles()["items"] if i["role"] == role)
        return 200, _doc("switch", switched=True, role=item, voided=preview["voids"], reauthorization_required=preview["reauthorization_required"],
                         consent=preview["consent"], paid_authorization_id=paid_id, warnings=preview["warnings"])

    def carry_over_consent(self, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = _need_body(body, {"from_binding_id", "to_binding_id", "evidence_ref"}, {"from_binding_id", "to_binding_id", "evidence_ref"})
        for k in ("from_binding_id", "to_binding_id"):
            if self.b.bindings.get(self.t, str(body[k])) is None:
                raise UiError(422, "invalid", "There is no such connection.", fields=[field_error(f"/{k}", "enum", "Choose one of your connections.")])
        ev = body["evidence_ref"]
        if not isinstance(ev, str) or not (3 <= len(ev.strip()) <= 200):
            raise UiError(422, "invalid", "Say where you know this from.", fields=[field_error("/evidence_ref", "minLength", "A few words about why their consent still holds (3 to 200 characters).")])
        created = self.b.consent.carry_over(self.t, body["from_binding_id"], body["to_binding_id"], actor=actor, evidence_ref=ev.strip())
        self.b.approvals.audit(tenant=self.t, principal=actor, phase="consent_carried_over", code="ok", detail={"from": body["from_binding_id"], "to": body["to_binding_id"]})
        return 200, _doc("consent_carry_over", recorded=bool(created), already=not created)

    # ── paid connectivity ────────────────────────────────────────────────────────────────────────────
    def list_paid(self) -> Dict[str, Any]:
        items = self.b.status.paid_authorizations(self.t)
        return _doc("list", items=[{**a, "cost_cap": {"amount_minor": a["cost_cap_minor"], "currency": a["currency"]}} for a in items], next_cursor=None, total=len(items), as_of=self.clock())

    def _create_paid(self, frm: str, to: str, f: Mapping[str, Any], actor: str) -> str:
        from .provider_status import PaidConnectivityAuthorization   # noqa: PLC0415
        aid = "pa_" + _secrets.token_hex(5)
        try:
            self.b.status.authorize_paid_fallback(PaidConnectivityAuthorization(
                authorization_id=aid, tenant=self.t, from_binding_id=frm, to_binding_id=to, cost_cap_minor=int(f["cost_cap_minor"]), currency=f["currency"],
                expires_at=f["expires_at"], authorized_by=actor))
        except (ValueError, KeyError, TypeError) as e:
            raise UiError(422, "refused", str(e)[:300], extra={"code": "refused"}) from None
        return aid

    def paid_form(self) -> Dict[str, Any]:
        return _doc("form", form=C.paid_authorization_form("USD"))

    def create_paid(self, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        body = dict(_need_body(body, {"from_binding_id", "to_binding_id", "cost_cap_minor", "currency", "expires_at"}, {"from_binding_id", "to_binding_id"}))
        frm, to = body.pop("from_binding_id"), body.pop("to_binding_id")
        errs = C.check(C.paid_authorization_form(), body)
        if errs:
            raise UiError(422, "invalid", "Some answers need another look.", fields=errs)
        for k, v in (("from_binding_id", frm), ("to_binding_id", to)):
            if self.b.bindings.get(self.t, v) is None:
                raise UiError(422, "invalid", "There is no such connection.", fields=[field_error(f"/{k}", "enum", "Choose one of your connections.")])
        aid = self._create_paid(frm, to, body, actor)
        return 201, _doc("paid_authorization", authorization=next(a for a in self.b.status.paid_authorizations(self.t) if a["authorization_id"] == aid))

    def revoke_paid(self, authorization_id: str, body: Any, actor: str) -> Tuple[int, Dict[str, Any]]:
        _need_body(body, set())
        if not any(a["authorization_id"] == authorization_id for a in self.b.status.paid_authorizations(self.t)):
            raise UiError(404, "not_found", "There is no such authorization.")
        self.b.status.revoke_paid_fallback(self.t, authorization_id, actor=actor)
        return 200, _doc("paid_authorization", authorization=next(a for a in self.b.status.paid_authorizations(self.t) if a["authorization_id"] == authorization_id))


# ═══ HTTP ═══════════════════════════════════════════════════════════════════════════════════════════════
def mount(app: Any, hub: IntegrationHub, require_person: Callable[[Any], Any]) -> Dict[str, Any]:
    """Add the routes. Returns the ``human_only`` policies of those that change something (the app merges them into its route table)."""
    from fastapi import Body, HTTPException, Request   # noqa: PLC0415
    from fastapi.responses import JSONResponse   # noqa: PLC0415

    P = C.PREFIX
    policies = C.policies()
    registered: set = set()

    def actor_of(request: Any) -> str:
        return TENANT_ACTOR + str(require_person(request).principal)

    def read(request: Any, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        require_person(request)
        try:
            return fn()
        except UiError as e:
            raise HTTPException(e.status, e.body()) from None

    def act(request: Any, route: str, body: Any, fn: Callable[[str], Tuple[int, Dict[str, Any]]]) -> Any:
        actor = actor_of(request)
        try:
            status, payload, replay = hub.run(route, request.headers.get("idempotency-key"), body, lambda: fn(actor))
        except UiError as e:
            raise HTTPException(e.status, e.body()) from None
        return JSONResponse(payload, status_code=status, headers={"Idempotent-Replay": "true"} if replay else {})

    def r(method: str, path: str) -> str:
        route = f"{method} {P}{path}"
        if method != "GET":
            if route not in C.ROUTES:
                raise RuntimeError(f"{route} is not in agentic_os/integration/ui_contract.py ROUTES: add it there")
            registered.add(route)
        return route

    def body_of(b: Any) -> Any:
        return b if isinstance(b, dict) else {}

    @app.get(f"{P}/descriptors")
    def _descriptors(request: Request) -> Dict[str, Any]:
        return read(request, hub.descriptors)

    @app.get(f"{P}/context-schemas")
    def _ctx(request: Request) -> Dict[str, Any]:
        return read(request, hub.context_schemas)

    @app.post(f"{P}/context-schemas/validate")
    def _ctx_validate(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        r("POST", "/context-schemas/validate")
        return read(request, lambda: hub.validate_context_value(body))

    # policies and grants
    @app.get(f"{P}/policies")
    def _policies(request: Request, binding_id: str = "", state: str = "", authority: str = "", limit: Optional[str] = None, cursor: Optional[str] = None) -> Dict[str, Any]:
        return read(request, lambda: hub.list_policies(binding_id=binding_id, state=state, authority=authority, limit=limit, cursor=cursor))

    @app.get(f"{P}/policy-schema")
    def _policy_schema(request: Request, binding_id: str = "", authority: str = "standing_policy") -> Dict[str, Any]:
        return read(request, lambda: hub.policy_form(binding_id, authority))

    @app.post(f"{P}/policies")
    def _policy_create(request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/policies"), body, lambda a: hub.create_policy(body, a))

    @app.get(f"{P}/policies/{{policy_id}}")
    def _policy(policy_id: str, request: Request) -> Dict[str, Any]:
        return read(request, lambda: hub.get_policy(policy_id))

    @app.get(f"{P}/policies/{{policy_id}}/activity")
    def _policy_activity(policy_id: str, request: Request, limit: Optional[str] = None, cursor: Optional[str] = None) -> Dict[str, Any]:
        return read(request, lambda: hub.policy_activity(policy_id, limit=limit, cursor=cursor))

    @app.get(f"{P}/policies/{{policy_id}}/shadow-report")
    def _shadow(policy_id: str, request: Request) -> Dict[str, Any]:
        return read(request, lambda: hub.shadow_report(policy_id))

    for verb, fn_name in (("revise", "revise_policy"), ("revoke", "revoke_policy"), ("pause", "pause_policy"), ("resume", "resume_policy"), ("mode", "set_policy_mode")):
        def _make(verb: str = verb, fn_name: str = fn_name) -> None:
            @app.post(f"{P}/policies/{{policy_id}}/{verb}", name=f"integrations_policy_{verb}")
            def _h(policy_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
                return act(request, r("POST", f"/policies/{{policy_id}}/{verb}"), {"policy_id": policy_id, **body_of(body)}, lambda a: getattr(hub, fn_name)(policy_id, body, a))
        _make()

    # kill switch and usage
    @app.get(f"{P}/kill-switch")
    def _kill(request: Request) -> Dict[str, Any]:
        return read(request, hub.kill_switch)

    @app.post(f"{P}/kill-switch")
    def _kill_set(request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/kill-switch"), body, lambda a: hub.set_kill_switch(body, a))

    @app.get(f"{P}/usage")
    def _usage(request: Request) -> Dict[str, Any]:
        return read(request, hub.usage)

    # receipts
    @app.get(f"{P}/receipts")
    def _receipts(request: Request, state: str = "", binding_id: str = "", authority_kind: str = "", policy_id: str = "", limit: Optional[str] = None,
                  cursor: Optional[str] = None) -> Dict[str, Any]:
        return read(request, lambda: hub.list_receipts(state=state, binding_id=binding_id, authority_kind=authority_kind, policy_id=policy_id, limit=limit, cursor=cursor))

    @app.post(f"{P}/receipts/reconcile-all")
    def _reconcile_all(request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/receipts/reconcile-all"), body, lambda a: hub.reconcile_all(body, a))

    @app.get(f"{P}/receipts/{{effect_id}}")
    def _receipt(effect_id: str, request: Request) -> Dict[str, Any]:
        return read(request, lambda: hub.get_receipt(effect_id))

    @app.post(f"{P}/receipts/{{effect_id}}/reconcile")
    def _reconcile(effect_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/receipts/{effect_id}/reconcile"), {"effect_id": effect_id, **body_of(body)}, lambda a: hub.reconcile(effect_id, body, a))

    @app.post(f"{P}/receipts/{{effect_id}}/release")
    def _release(effect_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/receipts/{effect_id}/release"), {"effect_id": effect_id, **body_of(body)}, lambda a: hub.release(effect_id, body, a))

    # timelines
    @app.get(f"{P}/timelines/{{kind}}")
    def _tl_subjects(kind: str, request: Request, q: str = "", limit: Optional[str] = None, cursor: Optional[str] = None) -> Dict[str, Any]:
        return read(request, lambda: hub.timeline_subjects(kind, q=q, limit=limit, cursor=cursor))

    @app.get(f"{P}/timelines/{{kind}}/{{subject_id}}")
    def _tl(kind: str, subject_id: str, request: Request) -> Dict[str, Any]:
        return read(request, lambda: hub.timeline(kind, subject_id))

    # connectivity
    @app.get(f"{P}/providers")
    def _providers(request: Request) -> Dict[str, Any]:
        return read(request, lambda: _doc("list", items=hub.providers(), next_cursor=None, total=len(hub.providers()), as_of=hub.clock()))

    @app.get(f"{P}/bindings")
    def _bindings(request: Request) -> Dict[str, Any]:
        return read(request, hub.list_bindings)

    @app.get(f"{P}/binding-schema")
    def _binding_schema(request: Request, binding_id: str = "") -> Dict[str, Any]:
        return read(request, lambda: hub.binding_form(binding_id=binding_id))

    @app.post(f"{P}/bindings")
    def _binding_create(request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/bindings"), body, lambda a: hub.create_binding(body, a))

    @app.get(f"{P}/bindings/{{binding_id}}")
    def _binding(binding_id: str, request: Request) -> Dict[str, Any]:
        return read(request, lambda: hub.get_binding(binding_id))

    @app.put(f"{P}/bindings/{{binding_id}}")
    def _binding_update(binding_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("PUT", "/bindings/{binding_id}"), {"binding_id": binding_id, **body_of(body)}, lambda a: hub.update_binding(binding_id, body, a))

    @app.put(f"{P}/bindings/{{binding_id}}/credential")
    def _binding_credential(binding_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("PUT", "/bindings/{binding_id}/credential"), {"binding_id": binding_id, **body_of(body)}, lambda a: hub.set_credential(binding_id, body, a))

    @app.post(f"{P}/bindings/{{binding_id}}/check")
    def _binding_check(binding_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/bindings/{binding_id}/check"), {"binding_id": binding_id, **body_of(body)}, lambda a: hub.check_binding(binding_id, body, a))

    @app.post(f"{P}/bindings/{{binding_id}}/attestations")
    def _binding_attest(binding_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/bindings/{binding_id}/attestations"), {"binding_id": binding_id, **body_of(body)}, lambda a: hub.attest(binding_id, body, a))

    @app.get(f"{P}/roles")
    def _roles(request: Request) -> Dict[str, Any]:
        return read(request, hub.list_roles)

    @app.post(f"{P}/roles/{{role}}/switch-preview")
    def _switch_preview(role: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        r("POST", "/roles/{role}/switch-preview")                       # a preview changes nothing: no idempotency record, only the person's session and the policy
        return read(request, lambda: hub.switch_preview(role, body))

    @app.post(f"{P}/roles/{{role}}/switch")
    def _switch(role: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/roles/{role}/switch"), {"role": role, **body_of(body)}, lambda a: hub.switch(role, body, a))

    @app.post(f"{P}/consent/carry-over")
    def _carry(request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/consent/carry-over"), body, lambda a: hub.carry_over_consent(body, a))

    @app.get(f"{P}/paid-authorizations")
    def _paid(request: Request) -> Dict[str, Any]:
        return read(request, hub.list_paid)

    @app.get(f"{P}/paid-authorization-schema")
    def _paid_schema(request: Request) -> Dict[str, Any]:
        return read(request, hub.paid_form)

    @app.post(f"{P}/paid-authorizations")
    def _paid_create(request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/paid-authorizations"), body, lambda a: hub.create_paid(body, a))

    @app.post(f"{P}/paid-authorizations/{{authorization_id}}/revoke")
    def _paid_revoke(authorization_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Any:
        return act(request, r("POST", "/paid-authorizations/{authorization_id}/revoke"), {"authorization_id": authorization_id, **body_of(body)},
                   lambda a: hub.revoke_paid(authorization_id, body, a))

    app.state.integration_ui = hub
    return policies


__all__ = ["IntegrationHub", "mount"]
