"""The undo read-back of an external-communication, negotiation or binding step (real Mission Runtime).

A step of these classes runs a side-effecting capability that declares its class permission
(``deal_closing:<class>``). Its compensation names an undo and a read-back (``verify`` or ``preconditions``). The
read-back is read-only, so it used to have no declaration the plane accepted and the kernel ran: with no permission
the step's grant does not cover it (``capability:<name>``), and with the class permission ``capability_problems``
refused it as "not side-effecting". Every such undo ended unverified and went to a person.

A read-only capability may now carry the class permission when it is the compensation read-back of a
side-effecting capability of that class, declares no effect, and is neither a bound capability nor an undo. It runs
under the grant the step already holds; ``policy_refs`` gain nothing. These tests pin, on a real runtime:

- (a) external communication and negotiation: the undo runs, the read-back runs and verifies it, nothing is retained;
- (b) binding commitment: unchanged in effect, the read-back is refused (``probe_requires_approval``) and surfaced;
- (c) a read-only capability with a side-effecting class permission is still refused as the bound capability, as an
  undo, unreferenced, or referenced by a capability the step cannot bind;
- (d) a read-back with an effect or a consequential declaration, or with another class's permission, is refused;
- (e) under ``approval:all`` or ``approval:cap:<read-back>`` the read-back never runs unattended;
- (f) missing or insufficient grants refuse and create nothing.
"""
from __future__ import annotations

import dataclasses
import re

import pytest

from agentic_os.deal_closing import AuthorityError, AutonomyLevel, capability_problems, submit_spec, to_mission_spec
from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission.compensation_runner import attention_items
from agentic_os.mission.types import CapabilityManifest, CapabilitySpec, MissionState
from tests._principals import authn
from tests.test_deal_closing_runtime_authority import (  # noqa: F401 (runtime, _record_secret: fixtures)
    K, _plan, _record_secret, needs_restriction, runtime,
)

#: (class token, intervention kind) for each class whose capabilities are side-effecting
EXT, NEG, BIND = ("external_communication", K.ENGAGE_ECONOMIC_BUYER), ("negotiation", K.ADVANCE_LEGAL_REVIEW), \
    ("binding_commitment", K.SEND_CONTRACT)


def _perm(cls):
    return f"deal_closing:{cls}"


def _names(cls, kind):
    base = f"rb.{cls}.{kind.value}"
    return base, base + ".undo", base + ".check"


def _undo_of(cls_kind):
    return _names(*cls_kind)[1]


def _register(rt, client, calls, cls, kind, *, phase="verify", probe_perms=None, probe=None, extra=()):
    """A forward capability of ``cls`` whose compensation declares an undo and a read-back ``<forward>.check`` as
    ``phase``; with ``phase="both"`` it is the ``verify`` and ``<forward>.pre`` (declared like it) the
    ``preconditions``. ``probe`` and ``probe_perms`` shape the read-backs' declarations (default: the class
    permission, read-only)."""
    fwd, undo, check = _names(cls, kind)
    pre = fwd + ".pre"
    perm, binding = _perm(cls), cls == "binding_commitment"
    probe = dict(probe or {})
    probe.setdefault("permissions", [perm] if probe_perms is None else probe_perms)
    reads = {"verify": check} if phase == "verify" else {"preconditions": check} if phase == "preconditions" \
        else {"verify": check, "preconditions": pre}
    rt.registry.register(CapabilityManifest("rb-desk-" + cls, [
        CapabilitySpec(fwd, "rb-desk", provides=["sent"], permissions=[perm], side_effecting=True,
                       approval_required=binding, compensation={"supported": True, "capability": undo, **reads}),
        CapabilitySpec(undo, "rb-desk", provides=["withdrawn"], permissions=[perm], side_effecting=True,
                       approval_required=binding),
        *[CapabilitySpec(name, "rb-desk", provides=[name.rsplit(".", 1)[1]], **probe) for name in reads.values()],
        *extra,
    ]))
    state = {"sent": False}

    def verify(_):                       # is the send gone?
        calls.append("check")
        return {"verified": not state["sent"], "observed": dict(state)}

    def precondition(_):                 # may it be withdrawn now?
        calls.append("pre" if phase == "both" else "check")
        return {"verified": True, "holds": True, "observed": dict(state)}
    client._handlers.update({fwd: lambda i: (calls.append("send"), state.update(sent=True), {"sent": True})[-1],
                             undo: lambda i: (calls.append("withdraw"), state.update(sent=False), {"undone": True})[-1],
                             check: precondition if phase == "preconditions" else verify, pre: precondition})
    return fwd, undo, check


def _spec(cls, kind, *, autonomy=AutonomyLevel.POLICY_AUTHORIZED, constraints=(), grants="class"):
    spec = to_mission_spec(_plan(kind, autonomy=autonomy), grants=[_perm(cls)] if grants == "class" else grants,
                           budget_usd=2.0)
    if constraints:                                                    # a stronger approval constraint, never weaker
        spec = dataclasses.replace(spec, constraints=(*spec.constraints, *constraints))
    return spec


def _send(rt, cls, kind, fwd, **kw):
    (m,) = submit_spec(_spec(cls, kind, **kw), rt, bind={kind.value: fwd})
    rt.run(m.id)
    assert m.state is MissionState.WAITING_HUMAN                      # the send waits for a person
    rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"], "approve")
    assert m.state is MissionState.SUCCEEDED
    return m


def _undo(rt, m):
    rt.compensate(m.id, principal=authn("ops", tenant="*"), ceiling=StaticCeiling({"mission.default.compensate"}),
                  scope="default", reason="the owner asks for the undo")


def _events(rt, m, kind):
    return [e.payload for e in rt.store.for_mission(m.id) if e.type == kind]


def _refused(problem_of):
    """An AuthorityError naming ``problem_of`` as a capability declaration problem."""
    return pytest.raises(AuthorityError, match=re.escape(f"{problem_of}: declares"))


# ── (a) external communication and negotiation: the undo is read back and verified ─────────────────────────────────
@needs_restriction
@pytest.mark.parametrize("phase,order", [("verify", ["send", "withdraw", "check"]),
                                         ("both", ["send", "pre", "withdraw", "check"])])
@pytest.mark.parametrize("cls,kind", [EXT, NEG], ids=["external_communication", "negotiation"])
def test_the_undo_runs_and_its_read_back_verifies_it(runtime, cls, kind, phase, order):
    rt, client = runtime
    calls: list = []
    fwd, undo, check = _register(rt, client, calls, cls, kind, phase=phase)
    m = _send(rt, cls, kind, fwd)
    assert m.policy_refs == [_perm(cls)]                               # no grant was added for the read-backs
    assert sorted(m.allowed_capabilities) == sorted([fwd, undo, check] + ([fwd + ".pre"] if phase == "both" else []))
    assert m.constraints == ["approval:side_effecting"]
    _undo(rt, m)
    assert calls == order
    assert not _events(rt, m, "ExecutionAuthorityRefused")
    assert [e["attempt"] for e in _events(rt, m, "CompensationExecuted")] == [1]
    assert not _events(rt, m, "CompensationFailed") and not _events(rt, m, "CompensationSkipped")
    assert not _events(rt, m, "EffectsRetained")
    assert _events(rt, m, "NodeCompensated")
    assert _events(rt, m, "CompensationVerified")                      # verified by the read-back, not by a person
    assert not [i for i in attention_items(rt, m.id) if i["kind"].startswith("compensation_")]


@needs_restriction
def test_each_step_runs_only_its_own_read_back_when_several_capabilities_declare_one(runtime):
    """A registry with several capabilities of one class, each with its own class-permission read-back (one per
    kind, as a deal-closing executor registers them), accepts a step bound to any one of them; the mission is
    allowed only that capability's read-back."""
    rt, client = runtime
    calls: list = []
    fwd, undo, check = _register(rt, client, calls, *EXT)
    _register(rt, client, [], "external_communication", K.CONFIRM_BUDGET)
    other = _names("external_communication", K.CONFIRM_BUDGET)
    m = _send(rt, *EXT, fwd)
    assert sorted(m.allowed_capabilities) == sorted([fwd, undo, check]) and other[2] not in m.allowed_capabilities
    _undo(rt, m)
    assert calls == ["send", "withdraw", "check"] and _events(rt, m, "CompensationVerified")


# ── (b) binding commitment: unchanged, a person verifies the undo ─────────────────────────────────────────────────
@needs_restriction
def test_a_binding_read_back_is_refused_and_surfaced(runtime):
    rt, client = runtime
    calls: list = []
    fwd, undo, check = _register(rt, client, calls, *BIND, probe={"approval_required": True})
    m = _send(rt, *BIND, fwd)
    assert "approval:all" in m.constraints and check in m.allowed_capabilities and m.policy_refs == [_perm(BIND[0])]
    _undo(rt, m)
    assert calls == ["send", "withdraw"]                               # the undo ran; the read-back did not
    assert [r["rule"] for r in _events(rt, m, "ExecutionAuthorityRefused")] == ["probe_requires_approval"]
    assert _events(rt, m, "CompensationFailed") and not _events(rt, m, "NodeCompensated")
    [item] = [i for i in attention_items(rt, m.id) if i["kind"].startswith("compensation_")]
    assert "probe_requires_approval" in item["why"]


@needs_restriction
def test_a_binding_read_back_that_is_not_approval_required_is_refused_before_submission(runtime):
    rt, client = runtime
    calls: list = []
    fwd, _, check = _register(rt, client, calls, *BIND)
    with pytest.raises(AuthorityError, match=re.escape(f"{check}: declares binding_commitment but is not "
                                                       "approval_required")):
        submit_spec(_spec(*BIND), rt, bind={BIND[1].value: fwd})
    assert not rt._missions and calls == []


# ── (c) a read-only capability with a side-effecting class permission anywhere else: refused ────────────────────────
@needs_restriction
@pytest.mark.parametrize("cls,kind", [EXT, NEG], ids=["external_communication", "negotiation"])
def test_a_read_only_capability_with_the_class_permission_is_refused_as_the_bound_capability(runtime, cls, kind):
    rt, client = runtime
    calls: list = []
    _, _, check = _register(rt, client, calls, cls, kind)              # check is a read-back of the forward step
    with _refused(check):
        submit_spec(_spec(cls, kind), rt, bind={kind.value: check})    # ... and bound as the step itself
    assert not rt._missions and calls == []


@needs_restriction
@pytest.mark.parametrize("cls,kind", [EXT, NEG], ids=["external_communication", "negotiation"])
def test_a_read_only_capability_with_the_class_permission_is_refused_as_an_undo(runtime, cls, kind):
    rt, client = runtime
    calls: list = []
    perm = _perm(cls)
    other, ro_undo, third = f"rb.{cls}.other", f"rb.{cls}.other.undo", f"rb.{cls}.third"
    fwd, _, _ = _register(rt, client, calls, cls, kind, extra=(
        # another forward capability whose undo is read-only, and a third one that names that undo as its read-back
        CapabilitySpec(other, "rb-desk", provides=["o"], permissions=[perm], side_effecting=True,
                       compensation={"supported": True, "capability": ro_undo}),
        CapabilitySpec(ro_undo, "rb-desk", provides=["ou"], permissions=[perm]),
        CapabilitySpec(third, "rb-desk", provides=["t"], permissions=[perm], side_effecting=True,
                       compensation={"supported": True, "capability": _undo_of((cls, kind)), "verify": ro_undo}),
    ))
    with _refused(ro_undo):
        submit_spec(_spec(cls, kind), rt, bind={kind.value: fwd})
    assert not rt._missions and calls == []


@needs_restriction
@pytest.mark.parametrize("cls,kind", [EXT, NEG], ids=["external_communication", "negotiation"])
def test_an_unreferenced_read_only_capability_with_the_class_permission_is_refused(runtime, cls, kind):
    rt, client = runtime
    calls: list = []
    stray = f"rb.{cls}.stray"
    fwd, _, _ = _register(rt, client, calls, cls, kind, extra=(
        CapabilitySpec(stray, "rb-desk", provides=["s"], permissions=[_perm(cls)]),))
    with _refused(stray):
        submit_spec(_spec(cls, kind), rt, bind={kind.value: fwd})
    assert not rt._missions and calls == []


@needs_restriction
def test_a_read_back_of_a_capability_the_step_cannot_bind_is_refused(runtime):
    """Named as a read-back only by a capability that needs a permission outside the step's grant."""
    rt, client = runtime
    calls: list = []
    perm = _perm(EXT[0])
    outside, its_check = "rb.outside", "rb.outside.check"
    fwd, _, _ = _register(rt, client, calls, *EXT, extra=(
        CapabilitySpec(outside, "rb-desk", provides=["x"], permissions=[perm, "crm:write"], side_effecting=True,
                       compensation={"supported": True, "capability": _undo_of(EXT), "verify": its_check}),
        CapabilitySpec(its_check, "rb-desk", provides=["xc"], permissions=[perm]),
    ))
    with _refused(its_check):
        submit_spec(_spec(*EXT), rt, bind={EXT[1].value: fwd})
    assert not rt._missions and calls == []


@needs_restriction
def test_a_read_back_named_only_by_a_read_only_capability_is_refused(runtime):
    rt, client = runtime
    calls: list = []
    perm = _perm(EXT[0])
    fwd, _, _ = _register(rt, client, calls, *EXT, extra=(
        CapabilitySpec("rb.ro", "rb-desk", provides=["r"], permissions=[perm],
                       compensation={"supported": True, "capability": _undo_of(EXT), "verify": "rb.ro.check"}),
        CapabilitySpec("rb.ro.check", "rb-desk", provides=["rc"], permissions=[perm]),
    ))
    with _refused("rb.ro.check"):
        submit_spec(_spec(*EXT), rt, bind={EXT[1].value: fwd})
    assert not rt._missions and calls == []


def test_the_read_back_exemption_needs_the_binding_and_the_read_backs_own_class():
    """``capability_problems`` without ``bound`` keeps its earlier result; with policy_refs of two classes, a read-back
    is exempt only when it carries the class of the capability that names it."""
    def cap(name, perm, side=False, **kw):
        return CapabilitySpec(name, "rb-desk", provides=[name], permissions=[perm], side_effecting=side, **kw)
    ext, neg = _perm("external_communication"), _perm("negotiation")
    caps = [cap("f", neg, True, compensation={"supported": True, "capability": "u", "verify": "c"}),
            cap("u", neg, True), cap("c", ext)]
    refs = [ext, neg]
    assert [p.split(":")[0] for p in capability_problems(caps, refs)] == ["c"]                  # no binding given
    assert [p.split(":")[0] for p in capability_problems(caps, refs, bound=["f"])] == ["c"]     # c is not f's class
    caps[2] = cap("c", neg)
    assert [p.split(":")[0] for p in capability_problems(caps, refs)] == ["c"]
    assert capability_problems(caps, refs, bound=["f"]) == []


# ── (d) a read-back with an effect, a consequential declaration or another class's permission: refused ─────────────
@needs_restriction
@pytest.mark.parametrize("phase", ["verify", "preconditions"])
def test_a_side_effecting_read_back_is_refused_and_never_runs(runtime, phase):
    rt, client = runtime
    calls: list = []
    fwd, _, check = _register(rt, client, calls, *EXT, phase=phase, probe={"side_effecting": True})
    m = _send(rt, *EXT, fwd)
    assert check not in m.allowed_capabilities
    _undo(rt, m)
    assert "check" not in calls and _events(rt, m, "ExecutionAuthorityRefused")
    assert not _events(rt, m, "NodeCompensated")


@needs_restriction
@pytest.mark.parametrize("declaration", [
    {"irreversible": True, "irreversible_note": "cannot be taken back"},
    {"concurrency_mode": "exclusive"},
    {"mission_owned_temporary": True},
    {"compensation": {"supported": False, "reversibility": "IRREVERSIBLE", "notes": "a record"}},
], ids=["irreversible", "exclusive", "temporary", "compensation"])
def test_a_consequential_read_back_is_refused_before_submission(runtime, declaration):
    rt, client = runtime
    calls: list = []
    fwd, _, check = _register(rt, client, calls, *EXT, probe=declaration)
    with _refused(check):
        submit_spec(_spec(*EXT), rt, bind={EXT[1].value: fwd})
    assert not rt._missions and calls == []


@needs_restriction
@pytest.mark.parametrize("permission", ["deal_closing:research", "deal_closing:drafting", "deal_closing:negotiation"])
def test_a_read_back_with_another_classs_permission_is_refused(runtime, permission):
    rt, client = runtime
    calls: list = []
    fwd, _, check = _register(rt, client, calls, *EXT, probe_perms=[permission])
    m = _send(rt, *EXT, fwd)
    assert check not in m.allowed_capabilities and m.policy_refs == [_perm(EXT[0])]
    _undo(rt, m)
    assert "check" not in calls
    assert [r["rule"] for r in _events(rt, m, "ExecutionAuthorityRefused")] == ["capability_not_allowed"]
    assert _events(rt, m, "CompensationFailed") and not _events(rt, m, "NodeCompensated")


# ── (e) an approval: constraint: never unattended ────────────────────────────────────────────────────────────────────
@needs_restriction
@pytest.mark.parametrize("autonomy,constraints,token", [
    (AutonomyLevel.PREPARE, (), "approval:all"),
    (AutonomyLevel.POLICY_AUTHORIZED, ("approval:cap:rb.external_communication.engage_economic_buyer.check",),
     "approval:cap:rb.external_communication.engage_economic_buyer.check"),
], ids=["approval_all", "approval_cap"])
def test_a_read_back_under_an_approval_constraint_never_runs_unattended(runtime, autonomy, constraints, token):
    rt, client = runtime
    calls: list = []
    fwd, _, check = _register(rt, client, calls, *EXT)
    m = _send(rt, *EXT, fwd, autonomy=autonomy, constraints=constraints)
    assert token in m.constraints and check in m.allowed_capabilities
    _undo(rt, m)
    assert calls == ["send", "withdraw"]
    assert [r["rule"] for r in _events(rt, m, "ExecutionAuthorityRefused")] == ["probe_requires_approval"]
    assert _events(rt, m, "CompensationFailed") and not _events(rt, m, "NodeCompensated")
    [item] = [i for i in attention_items(rt, m.id) if i["kind"].startswith("compensation_")]
    assert "probe_requires_approval" in item["why"]


# ── (f) missing or insufficient grants: refused, nothing created ─────────────────────────────────────────────────────
@needs_restriction
@pytest.mark.parametrize("cls,kind", [EXT, NEG], ids=["external_communication", "negotiation"])
@pytest.mark.parametrize("grants", [None, [], ["deal_closing:research"], ["deal_closing:drafting"]])
def test_missing_or_insufficient_grants_refuse_and_create_nothing(runtime, cls, kind, grants):
    rt, client = runtime
    calls: list = []
    fwd, _, _ = _register(rt, client, calls, cls, kind)
    with pytest.raises(AuthorityError):
        submit_spec(_spec(cls, kind, grants=grants), rt, bind={kind.value: fwd})
    assert not rt._missions and calls == []


@needs_restriction
def test_a_negotiation_step_with_only_the_external_communication_grant_is_refused(runtime):
    rt, client = runtime
    calls: list = []
    fwd, _, _ = _register(rt, client, calls, *NEG)
    with pytest.raises(AuthorityError):
        submit_spec(_spec(*NEG, grants=[_perm(EXT[0])]), rt, bind={NEG[1].value: fwd})
    assert not rt._missions and calls == []
