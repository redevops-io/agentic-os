"""Independent read-back of a write.

A tool's own answer is a claim. After a write, the effect is observed through something the write's answer does not control: a declared
read tool (``verify.tool``), a tool of another server, or a native verifier the embedder registered (a connector, an
``IntegrationProvider.verify_action``). What must be true is taken from the APPROVED arguments, never from what the write returned.

The classification and the durable records reuse the Integration Plane's Obligation engine (``agentic_os.integration.obligations``):
the write already happened, so the engine's ``action`` is a no-op, its destination provider is a read-back adapter, and its verdicts
(satisfied, conflict, unsatisfied) and receipt/exception objects are the ones the rest of the platform already understands. "Not
observed" is never "did not happen" unless the operator declared the read strongly consistent (``authoritative_absence``).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from agentic_os.integration.contracts import Obligation, ObligationStatus, Observation, RetryPolicy
from agentic_os.integration.obligations import ObligationEngine
from agentic_os.integration.provider import ActionResult

from .config import ReadBackSpec
from .journal import digest

CONFIRMED, CONFLICT, ABSENT, UNREADABLE = "confirmed", "conflict", "absent", "unreadable"
_REF = re.compile(r"^\$(args|result)\.([A-Za-z0-9_.\[\]-]+)$")
_MISSING = object()


def lookup(value: Any, path: str) -> Any:
    """``a.b[0].c`` in nested mappings and lists; ``_MISSING`` when any step is absent."""
    cur = value
    for part in re.findall(r"[^.\[\]]+|\[\d+\]", path):
        if part.startswith("["):
            idx = int(part[1:-1])
            if not isinstance(cur, list) or idx >= len(cur):
                return _MISSING
            cur = cur[idx]
        elif isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return _MISSING
    return cur


def resolve(template: Any, *, args: Mapping[str, Any], result: Optional[Mapping[str, Any]], call_id: str) -> Any:
    """A literal, or ``$args.x`` / ``$result.x`` / ``$call_id``. ``_MISSING`` when it names something that is not (yet) known."""
    if isinstance(template, str):
        if template == "$call_id":
            return call_id
        m = _REF.match(template)
        if m:
            source = args if m.group(1) == "args" else result
            return _MISSING if source is None else lookup(source, m.group(2))
        return template
    if isinstance(template, Mapping):
        out = {k: resolve(v, args=args, result=result, call_id=call_id) for k, v in template.items()}
        return _MISSING if any(v is _MISSING for v in out.values()) else out
    if isinstance(template, (list, tuple)):
        out = [resolve(v, args=args, result=result, call_id=call_id) for v in template]
        return _MISSING if any(v is _MISSING for v in out) else out
    return template


def make_plan(spec: ReadBackSpec, args: Mapping[str, Any], call_id: str) -> dict:
    """Resolved from the approved arguments BEFORE the call is sent, and persisted with it: after a crash the lookup can still be made."""
    expected = {path: resolve(want, args=args, result=None, call_id=call_id) for path, want in spec.expect.items()}
    lookup_args = resolve(spec.arguments, args=args, result=None, call_id=call_id)
    return {"tool": spec.tool, "native": spec.native, "server": spec.server, "authoritative_absence": spec.authoritative_absence,
            "attempts": spec.attempts, "delay_s": spec.delay_s,
            # a path whose expected value depends on the write's answer cannot be checked by a recovery that has no answer
            "expected": {k: v for k, v in expected.items() if v is not _MISSING},
            "expected_needs_result": sorted(k for k, v in expected.items() if v is _MISSING),
            "lookup_args": None if lookup_args is _MISSING else lookup_args,
            "lookup_needs_result": lookup_args is _MISSING,
            "templates": {"expect": dict(spec.expect), "arguments": dict(spec.arguments)}}


def complete_plan(plan: Mapping[str, Any], args: Mapping[str, Any], result: Optional[Mapping[str, Any]], call_id: str) -> dict:
    """The plan with the references to the write's answer filled in (used only to LOCATE the object; the comparison stays the approved values)."""
    out = dict(plan)
    if plan.get("lookup_needs_result"):
        la = resolve(plan["templates"]["arguments"], args=args, result=result, call_id=call_id)
        out["lookup_args"], out["lookup_needs_result"] = (None, True) if la is _MISSING else (la, False)
    return out


# ── what the journal keeps of the approved values ────────────────────────────────────────
#: argument names that look like credentials or card/bank data are refused as read-back LOOKUP arguments (those are stored to find the object)
SECRETISH = re.compile(r"(secret|token|password|passwd|authorization|api[_-]?key|private[_-]?key|credential|card|iban|account[_-]?number|ssn|cvv)", re.I)


def fingerprint(value: Any, key: Optional[bytes], call_id: str) -> str:
    """A keyed digest of an expected or observed value (numbers normalised so 1250 and 1250.0 agree). With a deployment-held ``key`` it is an HMAC:
    the journal then holds no readable approved value and cannot be used to guess a small-domain one. Without a key it is a salted SHA-256, which
    binds the value but does NOT hide a guessable one (an amount, a short id): set a key where the journal is less trusted than the server."""
    def norm(v: Any) -> Any:
        if isinstance(v, float) and v.is_integer():
            return int(v)
        if isinstance(v, Mapping):
            return {str(k): norm(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [norm(x) for x in v]
        return v
    msg = json.dumps(norm(value), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    if key:
        return "hmac-sha256:" + hmac.new(key, call_id.encode("utf-8") + b"\x00" + msg, hashlib.sha256).hexdigest()
    return "sha256:" + hashlib.sha256(call_id.encode("utf-8") + b"\x00" + msg).hexdigest()


def redact_plan(plan: Mapping[str, Any], key: Optional[bytes], call_id: str) -> dict:
    """The plan as it is persisted: the approved values to compare against become fingerprints (``expected_h``), the clear ones are dropped (``templates`` hold
    config text such as ``$args.amount``, never values). What remains in clear is the LOOKUP arguments, which recovery
    needs to find the object; config refuses secret-looking names there."""
    out = dict(plan)
    out["expected_h"] = {path: fingerprint(v, key, call_id) for path, v in (plan.get("expected") or {}).items()}
    out["expected"] = {}
    out["redacted"] = True
    out["salt"] = call_id
    return out


def structured(result: Mapping[str, Any]) -> Any:
    """The data of an MCP tool result: ``structuredContent``, else a JSON text block, else the text."""
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    texts = [b.get("text", "") for b in (result.get("content") or []) if isinstance(b, Mapping) and b.get("type") == "text"]
    joined = "\n".join(texts)
    try:
        return json.loads(joined)
    except (ValueError, TypeError):
        return {"text": joined}


@dataclass
class ReadBackResult:
    status: str                        # confirmed | conflict | absent | unreadable
    attempts: int = 0
    observed_sha256: str = ""
    authoritative: bool = False        # an ``absent`` that the operator declared conclusive
    detail: str = ""
    integration_receipt: Any = None
    integration_exception: Any = None
    independence: str = ""

    @property
    def confirmed(self) -> bool:
        return self.status == CONFIRMED


class _Destination:
    """The slice of ``IntegrationProvider`` the obligation engine reads: ``verify_action``. One instance per read-back."""
    provider = "governed-mcp-readback"

    def __init__(self, observe: Callable[[], Optional[Mapping[str, Any]]], paths: tuple, delay_s: float,
                 shape: Callable[[Any], Any] = lambda v: v) -> None:
        self._observe, self._paths, self._delay, self._shape = observe, paths, delay_s, shape
        self.failed = False
        self.reads = 0
        self.last: Any = None

    def verify_action(self, object_type: str, external_id: str) -> Optional[Observation]:
        if self.reads and self._delay:
            time.sleep(self._delay)
        self.reads += 1
        try:
            data = self._observe()
        except Exception:  # noqa: BLE001 - a read that failed is "no answer", which is not "absent"
            self.failed = True
            return None
        self.failed = False
        if data is None:
            return None
        self.last = data
        fields = {}
        for path in self._paths:
            got = lookup(data, path)
            if got is not _MISSING:
                fields[path] = self._shape(got)
        return Observation(resource_id="mcp", object_type=object_type, external_id=external_id, normalized_fields=fields)


def run_read_back(plan: Mapping[str, Any], observe: Callable[[], Optional[Mapping[str, Any]]], *, call_id: str, capability: str,
                  independence: str, key: Optional[bytes] = None) -> ReadBackResult:
    """Observe until the expected state is seen, up to ``plan['attempts']`` times (reads only: the write is never repeated). A redacted plan
    (what the journal holds) is compared by fingerprint: the observed value is fingerprinted the same way, so no approved value is needed in clear."""
    redacted = bool(plan.get("redacted"))
    expected = dict(plan.get("expected_h") or {}) if redacted else dict(plan.get("expected") or {})
    if not expected or plan.get("expected_needs_result") or plan.get("lookup_needs_result"):
        return ReadBackResult(UNREADABLE, 0, detail="the lookup depends on the write's answer, which is not available", independence=independence)
    dest = _Destination(observe, tuple(expected), float(plan.get("delay_s") or 0.0),
                        (lambda v: fingerprint(v, key, str(plan.get("salt") or call_id))) if redacted else (lambda v: v))
    ob = Obligation(trigger=capability, expected_state={"mcp_effect": expected}, destination_resource="mcp", entity_refs=(call_id,),
                    retry_policy=RetryPolicy(max_attempts=int(plan.get("attempts") or 1)))
    res = ObligationEngine().discharge(ob, dest, action=lambda: ActionResult(ok=True), targets={"mcp_effect": call_id})
    observed = digest({"observed": dict(dest.last)}) if isinstance(dest.last, Mapping) else ""
    if res.satisfied:
        return ReadBackResult(CONFIRMED, res.obligation.attempts, observed, False, "the expected state was observed", res.receipt, None, independence)
    if dest.failed:
        return ReadBackResult(UNREADABLE, res.obligation.attempts, observed, False, "the read-back could not be performed", None, res.exception, independence)
    if res.obligation.status is ObligationStatus.AMBIGUOUS:
        return ReadBackResult(CONFLICT, res.obligation.attempts, observed, False, "the effect is there with different values", None, res.exception, independence)
    return ReadBackResult(ABSENT, res.obligation.attempts, observed, bool(plan.get("authoritative_absence")),
                          "nothing matching was observed", None, res.exception, independence)
