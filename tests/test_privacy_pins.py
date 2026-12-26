"""The three exact pins of the publication privacy gate (scripts/release/privacy_scan.py, "EXACT PINS"), and every negative control that must still fail.

PX-1  six old release-notes pages, by tag + release id + sha256 of the page + line, in `publish.py watch` only.
PX-3  one licence paragraph of one dependency file inside the edge-sentinel image, by member path + file sha256 + paragraph offset and sha256, in the image gate only.
PX-5  the same paragraph of context_runtime: (a) 0.7.4 in the redevops-projects image (the PX-3 mechanism), (b) 0.7.1 (desktop 0.1.10) and 0.7.4
      (desktop 0.1.11) in the desktop notices file
      Licenses/THIRD_PARTY_NOTICES.txt inside a published desktop installer, by path ending + whole-file sha256 + paragraph offset and sha256,
      (c) 0.7.4's own dist-info LICENSE.md inside a published desktop installer, by the same matching with its own path ending.

Every name here is made up. The pins of the repository name real, public bytes by hash; the tests build synthetic bytes and a synthetic pin of the same
shape, so the code under test is the production code, and check the production pins only for their shape and for being documented. Tokens are assembled
at run time, so no secret-shaped text is stored in this file.
"""
from __future__ import annotations

import argparse
import ast
import base64
import datetime
import hashlib
import io
import json
import re
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "release"))
import image_gate  # noqa: E402
import privacy_scan as ps  # noqa: E402
import publish  # noqa: E402

TERM = "zqsyntheticlogin"                        # a made-up account name
NAME = "zqsyntheticperson"                       # a made-up person's name
IMAGE = "ghcr.io/redevops-io/edge-sentinel"
MEMBER = "opt/venv/lib/python3.12/site-packages/context_runtime-0.4.1.dist-info/licenses/LICENSE.md"
BEFORE = datetime.date(2026, 12, 2)
sha = lambda b: hashlib.sha256(b).hexdigest()


def identities(*extra):
    return [("identity.denylist", ps.term_rule(TERM), TERM), ("identity.denylist", ps.term_rule(NAME), NAME), *extra]


# ------------------------------------------------------------------------------------------------ PX-1: notes pages
def notes_page(extra: str = "", name: str = "v9.9.9") -> bytes:
    body = ("## What's Changed\n"
            f"* Fix one thing by @{TERM} in https://github.com/redevops-io/agentic-os/pull/11\n"
            f"* Fix another by @{TERM} in https://github.com/redevops-io/agentic-os/pull/12\n" + extra)
    return f"{name}\n\n{body}\n".encode()


PAGE = notes_page()
PIN = ps.NotesPin("v9.9.9", 4242, sha(PAGE), (4, 5))


def scan_page(tmp_path, page: bytes, label: str = ps.NOTES_LOCATION, pins=(PIN,), today=BEFORE, extra_ids=()):
    p = tmp_path / ("page-" + sha(page)[:8] + label.replace("/", "_"))
    p.write_bytes(page)
    s = ps.Scanner(identities(*extra_ids), None, True, frozenset(), notes_pins=pins, today=today)
    s.scan_file(p, label)
    return s


def left(s) -> dict:
    """(rule, line) -> count. A term rule's reported location is a fingerprint without a line; its line is in the scanner's memory only."""
    out: dict = {}
    for (rule, _, line), n in s.findings.items():
        if rule not in ps.TERM_RULES:
            out[(rule, line)] = out.get((rule, line), 0) + n
    for (rule, _, line, _), n in s.term_locations.items():
        out[(rule, line)] = out.get((rule, line), 0) + n
    return out


def test_px1_the_exact_page_is_allowed_on_its_pinned_lines_and_nothing_else(tmp_path):
    s = scan_page(tmp_path, PAGE)
    assert left(s) == {("identity.denylist", 4): 1, ("identity.denylist", 5): 1}
    assert s.allow_pinned_notes("v9.9.9", 4242, PAGE) == 2
    assert s.findings == {} and s.pins_applied == {"PX-1": 2}
    assert s.report()["exact_pins_applied"] == {"PX-1": 2}


def test_px1_the_running_account_rule_is_relaxed_too_and_no_other_identity_rule(tmp_path):
    ids = (("identity.running-account", ps.term_rule("zqsyntheticrunner"), "zqsyntheticrunner"),
           ("identity.home-directory", re.compile(rb"/zqhome\b"), "/zqhome"))
    page = notes_page(f"* Fix by @zqsyntheticrunner in https://github.com/redevops-io/agentic-os/pull/13\n* path /zqhome here\n")
    pin = ps.NotesPin("v9.9.9", 4242, sha(page), (4, 5, 6, 7))
    s = scan_page(tmp_path, page, pins=(pin,), extra_ids=ids)
    s.allow_pinned_notes("v9.9.9", 4242, page)
    assert left(s) == {("identity.home-directory", 7): 1}                                  # only the two rules of the pin are relaxed


# ---- the negative controls of PX-1: each of these must still be refused
def test_px1_negative_a_a_page_that_differs_by_one_byte_is_refused(tmp_path):
    for mutated in (PAGE + b" ", PAGE.replace(b"Fix one", b"Fix ONE"), PAGE[:-1], b"x" + PAGE):
        s = scan_page(tmp_path, mutated)
        assert s.allow_pinned_notes("v9.9.9", 4242, mutated) == 0
        assert sum(s.findings.values()) >= 2, "the page changed, so the pin must not apply"


@pytest.mark.parametrize("tag,release_id", [("v9.9.8", 4242), ("v9.9.9", 4243), ("v9.9.99", 4242), ("", 4242), ("v9.9.9", None)])
def test_px1_negative_b_another_tag_or_release_id_is_refused(tmp_path, tag, release_id):
    s = scan_page(tmp_path, PAGE)
    assert s.allow_pinned_notes(tag, release_id, PAGE) == 0
    assert sum(s.findings.values()) == 2


def test_px1_negative_c_the_same_page_with_an_extra_line_naming_a_term_is_refused(tmp_path):
    page = notes_page(f"* Extra by @{NAME} in https://github.com/redevops-io/agentic-os/pull/14\n")
    s = scan_page(tmp_path, page)
    assert s.allow_pinned_notes("v9.9.9", 4242, page) == 0
    assert sum(s.findings.values()) == 3


def test_px1_negative_d_the_same_bytes_as_an_asset_are_refused(tmp_path):
    s = scan_page(tmp_path, PAGE, label="EVIDENCE-macos.txt")                       # a release asset, not the notes page
    assert s.allow_pinned_notes("v9.9.9", 4242, PAGE) == 0
    assert sum(s.findings.values()) == 2


def test_px1_negative_e_the_publication_path_never_consults_a_pin(tmp_path):
    notes = tmp_path / "notes.md"
    notes.write_bytes(PAGE)
    where = tmp_path / "w"
    where.mkdir()
    snap = publish.Snapshot(where, [], notes, None)
    s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(PIN,), today=BEFORE)          # the exact pin for this very page exists
    with pytest.raises(publish.Refused):
        snap.scan(s)
    assert s.pins_applied == {} and sum(s.findings.values()) == 2


def test_px1_negative_f_an_identity_finding_on_a_line_outside_the_pinned_set_is_refused(tmp_path):
    pin = ps.NotesPin("v9.9.9", 4242, sha(PAGE), (4,))
    s = scan_page(tmp_path, PAGE, pins=(pin,))
    assert s.allow_pinned_notes("v9.9.9", 4242, PAGE) == 1
    assert left(s) == {("identity.denylist", 5): 1}


def test_px1_negative_g_an_email_secret_or_home_path_on_a_pinned_page_is_refused(tmp_path):
    token = "gh" + "p_" + "a1B2" * 9                                                   # assembled at run time
    page = notes_page(f"* mail zq.operator@zqsynthetic.dev, path /Users/zqsyntheticuser/x, token {token}\n")
    pin = ps.NotesPin("v9.9.9", 4242, sha(page), (4, 5))
    s = scan_page(tmp_path, page, pins=(pin,))
    s.allow_pinned_notes("v9.9.9", 4242, page)
    assert {r for (r, _) in left(s)} >= {"pii.email", "home-path.macos", "secret.github-token"}
    assert not any(r.startswith("identity.") for (r, _) in left(s))                    # and the two pinned lines are the only ones that were relaxed


def test_px1_negative_h_a_new_release_with_the_same_kind_of_line_is_refused(tmp_path):
    other = notes_page(name="v9.9.10")
    s = scan_page(tmp_path, other)                                                      # same shape, no pin of its own
    assert s.allow_pinned_notes("v9.9.10", 5000, other) == 0
    assert sum(s.findings.values()) == 2


def test_px1_pins_stop_applying_on_the_review_date(tmp_path):
    for today, expected in ((datetime.date(2027, 2, 28), 2), (datetime.date(2027, 3, 1), 0), (datetime.date(2028, 1, 1), 0)):
        s = scan_page(tmp_path, PAGE, today=today)
        assert s.allow_pinned_notes("v9.9.9", 4242, PAGE) == expected


# ---- the watch itself, with a synthetic pin: allowed where pinned, refused wherever else the same bytes are
def run_watch(monkeypatch, capsys, tmp_path, rel: dict):
    monkeypatch.setattr(ps, "NOTES_PINS", (PIN,))
    monkeypatch.setattr(publish, "scanner", lambda require: ps.build_scanner([], ROOT / "LICENSE.md", True, env={"PRIVACY_DENYLIST": f"{TERM}\n{NAME}"},
                                                                          account="runner", home="/home/runner"))
    monkeypatch.setattr(publish, "_releases", lambda repo, tag: [rel])
    where = tmp_path / "watch"
    where.mkdir()
    a = argparse.Namespace(repo="o/r", tag=None, full_within_hours=48.0, require_denylist=True, json=tmp_path / "out.json")
    rc = publish.watch(a, where)
    return rc, capsys.readouterr().out


def release(body: str, assets=(), name="v9.9.9", rid=4242) -> dict:
    return {"id": rid, "tag_name": "v9.9.9", "name": name, "body": body, "draft": False, "updated_at": "2020-01-01T00:00:00Z", "assets": list(assets)}


BODY = PAGE.decode().split("\n\n", 1)[1][:-1]                              # the watch builds f"{name}\n\n{body}\n": this body gives PAGE back exactly
assert f"v9.9.9\n\n{BODY}\n".encode() == PAGE


def test_watch_passes_the_pinned_release_and_says_so(monkeypatch, capsys, tmp_path):
    rc, out = run_watch(monkeypatch, capsys, tmp_path, release(BODY))
    assert rc == 0 and "EXACT PIN PX-1: 2 finding(s) allowed" in out and "review by 2027-03-01" in out
    assert TERM not in out and NAME not in out
    assert json.loads((tmp_path / "out.json").read_text())["releases"][0]["exact_pins_applied"] == {"PX-1": 2}


def test_watch_refuses_the_pinned_bytes_when_they_are_an_asset(monkeypatch, capsys, tmp_path):
    asset = tmp_path / "EVIDENCE-macos.txt"
    asset.write_bytes(PAGE)
    meta = {"name": asset.name, "browser_download_url": asset.as_uri(), "digest": None, "updated_at": "2020-01-01T00:00:00Z"}
    rc, out = run_watch(monkeypatch, capsys, tmp_path, release(BODY, [meta]))
    # with the denylist loaded a file is printed by its label (no digest here, so its public id), never by its name
    assert rc == 1 and "FINDING identity.denylist  asset-id:0!<denylist location" in out and "EVIDENCE-macos" not in out and TERM not in out


def test_watch_refuses_a_pinned_release_whose_notes_were_edited_by_one_byte(monkeypatch, capsys, tmp_path):
    rc, out = run_watch(monkeypatch, capsys, tmp_path, release(BODY + " "))
    assert rc == 1 and "EXACT PIN" not in out


def test_watch_writes_the_page_as_exact_utf8_bytes_for_the_pin_hash(monkeypatch, capsys, tmp_path):
    body = "café — notes\nsecond line"                        # no pin matches; this checks the bytes written, via the hash the pin would use
    seen = {}
    real = ps.Scanner.allow_pinned_notes
    monkeypatch.setattr(ps.Scanner, "allow_pinned_notes", lambda self, tag, rid, page: seen.setdefault("sha", sha(page)) and real(self, tag, rid, page))
    run_watch(monkeypatch, capsys, tmp_path, release(body, name="r"))
    assert seen["sha"] == sha("r\n\ncafé — notes\nsecond line\n".encode("utf-8"))


def test_the_notes_pin_is_consulted_by_the_watch_and_by_nothing_else():
    calls = []
    for f in sorted((ROOT / "scripts" / "release").glob("*.py")):
        tree = ast.parse(f.read_text())
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for c in ast.walk(fn):
                if isinstance(c, ast.Attribute) and c.attr == "allow_pinned_notes":
                    calls.append((f.name, fn.name))
    assert set(calls) <= {("privacy_scan.py", "allow_pinned_notes"), ("publish.py", "watch")}
    assert ("publish.py", "watch") in calls
    assert publish.NOTES == ps.NOTES_LOCATION


# ------------------------------------------------------------------------------------------------ PX-3: one file inside one image
FIRST = b"# Licence\n\nSome terms that name nobody.\n\n"
PARAGRAPH = (b"All authoring commits in this repository are by " + NAME.encode() + b" (made up, under several identities, plus the\n"
             b"`" + TERM.encode() + b"` account operating merges). No third-party\nauthorship was found. On that basis the holder has the copyright.\n"
             b"Recorded here because relicensing over outside contributions is risky.\nAnyone else's contributions come under this licence.")
LAST = b"\n\nThe end of the file.\n"
FILE = FIRST + PARAGRAPH + LAST
FILE_PIN = ps.FilePin(IMAGE, MEMBER, sha(FILE), len(FILE), len(FIRST), len(PARAGRAPH), sha(PARAGRAPH))


def layer(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as t:
        for n, data in files.items():
            info = tarfile.TarInfo(n)
            info.size, info.uname, info.gname = len(data), "root", "root"
            t.addfile(info, io.BytesIO(data))
    return out.getvalue()


def scan_layer(files: dict[str, bytes], image=IMAGE, pins=(FILE_PIN,), today=BEFORE, name="linux-amd64-05.layer"):
    s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=pins, today=today, image=image)
    s.files += 1
    s.member(layer(files), name, name, "installer", 1)
    return s


def rule_counts(s) -> dict:
    out: dict = {}
    for (rule, _, _), n in s.findings.items():
        out[rule] = out.get(rule, 0) + n
    return out


def test_px3_the_exact_file_in_the_named_image_is_allowed_in_both_passes():
    s = scan_layer({MEMBER: FILE})
    assert s.findings == {} and s.not_opened == []
    assert s.pins_applied == {"PX-3": 2}                                                   # the member itself and the raw pass over the layer's tar
    assert s.report()["exact_pins_applied"] == {"PX-3": 2}


def test_px3_without_the_pin_the_same_layer_is_refused_in_both_passes():
    s = scan_layer({MEMBER: FILE}, pins=())
    assert rule_counts(s) == {"identity.denylist": 4}                                      # two lines, each found in the member and in the raw tar


def test_px3_only_identity_rules_are_relaxed_a_secret_in_the_paragraph_stays_a_finding():
    token = "gh" + "p_" + "a1B2" * 9
    para = PARAGRAPH + b"\n" + token.encode()
    file = FIRST + para + LAST
    pin = ps.FilePin(IMAGE, MEMBER, sha(file), len(file), len(FIRST), len(para), sha(para))
    s = scan_layer({MEMBER: file}, pins=(pin,))
    assert rule_counts(s) == {"secret.github-token": 1} and s.pins_applied == {"PX-3": 2}


# ---- the negative controls of PX-3: each of these must still be refused
def test_px3_negative_a_one_byte_changed_in_any_paragraph_is_refused():
    for mutated in (FILE.replace(b"Some terms", b"Some TERMS"), FILE.replace(b"The end", b"The END"), FILE.replace(b"# Licence", b"# Licenc"),
                    FILE.replace(b"made up", b"made-up"), b"!" + FILE[1:]):
        assert mutated != FILE
        s = scan_layer({MEMBER: mutated})
        assert rule_counts(s) == {"identity.denylist": 4}, "the file changed inside the pinned span, so the pin must not apply in either pass"
        assert s.pins_applied == {}


def test_px3_negative_a2_bytes_added_after_the_pinned_file_are_refused_by_the_member_pass():
    s = scan_layer({MEMBER: FILE + b"\n"})
    assert rule_counts(s) == {"identity.denylist": 2}                                      # the member is no longer the pinned file; the raw window still is
    assert s.pins_applied == {"PX-3": 1}


def test_px3_negative_b_the_same_bytes_at_another_member_path_are_refused():
    s = scan_layer({"opt/venv/other/LICENSE.md": FILE})
    assert rule_counts(s) == {"identity.denylist": 2}                                      # the member pass finds both lines; only the raw window rule matched


def test_px3_negative_c_the_paragraph_inside_another_member_is_refused():
    s = scan_layer({"README.md": PARAGRAPH + b"\n"})
    assert rule_counts(s) == {"identity.denylist": 4}
    s = scan_layer({MEMBER: PARAGRAPH + b"\n"})                                            # the pinned path, but not the pinned file
    assert rule_counts(s) == {"identity.denylist": 4}


def test_px3_negative_d_another_image_or_none_is_refused():
    for image in ("ghcr.io/redevops-io/redevops-projects", "ghcr.io/redevops-io/edge-sentinel-x", "ghcr.io/other/edge-sentinel", "", None):
        assert rule_counts(scan_layer({MEMBER: FILE}, image=image)) == {"identity.denylist": 4}, image


def test_px3_negative_e_the_same_bytes_as_evidence_or_a_release_asset_are_refused(tmp_path):
    for label in ("LICENSE.md", "EVIDENCE-macos.txt", "release-notes.md"):
        p = tmp_path / label
        p.write_bytes(FILE)
        s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=(FILE_PIN,), today=BEFORE, image=IMAGE)
        s.scan_file(p, label)
        assert sum(s.findings.values()) >= 2 and s.pins_applied == {}, label
    s = scan_layer({MEMBER: FILE}, name="linux-amd64-config.json")                         # not a layer name
    assert s.pins_applied == {} and rule_counts(s) == {"identity.denylist": 4}


def test_px3_negative_f_the_account_name_added_elsewhere_in_the_file_is_refused():
    s = scan_layer({MEMBER: FILE + f"contact {TERM}\n".encode()})
    assert rule_counts(s) == {"identity.denylist": 4}                                      # 3 in the member (nothing blanked), 1 in the raw pass (the added line)
    assert s.pins_applied == {"PX-3": 1}


def test_px3_negative_g_a_secret_in_the_same_file_is_refused():
    token = ("gh" + "p_" + "a1B2" * 9).encode()
    s = scan_layer({MEMBER: FILE + b"\n" + token + b"\n"})
    assert rule_counts(s) == {"identity.denylist": 2, "secret.github-token": 1}


def test_px3_negative_h_another_version_directory_is_refused():
    other = MEMBER.replace("context_runtime-0.4.1", "context_runtime-0.4.2")
    assert rule_counts(scan_layer({other: FILE})) == {"identity.denylist": 2}


def test_px3_pins_stop_applying_on_the_review_date():
    assert scan_layer({MEMBER: FILE}, today=datetime.date(2027, 2, 28)).findings == {}
    for today in (datetime.date(2027, 3, 1), datetime.date(2028, 1, 1)):
        assert rule_counts(scan_layer({MEMBER: FILE}, today=today)) == {"identity.denylist": 4}


def test_px3_a_nested_layer_member_with_the_pinned_path_is_not_the_pinned_member():
    inner = layer({MEMBER: FILE})                                                          # a tarball inside the layer, holding the file at the pinned path
    s = scan_layer({"opt/nested.tar.gz": inner})
    assert rule_counts(s) == {"identity.denylist": 4} and s.pins_applied == {}             # neither the nested member nor the nested tar's raw pass is pinned


def test_px3_the_window_rule_needs_the_whole_file_not_just_the_paragraph_and_its_offset():
    # same paragraph at the same offset, but other bytes around it: the raw pass must not blank it
    other = b"X" * len(FIRST) + PARAGRAPH + LAST
    s = scan_layer({MEMBER: other})
    assert rule_counts(s) == {"identity.denylist": 4}


# ------------------------------------------------------------------------------------------------ PX-5 (b): the desktop notices file inside an installer
NOTICES_HEAD = b"THIRD-PARTY NOTICES\n\n## some-package\n\nTerms that name nobody.\n\n## context-runtime\n\n"
NOTICES_TAIL = b"\n\nThis file states the terms.\n\n## another-package\n\nMore terms.\n"
NOTICES = NOTICES_HEAD + PARAGRAPH + NOTICES_TAIL
NOTICES_PIN = ps.FilePin("", ps.NOTICES_MEMBER, sha(NOTICES), len(NOTICES), len(NOTICES_HEAD), len(PARAGRAPH), sha(PARAGRAPH), "PX-5")
NOTICES_PATH = "usr/lib/Some App/Licenses/THIRD_PARTY_NOTICES.txt"


def deb(files: dict[str, bytes]) -> bytes:
    """A minimal .deb (ar: debian-binary, control.tar.gz, data.tar.gz): opened by the scanner itself, no external tool."""
    def ar_member(name: str, data: bytes) -> bytes:
        head = f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n".encode()
        return head + data + (b"\n" if len(data) & 1 else b"")
    return b"!<arch>\n" + ar_member("debian-binary", b"2.0\n") + ar_member("control.tar.gz", layer({"./control": b"Package: x\n"})) + \
        ar_member("data.tar.gz", layer(files))


def scan_installer(tmp_path, files: dict[str, bytes], pins=(NOTICES_PIN,), today=BEFORE, label="Some.App_0.1.10_amd64.deb", image=None):
    p = tmp_path / ("in-" + sha(json.dumps(sorted(files)).encode() + b"".join(files.values()))[:12])
    p.write_bytes(deb(files))
    s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=(), notices_pins=pins, today=today, image=image)
    s.scan_file(p, label)
    return s


def test_px5_the_pinned_paragraph_in_the_notices_file_passes_in_both_passes(tmp_path):
    s = scan_installer(tmp_path, {NOTICES_PATH: NOTICES})
    assert s.findings == {} and s.not_opened == []
    assert s.pins_applied == {"PX-5": 2}                                                   # the member itself and the raw pass over data.tar


def test_px5_without_the_pin_the_same_installer_is_refused(tmp_path):
    assert rule_counts(scan_installer(tmp_path, {NOTICES_PATH: NOTICES}, pins=())) == {"identity.denylist": 4}


def test_px5_the_member_pass_works_for_a_windows_path_inside_a_bundled_executable(tmp_path):
    s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=(), notices_pins=(NOTICES_PIN,), today=BEFORE)
    s.files += 1
    s.member(NOTICES, "Some.App_0.1.10_x64-setup.exe!redevops-sidecar.exe!Licenses\\THIRD_PARTY_NOTICES.txt", "Licenses\\THIRD_PARTY_NOTICES.txt",
             "installer", 2)
    assert s.findings == {} and s.pins_applied == {"PX-5": 1}


def test_px5_negative_a_one_changed_byte_refuses(tmp_path):
    for mutated in (NOTICES.replace(b"made up", b"made-up"),                               # inside the paragraph
                    NOTICES.replace(b"More terms", b"More TERMS"),                         # elsewhere in the file
                    NOTICES.replace(b"THIRD-PARTY", b"THIRD_PARTY")):                      # before the paragraph
        assert mutated != NOTICES
        s = scan_installer(tmp_path, {NOTICES_PATH: mutated})
        assert rule_counts(s) == {"identity.denylist": 4} and s.pins_applied == {}


def test_px5_negative_b_the_identity_in_another_file_refuses(tmp_path):
    s = scan_installer(tmp_path, {NOTICES_PATH: NOTICES, "usr/share/doc/some-app/README": f"maintained by {NAME}\n".encode()})
    assert rule_counts(s) == {"identity.denylist": 2} and s.pins_applied == {"PX-5": 2}    # the README, in the member pass and the raw pass
    # the paragraph itself in another file: the dependency's own LICENSE.md inside the installer, or the notices bytes under another name
    s = scan_installer(tmp_path, {"usr/lib/Some App/context_runtime-0.7.1.dist-info/licenses/LICENSE.md": FIRST + PARAGRAPH + LAST})
    assert rule_counts(s) == {"identity.denylist": 4} and s.pins_applied == {}
    s = scan_installer(tmp_path, {"usr/lib/Some App/Licenses/NOTICES.txt": NOTICES})
    assert rule_counts(s) == {"identity.denylist": 2}                                      # the member pass refuses; only the raw window matched
    s = scan_installer(tmp_path, {"usr/lib/Some App/THIRD_PARTY_NOTICES.txt": NOTICES})    # not under Licenses/
    assert rule_counts(s) == {"identity.denylist": 2}


def test_px5_negative_c_the_identity_elsewhere_in_the_same_file_refuses(tmp_path):
    for extra in (f"contact {TERM}\n".encode(), f"## {NAME}'s package\n".encode()):
        s = scan_installer(tmp_path, {NOTICES_PATH: NOTICES + extra})
        # 3 in the member (it is no longer the pinned file: nothing blanked), 1 in the raw pass (the added line; the pinned window is a prefix)
        assert rule_counts(s) == {"identity.denylist": 4} and s.pins_applied == {"PX-5": 1}


def test_px5_negative_d_a_secret_in_the_paragraph_stays_a_finding(tmp_path):
    token = "gh" + "p_" + "a1B2" * 9
    para = PARAGRAPH + b"\n" + token.encode()
    file = NOTICES_HEAD + para + NOTICES_TAIL
    pin = ps.FilePin("", ps.NOTICES_MEMBER, sha(file), len(file), len(NOTICES_HEAD), len(para), sha(para), "PX-5")
    s = scan_installer(tmp_path, {NOTICES_PATH: file}, pins=(pin,))
    assert rule_counts(s) == {"secret.github-token": 1} and s.pins_applied == {"PX-5": 2}


def test_px5_negative_e_not_in_evidence_release_assets_or_image_layers(tmp_path):
    for label in ("THIRD_PARTY_NOTICES.txt", "Licenses/THIRD_PARTY_NOTICES.txt", "EVIDENCE.txt", "SHA256SUMS"):
        p = tmp_path / label.replace("/", "_")
        p.write_bytes(NOTICES)
        s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=(), notices_pins=(NOTICES_PIN,), today=BEFORE)
        s.scan_file(p, label)
        assert sum(s.findings.values()) == 2 and s.pins_applied == {}, label
    s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=(), notices_pins=(NOTICES_PIN,), today=BEFORE)
    s.files += 1
    s.member(layer({"app/" + ps.NOTICES_MEMBER: NOTICES}), "linux-amd64-05.layer", "linux-amd64-05.layer", "installer", 1)
    assert rule_counts(s) == {"identity.denylist": 4} and s.pins_applied == {}             # an image layer, named or not, never gets (b)
    assert rule_counts(scan_installer(tmp_path, {NOTICES_PATH: NOTICES}, image="ghcr.io/redevops-io/redevops-projects")) == {"identity.denylist": 4}
    assert rule_counts(scan_installer(tmp_path, {NOTICES_PATH: NOTICES}, label="bundle.tar.gz")) == {"identity.denylist": 4}


def test_px5_pins_stop_applying_on_the_review_date(tmp_path):
    assert scan_installer(tmp_path, {NOTICES_PATH: NOTICES}, today=datetime.date(2027, 2, 28)).findings == {}
    assert rule_counts(scan_installer(tmp_path, {NOTICES_PATH: NOTICES}, today=datetime.date(2027, 3, 1))) == {"identity.denylist": 4}


# ------------------------------------------------------------------------------------------------ PX-5 (c): the dependency's LICENSE.md inside an installer
LIC_MEMBER = "context_runtime-0.7.4.dist-info/licenses/LICENSE.md"
LIC_PIN = ps.FilePin("", LIC_MEMBER, sha(FILE), len(FILE), len(FIRST), len(PARAGRAPH), sha(PARAGRAPH), "PX-5")
LIC_PATH = "usr/lib/Some App/_internal/" + LIC_MEMBER


def test_px5c_the_exact_licence_file_at_its_dist_info_path_passes(tmp_path):
    s = scan_installer(tmp_path, {LIC_PATH: FILE}, pins=(LIC_PIN,), label="Some.App_0.1.11_amd64.deb")
    assert s.findings == {} and s.not_opened == [] and s.pins_applied == {"PX-5": 2}       # the member and the raw pass over data.tar
    assert rule_counts(scan_installer(tmp_path, {LIC_PATH: FILE}, pins=(), label="Some.App_0.1.11_amd64.deb")) == {"identity.denylist": 4}
    # inside a bundled executable, with Windows separators (as the MSI/NSIS sidecar member) and as the only path (the sidecar's own root)
    for where, name in (("Some.App_0.1.11_x64-setup.exe!redevops-sidecar.exe!context_runtime-0.7.4.dist-info\\licenses\\LICENSE.md",
                         "context_runtime-0.7.4.dist-info\\licenses\\LICENSE.md"),
                        ("railsapps_0.1.11_amd64.snap!root/usr/bin/redevops-sidecar!" + LIC_MEMBER, LIC_MEMBER)):
        s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=(), notices_pins=(LIC_PIN,), today=BEFORE)
        s.files += 1
        s.member(FILE, where, name, "installer", 2)
        assert s.findings == {} and s.pins_applied == {"PX-5": 1}, where


def test_px5c_negative_a_one_changed_byte_inside_or_outside_the_window_refuses(tmp_path):
    for mutated in (FILE.replace(b"made up", b"made-up"), FILE.replace(b"The end", b"The END"), FILE.replace(b"# Licence", b"# LICENCE")):
        assert mutated != FILE and len(mutated) == len(FILE)
        s = scan_installer(tmp_path, {LIC_PATH: mutated}, pins=(LIC_PIN,), label="Some.App_0.1.11_amd64.deb")
        assert rule_counts(s) == {"identity.denylist": 4} and s.pins_applied == {}


def test_px5c_negative_b_the_same_licence_at_any_other_path_refuses(tmp_path):
    for path in ("usr/lib/Some App/context_runtime-0.7.3.dist-info/licenses/LICENSE.md",    # another version
                 "usr/lib/Some App/context_runtime-0.7.4.dist-info/LICENSE.md",             # not under licenses/
                 "usr/lib/Some App/xcontext_runtime-0.7.4.dist-info/licenses/LICENSE.md",   # not at a path boundary
                 "usr/lib/Some App/LICENSE.md", "usr/lib/Some App/" + ps.NOTICES_MEMBER):   # another name; the notices path
        s = scan_installer(tmp_path, {path: FILE}, pins=(LIC_PIN,), label="Some.App_0.1.11_amd64.deb")
        assert rule_counts(s) == {"identity.denylist": 2}, path                            # the member pass refuses; only the raw window matched
    # and the notices pin never covers the licence file at the licence path, nor the licence pin a notices file
    assert rule_counts(scan_installer(tmp_path, {LIC_PATH: FILE}, pins=(NOTICES_PIN,))) == {"identity.denylist": 4}
    assert rule_counts(scan_installer(tmp_path, {NOTICES_PATH: NOTICES}, pins=(LIC_PIN,))) == {"identity.denylist": 4}


def test_px5c_negative_c_not_in_evidence_release_assets_or_image_layers(tmp_path):
    for label in ("LICENSE.md", LIC_MEMBER, "evidence/" + LIC_MEMBER, "EVIDENCE.txt"):      # a loose copy, as evidence or a release asset
        p = tmp_path / label.replace("/", "_")
        p.write_bytes(FILE)
        s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=(), notices_pins=(LIC_PIN,), today=BEFORE)
        s.scan_file(p, label)
        assert sum(s.findings.values()) == 2 and s.pins_applied == {}, label
    s = ps.Scanner(identities(), None, True, frozenset(), notes_pins=(), file_pins=(), notices_pins=(LIC_PIN,), today=BEFORE)
    s.files += 1
    s.member(layer({"app/" + LIC_MEMBER: FILE}), "linux-amd64-05.layer", "linux-amd64-05.layer", "installer", 1)
    assert rule_counts(s) == {"identity.denylist": 4} and s.pins_applied == {}
    assert rule_counts(scan_installer(tmp_path, {LIC_PATH: FILE}, pins=(LIC_PIN,), image="ghcr.io/redevops-io/redevops-projects")) == {"identity.denylist": 4}
    assert rule_counts(scan_installer(tmp_path, {LIC_PATH: FILE}, pins=(LIC_PIN,), label="bundle.tar.gz")) == {"identity.denylist": 4}


def test_px5c_negative_d_the_identity_elsewhere_or_a_secret_in_the_file_stays_a_finding(tmp_path):
    s = scan_installer(tmp_path, {LIC_PATH: FILE, "usr/share/doc/some-app/README": f"maintained by {NAME}\n".encode()}, pins=(LIC_PIN,),
                       label="Some.App_0.1.11_amd64.deb")
    assert rule_counts(s) == {"identity.denylist": 2} and s.pins_applied == {"PX-5": 2}
    token = "gh" + "p_" + "a1B2" * 9
    para = PARAGRAPH + b"\n" + token.encode()
    file = FIRST + para + LAST
    pin = ps.FilePin("", LIC_MEMBER, sha(file), len(file), len(FIRST), len(para), sha(para), "PX-5")
    s = scan_installer(tmp_path, {LIC_PATH: file}, pins=(pin,), label="Some.App_0.1.11_amd64.deb")
    assert rule_counts(s) == {"secret.github-token": 1} and s.pins_applied == {"PX-5": 2}


def test_px5_the_projects_image_entry_applies_only_to_the_projects_image():
    member = "usr/local/lib/python3.12/site-packages/context_runtime-0.7.5.dist-info/licenses/LICENSE.md"
    pin = ps.FilePin("ghcr.io/redevops-io/redevops-projects", member, sha(FILE), len(FILE), len(FIRST), len(PARAGRAPH), sha(PARAGRAPH), "PX-5")
    s = scan_layer({member: FILE}, image="ghcr.io/redevops-io/redevops-projects", pins=(pin,))
    assert s.findings == {} and s.pins_applied == {"PX-5": 2}
    for image in (IMAGE, "ghcr.io/redevops-io/redevops-runtime", None):
        assert rule_counts(scan_layer({member: FILE}, image=image, pins=(pin,))) == {"identity.denylist": 4}, image
    assert rule_counts(scan_layer({member: FILE + b"x"}, image="ghcr.io/redevops-io/redevops-projects", pins=(pin,))) == {"identity.denylist": 2}


# ---- the image gate wiring
def make_layout(tmp_path, files: dict[str, bytes], n=0) -> Path:
    blobs: dict[str, bytes] = {}

    def blob(data: bytes) -> dict:
        d = "sha256:" + sha(data)
        blobs["blobs/sha256/" + d[7:]] = data
        return {"digest": d, "size": len(data)}

    manifest = {"config": blob(b'{"config": {"Env": ["APP_HOME=/app"]}}'), "layers": [blob(layer(files))]}
    index = {"manifests": [{**blob(json.dumps(manifest).encode()), "platform": {"os": "linux", "architecture": "amd64"}}]}
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as t:
        for name, data in {"index.json": json.dumps(index).encode(), **blobs}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    p = tmp_path / f"{n}.image.tar"
    p.write_bytes(out.getvalue())
    return p


def test_the_image_gate_applies_the_pin_only_to_the_named_image(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(ps, "LICENCE_FILE_PINS", (FILE_PIN,))
    denylist = "b64:" + base64.b64encode(f"{TERM}\n{NAME}".encode()).decode()          # the only form accepted under GitHub Actions, where this test also runs
    monkeypatch.setenv("PRIVACY_DENYLIST", denylist)
    layout = make_layout(tmp_path, {MEMBER: FILE})

    def gate(*extra, n):
        monkeypatch.setenv("PRIVACY_DENYLIST", denylist)                                    # the scanner removes it from the environment once read
        rc = image_gate.main(["scan-layout", str(layout), "--record", str(tmp_path / f"r{n}.json"), "--require-denylist", *extra])
        seen = capsys.readouterr()
        return rc, seen.out + seen.err

    rc, out = gate("--image", IMAGE, n=1)
    assert rc == 0 and (tmp_path / "r1.json").exists() and "EXACT PIN PX-3: 2 span(s) blanked" in out and TERM not in out and NAME not in out
    for n, extra in enumerate((("--image", "ghcr.io/redevops-io/redevops-projects"), ("--image", IMAGE + "-x"), ()), start=2):
        rc, out = gate(*extra, n=n)
        assert rc == 1 and not (tmp_path / f"r{n}.json").exists() and "EXACT PIN" not in out and TERM not in out


@pytest.mark.parametrize("ref,repo", [("ghcr.io/redevops-io/edge-sentinel:0.6.7", IMAGE), (IMAGE + "@sha256:" + "a" * 64, IMAGE), (IMAGE + ":bundle-1", IMAGE)])
def test_the_published_image_reference_names_its_repository(ref, repo):
    assert image_gate.repository_of(ref) == repo


# ------------------------------------------------------------------------------------------------ the production pins: shape, reasons, expiry
def doc() -> str:
    return ps.__doc__


def test_the_review_date_is_ahead_and_a_test_fails_after_it_until_the_owner_re_reviews():
    review_by = datetime.date.fromisoformat(ps.PINS_REVIEW_BY)
    assert review_by == datetime.date(2027, 3, 1)
    assert datetime.datetime.now(datetime.timezone.utc).date() < review_by, "the exact pins are past their review date: re-review them, then move PINS_REVIEW_BY"
    assert ps.PINS_REVIEW_BY in doc()


def test_every_notes_pin_is_a_hash_and_is_written_where_the_scanner_documents_its_allowances():
    assert [p.tag for p in ps.NOTES_PINS] == ["v0.3.2", "v0.3.28", "v0.3.29", "v0.3.30", "v0.3.40", "v0.3.41"]
    assert sum(len(p.lines) for p in ps.NOTES_PINS) == 39
    for p in ps.NOTES_PINS:
        assert re.fullmatch(r"[0-9a-f]{64}", p.page_sha256) and isinstance(p.release_id, int) and p.release_id > 0
        assert list(p.lines) == list(range(p.lines[0], p.lines[-1] + 1)) and p.lines[0] >= 4
        assert p.tag in doc() and p.page_sha256 in doc() and str(p.release_id) in doc()
    assert len({p.page_sha256 for p in ps.NOTES_PINS}) == 6 and len({p.release_id for p in ps.NOTES_PINS}) == 6
    assert ps.NOTES_PIN_RULES == ("identity.denylist", "identity.running-account")


def test_the_file_pin_is_a_hash_and_is_written_where_the_scanner_documents_its_allowances():
    p, projects = ps.LICENCE_FILE_PINS
    assert p.image == "ghcr.io/redevops-io/edge-sentinel" and p.member.endswith("context_runtime-0.4.1.dist-info/licenses/LICENSE.md")
    assert re.fullmatch(r"[0-9a-f]{64}", p.file_sha256) and re.fullmatch(r"[0-9a-f]{64}", p.paragraph_sha256)
    assert (p.size, p.offset, p.length) == (3168, 2506, 590) and p.offset + p.length < p.size
    for text in (p.image, p.member, p.file_sha256, p.paragraph_sha256, "2506", "3096", "3168", "590", "raw-layer-pass window rule"):
        assert text in doc(), text
    assert p.paragraph_sha256 not in ps.LICENSE_PASSAGE_SHA256                           # a third wording: the existing allowance does not cover it
    assert p.pin == "PX-3" and projects.pin == "PX-5"
    # PX-5 (a): context_runtime 0.7.5's LICENSE.md is byte for byte the PX-3 file; only the image and the member path differ
    assert projects.image == "ghcr.io/redevops-io/redevops-projects"
    assert projects.member == "usr/local/lib/python3.12/site-packages/context_runtime-0.7.5.dist-info/licenses/LICENSE.md"
    # the 2026-12-12, 2026-12-15 and 2026-12-22 amendments moved only the path: no earlier dist-info path is pinned in the image
    assert not any(f"context_runtime-0.7.{n}.dist-info" in q.member for n in (1, 2, 3, 4)
                   for q in ps.LICENCE_FILE_PINS if q.image == projects.image)
    assert (projects.file_sha256, projects.size, projects.offset, projects.length, projects.paragraph_sha256) == (
        p.file_sha256, p.size, p.offset, p.length, p.paragraph_sha256)
    assert projects.image in doc() and projects.member in doc()


def test_the_notices_pins_are_hashes_and_are_written_where_the_scanner_documents_its_allowances():
    assert len(ps.NOTICES_FILE_PINS) == 21 and len({p.file_sha256 for p in ps.NOTICES_FILE_PINS}) == 21
    assert ps.NOTICES_MEMBER == "Licenses/THIRD_PARTY_NOTICES.txt"
    section = doc()[doc().index("  PX-5 "):doc().index("Proposed and NOT approved")]
    assert "owner-approved 2026-12-09 (coordinator relay), like PX-3" in section
    for p in ps.NOTICES_FILE_PINS:
        assert p.image == "" and p.member == ps.NOTICES_MEMBER and p.pin == "PX-5"
        assert re.fullmatch(r"[0-9a-f]{64}", p.file_sha256) and p.length == 590 and p.offset + p.length < p.size
        assert p.paragraph_sha256 == ps.LICENCE_FILE_PINS[0].paragraph_sha256                 # the one CR paragraph, nothing else
        for text in (p.file_sha256, str(p.size), str(p.offset)):
            assert text in section, text


def test_the_installer_licence_pin_is_the_image_file_at_its_dist_info_path_and_is_documented():
    old, new = ps.INSTALLER_LICENCE_PINS
    projects = ps.LICENCE_FILE_PINS[1]
    # (c) names the 0.1.11 installer's dist-info (context-runtime v0.7.4) and the 0.1.12 one's (v0.7.5); (a) the kernel's current pin (v0.7.5)
    assert [p.member for p in (old, new)] == ["context_runtime-0.7.4.dist-info/licenses/LICENSE.md", "context_runtime-0.7.5.dist-info/licenses/LICENSE.md"]
    assert projects.member.endswith("/" + new.member)
    section = doc()[doc().index("  PX-5 "):doc().index("Proposed and NOT approved")]
    for lic in (old, new):
        assert lic.image == "" and lic.pin == "PX-5"
        # the same bytes (a) pins: only the version in the path differs
        assert (lic.file_sha256, lic.size, lic.offset, lic.length, lic.paragraph_sha256) == (
            projects.file_sha256, projects.size, projects.offset, projects.length, projects.paragraph_sha256)
        for text in (lic.member, lic.file_sha256, "within the existing decision, no licence change", "(c) The dependency's LICENSE.md"):
            assert text in section, text
    # the 0.1.12 amendment states the limits of its approval
    for text in ("does not authorize relicensing", "distribution rights", "additional bundled dependencies", "Enterprise activation"):
        assert text in section, text
    s = ps.Scanner(identities(), None, True, frozenset())
    assert s.notices_pins == ps.NOTICES_FILE_PINS + ps.INSTALLER_LICENCE_PINS                # the gate's default: (b) and (c), nothing else


def test_the_pins_hold_no_name_no_pattern_and_no_private_word():
    source = (ROOT / "scripts" / "release" / "privacy_scan.py").read_text()
    pins = source[source.index("PINS_REVIEW_BY = "):source.index("ALLOWED_HOME_NAMES")]
    section = doc()[doc().index("EXACT PINS (three"):doc().index("Standard library only")]
    assert "re.compile" not in pins and "re.fullmatch" not in pins and "re.search" not in pins
    for text in (pins, section):
        for word in ("@gmail", "/users/", "/home/", "@hotmail"):
            assert word not in text.lower()


def test_only_the_approved_exceptions_exist():
    assert len(ps.NOTES_PINS) == 6 and len(ps.LICENCE_FILE_PINS) == 2 and len(ps.NOTICES_FILE_PINS) == 21 and len(ps.INSTALLER_LICENCE_PINS) == 2
    for not_approved in ("dockerignore", "chromium", "generate_release_notes"):
        assert not any(not_approved in str(p).lower()
                       for p in (*ps.NOTES_PINS, *ps.LICENCE_FILE_PINS, *ps.NOTICES_FILE_PINS, *ps.INSTALLER_LICENCE_PINS))
    assert "NOT approved" in doc() and "PX-2" in doc() and "PX-4" in doc()


def test_the_image_workflows_name_their_own_image_to_the_gate():
    # Each image workflow names the image it scans, so an exact pin applies only to the image it was approved for (PX-3: edge-sentinel,
    # PX-5: redevops-projects); the name comes from the job's own matrix or env, never from an input. Other image workflows (maintenance
    # releases) name no image: no pin is approved for them.
    seen = set()
    for f in sorted((ROOT / ".github" / "workflows").glob("oci-*.yml")):
        wf = yaml.safe_load(f.read_text())
        for job in wf["jobs"].values():
            for step in job.get("steps", []):
                run = str(step.get("run") or "")
                if "image_gate.py scan-layout" in run:
                    if f.name not in ("oci-edge-sentinel.yml", "oci-release.yml"):
                        assert "--image" not in run, f"{f.name}: no pin is approved for this workflow's images"
                        continue
                    assert '--image "ghcr.io/redevops-io/${NAME}"' in run, f"{f.name}: the gate must be told which image it scans"
                    assert "inputs." not in run
                    seen.add(f.name)
                    if f.name == "oci-edge-sentinel.yml":
                        assert job["env"]["NAME"] == "edge-sentinel"
                    else:
                        assert job["env"]["NAME"] == "${{ matrix.name }}"
                        assert {m["name"] for m in job["strategy"]["matrix"]["include"]} == {"redevops-runtime", "redevops-projects"}
    assert seen == {"oci-edge-sentinel.yml", "oci-release.yml"}
