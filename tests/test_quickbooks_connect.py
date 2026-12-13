"""The QuickBooks SANDBOX connect step, offline: browser consent through the existing loopback connect, durable token storage before
anything else touches it, sandbox-only CompanyInfo, account discovery/creation as non-secret configuration, and the order in which a
rotated refresh token is persisted. The "browser" is a function that calls the loopback callback; Intuit is the synthetic
:class:`FakeQuickBooks`. Nothing here reached Intuit: this is fixture-tested, not live-verified.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import urllib.parse
import urllib.request

import pytest

pytest.importorskip("redevops_connectors", reason="optional extra: agentic-os[connectors]")
try:
    from redevops_connectors.providers import QuickBooksOAuthFlow  # noqa: F401
except ImportError:                                                     # an older connectors release
    pytest.skip("installed redevops-connectors has no QuickBooksOAuthFlow", allow_module_level=True)

from redevops_connectors.transport import Response  # noqa: E402

from agentic_os.integration.providers import quickbooks_core as qc  # noqa: E402
from agentic_os.integration.providers import quickbooks_seed as qs  # noqa: E402
from agentic_os.integration.providers.quickbooks import QuickBooksIntegrationProvider  # noqa: E402
from agentic_os.integration.providers.quickbooks_fake import FakeQuickBooks  # noqa: E402
from agentic_os.integrations import quickbooks_connect as qcn  # noqa: E402
from agentic_os.integrations.quickbooks_connect import REDIRECT_URI, connect_quickbooks, preflight_authorize  # noqa: E402


@pytest.fixture(autouse=True)
def _no_network_preflight(monkeypatch):
    """The authorization-URL preflight must never reach Intuit from a test: the default probe answers 'accepted'."""
    monkeypatch.setattr(qcn, "default_probe", lambda url: (302, "https://accounts.intuit.com/login", ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class IntuitTransport:
    """Transport for the authorization-code exchange (Basic client auth required), backed by the fake's token store."""

    def __init__(self, fq: FakeQuickBooks):
        self.fq, self.calls = fq, []

    def request(self, method, url, *, headers=None, body=None, timeout=30.0):
        self.calls.append((method, url))
        assert url == qc.TOKEN_URL and (headers or {}).get("Authorization", "").startswith("Basic ")
        form = dict(urllib.parse.parse_qsl((body or b"").decode()))
        assert form["grant_type"] == "authorization_code" and "client_secret" not in form
        self.fq.refresh_count += 1
        self.fq.valid_refresh = f"FIXTURE-REFRESH-TOKEN-{self.fq.refresh_count}"
        access = f"FIXTURE-ACCESS-TOKEN-{self.fq.refresh_count}"
        self.fq.valid_access.add(access)
        data = {"token_type": "bearer", "access_token": access, "refresh_token": self.fq.valid_refresh, "expires_in": 3600,
                "x_refresh_token_expires_in": 8640000}
        return Response(status=200, text=json.dumps(data), json=data)


def _world(tmp_path, *, chart=True, **extra):
    fq = FakeQuickBooks()
    if chart:
        fq.entities["Account"] = {"84": {"Id": "84", "Name": "Accounts Receivable (A/R)", "AccountType": "Accounts Receivable", "SyncToken": "0"},
                                  "79": {"Id": "79", "Name": "Services", "AccountType": "Income", "SyncToken": "0"},
                                  "35": {"Id": "35", "Name": "Checking", "AccountType": "Bank", "SyncToken": "0"}}
    env = {"INTUIT_CLIENT_ID": fq.client_id, "INTUIT_CLIENT_SECRET": fq.client_secret, "QUICKBOOKS_ENVIRONMENT": "sandbox",
           "QUICKBOOKS_CONFIG_PATH": str(tmp_path / "cfg" / "config.json"), "QUICKBOOKS_TOKEN_STORE_PATH": str(tmp_path / "cfg" / "token.json"),
           **extra}

    def request(method, url, headers, body):
        return fq.token(url, headers, body or b"") if url == qc.TOKEN_URL else fq(method, url, headers, body)
    port = _free_port()
    seen = {}

    def browser(url):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        seen["authorize"] = url
        assert q["client_id"] == fq.client_id and q["scope"] == "com.intuit.quickbooks.accounting" and q["state"]
        assert q["redirect_uri"] == f"http://localhost:{port}/callback"
        cb = f"http://localhost:{port}/callback?" + urllib.parse.urlencode({"code": "AUTHCODE", "state": q["state"], "realmId": fq.realm})
        urllib.request.urlopen(cb, timeout=10).read()
    return fq, env, request, browser, port, seen


def test_the_redirect_uri_to_register_is_the_loopback_one():
    assert REDIRECT_URI == "http://localhost:8976/callback"


def test_connect_previews_then_creates_accounts_and_records_non_secret_config(tmp_path):
    fq, env, request, browser, port, seen = _world(tmp_path)
    out: list = []
    kw = dict(env=env, request=request, transport=IntuitTransport(fq), open_browser=browser, redirect_uri=f"http://localhost:{port}/callback",
              timeout=20, out=out.append, clock=lambda: 1_800_000_000.0)
    # 1. preview only: nothing is created, the existing account is recorded
    r = connect_quickbooks(**kw)
    assert r.status == "accounts_pending" and fq.creates == [] and len(r.preview) == 6 and "CREATE" in "\n".join(r.preview)
    assert r.realm_id == fq.realm and r.company == "Synthetic Sandbox Company"
    tok = tmp_path / "cfg" / "token.json"
    assert stat.S_IMODE(os.stat(tok).st_mode) == 0o600 and stat.S_IMODE(os.stat(tok.parent).st_mode) == 0o700
    rec = json.loads(tok.read_text())
    assert rec["realm_id"] == fq.realm and rec["refresh_token"].startswith("FIXTURE-REFRESH-TOKEN-")
    # 2. approved: only the missing roles are created; the company's A/R account is adopted
    r = connect_quickbooks(create_accounts=True, **kw)
    assert r.status == "connected" and len(r.created) == 5 and "Accounts Receivable (A/R)" not in r.created
    assert r.accounts["QUICKBOOKS_ACCOUNT_REFUNDS"] == "84" and len(set(r.accounts.values())) == 6
    assert [c["_resource"] for c in fq.creates] == ["account"] * 5
    cfg = json.loads((tmp_path / "cfg" / "config.json").read_text())
    assert cfg["environment"] == "sandbox" and cfg["realm_id"] == fq.realm and cfg["accounts"] == r.accounts
    assert not any(k in json.dumps(cfg) for k in ("FIXTURE-REFRESH", "FIXTURE-ACCESS", "FIXTURE-CLIENT-SECRET"))     # ids only
    # 3. a re-run creates nothing
    r = connect_quickbooks(create_accounts=True, **kw)
    assert r.status == "connected" and r.created == [] and len(fq.creates) == 5
    # nothing printed carries a credential
    text = "\n".join(out) + str(seen)
    assert "FIXTURE-REFRESH-TOKEN" not in text and "FIXTURE-CLIENT-SECRET" not in text and "AUTHCODE" not in "\n".join(out)
    # 4. the recorded configuration is what the demo and the seeding tool read: nobody looks ids up
    e = qs.with_connection_config({"QUICKBOOKS_CONFIG_PATH": env["QUICKBOOKS_CONFIG_PATH"], "QUICKBOOKS_TOKEN_STORE_PATH": env["QUICKBOOKS_TOKEN_STORE_PATH"]})
    assert e["QUICKBOOKS_REALM_ID"] == fq.realm and e["QUICKBOOKS_ACCOUNT_BANK"] == r.accounts["QUICKBOOKS_ACCOUNT_BANK"]
    assert e["QUICKBOOKS_ACCOUNT_REFUNDS"] == "84"
    qc.Accounts(bank=e["QUICKBOOKS_ACCOUNT_BANK"], clearing=e["QUICKBOOKS_ACCOUNT_CLEARING"], fees=e["QUICKBOOKS_ACCOUNT_FEES"],
                refunds=e["QUICKBOOKS_ACCOUNT_REFUNDS"], dispute_hold=e["QUICKBOOKS_ACCOUNT_DISPUTE_HOLD"], adjustment=e["QUICKBOOKS_ACCOUNT_ADJUSTMENT"])


def test_the_seeding_tool_runs_from_the_recorded_connection_without_any_ids_typed(tmp_path):
    fq, env, request, browser, port, _ = _world(tmp_path)
    connect_quickbooks(env=env, request=request, transport=IntuitTransport(fq), open_browser=browser, create_accounts=True,
                       redirect_uri=f"http://localhost:{port}/callback", timeout=20, out=lambda s: None, clock=lambda: 1_800_000_000.0)
    lines: list = []
    bare = {"INTUIT_CLIENT_ID": fq.client_id, "INTUIT_CLIENT_SECRET": fq.client_secret,
            "QUICKBOOKS_CONFIG_PATH": env["QUICKBOOKS_CONFIG_PATH"]}           # no realm, no token path, no account ids
    assert qs.run(["books", "--apply"], env=bare, request=request, out=lines.append, store=None) == 0
    assert any(c["_resource"] == "invoice" for c in fq.creates)
    assert {r["DocNumber"] for r in fq.entities["Invoice"].values()} == {"SYN-INV-A", "SYN-INV-B", "SYN-INV-C"}


def test_connect_refuses_production_and_makes_no_call(tmp_path):
    fq, env, request, browser, port, _ = _world(tmp_path, QUICKBOOKS_ENVIRONMENT="production")
    called: list = []
    r = connect_quickbooks(env=env, request=lambda *a: called.append(a) or (500, {}), transport=IntuitTransport(fq),
                           open_browser=lambda u: called.append(u), out=lambda s: None)
    assert r.status == "refused" and "SANDBOX company only" in r.detail and called == [] and fq.calls == []


def test_connect_fails_closed_when_the_company_is_not_reachable_on_the_sandbox_host(tmp_path):
    fq, env, request, browser, port, _ = _world(tmp_path)
    fq.script = [403]                                                     # CompanyInfo is refused
    r = connect_quickbooks(env=env, request=request, transport=IntuitTransport(fq), open_browser=browser, create_accounts=True,
                           redirect_uri=f"http://localhost:{port}/callback", timeout=20, out=lambda s: None, clock=lambda: 1_800_000_000.0)
    assert r.status == "failed" and "not connected" in r.detail and fq.creates == [], (r.status, r.detail, fq.script, [c[1][-60:] for c in fq.calls])
    assert all(u.startswith("https://sandbox-quickbooks.api.intuit.com") or u == qc.TOKEN_URL for _m, u, *_ in fq.calls)


def test_ambiguous_existing_accounts_are_refused_not_guessed(tmp_path):
    fq, *_ = _world(tmp_path)
    fq.entities["Account"]["90"] = {"Id": "90", "Name": "Stripe payout bank A", "AccountType": "Bank", "SyncToken": "0"}
    fq.entities["Account"]["91"] = {"Id": "91", "Name": "Stripe payout bank B", "AccountType": "Bank", "SyncToken": "0"}
    store = qc.MemoryTokenStore({"refresh_token": "FIXTURE-REFRESH-TOKEN-0", "realm_id": fq.realm})
    env = {"QUICKBOOKS_REALM_ID": fq.realm, "QUICKBOOKS_CLIENT_ID": fq.client_id, "QUICKBOOKS_CLIENT_SECRET": fq.client_secret,
           "QUICKBOOKS_CONFIG_PATH": "/nonexistent/c.json"}

    def request(m, u, h, b):
        return fq.token(u, h, b or b"") if u == qc.TOKEN_URL else fq(m, u, h, b)
    client = qs.build_client(env, request=request, store=store)
    with pytest.raises(qs.SeedRefused, match="could be the bank account"):
        qs.plan_accounts(client)
    del fq.entities["Account"]["91"]                                      # exactly one match: adopted, named as ours is not required
    plan = {p.role: p for p in qs.plan_accounts(client)}
    assert plan["bank"].action == "exists" and plan["bank"].qbo_id == "90" and plan["bank"].adopted_name == "Stripe payout bank A"
    assert plan["refund settlement"].qbo_id == "84" and plan["clearing"].action == "create"


# ── refresh-token rotation: persist FIRST, then use ─────────────────────────────────────────────────────
def test_a_rotated_refresh_token_is_persisted_before_the_new_access_token_is_used():
    fq = FakeQuickBooks()
    events: list = []

    class Recording(qc.MemoryTokenStore):
        def save(self, record):
            events.append(("save", record["refresh_token"], record["access_token"]))
            super().save(record)

    def request(method, url, headers, body):
        if url == qc.TOKEN_URL:
            status, data = fq.token(url, headers, body or b"")
            events.append(("token-endpoint", status))
            return status, data
        events.append(("api", headers["Authorization"][7:]))
        return fq(method, url, headers, body)
    store = Recording({"refresh_token": "FIXTURE-REFRESH-TOKEN-0", "realm_id": fq.realm})
    env = {"QUICKBOOKS_REALM_ID": fq.realm, "QUICKBOOKS_CLIENT_ID": fq.client_id, "QUICKBOOKS_CLIENT_SECRET": fq.client_secret}
    p = QuickBooksIntegrationProvider.from_env(accounts=qc.Accounts(bank="1", clearing="2", fees="3", refunds="4", dispute_hold="5"),
                                               store=store, request=request, env=env, sleep=lambda s: None, clock=lambda: 1_800_000_000.0)
    assert p.health().healthy
    kinds = [e[0] for e in events]
    assert kinds.index("token-endpoint") < kinds.index("save") < kinds.index("api")       # persisted before the first API call
    saved = next(e for e in events if e[0] == "save")
    assert saved[1] == "FIXTURE-REFRESH-TOKEN-1" and next(e for e in events if e[0] == "api")[1] == saved[2]
    assert fq.valid_refresh == "FIXTURE-REFRESH-TOKEN-1" and store.load()["refresh_token"] == "FIXTURE-REFRESH-TOKEN-1"
    # a store that cannot persist means the new access token is NEVER used
    fq2, events2 = FakeQuickBooks(), []

    class Broken(qc.MemoryTokenStore):
        def save(self, record):
            raise OSError("disk full")

    def request2(method, url, headers, body):
        if url == qc.TOKEN_URL:
            return fq2.token(url, headers, body or b"")
        events2.append(url)
        return fq2(method, url, headers, body)
    p2 = QuickBooksIntegrationProvider.from_env(accounts=qc.Accounts(bank="1", clearing="2", fees="3", refunds="4", dispute_hold="5"),
                                                store=Broken({"refresh_token": "FIXTURE-REFRESH-TOKEN-0", "realm_id": fq2.realm}),
                                                request=request2, env={**env, "QUICKBOOKS_REALM_ID": fq2.realm}, sleep=lambda s: None,
                                                clock=lambda: 1_800_000_000.0)
    from agentic_os.integration import IntegrationError
    with pytest.raises(IntegrationError):
        p2.read_object("invoice", "SYN-INV-A")
    assert events2 == []


def test_preflight_accepts_a_login_redirect_and_rejects_an_invalid_redirect_uri():
    ok, _ = preflight_authorize("https://x/authorize", lambda u: (302, "https://accounts.intuit.com/signin", ""))
    assert ok
    bad, why = preflight_authorize("https://x/authorize", lambda u: (400, "", "<p>invalid_redirect_uri</p>"))
    assert not bad and "redirect" in why
    signed_out, why2 = preflight_authorize("https://x/authorize", lambda u: (302, "https://accounts.intuit.com/app/sign-in?redirect_uri=x", ""))
    assert signed_out and "inconclusive" in why2
    net, _ = preflight_authorize("https://x/authorize", lambda u: (_ for _ in ()).throw(OSError("offline")))
    assert net, "network trouble is inconclusive, not a rejection"


def test_connect_stops_before_the_browser_when_intuit_rejects_the_redirect_uri(tmp_path):
    fq, env, request, browser, port, seen = _world(tmp_path)
    opened = []
    rep = connect_quickbooks(env=env, request=request, transport=IntuitTransport(fq), open_browser=opened.append,
                             redirect_uri=f"http://localhost:{port}/callback", timeout=5,
                             probe=lambda u: (400, "", "invalid_redirect_uri"), out=lambda m: None)
    assert rep.status == "refused" and not opened, "no browser, no retry"
