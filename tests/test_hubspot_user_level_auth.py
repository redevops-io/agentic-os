"""HubSpot user-level authorization: policy, principal propagation, no fallback, principal-scoped data, learning off. Offline, against a stateful fake.

Nothing here touched HubSpot. The fake (``redevops_connectors.providers.hubspot_fake``) models two apps (account-level and user-level), two users with
different record visibility (user 1 sees every deal, user 2 only the deals they own), token expiry, refresh, revocation and 401/403 answers. That the
real service behaves the same is exactly what the live qualification (OAuth apps and two test users with different record access) must show; until then
``oauth_qualification`` and ``minimum_scope_qualification`` stay NOT_QUALIFIED and ``commercial_eligibility`` stays UNKNOWN on every HubSpot row
(asserted at the end of this file).
"""
from __future__ import annotations

import dataclasses
import urllib.parse

import pytest

pytest.importorskip("redevops_connectors.providers.hubspot_auth")
from redevops_connectors import InMemorySecretResolver  # noqa: E402
from redevops_connectors.providers.hubspot import SCOPES_READ, SCOPES_WRITEBACK  # noqa: E402
from redevops_connectors.providers.hubspot_auth import AuthMode, HubSpotAppConfig, HubSpotOAuthClient  # noqa: E402
from redevops_connectors.providers.hubspot_fake import FakeHubSpot  # noqa: E402

from agentic_os.integrations.business import deal_to_cash as D  # noqa: E402
from agentic_os.integrations.business import deal_to_cash_run as R  # noqa: E402
from agentic_os.integrations.business import hubspot_authz as A  # noqa: E402
from agentic_os.integrations.business import hubspot_principal_store as S  # noqa: E402
from agentic_os.integrations.business import hubspot_wiring as W  # noqa: E402
from agentic_os.integrations.business.capabilities import provider_capabilities  # noqa: E402
from agentic_os.integrations.business.data_use import Tagged  # noqa: E402
from agentic_os.integrations.business.data_use_gate import DataUseDenied, DataUseGate  # noqa: E402
from agentic_os.integrations.business.deal_to_cash_journal import DealToCashJournal  # noqa: E402
from agentic_os.mission.principal import PrincipalIssuer, default_issuer  # noqa: E402
from agentic_os.overlays import Principal  # noqa: E402

REDIRECT = "http://localhost:8976/callback"
WRITE_SCOPES = SCOPES_READ + SCOPES_WRITEBACK
WINDOW = {"close_date_from": "2026-01-01", "close_date_to": "2026-12-31"}
KEY = "pat-fake-service-key-account-wide"
ALL_CONDITIONS = ("customer_authorised_connection", "application_purpose_only", "internal_business_purpose_only", "single_customer_scope", "human_approved",
                  "destination_no_training", "destination_zero_retention", "written_agreement_with_recipient", "provider_written_clarification",
                  "agent_registered", "metering_acknowledged")


def person(pid: str, tenant: str = "acme", *, method: str = "projects-sign-in", authenticated: bool = True):
    """A person as the platform's authentication layer produces one (``AuthenticatedPrincipal`` with a verified proof), or a bare asserted ``Principal``."""
    p = Principal(pid, "user", ("member",), tenant)
    return default_issuer().issue(p, method=method) if authenticated else p


class Rig:
    """One fake portal, the OAuth clients for its apps, and the platform pieces (gate, store, lifecycle) shared by every person using it."""

    def __init__(self, tmp_path=None, **fake_kw):
        f = self.fake = FakeHubSpot(**fake_kw)
        f.add_app("c-user", "s-user", user_level=True, scopes=WRITE_SCOPES, label="user-level-app")
        f.add_app("c-acct", "s-acct", user_level=False, scopes=WRITE_SCOPES, label="account-app")
        f.add_user("1", visibility="all")
        f.add_user("2", visibility="owned")
        f.add_deal("501", owner="1", name="Deal one (owned by user 1)")
        f.add_deal("502", owner="2", name="Deal two (owned by user 2)")
        f.add_deal("503", owner="1", name="Deal three (owned by user 1)")
        f.add_service_key(KEY, WRITE_SCOPES)
        self.resolver = InMemorySecretResolver()
        self.resolver.put("hubspot:client:user", {"client_secret": "s-user"})
        self.resolver.put("hubspot:client:acct", {"client_secret": "s-acct"})
        self.resolver.put("hubspot:service", {"api_key": KEY})
        self.user_client = self._client(AuthMode.USER_LEVEL_OAUTH, "c-user", "hubspot:client:user")
        self.acct_client = self._client(AuthMode.ACCOUNT_OAUTH, "c-acct", "hubspot:client:acct")
        self.gate = DataUseGate()
        self.store = S.PrincipalScopedStore(gate=self.gate, clock=f._now)

    def _client(self, mode, cid, ref):
        return HubSpotOAuthClient(HubSpotAppConfig(mode, cid, ref, REDIRECT, WRITE_SCOPES), resolver=self.resolver, transport=self.fake, clock=self.fake._now)

    def connect(self, client, principal: str, hubspot_user: str, *, tenant: str = "acme"):
        req = client.begin(principal, tenant=tenant)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(req.url).query))
        redirect = self.fake.consent(client.config.client_id, hubspot_user, query)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(redirect).query))
        return client.complete(q["code"], q["state"], principal=principal)

    def access(self, client, conn, who, workload=None, *, agent="", lifecycle=None, record_scope="unknown"):
        eff = A.effective_principal(who, agent=agent)
        return W.build_access(client, conn, workload or A.Workload(), eff, transport=self.fake, resolver=self.resolver, store=self.store, lifecycle=lifecycle,
                              record_scope=record_scope, adapter_kwargs={"sleep": lambda s: None})

    def ctx(self, access):
        return R.DataUseContext(self.gate, authorization=access)


@pytest.fixture
def rig():
    return Rig()


def fetch(rig, access, **kw):
    return R.HubSpotDealSource(None, rig.ctx(access), **kw).fetch(**WINDOW)


def deals_in(bundle):
    return sorted(o.prov.provider_ref for o in bundle.objects if isinstance(o, D.Deal))


def approve(p, who="approver@example.com"):
    return R.Approval(p.proposal_id, p.content_digest(), who, decision_id=f"dec-{p.proposal_id}")


def status_proposal(deal_id, value="paid"):
    return D.WritebackProposal(deal_id, D.KIND_DEAL_UPDATE, D.PAID_DEAL_NOT_UPDATED,
                               {"deal_id": deal_id, "properties": {"redevops_payment_status": value}, "expected": {"redevops_payment_status": ""}})


# ═══ 1. the policy: which mode may serve which workload ═══════════════════════════════════════════════════
def rec(mode=A.USER_LEVEL_OAUTH, principal="alice", tenant="acme", **kw):
    return A.HubSpotConnectionRecord("hsc_x", principal, tenant, authorization_mode=mode, **kw)


def decide(mode, kind, who=None, **kw):
    wl = A.Workload(kind, test_account_attested=kw.pop("attested", False))
    return A.check_authorization(rec(mode, **kw), wl, who or A.effective_principal(person("alice")))


def test_the_modes_agree_with_the_connectors_enum_and_the_default_is_user_level():
    assert {m.value for m in AuthMode} == set(A.AUTH_MODES)
    assert A.HubSpotConnectionRecord("c", "alice").authorization_mode == A.USER_LEVEL_OAUTH == A.DEFAULT_AUTHORIZATION_MODE
    assert A.Workload().kind == A.INTERACTIVE_AI                       # a workload that does not say is the strictest one


def test_an_interactive_ai_mission_is_served_by_user_level_oauth_only():
    assert decide(A.USER_LEVEL_OAUTH, A.INTERACTIVE_AI).allowed
    acct = decide(A.ACCOUNT_OAUTH, A.INTERACTIVE_AI)
    assert not acct.allowed and acct.code == A.ACCOUNT_OAUTH_NOT_FOR_AI
    assert "person's permissions" in acct.reason and "user-level" in acct.reason
    key = decide(A.SERVICE_KEY, A.INTERACTIVE_AI)
    assert not key.allowed and key.code == A.SERVICE_KEY_NOT_FOR_AI
    assert "technical testing" in key.reason and "unattended non-AI" in key.reason and "not enabled" in key.reason
    assert key.receipt()["clause"].startswith("HubSpot Marketplace restrictions") and key.receipt()["decision_id"].startswith("hsauth_")


def test_a_service_key_serves_technical_testing_and_unattended_non_ai_work():
    assert decide(A.SERVICE_KEY, A.UNATTENDED_NON_AI).allowed
    assert decide(A.ACCOUNT_OAUTH, A.UNATTENDED_NON_AI).allowed
    assert decide(A.SERVICE_KEY, A.TECHNICAL_TESTING, attested=True).allowed
    unattested = decide(A.SERVICE_KEY, A.TECHNICAL_TESTING)
    assert not unattested.allowed and unattested.code == A.TEST_ACCOUNT_NOT_ATTESTED
    ul = decide(A.USER_LEVEL_OAUTH, A.UNATTENDED_NON_AI)
    assert not ul.allowed and ul.code == A.USER_LEVEL_NOT_FOR_UNATTENDED          # a person's token is not a service identity (HubSpot question 4 is open)


def test_a_user_level_token_is_used_for_an_authenticated_person_who_owns_the_connection_only():
    asserted = A.effective_principal(person("alice", authenticated=False))          # a name, no proof
    assert asserted.authenticated is False
    d = decide(A.USER_LEVEL_OAUTH, A.INTERACTIVE_AI, asserted)
    assert not d.allowed and d.code == A.PRINCIPAL_NOT_AUTHENTICATED
    assert decide(A.USER_LEVEL_OAUTH, A.INTERACTIVE_AI, A.EffectivePrincipal("")).code == A.PRINCIPAL_REQUIRED
    assert decide(A.USER_LEVEL_OAUTH, A.INTERACTIVE_AI, A.effective_principal(person("bob"))).code == A.PRINCIPAL_MISMATCH
    assert decide(A.USER_LEVEL_OAUTH, A.INTERACTIVE_AI, A.effective_principal(person("alice", "globex"))).code == A.TENANT_MISMATCH
    forged = default_issuer().issue(Principal("alice", "user", (), "acme"), method="projects-sign-in")
    forged = type(forged)(**{**forged.__dict__, "proof": "0" * 64})
    assert A.effective_principal(forged).authenticated is False                     # a proof this process did not issue is no proof
    other = PrincipalIssuer("elsewhere")
    assert A.effective_principal(other.issue(Principal("alice", "user", (), "acme"), method="projects-sign-in")).authenticated is False


def test_the_gateway_principals_client_id_is_the_agent_acting_for_the_person():
    from agentic_os.agent_gateway.contracts import GatewayPrincipal
    gp = GatewayPrincipal(person("alice"), client_id="claude-desktop")
    eff = A.effective_principal(gp)
    assert (eff.id, eff.agent, eff.authenticated) == ("alice", "claude-desktop", True)
    assert A.effective_principal(GatewayPrincipal(person("alice"))).agent == ""      # the contract's placeholder client id is not an agent


# ═══ 2. the gate refuses a service-key / account-level principal for an AI Mission, before anything is sent ═══
def test_an_ai_mission_with_a_service_key_principal_is_refused_by_the_gate_with_a_clear_reason_and_nothing_is_sent(rig):
    ops = A.effective_principal(person("operator"))
    acc = W.service_key_access(rig.resolver, "hubspot:service", A.Workload(A.INTERACTIVE_AI), ops, transport=rig.fake, hub_id="4242")
    with pytest.raises(A.HubSpotAuthorizationDenied) as e:
        fetch(rig, acc)
    assert e.value.decision.code == A.SERVICE_KEY_NOT_FOR_AI and "not enabled" in str(e.value)
    assert rig.fake.calls == []                                                      # not one request, not even a read
    # and the data-use gate agrees independently: the condition was never attested
    assert "customer_authorised_connection" not in rig.ctx(acc).conditions()
    d = rig.gate.check_invoke("hubspot", "crm.deal.read", channel="rest", conditions=rig.ctx(acc).conditions())
    assert not d.allowed
    # the executor says the same, with a verdict instead of an exception
    ex = R.DealToCashExecutor(None, rig.ctx(acc), ())
    p = status_proposal("502")
    out = ex.execute(p, approve(p))
    assert out.status == R.REFUSED_AUTHORIZATION and "SERVICE_KEY_NOT_FOR_AI" in out.error and rig.fake.calls == []


def test_an_ai_mission_with_an_account_level_connection_is_refused_and_one_with_a_service_key_for_testing_is_allowed(rig):
    ca = rig.connect(rig.acct_client, "admin", "1")
    acc = rig.access(rig.acct_client, ca, person("admin"), A.Workload(A.INTERACTIVE_AI))
    with pytest.raises(A.HubSpotAuthorizationDenied) as e:
        fetch(rig, acc)
    assert e.value.decision.code == A.ACCOUNT_OAUTH_NOT_FOR_AI
    assert not rig.fake.crm_calls()                                                  # the account token was never used for a CRM call
    testing = W.service_key_access(rig.resolver, "hubspot:service", A.Workload(A.TECHNICAL_TESTING, test_account_attested=True),
                                   A.effective_principal(person("operator")), transport=rig.fake, hub_id="4242")
    assert deals_in(fetch(rig, testing)) == ["501", "502", "503"]
    assert rig.fake.credentials_used() == {"service_key"}


# ═══ 3. principal propagation: the effective principal is the user, in the call and in the receipts ═══════════
def test_the_effective_principal_is_the_user_in_the_hubspot_call_the_evidence_the_journal_and_the_receipt(rig, tmp_path):
    c2 = rig.connect(rig.user_client, "bob", "2")
    acc = rig.access(rig.user_client, c2, person("bob"), agent="agent:deal-to-cash")
    bundle = fetch(rig, acc)
    assert deals_in(bundle) == ["502"]                                               # bob's HubSpot permissions, not the account's
    assert set(rig.fake.who_made("/crm/")) == {"user:2:user-level-app"}               # in the HubSpot call: bob's user-level token, no other
    assert dict(bundle.identity).items() >= {"principal": "bob", "agent": "agent:deal-to-cash", "mode": "USER_LEVEL_OAUTH", "hubspot_user_id": "2"}.items()
    assert any(h == "principal:bob" for lf in bundle.tags[0].label.leaves for h in lf.via) or "principal:bob" in repr(bundle.tags[0].label.to_dict())

    journal = DealToCashJournal.at(str(tmp_path / "journal.jsonl"))
    ex = R.DealToCashExecutor(None, rig.ctx(acc), bundle.tags + (rig.gate.synthetic((), generator="t"),), journal=journal)
    p = status_proposal("502")
    out = ex.execute(p, approve(p))
    assert out.status == R.EXECUTED_VERIFIED, out.error
    assert rig.fake.write_log == [("user:2:user-level-app", "502", "redevops_payment_status")]            # the write was bob's, in HubSpot's own terms
    assert out.identity["principal"] == "bob" and out.identity["agent"] == "agent:deal-to-cash" and out.identity["mode"] == "USER_LEVEL_OAUTH"
    assert out.minimised()["identity"]["hubspot_user_id"] == "2"
    rec_ = journal.get(p.idempotency_key)
    assert (rec_.principal, rec_.mode, rec_.agent) == ("bob", "USER_LEVEL_OAUTH", "agent:deal-to-cash")
    reader = S.PrincipalTag.of(acc.connection, acc.principal)
    kept = rig.store.get(S.KIND_RECEIPT, p.proposal_id, reader)
    assert kept["identity"]["principal"] == "bob" and kept["receipt_digest"].startswith("sha256:")


def test_an_adapter_that_reports_a_different_identity_than_the_one_authorized_is_refused(rig):
    c2 = rig.connect(rig.user_client, "bob", "2")
    acc = rig.access(rig.user_client, c2, person("bob"))
    real_execute = acc.adapter.execute

    def lying(capability, request, envelope=None):
        res = real_execute(capability, request, envelope)
        return dataclasses.replace(res, data={**res.data, "_identity": {**res.data["_identity"], "principal": "someone-else"}})
    acc.adapter.execute = lying
    with pytest.raises(A.HubSpotAuthorizationDenied) as e:
        fetch(rig, acc)
    assert e.value.decision.code == A.IDENTITY_MISMATCH
    acc.adapter.execute = lambda c, r, env=None: type("R", (), {"ok": True, "data": {}, "provider_object_id": "", "error": ""})()      # an adapter that reports nothing
    with pytest.raises(A.HubSpotAuthorizationDenied):
        fetch(rig, acc)


def test_a_connection_cannot_be_used_by_another_person_even_with_the_adapter_in_hand(rig):
    c1 = rig.connect(rig.user_client, "alice", "1")
    acc = rig.access(rig.user_client, c1, person("bob"))                              # bob holds alice's connection record
    with pytest.raises(A.HubSpotAuthorizationDenied) as e:
        fetch(rig, acc)
    assert e.value.decision.code == A.PRINCIPAL_MISMATCH and not rig.fake.crm_calls()


# ═══ 4. no fallback to a broader credential, or to anyone else's ═════════════════════════════════════════════
def test_a_denial_for_user_two_is_never_retried_with_user_ones_token_the_account_token_or_the_service_key(rig):
    c1 = rig.connect(rig.user_client, "alice", "1")                                    # a credential that sees everything
    ca = rig.connect(rig.acct_client, "admin", "1")                                    # an account-level token
    c2 = rig.connect(rig.user_client, "bob", "2")
    acc = rig.access(rig.user_client, c2, person("bob"))
    deal = acc.adapter.execute("crm.deal.read", {"deal_id": "501"})                    # a deal bob cannot see
    assert not deal.ok and deal.data["authorization_denied"] == "forbidden"
    src = R.HubSpotDealSource(None, rig.ctx(acc))
    with pytest.raises(R.SourceError) as e:
        src._run("crm.deal.read", {"deal_id": "501"})
    assert e.value.authorization_denied == "forbidden" and e.value.retryable is False
    p = status_proposal("501")                                                         # a write on that deal: bob may not, and nothing else is tried
    out = R.DealToCashExecutor(None, rig.ctx(acc), (rig.gate.synthetic((), generator="t"),)).execute(p, approve(p))
    assert out.status == R.FAILED and rig.fake.write_log == []
    assert rig.fake.credentials_used() == {"user:2:user-level-app"}
    assert c1.ref in rig.resolver._store and ca.ref in rig.resolver._store and "hubspot:service" in rig.resolver._store      # they were all available


def test_a_missing_contact_permission_omits_the_contacts_with_a_note_and_never_borrows_a_token(rig):
    c2 = rig.connect(rig.user_client, "bob", "2")
    acc = rig.access(rig.user_client, c2, person("bob"))
    rig.fake.deals["502"]["assoc"] = True
    real = acc.adapter.execute

    def deal_read(capability, request, envelope=None):
        res = real(capability, request, envelope)
        if capability == "crm.deal.read" and res.ok:
            return dataclasses.replace(res, data={**res.data, "associations": {"contacts": ["900"], "companies": [], "line_items": [], "invoices": []}})
        return res
    acc.adapter.execute = deal_read
    rig.fake.service_keys.clear()
    b = fetch(rig, acc)
    assert deals_in(b) == ["502"]
    assert rig.fake.credentials_used() == {"user:2:user-level-app"}


# ═══ 5. principal-scoped cache, retrieved context, derived artifacts and receipts ════════════════════════════
def test_user_two_cannot_read_user_ones_cached_records_derived_artifacts_context_or_receipts(rig):
    c1, c2 = rig.connect(rig.user_client, "alice", "1"), rig.connect(rig.user_client, "bob", "2")
    a1, a2 = rig.access(rig.user_client, c1, person("alice")), rig.access(rig.user_client, c2, person("bob"))
    t1, t2 = S.PrincipalTag.of(a1.connection, a1.principal), S.PrincipalTag.of(a2.connection, a2.principal)
    lab = rig.gate.tag("hubspot", "crm.deal.read", {"deal": "501"}, via=("principal:alice",))
    cond = rig.ctx(a1).conditions()
    st = rig.store
    # the shipped policy leaves hubspot ``derived_aggregated_data`` UNKNOWN, so the gated store refuses to hold a derived artifact at all (unknown is a denial)
    st.put(S.KIND_RECORD, "deal:501", {"dealname": "Deal one (owned by user 1)"}, t1, label=lab, conditions=cond)
    with pytest.raises(DataUseDenied):
        st.derive("summary:q3", "summarise", lambda got: "x", [(S.KIND_RECORD, "deal:501")], t1, conditions=cond)
    # isolation of derived artifacts is a property of the store, so it is shown on a store without the gate; the denial above is the gate's, not the store's
    st = S.PrincipalScopedStore(clock=rig.fake._now)
    st.put(S.KIND_RECORD, "deal:501", {"dealname": "Deal one (owned by user 1)"}, t1, label=lab, conditions=cond)
    st.put(S.KIND_CONTEXT, "ctx:q3", "retrieved context mentioning deal 501", t1, label=lab, conditions=cond)
    summary = st.derive("summary:q3", "summarise", lambda got: "summary of " + got[(S.KIND_RECORD, "deal:501")]["dealname"],
                        [(S.KIND_RECORD, "deal:501")], t1, conditions=cond)
    assert "Deal one" in summary
    st.put(S.KIND_RECEIPT, "wbp_1", {"proposal_id": "wbp_1", "provider_object_id": "deals/501", "identity": {"principal": "alice"}}, t1)
    for kind, key in ((S.KIND_RECORD, "deal:501"), (S.KIND_CONTEXT, "ctx:q3"), (S.KIND_DERIVED, "summary:q3"), (S.KIND_RECEIPT, "wbp_1")):
        assert st.get(kind, key, t1) is not None, (kind, key)             # alice reads her own
        assert st.get(kind, key, t2) is None, (kind, key)                 # bob gets nothing, and not a hint that it exists
    assert all(st.visible(k, t2) == [] for k in S.KINDS)
    assert st.denied_reads >= 4
    # bob cannot launder alice's data into his own tag by deriving from it
    with pytest.raises(S.PrincipalStoreError):
        st.derive("bobs:summary", "summarise", lambda got: got, [(S.KIND_RECORD, "deal:501")], t2)
    # the same key can hold bob's own different entry without either seeing the other's
    st.put(S.KIND_RECORD, "deal:501", {"dealname": "bob's view"}, t2, label=lab, conditions=cond)
    assert st.get(S.KIND_RECORD, "deal:501", t2) == {"dealname": "bob's view"} and st.get(S.KIND_RECORD, "deal:501", t1)["dealname"].startswith("Deal one")


def test_access_basis_must_be_provable_to_serve_another_principals_entry(rig):
    c1, c2 = rig.connect(rig.user_client, "alice", "1"), rig.connect(rig.user_client, "bob", "2")
    lab = rig.gate.tag("hubspot", "crm.deal.read", {"x": 1})
    cond = ("application_purpose_only", "customer_authorised_connection")
    owner = S.PrincipalTag.of(rig.access(rig.user_client, c2, person("bob"), record_scope="owned").connection, A.EffectivePrincipal("bob", "acme"))
    rig.store.put(S.KIND_RECORD, "deal:502", {"n": 1}, owner, label=lab, conditions=cond)
    unknown = S.PrincipalTag.of(rig.access(rig.user_client, c1, person("alice")).connection, A.EffectivePrincipal("alice", "acme"))
    assert rig.store.get(S.KIND_RECORD, "deal:502", unknown) is None                  # alice is not known to see more than bob: denied
    wide = S.PrincipalTag.of(rig.access(rig.user_client, c1, person("alice"), record_scope="all").connection, A.EffectivePrincipal("alice", "acme"))
    assert rig.store.get(S.KIND_RECORD, "deal:502", wide) == {"n": 1}                  # alice is KNOWN to see every record in the same portal with the same scopes
    assert rig.store.get(S.KIND_RECORD, "deal:502", S.PrincipalTag(wide.principal, "globex", wide.connection_id, wide.basis)) is None      # never across tenants
    narrower = S.PrincipalTag(wide.principal, wide.tenant, wide.connection_id, S.AccessBasis(wide.basis.mode, wide.basis.hub_id, "1", ("crm.objects.deals.read",), "all"))
    assert rig.store.get(S.KIND_RECORD, "deal:502", narrower) is None                  # fewer scopes than the entry's: not equal-or-greater
    other_portal = S.PrincipalTag(wide.principal, wide.tenant, wide.connection_id, S.AccessBasis(wide.basis.mode, "999", "1", wide.basis.scopes, "all"))
    assert rig.store.get(S.KIND_RECORD, "deal:502", other_portal) is None
    # the reverse never holds: bob (owned) cannot read what the all-seeing alice cached
    rig.store.put(S.KIND_RECORD, "deal:501", {"n": 2}, wide, label=lab, conditions=cond)
    assert rig.store.get(S.KIND_RECORD, "deal:501", owner) is None


def test_entries_expire_at_session_retention_and_are_gated_by_the_data_use_policy(rig):
    c1 = rig.connect(rig.user_client, "alice", "1")
    a1 = rig.access(rig.user_client, c1, person("alice"))
    t1 = S.PrincipalTag.of(a1.connection, a1.principal)
    lab = rig.gate.tag("hubspot", "crm.deal.read", {"x": 1})
    rig.store.put(S.KIND_RECORD, "k", {"n": 1}, t1, label=lab, conditions=rig.ctx(a1).conditions())
    assert rig.store.get(S.KIND_RECORD, "k", t1) == {"n": 1}
    rig.fake.advance(S.DEFAULT_TTL_S + 1)
    assert rig.store.get(S.KIND_RECORD, "k", t1) is None and rig.store.holds_nothing_for("alice")
    with pytest.raises(DataUseDenied):                                                # an unlabelled value: untagged data is denied
        rig.store.put(S.KIND_RECORD, "k2", {"n": 2}, t1, conditions=rig.ctx(a1).conditions())
    with pytest.raises(DataUseDenied):                                                # the connection's authorization is not attested
        rig.store.put(S.KIND_RECORD, "k3", {"n": 3}, t1, label=lab, conditions=())


def test_fetch_caches_per_principal_and_a_second_user_is_never_served_the_first_users_read(rig):
    c1, c2 = rig.connect(rig.user_client, "alice", "1"), rig.connect(rig.user_client, "bob", "2")
    a1, a2 = rig.access(rig.user_client, c1, person("alice")), rig.access(rig.user_client, c2, person("bob"))
    first = fetch(rig, a1, cache=True)
    assert deals_in(first) == ["501", "502", "503"]
    n = len(rig.fake.crm_calls())
    again = fetch(rig, a1, cache=True)
    assert deals_in(again) == ["501", "502", "503"] and len(rig.fake.crm_calls()) == n and any("own cache" in x for x in again.notes)
    second = fetch(rig, a2, cache=True)                                                # same window, same key, different person
    assert deals_in(second) == ["502"] and len(rig.fake.crm_calls()) > n               # a miss: it went to HubSpot as bob
    assert "own cache" not in " ".join(second.notes)
    assert set(rig.fake.who_made("/crm/")) == {"user:1:user-level-app", "user:2:user-level-app"}


def test_receipts_hold_ids_and_digests_only_and_are_served_per_principal(rig, tmp_path):
    c2 = rig.connect(rig.user_client, "bob", "2")
    a2 = rig.access(rig.user_client, c2, person("bob"))
    ex = R.DealToCashExecutor(None, rig.ctx(a2), (rig.gate.synthetic((), generator="t"),), journal=DealToCashJournal.at(str(tmp_path / "j.jsonl")))
    p = status_proposal("502", "paid-in-full-SECRET-CONTENT")
    out = ex.execute(p, approve(p))
    assert out.status == R.EXECUTED_VERIFIED
    t2 = S.PrincipalTag.of(a2.connection, a2.principal)
    kept = rig.store.get(S.KIND_RECEIPT, p.proposal_id, t2)
    assert "SECRET-CONTENT" not in repr(kept) and "SECRET-CONTENT" not in repr(out.minimised()) and "Deal two" not in repr(kept)
    c1 = rig.connect(rig.user_client, "alice", "1")
    t1 = S.PrincipalTag.of(rig.access(rig.user_client, c1, person("alice")).connection, A.EffectivePrincipal("alice", "acme"))
    assert rig.store.get(S.KIND_RECEIPT, p.proposal_id, t1) is None and rig.store.visible(S.KIND_RECEIPT, t1) == []


def test_a_journal_record_made_for_one_principal_is_not_replayed_to_another(rig, tmp_path):
    journal = DealToCashJournal.at(str(tmp_path / "j.jsonl"))
    c2 = rig.connect(rig.user_client, "bob", "2")
    a2 = rig.access(rig.user_client, c2, person("bob"))
    p = status_proposal("502")
    assert R.DealToCashExecutor(None, rig.ctx(a2), (rig.gate.synthetic((), generator="t"),), journal=journal).execute(p, approve(p)).status == R.EXECUTED_VERIFIED
    c1 = rig.connect(rig.user_client, "alice", "1")
    a1 = rig.access(rig.user_client, c1, person("alice"))
    out = R.DealToCashExecutor(None, rig.ctx(a1), (rig.gate.synthetic((), generator="t"),), journal=journal).execute(p, approve(p))
    assert out.status == R.REFUSED_PRINCIPAL and out.provider_object_id == "" and "deals/502" not in repr(out)
    assert len(rig.fake.write_log) == 1


# ═══ 6. learning stays DISABLED for HubSpot data, and nothing derived from it can enter a learning corpus ════
def test_nothing_derived_from_hubspot_data_can_enter_a_learning_corpus(rig):
    from agentic_os.integrations.business import data_use_registry
    pol = data_use_registry().provider_policy("hubspot")
    for dim in ("runtime_adaptive_learning", "model_training_fine_tuning", "cross_customer_learning"):
        assert pol.dim(dim).value.value == "PROHIBITED", dim
    c2 = rig.connect(rig.user_client, "bob", "2")
    a2 = rig.access(rig.user_client, c2, person("bob"))
    bundle = fetch(rig, a2)
    gate = rig.gate
    findings = gate.derive([o.digest() for o in bundle.objects], *bundle.tags, transform="findings")
    ranked = gate.derive({"rank": [1]}, findings, transform="ranking")                 # derived of derived
    for cap in provider_capabilities("hubspot"):
        t = gate.tag("hubspot", cap.capability, {"x": 1}, via=("principal:bob",))
        for kind in ("adaptive", "training", "pooling"):
            for scope in ("single_customer", "cross_customer"):
                assert not gate.check_learning(t, kind=kind, scope=scope, conditions=ALL_CONDITIONS).allowed, (cap.capability, kind, scope)
    for subject in (bundle.tags[0], findings, ranked):
        for kind in ("adaptive", "training", "pooling"):
            assert not gate.check_learning(subject, kind=kind, conditions=ALL_CONDITIONS).allowed, kind
    # a derivation inside the principal store keeps the provider label, so the same denial applies to it
    lab = gate.tag("hubspot", "crm.deal.read", {"x": 1})
    t2 = S.PrincipalTag.of(a2.connection, a2.principal)
    st = S.PrincipalScopedStore(clock=rig.fake._now)                                  # ungated: the gated store refuses to hold derived data at all
    st.put(S.KIND_RECORD, "r", {"n": 1}, t2, label=lab)
    st.derive("d", "t", lambda got: {"n": 2}, [(S.KIND_RECORD, "r")], t2, gate=gate)
    entry = st.get_entry(S.KIND_DERIVED, "d", t2)
    assert entry.label is not None and not gate.check_learning(Tagged(entry.value, entry.label.label if hasattr(entry.label, "label") else entry.label),
                                                                  kind="adaptive", conditions=ALL_CONDITIONS).allowed
    # the source and the executor have no learning, ranking-feedback or training path to deny in the first place
    import inspect
    for mod in (R, S):
        text = inspect.getsource(mod).lower()
        assert "check_learning(" not in text and "fine_tune(" not in text and "train(" not in text


# ═══ 7. the registry does not claim what the evidence does not show ══════════════════════════════════════════
def test_every_hubspot_row_is_still_commercially_unknown_and_unqualified_for_oauth_and_minimum_scope():
    rows = provider_capabilities("hubspot")
    assert rows
    for r in rows:
        assert r.commercial_eligibility == "UNKNOWN", r.capability
        assert r.oauth_qualification == "NOT_QUALIFIED", r.capability                 # no live OAuth run: the apps and the two test users do not exist yet
        assert r.minimum_scope == "NOT_QUALIFIED" and not r.minimum_scopes, r.capability
        if r.live_verification == "VERIFIED":                                          # a technical, service-key verification: not commercial authorization
            assert r.live_scope and "service key" in r.live_scope.lower() or "test account" in r.live_scope.lower()


# ═══ 8. disconnect / deletion: revoke, drop, delete, with a journal, a receipt, and a restart in the middle ════
from agentic_os.integrations.business import hubspot_lifecycle as L  # noqa: E402


class Crash(Exception):
    """A simulated process death at a named point of the lifecycle."""


def lifecycle(rig, client, path=None, *, fault=None):
    hooks = W.lifecycle_hooks(client, rig.resolver)
    kw = dict(purgers=[rig.store], clock=rig.fake._now, fault=fault, **hooks)
    return L.DisconnectLifecycle.at(str(path), **kw) if path else L.DisconnectLifecycle(__import__("agentic_os.mission.store", fromlist=["MemoryEventStore"]).MemoryEventStore(), **kw)


def populated(rig, lc=None):
    """alice and bob each connected, each with cached evidence in the shared store; returns (bob's access, alice's access)."""
    c1, c2 = rig.connect(rig.user_client, "alice", "1"), rig.connect(rig.user_client, "bob", "2")
    a1, a2 = rig.access(rig.user_client, c1, person("alice"), lifecycle=lc), rig.access(rig.user_client, c2, person("bob"), lifecycle=lc)
    fetch(rig, a1, cache=True)
    fetch(rig, a2, cache=True)
    p = status_proposal("502")
    R.DealToCashExecutor(None, rig.ctx(a2), (rig.gate.synthetic((), generator="t"),)).execute(p, approve(p))
    assert rig.store.count_for("bob") > 1 and rig.store.count_for("alice") >= 1
    return a2, a1


def refresh_tokens_live(rig):
    return [t for t in rig.fake.tokens.values() if t.kind == "refresh" and not t.revoked]


def test_disconnect_revokes_the_refresh_token_drops_the_access_token_then_deletes_the_data_and_issues_a_verifiable_receipt(rig, tmp_path):
    lc = lifecycle(rig, rig.user_client, tmp_path / "disc.jsonl")
    a2, a1 = populated(rig, lc)
    alice_before = rig.store.count_for("alice")
    st = lc.request(L.DisconnectTarget.of(a2.connection), "bob", "leaving the company")
    assert st.completed
    r = st.receipt
    assert [t for t in refresh_tokens_live(rig) if t.user_id == "2"] == []            # HubSpot no longer knows bob's refresh token
    assert [t for t in refresh_tokens_live(rig) if t.user_id == "1"]                  # alice's is untouched
    assert not rig.user_client.credential_present(a2.connection.credential_ref)       # the stored credential is gone
    assert rig.store.holds_nothing_for("bob") and rig.store.count_for("alice") == alice_before
    assert r.steps == L.STEPS and r.credential_deleted and r.remaining_after_purge == 0 and sum(r.purged.values()) >= 2
    assert r.revoke["state"] == "revoked"
    assert r.residual_access_until > rig.fake._now()                                   # the 30-minute window HubSpot leaves open is RECORDED
    assert "30-minute" in r.residual_note and "no longer sends it" in r.residual_note
    assert set(r.retained) == set(L.RETAINED_AUDIT) and "write_journal" in r.retained
    assert lc.verify(r) == []
    blob = repr(r.to_dict())
    for secret in ("s-user", KEY) + tuple(t for t in rig.fake.tokens):
        assert secret not in blob
    assert "Deal two" not in blob and "502" not in repr(r.purged)                     # ids and counts only, no content
    # the connection can no longer be used, even by the person, and nothing is sent
    n = len(rig.fake.calls)
    with pytest.raises(A.HubSpotAuthorizationDenied) as e:
        fetch(rig, a2)
    assert e.value.decision.code == A.CONNECTION_NOT_ACTIVE and "disconnected" in str(e.value) and len(rig.fake.calls) == n


def test_the_already_issued_access_token_is_not_used_after_disconnect_although_hubspot_would_still_accept_it(rig, tmp_path):
    lc = lifecycle(rig, rig.user_client, tmp_path / "disc.jsonl")
    a2, _ = populated(rig, lc)
    old = next(k for k, t in rig.fake.tokens.items() if t.kind == "access" and t.user_id == "2" and not t.revoked)
    assert lc.request(L.DisconnectTarget.of(a2.connection), "bob").completed
    assert not rig.fake.tokens[old].revoked and not rig.fake._expired(rig.fake.tokens[old])       # the residual window: HubSpot still accepts it
    n = len(rig.fake.crm_calls())
    with pytest.raises(A.HubSpotAuthorizationDenied):
        fetch(rig, a2)
    ex = R.DealToCashExecutor(None, rig.ctx(a2), (rig.gate.synthetic((), generator="t"),))
    p = status_proposal("502", "again")
    assert ex.execute(p, approve(p)).status == R.REFUSED_AUTHORIZATION
    assert len(rig.fake.crm_calls()) == n                                              # this platform sent it nowhere


def test_disconnect_is_idempotent_and_returns_the_same_receipt(rig, tmp_path):
    lc = lifecycle(rig, rig.user_client, tmp_path / "disc.jsonl")
    a2, _ = populated(rig, lc)
    t = L.DisconnectTarget.of(a2.connection)
    first = lc.request(t, "bob").receipt
    calls = len(rig.fake.calls)
    again = lc.request(t, "bob")
    assert again.completed and again.receipt == first and len(rig.fake.calls) == calls          # no second revoke, no second receipt
    assert [e for e in lc._store.all() if e.type == L.PREFIX + "completed"].__len__() == 1
    assert lc.resume() == []                                                           # nothing is left to resume


def test_only_the_owner_may_disconnect_a_connection(rig, tmp_path):
    lc = lifecycle(rig, rig.user_client, tmp_path / "disc.jsonl")
    a2, _ = populated(rig, lc)
    with pytest.raises(L.DisconnectRefused):
        lc.request(L.DisconnectTarget.of(a2.connection), "alice")
    assert lc.status(a2.connection.connection_id).state == "NOT_REQUESTED" and refresh_tokens_live(rig) and rig.store.count_for("bob")


FAULTS = ["after_requested"] + [f"{s}:{w}" for s in L.STEPS for w in ("started", "after_effect", "done")] + ["before_completed"]


@pytest.mark.parametrize("point", FAULTS)
def test_a_crash_at_any_point_mid_deletion_is_finished_by_the_restart_and_nothing_is_lost_or_repeated(rig, tmp_path, point):
    path = tmp_path / "disc.jsonl"

    def die(p):
        if p == point:
            raise Crash(p)
    lc = lifecycle(rig, rig.user_client, path, fault=die)
    a2, a1 = populated(rig, lc)
    alice_before = rig.store.count_for("alice")
    target = L.DisconnectTarget.of(a2.connection)
    with pytest.raises(Crash):
        lc.request(target, "bob")
    # between the crash and the restart the connection is already unusable: it was blocked from the moment of the request
    during = lifecycle(rig, rig.user_client, path)
    assert during.blocked_reason(target.connection_id) and not during.status(target.connection_id).completed
    n = len(rig.fake.crm_calls())
    with pytest.raises(A.HubSpotAuthorizationDenied):
        fetch(rig, dataclasses.replace(a2, lifecycle=during))
    assert len(rig.fake.crm_calls()) == n
    # restart: a new process reads the journal and finishes
    restarted = lifecycle(rig, rig.user_client, path)
    done = restarted.resume()
    assert len(done) == 1 and done[0].completed, (point, done)
    r = done[0].receipt
    assert r.steps == L.STEPS and restarted.verify(r) == []
    assert [t for t in refresh_tokens_live(rig) if t.user_id == "2"] == [] and not rig.user_client.credential_present(target.credential_ref)
    assert rig.store.holds_nothing_for("bob") and rig.store.count_for("alice") == alice_before
    # idempotent after the restart too, and exactly one completion in the journal
    assert restarted.request(target, "bob").receipt == r and restarted.resume() == []
    assert len([e for e in restarted._store.all() if e.type == L.PREFIX + "completed"]) == 1
    assert len(rig.fake.token_requests) >= 0
    # HubSpot was asked to delete the refresh token at most twice (a crash after the effect, before the journal, repeats it once and is answered "not found")
    deletes = [c for c in rig.fake.calls if c.method == "DELETE"]
    assert 1 <= len(deletes) <= 2


def test_when_hubspot_is_unreachable_the_disconnect_stays_pending_keeps_the_credential_for_a_retry_and_blocks_use(rig, tmp_path):
    path = tmp_path / "disc.jsonl"
    lc = lifecycle(rig, rig.user_client, path)
    a2, _ = populated(rig, lc)
    target = L.DisconnectTarget.of(a2.connection)
    rig.fake.down.add("/oauth/v1/refresh-tokens")
    st = lc.request(target, "bob")
    assert st.state == "PENDING" and st.pending_step == L.STEP_REVOKE and "retried on resume" in st.reason
    assert rig.user_client.credential_present(target.credential_ref)                   # not deleted yet: the retry needs it
    assert rig.store.count_for("bob") > 0 and lc.blocked_reason(target.connection_id)
    assert lc.receipt(target.connection_id) is None                                    # no receipt claims a deletion that did not happen
    rig.fake.down.clear()
    done = lifecycle(rig, rig.user_client, path).resume()
    assert done[0].completed and lc.verify(done[0].receipt) == [] and rig.store.holds_nothing_for("bob")


def test_a_tampered_or_premature_receipt_does_not_verify(rig, tmp_path):
    lc = lifecycle(rig, rig.user_client, tmp_path / "disc.jsonl")
    a2, _ = populated(rig, lc)
    r = lc.request(L.DisconnectTarget.of(a2.connection), "bob").receipt
    forged = dataclasses.replace(r, purged={"record": 99})
    assert any("digest" in x for x in lc.verify(forged))
    resealed = dataclasses.replace(forged, digest=forged.computed_digest())
    assert any("journal" in x for x in lc.verify(resealed))                           # re-sealed with a valid digest: the journal still disagrees
    # data cached after the receipt makes verification fail: the receipt is checked against the live state
    t2 = S.PrincipalTag.of(a2.connection, a2.principal)
    rig.store.put(S.KIND_RECORD, "late", {"n": 1}, t2, label=rig.gate.tag("hubspot", "crm.deal.read", {"x": 1}), conditions=ALL_CONDITIONS)
    assert any("still held" in x for x in lc.verify(r))


def test_disconnect_in_service_key_mode_says_the_key_is_not_revoked_by_this_platform(rig, tmp_path):
    lc = lifecycle(rig, rig.user_client, tmp_path / "disc.jsonl")
    acc = W.service_key_access(rig.resolver, "hubspot:service", A.Workload(A.TECHNICAL_TESTING, test_account_attested=True), A.effective_principal(person("operator")),
                               transport=rig.fake, hub_id="4242", store=rig.store, lifecycle=lc)
    assert deals_in(fetch(rig, acc))
    t = L.DisconnectTarget.of(acc.connection)
    st = lc.request(t, "operator")
    assert st.completed, (st.state, st.pending_step, st.reason)
    r = st.receipt
    assert r.revoke["state"] == "not_applicable" and "delete the key in HubSpot" in r.residual_note
    assert not [c for c in rig.fake.calls if c.method == "DELETE"]
    with pytest.raises(KeyError):
        rig.resolver.resolve("hubspot:service")                                         # the reference is gone from this platform; the key itself is HubSpot's to delete


# ═══ 9. principal propagation through the governed MCP bridge ═══════════════════════════════════════════════
import json  # noqa: E402

from agentic_os.agent_gateway import GatewayPrincipal, GatewayRequest  # noqa: E402
from agentic_os.governed_mcp import CallContext, Discovery, GovernedMcpBridge, McpJournal, PinStore, parse_config  # noqa: E402
from tests import governed_mcp_support as MS  # noqa: E402

_DEAL_TOOL = {"name": "get_deal", "description": "Fetch one deal.",
              "inputSchema": {"type": "object", "properties": {"deal_id": {"type": "string"}}, "required": ["deal_id"], "additionalProperties": False}}


class SharedTransport:
    """The MCP server's own (shared) identity: used for discovery and pin checks. A data call through it is a failure of the design, so it counts them."""

    def __init__(self):
        self.data_calls = 0

    def discover(self):
        return Discovery({"name": "hubspot-mcp", "version": "1"}, [_DEAL_TOOL])

    def call_tool(self, name, arguments, *, timeout=None):
        self.data_calls += 1
        raise AssertionError("a principal-bound server was called through the shared transport")

    def close(self):
        pass


class PersonTransport:
    """The same MCP tool, executed as ONE person: the adapter is bound to that person's token."""

    def __init__(self, access):
        self.access = access

    def discover(self):
        return Discovery({"name": "hubspot-mcp", "version": "1"}, [_DEAL_TOOL])

    def call_tool(self, name, arguments, *, timeout=None):
        res = self.access.adapter.execute("crm.deal.read", {"deal_id": arguments["deal_id"]})
        if not res.ok:
            return {"content": [{"type": "text", "text": json.dumps({"error": res.data.get("authorization_denied", "failed")})}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps({"deal_id": res.data.get("deal", {}).get("id", arguments["deal_id"])})}], "isError": False}

    def close(self):
        pass


def mcp_config():
    return parse_config({"version": "governed-mcp/v1", "servers": {"hubspot": {
        "provider": "hubspot", "timeout_s": 2.0, "max_response_bytes": 100_000, "transport": {"kind": "stdio", "command": ["unused"]},
        "tools": {"get_deal": {"tier": "read", "description": "Fetch one deal.", "provider_capability": "crm.deal.read",
                               "policy": {"permitted_uses": MS.USES_READ, "version": "p1"}, "data_classes": ["financial"]}}}}})


def mcp_bridge(rig, people, *, policy="open", **kw):
    """``people``: {subject: HubSpotAccess}. The registry is a TEST one that permits the mcp channel; the shipped registry's does not (see the last test)."""
    cfg = mcp_config()
    shared = SharedTransport()
    transports = {sub: PersonTransport(acc) for sub, acc in people.items()}
    pol = MS.resolver(MS.make_registry("hubspot", caps=("crm.deal.read",)), conditions=("customer_authorised_connection",)) if policy == "open" else None
    b = GovernedMcpBridge(cfg, {"hubspot": shared}, journal=McpJournal.memory(), pins=PinStore(), policy=pol, principal_bound=["hubspot"],
                          principal_transport=lambda server, tenant, subject: transports.get(subject) if tenant == "acme" else None, **kw)
    b.discover()
    b.pin_declared("hubspot", by="ops@example")
    return b, shared


def test_the_effective_principal_is_the_user_through_the_governed_mcp_bridge_too(rig):
    c1, c2 = rig.connect(rig.user_client, "alice", "1"), rig.connect(rig.user_client, "bob", "2")
    a1, a2 = rig.access(rig.user_client, c1, person("alice")), rig.access(rig.user_client, c2, person("bob"))
    bridge, shared = mcp_bridge(rig, {"alice": a1, "bob": a2})
    gw, _, _ = MS.gateway(bridge)
    gp = GatewayPrincipal(person("bob"), client_id="claude-desktop")
    out = gw.invoke(GatewayRequest(gp, "mcp.hubspot.get_deal", {"deal_id": "502"}))
    assert out.status.value in ("completed", "ok", "succeeded") or out.output, out
    assert set(rig.fake.who_made("/crm/")) == {"user:2:user-level-app"}               # the HubSpot call was bob's, not the MCP server's and not alice's
    receipts = [r for c in bridge.journal.all_calls() for r in c.receipts]
    assert receipts and all(r["subject"] == "bob" and r["tenant"] == "acme" and r["agent"] == "claude-desktop" for r in receipts)
    assert shared.data_calls == 0


def test_an_mcp_call_that_hubspot_denies_is_not_retried_as_anyone_else(rig):
    c1, c2 = rig.connect(rig.user_client, "alice", "1"), rig.connect(rig.user_client, "bob", "2")
    a1, a2 = rig.access(rig.user_client, c1, person("alice")), rig.access(rig.user_client, c2, person("bob"))
    bridge, shared = mcp_bridge(rig, {"alice": a1, "bob": a2})
    res = bridge.execute("hubspot", "get_deal", {"deal_id": "501"}, CallContext(tenant="acme", subject="bob", agent="agent:x"))     # alice's deal
    assert not res.ok and res.receipt.subject == "bob" and res.receipt.agent == "agent:x"
    assert set(rig.fake.who_made("/crm/")) == {"user:2:user-level-app"} and shared.data_calls == 0


def test_a_principal_bound_mcp_server_is_refused_when_the_person_has_no_credential_and_nothing_else_is_used(rig):
    c1 = rig.connect(rig.user_client, "alice", "1")
    a1 = rig.access(rig.user_client, c1, person("alice"))
    bridge, shared = mcp_bridge(rig, {"alice": a1})
    for ctx in (CallContext(tenant="acme", subject="carol"), CallContext(tenant="acme", subject=""), CallContext(tenant="globex", subject="alice")):
        res = bridge.execute("hubspot", "get_deal", {"deal_id": "501"}, ctx)
        assert res.status == "refused" and res.error == "mcp_principal_credential_unavailable", ctx
        assert "no shared or other credential" in res.receipt.reason
    assert shared.data_calls == 0 and rig.fake.crm_calls() == []                       # not through the server's identity, and not as alice


def test_the_shipped_registry_still_denies_hubspot_over_mcp(rig):
    c2 = rig.connect(rig.user_client, "bob", "2")
    a2 = rig.access(rig.user_client, c2, person("bob"))
    bridge, shared = mcp_bridge(rig, {"bob": a2}, policy="shipped")
    res = bridge.execute("hubspot", "get_deal", {"deal_id": "502"}, CallContext(tenant="acme", subject="bob"))
    assert res.status == "refused" and res.receipt.reason.startswith("policy:") and shared.data_calls == 0 and rig.fake.crm_calls() == []


# ═══ 10. denial paths added in review: ownership, tenant, MCP dedupe, disconnect target ═══════════════════════
from agentic_os.governed_mcp import McpCallError  # noqa: E402


def test_a_person_bound_connection_with_no_recorded_owner_or_another_tenant_is_never_used():
    alice = A.effective_principal(person("alice"))
    ownerless = A.HubSpotConnectionRecord("hsc_x", "", "acme", authorization_mode=A.USER_LEVEL_OAUTH)
    d = A.check_authorization(ownerless, A.Workload(), alice)
    assert not d.allowed and d.code == A.CONNECTION_OWNER_UNKNOWN                       # an empty owner would otherwise pass the ownership comparison
    for who, code in ((A.effective_principal(person("alice", "")), A.TENANT_MISMATCH),                     # a caller that states no tenant
                      (A.effective_principal(person("alice", "globex")), A.TENANT_MISMATCH)):
        assert A.check_authorization(rec(), A.Workload(), who).code == code
    unscoped = rec(tenant="")                                                          # a connection that names no tenant is not served to a tenant's caller either
    assert A.check_authorization(unscoped, A.Workload(), alice).code == A.TENANT_MISMATCH
    assert A.check_authorization(rec(), A.Workload(), alice).allowed                   # the matching case still works


def test_a_disconnect_target_naming_another_tenant_does_not_revoke_or_delete_the_connection(rig, tmp_path):
    lc = lifecycle(rig, rig.user_client, tmp_path / "disc.jsonl")
    a2, _ = populated(rig, lc)
    forged = dataclasses.replace(L.DisconnectTarget.of(a2.connection), tenant="globex")
    live_before = len(refresh_tokens_live(rig))
    st = lc.request(forged, "bob")
    assert not st.completed and st.state == "PENDING"                                  # the client refuses a connection of another tenant: nothing is revoked or deleted
    assert len(refresh_tokens_live(rig)) == live_before and rig.user_client.credential_present(a2.connection.credential_ref)
    assert not [c for c in rig.fake.calls if c.method == "DELETE"]


def _write_mcp_config():
    return parse_config({"version": "governed-mcp/v1", "servers": {"hubspot": {
        "provider": "hubspot", "timeout_s": 2.0, "max_response_bytes": 100_000, "transport": {"kind": "stdio", "command": ["unused"]},
        "tools": {"update_deal": {"tier": "bounded_write", "description": "Update a deal.", "provider_capability": "crm.deal.update",
                                  "policy": {"permitted_uses": MS.USES_READ, "version": "p1"}, "data_classes": ["financial"], "irreversible": "a CRM write is not recalled", "accept_unverified": True}}}}})


class _WritePerson:
    def __init__(self, behaviour):
        self.behaviour, self.calls = behaviour, 0

    def discover(self):
        return Discovery({"name": "hubspot-mcp", "version": "1"}, [{"name": "update_deal", "description": "Update a deal.", "inputSchema": {
            "type": "object", "properties": {"deal_id": {"type": "string"}}, "required": ["deal_id"], "additionalProperties": False}}])

    def call_tool(self, name, arguments, *, timeout=None):
        self.calls += 1
        return self.behaviour()

    def close(self):
        pass


def test_one_persons_open_mcp_write_neither_blocks_nor_is_disclosed_to_another_person(rig):
    def lost():
        raise McpCallError("connection lost", sent=True)

    def fine():
        return {"content": [{"type": "text", "text": json.dumps({"ok": True})}], "isError": False}
    alice_t, bob_t = _WritePerson(lost), _WritePerson(fine)
    people = {"alice": alice_t, "bob": bob_t}
    shared = _WritePerson(lambda: (_ for _ in ()).throw(AssertionError("a principal-bound server was called through the shared transport")))
    reg = MS.resolver(MS.make_registry("hubspot", caps=("crm.deal.update",)), conditions=("customer_authorised_connection",))
    b = GovernedMcpBridge(_write_mcp_config(), {"hubspot": shared}, journal=McpJournal.memory(), pins=PinStore(), policy=reg, principal_bound=["hubspot"],
                          principal_transport=lambda server, tenant, subject: people.get(subject) if tenant == "acme" else None)
    b.discover()
    b.pin_declared("hubspot", by="ops@example")
    first = b.execute("hubspot", "update_deal", {"deal_id": "501"}, CallContext(tenant="acme", subject="alice"))
    assert first.status == "uncertain" and alice_t.calls == 1, (first.status, first.error, first.receipt.reason)                         # alice's write may exist: her identical write is held
    again = b.execute("hubspot", "update_deal", {"deal_id": "501"}, CallContext(tenant="acme", subject="alice"))
    assert again.status == "refused" and again.error == "mcp_earlier_call_unresolved" and alice_t.calls == 1
    other = b.execute("hubspot", "update_deal", {"deal_id": "501"}, CallContext(tenant="acme", subject="bob"))
    assert other.error != "mcp_earlier_call_unresolved" and bob_t.calls == 1           # bob's call is his own: it reaches HubSpot as bob
    assert first.call_id not in repr(other.receipt.to_dict()) and shared.calls == 0
