"""Decision correlation — joins a selector decision to what happened afterwards. Opt-in, default off.

Context Runtime's online selector (``BanditOptimizer(decision_log=DecisionLog(...))``) writes one decision record per
selection and puts its random ``decision_id`` in ``plan.extra["bandit"]["decision_id"]``. This module carries that id
through the existing agentic-os contracts and records what became of the decision, so the outcome can be joined to
the decision later. It adds no new contract:

* the decision and outcome records are Context Runtime's own ``cr.decision-log/1`` records, written by
  ``context_runtime.optimizer.decision_log.DecisionLog`` into its ``JsonlDecisionStore``;
* a :class:`~agentic_os.mission.decision_episode.DecisionEpisode` carries the id in its free ``metadata`` object under
  the namespaced key ``cr.decision_id`` (no schema change);
* execution receipts, mission receipts, verification results and external references (invoice, payout, idempotency
  key) are linked to the id in a per-store lookup table, the receipts themselves are not changed.

What it does not do: learn. Recording an outcome never calls ``BanditOptimizer.learn`` or ``learn_from_plan`` and
never changes a selection. Whether the records are ever used for anything is decided elsewhere.

Isolation: one store per (environment, tenant), each in its own directory with its own random salt. A
:class:`DecisionCorrelation` serves one environment; a :class:`TenantScope` reads and writes only its own store, so no
call can read, join or write another tenant's decisions or outcomes. External references are stored as salted
digests, so the same invoice number gives different digests in two tenants.

Retention: 30 days by default; up to 90 days only with a recorded authorization (who, when, why); more is refused.
Deletion by tenant removes the tenant's whole store. Deletion by decision removes its decision and outcome records,
its links, and rewrites the derived files (joined records, metrics) without it.

Provider data use: an outcome derived from provider data is recorded only when a purpose check allows it. The
default check denies every provider-derived outcome, which is then recorded as ``CENSORED`` with reason
``data_use_denied`` and no value. See ``docs/DECISION_CORRELATION.md``.
"""
from __future__ import annotations

import dataclasses
import enum
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping, Optional

from agentic_os._platform import files as _files

SCHEMA = "aos.decision-correlation/1"
#: The namespaced key a DecisionEpisode's ``metadata`` carries the Context Runtime decision id under.
METADATA_KEY = "cr.decision_id"
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 90
#: Opt-in: both must be set for :meth:`DecisionCorrelation.from_env` to return a hub.
ENV_DIR = "AGENTIC_OS_DECISION_CORRELATION_DIR"
ENV_ENVIRONMENT = "AGENTIC_OS_DECISION_CORRELATION_ENV"

_DAY_S = 86400.0
_LABEL = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REASON = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,79}$")

# Context Runtime outcome statuses (context_runtime.optimizer.decision_log); repeated here so the mapping helpers work
# without importing Context Runtime, and checked against it in the tests.
PENDING = "PENDING"
UNVERIFIED = "UNVERIFIED"
VERIFIED_SUCCESS = "VERIFIED_SUCCESS"
VERIFIED_FAILURE = "VERIFIED_FAILURE"
CENSORED = "CENSORED"
_VERIFIED = (VERIFIED_SUCCESS, VERIFIED_FAILURE)


class Purpose(str, enum.Enum):
    """What an outcome would be used for. A provider can permit one and not another."""
    OPERATIONAL_VERIFICATION = "operational_verification"
    AUDIT_RETENTION = "audit_retention"
    QUALITY_EVALUATION = "quality_evaluation"
    OFFLINE_SELECTOR_RESEARCH = "offline_selector_research"
    ADAPTIVE_POLICY_UPDATE = "adaptive_policy_update"
    MODEL_TRAINING = "model_training"


class OutcomeSource(str, enum.Enum):
    """Where an outcome came from. Only a provider fact or an independent verifier may report a VERIFIED status."""
    PROVIDER_FACT = "provider_fact"                  # a fact a provider's system of record reported
    INDEPENDENT_VERIFIER = "independent_verifier"    # a read the executor does not control
    EXECUTOR = "executor"                            # the executor's own report (success is not verification)
    AGENT = "agent"                                  # something an agent wrote


class CorrelationError(ValueError):
    """A caller's defect: an invalid label, reference, status or retention request. Nothing was written."""


class RetentionRefused(CorrelationError):
    """A retention longer than allowed, or an extension without a complete authorization."""


class UnknownDecision(LookupError):
    """The decision id is not in this tenant's store (it may belong to another tenant, have expired or been deleted)."""


# ── provider data-use purpose check ──────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PurposeRequest:
    """Asked before an outcome derived from ``provider``'s data is recorded. ``subject`` is ``provider:<name>``."""
    tenant_id: str
    environment: str
    provider: str
    purpose: Purpose
    retention_class: str = "persistent"

    @property
    def subject(self) -> str:
        return f"provider:{self.provider}"


@dataclass(frozen=True)
class PurposeDecision:
    allowed: bool
    reason: str = ""


#: Any callable that answers a :class:`PurposeRequest`. It must deny when the provider's policy is unknown.
PurposeCheck = Callable[[PurposeRequest], PurposeDecision]


def deny_provider_outcomes(request: PurposeRequest) -> PurposeDecision:
    """The default check: no provider's data-use policy is known, so every provider-derived outcome is denied."""
    return PurposeDecision(False, "data_use_unknown")


# ── retention ────────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class RetentionAuthorization:
    """Who authorized a retention longer than 30 days, when (ISO-8601), and why. Use a role or ticket reference for
    ``authorized_by``, not a personal address."""
    authorized_by: str
    authorized_at: str
    reason: str

    def problems(self) -> list[str]:
        out = []
        for name in ("authorized_by", "authorized_at", "reason"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v.strip():
                out.append(f"{name} is required")
            elif "\n" in v or "\r" in v or len(v) > 500:
                out.append(f"{name} must be one line of at most 500 characters")
        if not out:
            try:
                datetime.fromisoformat(self.authorized_at.replace("Z", "+00:00"))
            except ValueError:
                out.append("authorized_at must be an ISO-8601 time")
        return out


@dataclass(frozen=True)
class RetentionPolicy:
    days: int = DEFAULT_RETENTION_DAYS
    authorization: Optional[RetentionAuthorization] = None

    def validate(self) -> "RetentionPolicy":
        if isinstance(self.days, bool) or not isinstance(self.days, int) or self.days < 1:
            raise RetentionRefused("retention days must be a whole number of at least 1")
        if self.days > MAX_RETENTION_DAYS:
            raise RetentionRefused(f"retention of {self.days} days refused: the maximum is {MAX_RETENTION_DAYS}")
        if self.days > DEFAULT_RETENTION_DAYS:
            if self.authorization is None:
                raise RetentionRefused(f"retention of {self.days} days needs an authorization (who, when, why)")
            problems = self.authorization.problems()
            if problems:
                raise RetentionRefused("retention authorization incomplete: " + "; ".join(problems))
        return self

    @property
    def max_age_s(self) -> float:
        return self.days * _DAY_S

    def to_dict(self) -> dict:
        return {"days": self.days,
                "authorization": dataclasses.asdict(self.authorization) if self.authorization else None}

    @staticmethod
    def from_dict(d: Mapping) -> "RetentionPolicy":
        a = d.get("authorization")
        return RetentionPolicy(int(d.get("days", DEFAULT_RETENTION_DAYS)),
                               RetentionAuthorization(**a) if a else None).validate()


# ── carrying the id through the existing contracts ───────────────────────────────────────────────────────────────────

def decision_id_from_plan(plan) -> Optional[str]:
    """The decision id Context Runtime's BanditOptimizer put in ``plan.extra["bandit"]``, or None (logging off, or the
    decision record could not be written)."""
    b = (getattr(plan, "extra", None) or {}).get("bandit") or {}
    v = b.get("decision_id")
    return v if isinstance(v, str) and v else None


def with_decision_id(episode, decision_id: str):
    """A copy of a DecisionEpisode carrying ``decision_id`` under ``metadata["cr.decision_id"]``. The episode's own
    ``decision_id`` field is left as it is (it names the decision request the episode was built from)."""
    _check_ref(decision_id, "decision_id")
    return dataclasses.replace(episode, metadata={**dict(episode.metadata), METADATA_KEY: decision_id})


def decision_id_of_episode(episode) -> Optional[str]:
    v = (episode.metadata or {}).get(METADATA_KEY)
    return v if isinstance(v, str) and v else None


def _enum_value(v) -> str:
    return v.value if hasattr(v, "value") else str(v)


def status_for_oracle_verdict(verdict, *, past_cutoff: bool = False) -> tuple[str, Optional[str], bool]:
    """(status, reason, abstained) for an ``OracleVerdict``. A correct hold is a verified success with no reward; an
    unresolved outcome stays PENDING until the evaluation cutoff and is CENSORED after it."""
    v = _enum_value(verdict)
    if v == "VERIFIED_SUCCESS":
        return VERIFIED_SUCCESS, None, False
    if v == "CORRECT_HOLD":
        return VERIFIED_SUCCESS, "correct_hold", True
    if v == "VERIFIED_FAILURE":
        return VERIFIED_FAILURE, None, False
    if v == "UNRESOLVED":
        return (CENSORED, "unresolved_at_cutoff", False) if past_cutoff else (PENDING, None, False)
    if v == "UNSUPPORTED":
        return CENSORED, "unsupported", False
    raise CorrelationError(f"unknown oracle verdict {v!r}")


def status_for_verification(status) -> tuple[str, Optional[str]]:
    """(status, reason) for an agent-gateway ``VerificationStatus``. Abstention is not success."""
    v = _enum_value(status)
    table = {"verified": (VERIFIED_SUCCESS, None), "refuted": (VERIFIED_FAILURE, None),
             "abstained": (UNVERIFIED, "verification_abstained"), "unknown": (PENDING, "verification_unknown"),
             "n/a": (PENDING, "verification_not_applicable")}
    if v not in table:
        raise CorrelationError(f"unknown verification status {v!r}")
    return table[v]


def status_for_action_receipt(status: str) -> tuple[str, Optional[str]]:
    """(status, reason) for an ``ActionReceipt`` status. The executor's own report is never a verification."""
    table = {"SUCCEEDED": (UNVERIFIED, "executor_reported_success"),
             "FAILED": (UNVERIFIED, "executor_reported_failure"), "HELD": (PENDING, "held")}
    if status not in table:
        raise CorrelationError(f"unknown action receipt status {status!r}")
    return table[status]


# ── link kinds ───────────────────────────────────────────────────────────────────────────────────────────────────────

#: Internal references (ids agentic-os minted), stored as given.
INTERNAL_LINKS = frozenset({"episode", "action_receipt", "mission", "verification", "approval"})
#: External references (provider ids), stored only as a salted digest.
EXTERNAL_LINKS = frozenset({"external_id", "invoice_ref", "payout_id", "idempotency_key"})


def _check_label(value: str, what: str) -> str:
    if not isinstance(value, str) or not _LABEL.match(value):
        raise CorrelationError(f"{what} must match {_LABEL.pattern}")
    return value


def _check_ref(value: str, what: str) -> str:
    if not isinstance(value, str) or not _REF.match(value):
        raise CorrelationError(f"{what} must be a reference matching {_REF.pattern}")
    return value


def _check_reason(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _REASON.match(value):
        raise CorrelationError(f"reason must be a short code matching {_REASON.pattern}, never free text")
    return value


def _decision_log_module():
    try:
        from context_runtime.optimizer import decision_log  # noqa: PLC0415
    except ImportError as e:                                  # pragma: no cover - depends on the install
        raise RuntimeError("decision correlation needs context-runtime (Python 3.12+, `projects` extra)") from e
    return decision_log


# ── results ──────────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class RecordedOutcome:
    """What was actually written: a denied provider outcome comes back as CENSORED with no reward."""
    decision_id: str
    status: str
    reason: Optional[str]
    reward: Optional[float]
    written: bool


@dataclass(frozen=True)
class DeletionReport:
    """Counts only. ``linked_refs`` are the internal references (episode, receipt, mission ...) that were linked to the
    deleted decisions, so the caller can delete copies it keeps outside this store."""
    records_removed: int
    links_removed: int
    derived_rewritten: tuple[str, ...]
    linked_refs: tuple[tuple[str, str], ...] = ()


# ── the store of one tenant in one environment ───────────────────────────────────────────────────────────────────────

class TenantScope:
    """Reads and writes one (environment, tenant) store and nothing else. Single writer per store: run one process per
    store, or serialise writers outside."""

    def __init__(self, directory: str, tenant_id: str, environment: str, *, default_retention: RetentionPolicy,
                 purpose_check: PurposeCheck, clock: Callable[[], float]):
        self.tenant_id = tenant_id
        self.environment = environment
        self.directory = directory
        self._purpose_check = purpose_check
        self.clock = clock
        self._lock = threading.RLock()
        _files.ensure_private_dir(directory)
        _files.ensure_private_dir(os.path.join(directory, "derived"))
        self._manifest_path = os.path.join(directory, "manifest.json")
        self._manifest = self._load_or_create_manifest(default_retention)
        dl = _decision_log_module()
        self._dl = dl
        self._store = dl.JsonlDecisionStore(os.path.join(directory, "decisions.jsonl"),
                                            max_age_s=self.retention.max_age_s, clock=clock)
        self._outcomes = dl.DecisionLog(self._sink, tenant=tenant_id, salt=self._salt, clock=clock)

    # files
    @property
    def links_path(self) -> str:
        return os.path.join(self.directory, "links.jsonl")

    @property
    def joined_path(self) -> str:
        return os.path.join(self.directory, "derived", "joined.jsonl")

    @property
    def metrics_path(self) -> str:
        return os.path.join(self.directory, "derived", "metrics.json")

    # manifest
    def _load_or_create_manifest(self, default_retention: RetentionPolicy) -> dict:
        if os.path.exists(self._manifest_path):
            m = json.loads(_files.read_regular(self._manifest_path).decode("utf-8"))
            if m.get("tenant_id") != self.tenant_id or m.get("environment") != self.environment:
                raise CorrelationError("the store directory belongs to another tenant or environment")
            RetentionPolicy.from_dict(m["retention"])
            return m
        m = {"schema": SCHEMA, "tenant_id": self.tenant_id, "environment": self.environment,
             "salt": secrets.token_hex(16), "created_at": round(self.clock(), 3),
             "retention": default_retention.validate().to_dict(), "retention_history": []}
        self._write_manifest(m)
        return m

    def _write_manifest(self, m: dict) -> None:
        _files.atomic_write(self._manifest_path, json.dumps(m, sort_keys=True, indent=1).encode("utf-8"))

    @property
    def _salt(self) -> str:
        return self._manifest["salt"]

    @property
    def retention(self) -> RetentionPolicy:
        return RetentionPolicy.from_dict(self._manifest["retention"])

    def set_retention(self, policy: RetentionPolicy) -> RetentionPolicy:
        """Change this store's retention. Over 30 days needs an authorization, over 90 is refused; the previous
        policy and the new authorization are kept in the manifest's ``retention_history``. A shorter retention
        removes what is now too old at once."""
        policy.validate()
        with self._lock:
            m = dict(self._manifest)
            m["retention_history"] = list(m.get("retention_history", [])) + [
                {"at": round(self.clock(), 3), "from": m["retention"], "to": policy.to_dict()}]
            m["retention"] = policy.to_dict()
            self._write_manifest(m)
            self._manifest = m
            self._store.max_age_s = policy.max_age_s
        self.purge_expired()
        return policy

    # writing
    def decision_log(self, **kwargs):
        """A Context Runtime ``DecisionLog`` writing into this store, for ``BanditOptimizer(decision_log=...)``.
        ``kwargs`` are passed on (``shadow``, ``shadow_seed``); ``tenant``, ``salt`` and ``clock`` are this store's."""
        for k in ("tenant", "salt", "sink", "clock"):
            if k in kwargs:
                raise CorrelationError(f"{k} is set by the store")
        return self._dl.DecisionLog(self._sink, tenant=self.tenant_id, salt=self._salt, clock=self.clock, **kwargs)

    def _sink(self, record: dict) -> None:
        if record.get("schema") != self._dl.SCHEMA:
            raise CorrelationError("not a cr.decision-log record")
        if record.get("tenant") != self.tenant_id:
            raise CorrelationError("record for another tenant")
        with self._lock:
            if record.get("kind") == "outcome" and not self._has_decision(record.get("decision_id")):
                raise UnknownDecision("outcome for a decision that is not in this store")
            self._store(record)
        if self.retention.max_age_s:
            self.purge_expired()

    def _has_decision(self, decision_id) -> bool:
        return any(r.get("kind") == "decision" and r.get("decision_id") == decision_id for r in self._store.records())

    def has_decision(self, decision_id: str) -> bool:
        with self._lock:
            return self._has_decision(decision_id)

    def record_outcome(self, decision_id: str, status: str, *, source: OutcomeSource, provider: Optional[str] = None,
                       purpose: Purpose = Purpose.OFFLINE_SELECTOR_RESEARCH, reward: Optional[float] = None,
                       reason: Optional[str] = None, abstained: bool = False) -> RecordedOutcome:
        """Record what became of ``decision_id``. Never feeds learning.

        ``provider`` names the provider whose data the outcome was derived from (required for a provider fact). Such an
        outcome is recorded only if the purpose check allows ``purpose``; otherwise it is recorded as CENSORED with
        reason ``data_use_denied`` and no reward. A VERIFIED status needs a provider fact or an independent verifier.
        Raises UnknownDecision when the decision is not in this store (nothing is written)."""
        source = OutcomeSource(source)
        purpose = Purpose(purpose)
        reason = _check_reason(reason)
        if status not in self._dl.OUTCOME_STATUSES:
            raise CorrelationError(f"unknown outcome status {status!r}")
        if source is OutcomeSource.PROVIDER_FACT and not provider:
            raise CorrelationError("a provider fact needs the provider's name")
        if provider is not None:
            _check_label(provider, "provider")
        if status in _VERIFIED and source not in (OutcomeSource.PROVIDER_FACT, OutcomeSource.INDEPENDENT_VERIFIER):
            raise CorrelationError(f"{status} needs a provider fact or an independent verifier, not {source.value}")
        if provider is not None:
            decision = self._ask(PurposeRequest(self.tenant_id, self.environment, provider, purpose))
            if not decision.allowed:
                why = decision.reason if decision.reason and _REASON.match(decision.reason) else ""
                status, reward = CENSORED, None
                reason = f"data_use_denied:{why}" if why else "data_use_denied"
        with self._lock:
            if not self._has_decision(decision_id):
                raise UnknownDecision("the decision is not in this store")
            written = self._outcomes.outcome(decision_id, status, reward=reward, reason=reason, abstained=abstained)
        return RecordedOutcome(decision_id, status, reason, None if reward is None else float(reward), written)

    def _ask(self, request: PurposeRequest) -> PurposeDecision:
        try:
            d = self._purpose_check(request)
        except Exception:                                    # noqa: BLE001 - a failing check denies
            return PurposeDecision(False, "data_use_check_failed")
        if not isinstance(d, PurposeDecision):
            return PurposeDecision(False, "data_use_check_invalid")
        return d

    def link(self, decision_id: str, kind: str, ref: str) -> dict:
        """Link a reference to a decision in this store: an internal id (episode, receipt, mission, verification,
        approval) as given, an external id (invoice, payout, idempotency key) as a salted digest."""
        _check_ref(ref, "ref")
        if kind in INTERNAL_LINKS:
            entry = {"ref": ref}
        elif kind in EXTERNAL_LINKS:
            entry = {"ref_digest": self._ref_digest(kind, ref)}
        else:
            raise CorrelationError(f"unknown link kind {kind!r}")
        rec = {"schema": SCHEMA, "kind": "link", "decision_id": decision_id, "link_kind": kind,
               "at": round(self.clock(), 3), **entry}
        with self._lock:
            if not self._has_decision(decision_id):
                raise UnknownDecision("the decision is not in this store")
            _files.append_line(self.links_path, json.dumps(rec, sort_keys=True, separators=(",", ":")))
        return rec

    def link_episode(self, episode) -> dict:
        """Link a DecisionEpisode that carries ``metadata["cr.decision_id"]`` (see :func:`with_decision_id`)."""
        decision_id = decision_id_of_episode(episode)
        if not decision_id:
            raise CorrelationError(f"the episode carries no {METADATA_KEY}")
        return self.link(decision_id, "episode", episode.episode_id)

    def _ref_digest(self, kind: str, ref: str) -> str:
        return "sha256:" + hashlib.sha256(f"{self._salt}\x00{kind}\x00{ref}".encode()).hexdigest()

    # reading
    def records(self) -> list[dict]:
        with self._lock:
            return self._store.records()

    def _links(self) -> list[dict]:
        try:
            raw = _files.read_regular(self.links_path).decode("utf-8")
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def links(self, decision_id: str) -> list[dict]:
        with self._lock:
            return [r for r in self._links() if r.get("decision_id") == decision_id]

    def lookup(self, kind: str, ref: str) -> list[str]:
        """Decision ids in THIS store linked to ``ref``. Another tenant's links are never consulted."""
        _check_ref(ref, "ref")
        if kind in INTERNAL_LINKS:
            match = ("ref", ref)
        elif kind in EXTERNAL_LINKS:
            match = ("ref_digest", self._ref_digest(kind, ref))
        else:
            raise CorrelationError(f"unknown link kind {kind!r}")
        with self._lock:
            return sorted({r["decision_id"] for r in self._links()
                           if r.get("link_kind") == kind and r.get(match[0]) == match[1]})

    def joined(self) -> list[dict]:
        """Each decision in this store with its latest outcome and its links. Digests and references only."""
        with self._lock:
            return self._joined(self._store.records(), self._links())

    @staticmethod
    def _joined(records: list[dict], links: list[dict]) -> list[dict]:
        by_link: dict[str, list[dict]] = {}
        for lk in links:
            by_link.setdefault(lk["decision_id"], []).append(
                {k: lk[k] for k in ("link_kind", "ref", "ref_digest") if k in lk})
        latest: dict[str, dict] = {}
        for r in records:
            if r.get("kind") == "outcome":
                latest[r["decision_id"]] = r
        out = []
        for r in records:
            if r.get("kind") != "decision":
                continue
            o = latest.get(r["decision_id"], {})
            out.append({"decision_id": r["decision_id"], "at": r.get("at"), "context_digest": r.get("context_digest"),
                        "arm": r.get("arm"), "mode": r.get("mode"), "p": r.get("p"), "p_basis": r.get("p_basis"),
                        "m": r.get("m"), "policy_version": r.get("policy_version"), "frozen": r.get("frozen"),
                        "status": o.get("status", PENDING), "reward": o.get("reward"),
                        "abstained": o.get("abstained", False), "reason": o.get("reason"),
                        "links": by_link.get(r["decision_id"], [])})
        return out

    def materialize(self) -> tuple[str, str]:
        """Write the derived files: ``derived/joined.jsonl`` (one joined record per decision) and
        ``derived/metrics.json`` (counts per status and per arm, no ids). Deletion and retention rewrite them."""
        with self._lock:
            return self._materialize()

    def _materialize(self) -> tuple[str, str]:
        joined = self._joined(self._store.records(), self._links())
        by_status: dict[str, int] = {}
        by_arm: dict[str, dict[str, int]] = {}
        for j in joined:
            by_status[j["status"]] = by_status.get(j["status"], 0) + 1
            arm = by_arm.setdefault(str(j["arm"]), {})
            arm[j["status"]] = arm.get(j["status"], 0) + 1
        metrics = {"schema": SCHEMA, "decisions": len(joined), "by_status": by_status, "by_arm": by_arm}
        _files.atomic_write(self.joined_path, "".join(
            json.dumps(j, sort_keys=True, separators=(",", ":")) + "\n" for j in joined).encode("utf-8"))
        _files.atomic_write(self.metrics_path, json.dumps(metrics, sort_keys=True).encode("utf-8"))
        return self.joined_path, self.metrics_path

    # retention and deletion
    def purge_expired(self) -> DeletionReport:
        """Remove what is older than the retention, with everything derived from it."""
        with self._lock:
            removed = self._store.purge_expired()
            cutoff = self.clock() - self.retention.max_age_s
            return self._cascade(removed, lambda lk: lk.get("at", 0) < cutoff)

    def delete_decision(self, decision_id: str) -> DeletionReport:
        """Remove one decision: its decision and outcome records, its links, and its rows in the derived files."""
        with self._lock:
            removed = self._store.delete_by_decision_id(decision_id)
            return self._cascade(removed, lambda lk: lk.get("decision_id") == decision_id)

    def _cascade(self, removed: int, drop_link) -> DeletionReport:
        alive = {r["decision_id"] for r in self._store.records() if r.get("kind") == "decision"}
        gone_links: list[dict] = []

        def transform(old: bytes):
            kept, changed = [], False
            for line in old.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                lk = json.loads(line)
                if drop_link(lk) or lk.get("decision_id") not in alive:
                    gone_links.append(lk)
                    changed = True
                else:
                    kept.append(line + "\n")
            return "".join(kept).encode("utf-8") if changed else None

        _files.locked_rewrite(self.links_path, transform)
        rewritten: tuple[str, ...] = ()
        if (removed or gone_links) and (os.path.exists(self.joined_path) or os.path.exists(self.metrics_path)):
            rewritten = tuple(os.path.relpath(p, self.directory) for p in self._materialize())
        refs = tuple(sorted({(lk["link_kind"], lk["ref"]) for lk in gone_links if "ref" in lk}))
        return DeletionReport(removed, len(gone_links), rewritten, refs)


# ── one environment ──────────────────────────────────────────────────────────────────────────────────────────────────

class DecisionCorrelation:
    """The decision-correlation stores of ONE environment, one per tenant. Constructing it is the opt-in: nothing in
    agentic-os creates one unless a deployment asks for it (see :meth:`from_env`)."""

    def __init__(self, root: str, environment: str, *, retention: RetentionPolicy = RetentionPolicy(),
                 purpose_check: PurposeCheck = deny_provider_outcomes, clock: Callable[[], float] = time.time):
        self.environment = _check_label(environment, "environment")
        self.root = os.path.abspath(os.fspath(root))
        self.retention = retention.validate()
        self.purpose_check = purpose_check
        self.clock = clock
        self._scopes: dict[str, TenantScope] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, **kwargs) -> Optional["DecisionCorrelation"]:
        """A hub when both ``AGENTIC_OS_DECISION_CORRELATION_DIR`` and ``..._ENV`` are set; None otherwise (off)."""
        env = os.environ if env is None else env
        root, environment = env.get(ENV_DIR, "").strip(), env.get(ENV_ENVIRONMENT, "").strip()
        if not root or not environment:
            return None
        return cls(root, environment, **kwargs)

    def _dir(self, tenant_id: str) -> str:
        _check_label(tenant_id, "tenant_id")
        d = os.path.join(self.root, self.environment, tenant_id)
        base = os.path.join(self.root, self.environment)
        if os.path.islink(d) or os.path.islink(base) or os.path.commonpath([os.path.realpath(base),
                                                                            os.path.realpath(d)]) != os.path.realpath(base):
            raise CorrelationError("store directory escapes the environment root")
        return d

    def scope(self, tenant_id: str) -> TenantScope:
        with self._lock:
            s = self._scopes.get(tenant_id)
            if s is None:
                s = TenantScope(self._dir(tenant_id), tenant_id, self.environment, default_retention=self.retention,
                                purpose_check=self.purpose_check, clock=self.clock)
                self._scopes[tenant_id] = s
            return s

    def delete_tenant(self, tenant_id: str) -> DeletionReport:
        """Remove the tenant's whole store in this environment: records, links, derived files, manifest, salt."""
        d = self._dir(tenant_id)
        with self._lock:
            s = self._scopes.pop(tenant_id, None)
            with (s._lock if s is not None else threading.RLock()):
                if not os.path.isdir(d):
                    return DeletionReport(0, 0, ())
                records, links = (_count_lines(os.path.join(d, n)) for n in ("decisions.jsonl", "links.jsonl"))
                shutil.rmtree(d)
                _files.fsync_dir(os.path.dirname(d))
        return DeletionReport(records, links, ())


def _count_lines(path: str) -> int:
    try:
        return sum(1 for line in _files.read_regular(path).splitlines() if line.strip())
    except FileNotFoundError:
        return 0


__all__ = [
    "CENSORED", "DEFAULT_RETENTION_DAYS", "ENV_DIR", "ENV_ENVIRONMENT", "EXTERNAL_LINKS", "INTERNAL_LINKS",
    "MAX_RETENTION_DAYS", "METADATA_KEY", "PENDING", "SCHEMA", "UNVERIFIED", "VERIFIED_FAILURE", "VERIFIED_SUCCESS",
    "CorrelationError", "DecisionCorrelation", "DeletionReport", "OutcomeSource", "Purpose", "PurposeCheck",
    "PurposeDecision", "PurposeRequest", "RecordedOutcome", "RetentionAuthorization", "RetentionPolicy",
    "RetentionRefused", "TenantScope", "UnknownDecision", "decision_id_from_plan", "decision_id_of_episode",
    "deny_provider_outcomes", "status_for_action_receipt", "status_for_oracle_verdict",
    "status_for_verification", "with_decision_id",
]
