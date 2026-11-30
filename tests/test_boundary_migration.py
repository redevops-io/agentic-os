"""Provider clients behind the outbound boundary, and a fail-closed guard for the ones that are not.

FIXTURE-TESTED. Nothing here reaches a provider: the clients are driven over injected transports, fakes and ``httpx.MockTransport``.

Two halves. (1) ``dispatch_guard``: a client's send or write method refuses to act in the production profile unless a dispatch ticket from the boundary is in force, and
outside production only under an explicit, recorded opt-in. (2) The migrated clients: the same effect made to happen through ``OutboundBoundary`` (per-action approval of
exactly this content and connection, consent and provider policy where they apply, the outbox and its unknown-outcome rule, the audit), with the client's own guard
satisfied by the adapter's ticket and by nothing else.
"""
from __future__ import annotations

import ast
import importlib
import inspect
import json
import pathlib

import httpx
import pytest

from agentic_os import dispatch_guard as dg
from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.dispatch_guard import DirectProviderRefused, boundary_dispatch, direct_audit, direct_provider_opt_in, provider_effect, require_dispatch
from agentic_os.integration import legacy_adapters as la
from agentic_os.integration.legacy_adapters import ClientAdapter
from agentic_os.integration.outbound import UngovernedDispatch
from agentic_os.integration.outbox import EffectOutbox
from tests.outbound_world import GRANTS, T, World, binding
from runtime_contracts.integration import ConnectivityMode, HolderKind

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "agentic_os"


@pytest.fixture(autouse=True)
def _guard_state(monkeypatch):
    """Every test starts from the production-like state: no ambient opt-in (the suite's conftest sets one), a clean audit."""
    monkeypatch.delenv(dg.ENV_OPT_IN, raising=False)
    monkeypatch.delenv(dg.ENV_AUDIT_FILE, raising=False)
    dg.clear_direct_audit()
    yield
    dg.clear_direct_audit()


def production(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")


# ═══ 1. the guard ═══════════════════════════════════════════════════════════════════════════════════════
def _own_nodes(fn):
    """The nodes of a function's own body: not those of the functions defined inside it (a guard in a closure guards the closure)."""
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield n
        todo.extend(ast.iter_child_nodes(n))


def _guarded_functions():
    """Every function in the package that carries ``@provider_effect`` or calls ``require_dispatch``, found by an AST walk (not a list kept by hand)."""
    out = []
    for p in sorted(PKG.rglob("*.py")):
        if "__pycache__" in p.parts or p.name == "dispatch_guard.py":
            continue
        mod = "agentic_os." + p.relative_to(PKG).with_suffix("").as_posix().replace("/", ".")
        tree = ast.parse(p.read_text())

        def walk(node, qual):
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    decorated = any(getattr(getattr(d, "func", d), "id", getattr(getattr(d, "func", d), "attr", "")) == "provider_effect" for d in ch.decorator_list)
                    inline = any(isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "require_dispatch" for n in _own_nodes(ch))
                    if (decorated or inline) and "<locals>" not in qual:
                        out.append((mod, f"{qual}{ch.name}"))
                    walk(ch, f"{qual}{ch.name}.<locals>.")
                elif isinstance(ch, ast.ClassDef):
                    walk(ch, f"{qual}{ch.name}.")
        walk(tree, "")
    return out


def _resolve(mod: str, qual: str):
    obj = importlib.import_module(mod)
    parts = qual.split(".")
    for i, part in enumerate(parts):
        obj = getattr(obj, part)
        if inspect.isclass(obj) and i < len(parts) - 1:
            cls = obj
    if len(parts) > 1:                                              # a method: call it on an instance made without running __init__
        return getattr(object.__new__(cls), parts[-1])
    return obj


def _dummy_kwargs(fn) -> dict:
    sig = inspect.signature(inspect.unwrap(fn))
    kw = {}
    for name, prm in sig.parameters.items():
        if name in ("self", "cls") or prm.kind in (prm.VAR_POSITIONAL, prm.VAR_KEYWORD) or prm.default is not prm.empty:
            continue
        kw[name] = "POST" if name == "method" else ({"_approval": {"approved": True}} if name == "inputs" else "x")
    return kw


def test_every_guarded_client_function_refuses_a_direct_call_in_the_production_profile(monkeypatch):
    """Found by scanning the code: each function carrying the guard, called directly with a ticket nowhere in force, is refused with a stable code; and an opt-in does
    not help in production."""
    production(monkeypatch)
    monkeypatch.setenv(dg.ENV_OPT_IN, "i-would-like-to")
    targets = _guarded_functions()
    assert len(targets) >= 40, f"the scan found only {len(targets)} guarded functions: it is not finding them"
    refused = []
    for mod, qual in targets:
        fn = _resolve(mod, qual)
        with pytest.raises(DirectProviderRefused) as e:
            fn(**_dummy_kwargs(fn))
        assert e.value.code == "no_dispatch_ticket", f"{mod}.{qual}: {e.value.code}"
        refused.append(f"{mod}.{qual}")
    rows = [r for r in direct_audit() if r["decision"] == "refused" and r["profile"] == "production"]
    assert len(rows) == len(targets) and not [r for r in direct_audit() if r["decision"] == "opt_in"]
    # the headline set the owner named is among them
    names = " ".join(refused)
    for needle in ("send_email", "PostmarkConnector.send", "GmailSMTPConnector.send", "SlackCollaborationProvider.post_message", "WhatsAppCollaborationProvider.post_message",
                   "MetaGraphPublisher.publish_facebook", "PostizClient.create_post", "TwentyWriteClient.upsert_person", "HubSpotConnector.upsert_contact",
                   "SalesforceConnector.upsert_account", "XPublisher.publish", "SmtpSender.send", "send_outreach"):
        assert needle in names, needle


def test_outside_production_a_direct_call_needs_an_explicit_opt_in_and_is_recorded(monkeypatch):
    @provider_effect("crm.person.upsert", "twenty")
    def write():
        return "wrote"

    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    with pytest.raises(DirectProviderRefused) as e:
        write()
    assert e.value.code == "direct_provider_not_opted_in" and direct_audit()[-1]["decision"] == "refused"
    monkeypatch.setenv(dg.ENV_OPT_IN, "local demo against my own Twenty")
    assert write() == "wrote"
    row = direct_audit()[-1]
    assert row["decision"] == "opt_in" and row["reason"] == "local demo against my own Twenty" and row["operation"] == "crm.person.upsert" and row["profile"] == "development"
    monkeypatch.delenv(dg.ENV_OPT_IN)
    with direct_provider_opt_in("a one-off import"):
        assert write() == "wrote"
    assert direct_audit()[-1]["reason"] == "a one-off import"
    with pytest.raises(DirectProviderRefused):
        write()                                                   # the opt-in ended with the block
    with pytest.raises(ValueError):
        with direct_provider_opt_in("  "):
            pass
    monkeypatch.setenv(dg.ENV_OPT_IN, "0")
    with pytest.raises(DirectProviderRefused):
        write()                                                   # "0" is not an opt-in
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "test")
    monkeypatch.setenv(dg.ENV_OPT_IN, "the test profile")
    assert write() == "wrote"


def test_the_audit_is_also_appended_to_a_file_when_one_is_named(monkeypatch, tmp_path):
    @provider_effect("chat.message.send")
    def post():
        return 1
    log = tmp_path / "direct.jsonl"
    monkeypatch.setenv(dg.ENV_AUDIT_FILE, str(log))
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    with pytest.raises(DirectProviderRefused):
        post()
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    monkeypatch.setenv(dg.ENV_OPT_IN, "demo")
    post()
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["decision"] for r in rows] == ["refused", "opt_in"] and rows[0]["profile"] == "production"


def test_an_undecidable_profile_is_production(monkeypatch):
    """A packaged build with no profile set raises in the profile code; the guard reads that as production (fail closed)."""
    @provider_effect("email.message.send")
    def send():
        return 1
    monkeypatch.delenv("AGENTIC_OS_PROFILE", raising=False)
    monkeypatch.delenv("AGENTIC_OS_REQUIRE_AUTHORITY", raising=False)
    monkeypatch.setenv("AGENTIC_OS_PACKAGED", "1")
    monkeypatch.setenv(dg.ENV_OPT_IN, "demo")
    with pytest.raises(DirectProviderRefused) as e:
        send()
    assert e.value.code == "no_dispatch_ticket"
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "nonsense")                       # an invalid profile is an error in the profile code, so also production here
    with pytest.raises(DirectProviderRefused):
        send()


def test_a_ticket_for_another_operation_or_provider_does_not_authorize_a_client(monkeypatch):
    production(monkeypatch)

    @provider_effect("chat.message.send", "slack")
    def post():
        return "posted"

    @provider_effect("billing.refund.execute", ("lago", "stripe"))
    def refund():
        return "refunded"

    with boundary_dispatch("eff-1", "slack", "chat.message.send"):
        assert post() == "posted"
        with pytest.raises(DirectProviderRefused) as e:
            refund()                                                   # a chat ticket does not refund
        assert e.value.code == "ticket_operation_mismatch"
    with boundary_dispatch("eff-2", "msteams", "chat.message.send"):
        with pytest.raises(DirectProviderRefused) as e:
            post()                                                     # a Teams ticket does not post to Slack
        assert e.value.code == "ticket_provider_mismatch"
    with boundary_dispatch("eff-3", "stripe", "billing.refund.execute"):
        assert refund() == "refunded"
    with pytest.raises(DirectProviderRefused):
        post()                                                         # the ticket's scope ends with the call
    assert dg._ACTIVE.get() is None


def test_a_wildcard_helper_accepts_any_operation_but_still_needs_a_ticket(monkeypatch):
    production(monkeypatch)
    with pytest.raises(DirectProviderRefused):
        require_dispatch("*", client="x")
    with boundary_dispatch("e", "lago", "billing.refund.execute"):
        require_dispatch("*", client="x")


# ═══ 2. the migrated clients, through the boundary ════════════════════════════════════════════════════
def prod_world(tmp_path, monkeypatch) -> World:
    """A world built the ordinary way, then the process is put in the production profile: everything after this runs as production (the gateway's own startup check ran before)."""
    w = World(tmp_path)
    production(monkeypatch)
    return w


def mk(w: World, bid: str, provider: str, factory, *, secret: str = "cred", mode=ConnectivityMode.SELF_HOSTED, holder=HolderKind.OPERATOR):
    w.bindings.put(binding(bid, provider, mode, holder_kind=holder), actor="owner")
    w.secrets.d[f"ref/{bid}"] = secret
    w.adapters[provider] = factory


def adapter_for(w: World, provider: str, **ops):
    return lambda b, cred: ClientAdapter(w.mint, provider=provider, operations=ops)


def not_done(r) -> bool:
    """The call did not become an effect: the gateway answered an error (a key reused for different content) or the boundary receipted a refusal."""
    return r.status is GatewayStatus.ERROR or bool(r.output and r.output["state"] == "refused")


def run_to_sent(w: World, cap: str, args: dict):
    """Ask (parks), approve exactly this, ask again (runs), ask a third time (replay: nothing more)."""
    r1 = w.call(cap, args)
    assert r1.status is GatewayStatus.PENDING_APPROVAL
    w.approve(args)
    r2 = w.call(cap, args)
    assert r2.status is GatewayStatus.OK and r2.output["state"] == "sent", r2
    r3 = w.call(cap, args)
    assert r3.status is GatewayStatus.OK and r3.output["state"] == "sent"
    return r2


def test_email_sent_through_a_world_connector_runs_only_behind_the_boundary(tmp_path, monkeypatch):
    from agentic_os.world.connectors import PostmarkConnector
    sent = []
    monkeypatch.setattr("agentic_os.world.connectors._http", lambda method, url, **kw: sent.append((method, url, json.loads(kw["data"]))) or {"MessageID": "pm-1", "To": "x", "ErrorCode": 0})
    w = prod_world(tmp_path, monkeypatch)
    conn = PostmarkConnector("server-token")
    mk(w, "b-pm", "postmark", adapter_for(w, "postmark", **{"email.message.send": la.connector_email_op(conn)}), mode=ConnectivityMode.DIRECT, holder=HolderKind.CUSTOMER)
    who = w.lead("service", "email", "b-pm")
    a = dict(binding_id="b-pm", subject=who, channel="email", purpose="service", body="Your quote is attached.", subject_line="Your quote", idempotency_key="k-pm-1")

    # directly: refused, nothing leaves
    with pytest.raises(DirectProviderRefused):
        conn.send(to=who, subject="Your quote", body="Your quote is attached.")
    assert sent == []
    # through the boundary: parked, approved, sent once, the second call is a replay
    r = run_to_sent(w, "comms.send", a)
    assert len(sent) == 1 and sent[0][2]["To"] == who and sent[0][2]["Subject"] == "Your quote" and sent[0][2]["TextBody"] == "Your quote is attached."
    assert r.output["authority"]["kind"] == "approval" and r.output["provider_ref"] == "pm-1"
    # a changed body under the same key is a conflict, not a second send
    r = w.call("comms.send", dict(a, body="Different words."))
    assert not_done(r) and len(sent) == 1
    assert w.approvals.verify_audit()


def test_a_delivery_provider_send_through_send_email_runs_only_behind_the_boundary(tmp_path, monkeypatch):
    from agentic_os.intelligence.email.bridge import send_email
    from runtime_contracts.protocol import EmailDeliveryReceipt, EmailDeliveryStatus, EmailMessageRef, EmailSendRequest, EmailSubmitFailure
    sent = []

    class Esp:
        provider_id = "esp"

        def check_entitlement(self, tenant):
            return True

        def send(self, request):
            sent.append(request)
            if request.message.recipient.startswith("blocked"):
                return EmailDeliveryReceipt(provider="esp", tenant=request.tenant, idempotency_key=request.idempotency_key, status=EmailDeliveryStatus.FAILED,
                                            submit_failure=EmailSubmitFailure.REJECTED, reason="unverified sender domain")
            return EmailDeliveryReceipt(provider="esp", tenant=request.tenant, idempotency_key=request.idempotency_key, status=EmailDeliveryStatus.ACCEPTED, provider_message_id="esp-1")

    esp = Esp()
    w = prod_world(tmp_path, monkeypatch)

    def to_request(e, token):
        return EmailSendRequest(tenant=e.tenant, campaign_id="boundary", message=EmailMessageRef(recipient=e.subject, sender_domain="example.invalid", subject_ref="s", body_ref="b"),
                                idempotency_key=token)

    mk(w, "b-esp", "smtp", adapter_for(w, "smtp", **{"email.message.send": la.email_delivery_op(esp, to_request)}), mode=ConnectivityMode.DIRECT, holder=HolderKind.CUSTOMER)
    who = w.lead("service", "email", "b-esp")
    req = to_request(type("E", (), {"tenant": T, "subject": who})(), "direct")
    with pytest.raises(DirectProviderRefused):
        send_email(esp, req)                                                 # the bridge itself is guarded
    assert sent == []
    a = dict(binding_id="b-esp", subject=who, channel="email", purpose="service", body="Hello", subject_line="Hi", idempotency_key="k-esp-1")
    r = run_to_sent(w, "comms.send", a)
    assert len(sent) == 1 and r.output["provider_ref"] == "esp-1" and sent[0].idempotency_key == EffectOutbox.provider_token(w.outbox.effect_of(w.eid(a)))
    # a definite refusal by the provider is a definite failure: no unknown outcome, nothing to reconcile
    bad = w.lead("service", "email", "b-esp").replace("lead", "blocked")
    w.consent.grant(T, bad, "email", "service", source="web_form", evidence_ref="f-bad", captured_via="b-esp")
    b = dict(a, subject=bad, idempotency_key="k-esp-2")
    w.call("comms.send", b)
    w.approve(b)
    rb = w.call("comms.send", b)
    assert rb.output["state"] == "failed" and rb.output["code"] == "rejected" and rb.output["executed"] is False


def test_a_message_the_sender_reports_as_failed_is_an_unknown_outcome_never_resent(tmp_path, monkeypatch):
    from agentic_os.world.connectors import GmailSMTPConnector
    smtp_calls = []

    class Smtp:
        def __init__(self, *a, **k):
            smtp_calls.append("connect")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self): ...
        def login(self, *a): ...

        def send_message(self, m):
            raise OSError("connection reset after DATA")

    import smtplib
    monkeypatch.setattr(smtplib, "SMTP", Smtp)
    w = prod_world(tmp_path, monkeypatch)
    conn = GmailSMTPConnector("me@example.invalid", "app-password")
    mk(w, "b-smtp", "smtp", adapter_for(w, "smtp", **{"email.message.send": la.connector_email_op(conn)}), mode=ConnectivityMode.DIRECT, holder=HolderKind.CUSTOMER)
    who = w.lead("service", "email", "b-smtp")
    a = dict(binding_id="b-smtp", subject=who, channel="email", purpose="service", body="Hello", subject_line="Hi", idempotency_key="k-smtp-1")
    w.call("comms.send", a)
    w.approve(a)
    r = w.call("comms.send", a)
    assert r.status is GatewayStatus.ERROR and "outcome_unknown" in (r.error or "")
    assert w.receipt(a)["state"] == "unknown_outcome" and smtp_calls == ["connect"]
    w.call("comms.send", a)                                              # a retry: nothing resends
    assert smtp_calls == ["connect"]


def test_a_chat_post_through_a_collaboration_provider_runs_only_behind_the_boundary(tmp_path, monkeypatch):
    from agentic_os.collaboration.slack import SlackCollaborationProvider
    posted = []
    prov = SlackCollaborationProvider("xoxb-token", transport=lambda method, url, token, payload: posted.append((url, payload)) or {"ok": True, "ts": "171.1"})
    w = prod_world(tmp_path, monkeypatch)
    mk(w, "b-sl", "slack", adapter_for(w, "slack", **{"chat.message.send": la.collaboration_chat_op(prov)}), mode=ConnectivityMode.DIRECT, holder=HolderKind.CUSTOMER)
    who = w.lead("service", "chat", "b-sl")
    a = dict(binding_id="b-sl", subject=who, channel="chat", purpose="service", body="Deploy finished.", idempotency_key="k-sl-1")
    from agentic_os.collaboration.contracts import OutboundMessage
    with pytest.raises(DirectProviderRefused):
        prov.post_message(OutboundMessage(channel=who, text="Deploy finished."))
    assert posted == []
    r = run_to_sent(w, "comms.send", a)
    assert len(posted) == 1 and posted[0][1] == {"channel": who, "text": "Deploy finished."} and r.output["provider_ref"] == "171.1"


def test_a_postiz_post_is_approved_as_exactly_this_content_and_posted_once(tmp_path, monkeypatch):
    from agentic_os.governed_writes.media import PostizClient
    hits = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append((req.method, req.url.path, json.loads(req.content or b"{}")))
        return httpx.Response(201, json=[{"postId": "post-9"}])

    client = PostizClient("http://postiz.invalid/public/v1", "key", transport=httpx.MockTransport(handler))
    w = prod_world(tmp_path, monkeypatch)
    mk(w, "b-px", "postiz", adapter_for(w, "postiz", **{"content.publish": la.postiz_publish_op(client)}))
    a = dict(binding_id="b-px", text="We shipped v2 today.", channel_ref="chan-1", scheduled_for="2027-01-20T10:00:00Z", idempotency_key="k-px-1")
    with pytest.raises(DirectProviderRefused):
        client.create_post(kind="schedule", when="2027-01-20T10:00:00Z", channel="chan-1", caption="x", media=None)
    assert hits == []
    r1 = w.call("social.post.publish", a)
    assert r1.status is GatewayStatus.PENDING_APPROVAL and hits == []
    card = w.approvals.pending(T)[0]
    assert card["payload"]["text"] == "We shipped v2 today." and card["payload"]["content_sha256"] and card["operation"] == "content.publish"
    w.approve(a)
    # the person approved exactly this: other words are another effect and wait for their own approval
    other = w.call("social.post.publish", dict(a, idempotency_key="k-px-other", text="We shipped v3 today."))
    assert other.status is GatewayStatus.PENDING_APPROVAL and hits == []
    r2 = w.call("social.post.publish", a)
    assert r2.output and r2.output["state"] == "sent" and r2.output["provider_ref"] == "post-9", (r2.status, r2.error, r2.output)
    assert len(hits) == 1 and hits[0][0] == "POST" and hits[0][1].endswith("/posts")
    assert hits[0][2]["posts"][0]["value"][0]["content"] == "We shipped v2 today." and hits[0][2]["posts"][0]["integration"]["id"] == "chan-1"
    assert not_done(w.call("social.post.publish", dict(a, text="We shipped v3 today."))) and len(hits) == 1      # the same key with other words is a conflict, not a second post
    w.call("social.post.publish", a)
    assert len(hits) == 1                                                  # a replay posts nothing
    # a grant cannot stand in for a person's approval of a public post
    g = w.call("social.post.publish", dict(a, idempotency_key="k-px-2", grant_id="g-1"))
    assert g.output["state"] == "refused" and g.output["code"] == "grant_not_allowed" and len(hits) == 1
    # the kill switch stops an approved post
    b = dict(a, idempotency_key="k-px-3", text="Another post.")
    w.call("social.post.publish", b)
    w.approve(b)
    w.boundary.kill(T, actor="owner", reason="test")
    r = w.call("social.post.publish", b)
    assert r.output["state"] == "refused" and len(hits) == 1


def test_a_meta_post_goes_through_the_boundary(tmp_path, monkeypatch):
    from agentic_os.social.meta_graph import MetaGraphPublisher
    calls = []
    pub = MetaGraphPublisher("page-token", transport=lambda method, url, token, payload: calls.append((method, url, payload)) or {"id": "123_456"})
    w = prod_world(tmp_path, monkeypatch)
    mk(w, "b-meta", "meta", adapter_for(w, "meta", **{"content.publish": la.meta_publish_op(pub)}), mode=ConnectivityMode.DIRECT, holder=HolderKind.CUSTOMER)
    a = dict(binding_id="b-meta", text="Hello from the page.", channel_ref="facebook:PAGE1", idempotency_key="k-meta-1")
    with pytest.raises(DirectProviderRefused):
        pub.publish_facebook("PAGE1", "Hello from the page.")
    assert calls == []
    r = run_to_sent(w, "social.post.publish", a)
    assert len(calls) == 1 and calls[0][1].endswith("/PAGE1/feed") and calls[0][2] == {"message": "Hello from the page."} and r.output["provider_ref"] == "123_456"
    bad = dict(a, idempotency_key="k-meta-2", channel_ref="myspace:1")
    w.call("social.post.publish", bad)
    w.approve(bad)
    w.call("social.post.publish", bad)
    assert len(calls) == 1                                                 # an unknown channel kind never reaches the publisher

    pub_bad = MetaGraphPublisher("page-token", transport=lambda method, url, token, payload: {"error": {"message": "(#200) permission denied"}})
    mk(w, "b-meta2", "meta", adapter_for(w, "meta", **{"content.publish": la.meta_publish_op(pub_bad)}), mode=ConnectivityMode.DIRECT, holder=HolderKind.CUSTOMER)
    c = dict(a, binding_id="b-meta2", idempotency_key="k-meta-4")
    w.call("social.post.publish", c)
    w.approve(c)
    rc = w.call("social.post.publish", c)
    assert rc.status is GatewayStatus.ERROR and "outcome_unknown" in (rc.error or "")        # the publisher says only that it failed: not known whether Meta posted


def test_a_twenty_company_and_person_write_run_behind_the_boundary_and_shadow_mode_writes_nothing(tmp_path, monkeypatch):
    from agentic_os.integrations import twenty_write
    from agentic_os.integrations.twenty_write import TwentyWriteClient
    log = []

    def fake_get(url, **kw):
        log.append(("GET", url))
        return httpx.Response(200, json={"data": {"people": [], "companies": []}}, request=httpx.Request("GET", url))

    def fake_post(url, **kw):
        log.append(("POST", url, kw.get("json")))
        key = "createCompany" if url.endswith("/companies") else "createPerson"
        return httpx.Response(201, json={"data": {key: {"id": "rec-1"}}}, request=httpx.Request("POST", url))

    monkeypatch.setattr(twenty_write.httpx, "get", fake_get)
    monkeypatch.setattr(twenty_write.httpx, "post", fake_post)
    w = prod_world(tmp_path, monkeypatch)
    live = TwentyWriteClient("http://twenty.invalid", "key", shadow=False)
    shadow = TwentyWriteClient("http://twenty.invalid", "key", shadow=True)
    mode = {"client": live}
    ops = {k: (lambda e, t, _k=k: la.twenty_write_ops(mode["client"])[_k](e, t)) for k in ("crm.person.upsert", "crm.company.upsert")}
    mk(w, "b-tw", "twenty", adapter_for(w, "twenty", **ops))
    with pytest.raises(DirectProviderRefused):
        live.upsert_person(name="Dana Rivera", email="dana@newco.example")
    assert log == []
    p = dict(binding_id="b-tw", email="dana@newco.example", first="Dana", last="Rivera", idempotency_key="k-tw-1")
    c = dict(binding_id="b-tw", name="Newco", domain="newco.example", idempotency_key="k-tw-2")
    for cap, args in (("crm.person.upsert", p), ("crm.company.upsert", c)):
        r = run_to_sent(w, cap, args)
        assert r.output["provider_ref"] == "rec-1"
    posts = [x for x in log if x[0] == "POST"]
    assert [x[1] for x in posts] == ["http://twenty.invalid/rest/people", "http://twenty.invalid/rest/companies"]
    assert posts[0][2]["emails"]["primaryEmail"] == "dana@newco.example" and posts[1][2]["domainName"]["primaryLinkUrl"] == "newco.example"
    # shadow mode (the client's default) writes nothing, and says so rather than reporting a send
    mode["client"] = shadow
    log.clear()
    s = dict(p, idempotency_key="k-tw-3", email="sam@newco.example")
    w.call("crm.person.upsert", s)
    w.approve(s)
    r = w.call("crm.person.upsert", s)
    assert log == [] and r.output["state"] != "sent" and r.output["executed"] is False and r.output["code"] == "rejected"


def _lago_handler(log, *, post_status=200, refundable=1000, currency="USD"):
    def handler(req: httpx.Request) -> httpx.Response:
        log.append((req.method, req.url.path, dict(req.headers), json.loads(req.content) if req.content else None))
        if req.method == "GET":
            return httpx.Response(200, json={"invoice": {"lago_id": "L-1", "currency": currency, "fees": [{"lago_id": "f-1", "amount_cents": refundable}]}})
        return httpx.Response(post_status, json={"credit_note": {"lago_id": "cn-1"}})
    return handler


def _refund_world(tmp_path, monkeypatch, log, **kw):
    w = prod_world(tmp_path, monkeypatch)
    op = la.lago_refund_op("http://lago.invalid", "lago-key", transport=httpx.MockTransport(_lago_handler(log, **kw)))
    mk(w, "b-lago", "lago", adapter_for(w, "lago", **{"billing.refund.execute": op}))
    return w, op


def _refund_args(key="k-rf-1", amount=500, **kw):
    return dict(binding_id="b-lago", invoice_ref="INV-1", amount_minor=amount, currency="USD", idempotency_key=key, **kw)


def test_a_refund_is_approved_one_at_a_time_and_an_unknown_outcome_is_never_resent(tmp_path, monkeypatch):
    log = []
    w, op = _refund_world(tmp_path, monkeypatch, log)
    a = _refund_args()
    from agentic_os.integration.outbox import Effect
    eff = Effect(tenant=T, binding_id="b-lago", provider="lago", operation="billing.refund.execute", idempotency_key="k-rf-1", payload={})
    with pytest.raises(DirectProviderRefused):
        op(eff, "tok")                                                     # the handler itself refuses without the adapter's ticket
    assert log == []
    r = run_to_sent(w, "billing.refund.execute", a)
    posts = [x for x in log if x[0] == "POST"]
    assert len(posts) == 1 and posts[0][3]["credit_note"]["refund_amount_cents"] == 500 and posts[0][3]["credit_note"]["items"] == [{"fee_id": "f-1", "amount_cents": 500}]
    assert posts[0][2]["idempotency-key"] == EffectOutbox.provider_token(w.outbox.effect_of(w.eid(a))) and r.output["provider_ref"] == "cn-1"
    assert r.output["authority"]["kind"] == "approval" and r.output["operation"] == "billing.refund.execute"

    # a refund is approved one at a time: a grant cannot stand in, whatever it names
    g = w.call("billing.refund.execute", _refund_args("k-rf-2", grant_id="g-any"))
    assert g.output["state"] == "refused" and g.output["code"] == "grant_not_allowed"
    # what is approved is what is asked for: another amount under the same key is a conflict
    other = w.call("billing.refund.execute", _refund_args(amount=900))
    assert not_done(other) and len([x for x in log if x[0] == "POST"]) == 1
    # malformed money is refused before anything is parked
    for bad in (dict(amount_minor=0), dict(amount_minor=-5), dict(amount_minor=12.5), dict(currency="US"), dict(amount_minor=True)):
        r = w.call("billing.refund.execute", {**_refund_args("k-rf-bad"), **bad})
        assert r.status is GatewayStatus.ERROR or r.output["state"] == "refused", bad
    assert w.approvals.pending(T) == []


def test_a_refund_that_the_provider_refuses_or_that_exceeds_the_invoice_moves_no_money(tmp_path, monkeypatch):
    log = []
    w, _ = _refund_world(tmp_path, monkeypatch, log, refundable=300)
    a = _refund_args("k-rf-over", amount=500)                              # more than the invoice can refund
    w.call("billing.refund.execute", a)
    w.approve(a)
    r = w.call("billing.refund.execute", a)
    assert r.output["state"] == "failed" and r.output["code"] == "rejected" and r.output["executed"] is False
    assert [x for x in log if x[0] == "POST"] == []
    monkeypatch.delenv("AGENTIC_OS_PROFILE")                              # a second world: its gateway starts before the profile is set again
    w2, _ = _refund_world(tmp_path / "other", monkeypatch, [], currency="EUR")
    b = _refund_args("k-rf-cur")
    w2.call("billing.refund.execute", b)
    w2.approve(b)
    assert w2.call("billing.refund.execute", b).output["code"] == "rejected"


def test_a_provider_error_after_the_request_is_an_unknown_outcome_and_is_reconciled_not_resent(tmp_path, monkeypatch):
    log = []
    w, _ = _refund_world(tmp_path, monkeypatch, log, post_status=503)
    a = _refund_args("k-rf-503")
    w.call("billing.refund.execute", a)
    w.approve(a)
    r = w.call("billing.refund.execute", a)
    assert r.status is GatewayStatus.ERROR and "outcome_unknown" in (r.error or "")
    assert len([x for x in log if x[0] == "POST"]) == 1
    for _ in range(2):
        w.call("billing.refund.execute", a)                                # a retry, a scheduler, a restart: nothing resends
    assert len([x for x in log if x[0] == "POST"]) == 1
    rc = w.boundary.reconcile(T, w.eid(a))                                 # this adapter has no lookup: it says so and changes nothing
    assert rc["state"] == "unknown_outcome" and len([x for x in log if x[0] == "POST"]) == 1


def test_an_adapter_called_without_the_boundary_s_ticket_sends_nothing_for_every_migrated_client(tmp_path, monkeypatch):
    w = prod_world(tmp_path, monkeypatch)
    called = []
    ad = ClientAdapter(w.mint, provider="slack", operations={"chat.message.send": lambda e, t: called.append(1)})
    from agentic_os.integration.outbox import Effect
    e = Effect(tenant=T, binding_id="b", provider="slack", operation="chat.message.send", idempotency_key="k", payload={"text": "x"}, subject="C1", channel="chat", purpose="service")
    for ticket in (None, "t", w.mint.issue("another", 1)):
        with pytest.raises(UngovernedDispatch):
            ad.deliver(e, ticket, "tok")
    assert called == []
    ad.deliver(e, w.mint.issue(e.effect_id, 1), "tok")                    # only a ticket the boundary's own mint issued for THIS effect lets the handler run
    assert called == [1]


def test_the_migrated_clients_keep_working_in_development_under_the_explicit_opt_in(monkeypatch):
    """The guard does not retire the older clients: with the opt-in, in a development profile, they act as before and every use is recorded."""
    from agentic_os.social.meta_graph import MetaGraphPublisher
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    monkeypatch.setenv(dg.ENV_OPT_IN, "a developer's own page")
    pub = MetaGraphPublisher("t", transport=lambda m, u, t, p: {"id": "1_2"})
    r = pub.publish_facebook("PAGE", "hello")
    assert r.ok and r.post_id == "1_2"
    assert [x["decision"] for x in direct_audit()] == ["opt_in"] and direct_audit()[0]["operation"] == "content.publish"
    monkeypatch.delenv(dg.ENV_OPT_IN)
    with pytest.raises(DirectProviderRefused):
        pub.publish_facebook("PAGE", "hello")
