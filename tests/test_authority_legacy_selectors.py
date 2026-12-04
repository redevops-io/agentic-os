"""An authority database written before the selector grammar and the authority log: it opens, and a selector the grammar refuses grants nothing.

0.4.x accepted selectors such as ``crm.**`` or a trailing space. Such a database is adopted into the log like any other as long as every
stored version still matches its recorded digest; a version with such a selector is refused where it is used (``authority_malformed``), and
anything that does not match its digest is still a tampered database."""
from __future__ import annotations

import json
import logging
import sqlite3

import pytest

from agentic_os.mission.authority import (
    Action, AuthorityEnvelope, AuthorityGuard, AuthorityIntegrityError, AutonomyBudget, Grant, SelectorError, SqliteEnvelopeStore,
    SqliteLedger, Verdict)

NOW = 9_000_000.0
LEGACY = {
    "double star capability": dict(capability="crm.**"),
    "double star resource": dict(capability="crm.read", resources=(("path", ("reports/**",)),)),
    "trailing space": dict(capability="crm.read "),
    "dot dot segment": dict(capability="crm.read", resources=(("path", ("data/../shared/*",)),)),
    "control character": dict(capability="crm.\nread"),
    "unclosed bracket": dict(capability="crm.[read"),
    "over long": dict(capability="crm." + "x" * 600),
    "empty pattern": dict(capability="crm.read", resources=(("path", ("",)),)),
}


def old_grant(capability, resources=()):
    """A grant as a release that did not validate selectors held it (the constructor now refuses these)."""
    g = object.__new__(Grant)
    for k, v in dict(capability=capability, resources=resources, max_tier=1, amount_param="amount", max_amount=None, max_total_amount=None,
                     max_calls=None, rate_calls=None, rate_window_s=3600.0, covers_dynamic_risk=False).items():
        object.__setattr__(g, k, v)
    return g


def env(mid, *grants, **kw):
    base = dict(tenant="acme", principal="owner", mission_id=mid, issued_at=NOW - 10, expires_at=NOW + 3600, grants=grants,
                budget=AutonomyBudget(usd=100, max_actions=10, max_children=2, max_depth=1), may_delegate=True)
    base.update(kw)
    return AuthorityEnvelope(**base)


def canonical(d):
    return json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def raw(path):
    return sqlite3.connect(path, isolation_level=None)


def old_database(path, *envelopes, revoked=()):
    """The 0.4.x layout: three tables, no log, no anchor; body and digest exactly as its ``put`` wrote them."""
    c = raw(path)
    c.execute("CREATE TABLE envelopes (mission_id TEXT, version INTEGER, digest TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL, "
              "PRIMARY KEY (mission_id, version))")
    c.execute("CREATE TABLE epochs (tenant TEXT PRIMARY KEY, epoch INTEGER NOT NULL)")
    c.execute("CREATE TABLE revoked (mission_id TEXT PRIMARY KEY, at REAL NOT NULL)")
    versions: dict = {}
    for e in envelopes:
        versions[e.mission_id] = versions.get(e.mission_id, 0) + 1
        c.execute("INSERT INTO envelopes VALUES (?,?,?,?,?)", (e.mission_id, versions[e.mission_id], e.digest(), canonical(e.to_dict()), NOW))
    for mid in revoked:
        c.execute("INSERT INTO revoked VALUES (?,?)", (mid, NOW))
    c.close()
    return path


def guard(path):
    return AuthorityGuard(SqliteEnvelopeStore(path), SqliteLedger(path + ".usage"), clock=lambda: NOW + 1)


def read():
    return Action("crm.read", {"path": "reports/q3"}, side_effecting=True)


@pytest.mark.parametrize("bad", list(LEGACY.values()), ids=list(LEGACY))
def test_the_database_opens_and_the_legacy_envelope_grants_nothing(tmp_path, bad, caplog):
    path = old_database(str(tmp_path / "a.db"), env("good", Grant("crm.*")), env("legacy", Grant("crm.*"), old_grant(**bad)))
    with caplog.at_level(logging.WARNING, logger="agentic_os.mission.authority"):
        g = guard(path)
    assert "legacy v1" in caplog.text and "granted nothing" in caplog.text
    assert g.authorize("good", "acme", read()).verdict is Verdict.ALLOW
    # the whole envelope grants nothing, including the well formed grant beside the refused one
    for d in (g.check("legacy", "acme", read()), g.authorize("legacy", "acme", read()),
              g.authorize("legacy", "acme", read(), lease_id="l1"), g.check_compensation("legacy", "acme", "crm.read"),
              g.authorize_delegation("legacy", "acme")[0]):
        assert d.verdict is Verdict.DENY and d.rule == "authority_malformed", d
        assert "envelope legacy v1 grants nothing" in d.reason and "issue a new version" in d.reason
    assert g.ledger.used("legacy") == {}
    assert SqliteEnvelopeStore(path).verify()["records"] == 3                      # adopted once (and the usage ledger bound), and it keeps opening


def test_superseded_and_revoked_legacy_versions_do_not_stop_the_store_opening(tmp_path):
    path = old_database(str(tmp_path / "a.db"), env("m", old_grant("crm.**")), env("m", Grant("crm.*")),
                        env("gone", old_grant("crm.read ")), env("gone", Grant("crm.*")), revoked=("gone",))
    g = guard(path)
    assert g.authorize("m", "acme", read()).verdict is Verdict.ALLOW                # the current version is well formed
    assert g.authorize("gone", "acme", read()).rule == "revoked"


def test_an_earlier_well_formed_version_is_never_used_in_place_of_a_legacy_latest_one(tmp_path):
    g = guard(old_database(str(tmp_path / "a.db"), env("m", Grant("crm.*")), env("m", old_grant("crm.**"))))
    assert g.authorize("m", "acme", read()).rule == "authority_malformed"
    with pytest.raises(SelectorError):
        g.envelopes.get("m")


def test_a_new_version_replaces_the_legacy_one_and_a_legacy_one_can_still_be_revoked(tmp_path):
    path = old_database(str(tmp_path / "a.db"), env("m", old_grant("crm.**")), env("n", old_grant("crm.**")))
    g = guard(path)
    g.envelopes.put(env("m", Grant("crm.*")))
    g.envelopes.revoke("n")
    again = guard(path)
    assert again.authorize("m", "acme", read()).verdict is Verdict.ALLOW
    assert again.envelopes.is_revoked("n")


def _edit(path, **changes):
    c = raw(path)
    body, digest = c.execute("SELECT body, digest FROM envelopes WHERE mission_id='legacy'").fetchone()
    d = json.loads(body)
    for k, v in changes.items():
        if k == "digest":
            digest = v
        elif k == "body_suffix":
            body = None
        else:
            d[k] = v
    c.execute("UPDATE envelopes SET body=?, digest=? WHERE mission_id='legacy'", (canonical(d), digest))
    c.close()


@pytest.mark.parametrize("changes", [
    dict(expires_at=NOW + 10**9),                                                   # a field the grammar has nothing to do with
    dict(tenant="globex"),
    dict(grants=[{"capability": "*", "resources": []}]),                            # widened to a well formed grant
    dict(grants=[{"capability": "**", "resources": []}]),                           # widened to another refused one
    dict(digest="sha256:" + "0" * 64),
], ids=["expiry", "tenant", "grants", "legacy grants", "digest"])
def test_a_legacy_envelope_that_does_not_match_its_digest_is_still_a_tampered_database(tmp_path, changes):
    path = old_database(str(tmp_path / "a.db"), env("legacy", old_grant("crm.**")))
    _edit(path, **changes)
    with pytest.raises(AuthorityIntegrityError, match="tampered"):
        SqliteEnvelopeStore(path)
    assert raw(path).execute("SELECT COUNT(*) FROM authority_log").fetchone()[0] == 0      # nothing was adopted


@pytest.mark.parametrize("body", ['{"grants":[{"capability":"crm.**"}]}', '{"grants":[{"capability":"crm.**"},7]}', "not json"],
                         ids=["no tenant", "grant is not an object", "not json"])
def test_a_legacy_selector_does_not_excuse_a_body_that_is_not_an_envelope(tmp_path, body):
    from hashlib import sha256
    path = old_database(str(tmp_path / "a.db"), env("legacy", old_grant("crm.**")))
    c = raw(path)
    c.execute("UPDATE envelopes SET body=?, digest=? WHERE mission_id='legacy'", (body, "sha256:" + sha256(body.encode()).hexdigest()))
    c.close()
    with pytest.raises(AuthorityIntegrityError):
        SqliteEnvelopeStore(path)


def test_a_legacy_envelope_edited_after_adoption_is_detected(tmp_path):
    path = old_database(str(tmp_path / "a.db"), env("legacy", old_grant("crm.**")))
    SqliteEnvelopeStore(path)
    _edit(path, expires_at=NOW + 10**9)
    with pytest.raises(AuthorityIntegrityError):
        SqliteEnvelopeStore(path)
    d = AuthorityGuard(SqliteEnvelopeStore(path, verify=False), SqliteLedger(path + ".usage")).check("legacy", "acme", read())
    assert d.verdict is Verdict.DENY and d.rule == "authority_integrity"


# ── callers that read the envelope themselves: a refusal, never an exception and never someone else's authority ─────────────────────
def test_a_mission_with_a_legacy_envelope_is_refused_even_where_a_test_policy_would_allow(tmp_path):
    from agentic_os.mission.authority_policy import AuthorityTestPolicy
    from agentic_os.mission.demo import build_fleet
    from agentic_os.mission.executor import Executor
    from agentic_os.mission.runtime import MissionRuntime
    from agentic_os.mission.store import EventStore
    from agentic_os.mission.types import Budget, MissionState
    path = str(tmp_path / "a.db")
    g = guard(path)
    reg, client = build_fleet()
    calls = []

    class Rec:
        def invoke(self, operator, capability, inputs, key, **kw):
            calls.append(capability)
            return client.invoke(operator, capability, inputs, key, **kw)
    rt = MissionRuntime(reg, Executor(Rec()), store=EventStore(), authority=g,
                        test_policy=AuthorityTestPolicy.allow_all("would-allow", "must not outrank an unreadable envelope"))
    m = rt.create_mission("Onboard", policy_refs=["billing:write", "support:write", "books:write", "compliance:write"], template="onboarding",
                          tenant="acme", budget=Budget(usd=100.0))
    g.envelopes.put(env(m.id, old_grant("**")))
    rt.run(m.id)
    assert m.state is MissionState.FAILED and calls == [] and m.outcome["rule"] == "authority_malformed"


def test_an_approved_invoke_under_a_legacy_envelope_is_refused_not_a_server_error(tmp_path, monkeypatch, no_operator_test_policy):
    from tests.test_invoke_authority import SENTINEL, World
    w = World(tmp_path, monkeypatch, "development")
    w.store.put(env("m1", old_grant("crm.**")))
    inputs = {"recipient": SENTINEL}
    r = w.call("crm.send", inputs, approval_token=w.approval("crm.send", inputs), mission_id="m1", node_id="n1")
    assert r.status_code == 403 and w.ran == [] and w.events("refused")[-1]["rule"] == "authority_malformed"


def test_nothing_can_be_delegated_from_a_legacy_envelope(tmp_path, monkeypatch):
    from agentic_os.mission.children import SpawnRefused
    from tests.test_child_agents import Lab
    lab = Lab(tmp_path, monkeypatch)
    child = lab.spawn()
    lab.guard.envelopes.put(env("root", old_grant("crm.**")))
    with pytest.raises(SpawnRefused) as e:
        lab.spawn(role="second")
    assert e.value.code == "authority_malformed"
    assert lab.act(child.key).rule == "authority_malformed"                         # an existing child of it gets nothing either
    lab.guard.envelopes.put(env(child.key, old_grant("crm.**")))
    assert lab.spawner.heartbeat(child.child_id) is False
    with pytest.raises(SpawnRefused) as e:
        lab.spawner.renew_credential(child.child_id)
    assert e.value.code == "authority_malformed"
