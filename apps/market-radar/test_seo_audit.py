"""The weekly technical audit against an in-memory fixture site with known defects: every defect is found with a check, training
crawlers are reported but never turned into a recommendation, and after the site is "fixed" the loop's own verify step passes."""
from __future__ import annotations

import datetime as _dt
import importlib
import json

import pytest

audit = importlib.import_module("market-radar.seo_audit")
loop = importlib.import_module("market-radar.loop")
SITE = "https://shop.example.com"
TODAY = _dt.date(2026, 12, 6)
HTML = {"content-type": "text/html; charset=utf-8"}


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    import agentic_os.safe_url as su
    monkeypatch.setattr(su, "_default_resolver", lambda h: ["93.184.216.34"])


def page(path, *, links=(), jsonld=None, date=None, title="A title of a sensible length for search",
         desc="A description that says what the page is for, long enough to be shown in a result."):
    ld = "".join(f'<script type="application/ld+json">{j}</script>' for j in (jsonld or []))
    meta = f'<meta property="article:modified_time" content="{date}">' if date else ""
    return (f'<html><head><title>{title}</title><meta name="description" content="{desc}"><link rel="canonical" href="{SITE}{path}">'
            f'{meta}{ld}</head><body><h1>Heading</h1>{"".join(f"<a href={chr(34)}{l}{chr(34)}>l</a>" for l in links)}</body></html>')


ORG_OK = json.dumps({"@context": "https://schema.org", "@type": "Organization", "name": "Shop", "url": SITE})
ORG_BAD = json.dumps({"@context": "https://schema.org", "@type": "Organization", "name": "Shop"})


class Site:
    def __init__(self):
        self.robots = "User-agent: *\nAllow: /\n\nUser-agent: PerplexityBot\nDisallow: /\n\nUser-agent: GPTBot\nDisallow: /\n"
        self.lastmod = "2019-01-01"
        self.pages = {
            "/": page("/", links=["/about/", "/blog/", "/a/", "/b/", "/c/", "/missing/", "/unlisted/", "/cdn-cgi/l/email-protection"], jsonld=[ORG_OK],
                      date="2026-11-30"),
            "/about/": page("/about/", links=["/"], jsonld=[ORG_BAD, "{not json"], date="2026-11-01"),
            "/blog/": page("/blog/", links=["/"], date="2019-05-01"),
            "/a/": page("/a/", links=["/"]), "/b/": page("/b/", links=["/"]), "/c/": page("/c/", links=["/"]),
            "/unlisted/": page("/unlisted/", links=["/"]),
            "/admin/": "<html>secret</html>",
        }
        self.listed = ["/", "/about/", "/blog/", "/a/", "/b/", "/c/"]
        self.soft404 = True
        self.www_ok = True
        self.http_redirects = True
        self.requests = []

    def sitemap(self):
        rows = "".join(f"<url><loc>{SITE}{p}</loc><lastmod>{self.lastmod if isinstance(self.lastmod, str) else self.lastmod[p]}</lastmod></url>"
                       for p in self.listed)
        return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'

    def fetch(self, url):
        self.requests.append(url)
        if url == "http://shop.example.com/":
            return (301, "", {"location": SITE + "/"}) if self.http_redirects else (200, self.pages["/"], HTML)
        if url == "https://www.shop.example.com/":
            return (200, self.pages["/"], HTML) if self.www_ok else (301, "", {"location": SITE + "/"})
        path = url[len(SITE):] or "/"
        if path == "/robots.txt":
            return 200, self.robots, {"content-type": "text/plain"}
        if path == "/sitemap.xml":
            return 200, self.sitemap(), {"content-type": "application/xml"}
        if path in self.pages:
            return 200, self.pages[path], HTML
        if path == "/missing/":
            return 404, "not found", HTML
        if path.startswith("/cdn-cgi/"):
            raise AssertionError("the CDN's own endpoints are never requested")
        return (200, "<html><body>app shell</body></html>", HTML) if self.soft404 else (404, "not found", HTML)

    def fetch_as(self, url, ua):
        return (403, "", {}) if "PerplexityBot" in ua else (200, "", HTML)


ENTRY = {"domain": "shop.example.com", "origin": SITE, "content_inventory": {"sitemap_url": SITE + "/sitemap.xml"}, "private_paths": ["/admin/"],
         "freshness_days": 365, "max_pages": 50, "max_link_checks": 50}


def run(site):
    out = audit.technical_audit(ENTRY, fetch=site.fetch, fetch_as=site.fetch_as, today=TODAY)
    assert out["status"] == "done", out
    return out["site_audit"]


def test_every_seeded_defect_is_found_with_a_check():
    s = Site()
    a = run(s)
    codes = a["by_code"]
    for code in ("ROBOTS_SITEMAP", "SEARCH_CRAWLER_BLOCKED", "STRUCTURED_DATA", "STALE", "LASTMOD_UNIFORM", "BROKEN_LINK", "NOT_IN_SITEMAP",
                 "SOFT_404", "WWW_REDIRECT", "PRIVATE_EXPOSED"):
        assert code in codes, (code, codes)
    assert "HTTPS_REDIRECT" not in codes
    by_id = {f["id"]: f for f in a["findings"]}
    assert by_id["SEARCH_CRAWLER_BLOCKED:PerplexityBot"]["severity"] == "high"
    assert by_id["NOT_IN_SITEMAP:/unlisted/"]["check"] == {"kind": "in_sitemap", "path": "/unlisted/"}
    assert by_id["BROKEN_LINK:/"]["check"]["targets"] == ["/missing/"]
    assert "lacks url" in by_id["STRUCTURED_DATA:/about/"]["detail"] and "not valid JSON" in by_id["STRUCTURED_DATA:/about/"]["detail"]
    assert all(f.get("check", {}).get("kind") for f in a["findings"])
    # each address is read once per audit, however many steps need it
    assert len(s.requests) == len(set(s.requests))


def test_training_crawlers_are_reported_as_they_are_and_never_recommended():
    a = run(Site())
    assert a["crawler_access"]["training"]["GPTBot"] == "disallowed"
    assert a["crawler_access"]["training"]["ClaudeBot"] == "allowed"
    assert not any("GPTBot" in f["id"] or "ClaudeBot" in f["id"] for f in a["findings"])
    recs = loop.recommend({"site_audit": a})["recommendations"]
    assert not any("GPTBot" in json.dumps(it) for it in recs["items"])
    # the edge refusal of a user-agent string is a lead in the notes, not a finding
    assert a["crawler_access"]["search"]["PerplexityBot"]["edge_status"] == 403
    assert any("PerplexityBot" in n for n in a["notes"])


def test_freshness_counts_undated_pages_as_unknown():
    s = Site()
    s.lastmod = {p: "" for p in s.listed}
    a = run(s)
    # "/" and "/about/" state a date, "/blog/" states an old one; /a/ /b/ /c/ state none: UNKNOWN, neither fresh nor stale
    assert a["freshness"] == {"fresh": 2, "stale": 1, "unknown": 3}


def test_a_site_that_does_not_answer_is_not_reported_as_empty():
    def down(url):
        raise ConnectionError("no route")
    out = audit.technical_audit(ENTRY, fetch=down, fetch_as=None, today=TODAY)
    weekly = importlib.import_module("market-radar.seo_weekly")
    m = weekly.technical_metrics(out, "2026-12-06")
    assert m["pages_in_sitemap"] == "UNKNOWN" and m["search_crawlers_blocked"] == "UNKNOWN"
    assert out["site_audit"]["transport_errors"]
    assert out["site_audit"]["crawler_access"]["search"]["Googlebot"]["robots"] == "UNKNOWN"


def test_after_the_fix_the_loop_verify_step_passes_on_the_new_findings():
    s = Site()
    a = run(s)
    recs = loop.recommend({"site_audit": a, "max_items": 30})["recommendations"]
    approved = {"site": SITE, "items": recs["items"], "digest": recs["digest"]}
    before = loop.verify_change({"change_plan_approved": approved}, fetch=s.fetch)
    assert before["status"] == "error" and before["error"] == "not_implemented"
    # fix everything on the "live" site
    s.robots = "User-agent: *\nAllow: /\n\nUser-agent: GPTBot\nDisallow: /\nSitemap: https://shop.example.com/sitemap.xml\n"
    recent = (_dt.date.today() - _dt.timedelta(days=10)).isoformat()      # verify reads the live site, so "fresh" is relative to today
    s.lastmod = {p: (_dt.date.today() - _dt.timedelta(days=i)).isoformat() for i, p in enumerate(["/", "/about/", "/blog/", "/a/", "/b/", "/c/", "/unlisted/"])}
    s.listed.append("/unlisted/")
    s.pages["/about/"] = page("/about/", links=["/"], jsonld=[ORG_OK], date="2026-11-01")
    s.pages["/blog/"] = page("/blog/", links=["/"], date=recent)
    s.pages["/"] = page("/", links=["/about/", "/blog/", "/a/", "/b/", "/c/", "/unlisted/"], jsonld=[ORG_OK], date="2026-11-30")
    s.pages.pop("/admin/")
    s.soft404, s.www_ok = False, False
    after = loop.verify_change({"change_plan_approved": approved}, fetch=s.fetch)
    assert after["status"] == "done", after
    again = run(s)
    assert again["findings"] == [], again["by_code"]


def test_structured_data_flags_rating_markup_for_a_person_without_calling_it_an_error():
    sd = audit.structured_data([json.dumps({"@context": "https://schema.org", "@type": "SoftwareApplication", "name": "X",
                                            "aggregateRating": {"@type": "AggregateRating", "ratingValue": 5}})])
    assert sd["errors"] == [] and sd["rating_markup"] == ["SoftwareApplication.aggregateRating"]
    bad = audit.structured_data([json.dumps({"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [{"name": "Home"}]})])
    assert any("BreadcrumbList item 1" in e for e in bad["errors"])
    graph = audit.structured_data([json.dumps({"@context": "https://schema.org", "@graph": [{"@type": "WebSite", "name": "S", "url": SITE},
                                                                                             {"@type": "Article"}]})])
    assert graph["types"] == ["Article", "WebSite"] and graph["errors"] == ["Article lacks headline"]


def test_a_site_without_a_sitemap_is_crawled_from_where_its_home_page_lands():
    pages = {"/research": page("/research", links=["/research/frontier"]), "/research/frontier": page("/research/frontier", links=["/gone"])}

    def fetch(url):
        if url == "http://shop.example.com/":
            return 307, "", {"location": "http://shop.example.com/research"}          # not https: a finding
        if url == "https://www.shop.example.com/":
            return 307, "", {"location": "https://www.shop.example.com/research"}     # a second copy: a finding
        path = url[len(SITE):] or "/"
        if path == "/":
            return 307, "", {"location": "/research"}
        if path in pages:
            return 200, pages[path], HTML
        return 404, "", HTML
    out = audit.technical_audit(ENTRY | {"private_paths": []}, fetch=fetch, fetch_as=None, today=TODAY)["site_audit"]
    assert out["crawled_pages"] == ["/research", "/research/frontier"]
    assert {"SITE", "HTTPS_REDIRECT", "WWW_REDIRECT", "BROKEN_LINK"} <= set(out["by_code"])
    assert "NOT_IN_SITEMAP" not in out["by_code"]                    # without a sitemap the SITE finding says it once
    assert out["crawler_access"]["search"]["Googlebot"] == {"robots": "allowed", "edge_status": "UNKNOWN"}
