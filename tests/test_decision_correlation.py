"""Decision correlation hook: carry-through, tenant isolation, retention, deletion, provider data use, no learning."""
from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("context_runtime.optimizer.decision_log")

from context_runtime.optimizer import decision_log as cr_log  # noqa: E402
from context_runtime.optimizer.online import BanditOptimizer  # noqa: E402
from context_runtime.types import Candidate, Goal, PlanScore, StepSpec  # noqa: E402

from agentic_os.mission import decision_correlation as dc  # noqa: E402
from agentic_os.mission.apps_e2e import OracleVerdict  # noqa: E402
from agentic_os.mission.decision_episode import DecisionEpisode  # noqa: E402
from agentic_os.mission.decision_correlation import (  # noqa: E402
    CorrelationError, DecisionCorrelation, OutcomeSource, Purpose, PurposeDecision, RetentionAuthorization,
    RetentionPolicy, RetentionRefused, UnknownDecision,
)

DAY = 86400.0


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class _Est:
    def estimate(self, c, g): return PlanScore(total=0.5, feasible=True)
    def statistics(self, bucket=None): raise NotImplementedError
    def observe(self, p, t): raise NotImplementedError


def _cand(tier: str, method: str) -> Candidate:
    return Candidate(steps=(StepSpec(type="retrieve", params={"method": method}),), model_tier=tier)


def _select(scope, context: str = "synthesis"):
    """One real BanditOptimizer selection logged into ``scope``; returns (optimizer, plan)."""
    opt = BanditOptimizer(_Est(), epsilon=0.0, decision_log=scope.decision_log())
    scored = [(_cand("premium", "hybrid"), PlanScore(total=0.9, feasible=True)),
              (_cand("local", "bm25"), PlanScore(total=0.4, feasible=True))]
    return opt, opt.select(scored, Goal(text="never stored"), context=context)


def _episode(decision_ref: str = "req-1") -> DecisionEpisode:
    return DecisionEpisode(
        episode_id="ep-abc", scenario_id="acct-1", decision_id=decision_ref, tenant_id="demo-accounting",
        request_digest="sha256:r", result_digest="sha256:s", eligible_options=("a", "b"), selected_option="a",
        abstained=False, behavior_policy_id="bandit", behavior_policy_pin="v0.7.3",
        as_of="2026-12-01T00:00:00Z", known_at="2026-12-01T00:00:00Z", decision_time="2026-12-01T00:00:01Z",
        propensity=1.0)


def _files_text(root) -> str:
    out = []
    for dirpath, _d, files in os.walk(root):
        for f in files:
            with open(os.path.join(dirpath, f), encoding="utf-8", errors="replace") as fh:
                out.append(fh.read())
    return "\n".join(out)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def hub(tmp_path, clock):
    return DecisionCorrelation(tmp_path / "corr", "s1-demo", clock=clock)


def test_statuses_match_context_runtime():
    assert (dc.PENDING, dc.UNVERIFIED, dc.VERIFIED_SUCCESS, dc.VERIFIED_FAILURE, dc.CENSORED) == cr_log.OUTCOME_STATUSES


def test_off_by_default():
    assert DecisionCorrelation.from_env({}) is None
    assert DecisionCorrelation.from_env({dc.ENV_DIR: "/x"}) is None          # both are needed
    assert DecisionCorrelation.from_env({dc.ENV_ENVIRONMENT: "s1"}) is None


def test_from_env_opt_in(tmp_path):
    hub = DecisionCorrelation.from_env({dc.ENV_DIR: str(tmp_path), dc.ENV_ENVIRONMENT: "s1-demo"})
    assert hub is not None and hub.environment == "s1-demo" and hub.retention.days == 30


def test_decision_id_carries_from_plan_to_episode_links_and_outcome(hub):
    scope = hub.scope("demo-accounting")
    _opt, plan = _select(scope)
    decision_id = dc.decision_id_from_plan(plan)
    assert decision_id and decision_id.startswith("d-")

    episode = dc.with_decision_id(_episode(), decision_id)
    assert episode.metadata[dc.METADATA_KEY] == decision_id
    assert episode.decision_id == "req-1"                     # the episode's own field is untouched
    assert episode.is_valid() and dc.decision_id_of_episode(episode) == decision_id

    scope.link_episode(episode)
    scope.link(decision_id, "action_receipt", "rcpt-123")
    scope.link(decision_id, "invoice_ref", "INV-2026-0042")
    assert scope.lookup("invoice_ref", "INV-2026-0042") == [decision_id]
    assert scope.lookup("episode", "ep-abc") == [decision_id]

    status, reason, abstained = dc.status_for_oracle_verdict(OracleVerdict.VERIFIED_SUCCESS)
    rec = scope.record_outcome(decision_id, status, source=OutcomeSource.INDEPENDENT_VERIFIER, reward=1.0,
                               reason=reason, abstained=abstained)
    assert rec.written and rec.status == dc.VERIFIED_SUCCESS

    [joined] = scope.joined()
    assert joined["decision_id"] == decision_id and joined["status"] == dc.VERIFIED_SUCCESS
    assert joined["arm"] == plan.extra["bandit"]["arm"] and joined["p"] == plan.extra["bandit"]["p"]
    kinds = {lk["link_kind"] for lk in joined["links"]}
    assert kinds == {"episode", "action_receipt", "invoice_ref"}


def test_records_hold_digests_and_references_only(hub):
    scope = hub.scope("demo-accounting")
    _opt, plan = _select(scope, context="quarter-close-intent")
    d = dc.decision_id_from_plan(plan)
    scope.link(d, "invoice_ref", "INV-SECRET-0001")
    scope.materialize()
    text = _files_text(hub.root)
    assert "never stored" not in text                         # goal text
    assert "quarter-close-intent" not in text                 # raw context: only its salted digest
    assert "INV-SECRET-0001" not in text                      # external reference: only its salted digest


def test_reason_must_be_a_code_not_free_text(hub):
    scope = hub.scope("demo-accounting")
    _o, plan = _select(scope)
    with pytest.raises(CorrelationError):
        scope.record_outcome(dc.decision_id_from_plan(plan), dc.UNVERIFIED, source=OutcomeSource.EXECUTOR,
                             reason="Customer ACME paid late")


def test_verified_needs_provider_fact_or_independent_verifier(hub):
    scope = hub.scope("demo-accounting")
    _o, plan = _select(scope)
    d = dc.decision_id_from_plan(plan)
    for src in (OutcomeSource.EXECUTOR, OutcomeSource.AGENT):
        with pytest.raises(CorrelationError):
            scope.record_outcome(d, dc.VERIFIED_SUCCESS, source=src)
    status, reason = dc.status_for_action_receipt("SUCCEEDED")
    assert (status, reason) == (dc.UNVERIFIED, "executor_reported_success")
    assert scope.record_outcome(d, status, source=OutcomeSource.EXECUTOR, reason=reason).written


# ── isolation ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_tenant_cannot_read_join_or_write_another_tenants_decisions(hub):
    a, b = hub.scope("demo-accounting"), hub.scope("demo-procurement")
    _o, plan = _select(a)
    d = dc.decision_id_from_plan(plan)
    a.link(d, "invoice_ref", "INV-1")
    a.link(d, "episode", "ep-a")
    a.record_outcome(d, dc.UNVERIFIED, source=OutcomeSource.EXECUTOR)

    assert not b.has_decision(d)
    assert b.records() == [] and b.joined() == [] and b.links(d) == []
    assert b.lookup("invoice_ref", "INV-1") == [] and b.lookup("episode", "ep-a") == []
    with pytest.raises(UnknownDecision):
        b.record_outcome(d, dc.UNVERIFIED, source=OutcomeSource.EXECUTOR)
    with pytest.raises(UnknownDecision):
        b.link(d, "mission", "m-1")
    b_log = b.decision_log()
    b_log.outcome(d, dc.UNVERIFIED)                           # straight through Context Runtime's log: refused by the sink
    assert b_log.errors == 1 and b.records() == []
    assert b.delete_decision(d).records_removed == 0          # cannot delete it either
    assert a.has_decision(d) and len(a.records()) == 2        # A is untouched


def test_same_external_reference_does_not_join_across_tenants(hub):
    a, b = hub.scope("demo-accounting"), hub.scope("demo-portfolio")
    da = dc.decision_id_from_plan(_select(a)[1])
    db = dc.decision_id_from_plan(_select(b)[1])
    a.link(da, "invoice_ref", "INV-SHARED")
    b.link(db, "invoice_ref", "INV-SHARED")
    assert a.lookup("invoice_ref", "INV-SHARED") == [da]
    assert b.lookup("invoice_ref", "INV-SHARED") == [db]
    [la], [lb] = a.links(da), b.links(db)
    assert la["ref_digest"] != lb["ref_digest"]               # per-store salt: digests cannot be matched across tenants
    ra, rb = a.records()[0], b.records()[0]
    assert ra["context_digest"] != rb["context_digest"]       # same context, different salt


def test_environments_are_separate_stores(tmp_path, clock):
    s1 = DecisionCorrelation(tmp_path, "s1-demo", clock=clock).scope("demo-accounting")
    other = DecisionCorrelation(tmp_path, "staging", clock=clock).scope("demo-accounting")
    d = dc.decision_id_from_plan(_select(s1)[1])
    assert not other.has_decision(d) and other.records() == []
    assert s1.directory != other.directory


def test_record_for_another_tenant_is_refused_by_the_sink(hub):
    a = hub.scope("demo-accounting")
    foreign = cr_log.DecisionLog(a._sink, tenant="demo-procurement")
    foreign.decision(decision_id="d-x", context="c", eligible=[], served={}, policy_version="v")
    assert foreign.errors == 1 and a.records() == []


@pytest.mark.parametrize("bad", ["../x", "A", "", "x/y", ".hidden", "a" * 64])
def test_labels_cannot_escape_the_store(hub, bad):
    with pytest.raises(CorrelationError):
        hub.scope(bad)


def test_store_directory_of_another_tenant_is_refused(tmp_path, clock):
    hub = DecisionCorrelation(tmp_path, "s1-demo", clock=clock)
    hub.scope("demo-accounting")
    manifest = tmp_path / "s1-demo" / "demo-accounting" / "manifest.json"
    m = json.loads(manifest.read_text())
    m["tenant_id"] = "demo-procurement"
    manifest.write_text(json.dumps(m))
    with pytest.raises(CorrelationError):
        DecisionCorrelation(tmp_path, "s1-demo", clock=clock).scope("demo-accounting")


def test_store_files_are_private(hub):
    scope = hub.scope("demo-accounting")
    _select(scope)
    if os.name == "posix":
        assert os.stat(scope.directory).st_mode & 0o077 == 0
        assert os.stat(os.path.join(scope.directory, "decisions.jsonl")).st_mode & 0o077 == 0
        assert os.stat(os.path.join(scope.directory, "manifest.json")).st_mode & 0o077 == 0


# ── retention ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _auth() -> RetentionAuthorization:
    return RetentionAuthorization("role:data-protection-lead", "2026-12-12T10:00:00Z", "S1 offline evaluation window")


def test_retention_defaults_to_30_days(hub):
    assert hub.retention.days == 30
    assert hub.scope("demo-accounting").retention.max_age_s == 30 * DAY


def test_extension_needs_complete_authorization():
    with pytest.raises(RetentionRefused):
        RetentionPolicy(31).validate()
    with pytest.raises(RetentionRefused):
        RetentionPolicy(60, RetentionAuthorization("", "2026-12-12T10:00:00Z", "why")).validate()
    with pytest.raises(RetentionRefused):
        RetentionPolicy(60, RetentionAuthorization("role:dpo", "yesterday", "why")).validate()
    with pytest.raises(RetentionRefused):
        RetentionPolicy(60, RetentionAuthorization("role:dpo", "2026-12-12T10:00:00Z", " ")).validate()
    assert RetentionPolicy(90, _auth()).validate().days == 90
    assert RetentionPolicy(7).validate().days == 7            # shorter needs nothing


@pytest.mark.parametrize("days", [91, 365])
def test_more_than_90_days_is_refused_even_with_authorization(days):
    with pytest.raises(RetentionRefused):
        RetentionPolicy(days, _auth()).validate()


def test_extension_is_recorded_with_who_when_why(hub):
    scope = hub.scope("demo-accounting")
    scope.set_retention(RetentionPolicy(90, _auth()))
    m = json.loads(open(os.path.join(scope.directory, "manifest.json")).read())
    assert m["retention"]["days"] == 90
    assert m["retention"]["authorization"] == {"authorized_by": "role:data-protection-lead",
                                               "authorized_at": "2026-12-12T10:00:00Z",
                                               "reason": "S1 offline evaluation window"}
    assert m["retention_history"][-1]["from"]["days"] == 30
    with pytest.raises(RetentionRefused):
        scope.set_retention(RetentionPolicy(91, _auth()))
    assert scope.retention.days == 90                         # a refused change leaves the policy as it was


def test_expired_decisions_go_with_their_outcomes_links_and_derived_rows(hub, clock):
    scope = hub.scope("demo-accounting")
    old = dc.decision_id_from_plan(_select(scope)[1])
    scope.link(old, "invoice_ref", "INV-OLD")
    scope.link(old, "episode", "ep-old")
    scope.record_outcome(old, dc.UNVERIFIED, source=OutcomeSource.EXECUTOR)
    scope.materialize()
    clock.t += 29 * DAY
    new = dc.decision_id_from_plan(_select(scope)[1])
    clock.t += 2 * DAY                                        # old is now 31 days old, new 2 days
    report = scope.purge_expired()
    assert report.records_removed == 2 and report.links_removed == 2
    assert ("episode", "ep-old") in report.linked_refs
    assert not scope.has_decision(old) and scope.has_decision(new)
    assert old not in _files_text(scope.directory)
    assert scope.lookup("invoice_ref", "INV-OLD") == []
    metrics = json.loads(open(scope.metrics_path).read())
    assert metrics["decisions"] == 1


def test_authorized_extension_keeps_records_past_30_days(hub, clock):
    scope = hub.scope("demo-accounting")
    scope.set_retention(RetentionPolicy(60, _auth()))
    d = dc.decision_id_from_plan(_select(scope)[1])
    clock.t += 45 * DAY
    scope.purge_expired()
    assert scope.has_decision(d)
    clock.t += 16 * DAY
    scope.purge_expired()
    assert not scope.has_decision(d)


# ── deletion ──────────────────────────────────────────────────────────────────────────────────────────────────────

def test_delete_by_decision_removes_records_links_index_and_derived_rows(hub):
    scope = hub.scope("demo-accounting")
    gone = dc.decision_id_from_plan(_select(scope)[1])
    kept = dc.decision_id_from_plan(_select(scope)[1])
    scope.link(gone, "invoice_ref", "INV-GONE")
    scope.link(gone, "action_receipt", "rcpt-gone")
    scope.link(kept, "invoice_ref", "INV-KEPT")
    scope.record_outcome(gone, dc.UNVERIFIED, source=OutcomeSource.EXECUTOR, reward=0.5)
    scope.record_outcome(kept, dc.UNVERIFIED, source=OutcomeSource.EXECUTOR, reward=0.7)
    scope.materialize()
    gone_digest = scope.links(gone)[0]["ref_digest"]
    assert json.loads(open(scope.metrics_path).read())["decisions"] == 2

    report = scope.delete_decision(gone)
    assert report.records_removed == 2 and report.links_removed == 2
    assert report.linked_refs == (("action_receipt", "rcpt-gone"),)
    assert set(report.derived_rewritten) == {os.path.join("derived", "joined.jsonl"),
                                             os.path.join("derived", "metrics.json")}
    text = _files_text(scope.directory)
    assert gone not in text and gone_digest not in text and "rcpt-gone" not in text
    assert scope.lookup("invoice_ref", "INV-GONE") == []
    assert [j["decision_id"] for j in scope.joined()] == [kept]
    metrics = json.loads(open(scope.metrics_path).read())
    assert metrics["decisions"] == 1 and metrics["by_status"] == {dc.UNVERIFIED: 1}
    assert not [f for f in os.listdir(scope.directory) if f.endswith(".tmp")]


def test_delete_by_tenant_removes_everything_and_leaves_other_tenants(hub):
    a, b = hub.scope("demo-accounting"), hub.scope("demo-procurement")
    da = dc.decision_id_from_plan(_select(a)[1])
    db = dc.decision_id_from_plan(_select(b)[1])
    a.link(da, "payout_id", "po_123")
    a.record_outcome(da, dc.UNVERIFIED, source=OutcomeSource.EXECUTOR)
    a.materialize()
    a_dir = a.directory

    report = hub.delete_tenant("demo-accounting")
    assert report.records_removed == 2 and report.links_removed == 1
    assert not os.path.exists(a_dir)
    assert da not in _files_text(hub.root) and "demo-accounting" not in _files_text(hub.root)
    assert b.has_decision(db)
    fresh = hub.scope("demo-accounting")                      # a new, empty store with a new salt
    assert fresh.records() == [] and fresh.lookup("payout_id", "po_123") == []
    assert hub.delete_tenant("demo-nobody").records_removed == 0


# ── provider data use ────────────────────────────────────────────────────────────────────────────────────────────

def test_provider_outcome_is_censored_by_default(hub):
    scope = hub.scope("demo-accounting")
    d = dc.decision_id_from_plan(_select(scope)[1])
    rec = scope.record_outcome(d, dc.VERIFIED_SUCCESS, source=OutcomeSource.PROVIDER_FACT, provider="quickbooks",
                               reward=1.0)
    assert rec.status == dc.CENSORED and rec.reward is None
    assert rec.reason == "data_use_denied:data_use_unknown"
    [outcome] = [r for r in scope.records() if r["kind"] == "outcome"]
    assert outcome["status"] == dc.CENSORED and outcome["reward"] is None
    assert outcome["reason"].startswith("data_use_denied")


def test_purpose_check_sees_tenant_environment_provider_purpose(tmp_path, clock):
    seen = []

    def check(req):
        seen.append(req)
        return PurposeDecision(req.provider == "sandbox-ledger" and req.purpose is Purpose.OFFLINE_SELECTOR_RESEARCH)

    scope = DecisionCorrelation(tmp_path, "s1-demo", purpose_check=check, clock=clock).scope("demo-accounting")
    d = dc.decision_id_from_plan(_select(scope)[1])
    ok = scope.record_outcome(d, dc.VERIFIED_SUCCESS, source=OutcomeSource.PROVIDER_FACT, provider="sandbox-ledger",
                              reward=1.0)
    assert ok.status == dc.VERIFIED_SUCCESS and ok.reward == 1.0
    denied = scope.record_outcome(d, dc.VERIFIED_SUCCESS, source=OutcomeSource.PROVIDER_FACT,
                                  provider="sandbox-ledger", purpose=Purpose.MODEL_TRAINING, reward=1.0)
    assert denied.status == dc.CENSORED and denied.reward is None and denied.reason == "data_use_denied"
    assert seen[0].tenant_id == "demo-accounting" and seen[0].environment == "s1-demo"
    assert seen[0].subject == "provider:sandbox-ledger" and seen[0].retention_class == "persistent"


@pytest.mark.parametrize("check", [lambda r: 1 / 0, lambda r: True, lambda r: None])
def test_a_failing_or_malformed_purpose_check_denies(tmp_path, clock, check):
    scope = DecisionCorrelation(tmp_path, "s1-demo", purpose_check=check, clock=clock).scope("demo-accounting")
    d = dc.decision_id_from_plan(_select(scope)[1])
    rec = scope.record_outcome(d, dc.UNVERIFIED, source=OutcomeSource.EXECUTOR, provider="stripe", reward=0.3)
    assert rec.status == dc.CENSORED and rec.reward is None and rec.reason.startswith("data_use_denied")


def test_provider_fact_must_name_the_provider(hub):
    scope = hub.scope("demo-accounting")
    d = dc.decision_id_from_plan(_select(scope)[1])
    with pytest.raises(CorrelationError):
        scope.record_outcome(d, dc.VERIFIED_SUCCESS, source=OutcomeSource.PROVIDER_FACT)


# ── no learning ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_recording_outcomes_never_feeds_the_selector(hub):
    scope = hub.scope("demo-accounting")
    opt, plan = _select(scope)
    b = plan.extra["bandit"]
    d = b["decision_id"]
    before = opt.bandit.value(b["context"], b["arm"])
    for _ in range(5):
        scope.record_outcome(d, dc.VERIFIED_FAILURE, source=OutcomeSource.INDEPENDENT_VERIFIER, reward=0.0)
    assert opt.bandit.value(b["context"], b["arm"]) == before and before[0] == 0    # n stays 0: nothing learned
    assert opt.select([(c, s) for c, s in [(_cand("premium", "hybrid"), PlanScore(total=0.9, feasible=True)),
                                           (_cand("local", "bm25"), PlanScore(total=0.4, feasible=True))]],
                      Goal(text="q"), context="synthesis").extra["bandit"]["arm"] == b["arm"]


# ── status mapping ───────────────────────────────────────────────────────────────────────────────────────────────

def test_status_mapping_from_existing_contracts():
    assert dc.status_for_oracle_verdict(OracleVerdict.CORRECT_HOLD) == (dc.VERIFIED_SUCCESS, "correct_hold", True)
    assert dc.status_for_oracle_verdict(OracleVerdict.UNRESOLVED) == (dc.PENDING, None, False)
    assert dc.status_for_oracle_verdict(OracleVerdict.UNRESOLVED, past_cutoff=True) == (
        dc.CENSORED, "unresolved_at_cutoff", False)
    assert dc.status_for_oracle_verdict(OracleVerdict.VERIFIED_FAILURE) == (dc.VERIFIED_FAILURE, None, False)
    from agentic_os.agent_gateway.external.verification import VerificationStatus
    assert dc.status_for_verification(VerificationStatus.VERIFIED) == (dc.VERIFIED_SUCCESS, None)
    assert dc.status_for_verification(VerificationStatus.ABSTAINED) == (dc.UNVERIFIED, "verification_abstained")
    assert dc.status_for_verification(VerificationStatus.UNKNOWN)[0] == dc.PENDING
    assert dc.status_for_action_receipt("HELD") == (dc.PENDING, "held")
    with pytest.raises(CorrelationError):
        dc.status_for_action_receipt("DONE")


def test_correct_hold_records_abstained_without_reward(hub):
    scope = hub.scope("demo-accounting")
    d = dc.decision_id_from_plan(_select(scope)[1])
    status, reason, abstained = dc.status_for_oracle_verdict(OracleVerdict.CORRECT_HOLD)
    rec = scope.record_outcome(d, status, source=OutcomeSource.INDEPENDENT_VERIFIER, reason=reason,
                               abstained=abstained)
    assert rec.written
    with pytest.raises(ValueError):
        scope.record_outcome(d, status, source=OutcomeSource.INDEPENDENT_VERIFIER, reward=1.0, abstained=True)
