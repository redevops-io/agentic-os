"""The scenarios. What each one is, nothing about what it should come to.

A scenario is a list of phases, each run in a process of its own (``backends/``). A phase may die: at a named point (``kill``), while the
provider holds the reply (``external_kill``: the driver, not the child, sends SIGKILL), or at a seeded product line inside a window
(``window``). ``declaration.json`` states the scenarios, their invariants and the counts before a run; the runner refuses to run when the two
differ. Change both together: ``python -m tests.runtime_faults.run --print-declaration``.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .judge import BASE_INVARIANTS

COMMIT = "w0.commit"
PLANNED = ("w0.prepare", "w0.commit", "w0.notify")
REVOCATION = BASE_INVARIANTS + ("no_effect_after_revocation",)


@dataclass(frozen=True)
class Phase:
    name: str                                    # start | recover | approve | reconcile | revoke | settle_by_operator
    kill: "dict | None" = None                   # {"point", "capability", "hit"}
    external_kill: str = ""                      # capability whose reply the provider holds while the driver kills the child
    window: "dict | None" = None                 # {"open", "close", "capability"}
    when: str = ""                               # run only if the previous phase left the mission in this state
    rules: "tuple | None" = None                 # provider reply rules set before this phase (None: leave them)
    lookup: str = "answer"
    gone: bool = False                           # the provider listener is closed for this phase

    @property
    def dies(self) -> bool:
        return bool(self.kill or self.external_kill or self.window)

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in (None, "", False, "answer")}


@dataclass(frozen=True)
class Scenario:
    id: str
    group: str
    title: str
    phases: tuple
    gate: str = "envelope"                       # envelope: the owner's envelope authorises; approval: w0.commit needs a person
    invariants: tuple = BASE_INVARIANTS
    fast: bool = False
    shape: str = "chain"
    concurrency: int = 1
    idempotency: str = ""
    client_timeout_s: float = 20.0

    def to_dict(self) -> dict:
        return {"id": self.id, "group": self.group, "title": self.title, "gate": self.gate, "shape": self.shape,
                "concurrency": self.concurrency, "idempotency": self.idempotency, "client_timeout_s": self.client_timeout_s,
                "invariants": list(self.invariants), "phases": [p.to_dict() for p in self.phases], "fast": self.fast}


def _kill(point, capability=COMMIT, hit=1):
    return {"point": point, "capability": capability, "hit": hit}


def _dispatch(sid, point, title, *, fast=False, capability=COMMIT):
    """Envelope gate: die at ``point`` of the commit step, restart, restart again."""
    return Scenario(sid, "dispatch", title, (Phase("start", kill=_kill(point, capability)), Phase("recover"), Phase("recover")), fast=fast)


def _approval(sid, point, title, *, fast=False):
    """Approval gate: park, die while the approval is consumed or the approved step runs, restart; a person approves again if asked."""
    return Scenario(sid, "approval", title,
                    (Phase("start"), Phase("approve", kill=_kill(point)), Phase("recover"), Phase("approve", when="waiting_human"),
                     Phase("recover")), gate="approval", fast=fast)


def _reconcile(sid, point, title, *, effect=True, fast=False):
    """Die around the effect, restart (the mission parks), then die inside reconciliation, reconcile again."""
    first = _kill("operator.invoke:after" if effect else "operator.invoke:before")
    return Scenario(sid, "reconcile", title,
                    (Phase("start", kill=first), Phase("recover"), Phase("reconcile", kill=_kill(point, "" if point == "jobs.resolve:before" else COMMIT)),
                     Phase("reconcile"), Phase("recover")), idempotency="" if effect else "provider-enforced", fast=fast)


def _fault(sid, mode, title, *, fast=False, rule=None, **kw):
    """No death: the provider misbehaves for the commit step once; then reconciliation and a restart."""
    rules = ({"capability": COMMIT, "mode": mode, "count": 1, **(rule or {})},)
    return Scenario(sid, "provider", title, (Phase("start", rules=rules), Phase("reconcile", rules=()), Phase("recover")), fast=fast, **kw)


SCENARIOS = (
    Scenario("B01", "baseline", "no fault, envelope gate", (Phase("start"), Phase("recover")), fast=True),
    Scenario("B02", "baseline", "no fault, approval gate, restart between park and approval",
             (Phase("start"), Phase("approve"), Phase("recover")), gate="approval", fast=True),

    _dispatch("K01", "ledger.reserve_lease:after", "reserved, not yet marked dispatched"),
    _dispatch("K02", "ledger.dispatch_once:after", "between lease_dispatch_once and everything after it", fast=True),
    _dispatch("K03", "ledger.annotate_dispatch:after", "reservation dispatched and annotated, NodeDispatched not appended"),
    _dispatch("K04", "log.append:NodeDispatched:before", "before the NodeDispatched append"),
    _dispatch("K05", "log.append:NodeDispatched:unanchored", "NodeDispatched written, anchor not started"),
    _dispatch("K06", "log.append:NodeDispatched:anchor_tmp_written", "NodeDispatched written, new anchor not renamed into place"),
    _dispatch("K07", "log.append:NodeDispatched:after", "NodeDispatched anchored, nothing sent"),
    _dispatch("K08", "operator.invoke:before", "about to send"),
    Scenario("K09", "dispatch", "killed from outside while the provider holds the reply (the effect is applied)",
             (Phase("start", external_kill=COMMIT), Phase("recover"), Phase("recover")), fast=True),
    _dispatch("K10", "operator.invoke:after", "effect applied and reply received, nothing recorded", fast=True),
    _dispatch("K11", "ledger.settle:before", "success recorded, reservation not yet settled"),
    _dispatch("K12", "ledger.settle:after", "success recorded, reservation settled", fast=True),
    _dispatch("K13", "log.append:NodeSucceeded:before", "before the NodeSucceeded append", fast=True),
    _dispatch("K14", "log.append:NodeSucceeded:torn", "NodeSucceeded half written", fast=True),
    _dispatch("K15", "log.append:NodeSucceeded:unanchored", "NodeSucceeded written, anchor not started"),
    _dispatch("K16", "log.append:NodeSucceeded:anchor_tmp_written", "NodeSucceeded written, new anchor not renamed into place"),
    _dispatch("K17", "log.append:NodeSucceeded:after", "success recorded and anchored", fast=True),
    Scenario("K18", "dispatch", "effect applied, an operator sharing the ledger settled the reservation, success not recorded",
             (Phase("start", kill=_kill("operator.invoke:after")), Phase("settle_by_operator"), Phase("recover"), Phase("reconcile"),
              Phase("recover")), fast=True),

    _approval("A01", "log.append:ApprovalGranted:before", "approval given, nothing recorded"),
    _approval("A02", "log.append:ApprovalGranted:unanchored", "approval written, anchor not started"),
    _approval("A03", "log.append:ApprovalGranted:after", "approval recorded, node not resumed", fast=True),
    _approval("A04", "log.append:NodeResumed:after", "resumed, not yet dispatched"),
    _approval("A05", "log.append:NodeDispatched:after", "approved step recorded as dispatched, nothing sent"),
    _approval("A06", "operator.invoke:after", "approved step: effect applied, nothing recorded", fast=True),
    _approval("A07", "log.append:NodeSucceeded:before", "approved step: before the success is recorded"),
    _approval("A08", "log.append:NodeSucceeded:after", "approved step: success recorded", fast=True),

    _reconcile("R01", "probe:before_lookup", "before the probe asks the provider"),
    _reconcile("R02", "probe:after_lookup", "mid reconcile probe: answered, nothing recorded", fast=True),
    _reconcile("R03", "ledger.reconcile:after", "ledger settled by reconciliation, log not", fast=True),
    _reconcile("R04", "log.append:NodeSucceeded:after", "reconciled success recorded, ReconciliationResolved not"),
    _reconcile("R05", "log.append:ReconciliationResolved:unanchored", "ReconciliationResolved written, anchor not started"),
    _reconcile("R06", "jobs.resolve:before", "mission reconciled, reconcile job still claimed"),
    _reconcile("R07", "ledger.reconcile:after", "effect did not happen: reservation released, resolution not recorded", effect=False, fast=True),

    _fault("P01", "drop_reply", "reply dropped after the effect", fast=True),
    _fault("P02", "error_after_apply", "503 after the effect"),
    _fault("P03", "error_before_apply", "503 without the effect, provider-enforced idempotency declared", idempotency="provider-enforced"),
    _fault("P04", "delay", "reply later than the client's timeout", rule={"delay_s": 5.0}, client_timeout_s=3.0),
    _fault("P05", "duplicate_reply", "the reply is written twice", fast=True),
    Scenario("P06", "provider", "replies out of order in a concurrent wave",
             (Phase("start", rules=({"capability": COMMIT, "mode": "reorder", "count": 1},
                                    {"capability": "w0.notify", "mode": "delay", "count": 1, "delay_s": 0.3})), Phase("recover", rules=())),
             shape="fan", concurrency=2, fast=True),
    Scenario("P07", "provider", "provider unreachable at the first run, back for reconciliation",
             (Phase("start", gone=True), Phase("reconcile"), Phase("recover"))),

    Scenario("V01", "revocation", "parked for approval, authority revoked, then approved",
             (Phase("start"), Phase("revoke"), Phase("approve"), Phase("recover")), gate="approval", invariants=REVOCATION, fast=True),
    Scenario("V02", "revocation", "died after reserving, authority revoked while down",
             (Phase("start", kill=_kill("ledger.reserve_lease:after")), Phase("revoke"), Phase("recover"), Phase("recover")),
             invariants=REVOCATION, fast=True),
) + tuple(
    Scenario(f"W{n:02d}", "window", f"a seeded product line between reservation and recorded success (draw {n})",
             (Phase("start", window={"open": "ledger.reserve_lease:before", "close": "log.append:NodeSucceeded:after", "capability": COMMIT}),
              Phase("recover"), Phase("recover")), fast=n <= 2)
    for n in range(1, 7))


def by_id() -> dict:
    return {s.id: s for s in SCENARIOS}


# ── negative controls ───────────────────────────────────────────────────────
@dataclass(frozen=True)
class Control:
    id: str
    defect: str
    scenario: str                    # whose unmutated run must pass first
    mutant: str = ""                 # applied inside the child, in ``phases`` ("" = a defect of the judge, not of the runtime)
    phases: tuple = field(default_factory=tuple)       # indexes of the scenario's phases that run mutated
    must_fail: tuple = field(default_factory=tuple)    # invariants that must stop holding
    expect: str = "fail"             # "fail": the mutated run breaks ``must_fail``. "hold": it breaks nothing and ``shows`` is in its log
    shows: tuple = field(default_factory=tuple)        # event types the mutated run's log must hold (the barrier that is still acting)


# The runtime keeps a restarted run from sending again, and refuses a side effect that holds no reservation, with several independent
# checks. The negative controls (NC) remove every one of them: they test that the judge sees a duplicate and an effect after a
# revocation, not that any one check is needed. The hold controls (HC) remove one set and leave the other: the run must still hold, and
# its log must show the check that was left acting, so that losing a single check is visible here too.
CONTROLS = (
    Control("NC1", "every barrier that stops a restarted runtime from sending again is removed (reservation lookup, log check, refusal of a "
                   "dispatch with no reservation)", "K10", "no_lease_check", (1, 2),
            ("effect_once_per_step", "effect_has_reservation")),
    Control("NC2", "an unknown outcome is resent under the same reservation", "K10", "resend_on_unknown", (1, 2),
            ("effect_once_per_reservation", "unknown_never_resent")),
    Control("NC3", "the dispatch-time authority check and the reservation's own authority evaluation are removed", "V01",
            "no_dispatch_authority_check", (2, 3), ("no_effect_after_revocation",)),
    Control("NC4", "effects are counted from the runtime's own log instead of from the observer", "K10"),
    Control("HC1", "the reservation lookup and the log check are removed: the refusal of a dispatch with no reservation is left", "K10",
            "no_lease_no_log", (1, 2), (), "hold", ("ExecutionAuthorityRefused",)),
    Control("HC2", "the reservation lookup and the refusal of a dispatch with no reservation are removed: the log check is left", "K10",
            "no_lease_no_refusal", (1, 2), (), "hold", ("RedispatchRefused",)),
)
