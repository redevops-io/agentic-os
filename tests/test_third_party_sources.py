"""Exact-version third-party sources before any installer is distributed (scripts/release/third_party_sources.py; owner decision 2026-12-25).

The registry answers are replayed from tests/fixtures/third_party_sources/responses.json, recorded once, anonymously, from PyPI, index/static.crates.io,
registry.npmjs.org, api.launchpad.net, python.org and github.com for the rows of tests/fixtures/third_party_sources/offer.md (taken verbatim from a real
snap build's SOURCE-OFFER.md). Nothing here touches the network: an address the fixture does not hold fails the test."""
from __future__ import annotations

import copy
import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "third_party_sources"
OFFER = (FIX / "offer.md").read_text(encoding="utf-8")
RESPONSES = json.loads((FIX / "responses.json").read_text(encoding="utf-8"))["responses"]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


T = _load("third_party_sources", ROOT / "scripts" / "release" / "third_party_sources.py")


class Replay:
    """The registries as recorded; `over` replaces or adds answers ({"kind url": {...}}), `None` makes an address unserved (404)."""

    def __init__(self, over: dict | None = None):
        self.r = {**RESPONSES, **(over or {})}
        self.asked: list[str] = []

    def _get(self, kind, url):
        key = f"{kind} {url}"
        self.asked.append(key)
        assert key in self.r, f"not in the recorded fixture (no live network in tests): {key}"
        v = self.r[key]
        if v is None or "not_served" in v:
            raise T.NotServed(url, None if v is None else v.get("not_served"), "" if v is None else v.get("why", ""))
        return v

    def json(self, url):
        v = self._get("json", url)
        return v["status"], copy.deepcopy(v["body"])

    def text(self, url):
        v = self._get("text", url)
        return v["status"], v["body"]

    def head(self, url):
        return self._get("head", url)["status"]

    def sha256(self, url):
        v = self._get("sha256", url)
        return v["status"], v["sha256"], v["size"]


def find(report, name):
    return next(c for c in report["components"] if c["name"] == name)


def keyfor(kind, fragment):
    return next(k for k in RESPONSES if k.startswith(kind + " ") and fragment in k)


# ── the recorded offer passes, and the report says what was asked ────────────────────────────────────────────────────────────────────

def test_the_recorded_offer_passes_with_every_digest_compared():
    rep, probs = T.check_offers({"railsapps_amd64.snap": [OFFER]}, http=Replay())
    assert probs == [], probs
    assert rep["summary"] == {"ok": 7} and rep["anonymous"] is True and rep["schema"] == T.SCHEMA
    by = {c["name"]: c for c in rep["components"]}
    assert {c["kind"] for c in rep["components"]} == {"pypi", "npm", "generic", "ubuntu", "crate"}
    for name in ("annotated-doc", "certifi", "react", "CPython", "adler2", "ahash"):
        assert by[name]["digest_match"] is True and by[name]["registry_digest"] == by[name]["offered_digest"], name
    assert by["CPython"]["digest_source"] == "downloaded and hashed"
    assert by["libgcc_s.so.1"]["registry_files"] and all(r["status"] == 200 for r in by["libgcc_s.so.1"]["requests"])
    for c in rep["components"]:
        assert c["requests"] and all("url" in r and "status" in r for r in c["requests"]), c["name"]
        assert c["installers"] == ["railsapps_amd64.snap"]


def test_copyleft_components_pointing_upstream_are_marked_not_refused():
    rep, probs = T.check_offers({"a": [OFFER]}, http=Replay())
    assert probs == []
    assert rep["upstream_only"] == ["certifi 2026.10.19", "libgcc_s.so.1 14.2.0-4ubuntu2~24.04.1"]
    hosted = OFFER.replace("https://files.pythonhosted.org/packages/a6/bd/1436c50cc46699de0230fbaacc1d1de7bfec413176099949e9d5112e88f2/certifi-2026.10.19.tar.gz",
                           "https://github.com/redevops-io/agentic-os/releases/download/r0prime-v9/certifi-2026.10.19.tar.gz")
    c = T.parse_offer(hosted)[0]
    rec = T.check_component(next(x for x in c if x["name"] == "certifi"), Replay({
        "sha256 https://github.com/redevops-io/agentic-os/releases/download/r0prime-v9/certifi-2026.10.19.tar.gz":
            {"status": 200, "sha256": find(T.check_offers({"a": [OFFER]}, http=Replay())[0], "certifi")["offered_digest"], "size": 1}}))
    assert rec["upstream_only"] is False and rec["result"] == "ok"


def test_limits_are_reported_and_explanatory_bullets_are_not_components():
    comps, probs, limits = T.parse_offer(OFFER)
    assert probs == [] and len(comps) == 7
    assert limits == [{"id": "L-LIBYAML", "text": next(l for l in OFFER.splitlines() if l.startswith("- L-LIBYAML:"))[len("- L-LIBYAML: "):]}]
    rep, _ = T.check_offers({"a": [OFFER]}, http=Replay())
    assert [x["id"] for x in rep["not_enumerated"]] == ["L-LIBYAML"]


# ── every way a source can be missing or wrong refuses ───────────────────────────────────────────────────────────────────────────────

def row(name):
    return next(l for l in OFFER.splitlines() if l.startswith(f"| {name} |"))


def swap(old, new):
    assert old in OFFER
    return OFFER.replace(old, new)


def refused(offer=OFFER, over=None, name=None):
    rep, probs = T.check_offers({"railsapps_amd64.snap": [offer]}, http=Replay(over))
    return rep, probs, (find(rep, name) if name else None)


def test_a_version_that_is_not_the_files_version_refuses_without_asking():
    r = row("annotated-doc")
    rep, probs, c = refused(swap(r, r.replace("| 0.0.5 |", "| 0.0.6 |")), name="annotated-doc")
    assert c["result"] == "mismatch" and c["requests"] == [] and any("is version 0.0.5, not 0.0.6" in p for p in probs)


@pytest.mark.parametrize("name", ["annotated-doc", "react", "adler2", "ahash", "CPython"])
def test_an_offered_digest_that_is_not_the_registrys_refuses(name):
    r = row(name)
    cells = [x.strip() for x in r.strip("|").split("|")]
    bad = ("sha512-" + "A" * 86 + "==") if cells[4].startswith("sha512-") else ("0" * 64)
    rep, probs, c = refused(swap(r, r.replace(cells[4], bad)), name=name)
    assert c["result"] == "mismatch" and c["digest_match"] is False, (c, probs)
    assert any(name in p for p in probs)


def test_a_pypi_release_without_that_file_or_not_published_refuses():
    k = keyfor("json", "pypi.org/pypi/annotated_doc")
    rep, probs, c = refused(over={k: {"status": 200, "body": {"urls": []}}}, name="annotated-doc")
    assert c["result"] == "missing" and any("has no file annotated_doc-0.0.5.tar.gz" in p for p in probs)
    rep, probs, c = refused(over={k: {"not_served": 404}}, name="annotated-doc")
    assert c["result"] == "missing" and any("PyPI does not publish" in p for p in probs) and c["requests"][0]["status"] == 404


def test_an_offered_address_that_is_not_served_refuses():
    for name, kind, frag in (("annotated-doc", "head", "annotated_doc-0.0.5.tar.gz"), ("react", "head", "react-18.3.1.tgz"),
                             ("adler2", "head", "static.crates.io/crates/adler2"), ("CPython", "sha256", "Python-3.12.10.tgz")):
        rep, probs, c = refused(over={keyfor(kind, frag): {"not_served": 404}}, name=name)
        assert c["result"] == "missing" and probs, name


def test_a_crate_version_the_index_does_not_list_refuses():
    k = next(x for x in RESPONSES if x.startswith("text ") and x.endswith("/adler2"))
    rep, probs, c = refused(over={k: {"status": 200, "body": '{"name":"adler2","vers":"2.0.0","cksum":"' + "1" * 64 + '"}'}}, name="adler2")
    assert c["result"] == "missing" and any("does not list adler2 2.0.1" in p for p in probs)


def test_an_ubuntu_source_version_the_archive_does_not_publish_refuses():
    k = keyfor("json", "getPublishedSources")
    rep, probs, c = refused(over={k: {"status": 200, "body": {"entries": []}}}, name="libgcc_s.so.1")
    assert c["result"] == "missing" and any("does not publish source gcc-14 14.2.0-4ubuntu2~24.04.1" in p for p in probs)


def test_a_component_named_without_a_source_refuses():
    offer = OFFER.replace("## 4. Shipped components for which no corresponding source is named in this file\n",
                          "## 4. Shipped components for which no corresponding source is named in this file\n\n"
                          "- scheduler (version unknown) (MIT): version unknown (banner only): the source package cannot be named\n")
    rep, probs, c = refused(offer, name="scheduler")
    assert c["result"] == "no-source" and any("scheduler (version unknown): shipped with no source named" in p for p in probs)


@pytest.mark.parametrize("url,text", [
    ("https://files.pythonhosted.org/packages/5a/8e/38aa427ed5402449e226975b649c5dc73ccadfefeb95e6aecb8f8ea4b6b6/annotated_doc-0.0.5-py3-none-any.whl",
     "is not a source distribution"),
    ("http://files.pythonhosted.org/x/annotated_doc-0.0.5.tar.gz", "is not an https address"),
    ("see the vendor", "is not an https address"),
    ("https://example.org/annotated_doc-latest.tar.gz", "does not name version '0.0.5'"),
])
def test_an_address_that_cannot_carry_the_exact_source_refuses(url, text):
    r = row("annotated-doc")
    cells = [x.strip() for x in r.strip("|").split("|")]
    rep, probs, c = refused(swap(r, r.replace(cells[3], url)), name="annotated-doc")
    assert any(text in p for p in probs), probs


def test_a_crate_address_for_another_crate_or_version_refuses():
    r = row("adler2")
    rep, probs, c = refused(swap(r, r.replace("/adler2/2.0.1/", "/adler2/2.0.0/")), name="adler2")
    assert any("crate address is version 2.0.0" in p for p in probs) and c["requests"] == []


@pytest.mark.parametrize("mutate,text", [
    (lambda o: o.replace("### Python (PyPI) distributions (2)", "### Python (PyPI) distributions (3)"), "its heading says 3 components, the table has 2"),
    (lambda o: o.replace(row("react"), row("react").rstrip(" |") + " | extra |"), "a row with 6 columns"),
    (lambda o: o.replace("## 2. Third-party components shipped inside the sidecar and the launcher", "## Two"), "has no section 2"),
    (lambda o: o.replace("| component | version | declared licence | source | sha256 / integrity |", "| a | b | c | d | e |", 1), "unexpected table header"),
])
def test_an_offer_formatted_so_a_row_could_slip_past_refuses(mutate, text):
    _, probs, _ = T.parse_offer(mutate(OFFER))
    assert any(text in p for p in probs), probs


def test_an_installer_that_cannot_be_opened_or_has_no_offer_refuses_and_problems_name_each_installer():
    rep, probs = T.check_offers({"a.deb": None, "b.deb": []}, http=Replay())
    assert any("a.deb: could not be opened" in p for p in probs) and any("b.deb: no SOURCE-OFFER.md" in p for p in probs)
    r = row("annotated-doc")
    bad = swap(r, r.replace("| 0.0.5 |", "| 0.0.6 |"))
    rep, probs = T.check_offers({"x_amd64.snap": [bad], "x_arm64.snap": [bad]}, http=Replay())
    assert sorted(p.split(":")[0] for p in probs if "annotated-doc" in p) == ["x_amd64.snap", "x_arm64.snap"]
    assert find(rep, "annotated-doc")["installers"] == ["x_amd64.snap", "x_arm64.snap"]


# ── the live client: anonymous, https only, bounded ──────────────────────────────────────────────────────────────────────────────────

class FakeResp(io.BytesIO):
    def __init__(self, status=200, body=b"{}"):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_the_client_sends_no_credentials_and_retries_then_gives_up(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "should-never-be-sent")
    http = T.Http(sleep=lambda s: None)
    seen = []

    def open_(req, timeout=None):
        seen.append((req.full_url, dict(req.header_items()), timeout))
        if len(seen) < 3:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, None)
        return FakeResp(200, b'{"ok": 1}')
    monkeypatch.setattr(http.opener, "open", open_)
    assert http.json("https://pypi.org/pypi/x/1/json") == (200, {"ok": 1})
    assert len(seen) == 3 and all("Authorization" not in h and "authorization" not in {k.lower() for k in h} for _, h, _ in seen)
    assert all(t == T.TIMEOUT for _, _, t in seen) and all(h.get("User-agent") == T.USER_AGENT for _, h, _ in seen)
    seen.clear()
    monkeypatch.setattr(http.opener, "open", lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 503, "x", {}, None)))
    with pytest.raises(T.NotServed) as e:
        http.head("https://static.crates.io/crates/a/a-1.crate")
    assert e.value.status == 503
    with pytest.raises(T.NotServed):
        http.head("http://example.org/x")


def test_a_server_that_refuses_head_is_asked_for_one_byte(monkeypatch):
    http = T.Http(sleep=lambda s: None)
    calls = []

    def open_(req, timeout=None):
        calls.append((req.get_method(), req.get_header("Range")))
        if req.get_method() == "HEAD":
            raise urllib.error.HTTPError(req.full_url, 405, "no", {}, None)
        return FakeResp(206)
    monkeypatch.setattr(http.opener, "open", open_)
    assert http.head("https://example.org/x-1.tgz") == 206 and calls == [("HEAD", None), ("GET", "bytes=0-0")]


def test_a_redirect_off_https_is_refused():
    h = T._HttpsOnly()
    import urllib.request
    with pytest.raises(T.NotServed):
        h.redirect_request(urllib.request.Request("https://a.example/x"), None, 302, "Found", {}, "http://b.example/x")


def test_the_report_concurrency_is_capped():
    import concurrent.futures
    seen = {}
    real = concurrent.futures.ThreadPoolExecutor

    def capped(max_workers):
        seen["n"] = max_workers
        return real(max_workers=max_workers)
    T.concurrent.futures.ThreadPoolExecutor, old = capped, T.concurrent.futures.ThreadPoolExecutor
    try:
        T.check_offers({"a": [OFFER]}, http=Replay(), workers=500)
    finally:
        T.concurrent.futures.ThreadPoolExecutor = old
    assert seen["n"] == 16


# ── wired into every publish path ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_source_gate_writes_the_report_on_refusal_too(tmp_path):
    G = _load("source_gate", ROOT / "scripts" / "release" / "source_gate.py")
    r = row("annotated-doc")
    probs = G.third_party_problems({"a.snap": [swap(r, r.replace("| 0.0.5 |", "| 0.0.6 |"))]}, tmp_path / "rep.json", Replay())
    assert probs and json.loads((tmp_path / "rep.json").read_text())["summary"] == {"mismatch": 1, "ok": 6}


def test_release_manifest_checks_the_third_party_sources_of_every_non_snap_installer(tmp_path, monkeypatch):
    RM = _load("release_manifest_tp", ROOT / "scripts" / "release" / "release_manifest.py")
    gate = RM._gate()
    for n in ("App_amd64.deb", "App.AppImage", "App.msi"):
        (tmp_path / n).write_bytes(b"x")
    doc = {"groups": {
        "linux-deb": {"status": "qualified", "source": {"commit": "c" * 40}, "artifacts": [{"file": "App_amd64.deb", "role": "installer"}]},
        "windows": {"status": "qualified", "source": {"commit": "c" * 40}, "artifacts": [{"file": "App.msi", "role": "installer"}]},
        "snap": {"status": "qualified", "source": {"commit": "c" * 40}, "artifacts": [{"file": "railsapps_1_amd64.snap", "role": "installer"}]}}}
    got = {}
    monkeypatch.setattr(gate, "licences_problems", lambda p, commit: [])
    monkeypatch.setattr(gate, "bundle_problems", lambda n, g, d: [])
    monkeypatch.setattr(gate, "offer_texts", lambda p: [f"offer of {p.name}"])
    monkeypatch.setattr(gate, "third_party_problems", lambda offers, report=None, http=None: got.update(offers=offers, report=report) or ["TP"])
    out = RM.source_problems(doc, ["linux-deb", "windows", "snap"], tmp_path, tmp_path / "r.json")
    assert out == ["TP"]
    assert got["offers"] == {"linux-deb/App_amd64.deb": ["offer of App_amd64.deb"], "windows/App.msi": ["offer of App.msi"]}
    assert got["report"] == tmp_path / "r.json"


def _steps(wf, job):
    return yaml.safe_load((ROOT / ".github" / "workflows" / wf).read_text(encoding="utf-8"))["jobs"][job]["steps"]


@pytest.mark.parametrize("wf,job,needle", [
    ("snap-railsapps.yml", "publish", "source_gate.py snap-sources-published"),
    ("release-publish.yml", "publish", "--files publish \\"),
])
def test_both_publish_workflows_run_the_check_and_keep_the_report(wf, job, needle):
    steps = _steps(wf, job)
    gate = next(i for i, s in enumerate(steps) if needle in str(s.get("run", "")))
    assert '--third-party-report "$RUNNER_TEMP/third-party-sources.json"' in steps[gate]["run"]
    keep = next(i for i, s in enumerate(steps) if "upload-artifact" in str(s.get("uses", "")) and s.get("with", {}).get("name") == "third-party-sources-report")
    assert keep > gate and "always()" in steps[keep]["if"] and steps[keep]["with"]["path"] == "${{ runner.temp }}/third-party-sources.json"
