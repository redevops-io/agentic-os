"""Durable duplicate prevention by business key: the same business action is sent once, whoever asks.

The gateway's idempotency key stops ONE caller repeating ONE call. It does not stop a second caller (another agent, the same customer through
another channel, another mission) submitting the same business action under its own key. A capability that declares ``business_key`` (the
argument names that identify the action, e.g. a claim's ``order_id``, ``claim_type`` and ``line_ids``) is therefore also reserved under
the TENANT, in the kernel's authority ledger, with the kernel's durable action identity::

    action_id("business:<tenant>", capability, business_digest(capability, arguments, names))

No second identity scheme: it is the same function, ledger and lease lifecycle as every keyed gateway call and the connector write door,
so it survives restarts and is shared by every process on the ledger file.

The digest compares VALUES, not spellings: text is NFKC-normalised and case-folded, an integer counts as its decimal text, and every value is
a set (a scalar is the set of that one value), so ``ORD-1001`` and ``ord-1001``, ``1001`` and ``"1001"``, ``"l1"`` and ``["l1"]`` are one
action. Refused ``business_key_invalid``: text that is not valid Unicode (a lone surrogate), an integer too long to write out, two spaces
in a row. A value is an IDENTIFIER: after normalisation every character must be a letter (L*), a digit or other number (N*), one of
``- _ . / : # @ + & '`` or a single inner space (an allow-list, so a character nobody thought of is refused, not let through). Refused
``business_key_invisible_character``: a character that shows nothing or changes the one before it (control and format characters Cc and
Cf, combining marks Mn and Me, variation selectors, separators other than the space, the Hangul fillers U+115F, U+1160, U+3164, U+FFA0
and the braille blank U+2800), which would make one id look like another while hashing differently. Refused
``business_key_character_not_allowed``: any other character outside the allow-list (symbols, private-use and unassigned code points).
Scripts that need combining marks after NFKC (some Indic and Thai spellings) are refused too: the safe direction, the caller is told.
Case folding can also make two different ids one action (``straße`` and ``STRASSE``, final and medial sigma): that is the safe
direction, a false duplicate a person resolves, never a second send.

Lifecycle of a business lease:

* reserved when the call passes authority, schema, budget and approval, and dispatched with it (single use);
* nothing sent (refused before dispatch, a seam fault before the handler) -> returned;
* the handler answered that nothing was applied (``HandlerResult(ok=False, not_applied=True)``, e.g. the claim window is closed) ->
  returned, so the corrected action may be submitted again;
* the handler ran and answered (ok, or parked for approval) -> it stays DISPATCHED and is marked ANSWERED: the business action is open,
  and an exact replay of it from any caller is refused ``duplicate_action`` (a public code, no details);
* DISPATCHED without the answered mark (the handler is still running, or its process died inside it) and UNKNOWN (the handler raised or
  failed otherwise after it was sent): the effect may exist. Refused the same way. Only :meth:`BusinessKeys.reconcile_unknown` moves it
  on: a tenant PERSON names evidence (a provider reference, a read-back) and the deployment's evidence verifier says whether the action
  was applied. Not applied -> returned. Applied -> open, as if the handler had answered;
* while the handler may still be running nothing is reconciled (``handler_may_be_running``): an unanswered DISPATCHED action is
  reconciled only once ``handler_deadline_s`` has passed since its recorded ``dispatched_at``. A deployment sets the deadline at or
  above the longest a handler can run (its provider timeout and retries). An UNKNOWN action's handler has returned, so it may be
  reconciled at once. Evidence that "nothing arrived" while the call may still be on its way proves nothing;
* every write from the handler's side (answered, unknown, returned) and the verdict are compare-and-sets on "no verdict and no answer
  yet": the first one wins and fences the others off. A handler answer that arrives after a verdict never applies (a late "not
  applied" never overrides "applied", a late "ok" never reopens a released action);
* the verdict is written once, and a ``not_applied`` verdict returns the lease IN THE SAME ledger transaction: a crash cannot leave a
  verdict without its release. (A row a previous kernel left half-done, ``not_applied`` recorded but not returned, is completed by the
  next :meth:`BusinessKeys.reconcile_unknown`.) A concurrent second reconciliation is refused ``reconcile_conflict``, and "applied" is
  never downgraded;
* an evidence reference is bound to the one lease it was first shown to be about, by its canonical form (surrounding space dropped,
  NFKC, case folded, invisible characters and spaces dropped; the raw text is kept in the record), so ``R1``, ``r1 ``, ``Ｒ１`` and
  ``R1`` with a zero-width space are one reference. It is bound only after the verifier answered ``applied`` or ``not_applied`` for
  that lease: a person who names another action's evidence gets ``evidence_inconclusive`` from a conforming verifier and binds
  nothing, so evidence cannot be burnt for another action. Naming a bound reference for another lease is refused ``evidence_reused``;
* :meth:`BusinessKeys.resolve` ends an OPEN action (answered, or shown applied by evidence): a terminal non-paid outcome (``denied``,
  ``withdrawn``, ``needs_more_evidence``) returns it, so the same business action may be submitted again; ``paid`` settles it for good.
  Only a tenant PERSON's verified decision or the owning workflow's verified decision seal may resolve it; never an agent, never the
  customer's agent. A seal is verified over the lease id too (:meth:`BusinessKeys.open_lease`), so a seal for one submission never ends a
  later one. An action whose effect may exist is never resolved: ``outcome_unknown``.

Division of duties (retail claims): the kernel refuses an EXACT replay of a business key. Partial overlap between different keys (lines
{1,2}, then {2,3}) is the workflow's per-line ledger's to catch; the kernel does not know what a line is.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import unicodedata
from typing import Any, Callable, Mapping, Optional, Tuple

from .principals import is_agent_principal

_log = logging.getLogger("agentic_os.agent_gateway.business_keys")

DUPLICATE = "duplicate_action"
#: terminal outcomes that return the business lease (the action may be submitted again), and the one that settles it
RELEASING = frozenset({"denied", "withdrawn", "needs_more_evidence"})
SETTLING = frozenset({"paid"})
#: what an evidence verifier answers about an UNKNOWN action; anything else is inconclusive and changes nothing
APPLIED, NOT_APPLIED = "applied", "not_applied"
#: lease-record fields: the handler's answer arrived; the evidence verdict on an action whose effect may exist (each written once)
ANSWERED, VERDICT = "answered", "evidence_verdict"
#: a business lease reserved and never dispatched (its process stopped in between) is reclaimable after this long
UNSENT_S = 60.0
#: an unanswered dispatched action is not reconciled before this long after its dispatch (seconds): a handler may still be running.
#: The deployment sets it at or above the longest any business-keyed handler can run; it is never below MIN_HANDLER_DEADLINE_S
HANDLER_DEADLINE_S = 3600.0
MIN_HANDLER_DEADLINE_S = 60.0
#: lease-record field: when the gateway dispatched the action (the clock of BusinessKeys), written in the dispatch transaction
DISPATCHED_AT = "dispatched_at"


class BusinessKeyError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def _text(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise BusinessKeyError("business_key_invalid", "text that is not valid Unicode") from None
    if not value or value != value.strip():
        raise BusinessKeyError("business_key_invalid", "an empty or padded value")
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", value).casefold())
    # combining marks and spaces are judged after NFKC (an accent typed as a separate mark composes, so ``café`` either way is one id; a
    # no-break space is the space); the rest on the raw text as well, so nothing NFKC might fold away is let through
    if (any(_invisible(c) and not unicodedata.combining(c) and unicodedata.category(c) != "Zs" for c in value)
            or any(_invisible(c) for c in folded)):
        raise BusinessKeyError("business_key_invisible_character", "a character that shows nothing or changes the one before it")
    if not all(_allowed(c) for c in folded):
        raise BusinessKeyError("business_key_character_not_allowed", "an identifier is letters, digits and - _ . / : # @ + & '")
    if "  " in folded or folded != folded.strip():
        raise BusinessKeyError("business_key_invalid", "two spaces in a row, or padding after normalisation")
    return folded


#: Unicode categories refused in a business-key value as invisible (refused, never stripped): control and format characters (Cc, Cf),
#: combining marks (Mn, Me: variation selectors, the combining grapheme joiner, accents left uncombined by NFKC), line and paragraph
#: separators (Zl, Zp)
_INVISIBLE = frozenset({"Cc", "Cf", "Mn", "Me", "Zl", "Zp"})
#: letters that show nothing (the Hangul fillers) and the braille blank
_BLANKS = frozenset({"\u115f", "\u1160", "\u3164", "\uffa0", "\u2800"})
#: the punctuation an identifier may hold, besides letters and numbers (and a single inner ASCII space)
_PUNCT = frozenset("-_./:#@+&'")


def _invisible(c: str) -> bool:
    cat = unicodedata.category(c)
    return cat in _INVISIBLE or c in _BLANKS or (cat == "Zs" and c != " ")


def _allowed(c: str) -> bool:
    """The allow-list for an identifier character (after NFKC and case folding)."""
    return c in _PUNCT or c == " " or (unicodedata.category(c)[0] in "LN" and c not in _BLANKS)


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        raise BusinessKeyError("business_key_invalid", "a boolean")
    if isinstance(value, int):
        try:
            return str(value)
        except ValueError:
            raise BusinessKeyError("business_key_invalid", "an integer too long") from None
    if isinstance(value, str):
        return _text(value)
    raise BusinessKeyError("business_key_invalid", f"a value of type {type(value).__name__}")


def _canonical(value: Any) -> list:
    """A business-key value in canonical form: always a SET of normalised text (sorted; a scalar is the set of that one value). Duplicates
    after normalisation, an empty or nested list and any other type are refused: they cannot be compared reliably."""
    items = list(value) if isinstance(value, (list, tuple)) else [value]
    if not items:
        raise BusinessKeyError("business_key_invalid", "an empty list")
    if any(isinstance(v, (list, tuple, dict)) for v in items):
        raise BusinessKeyError("business_key_invalid", "a nested value")
    keyed = sorted(_scalar(v) for v in items)
    if len(set(keyed)) != len(keyed):
        raise BusinessKeyError("business_key_invalid", "a repeated value in a list")
    return keyed


def business_digest(capability: str, arguments: Mapping[str, Any], names: Tuple[str, ...]) -> str:
    """The digest of one business action: the capability and the named argument values, canonical. A missing name is refused."""
    if not names:
        raise BusinessKeyError("business_key_invalid", "no names")
    body = {}
    for name in names:
        if name not in arguments:
            raise BusinessKeyError("business_key_missing", name)
        body[name] = _canonical(arguments[name])
    raw = json.dumps([capability, body], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "bk-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def ledger_key(tenant: str) -> str:
    return f"business:{tenant}"


def evidence_key(evidence_ref: str) -> str:
    """The canonical form an evidence reference is bound by: surrounding space dropped, NFKC, case folded, NFKC again, and every
    invisible character (see :func:`_invisible`) and every space dropped. ``R1``, ``r1 ``, ``Ｒ１``, ``R 1`` and ``R1`` with a zero-width
    space are one reference. "" when nothing is left (no evidence named)."""
    try:
        evidence_ref.encode("utf-8")
    except UnicodeError:
        return ""
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", evidence_ref.strip()).casefold())
    return "".join(c for c in folded if not _invisible(c) and not c.isspace())


#: verifies a decision seal of the owning workflow: (seal, tenant, capability, digest, lease_id, outcome) -> True only for a valid seal over
#: exactly these, the lease id included (a seal for one submission never ends a later one)
SealVerifier = Callable[[str, str, str, str, str, str], bool]
#: verifies that a principal id is a tenant PERSON who may decide for this tenant: (principal_id, tenant) -> bool
PersonVerifier = Callable[[str, str], bool]
#: checks named evidence about an UNKNOWN action: (evidence_ref, tenant, capability, digest, lease_id) -> "applied" | "not_applied";
#: any other answer, or a failure, is inconclusive
EvidenceVerifier = Callable[[str, str, str, str, str], str]

_VERIFIERS = ("seal_verifier", "person_verifier", "evidence_verifier")


def handler_deadline_from_env(value: Optional[str]) -> float:
    """The handler deadline from ``AGENT_GATEWAY_BUSINESS_HANDLER_DEADLINE_S``: unset or empty is :data:`HANDLER_DEADLINE_S`. Anything
    else must be a finite number of seconds of at least :data:`MIN_HANDLER_DEADLINE_S`; refused at start-up (``ValueError``) otherwise."""
    text = (value or "").strip()
    if not text:
        return HANDLER_DEADLINE_S
    try:
        seconds = float(text)
    except ValueError:
        raise ValueError("AGENT_GATEWAY_BUSINESS_HANDLER_DEADLINE_S must be a number of seconds") from None
    if not MIN_HANDLER_DEADLINE_S <= seconds < float("inf"):
        raise ValueError(f"AGENT_GATEWAY_BUSINESS_HANDLER_DEADLINE_S must be finite and at least {MIN_HANDLER_DEADLINE_S:g}")
    return seconds


def person_verifier_from_roles(roles: Any) -> PersonVerifier:
    """A person verifier from a role port (``delegation_ports.PersonRolePort``): a tenant person is one the registry gives a role at that
    tenant. No registry, an agent, an unknown person: not verified."""
    def verify(principal_id: str, tenant: str) -> bool:
        return bool(roles.configured) and bool(roles.role_of(principal_id, tenant))
    return verify


class BusinessKeys:
    """``guard`` is the gateway's :class:`~agentic_os.mission.authority.AuthorityGuard` (its ledger is the durable one in production).

    The verifiers are given here or once with :meth:`configure` at deployment time; a verifier that is set is never replaced. Without one,
    nothing it would verify is accepted (an open action stays open)."""

    def __init__(self, guard: Any, *, seal_verifier: Optional[SealVerifier] = None, person_verifier: Optional[PersonVerifier] = None,
                 evidence_verifier: Optional[EvidenceVerifier] = None, clock: Callable[[], float] = time.time,
                 handler_deadline_s: float = HANDLER_DEADLINE_S) -> None:
        if guard is None:
            raise ValueError("business keys need the authority guard")
        if (isinstance(handler_deadline_s, bool) or not isinstance(handler_deadline_s, (int, float))
                or not MIN_HANDLER_DEADLINE_S <= handler_deadline_s < float("inf")):
            raise ValueError(f"handler_deadline_s must be a finite number of seconds, at least {MIN_HANDLER_DEADLINE_S:g}")
        self.guard = guard
        self.clock = clock
        self.handler_deadline_s = float(handler_deadline_s)
        self._lock = threading.Lock()
        self.seal_verifier: Optional[SealVerifier] = None
        self.person_verifier: Optional[PersonVerifier] = None
        self.evidence_verifier: Optional[EvidenceVerifier] = None
        self.configure(seal_verifier=seal_verifier, person_verifier=person_verifier, evidence_verifier=evidence_verifier)

    def configure(self, **verifiers: Any) -> "BusinessKeys":
        """Install verifiers not yet set (``seal_verifier``, ``person_verifier``, ``evidence_verifier``). Refused, nothing changed:
        replacing one that is set (``BusinessKeyError('verifier_already_set')``); an unknown name or a value that is not callable
        (``TypeError``)."""
        given = {k: v for k, v in verifiers.items() if v is not None}
        with self._lock:
            for name, fn in given.items():
                if name not in _VERIFIERS:
                    raise TypeError(f"unknown verifier {name!r}")
                if not callable(fn):
                    raise TypeError(f"{name} must be callable")
                if getattr(self, name) is not None:
                    raise BusinessKeyError("verifier_already_set", name)
            for name, fn in given.items():
                setattr(self, name, fn)
        return self

    # ── the gateway's side ──
    def claim(self, tenant: str, capability: str, digest: str, *, request_id: str, subject: str) -> Tuple[str, Optional[dict]]:
        """Reserve this business action. Returns ``(lease_id, None)``, or ``("", held)`` when an earlier submission of it is open,
        unresolved or paid."""
        from agentic_os.mission.authority import Lease, action_id   # noqa: PLC0415
        key = ledger_key(tenant)
        act = action_id(key, capability, digest)
        meta = {"kind": "business", "capability": capability, "tenant": tenant, "business_digest": digest, "request_id": request_id,
                "subject": subject}
        ledger = self.guard.ledger
        now = self.clock()
        _, lease_id, held = ledger.reserve_attempt(act, key, {}, {}, None, now, meta)
        if (held is not None and held["state"] == Lease.RESERVED.value and now - held["updated"] >= UNSENT_S
                and ledger.lease_release(held["lease_id"])):
            _, lease_id, held = ledger.reserve_attempt(act, key, {}, {}, None, now, meta)
        if held is not None:
            return "", held
        return lease_id, None

    def dispatch(self, lease_id: str) -> bool:
        """RESERVED -> DISPATCHED for exactly one caller, with ``dispatched_at`` written in the same ledger transaction (the handler deadline
        counts from it). False when it was taken meanwhile, or when the ledger cannot do it atomically: nothing is sent."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        return self.guard.transition_if(lease_id, (Lease.RESERVED.value,), (), Lease.DISPATCHED.value, **{DISPATCHED_AT: self.clock()})

    def give_back(self, lease_id: str, dispatched: bool) -> bool:
        """Nothing was sent under it, or the handler answered that nothing was applied. A dispatched lease is returned only while no
        verdict and no answer is recorded (one transaction): a late "not applied" never overrides a person's "applied"."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        if not dispatched:
            return self.guard.release(lease_id)
        return self.guard.transition_if(lease_id, (Lease.DISPATCHED.value,), (VERDICT, ANSWERED), Lease.RELEASED.value,
                                        returned_at=self.clock())

    def answered(self, lease_id: str) -> bool:
        """The handler returned an answer (ok, or parked for approval): mark the dispatched action ANSWERED, so it is open for a decision.
        Written once, while it is still dispatched and no evidence verdict was recorded; an unmarked dispatched action stays unknown."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        return self.guard.annotate_if(lease_id, (Lease.DISPATCHED.value,), (ANSWERED, VERDICT), **{ANSWERED: True, "answered_at": self.clock()})

    def unknown(self, lease_id: str) -> bool:
        """The handler failed after the send: DISPATCHED -> UNKNOWN, only while no verdict and no answer is recorded."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        return self.guard.transition_if(lease_id, (Lease.DISPATCHED.value,), (VERDICT, ANSWERED), Lease.UNKNOWN.value,
                                        unknown_at=self.clock())

    def may_still_run(self, row: Mapping[str, Any]) -> bool:
        """Whether the handler of this lease may still be running: it is DISPATCHED, unanswered, and its dispatch is less than
        ``handler_deadline_s`` ago. A row without a usable ``dispatched_at`` (written by an earlier kernel) counts from its last update."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        meta = row.get("meta") or {}
        if row.get("state") != Lease.DISPATCHED.value or meta.get(ANSWERED) is True:
            return False
        at = meta.get(DISPATCHED_AT)
        if isinstance(at, bool) or not isinstance(at, (int, float)) or at != at:
            at = row.get("updated")
        try:
            return not self.clock() - float(at) >= self.handler_deadline_s
        except (TypeError, ValueError):
            return True

    # ── the decision's side ──
    def _rows(self, tenant: str, capability: str, digest: str, states: Tuple[str, ...]) -> list:
        from agentic_os.mission.authority import action_id   # noqa: PLC0415
        key = ledger_key(tenant)
        act = action_id(key, capability, digest)
        return [r for r in self.guard.ledger.leases_matching(key, None, kind="business", capability=capability, business_digest=digest)
                if r["state"] in states and str(r["lease_id"]).startswith(act)]

    def _unknown_rows(self, tenant: str, capability: str, digest: str) -> list:
        """Actions whose effect may exist and that no evidence verdict covers yet: UNKNOWN, or DISPATCHED without the answered mark (the
        handler is still running, or its process died inside it)."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        return [r for r in self._rows(tenant, capability, digest, (Lease.DISPATCHED.value, Lease.UNKNOWN.value))
                if VERDICT not in (r.get("meta") or {})
                and (r["state"] == Lease.UNKNOWN.value or (r.get("meta") or {}).get(ANSWERED) is not True)]

    def _half_released_rows(self, tenant: str, capability: str, digest: str) -> list:
        """``not_applied`` recorded but the lease not returned: what an earlier kernel left when it died between its two steps."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        return [r for r in self._rows(tenant, capability, digest, (Lease.DISPATCHED.value, Lease.UNKNOWN.value))
                if (r.get("meta") or {}).get(VERDICT) == NOT_APPLIED]

    def open_lease(self, tenant: str, capability: str, digest: str) -> str:
        """The lease id of the OPEN action under this key (dispatched and answered, or shown applied by evidence), "" for none: what the
        owning workflow's decision seal is made over."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415

        def is_open(r: dict) -> bool:
            meta = r.get("meta") or {}
            if meta.get(VERDICT) == APPLIED:
                return True
            return r["state"] == Lease.DISPATCHED.value and meta.get(ANSWERED) is True and VERDICT not in meta
        rows = [r for r in self._rows(tenant, capability, digest, (Lease.DISPATCHED.value, Lease.UNKNOWN.value)) if is_open(r)]
        return rows[-1]["lease_id"] if rows else ""

    def _person(self, decided_by: Any, tenant: str) -> None:
        if not isinstance(decided_by, str) or not decided_by or is_agent_principal(decided_by):
            raise BusinessKeyError("decider_is_agent", "an agent never decides a business action")
        if not (self.person_verifier is not None and _safe(self.person_verifier, decided_by, tenant)):
            raise BusinessKeyError("decider_not_verified", "a tenant person's verified decision or a decision seal is required")

    def resolve(self, *, tenant: str, capability: str, digest: str, outcome: str, decided_by: str, seal: str = "") -> str:
        """End an OPEN business action with its terminal outcome. Returns the new lease state. ``decided_by`` is the principal id of the
        person who decided, or the workflow's id when ``seal`` is its verified decision seal (over the open lease's id). Refused
        (``BusinessKeyError``): an agent, an unverified person, a seal that does not verify, an outcome that is not terminal, no open
        action under this key, and an action whose effect may exist (``outcome_unknown``: unknown, or dispatched with no answer yet;
        :meth:`reconcile_unknown` first)."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        if outcome not in RELEASING | SETTLING:
            raise BusinessKeyError("outcome_not_terminal", outcome)
        if not isinstance(decided_by, str) or not decided_by or is_agent_principal(decided_by):
            raise BusinessKeyError("decider_is_agent", "an agent never decides a business action")
        if not seal:
            self._person(decided_by, tenant)
        lease_id = self.open_lease(tenant, capability, digest)
        if not lease_id:
            if self._unknown_rows(tenant, capability, digest):
                raise BusinessKeyError("outcome_unknown", "it may have been applied: a person reconciles it with evidence first")
            raise BusinessKeyError("no_open_action")
        if seal and not (self.seal_verifier is not None and _safe(self.seal_verifier, seal, tenant, capability, digest, lease_id, outcome)):
            raise BusinessKeyError("seal_invalid")
        executed = outcome in SETTLING
        if not self.guard.reconcile(lease_id, executed=executed):
            raise BusinessKeyError("no_open_action", "it changed state meanwhile")
        self.guard.annotate(lease_id, resolved=outcome, resolved_by=decided_by, resolved_with="seal" if seal else "person",
                            resolved_at=self.clock())
        _log.info("business action resolved: tenant=%s capability=%s outcome=%s", tenant, capability, outcome)
        return Lease.SETTLED.value if executed else Lease.RELEASED.value

    def _bind_evidence(self, tenant: str, evidence_ref: str, canonical: str, lease_id: str, decided_by: str) -> None:
        """Bind an evidence reference, by its canonical form, to the one lease it was shown to be about, durably and atomically (a
        reservation in the same ledger, settled at once so nothing sweeps it). Naming it again for that lease is fine; for another lease
        it is refused. The raw text and who named it are kept in the record."""
        from agentic_os.mission.authority import action_id   # noqa: PLC0415
        key = f"business-evidence:{tenant}"
        ref = "ev-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        meta = {"kind": "business_evidence", "lease_id": lease_id, "evidence_ref": evidence_ref, "named_by": decided_by}
        _, held_id, held = self.guard.ledger.reserve_attempt(action_id(key, "evidence", ref), key, {}, {}, None, self.clock(), meta)
        if held is not None:
            if (held.get("meta") or {}).get("lease_id") != lease_id:
                raise BusinessKeyError("evidence_reused", "this evidence was already named for another action")
            return
        self.guard.dispatch_once(held_id)
        self.guard.settle(held_id)

    def reconcile_unknown(self, *, tenant: str, capability: str, digest: str, evidence_ref: str, decided_by: str) -> str:
        """Move an action whose effect may exist on, by evidence: a tenant PERSON names it (``evidence_ref``: a provider reference, a
        read-back) and the deployment's evidence verifier checks it against the lease it is handed. ``not_applied`` -> the lease is returned
        (``"released"``) in the same transaction that records the verdict; ``applied`` -> the action is open, as if the handler had answered
        (``"open"``), and :meth:`resolve` ends it later. Refused (``BusinessKeyError``): an agent or an unverified person (a seal does not
        reconcile), no evidence named (``evidence_required``), no evidence verifier (``evidence_unavailable``), no unknown action under this
        key (``no_unknown_action``), a handler that may still be running (``handler_may_be_running``: dispatched less than
        ``handler_deadline_s`` ago and not answered), an inconclusive or failing verifier (``evidence_inconclusive``, nothing bound),
        evidence already bound to another action (``evidence_reused``), a verdict recorded or an answer arrived meanwhile
        (``reconcile_conflict``). A ``not_applied`` verdict an earlier kernel recorded without returning the lease is completed first."""
        from agentic_os.mission.authority import Lease   # noqa: PLC0415
        self._person(decided_by, tenant)
        for row in self._half_released_rows(tenant, capability, digest):
            if self.guard.reconcile(row["lease_id"], executed=False):
                _log.info("business action release completed: tenant=%s capability=%s", tenant, capability)
                return Lease.RELEASED.value
        canonical = evidence_key(evidence_ref) if isinstance(evidence_ref, str) else ""
        if not canonical:
            raise BusinessKeyError("evidence_required")
        if self.evidence_verifier is None:
            raise BusinessKeyError("evidence_unavailable", "no evidence verifier is installed")
        rows = self._unknown_rows(tenant, capability, digest)
        if not rows:
            raise BusinessKeyError("no_unknown_action")
        row = rows[-1]
        lease_id = row["lease_id"]
        if self.may_still_run(row):
            raise BusinessKeyError("handler_may_be_running", "dispatched less than the handler deadline ago, with no answer yet")
        try:
            verdict = self.evidence_verifier(evidence_ref, tenant, capability, digest, lease_id)
        except Exception:  # noqa: BLE001 - a verifier that fails shows nothing
            verdict = None
        verdict = verdict if type(verdict) is str and verdict in (APPLIED, NOT_APPLIED) else None
        if verdict is None:
            raise BusinessKeyError("evidence_inconclusive")
        self._bind_evidence(tenant, evidence_ref, canonical, lease_id, decided_by)
        fields = {VERDICT: verdict, "evidence_ref": evidence_ref, "evidence_key": canonical, "reconciled_by": decided_by,
                  "reconciled_at": self.clock()}
        states, absent = (Lease.DISPATCHED.value, Lease.UNKNOWN.value), (VERDICT, ANSWERED)
        if verdict == NOT_APPLIED:
            done = self.guard.transition_if(lease_id, states, absent, Lease.RELEASED.value, **fields)
        else:
            done = self.guard.annotate_if(lease_id, states, absent, **fields)
        if not done:
            raise BusinessKeyError("reconcile_conflict", "another verdict or the handler's answer was recorded meanwhile")
        _log.info("business action reconciled: tenant=%s capability=%s verdict=%s", tenant, capability, verdict)
        return Lease.RELEASED.value if verdict == NOT_APPLIED else "open"

def _safe(fn: Callable[..., bool], *args: Any) -> bool:
    try:
        return fn(*args) is True
    except Exception:  # noqa: BLE001 - a verifier that fails verifies nothing
        return False
