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

    def digests(self, url):
        v = self._get("sha256", url)
        return v["status"], {"sha256": v["sha256"], **v.get("sri", {})}, v["size"]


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


GCC_FILES = {"50950080874a6ec6780dd60c243e21d9cda9d736bb32bca98d16095d27cc01b5", "cfece214c2fb790ef5f3baffb9a53e40618e7ae12d053610b251e94d77d08ade",
             "768c314c11eeab56ccebb91eb42ec4a41122fa94f0d83400126401942622197b"}
CERTIFI_SHA = "035c1e85572b141bf1c3a3eff0e33a8eb74917522f2559075ff8d2fea780a1ae"


def _add_hosted(offer: str, rows: list[str]) -> str:
    """The offer with more rows in its hosted-copies table (and the heading's count raised to match)."""
    import re as _re
    m = _re.search(r"### Exact source copies hosted with this version \((\d+)\)", offer)
    offer = offer.replace(m.group(0), f"### Exact source copies hosted with this version ({int(m.group(1)) + len(rows)})")
    last = [l for l in offer.splitlines() if l.startswith("| libgcc_s.so.1 |") and "orig.tar.gz" in l][0]
    return offer.replace(last, "\n".join([last] + rows))


def test_every_copyleft_component_names_its_hosted_exact_copy_and_it_is_on_the_release():
    rep, probs = T.check_offers({"a": [OFFER]}, http=Replay())
    assert probs == [] and rep["upstream_only"] == [] and rep["hosted_checked_against_release"] is False
    assert {h["component"]: h["status"] for h in rep["hosted_copies"]} == {"certifi 2026.10.19": "named, not checked against a release",
                                                                           "libgcc_s.so.1 14.2.0-4ubuntu2~24.04.1": "named, not checked against a release"}
    rep, probs = T.check_offers({"a": [OFFER]}, http=Replay(), hosted_assets=GCC_FILES | {CERTIFI_SHA, "f" * 64})
    assert probs == [] and {h["status"] for h in rep["hosted_copies"]} == {"ok"}
    assert find(rep, "libgcc_s.so.1")["hosted"]["sha256"] == sorted(GCC_FILES)
    rep, probs = T.check_offers({"a": [OFFER]}, http=Replay(), hosted_assets=GCC_FILES)           # certifi's copy is not on the release
    c = find(rep, "certifi")
    assert c["result"] == "hosted-copy-missing" and c["hosted"]["status"] == "missing" and len(probs) == 1 and "not on the release" in probs[0]


def test_a_copyleft_component_without_its_hosted_copy_or_with_another_file_refuses():
    bare = "\n".join(l for l in OFFER.splitlines() if not l.startswith(("| certifi | 2026.10.19 | MPL-2.0 | certifi-", "| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file) | gcc-14_")))
    bare = bare.replace("### Exact source copies hosted with this version (4)", "### Exact source copies hosted with this version (0)")
    rep, probs = T.check_offers({"a": [bare]}, http=Replay())
    assert rep["upstream_only"] == ["certifi 2026.10.19", "libgcc_s.so.1 14.2.0-4ubuntu2~24.04.1"] and len(probs) == 2
    assert all("names no hosted copy" in p for p in probs) and find(rep, "certifi")["result"] == "hosted-copy-missing"
    other = OFFER.replace(f"| certifi-2026.10.19.tar.gz | {CERTIFI_SHA} |", f"| certifi-2026.10.19.tar.gz | {'a' * 64} |")
    rep, probs = T.check_offers({"a": [other]}, http=Replay())
    assert find(rep, "certifi")["result"] == "mismatch" and "is not the exact source" in probs[0]
    short = OFFER.replace("| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file) | gcc-14_14.2.0.orig.tar.gz | 768c314c11eeab56ccebb91eb42ec4a41122fa94f0d83400126401942622197b |\n", "")
    short = short.replace("hosted with this version (4)", "hosted with this version (3)")
    rep, probs = T.check_offers({"a": [short]}, http=Replay())                                    # one file of the source package left out
    assert find(rep, "libgcc_s.so.1")["result"] == "mismatch" and len(probs) == 1
    stray = _add_hosted(OFFER, ["| leftpad | 1.0.0 | GPL-2.0-only | leftpad-1.0.0.tgz | " + "b" * 64 + " |"])
    rep, probs = T.check_offers({"a": [stray]}, http=Replay())
    assert probs == ["a: the hosted copy of leftpad 1.0.0 is of no component the offer lists"]
    _, p, _ = T.parse_offer(OFFER.replace("hosted with this version (4)", "hosted with this version (5)"))
    assert p == ["section 2 group 'hosted': its heading says 5 components, the table has 4 rows"]


def test_limits_are_reported_and_explanatory_bullets_are_not_components():
    comps, probs, limits = T.parse_offer(OFFER)
    assert probs == [] and len([c for c in comps if c["section"] != "hosted"]) == 7 and len([c for c in comps if c["section"] == "hosted"]) == 4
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
    assert c["result"] == "no-source" and c["reason"] == "version-unknown"
    assert any("scheduler (version unknown): shipped without a version" in p and "[reason version-unknown]" in p for p in probs)
    assert rep["no_source_by_reason"] == {"version-unknown": ["scheduler (version unknown)"]}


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


def test_release_manifest_can_check_the_third_party_sources_of_every_non_snap_installer(tmp_path, monkeypatch):
    RM = _load("release_manifest_tp", ROOT / "scripts" / "release" / "release_manifest.py")
    gate = RM._gate()
    for n in ("App_amd64.deb", "App.AppImage", "App.msi"):
        (tmp_path / n).write_bytes(b"x")
    doc = {"groups": {
        "linux-deb": {"status": "qualified", "source": {"commit": "c" * 40}, "artifacts": [{"file": "App_amd64.deb", "role": "installer"},
                                                                                         {"file": "x.crate", "role": "source", "sha256": "1" * 64}]},
        "windows": {"status": "qualified", "source": {"commit": "c" * 40}, "artifacts": [{"file": "App.msi", "role": "installer"}]},
        "snap": {"status": "qualified", "source": {"commit": "c" * 40}, "artifacts": [{"file": "railsapps_1_amd64.snap", "role": "installer"}]}}}
    got = {}
    monkeypatch.setattr(gate, "licences_problems", lambda p, commit: [])
    monkeypatch.setattr(gate, "bundle_problems", lambda n, g, d: [])
    monkeypatch.setattr(gate, "copies_problems", lambda n, g, d: [])
    monkeypatch.setattr(gate, "licences_texts", lambda p: ([f"offer of {p.name}"], [f"notices of {p.name}"]))
    monkeypatch.setattr(gate, "third_party_problems", lambda offers, report=None, http=None, hosted_assets=None, notices=None:
                        got.update(offers=offers, report=report, hosted=hosted_assets, notices=notices) or ["TP"])
    assert RM.THIRD_PARTY_CHECK_REQUIRED is False, "owner ruling 2026-12-26: required for the non-snap installers from the NEXT release"
    assert RM.source_problems(doc, ["linux-deb", "windows", "snap"], tmp_path, tmp_path / "r.json") == [] and got == {}, "opt-in: off by default"
    out = RM.source_problems(doc, ["linux-deb", "windows", "snap"], tmp_path, tmp_path / "r.json", third_party=True)
    assert out == ["TP"]
    assert got["offers"] == {"linux-deb/App_amd64.deb": ["offer of App_amd64.deb"], "windows/App.msi": ["offer of App.msi"]}
    assert got["notices"] == {"linux-deb/App_amd64.deb": ["notices of App_amd64.deb"], "windows/App.msi": ["notices of App.msi"]}
    assert got["hosted"] == {"1" * 64} and got["report"] == tmp_path / "r.json"
    got.clear()
    monkeypatch.setattr(RM, "THIRD_PARTY_CHECK_REQUIRED", True)            # the one switch for the next release
    assert RM.source_problems(doc, ["linux-deb"], tmp_path, tmp_path / "r.json") == ["TP"] and list(got["offers"]) == ["linux-deb/App_amd64.deb"]


def _steps(wf, job):
    return yaml.safe_load((ROOT / ".github" / "workflows" / wf).read_text(encoding="utf-8"))["jobs"][job]["steps"]


@pytest.mark.parametrize("wf,job,needle", [
    ("snap-railsapps.yml", "publish", "source_gate.py snap-sources-published"),
])
def test_the_snap_publish_runs_the_check_and_keeps_the_report(wf, job, needle):
    steps = _steps(wf, job)
    gate = next(i for i, s in enumerate(steps) if needle in str(s.get("run", "")))
    assert '--third-party-report "$RUNNER_TEMP/third-party-sources.json"' in steps[gate]["run"]
    keep = next(i for i, s in enumerate(steps) if "upload-artifact" in str(s.get("uses", "")) and s.get("with", {}).get("name") == "third-party-sources-report")
    assert keep > gate and "always()" in steps[keep]["if"] and steps[keep]["with"]["path"] == "${{ runner.temp }}/third-party-sources.json"


# ── review findings: nothing escapes by its spelling, nothing passes without the exact version ──────────────────────────────────────

FULL = (FIX / "offer-snap-amd64-full.md").read_text(encoding="utf-8")


def test_a_full_real_offer_parses_completely_and_its_one_unsourced_component_refuses():
    comps, probs, limits = T.parse_offer(FULL)
    assert probs == []
    by_section = {k: sum(1 for c in comps if c["section"] == k) for k in (2, 3, 4)}
    assert by_section == {2: 440, 3: 0, 4: 1}
    assert [c["name"] for c in comps if c["section"] == 4] == ["scheduler"]
    assert len(limits) == 8
    kinds = {}
    for c in comps:
        k, _, p = T.classify(c)
        kinds[k] = kinds.get(k, 0) + 1
        assert (p == []) == (c["section"] == 2), (c["name"], p)
    assert kinds == {"pypi": 23, "npm": 2, "generic": 3, "ubuntu": 2, "crate": 410, "none": 1}


@pytest.mark.parametrize("line,name,licence", [
    ("- foo 1.0 ((MIT OR Apache-2.0) AND Unicode-3.0): no source", "foo", "(MIT OR Apache-2.0) AND Unicode-3.0"),
    ("- bar (version unknown) (MIT): banner only", "bar", "MIT"),
])
def test_a_section_4_row_with_any_licence_is_a_component(line, name, licence):
    comps, _, _ = T.parse_offer(OFFER.replace("- The Ubuntu packages that the Snap package stages", line + "\n- The Ubuntu packages that the Snap package stages"))
    c = [x for x in comps if x["section"] == 4]
    assert [(x["name"], x["licence"]) for x in c] == [(name, licence)]


def test_section_4_prose_is_refused_unless_it_is_a_statement_another_gate_checks():
    offer = OFFER.replace("- The Ubuntu packages that the Snap package stages",
                          "- Microsoft Edge WebView2 Runtime standalone installer (embedded in the .exe): Microsoft software distributed as a binary\n"
                          "- Something else is shipped too\n- The Ubuntu packages that the Snap package stages")
    rep, probs = T.check_offers({"a": [offer]}, http=Replay())
    assert sum(1 for c in rep["components"] if c["section"] == 4) == 2 and len([p for p in probs if "no source named" in p]) == 2


@pytest.mark.parametrize("version,url", [
    ("3.0.1", "https://github.com/openssl/openssl/releases/download/openssl-3.0.16/openssl-3.0.16.tar.gz"),
    ("3.0", "https://github.com/openssl/openssl/releases/download/openssl-3.0.16/openssl-3.0.16.tar.gz"),
])
def test_a_generic_version_must_be_the_whole_version_in_the_file_name(version, url):
    c = {"section": 2, "group": "g", "name": "OpenSSL", "version": version, "licence": "", "url": url, "digest": "a" * 64}
    assert any("does not name version" in p for p in T.classify(c)[2])
    ok = dict(c, version="3.0.16")
    assert T.classify(ok)[2] == []


def test_a_generic_address_without_a_digest_refuses():
    c = {"section": 2, "group": "g", "name": "OpenSSL", "version": "3.0.16", "licence": "",
         "url": "https://github.com/openssl/openssl/releases/download/openssl-3.0.16/openssl-3.0.16.tar.gz", "digest": "not recorded"}
    assert any("gives no sha256 or integrity" in p for p in T.classify(c)[2])


def test_a_generic_integrity_value_is_compared_with_the_downloaded_bytes():
    url = "https://example.org/thing-1.2.3.tgz"
    c = {"section": 2, "group": "g", "name": "thing", "version": "1.2.3", "licence": "", "url": url, "digest": "sha512-abc="}
    good = Replay({f"sha256 {url}": {"status": 200, "sha256": "0" * 64, "size": 3, "sri": {"sha512-": "sha512-abc="}}})
    assert T.check_component(c, good)["result"] == "ok"
    bad = Replay({f"sha256 {url}": {"status": 200, "sha256": "0" * 64, "size": 3, "sri": {"sha512-": "sha512-xyz="}}})
    assert T.check_component(c, bad)["result"] == "mismatch"


@pytest.mark.parametrize("row_name,ok", [("annotated-doc", True), ("Annotated_Doc", True), ("some-other-project", False),
                                         ("Annotated doc helper (annotated-doc)", True), ("annotated-doc-extras", False)])
def test_a_pypi_row_must_be_of_the_sdists_project(row_name, ok):
    c = dict(T.parse_offer(OFFER)[0][0], name=row_name)
    assert (T.classify(c)[2] == []) is ok


def test_display_names_of_the_real_offer_bind_to_their_projects():
    comps = [c for c in T.parse_offer(FULL)[0] if c["group"].startswith("Python")]
    assert all(T.classify(c)[2] == [] for c in comps)
    assert {c["name"] for c in comps} >= {"Mozilla CA certificate bundle (certifi/cacert.pem)", "PyInstaller (bootloader + runtime modules + runtime hooks)"}


def test_an_npm_tarball_must_be_the_registrys_tarball_of_that_name_and_version():
    r = row("react")
    rep, probs, c = refused(swap(r, r.replace("registry.npmjs.org/react/-/react-18.3.1.tgz", "registry.npmjs.org/react/-/react-dom-18.3.1.tgz")), name="react")
    assert any("is not the registry's tarball of react 18.3.1" in p for p in probs) and c["requests"] == []
    c = {"section": 2, "group": "g", "name": "react-dom", "version": "18.3.0-canary-x", "licence": "", "url":
         "https://registry.npmjs.org/react-dom/-/react-dom-18.3.0-canary-x.tgz", "digest": ""}
    assert T.classify(c)[2] == []


@pytest.mark.parametrize("digest,ok", [("sha256:abc", False), ("ABCDEF" * 10 + "ABCD", False), ("deadbeef", False), ("not recorded", True)])
def test_a_digest_the_check_cannot_read_refuses_unless_the_offer_states_it_has_none(digest, ok):
    r = row("adler2")
    cells = [x.strip() for x in r.strip("|").split("|")]
    rep, probs, c = refused(swap(r, r.replace(cells[4], digest)), name="adler2")
    assert (not probs) is ok, probs


def test_an_uppercase_sha256_is_compared_as_the_same_digest():
    r = row("adler2")
    cells = [x.strip() for x in r.strip("|").split("|")]
    rep, probs, c = refused(swap(r, r.replace(cells[4], cells[4].upper())), name="adler2")
    assert probs == [] and c["digest_match"] is True


def test_an_npm_sha1_is_compared_with_the_registrys_shasum():
    r = row("react")
    cells = [x.strip() for x in r.strip("|").split("|")]
    k = keyfor("json", "registry.npmjs.org/react/18.3.1")
    body = copy.deepcopy(RESPONSES[k]["body"])
    body["dist"]["shasum"] = "b" * 40
    rep, probs, c = refused(swap(r, r.replace(cells[4], "b" * 40)), over={k: {"status": 200, "body": body}}, name="react")
    assert probs == [] and c["digest_match"] is True
    rep, probs, c = refused(swap(r, r.replace(cells[4], "c" * 40)), over={k: {"status": 200, "body": body}}, name="react")
    assert c["result"] == "mismatch"


def test_an_empty_section_2_refuses():
    offer = "# x\n\n## 2. Third-party components\n\n## 3. Parts\n"
    assert any("lists no component" in p for p in T.parse_offer(offer)[1])


def test_a_plus_version_is_quoted_in_the_crate_address():
    c = {"section": 2, "group": "g", "name": "toml", "version": "1.1.6+spec-1.1.0", "licence": "MIT",
         "url": "https://crates.io/api/v1/crates/toml/1.1.6+spec-1.1.0/download", "digest": "a" * 64}
    http = Replay({"text https://index.crates.io/to/ml/toml": {"status": 200, "body": '{"name":"toml","vers":"1.1.6+spec-1.1.0","cksum":"' + "a" * 64 + '"}'},
                   "head https://static.crates.io/crates/toml/toml-1.1.6%2Bspec-1.1.0.crate": {"status": 200}})
    assert T.check_component(c, http)["result"] == "ok"


def test_an_unreadable_index_or_archive_record_is_an_error_not_missing():
    k = next(x for x in RESPONSES if x.startswith("text ") and x.endswith("/adler2"))
    rep, probs, c = refused(over={k: {"not_served": None, "why": "TimeoutError"}}, name="adler2")
    assert c["result"] == "error" and any("could not be read" in p for p in probs)
    rep, probs, c = refused(over={keyfor("json", "getPublishedSources"): {"not_served": 503}}, name="libgcc_s.so.1")
    assert c["result"] == "error"


def test_an_unexpected_answer_or_the_deadline_is_recorded_as_a_refusal_not_a_crash():
    k = keyfor("json", "getPublishedSources")
    body = copy.deepcopy(RESPONSES[k]["body"])
    body["entries"][0]["self_link"] = 12345                               # not a string: the check raises inside
    rep, probs, c = refused(over={k: {"status": 200, "body": body}}, name="libgcc_s.so.1")
    assert c["result"] == "error" and any("could not complete" in p for p in probs)
    rep, probs = T.check_offers({"a": [OFFER]}, http=Replay(), deadline_s=-1)
    assert rep["summary"] == {"error": 7} and all("deadline" in p for p in probs)


def test_the_source_gate_writes_a_report_even_when_the_check_crashes(tmp_path, monkeypatch):
    G = _load("source_gate", ROOT / "scripts" / "release" / "source_gate.py")
    monkeypatch.setattr(G.TP, "check_offers", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    probs = G.third_party_problems({"a": [OFFER]}, tmp_path / "r.json")
    assert any("boom" in p for p in probs) and "boom" in (tmp_path / "r.json").read_text()


def test_a_body_cut_off_mid_read_is_retried(monkeypatch):
    http = T.Http(sleep=lambda s: None)
    n = {"i": 0}

    class Cut(FakeResp):
        def read(self, *a):
            raise ConnectionResetError("cut")

    def open_(req, timeout=None):
        n["i"] += 1
        return Cut() if n["i"] == 1 else FakeResp(200, b'{"v": 2}')
    monkeypatch.setattr(http.opener, "open", open_)
    assert http.json("https://pypi.org/pypi/x/1/json") == (200, {"v": 2}) and n["i"] == 2


def test_no_recorded_source_gives_a_non_crate_embedded_component_a_crates_io_address():
    d = json.loads((ROOT / "packaging" / "source-offer" / "third-party-sources.json").read_text(encoding="utf-8"))["components"]
    for k, v in d.items():
        if k.startswith("embedded:") and not (v.get("purl") or "").startswith("pkg:cargo/"):
            assert "crates.io" not in json.dumps(v.get("source") or {}), k
    gen = (ROOT / "packaging" / "sbom" / "generate_source_offer.py").read_text(encoding="utf-8")
    assert 'key.startswith("embedded:") and (c.get("purl") or "").startswith("pkg:cargo/")' in gen


# ── section 3 (the installer tools' parts), GitHub tag archives, and the reason a component has no source ─────────────────────────────

NSIS_URL = "https://downloads.sourceforge.net/project/nsis/NSIS%203/3.11/nsis-3.11-src.tar.bz2"
WIX_URL = "https://github.com/wixtoolset/wix3/archive/refs/tags/wix3141rtm.tar.gz"
UTILS_URL = "https://github.com/tauri-apps/nsis-tauri-utils/archive/refs/tags/nsis_tauri_utils-v0.5.3.tar.gz"
#: the bytes served at each address on 2026-12-26, downloaded anonymously and hashed (packaging/source-offer/installer-components.json)
INSTALLER_SHA = {NSIS_URL: "19e72062676ebdc67c11dc032ba80b979cdbffd3886c60b04bb442cdd401ff4b",
                 WIX_URL: "374ec1923954c0df5874964d845c09d887012fbab5aa13d000201d0b9f789d96",
                 UTILS_URL: "34150c4cee737baca022a18d4b0483c5e8f684924249f0580fbef3d6dfe970d4"}
SECTION3 = ("## 3. Parts added by the installer tools\n\n| component | version | declared licence | in | source | sha256 | evidence |\n"
            "|---|---|---|---|---|---|---|\n"
            f"| NSIS (installer stub) | 3.11 | zlib/libpng; CPL-1.0 (LZMA module) | the .exe (NSIS) installer | {NSIS_URL} | {INSTALLER_SHA[NSIS_URL]} | e |\n"
            f"| nsis_tauri_utils (NSIS plug-in) | 0.5.3 | MIT OR Apache-2.0 | the .exe (NSIS) installer | {UTILS_URL} | {INSTALLER_SHA[UTILS_URL]} | e |\n"
            f"| WiX Toolset v3 UI extension | 3.14.1 | MS-RL | the .msi installer | {WIX_URL} | {INSTALLER_SHA[WIX_URL]} | e |\n\n")
SERVED = {f"sha256 {u}": {"status": 200, "sha256": h, "size": 1} for u, h in INSTALLER_SHA.items()}


def _with_section3(table: str) -> str:
    """The offer with this section 3 and, in section 2, the hosted copies of its copyleft parts (NSIS: CPL-1.0; WiX: MS-RL)."""
    offer = _add_hosted(OFFER, [f"| NSIS (installer stub) | 3.11 | zlib/libpng; CPL-1.0 (LZMA module) | nsis-3.11-src.tar.bz2 | {INSTALLER_SHA[NSIS_URL]} |",
                                f"| WiX Toolset v3 UI extension | 3.14.1 | MS-RL | wix3141rtm.tar.gz | {INSTALLER_SHA[WIX_URL]} |"])
    return offer.replace("## 3. Parts added by the installer tools\n\n(none listed here; see section 4)\n\n", table, 1)


def test_the_installer_tools_parts_are_checked_at_their_exact_version_and_digest():
    rep, probs = T.check_offers({"x64.msi": [_with_section3(SECTION3)]}, http=Replay(SERVED))
    assert probs == [], probs
    for name, tag in (("NSIS (installer stub)", None), ("WiX Toolset v3 UI extension", "wix3141rtm"), ("nsis_tauri_utils (NSIS plug-in)", "nsis_tauri_utils-v0.5.3")):
        c = find(rep, name)
        assert c["section"] == 3 and c["kind"] == "generic" and c["result"] == "ok" and c["digest_match"] is True and c.get("tag") == tag
    hosted = {h["component"]: h for h in rep["hosted_copies"]}                  # CPL-1.0, MS-RL: copyleft, so hosted too
    assert hosted["NSIS (installer stub) 3.11"]["sha256"] == [INSTALLER_SHA[NSIS_URL]] and rep["upstream_only"] == []
    assert hosted["WiX Toolset v3 UI extension 3.14.1"]["files"] == [{"file": "wix3141rtm.tar.gz", "digest": INSTALLER_SHA[WIX_URL]}]


def test_installer_tools_parts_refuse_other_bytes_and_an_offer_without_their_digest():
    rep, probs = T.check_offers({"x64.msi": [_with_section3(SECTION3)]},
                                http=Replay({**SERVED, f"sha256 {WIX_URL}": {"status": 200, "sha256": "0" * 64, "size": 1}}))
    assert find(rep, "WiX Toolset v3 UI extension")["result"] == "mismatch" and len(probs) == 1
    legacy = SECTION3.replace(" sha256 |", "").replace("|---|---|---|---|---|---|---|", "|---|---|---|---|---|---|")
    for u, h in INSTALLER_SHA.items():
        legacy = legacy.replace(f" {h} |", "")
    comps, p, _ = T.parse_offer(_with_section3(legacy))           # an offer generated before section 3 had a sha256 column: read, and refused row by row
    assert p == [] and [c["digest"] for c in comps if c["section"] == 3] == ["", "", ""]
    rep, probs = T.check_offers({"x64.msi": [_with_section3(legacy)]}, http=Replay(SERVED))
    assert sum("gives no sha256 or integrity" in x for x in probs) == 3


def test_a_github_tag_names_the_version_as_a_token_or_as_stated_for_that_repository():
    ok = T._tag_names_version
    wix = ("wixtoolset", "wix3")
    assert ok(wix, "wix3141rtm", "3.14.1") and ok(("tauri-apps", "nsis-tauri-utils"), "nsis_tauri_utils-v0.5.3", "0.5.3") and ok(("a", "b"), "v1.2.3", "1.2.3")
    # digits without dots name no version by themselves: wix3141rtm could be 3.1.41 or 31.4.1, v311 3.1.1
    assert not ok(wix, "wix3141rtm", "3.1.41") and not ok(wix, "wix3141rtm", "31.4.1") and not ok(("kichik", "nsis"), "v311", "3.11")
    assert not ok(("other", "wix3"), "wix3141rtm", "3.14.1") and not ok(wix, "wix3142rtm", "3.14.1")
    assert not ok(("a", "b"), "v1.2.3.4", "1.2.3") and not ok(("a", "b"), "v1.2.30", "1.2.3")
    assert T._names_version("nsis-3.11-src.tar.bz2", "3.11") and not T._names_version("nsis-3.11-src.tar.bz2", "3.1")
    c = {"section": 3, "name": "WiX", "version": "3.1.41", "licence": "MS-RL", "url": WIX_URL, "digest": "a" * 64}
    assert "does not name version" in T.classify(c)[2][0]
    c = dict(c, version="3.14.1", url="https://example.org/wix3141rtm.tar.gz")          # the table is for that repository's GitHub archive only
    assert "does not name version" in T.classify(c)[2][0]


def test_section_4_rows_are_read_from_their_end_whatever_the_name_or_licence_holds():
    r = T._no_source_row
    assert r("- Windows Universal CRT API-set forwarders (api-ms-win-*.dll) 10.0.26100.1742 (none read): Microsoft redistributable runtime: x") == {
        "name": "Windows Universal CRT API-set forwarders (api-ms-win-*.dll)", "version": "10.0.26100.1742", "licence": "none read",
        "why": "Microsoft redistributable runtime: x"}
    assert r("- SQLite (version unknown) (Public domain (declared by the SQLite project)): SQLite is ...: x") == {
        "name": "SQLite", "version": "(version unknown)", "licence": "Public domain (declared by the SQLite project)", "why": "SQLite is ...: x"}
    assert r("- foo 1.0 (MIT): no source (see a): b") == {"name": "foo", "version": "1.0", "licence": "MIT", "why": "no source (see a): b"}
    assert r("- just prose without a licence") is None


def test_a_malformed_section_3_table_is_a_problem_not_a_crash():
    comps, probs, _ = T.parse_offer(_with_section3("## 3. Parts added by the installer tools\n\n| a | b | c |\n|---|---|---|\n| x | y | z |\n\n"))
    assert not [c for c in comps if c["section"] == 3] and any("unexpected table header" in p for p in probs) and any("is not read" in p for p in probs)


def test_a_vendor_binary_only_component_refuses_under_its_own_reason():
    offer = OFFER.replace("## 4. Shipped components for which no corresponding source is named in this file\n",
                          "## 4. Shipped components for which no corresponding source is named in this file\n\n"
                          "- VCRUNTIME140.dll 14.42.34438.0 (none read): Microsoft redistributable runtime: binary-only; no source is published by this "
                          "project (see decision register)\n"
                          "- Microsoft Edge WebView2 Runtime standalone installer (embedded in the .exe and the .msi): Microsoft software distributed as "
                          "a binary; no source is published by this project.\n"
                          "- foo 1.0 (MIT): no source named\n")
    rep, probs = T.check_offers({"x64.msi": [offer]}, http=Replay())
    assert rep["no_source_by_reason"] == {"no-source": ["foo 1.0"],
                                          "vendor-binary-only": ["Microsoft Edge WebView2 Runtime standalone installer", "VCRUNTIME140.dll 14.42.34438.0"]}
    for name in ("VCRUNTIME140.dll", "Microsoft Edge WebView2 Runtime standalone installer"):
        c = find(rep, name)
        assert c["result"] == "no-source" and c["reason"] == "vendor-binary-only" and "[reason vendor-binary-only]" in c["problems"][0]
    assert find(rep, "foo")["reason"] == "no-source" and len(probs) == 3       # every one still refuses until a ruling is applied
    # only the generator's exact wording is the vendor class: a look-alike is an ordinary missing source
    comps, _, _ = T.parse_offer(offer.replace("Microsoft software distributed as a binary", "software distributed as a binary"))
    assert [c["reason"] for c in comps if c["name"].startswith("Microsoft Edge")] == ["no-source"]
    # ... and only for the components it is written for: another component given the same note is not a vendor binary
    comps, _, _ = T.parse_offer(offer.replace("- foo 1.0 (MIT): no source named", "- foo 1.0 (MIT): Microsoft redistributable runtime: binary-only; "
                                                                                  "no source is published by this project"))
    assert [c["reason"] for c in comps if c["name"] == "foo"] == ["no-source"]


# ── owner ruling 2026-12-26: the Microsoft runtime rows are proprietary redistributables (applied through reason vendor-binary-only) ──

MS_NOTE = ("Microsoft proprietary redistributable, distributed under Microsoft's redistribution terms (its notice is in THIRD_PARTY_NOTICES.txt); "
           "binary-only: Microsoft publishes no source, so no source is offered (owner ruling 2026-12-26)")


def _ms_offer(webview_version=""):
    v = f" {webview_version}" if webview_version else ""
    return OFFER.replace("## 4. Shipped components for which no corresponding source is named in this file\n",
                         "## 4. Shipped components for which no corresponding source is named in this file\n\n"
                         f"- VCRUNTIME140.dll 14.42.34438.0 (none read): {MS_NOTE}\n"
                         f"- ucrtbase.dll 10.0.26100.1742 (none read): {MS_NOTE}\n"
                         f"- Microsoft Edge WebView2 Runtime standalone installer{v} (embedded in the .exe and the .msi): {MS_NOTE}.\n")


def _notices(*rows):
    return "INDEX\n" + "".join(f"[{i:03d}] {r}\n" for i, r in enumerate(rows, 380))


def test_a_microsoft_redistributable_is_accepted_only_with_its_exact_version_and_its_notice():
    good = _notices("VCRUNTIME140.dll 14.42.34438.0 - Microsoft proprietary (Visual C++ redistributable)",
                    "ucrtbase.dll 10.0.26100.1742 - Microsoft proprietary (Universal C Runtime)",
                    "Microsoft Edge WebView2 Runtime  - Microsoft proprietary")
    rep, probs = T.check_offers({"x64.msi": [_ms_offer()]}, http=Replay(), notices={"x64.msi": [good]})
    assert rep["proprietary_redistributable"] == ["VCRUNTIME140.dll 14.42.34438.0", "ucrtbase.dll 10.0.26100.1742"]
    for name in ("VCRUNTIME140.dll", "ucrtbase.dll"):
        c = find(rep, name)
        assert c["result"] == "proprietary-redistributable" and c["problems"] == [] and c["notice"] == "present" and c["reason"] == "vendor-binary-only"
    # WebView2: tauri-bundler downloads its installer at bundle time, so the offer cannot name its exact version: still refused
    wv = find(rep, "Microsoft Edge WebView2 Runtime standalone installer")
    assert wv["result"] == "no-source" and "it names no exact version" in wv["problems"][0]
    assert len(probs) == 1 and "WebView2" in probs[0]
    # with its exact version and its notice, it is accepted as well
    rep, probs = T.check_offers({"x64.msi": [_ms_offer("130.0.2849.80")]}, http=Replay(),
                                notices={"x64.msi": [good + "[399] Microsoft Edge WebView2 Runtime standalone installer 130.0.2849.80 - Microsoft proprietary\n"]})
    assert probs == [] and len(rep["proprietary_redistributable"]) == 3


@pytest.mark.parametrize("notices,why", [
    (None, "were not given"),
    ({"x64.msi": [_notices("ucrtbase.dll 10.0.26100.1742 - Microsoft proprietary")]}, "carries no notice of it"),
    ({"x64.msi": [_notices("VCRUNTIME140.dll 14.42.34438.1 - Microsoft proprietary", "ucrtbase.dll 10.0.26100.1742 - x")]}, "carries no notice of it"),
    ({"x64.msi": [_notices("VCRUNTIME140.dll 14.42.34438.0 - Microsoft proprietary   ** TEXT NOT FOUND **", "ucrtbase.dll 10.0.26100.1742 - x")]},
     "carries no notice of it"),
    ({"other.exe": [_notices("VCRUNTIME140.dll 14.42.34438.0 - x", "ucrtbase.dll 10.0.26100.1742 - x")]}, "carries no notice of it"),
    ({"x64.msi": [_notices("VCRUNTIME140.dll 14.42.34438.0 - x   (not a third-party notice, see below)", "ucrtbase.dll 10.0.26100.1742 - x")]},
     "carries no notice of it"),
])
def test_a_microsoft_redistributable_without_its_notice_still_refuses(notices, why):
    rep, probs = T.check_offers({"x64.msi": [_ms_offer()]}, http=Replay(), notices=notices)
    c = find(rep, "VCRUNTIME140.dll")
    assert c["result"] == "no-source" and why in c["problems"][0] and "not accepted as a proprietary redistributable" in c["problems"][0]
    assert any("VCRUNTIME140.dll" in p for p in probs)


def test_a_version_unknown_row_is_never_a_proprietary_redistributable():
    offer = OFFER.replace("## 4. Shipped components for which no corresponding source is named in this file\n",
                          "## 4. Shipped components for which no corresponding source is named in this file\n\n"
                          f"- VCRUNTIME140.dll (version unknown) (none read): {MS_NOTE}\n")
    rep, probs = T.check_offers({"x64.msi": [offer]}, http=Replay(), notices={"x64.msi": [_notices("VCRUNTIME140.dll  - x")]})
    assert rep["proprietary_redistributable"] == [] and probs


def test_the_generator_and_the_checker_mean_the_same_copyleft_families():
    gen = _load("generate_source_offer_tp", ROOT / "packaging" / "sbom" / "generate_source_offer.py")
    assert gen.COPYLEFT.pattern == T.COPYLEFT.pattern and gen.COPYLEFT.flags == T.COPYLEFT.flags


def test_the_microsoft_offer_text_states_the_classification():
    refs = json.loads((ROOT / "packaging" / "source-offer" / "third-party-sources.json").read_text(encoding="utf-8"))["components"]
    ms = [e for k, e in refs.items() if T.VENDOR_NAMES.fullmatch(e.get("name", ""))]
    assert ms and all(T.VENDOR_BINARY_ONLY.match(e["source"]["note"]) and "proprietary redistributable" in e["source"]["note"] for e in ms)
    inst = json.loads((ROOT / "packaging" / "source-offer" / "installer-components.json").read_text(encoding="utf-8"))
    wv = [x for x in inst["platforms"]["windows"]["not_listed"] if "WebView2" in x]
    assert len(wv) == 1 and T.VENDOR_STATEMENT.match("- " + wv[0]) and "proprietary redistributable" in wv[0]
