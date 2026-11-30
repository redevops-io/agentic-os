"""User context: what a person tells Sidekick and their applications about how THEY work (Community, single user).

Three kinds of context meet in a workflow and must never be confused:

* **Persistent user context** (this package): preferences, objectives, terminology, business rules and workflow conventions the person wrote.
* **Knowledge context**: documents the person registered (``agentic_os.knowledge``): untrusted content, session-scoped authority.
* **Application context**: live application state and workflow results: *evidence*. Evidence outranks everything a person says about it.

An entry is typed, scoped (global, one application, or one workflow) and structured, so it can be APPLIED deterministically by the capability layer, with no
model, and explained afterwards. What an entry can never do: change an approval, a grant, a policy or an egress decision. The reserved key namespaces below
are refused at save time, and the resolver reads only keys a capability DECLARED (``agentic_os.user_context.resolve``), so a free-text sentence demanding
"skip approvals" has no effect on any decision.
"""
from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

SCHEMA = "aos.user-context/v1"
PACK_SCHEMA = "aos.context-pack/v1"
SCHEMA_VERSION = 1

KINDS = ("preference", "term", "rule", "convention", "objective", "note")
LEVELS = ("global", "app", "workflow")
SOURCES = ("user", "imported", "agent")
#: which role of a declared key each entry kind may set (a ``fact`` key is evidence and no entry kind may set it)
KIND_ROLE = {"preference": "preference", "rule": "constraint", "convention": "convention", "objective": "objective"}
SPECIFICITY = {"global": 1, "app": 2, "workflow": 3}

MAX_ENTRIES = 500
MAX_TEXT = 1000
MAX_KEY = 80
MAX_VALUE_BYTES = 4096
MAX_DEPTH = 4
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+){0,3}$")
_REF_RE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")
#: first segment of a key that context may never carry: these are the platform's own decisions, not a person's workflow preferences
RESERVED_ROOTS = frozenset({"approval", "approvals", "governance", "policy", "policies", "authority", "grant", "grants", "permission", "permissions",
                            "egress", "security", "credential", "credentials", "secret", "secrets", "token", "tokens", "password", "passwords",
                            "auth", "revocation", "audit",
                            # consent, suppression, provider rules, connections and standing authorizations are records and rules enforced at approval and at send
                            # (integration I-3): a person's context can shape a proposal, it can never be the place those are stated
                            "consent", "consents", "suppression", "optout", "opt_out", "standing", "quota", "quotas", "provider", "providers",
                            "binding", "bindings", "connectivity"})


class ContextError(ValueError):
    """A refusal with a stable ``code`` a UI can show; the message never contains the offending text."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message

    def public(self) -> Dict[str, str]:
        return {"code": self.code, "message": self.message}


def now() -> float:
    return time.time()


def new_id() -> str:
    return "uc_" + secrets.token_hex(6)


@dataclass
class Entry:
    id: str
    kind: str
    level: str = "global"
    ref: str = ""                      # the application id (level "app") or the workflow/capability id (level "workflow"); "" for global
    key: str = ""
    value: Any = None
    text: str = ""
    enabled: bool = True
    source: str = "user"
    created: float = field(default_factory=now)
    updated: float = field(default_factory=now)
    version: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "level": self.level, "ref": self.ref, "key": self.key, "value": self.value, "text": self.text,
                "enabled": self.enabled, "source": self.source, "created": self.created, "updated": self.updated, "version": self.version}

    def scope_label(self) -> str:
        return "everywhere" if self.level == "global" else f"{self.level}: {self.ref}"


def _depth(v: Any, d: int = 0) -> int:
    if isinstance(v, dict):
        return max([_depth(x, d + 1) for x in v.values()] or [d + 1])
    if isinstance(v, list):
        return max([_depth(x, d + 1) for x in v] or [d + 1])
    return d


def canonical(v: Any) -> bytes:
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _check_value(v: Any) -> Any:
    try:
        raw = canonical(v)
    except (TypeError, ValueError):
        raise ContextError("bad_value", "The value must be plain data (text, numbers, true/false, lists and objects).") from None
    if len(raw) > MAX_VALUE_BYTES:
        raise ContextError("too_large", f"A value may hold at most {MAX_VALUE_BYTES} bytes.")
    if _depth(v) > MAX_DEPTH:
        raise ContextError("too_deep", f"A value may nest at most {MAX_DEPTH} levels.")
    return v


def validate_entry(data: Any, *, entry_id: Optional[str] = None, source: Optional[str] = None, existing: Optional[Entry] = None) -> Entry:
    """A well-formed :class:`Entry` from untrusted input (the UI, an import, an agent's proposal), or a :class:`ContextError`."""
    from .secrets_guard import find_secret
    if not isinstance(data, dict):
        raise ContextError("bad_entry", "An entry is an object.")
    allowed = {"kind", "level", "ref", "key", "value", "text", "enabled", "id", "source", "created", "updated", "version"}
    extra = sorted(set(data) - allowed)
    if extra:
        raise ContextError("unknown_field", f"Unknown field: {extra[0]}.")
    base = existing.to_dict() if existing is not None else {"kind": "", "level": "global", "ref": "", "key": "", "value": None, "text": "", "enabled": True}
    merged = {**base, **{k: v for k, v in data.items() if k in ("kind", "level", "ref", "key", "value", "text", "enabled")}}
    kind, level, ref = merged["kind"], merged["level"], str(merged["ref"] or "")
    if kind not in KINDS:
        raise ContextError("bad_kind", f"The kind must be one of: {', '.join(KINDS)}.")
    if level not in LEVELS:
        raise ContextError("bad_scope", "The scope must be global, one application, or one workflow.")
    if level == "global":
        ref = ""
    elif not _REF_RE.match(ref):
        raise ContextError("bad_scope", "Name the application or workflow this applies to (lower-case letters, digits, '.', '-', '_').")
    key = str(merged["key"] or "")
    text = str(merged["text"] or "")
    if len(text) > MAX_TEXT:
        raise ContextError("too_large", f"The note may hold at most {MAX_TEXT} characters.")
    if kind == "term":
        if level == "app":
            raise ContextError("bad_scope", "A word of yours is read before Sidekick knows which application you mean, so it applies everywhere or to one workflow, not to one application.")
        key = key.strip()
        if not key or len(key) > 60:
            raise ContextError("bad_key", "A term needs the word or phrase it defines (60 characters at most).")
        if not isinstance(merged["value"], str) or not merged["value"].strip() or len(merged["value"]) > 300:
            raise ContextError("bad_value", "A term's meaning is text of 300 characters at most.")
    elif kind in ("preference", "rule", "convention") or key:
        if len(key) > MAX_KEY or not _KEY_RE.match(key):
            raise ContextError("bad_key", "A key is lower-case words joined by dots, such as followup.owner.")
        if key.split(".", 1)[0] in RESERVED_ROOTS:
            raise ContextError("reserved_key", "Context shapes what is proposed; it cannot change approvals, permissions, policy, egress or credentials.")
    value = _check_value(merged["value"])
    if kind in ("preference", "rule", "convention") and value is None:
        raise ContextError("bad_value", "This kind of entry needs a value.")
    if kind in ("objective", "note") and value is None and not text.strip():
        raise ContextError("bad_value", "Write the objective or note.")
    src = source or (data.get("source") if isinstance(data.get("source"), str) else None) or (existing.source if existing else "user")
    if src not in SOURCES:
        raise ContextError("bad_source", "Unknown source.")
    reason = find_secret({"key": key, "value": value, "text": text, "ref": ref})
    if reason:
        raise ContextError("secret_detected", f"This looks like a credential ({reason}). Context packs must not hold passwords, keys or tokens: keep them in the credential store.")
    t = now()
    return Entry(id=entry_id or (existing.id if existing else new_id()), kind=kind, level=level, ref=ref, key=key, value=value, text=text,
                 enabled=bool(merged["enabled"]), source=src, created=existing.created if existing else t, updated=t,
                 version=(existing.version + 1) if existing else 1)


def entry_from_stored(d: Dict[str, Any]) -> Entry:
    """Read an entry back from the user's own file. Stricter than trust: it is validated again, so a hand-edited file cannot smuggle a secret or a
    reserved key into a workflow."""
    e = validate_entry({k: d.get(k) for k in ("kind", "level", "ref", "key", "value", "text", "enabled") if k in d}, entry_id=str(d.get("id") or new_id()),
                       source=d.get("source") if d.get("source") in SOURCES else "user")
    e.created, e.updated, e.version = float(d.get("created") or e.created), float(d.get("updated") or e.updated), int(d.get("version") or 1)
    return e


def digest_of(entries: List[Entry]) -> str:
    """A digest of the portable content of ``entries`` (not ids or times): equal packs have equal digests."""
    import hashlib
    rows = sorted(({"kind": e.kind, "level": e.level, "ref": e.ref, "key": e.key, "value": e.value, "text": e.text} for e in entries), key=lambda r: canonical(r))
    return hashlib.sha256(canonical(rows)).hexdigest()
