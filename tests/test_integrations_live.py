"""The optional live wiring — env-backed credential resolution and go_live() driving a
ConnectPlan through a registry, tested with an injected fake adapter factory (so no
redevops-connectors import and no live call)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple

import pytest

from agentic_os.integrations import (
    CapabilityDimension,
    EnvSecretResolver,
    IntegrationManifest,
    KeywordReader,
    Support,
    go_live,
    live_registry,
    plan_from_request,
)
from agentic_os.integrations.write_door import GuardedAdapter


# ── env-backed credential resolution ────────────────────────────────────────────
def test_token_env_map_covers_every_shipped_provider():
    from agentic_os.integrations import PROVIDER_TOKEN_ENV
    expected = {"slack", "gmail", "google_calendar", "hubspot", "stripe",
                "klaviyo", "ayrshare", "blotato", "postiz", "whatsapp_business"}
    assert expected <= set(PROVIDER_TOKEN_ENV)


def test_env_resolver_reads_the_provider_token():
    r = EnvSecretResolver(env={"SLACK_BOT_TOKEN": "xoxb-real"})
    assert r.resolve("slack:token") == {"access_token": "xoxb-real"}


def test_env_resolver_refuses_when_the_token_is_absent():
    with pytest.raises(KeyError, match="SLACK_BOT_TOKEN"):
        EnvSecretResolver(env={}).resolve("slack:token")


def test_env_resolver_extra_overrides_env():
    r = EnvSecretResolver(env={}, extra={"slack:token": {"access_token": "t"}})
    assert r.resolve("slack:token")["access_token"] == "t"


# ── a fake connector, shaped like the real one, injected via the factory ─────────
@dataclass(frozen=True)
class _Cap:
    name: str
    tier: int
    write: bool


@dataclass(frozen=True)
class _R:
    ok: bool
    provider_object_id: str = ""
    error: str = ""


@dataclass(frozen=True)
class _S:
    connected: bool
    detail: str = ""


@dataclass(frozen=True)
class _O:
    found: bool


@dataclass
class _FakeSlack:
    provider: str = "slack"
    _made: set = field(default_factory=set)

    def capabilities(self):
        return (_Cap("approval.request", 3, True),)

    def connect(self, config, credential_ref):
        return _S(connected=True, detail="fake slack")

    def execute(self, capability, request, envelope):
        if capability != "approval.request":
            return _R(ok=False, error="unsupported")
        if envelope is None:
            return _R(ok=False, error="envelope required")
        oid = "slack:approval.request:1"
        self._made.add(oid)
        return _R(ok=True, provider_object_id=oid)

    def observe(self, resource_ref):
        return _O(found=resource_ref in self._made)

    def health(self):
        return _S(connected=True)


def _fake_factory(resolver, *, transport: Optional[object] = None):
    return {"slack": lambda: _FakeSlack()}


def _slack_plan():
    manifest = IntegrationManifest(dimensions=(
        CapabilityDimension("approval.request", "slack", Support.EXECUTED, tier=3),
    ))
    return plan_from_request("approve in slack", reader=KeywordReader.default(),
                             manifest=manifest, confirmed_by="a", confirmed_at="t")


def test_live_registry_only_builds_providers_with_a_builder():
    reg = live_registry(("slack", "unknownprov"), resolver=EnvSecretResolver(env={}), factory=_fake_factory)
    assert reg.get("slack") is not None
    assert reg.get("unknownprov") is None


def test_go_live_connects_runs_and_reconciles_with_a_fake_provider():
    receipts, run, ex = go_live(
        _slack_plan(), resolver=EnvSecretResolver(env={"SLACK_BOT_TOKEN": "xoxb-x"}),
        requests={"approval.request": {"channel": "#ops"}}, factory=_fake_factory,
    )
    assert any(r.provider == "slack" and r.connected for r in receipts)
    assert run is not None and run.ok and run.reconciled
    assert ex.connectable
    step = next(s for s in ex.steps if s["capability"] == "approval.request")
    assert step["tier"] == 3 and step["status"] == "ok" and step["reconciled"] is True


# ── Microsoft 365 workbook adapter wired into the live factory (fixture-tested; no network) ──────────────
def _stub_connectors(monkeypatch):
    import sys
    import types
    pkg = types.ModuleType("redevops_connectors")
    pkg.UrllibTransport = lambda: object()
    prov = types.ModuleType("redevops_connectors.providers")
    for n in ("Ayrshare", "Blotato", "Gmail", "GoogleCalendar", "HubSpot", "Klaviyo", "Postiz", "Slack", "Stripe",
              "WhatsApp"):
        setattr(prov, f"{n}Adapter", type(f"{n}Adapter", (), {"__init__": lambda self, **kw: None}))
    pkg.providers = prov
    monkeypatch.setitem(sys.modules, "redevops_connectors", pkg)
    monkeypatch.setitem(sys.modules, "redevops_connectors.providers", prov)


def test_default_factory_builds_the_microsoft_workbook_adapter_without_network(monkeypatch):
    from agentic_os.integrations import PROVIDER_TOKEN_ENV
    from agentic_os.integrations.live import default_adapter_factory
    from agentic_os.integrations.microsoft_app import MicrosoftWorkbookDocsAdapter
    _stub_connectors(monkeypatch)
    assert PROVIDER_TOKEN_ENV["microsoft"] == "MICROSOFT_ACCESS_TOKEN"
    reg = live_registry(("microsoft",), resolver=EnvSecretResolver(env={}), factory=default_adapter_factory)
    ad = reg.get("microsoft")
    assert isinstance(ad, GuardedAdapter)                 # every registered adapter: money writes only through the write door
    assert isinstance(ad.inner, MicrosoftWorkbookDocsAdapter) and ad.credential_ref == "microsoft:token"
    assert {c.name for c in ad.capabilities()} == {"sheet.read", "sheet.write", "document.create"}


def test_live_microsoft_adapter_fails_closed_without_a_token_and_never_calls_graph(monkeypatch):
    from agentic_os.integrations.live import default_adapter_factory
    _stub_connectors(monkeypatch)
    ad = default_adapter_factory(EnvSecretResolver(env={}))["microsoft"]()
    res = ad.execute("sheet.read", {"item_id": "wb", "worksheet": "Sheet1", "range": "A1"}, None)
    assert not res.ok and "access token" in res.error
    assert not ad.connect({}, "microsoft:token").connected
    assert ad.execute("sheet.write", {"item_id": "wb", "range": "A1", "values": [[1]]}, None).ok is False


def test_live_microsoft_adapter_resolves_the_token_from_the_environment_at_use(monkeypatch):
    from agentic_os.integrations.live import default_adapter_factory
    _stub_connectors(monkeypatch)
    ad = default_adapter_factory(EnvSecretResolver(env={"MICROSOFT_ACCESS_TOKEN": "tok"}))["microsoft"]()
    assert ad.connect({}, "microsoft:token").connected is True and ad.health().healthy is True
    # the adapter holds the resolver (by design), never the resolved token itself
    assert all(v != "tok" for k, v in vars(ad).items() if k != "resolver")
