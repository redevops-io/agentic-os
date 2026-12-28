"""Live wiring for the Stripe payout and QuickBooks Online providers: the env resolver, the connectors adapter factory
(QuickBooks builder, token file, bootstrap seed), the agentic-os IntegrationProvider pair, and the hosted OAuth flow
(Basic client authentication, ``realmId`` forwarding, write-through of a rotated token).

Offline: the provider HTTP is the synthetic fakes. Nothing here reached Intuit or Stripe.
Tests that need ``redevops_connectors`` with a QuickBooks adapter skip when the installed release lacks it
(set PYTHONPATH to a connectors checkout that has it, or REDEVOPS_CONNECTORS_SRC).
"""
from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass

import pytest

from agentic_os.integration import IntegrationError, IntegrationErrorCode
from agentic_os.integration.providers import quickbooks_core as qc
from agentic_os.integration.providers.quickbooks_fake import FakeQuickBooks
from agentic_os.integrations.connect import ConnectOutcome, HostedConnectSession
from agentic_os.integrations.hosted_oauth import (
    HostedConnect, KNOWN_OAUTH, _AliasResolver, _BrokerResolver, clean_forwarded, oauth_apps_from_env,
)
from agentic_os.integrations.live import (
    EnvSecretResolver, PROVIDER_TOKEN_ENV, _quickbooks_builder, live_reconciliation_providers,
)
from tests._stripe_qbo_fakes import fixture_stripe

ACCOUNTS = {"QUICKBOOKS_ACCOUNT_BANK": "35", "QUICKBOOKS_ACCOUNT_CLEARING": "36", "QUICKBOOKS_ACCOUNT_FEES": "80",
            "QUICKBOOKS_ACCOUNT_REFUNDS": "81", "QUICKBOOKS_ACCOUNT_DISPUTE_HOLD": "82", "QUICKBOOKS_ACCOUNT_ADJUSTMENT": "83"}


def _env(fake, path, **extra):
    e = {"QUICKBOOKS_REALM_ID": fake.realm, "QUICKBOOKS_ENVIRONMENT": fake.env, "QUICKBOOKS_CLIENT_ID": fake.client_id,
         "QUICKBOOKS_CLIENT_SECRET": fake.client_secret, "QUICKBOOKS_REFRESH_TOKEN": "FIXTURE-REFRESH-TOKEN-0",
         "QUICKBOOKS_TOKEN_STORE_PATH": str(path), **ACCOUNTS}
    e.update(extra)
    return e


# ── env resolver ────────────────────────────────────────────────────────────────────────────────────────
def test_env_resolver_gives_quickbooks_a_bootstrap_token_and_a_client_secret_never_an_access_token():
    r = EnvSecretResolver(env={"QUICKBOOKS_REFRESH_TOKEN": "R", "QUICKBOOKS_REALM_ID": "123", "QUICKBOOKS_CLIENT_SECRET": "S"})
    assert r.resolve("quickbooks:token") == {"refresh_token": "R", "realm_id": "123"}
    assert r.resolve("quickbooks:client") == {"client_secret": "S"}
    assert "quickbooks" in PROVIDER_TOKEN_ENV
    with pytest.raises(KeyError, match="QUICKBOOKS_REFRESH_TOKEN"):
        EnvSecretResolver(env={}).resolve("quickbooks:token")
    with pytest.raises(KeyError, match="QUICKBOOKS_CLIENT_SECRET"):
        EnvSecretResolver(env={}).resolve("quickbooks:client")


# ── the agentic-os provider pair ────────────────────────────────────────────────────────────────────────
def _router(fake_qbo, fake_stripe):
    def request(method, url, headers, body):
        if "stripe.com" in url:
            return fake_stripe(method, url, headers, body)
        if "oauth.platform.intuit.com" in url:
            return fake_qbo.token(url, headers, body)
        return fake_qbo(method, url, headers, body)
    return request


def test_live_reconciliation_providers_builds_the_pair_from_env_and_denies_writes_by_default(tmp_path):
    fq, fs = FakeQuickBooks(), fixture_stripe()
    env = _env(fq, tmp_path / "t" / "qbo.json", STRIPE_API_KEY="rk_test_FIXTURE_KEY_0001-DO-NOT-STORE")
    stripe, qbo = live_reconciliation_providers(env=env, request=_router(fq, fs))
    assert stripe.health().healthy and qbo.health().healthy
    assert stripe.read_object("payout", "po_FX0001").normalized_fields["amount"] == 14808
    from tests.test_integration_quickbooks import _fields, _seed_fixture_invoices
    _seed_fixture_invoices(fq)
    with pytest.raises(IntegrationError) as e:
        qbo.create_object("journal_entry", _fields())
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED and fq.posts == []
    mode = stat.S_IMODE(os.stat(tmp_path / "t" / "qbo.json").st_mode)
    assert mode == 0o600                                              # the rotated refresh token is owner-only


def test_live_reconciliation_providers_refuses_a_full_secret_key(tmp_path):
    fq = FakeQuickBooks()
    with pytest.raises(IntegrationError) as e:
        live_reconciliation_providers(env=_env(fq, tmp_path / "q.json", STRIPE_API_KEY="sk_test_FIXTURE_KEY_0002-DO-NOT-STORE"),
                                      request=_router(fq, fixture_stripe()))
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED


def test_invoice_refs_reach_the_stripe_lines(tmp_path):
    fq, fs = FakeQuickBooks(), fixture_stripe()
    stripe, _ = live_reconciliation_providers(env=_env(fq, tmp_path / "q.json", STRIPE_API_KEY="rk_test_FIXTURE_KEY_0001-DO-NOT-STORE"),
                                              invoice_refs={"re_FX0001": "1001", "du_FX0001": "1003"}, request=_router(fq, fs))
    by = {o.normalized_fields["id"]: o.normalized_fields for o in stripe.search_objects("balance_transaction", {"payout": "po_FX0001"})}
    assert by["txn_FX0004"]["invoice_ref"] == "1001" and by["txn_FX0005"]["invoice_ref"] == "1003"
    assert "invoice_ref" not in by["txn_FX0001"]


# ── the connectors adapter factory ──────────────────────────────────────────────────────────────────────
def _connectors():
    src = os.environ.get("REDEVOPS_CONNECTORS_SRC")
    if src and src not in sys.path:
        sys.path.insert(0, src)
    pytest.importorskip("redevops_connectors")
    try:
        from redevops_connectors.providers import QuickBooksAdapter  # noqa: F401
    except ImportError:
        pytest.skip("the installed redevops-connectors has no QuickBooks adapter")


class _FakeTransport:
    """connectors ``Transport`` over the synthetic QuickBooks fake."""

    def __init__(self, fake):
        self.fake = fake

    def request(self, method, url, *, headers=None, body=None, timeout=30.0):
        import json
        from redevops_connectors import Response
        if "oauth.platform.intuit.com" in url:
            st, obj = self.fake.token(url, headers or {}, body or b"")
        else:
            st, obj = self.fake(method, url, headers or {}, body)
        text = qc.dumps_exact(obj).decode() if obj is not None else ""
        return Response(status=st, text=text, json=json.loads(text) if text else None)


def test_quickbooks_builder_seeds_from_the_resolver_once_then_the_owner_only_file_is_the_source(tmp_path):
    _connectors()
    fake = FakeQuickBooks()
    path = tmp_path / "qbo" / "token.json"
    env = _env(fake, path)
    resolver = EnvSecretResolver(env=env)
    build = _quickbooks_builder(_FakeTransport(fake), resolver, lambda p: f"{p}:token", env=env)
    assert build is not None
    ad = build()
    assert ad.health().healthy and fake.refresh_count == 1
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    # a second process: the env still holds the OLD bootstrap token, which Intuit now refuses; the file wins
    ad2 = build()
    assert ad2.health().healthy and fake.refresh_count == 1           # the access token on file was still valid
    import json
    rec = json.loads(path.read_text())
    assert rec["refresh_token"] == "FIXTURE-REFRESH-TOKEN-1" and rec["realm_id"] == fake.realm


def test_quickbooks_builder_without_valid_accounts_is_read_only(tmp_path):
    _connectors()
    fake = FakeQuickBooks()
    env = _env(fake, tmp_path / "t.json")
    env.pop("QUICKBOOKS_ACCOUNT_DISPUTE_HOLD")
    ad = _quickbooks_builder(_FakeTransport(fake), EnvSecretResolver(env=env), lambda p: f"{p}:token", env=env)()
    r = ad.execute("accounting.journal_entry.create", {"payout": "po_X1", "amount": 1, "currency": "usd", "components": []},
                   envelope=object())
    assert not r.ok and "no account mapping" in r.error and fake.posts == []


def test_default_adapter_factory_registers_quickbooks_when_the_release_has_it(tmp_path):
    _connectors()
    from agentic_os.integrations.live import default_adapter_factory
    b = default_adapter_factory(EnvSecretResolver(env=_env(FakeQuickBooks(), tmp_path / "t.json")))
    assert "quickbooks" in b and "stripe" in b


# ── hosted OAuth ────────────────────────────────────────────────────────────────────────────────────────
def test_quickbooks_is_a_known_hosted_app_with_basic_auth_and_realm_forwarding():
    spec = KNOWN_OAUTH["quickbooks"]
    assert spec["authorize_url"] == "https://appcenter.intuit.com/connect/oauth2"
    assert spec["token_url"] == "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
    assert spec["scopes"] == ("com.intuit.quickbooks.accounting",)
    apps = oauth_apps_from_env("https://demo.example", env={"QUICKBOOKS_CLIENT_ID": "i", "QUICKBOOKS_CLIENT_SECRET": "s"})
    a = apps["quickbooks"]
    assert a.client_auth == "basic" and a.forward_params == ("realmId",)
    assert a.redirect_uri == "https://demo.example/api/apps/connect/callback"
    assert all(apps[p].client_auth == "post" for p in apps if p != "quickbooks")


def test_only_well_formed_allow_listed_redirect_params_are_forwarded():
    assert clean_forwarded({"realmId": "9130350000000001", "evil": "x", "code": "c"}) == {"realmId": "9130350000000001"}
    for bad in ("12 34", "abc", "1" * 30, "123;drop", "", None):
        assert clean_forwarded({"realmId": bad}) == {}


class _Session:
    def __init__(self, provider):
        self.provider, self.seen = provider, "unset"

    def start(self):
        return {"authorize_url": "https://x/authorize", "state": f"S-{self.provider}"}

    def complete(self, code, state, extra=None):
        self.seen = extra
        return ConnectOutcome(self.provider, "VERIFIED_READ", True, credential_ref="ref-1")


def _hc(forward):
    sessions = {}

    def factory(p):
        sessions[p] = _Session(p)
        return sessions[p]
    return HostedConnect(session_factory=factory, providers=("quickbooks", "slack"), broker=None, _forward=forward), sessions


def test_callback_forwards_realm_only_to_a_provider_that_asked_for_it():
    hc, sessions = _hc({"quickbooks": ("realmId",)})
    hc.start("quickbooks"), hc.start("slack")
    assert hc.callback("c", "S-quickbooks", {"realmId": "9130", "junk": "x"}).connected
    assert sessions["quickbooks"].seen == {"realmId": "9130"}
    hc.callback("c", "S-slack", {"realmId": "9130"})
    assert sessions["slack"].seen is None                                           # never offered to another provider
    hc.start("quickbooks")
    hc.callback("c", "S-quickbooks", {"realmId": "not-a-number"})
    assert sessions["quickbooks"].seen is None                                      # a malformed realm is dropped


@dataclass(frozen=True)
class _Grant:
    access_token: str = "A"
    refresh_token: str = "R"
    scopes: tuple = ()
    account_ref: str = ""


class _Flow:
    def authorize_url(self, *, state):
        return f"https://x?state={state}"

    def exchange_code(self, code):
        return _Grant()


class _Broker:
    def __init__(self):
        self.stored = []

        class R:
            def resolve(_s, ref):
                return {"access_token": "A"}
        self.resolver = R()

    def store(self, provider, grant):
        self.stored.append(grant)
        return "ref-1"


def test_hosted_session_records_the_realm_as_the_grants_account_ref():
    b = _Broker()
    s = HostedConnectSession(provider="quickbooks", flow=_Flow(), broker=b, build_adapter=lambda r, res: object(),
                             verify=lambda adapter, **kw: None, state_factory=lambda: "S")
    st = s.start()
    try:
        s.complete("c", st["state"], extra={"realmId": "9130350000000001"})
    except Exception:                                  # verify is a stub; the stored grant is what matters here
        pass
    assert b.stored and b.stored[0].account_ref == "9130350000000001"


def test_a_realm_does_not_override_an_account_ref_the_provider_already_returned():
    b = _Broker()
    b.stored = []

    class F(_Flow):
        def exchange_code(self, code):
            return _Grant(account_ref="from-provider")
    s = HostedConnectSession(provider="quickbooks", flow=F(), broker=b, build_adapter=lambda r, res: object(),
                             verify=lambda adapter, **kw: None, state_factory=lambda: "S")
    st = s.start()
    try:
        s.complete("c", st["state"], extra={"realmId": "9130350000000001"})
    except Exception:
        pass
    assert b.stored[0].account_ref == "from-provider"


def test_resolvers_serve_the_client_secret_and_write_a_rotated_token_through():
    class Inner:
        def __init__(self):
            self.m = {"ref-1": {"refresh_token": "R1"}}

        def resolve(self, ref):
            return self.m[ref]

        def put(self, ref, material):
            self.m[ref] = dict(material)
    inner = Inner()
    al = _AliasResolver(inner, {"quickbooks:token": "ref-1"}, {"quickbooks:client": {"client_secret": "S"}})
    assert al.resolve("quickbooks:client") == {"client_secret": "S"} and al.resolve("quickbooks:token")["refresh_token"] == "R1"
    al.put("quickbooks:token", {"refresh_token": "R2"})
    assert inner.m["ref-1"]["refresh_token"] == "R2"

    class Broker:
        resolver = inner
    br = _BrokerResolver(Broker(), {"quickbooks": "ref-1"}, {"quickbooks": "S"})
    assert br.resolve("quickbooks:client") == {"client_secret": "S"}
    br.put("quickbooks:token", {"refresh_token": "R3"})
    assert inner.m["ref-1"]["refresh_token"] == "R3"
    with pytest.raises(OSError):
        _AliasResolver(object(), {}, {}).put("x:token", {})
    with pytest.raises(KeyError):
        _BrokerResolver(Broker(), {}, {}).resolve("quickbooks:token")


def test_hosted_from_env_builds_a_quickbooks_consent_link_and_forwards_the_realm():
    _connectors()
    from agentic_os.integrations.hosted_oauth import HostedConnect as HC
    hc = HC.from_env("https://demo.example", env={"QUICKBOOKS_CLIENT_ID": "FIXTURE-CLIENT-ID", "QUICKBOOKS_CLIENT_SECRET": "FIXTURE-CLIENT-SECRET"})
    assert hc.available("quickbooks") and hc._forward == {"quickbooks": ("realmId",)}
    started = hc.start("quickbooks")
    url = started["authorize_url"]
    assert url.startswith("https://appcenter.intuit.com/connect/oauth2?") and "com.intuit.quickbooks.accounting" in url
    assert "response_type=code" in url and "FIXTURE-CLIENT-SECRET" not in url and started["state"] in url
    assert hc.resolver().resolve("quickbooks:client") == {"client_secret": "FIXTURE-CLIENT-SECRET"}
