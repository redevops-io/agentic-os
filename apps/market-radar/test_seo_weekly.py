"""The weekly run end to end against the fixture site: a snapshot whose measured metrics carry their source and whose unmeasured
ones are UNKNOWN, recommendations, a pull request plan on the registered repository, and the files the scheduled job publishes."""
from __future__ import annotations

import datetime as _dt
import importlib
import json

import pytest
import yaml

weekly = importlib.import_module("market-radar.seo_weekly")
audit_mod = importlib.import_module("market-radar.seo_audit")
fixture = importlib.import_module("market-radar.test_seo_audit")
reg = importlib.import_module("market-radar.seo_registry")
U = "UNKNOWN"


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    import agentic_os.safe_url as su
    monkeypatch.setattr(su, "_default_resolver", lambda h: ["93.184.216.34"])


def entry():
    return {**fixture.ENTRY, "repo": "example-org/shop-web", "base_branch": "main", "positioning": "A shop that sells example things.",
            "target_queries": ["example things"], "competitors": [], "citation_engines": ["perplexity"],
            "baseline": {k: U for k in reg.BASELINE_FIELDS}}


def test_run_domain_measures_what_it_can_and_leaves_the_rest_unknown():
    s = fixture.Site()
    snap = weekly.run_domain(entry(), fetch=s.fetch, fetch_as=s.fetch_as, gsc_client=None, today=_dt.date(2026, 12, 6), registry_version="t")
    assert snap["schema"] == weekly.SNAPSHOT_SCHEMA and snap["audit_status"] == "done"
    m = snap["metrics"]
    assert m["pages_in_sitemap"] == {"value": 6, "measured_on": "2026-12-06", "source": "market-intelligence technical audit"}
    assert m["broken_internal_links"]["value"] == 1 and m["search_crawlers_blocked"]["value"] == 1
    for k in ("search_console_clicks_28d", "search_console_impressions_28d", "indexed_pages", "ai_search_citations", "visitors_30d", "conversions_30d"):
        assert m[k] == U, k
    assert snap["relevance"]["provenance"]["model_id"] == U
    assert snap["recommendations"]["plan_kind"] == "changes"


def test_the_command_writes_snapshot_comparison_queue_and_pr_plan(tmp_path, monkeypatch):
    s = fixture.Site()
    monkeypatch.setattr(audit_mod, "_fetch", s.fetch)
    monkeypatch.setattr(audit_mod, "_fetch_as", s.fetch_as)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GSC_SA_KEY_FILE", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("MI_RELEVANCE_EMBEDDER", raising=False)
    regfile = tmp_path / "sites.yaml"
    e = entry()
    for k in ("freshness_days", "max_pages", "max_link_checks"):
        e.pop(k)
    regfile.write_text(yaml.safe_dump({"schema_version": 1, "registry_version": "t1", "defaults": {"max_pages": 50}, "domains": [e]}))
    out = tmp_path / "out"
    rc = weekly.main(["run", "--registry", str(regfile), "--out", str(out), "--prs", "open", "--date", "2026-12-06"], pr_token=None)
    assert rc == 0
    d = out / "shop.example.com"
    snap = json.loads((d / "snapshot.json").read_text())
    assert snap["registry_version"] == "t1"
    cmp_ = json.loads((d / "comparison.json").read_text())
    assert cmp_["baseline_date"] == U and all(r["change"] == U for r in cmp_["rows"])
    pr = json.loads((d / "pr.json").read_text())
    # no token in this environment: nothing is opened, and the reason names what the owner must provide
    assert pr["outcome"] == "not_opened" and "MI_SITE_PR_TOKEN" in pr["detail"] and pr["draft"] is True
    assert (d / "recommendations.md").read_text().startswith("# Market Intelligence recommendations for shop.example.com")
    assert json.loads((d / "citation_queue.json").read_text())["ai_search_citations"] == U
    assert "shop.example.com" in (out / "SUMMARY.md").read_text()


def test_validate_and_sites_commands(capsys):
    assert weekly.main(["validate"]) == 0
    assert weekly.main(["sites"]) == 0
    assert "https://quantify.club" in capsys.readouterr().out


def test_public_output_never_carries_a_private_path(tmp_path, monkeypatch):
    s = fixture.Site()
    snap = weekly.run_domain(entry(), fetch=s.fetch, fetch_as=s.fetch_as, gsc_client=None, today=_dt.date(2026, 12, 6))
    assert any(f["code"] == "PRIVATE_EXPOSED" for f in snap["technical"]["findings"])
    public = json.dumps(weekly.redact(snap))
    assert "/admin/" not in public and "PRIVATE_EXPOSED:redacted" in public
    assert "/admin/" in json.dumps(snap, default=str)                     # the unredacted snapshot (and the private PR) keep it
