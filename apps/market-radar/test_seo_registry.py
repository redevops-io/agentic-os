"""The own-sites registry: the shipped file is valid, and every rule that keeps a guess out of it refuses what it should."""
from __future__ import annotations

import copy
import importlib

import pytest

reg = importlib.import_module("market-radar.seo_registry")
UNKNOWN_ = "UNKNOWN"


def _doc():
    return copy.deepcopy(reg.load())


def test_shipped_registry_is_valid_and_lists_the_five_sites():
    doc = reg.load()
    assert [d["domain"] for d in doc["domains"]] == ["redevops.io", "redevops.app", "quantify.club", "telegrambot.ai", "nutrients.tech"]
    assert reg.origins(doc) == "https://redevops.io,https://redevops.app,https://quantify.club,https://telegrambot.ai,https://nutrients.tech"
    for d in doc["domains"]:
        assert set(d["baseline"]) == set(reg.BASELINE_FIELDS)
        for v in d["baseline"].values():                       # nothing is a number without saying where it came from
            assert reg.is_unknown(v) or {"value", "measured_on", "source"} <= set(v)
        for c in d["competitors"]:
            assert c["basis"] and c["verified_on"]


def test_domain_entry_carries_the_defaults():
    e = reg.domain(reg.load(), "quantify.club")
    assert e["base_branch"] == "master" and e["max_pages"] >= 1 and e["freshness_days"] >= 1


@pytest.mark.parametrize("mutate, expect", [
    (lambda d: d["domains"][0]["baseline"].__setitem__("visitors_30d", 260), "baseline.visitors_30d must be UNKNOWN"),
    (lambda d: d["domains"][0]["baseline"].__setitem__("visitors_30d", {"value": 260, "measured_on": "2026-12-06"}), "source must say"),
    (lambda d: d["domains"][0]["baseline"].__setitem__("visitors_30d", {"value": "many", "measured_on": "2026-12-06", "source": "x"}), "value must be a number"),
    (lambda d: d["domains"][0]["baseline"].pop("indexed_pages"), "baseline.indexed_pages is missing"),
    (lambda d: d["domains"][0]["baseline"].__setitem__("rank", UNKNOWN_), "not a known field"),
    (lambda d: d["domains"][0].__setitem__("origin", "http://redevops.io"), "origin must be https://redevops.io"),
    (lambda d: d["domains"][1].__setitem__("domain", "redevops.io"), "listed twice"),
    (lambda d: d["domains"][0].__setitem__("repo", "not a repo"), "repo must be owner/name"),
    (lambda d: d["domains"][0]["content_inventory"].__setitem__("sitemap_url", "https://elsewhere.example/sitemap.xml"), "sitemap_url"),
    (lambda d: d["domains"][0].__setitem__("target_queries", []), "target_queries"),
    (lambda d: d["domains"][0].__setitem__("target_queries", ["a b", "A B"]), "duplicates"),
    (lambda d: d["domains"][0].__setitem__("competitors", [{"name": "X", "url": "https://x.example/", "basis": "a guess"}]), "verified_on"),
    (lambda d: d["domains"][0].__setitem__("competitors", [{"name": "X", "url": "https://x.example/", "verified_on": "2026-12-06"}]), "basis"),
    (lambda d: d["domains"][0].__setitem__("competitors", [{"name": "Us", "url": "https://blog.redevops.io/", "basis": "our own blog page",
                                                              "verified_on": "2026-12-06"}]), "on the site itself"),
    (lambda d: d["domains"][0].__setitem__("private_paths", ["admin"]), "private_paths"),
    (lambda d: d.__setitem__("schema_version", 2), "schema_version"),
])
def test_invalid_registries_are_refused(mutate, expect):
    doc = _doc()
    mutate(doc)
    with pytest.raises(reg.RegistryError) as e:
        reg.validate(doc)
    assert any(expect in p for p in e.value.problems), e.value.problems


def test_a_measured_baseline_with_provenance_is_accepted():
    doc = _doc()
    doc["domains"][0]["baseline"]["pages_in_sitemap"] = {"value": 120, "measured_on": "2026-12-06", "source": "market-intelligence technical audit"}
    assert reg.validate(doc)
