"""The Mac App Store sidecar has no built-in vendor endpoint (agentic_os/distribution.py); every other build is unchanged.

The Store build's runtime hook (packaging/pyi_rth_mas_distribution.py) sets AGENTIC_OS_DISTRIBUTION=mas. Here the variable is set
directly. Covered: the VibeXGen generator and publisher fall back to no endpoint and make no request; the demo deployment
inspection has no default target; without the variable both keep their defaults.
"""
from __future__ import annotations

import pytest

from agentic_os import distribution
from agentic_os.agent_gateway.external import deployment_inspection as di
from agentic_os.content import clients
from agentic_os.content.contracts import Channel, ChannelDraft, ContentBrief, ContentConcept


@pytest.fixture
def mas(monkeypatch):
    monkeypatch.setenv(distribution.DISTRIBUTION_ENV, "mas")


@pytest.fixture
def default_build(monkeypatch):
    monkeypatch.delenv(distribution.DISTRIBUTION_ENV, raising=False)


@pytest.fixture
def no_http(monkeypatch):
    calls = []
    monkeypatch.setattr(clients, "_http_json", lambda url, **kw: calls.append(url) or (599, {}))
    return calls


def test_the_flag_is_read_from_the_environment(monkeypatch):
    monkeypatch.delenv(distribution.DISTRIBUTION_ENV, raising=False)
    assert distribution.is_mac_app_store() is False
    assert distribution.builtin_endpoint("https://x.example") == "https://x.example"
    for v in ("mas", "MAS", " mas "):
        monkeypatch.setenv(distribution.DISTRIBUTION_ENV, v)
        assert distribution.is_mac_app_store() is True
        assert distribution.builtin_endpoint("https://x.example") == ""
    monkeypatch.setenv(distribution.DISTRIBUTION_ENV, "dmg")
    assert distribution.is_mac_app_store() is False


def test_the_runtime_hook_sets_the_flag(monkeypatch, tmp_path):
    import pathlib
    import runpy
    hook = pathlib.Path(__file__).resolve().parents[1] / "packaging" / "pyi_rth_mas_distribution.py"
    monkeypatch.setenv(distribution.DISTRIBUTION_ENV, "default")
    runpy.run_path(str(hook))
    assert distribution.is_mac_app_store() is True


def test_vibexgen_keeps_its_default_endpoint_outside_the_store_build(default_build, monkeypatch):
    monkeypatch.delenv("VIBEXGEN_BASE_URL", raising=False)
    assert clients.VibexgenGenerator.from_env().base_url == "https://vibexgen.io"
    assert clients.VibexgenPublisher.from_env().base_url == "https://vibexgen.io"


def _brief():
    return ContentBrief(campaign_id="c1", subject="s", angle="a", key_message="m", channels=(Channel.X,), cta="go")


def test_vibexgen_has_no_endpoint_in_the_store_build_and_makes_no_request(mas, monkeypatch, no_http):
    monkeypatch.delenv("VIBEXGEN_BASE_URL", raising=False)
    monkeypatch.setenv("VIBEXGEN_API_KEY", "k")
    gen = clients.VibexgenGenerator.from_env()
    assert gen.base_url == ""
    concept = gen.generate_concept(_brief())
    assert concept.hook == "m"                                           # the brief's own message, as on any failed call
    assert gen.render_reel(_brief(), concept)["error"] == clients.VIBEXGEN_NOT_CONFIGURED
    assert gen.generate_image(_brief(), concept) == {}
    assert gen.draft_text(_brief(), ContentConcept(hook="h", narrative="n", key_points=()), Channel.X)
    pub = clients.VibexgenPublisher.from_env()
    assert pub.can_publish(Channel.INSTAGRAM) is False
    d = pub.publish(ChannelDraft(channel=Channel.INSTAGRAM, text="t", media_url="https://m.example/v.mp4"))
    assert d.error == clients.VIBEXGEN_NOT_CONFIGURED
    assert no_http == []


def test_a_user_named_vibexgen_endpoint_still_works_in_the_store_build(mas, monkeypatch, no_http):
    monkeypatch.setenv("VIBEXGEN_BASE_URL", "https://gen.example")
    monkeypatch.setenv("VIBEXGEN_API_KEY", "k")
    assert clients.VibexgenPublisher.from_env().can_publish(Channel.INSTAGRAM) is True
    clients.VibexgenGenerator.from_env().generate_concept(_brief())
    assert no_http == ["https://gen.example/api/chat"]


def test_the_demo_inspection_has_no_default_target_in_the_store_build(mas):
    with pytest.raises(ValueError, match="no inspection target"):
        di.demo_inspection_mission(fetch=lambda b, p: None)


def test_the_demo_inspection_keeps_its_default_target_elsewhere(default_build):
    seen = set()
    out = di.demo_inspection_mission(fetch=lambda b, p: seen.add(b) or None, govern=False)
    assert seen == {di.DEMO_INSPECTION_TARGET} and out["inspection"]["target"] == di.DEMO_INSPECTION_TARGET


def test_a_named_inspection_target_is_read_in_the_store_build(mas):
    seen = set()
    di.demo_inspection_mission("https://mine.example", fetch=lambda b, p: seen.add(b) or None, govern=False)
    assert seen == {"https://mine.example"}
