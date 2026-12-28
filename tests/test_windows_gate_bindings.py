"""The release gates windows-signing-link and windows-signed-qualification are bound to the owner-signed post-sign record and to the installers' hashes. Found by running the negative controls on real
artifacts: a signing link with a changed signed payload hash, or naming other installers, was accepted by the gate (only the publication step's `windows-link-check` noticed)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gate_retention as T  # noqa: E402

gr = T.gr


@pytest.fixture()
def world(tmp_path):
    ev, manual = T.make_evidence(tmp_path)
    return ev, manual, dict(T.RECORDS[str(manual)])


def judge(world, record="given", commit=T.nsf.COMMIT):
    ev, manual, rec = world
    report = gr.evaluate(T.MANIFEST, "release", ev, manual, [], T.ARTIFACTS, T.SIGNED, commit, None, None, rec if record == "given" else record)
    return [f for f in report["blocking"] if f["gate"] in ("windows-signing-link", "windows-signed-qualification")]


def text(findings):
    return " | ".join(f["gate"] + " " + f["check"] + " " + f["detail"] for f in findings)


def link_path(world):
    return world[1] / "windows-post-sign" / "signing-link.json"


def edit(path, fn):
    d = json.loads(path.read_text())
    fn(d)
    path.write_text(json.dumps(d, indent=1))


def test_genuine_evidence_bound_to_the_record_is_accepted(world):
    assert judge(world) == []


def test_a_signing_link_that_is_not_the_file_the_record_names_is_refused(world):
    edit(link_path(world), lambda d: d.update(signing_run_id="999"))
    assert "windows_signing_link_sha256" in text(judge(world))


def test_post_sign_results_that_are_not_the_file_the_record_names_are_refused(world):
    path = world[1] / "windows-post-sign" / "post-sign-results.json"
    edit(path, lambda d: d.update(note="edited"))
    assert "windows_post_sign_results_sha256" in text(judge(world))


@pytest.mark.parametrize("record", [None, {}])
def test_the_release_scope_needs_the_post_sign_record(world, record):
    assert "needs --post-sign-record" in text(judge(world, record=record)) or "is not the file the post-sign record names" in text(judge(world, record=record))


def test_a_signing_link_that_names_another_signed_installer_is_refused_even_if_the_record_names_that_file(world):
    edit(link_path(world), lambda d: d["installers"]["msi"].update(signed_sha256="1" * 64))
    world[2].update(T.post_sign_record_of(world[1]))                           # the record is made from the edited file: only the installer binding can refuse it
    assert "installers.msi.signed_sha256" in text(judge(world))


def test_a_signing_link_that_names_another_unsigned_installer_is_refused(world):
    edit(link_path(world), lambda d: d["installers"]["nsis"].update(unsigned_sha256="2" * 64))
    world[2].update(T.post_sign_record_of(world[1]))
    assert "installers.nsis.unsigned_sha256" in text(judge(world))


def test_the_gates_declare_the_bindings():
    gates = {g["id"]: g for g in T.MANIFEST["manual_gates"]}
    assert gates["windows-signing-link"]["record_sha256_key"] == "windows_signing_link_sha256" and gates["windows-signing-link"]["bound_hashes"]["signed"]
    assert gates["windows-signed-qualification"]["record_sha256_key"] == "windows_post_sign_results_sha256"
