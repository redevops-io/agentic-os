"""Signed approval tokens: carry a human approval to an operator over HTTP without making it forgeable.

The runtime knows a node was approved (``_approval`` marker in the node inputs). In-process that marker is
trusted. Over HTTP the operator's ``/invoke`` must strip every client-supplied ``_approval*`` key (forgery
defence), which also strips the legitimate marker. The fix: the runtime sends an HMAC-signed token in a
separate body field, and the operator re-injects the marker only from a token that verifies.

Token: ``b64url(payload_json) + "." + b64url(HMAC-SHA256(secret, payload_bytes))``. The payload is canonical
JSON (sorted keys, no whitespace) binding: operator, capability, mission_id, node_id, ``inputs_sha256``,
``tenant`` (whose work it approves), ``approver`` (who approved), the approval ``marker``, ``exp`` (epoch seconds) and a
random ``nonce``.

Tenant binding is always enforced: a bound token authorises nothing for another tenant (neither the caller's own nor one
claimed in the inputs), and a caller signed in as a tenant needs a token bound to that tenant. A token that names no
approver is refused where an identity is required: a production deployment with tenants, or
``AGENTIC_OS_REQUIRE_APPROVER_IDENTITY=1``.

``inputs_sha256`` is the SHA-256 of the canonical JSON of the inputs after removing runtime-meta keys:
any key whose lowercased name starts with ``_approval`` (or ``__approval``), plus ``_mission``, ``_goal`` and
``_node`` (top level only; nested dicts are hashed as-is). An approval for refund INV-1 $10 therefore cannot
be replayed for INV-2 or $999.

Secret: ``secrets.bootstrap.managed_secret("AGENTIC_OS_APPROVAL_SECRET")`` at call time: the stored value (resolved in
memory at start-up, or the platform secrets file written by ``agentic-os secrets init``), else the environment variable
(docs/SECRETS.md). Unset/empty => mint returns None and verify
always returns None (fail closed: approved execution over HTTP is unavailable, never open).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets as _secrets
import threading
import time
from typing import Protocol, runtime_checkable

ENV_SECRET = "AGENTIC_OS_APPROVAL_SECRET"
_META_KEYS = {"_mission", "_goal", "_node"}


def _managed() -> str:
    """The approval secret for this process (secrets.bootstrap.managed_secret: the stored value, else the environment
    variable). Never generates, never raises."""
    try:
        from agentic_os.secrets.bootstrap import managed_secret  # noqa: PLC0415
        configured = managed_secret(ENV_SECRET)
        if configured:
            return configured
        from agentic_os.desktop_credentials import CREDENTIALS
        return CREDENTIALS.local_approval_secret()
    except Exception:  # noqa: BLE001
        return os.environ.get(ENV_SECRET, "")


def _secret_bytes(secret: "bytes | str | None" = None) -> bytes:
    s = _managed() if secret is None else secret
    return s.encode() if isinstance(s, str) else (s or b"")


def is_approval_key(k: object) -> bool:
    return isinstance(k, str) and k.lstrip("_").lower().startswith("approval")


def strip_approval_keys(obj):
    """Recursively drop every ``*approval*``-prefixed key (case-insensitive, any leading underscores)."""
    if isinstance(obj, dict):
        return {k: strip_approval_keys(v) for k, v in obj.items() if not is_approval_key(k)}
    if isinstance(obj, list):
        return [strip_approval_keys(v) for v in obj]
    return obj


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()


def inputs_hash(inputs: dict) -> str:
    clean = {k: v for k, v in (inputs or {}).items() if not is_approval_key(k) and k not in _META_KEYS}
    return hashlib.sha256(canonical(clean)).hexdigest()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _norm_id(v: object) -> "str | None":
    """Normalise an id for binding: None/blank => None, else str."""
    if v is None:
        return None
    v = v if isinstance(v, str) else str(v)
    return v if v.strip() else None


def _binding_ok(bound: object, presented: object) -> bool:
    """True iff the signed-payload value ``bound`` is satisfied by the caller-presented value.
    bound null/blank => unbound dimension (minter chose no binding) => anything is accepted.
    bound set => presented must be present and equal (constant time); missing/empty/whitespace => False."""
    b = _norm_id(bound)
    if b is None:
        return True
    p = presented if isinstance(presented, str) else (None if presented is None else str(presented))
    if p is None or p == "":
        return False
    return hmac.compare_digest(b.encode(), p.encode())


ENV_REQUIRE_APPROVER = "AGENTIC_OS_REQUIRE_APPROVER_IDENTITY"


def approver_identity_required() -> bool:
    """Whether an approval has to name who gave it: switched on explicitly, or a production deployment with tenants."""
    if os.environ.get(ENV_REQUIRE_APPROVER, "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    from .control_auth import ENV_TENANT_LIMITS  # noqa: PLC0415
    from .profile import is_production  # noqa: PLC0415
    return is_production() and bool(os.environ.get(ENV_TENANT_LIMITS, "").strip())


def mint_approval_token(secret: "bytes | str | None" = None, *, operator: str, capability: str,
                        mission_id: "str | None", node_id: "str | None", inputs: dict, marker: dict,
                        tenant: "str | None" = None, approver: "str | None" = None,
                        ttl_s: int = 300, now: "float | None" = None) -> "str | None":
    """``tenant`` and ``approver`` default to the marker's ``tenant`` and ``by``."""
    key = _secret_bytes(secret)
    if not key:
        return None
    payload = canonical({
        "operator": operator, "capability": capability,
        "mission_id": _norm_id(mission_id), "node_id": _norm_id(node_id),
        "inputs_sha256": inputs_hash(inputs), "marker": marker,
        "tenant": _norm_id(tenant if tenant is not None else (marker or {}).get("tenant")),
        "approver": _norm_id(approver if approver is not None else (marker or {}).get("by")),
        "exp": (time.time() if now is None else now) + ttl_s, "nonce": _secrets.token_hex(16)})
    return _b64(payload) + "." + _b64(hmac.new(key, payload, hashlib.sha256).digest())


def verify_approval_token(secret: "bytes | str | None" = None, token: object = None, *, operator: str,
                          capability: str, inputs: dict, now: "float | None" = None,
                          mission_id: "str | None" = None, node_id: "str | None" = None,
                          caller_tenant: "str | None" = None, require_approver: "bool | None" = None,
                          binding: "dict | None" = None,
                          replay_guard: "ReplayGuard | None" = None) -> "dict | None":
    """Return the approval marker iff the token fully verifies, else None. Never raises.

    ``caller_tenant`` is the tenant the caller AUTHENTICATED as (``None`` for a caller that is not a tenant). On success
    ``binding``, when given, receives the signed ``tenant`` and ``approver``. ``require_approver`` defaults to
    :func:`approver_identity_required`. A refused token is not consumed."""
    key = _secret_bytes(secret)
    if not key or not isinstance(token, str):
        return None
    try:
        p64, s64 = token.split(".")
        payload, sig = _unb64(p64), _unb64(s64)
        if not hmac.compare_digest(hmac.new(key, payload, hashlib.sha256).digest(), sig):
            return None
        d = json.loads(payload)
        t = time.time() if now is None else now
        if not (isinstance(d, dict) and float(d["exp"]) > t):
            return None
        if d["operator"] != operator or d["capability"] != capability:
            return None
        # FAIL CLOSED binding: a dimension the token binds (non-null in the SIGNED payload) must be matched by a
        # presented, non-empty value. A missing/None/empty presented value is a mismatch. Only a dimension the
        # minter left null (unbound) is not checked.
        if not _binding_ok(d.get("mission_id"), mission_id) or not _binding_ok(d.get("node_id"), node_id):
            return None
        if not hmac.compare_digest(str(d["inputs_sha256"]), inputs_hash(inputs)):
            return None
        marker = d["marker"]
        if not isinstance(marker, dict):
            return None
        tenant, approver = _norm_id(d.get("tenant")), _norm_id(d.get("approver"))
        if caller_tenant is not None and tenant != caller_tenant:
            return None
        claimed = (inputs or {}).get("_tenant")
        if tenant is not None and claimed not in (None, "") and str(claimed) != tenant:
            return None
        if approver is None and (approver_identity_required() if require_approver is None else require_approver):
            return None
        if replay_guard is not None and not replay_guard.consume(str(d["nonce"]), float(d["exp"]), now=t):
            return None
        if binding is not None:
            binding.update(tenant=tenant, approver=approver)
        return marker
    except Exception:  # noqa: BLE001 - malformed token of any shape fails closed
        return None


def approval_token_binding(token: str) -> dict:
    """The mission and node the SIGNED payload of an approval token binds (None = unbound). Call it only for a token that
    ``verify_approval_token`` accepted; it does not verify anything itself."""
    try:
        d = json.loads(_unb64(token.split(".")[0]))
        return {"mission_id": _norm_id(d.get("mission_id")), "node_id": _norm_id(d.get("node_id"))}
    except Exception:  # noqa: BLE001
        return {"mission_id": None, "node_id": None}


@runtime_checkable
class SharedStore(Protocol):
    """SEAM for multi-replica deployments (no implementation shipped). ``ReplayGuard`` and the Operator
    idempotency cache are PER-PROCESS; with N replicas a replayed approval token or a retried idempotency key
    can land on a different replica and be accepted/re-executed. A shared backend (e.g. Redis ``SET key NX EX
    ttl``) implementing this protocol is the intended fix: ``consume`` is an atomic set-if-absent that is True
    only for the first caller; ``get``/``put`` hold idempotency results with a TTL. Until one is wired, run a
    single replica (or sticky-route by operator) and set AGENTIC_OS_REPLICAS so a warning is logged."""

    def consume(self, nonce: str, exp: float, *, now: "float | None" = None) -> bool: ...
    def get(self, key: str) -> "dict | None": ...
    def put(self, key: str, value: dict, ttl: float) -> None: ...


def warn_if_replicated(component: str) -> None:
    """One WARNING when AGENTIC_OS_REPLICAS>1 and a per-process in-memory store is in use."""
    import logging, os  # noqa: PLC0415,E401
    try:
        n = int(os.environ.get("AGENTIC_OS_REPLICAS", "1") or "1")
    except ValueError:
        return
    if n > 1:
        logging.getLogger("agentic_os.operator").warning(
            "AGENTIC_OS_REPLICAS=%d but %s is an in-memory, per-process store: replay protection / "
            "exactly-once is NOT enforced across replicas. Run a single replica or provide a SharedStore "
            "(see agentic_os.mission.approval.SharedStore).", n, component)


class ReplayGuard:
    """Bounded in-memory set of used nonces, each kept until its token expires.

    SEAM: this is per-process. A multi-process / multi-replica operator needs a shared store (e.g. Redis
    ``SET nonce NX EX ttl``) behind the same ``consume(nonce, exp, now=)`` interface."""

    def __init__(self, max_entries: int = 10_000):
        self.max_entries = max_entries
        warn_if_replicated("ReplayGuard (and the Operator idempotency cache)")
        self._used: dict[str, float] = {}
        self._lock = threading.Lock()

    def consume(self, nonce: str, exp: float, *, now: "float | None" = None) -> bool:
        """True the first time a nonce is seen; False on replay. Fails closed (False) when the table is
        full of unexpired nonces."""
        t = time.time() if now is None else now
        with self._lock:
            if len(self._used) >= self.max_entries // 2:
                self._used = {n: e for n, e in self._used.items() if e > t}
            if nonce in self._used:
                return False
            if len(self._used) >= self.max_entries:
                return False
            self._used[nonce] = exp
            return True


class SqliteReplayGuard:
    """Durable, cross-process replay guard: the same ``consume(nonce, exp, now=)`` contract as :class:`ReplayGuard`
    over a SQLite file, so a restart, a second worker on the same host, or a crash between consume and dispatch
    cannot let an approval nonce be used twice. ``INSERT`` on a PRIMARY KEY makes consume atomic across
    processes; expired rows are purged opportunistically. Fails closed (False) on any storage error. For
    multi-HOST deployments put the same contract on a shared store (Redis ``SET NX EX``/Postgres)."""

    def __init__(self, path: str, max_entries: int = 100_000):
        import sqlite3  # noqa: PLC0415
        self.path, self.max_entries = path, max_entries
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
        # Several processes may open a brand-new file at once: switching to WAL and creating the table take locks the
        # busy timeout does not always cover ("database is locked"), so setup retries instead of crashing the worker.
        self._retry(lambda: self._db.execute("PRAGMA journal_mode=WAL"))
        self._retry(lambda: self._db.execute(
            "CREATE TABLE IF NOT EXISTS used_nonces (nonce TEXT PRIMARY KEY, exp REAL NOT NULL)"))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _retry(fn, *, attempts: int = 60, delay: float = 0.05):
        """Run ``fn``, retrying while SQLite reports the database locked/busy (bounded; the last error is raised)."""
        import sqlite3  # noqa: PLC0415
        for i in range(attempts):
            try:
                return fn()
            except sqlite3.OperationalError as e:
                msg = str(e).lower()
                if ("locked" not in msg and "busy" not in msg) or i == attempts - 1:
                    raise
                time.sleep(min(delay * (1 + i // 5), 0.5))

    def consume(self, nonce: str, exp: float, *, now: "float | None" = None) -> bool:
        import sqlite3  # noqa: PLC0415
        t = time.time() if now is None else now
        with self._lock:
            try:
                self._retry(lambda: self._db.execute("DELETE FROM used_nonces WHERE exp <= ?", (t,)))
                (n,) = self._retry(lambda: self._db.execute("SELECT COUNT(*) FROM used_nonces").fetchone())
                if n >= self.max_entries:
                    return False
                # a lock must not be mistaken for a replay: retry it; only a PRIMARY KEY conflict means "used"
                self._retry(lambda: self._db.execute("INSERT INTO used_nonces (nonce, exp) VALUES (?, ?)",
                                                     (nonce, float(exp))))
                return True
            except sqlite3.IntegrityError:
                return False                      # already used: a replay
            except sqlite3.Error:
                return False                      # fail closed (storage error that retrying did not clear)

    def close(self) -> None:
        self._db.close()


_WARNED_NON_DURABLE = False
ENV_REPLAY_DB = "AGENTIC_OS_REPLAY_DB"
ENV_REQUIRE_DURABLE_REPLAY = "AGENTIC_OS_REQUIRE_DURABLE_REPLAY"


class ReplayProtectionNotDurable(RuntimeError):
    """Startup refusal: durable replay protection is required but no durable store is configured."""


def default_replay_guard():
    """The guard an Operator uses: durable when ``AGENTIC_OS_REPLAY_DB`` names a file, else per-process.

    PRODUCTION: set ``AGENTIC_OS_REQUIRE_DURABLE_REPLAY=1``. The Operator then REFUSES TO START without a durable
    store, instead of silently falling back to a per-process set that a restart (or a second worker) forgets.
    Without that flag the per-process default is kept for development and demos, and a warning is logged."""
    path = os.environ.get(ENV_REPLAY_DB, "").strip()
    if path:
        return SqliteReplayGuard(path)
    from .profile import is_production  # noqa: PLC0415
    production = is_production()
    if production or os.environ.get(ENV_REQUIRE_DURABLE_REPLAY, "").strip().lower() in ("1", "true", "yes", "on"):
        why = "AGENTIC_OS_PROFILE=production requires durable replay protection" if production else f"{ENV_REQUIRE_DURABLE_REPLAY} is set"
        raise ReplayProtectionNotDurable(
            f"{why} but {ENV_REPLAY_DB} is not set: approval replay protection would be "
            "per-process. Set it to a private file on durable storage (or provide a shared store).")
    global _WARNED_NON_DURABLE
    if not _WARNED_NON_DURABLE:           # once per process, on its own logger (not the operator startup logger)
        _WARNED_NON_DURABLE = True
        logging.getLogger("agentic_os.replay_guard").warning(
            "approval replay protection is per-process (%s unset): a restart or a second worker forgets used "
            "approvals. Set %s for production and %s=1 to refuse to start without it.",
            ENV_REPLAY_DB, ENV_REPLAY_DB, ENV_REQUIRE_DURABLE_REPLAY)
    return ReplayGuard()


# ── what an approver is shown about an action (pure; shared with the Go/Kotlin ports by conformance vectors) ──
SUMMARY_KEYS = ("amount", "currency", "total", "quantity", "count", "channel", "subject", "to", "recipient",
                "destination", "invoice_id", "account_id", "customer_id", "order_id", "resource")


def action_summary_of(resolved: dict) -> dict:
    """The concrete facts shown to an approver, from the inputs about to run: an allowlist (``SUMMARY_KEYS``), strings
    truncated to 80 characters with e-mail local parts masked (first one or two characters kept), numbers and booleans
    as they are, null as ``"null"``, anything else as its canonical JSON text truncated to 80. Never free text, never secrets."""
    import re  # noqa: PLC0415
    out: dict = {}
    for k in SUMMARY_KEYS:
        if k not in resolved:
            continue
        v = resolved[k]
        if isinstance(v, str):
            v = re.sub(r"([^@\s]{1,2})[^@\s]*@", r"\1***@", v)[:80]
        elif v is not None and not isinstance(v, (int, float, bool)):
            # canonical JSON, not Python's repr, so every language port renders the same text
            v = json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)[:80]
        elif v is None:
            v = "null"
        out[k] = v
    return out


def approval_expired(parked_at: "float | None", now: float, ttl_s: float) -> bool:
    """A parked gate lapses when ``ttl_s`` > 0 and it has waited longer than that (``ttl_s`` 0 = no limit)."""
    return bool(ttl_s) and parked_at is not None and now - parked_at > ttl_s


# ── a person's confirmation of a contract figure (knowledge.fact_confirmation) ──────────────────────────────────────────────────
FACT_CONFIRMATION_OPERATOR = "local-owner"
FACT_CONFIRMATION_CAPABILITY = "knowledge.fact_confirmation"
#: the reasons :func:`verify_fact_confirmation` gives (``""``: the confirmation holds)
FACT_CONFIRMATION_REASONS = ("confirmation_mismatch", "confirmation_replayed", "confirmation_revoked", "confirmation_superseded",
                             "confirmation_unauthorised", "document_changed", "verifier_changed")


_REF_LETTERS = "ghijklmnopqrstuv"                               # one letter per hex digit: no digit, no hex, no number word
FACT_APPROVAL_PREFIX = "fact-approval-"


def fact_approval_ref(receipt_id: str) -> str:
    """The approval reference a confirmation carries for audit receipt ``receipt_id`` (hex): digit-free and hex-free (runtime-contracts'
    strict free-text rule for ``HumanConfirmation.approval_ref``), and one-to-one with the receipt id."""
    return FACT_APPROVAL_PREFIX + "".join(_REF_LETTERS["0123456789abcdef".index(ch)] for ch in str(receipt_id).lower())


def fact_signature_ref(approval_token: str) -> str:
    """The signature reference a confirmation carries (``HumanConfirmation.signature_ref``): the approvals layer's token for the record,
    named by its SHA-256, digit-free (one letter per hex digit). The token itself stays with the record; a consumer verifies the token."""
    digest = hashlib.sha256(str(approval_token or "").encode("utf-8")).hexdigest()
    return "fact-signature-" + "".join(_REF_LETTERS["0123456789abcdef".index(ch)] for ch in digest)


def fact_approval_receipt(approval_ref: str) -> "str | None":
    """The audit receipt id :func:`fact_approval_ref` encoded (None: not such a reference)."""
    if not isinstance(approval_ref, str) or not approval_ref.startswith(FACT_APPROVAL_PREFIX):
        return None
    body = approval_ref[len(FACT_APPROVAL_PREFIX):]
    if not body or any(ch not in _REF_LETTERS for ch in body):
        return None
    return "".join("0123456789abcdef"[_REF_LETTERS.index(ch)] for ch in body)


def local_fact_authority(person: str, tenant: str, family: str, at: str) -> bool:
    """The desktop's authority: the one person of the installation (``local-owner``, the gate session) decides for its own (``local``)
    tenant, every contract family. A hosted deployment passes its own: was ``person`` allowed to decide for ``tenant`` and ``family``
    at ``at``."""
    return person == FACT_CONFIRMATION_OPERATOR and tenant == "local"


def fact_confirmation_inputs(record: dict) -> dict:
    """What the approvals layer signs for one decision record: the binding and everything it was given for."""
    return {"binding": record.get("binding"), "fact_ref": record.get("fact_ref") or record.get("slot_ref"),
            "candidate_ref": record.get("candidate_ref"), "decision": record.get("decision"),
            "documents": sorted(record.get("documents") or []), "verifier_version": record.get("verifier_version"),
            "record": record.get("id"), "tenant": record.get("tenant"), "family": record.get("family"),
            "person": record.get("person"), "at": record.get("at"), "approval_ref": record.get("approval_ref"),
            "revokes": record.get("revokes")}


def _signed(record: dict, secret, tenant: str) -> bool:
    return verify_approval_token(secret, record.get("approval_token"), operator=FACT_CONFIRMATION_OPERATOR,
                                 capability=FACT_CONFIRMATION_CAPABILITY, inputs=fact_confirmation_inputs(record),
                                 caller_tenant=tenant, require_approver=True) is not None


def verify_fact_confirmation(confirmation, *, fact_ref: "str | None", records, tenant: str, approval_record=None, authorised=None,
                             secret: "bytes | str | None" = None, documents=None, verifier_version: "str | None" = None,
                             binding: "str | None" = None) -> str:
    """THE approvals check of a person's confirmation a figure rests on (``HumanConfirmation`` or its wire dict). ``""`` only when:

    1. the approvals layer's signature (``signature_ref``) verifies over the record of exactly this binding, for ``tenant``;
    2. ``approval_ref`` names that record's approval receipt, which exists (``approval_record(ref)``), is for this binding and is not
       revoked;
    3. the person was authorised for ``tenant`` and the fact's contract family at the confirmation time (``authorised``, default
       :func:`local_fact_authority`);
    4. it is not a replay: the record is for this fact, by this person at this time, over these documents and verifier, and it is the
       newest decision about its proposal.

    ``records``: the issued decision records (a confirmation backend's log). ``fact_ref`` None (runtime-contracts' callback, which
    passes the confirmation and its ``binding`` only): the fact the record was issued for; the binding, which covers the slot, still
    ties it to that fact. Otherwise the reason (:data:`FACT_CONFIRMATION_REASONS`). Never raises."""
    try:
        c = confirmation.to_dict() if hasattr(confirmation, "to_dict") else dict(confirmation or {})
        rows = [r for r in records if isinstance(r, dict)]
        ref = c.get("approval_ref")
        if binding is not None and binding != c.get("binding"):
            return "confirmation_mismatch"
        binding = c.get("binding")
        docs = sorted(c.get("documents") if c.get("documents") is not None else (documents or []))
        verifier = c.get("verifier_version") if c.get("verifier_version") is not None else verifier_version
        if not isinstance(binding, str) or not binding:
            return "confirmation_mismatch"
        if ref:                                                     # the contract names its approval record
            hits = [r for r in rows if r.get("approval_ref") == ref and r.get("decision") in ("confirm", "reject")]
            if len(hits) != 1:
                return "confirmation_mismatch"
            hit = hits[0]
            if fact_ref is None:
                fact_ref = hit.get("fact_ref") or hit.get("slot_ref")
        elif fact_ref is None:
            return "confirmation_mismatch"
        else:                                                       # a contract without approval_ref: the record of this binding
            mine = [r for r in rows if (r.get("fact_ref") or r.get("slot_ref")) == fact_ref and r.get("decision") == "confirm"]
            hit = next((r for r in reversed(mine) if r.get("binding") == binding), None)
            if hit is None:
                signed = [r for r in mine if _signed(r, secret, tenant)]
                if signed and sorted(signed[-1].get("documents") or []) != docs:
                    return "document_changed"
                if signed and signed[-1].get("verifier_version") != verifier:
                    return "verifier_changed"
                return "confirmation_mismatch"
        sig = c.get("signature_ref")
        if sig is not None and not (isinstance(sig, str) and hmac.compare_digest(sig, fact_signature_ref(hit.get("approval_token") or ""))):
            return "confirmation_mismatch"
        if not _signed(hit, secret, tenant):
            return "confirmation_mismatch"
        if (hit.get("fact_ref") or hit.get("slot_ref")) != fact_ref or hit.get("decision") != "confirm":
            return "confirmation_replayed"
        if hit.get("binding") != binding:                           # the approval carried over onto something it was not given for
            if sorted(hit.get("documents") or []) != docs:
                return "document_changed"
            if hit.get("verifier_version") != verifier:
                return "verifier_changed"
            return "confirmation_replayed"
        if "relation" in c and c.get("relation") != hit.get("relation"):
            return "confirmation_replayed"
        for k in ("person", "at"):
            if c.get(k) is not None and c.get(k) != hit.get(k):
                return "confirmation_replayed"
        if not hit.get("approval_ref") or approval_record is None:
            return "confirmation_mismatch"
        receipt = approval_record(hit["approval_ref"])
        if not receipt or receipt.get("binding") != binding or receipt.get("principal") != hit.get("person"):
            return "confirmation_mismatch"
        if any(r.get("decision") == "revoke" and r.get("revokes") == hit["approval_ref"] and _signed(r, secret, tenant) for r in rows):
            return "confirmation_revoked"
        decided = [r for r in rows if r.get("decision") in ("confirm", "reject")
                   and (r.get("fact_ref") or r.get("slot_ref")) == fact_ref and r.get("candidate_ref") == hit.get("candidate_ref")]
        if decided and decided[-1] is not hit:
            return "confirmation_superseded"
        family = str(fact_ref).split("#", 1)[0]
        if hit.get("tenant") != tenant or hit.get("family") != family or \
                not (authorised or local_fact_authority)(str(hit.get("person")), tenant, family, str(hit.get("at"))):
            return "confirmation_unauthorised"
        if sorted(hit.get("documents") or []) != docs:
            return "document_changed"
        if hit.get("verifier_version") != verifier:
            return "verifier_changed"
        return ""
    except Exception:  # noqa: BLE001 - anything unreadable: nothing rests on it
        return "confirmation_mismatch"
