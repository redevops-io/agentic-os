"""Unknown stays unknown: relevance without an embedder, citations nobody reviewed, visibility nobody can read, and every comparison
that touches one of them. A measured value always says where it came from."""
from __future__ import annotations

import datetime as _dt
import importlib
import json

import pytest

measure = importlib.import_module("market-radar.seo_measure")
weekly = importlib.import_module("market-radar.seo_weekly")
reg = importlib.import_module("market-radar.seo_registry")
U = "UNKNOWN"
ENTRY = {"domain": "shop.example.com", "origin": "https://shop.example.com", "target_queries": ["portfolio optimization", "efficient frontier"],
         "competitors": [], "citation_engines": ["perplexity", "claude"]}
PAGES = {"/": "<html><head><title>Portfolio optimization tools</title></head><body><h1>Optimize a portfolio</h1>" + "<p>text</p>" * 200 + "</body></html>",
         "/frontier/": "<html><head><title>Efficient frontier explained</title></head><body><h1>The efficient frontier</h1><p>short</p></body></html>"}


class FakeEmbedder:
    name = "fake-hash-embedder"

    def __init__(self, revision="r1"):
        self.revision = revision

    def embed(self, texts):
        out = []
        for t in texts:
            words = set(t.lower().split())
            out.append([1.0 if w in words else 0.0 for w in ("portfolio", "optimization", "efficient", "frontier", "relevance", "recipe")] + [0.1])
        return out


class BrokenEmbedder(FakeEmbedder):
    def embed(self, texts):
        raise RuntimeError("down")


def spec(e):
    return measure.EmbedderSpec(e, "fake/model", getattr(e, "revision", ""), "http://127.0.0.1:9/v1/embeddings")


def test_without_an_embedder_every_relevance_is_unknown_never_zero():
    r = measure.query_relevance(ENTRY, PAGES, None)
    assert r["provenance"]["model_id"] == U and "MI_RELEVANCE_EMBEDDER" in r["provenance"]["reason"]
    for q in r["queries"]:
        assert q["best_pages"] == []
        assert all(row["relevance"] == U and row["source"].startswith("unavailable:") for row in q["best_lexical"])
    # the lexical reading needs no model and is still measured
    assert r["queries"][0]["best_lexical"][0]["page"] == "/" and r["queries"][0]["best_lexical"][0]["lexical"] == 1.0


def test_with_an_embedder_every_reading_records_model_version_and_endpoint():
    r = measure.query_relevance(ENTRY, PAGES, spec(FakeEmbedder()))
    assert r["provenance"] == {"model_id": "fake/model", "version": "r1", "endpoint": "http://127.0.0.1:9/v1/embeddings"}
    best = r["queries"][1]["best_pages"][0]
    assert best["page"] == "/frontier/" and isinstance(best["relevance"], float)
    assert best["source"].startswith("embedding:") and best["embedder_revision"] == "r1" and best["page_text_hash"]
    # thin raw HTML is a measured content-gap reason; the uncalibrated similarity is never one
    assert r["queries"][1]["content_gap"]["state"] == "candidate"
    assert any("characters of visible text" in x for x in r["queries"][1]["content_gap"]["reasons"])
    assert r["queries"][0]["content_gap"]["state"] == "no_gap_signal"


def test_a_failing_embedder_gives_unknown_with_the_reason():
    r = measure.query_relevance(ENTRY, PAGES, spec(BrokenEmbedder()))
    rows = [row for q in r["queries"] for row in q["best_lexical"]]
    assert rows and all(row["relevance"] == U and row["source"].startswith("unavailable:") for row in rows)
    assert all(q["best_pages"] == [] for q in r["queries"])


def test_embedder_from_env_refuses_an_endpoint_outside_the_trust_boundary():
    from agentic_os.market.synthetic_research.embedder import EmbedderRefused
    assert measure.embedder_from_env({}) is None
    with pytest.raises(EmbedderRefused):
        measure.embedder_from_env({"MI_RELEVANCE_EMBEDDER": "http:bge", "MI_RELEVANCE_ENDPOINT": "https://api.example.com"})
    s = measure.embedder_from_env({"MI_RELEVANCE_EMBEDDER": "http:bge", "MI_RELEVANCE_ENDPOINT": "http://127.0.0.1:8081",
                                   "MI_RELEVANCE_EMBEDDER_REVISION": "abc"})
    assert (s.model_id, s.version, s.endpoint) == ("bge", "abc", "http://127.0.0.1:8081/v1/embeddings")


def test_citations_are_unknown_until_a_person_reviews_them():
    q = measure.citation_queue(ENTRY, week="2026-W49")
    assert len(q["items"]) == 4 and all(i["cited"] == U and i["status"] == "pending_review" for i in q["items"])
    assert "Nothing in this workflow sends queries" in q["method"]
    none = measure.ingest_citation_reviews(q, [])
    assert none["ai_search_citations"] == U
    first, second = q["items"][0]["id"], q["items"][1]["id"]
    out = measure.ingest_citation_reviews(q, [
        {"id": first, "cited": True, "cited_urls": ["https://shop.example.com/"], "observed_on": "2026-12-06", "reviewer": "owner"},
        {"id": second, "cited": "yes", "observed_on": "2026-12-06", "reviewer": "owner"},          # not a boolean: refused
        {"id": "nope", "cited": False, "observed_on": "2026-12-06", "reviewer": "owner"},
    ])
    assert out["reviewed"] == 1 and out["pending"] == 3 and len(out["rejected"]) == 2
    assert out["ai_search_citations"] == {"value": 1, "of_reviewed": 1, "measured_on": "2026-12-06", "source": "manual review queue"}
    assert [i for i in out["items"] if i["id"] == second][0]["cited"] == U


class FakeGsc:
    def __init__(self, rows):
        self.rows = rows

    def connected(self):
        return True

    def sites(self):
        return ["sc-domain:shop.example.com"]

    def search_analytics(self, prop, **kw):
        return self.rows


def test_visibility_is_unknown_without_access_and_owner_values_need_provenance():
    v = measure.visibility(ENTRY, gsc_client=None)
    assert all(x == U for x in v["values"].values())
    assert "owner-provided input" in v["unknown_reasons"]["search_console_clicks_28d"]
    bad = measure.visibility(ENTRY, gsc_client=None, owner_inputs={"shop.example.com": {"visitors_30d": 260}})
    assert bad["values"]["visitors_30d"] == U and bad["owner_input_problems"]
    ok = measure.visibility(ENTRY, gsc_client=None, owner_inputs={"shop.example.com": {"visitors_30d": {"value": 260, "measured_on": "2026-12-01", "source": "Umami export"}}})
    assert ok["values"]["visitors_30d"] == {"value": 260, "measured_on": "2026-12-01", "source": "owner-provided: Umami export"}
    empty = measure.visibility(ENTRY, gsc_client=FakeGsc([]))
    assert empty["values"]["search_console_clicks_28d"] == U and "no rows" in empty["unknown_reasons"]["search_console_clicks_28d"]
    read = measure.visibility(ENTRY, gsc_client=FakeGsc([{"clicks": 3, "impressions": 40}, {"clicks": 1, "impressions": 2}]), today=_dt.date(2026, 12, 6))
    assert read["values"]["search_console_clicks_28d"] == {"value": 4, "measured_on": "2026-12-06", "source": "search-console-api:sc-domain:shop.example.com"}
    assert read["values"]["indexed_pages"] == U


def _snap(date, **metrics):
    m = {k: U for k in reg.BASELINE_FIELDS}
    m.update({k: {"value": v, "measured_on": date, "source": "test"} for k, v in metrics.items()})
    return {"domain": "shop.example.com", "date": date, "metrics": m}


def test_a_change_is_computed_only_between_two_measured_values():
    base = _snap("2026-12-06", pages_in_sitemap=0, technical_findings=6)
    cur = _snap("2027-01-05", pages_in_sitemap=12, visitors_30d=40)
    c = weekly.compare(base, cur)
    rows = {r["metric"]: r for r in c["rows"]}
    assert rows["pages_in_sitemap"]["change"] == 12
    assert rows["technical_findings"]["current"] == U and rows["technical_findings"]["change"] == U
    assert rows["visitors_30d"]["baseline"] == U and rows["visitors_30d"]["change"] == U
    assert rows["ai_search_citations"]["change"] == U
    assert c["day"] == 30 and c["milestone"] == "day-30"
    assert [m["milestone"] for m in c["next_milestones"]] == ["day-60", "day-90"]
    assert weekly.compare(base, _snap("2026-12-20"))["milestone"] == "interim"
    assert weekly.compare(base, _snap("2027-03-08"))["milestone"] == "day-90"
    nobase = weekly.compare(None, cur)
    assert nobase["day"] == U and all(r["change"] == U for r in nobase["rows"])


def test_baseline_md_block_is_read_and_a_bare_number_in_it_is_refused(tmp_path):
    good = "# Baseline\n\nprose\n\n```mi-baseline\n" + json.dumps({"date": "2026-12-06", "metrics": {
        "pages_in_sitemap": {"value": 0, "measured_on": "2026-12-06", "source": "live crawl"}, "indexed_pages": "UNKNOWN"}}) + "\n```\n"
    b = weekly.baseline_from_markdown(good)
    assert b["date"] == "2026-12-06" and b["metrics"]["indexed_pages"] == U
    assert weekly.baseline_from_markdown("# no block here") is None
    with pytest.raises(ValueError):
        weekly.baseline_from_markdown("```mi-baseline\n" + json.dumps({"date": "2026-12-06", "metrics": {"pages_in_sitemap": 3}}) + "\n```")
    # load order: the site's BASELINE.md block first, the registry last
    (tmp_path / "shop.example.com").mkdir()
    (tmp_path / "shop.example.com" / "BASELINE.md").write_text(good)
    entry = {**ENTRY, "baseline": {k: U for k in reg.BASELINE_FIELDS}}
    loaded, notes = weekly.load_baseline(entry, tmp_path)
    assert loaded["source"] == "BASELINE.md mi-baseline block" and notes == []
    (tmp_path / "shop.example.com" / "BASELINE.md").write_text("# prose only")
    loaded, notes = weekly.load_baseline(entry, tmp_path)
    assert loaded is None and any("no ```mi-baseline block" in n for n in notes)
