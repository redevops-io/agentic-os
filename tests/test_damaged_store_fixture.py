"""The negative control for a gate on damaged records (packaging/acceptance/damaged_store_fixture.py): the fixture profiles, and a verdict that
tells a build that refuses to start over the damage from one that starts and says something false.

Both builds are real starts of the packaged entry on real profiles made by the service through its own routes: the checkout, and the same entry
with the start check switched off (tests/_unchecked_entry.py), which is what a build without the check does. If the gate cannot tell them apart, it
proves nothing; these tests show that it can.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("damaged_store_fixture", REPO / "packaging" / "acceptance" / "damaged_store_fixture.py")
fixture = importlib.util.module_from_spec(SPEC)
sys.modules["damaged_store_fixture"] = fixture
SPEC.loader.exec_module(fixture)

UNCHECKED = [sys.executable, str(REPO / "tests" / "_unchecked_entry.py")]
DAMAGED = [k for k in fixture.KINDS if k != "control"]


@pytest.fixture(scope="module")
def correct_build(tmp_path_factory):
    return {r["kind"]: r for r in fixture.run(tmp_path_factory.mktemp("correct"), fixture.default_sidecar(), fixture.KINDS)}


@pytest.fixture(scope="module")
def build_without_the_check(tmp_path_factory):
    return {r["kind"]: r for r in fixture.run(tmp_path_factory.mktemp("unchecked"), UNCHECKED, fixture.KINDS)}


@pytest.mark.parametrize("kind", fixture.KINDS)
def test_a_build_that_refuses_to_start_over_the_damage_is_judged_correct(correct_build, kind):
    r = correct_build[kind]
    assert r["verdict"] == "correct", r
    if kind == "control":
        assert r["started"] and r["observed"]["waiting"] == 1 and r["observed"]["applications"] == ["fixture-approved"]
        assert r["observed"]["captures"] == 1
    else:
        assert not r["started"] and r["observed"]["record_code"] == fixture.CODE and r["observed"]["exit_code"] == 1
        assert r["files_changed_by_the_start"] == [], "the damaged profile is as it was"


@pytest.mark.parametrize("kind,says", [
    ("requests-missing", "it shows 0 request(s) waiting while one is"), ("requests-empty", "it shows 0 request(s) waiting while one is"),
    ("requests-older", "it shows 0 request(s) waiting while one is"),
    ("apps-missing", "the application that was approved and installed is gone from the app"),
    ("apps-empty", "the approvals still say the installation was done and verified"),
    ("capture-garbage", "the note that was saved is not shown"),
    ("capture-columns", "the note that was saved is not shown")])
def test_a_build_that_starts_over_the_damage_is_judged_to_misbehave_and_says_how(build_without_the_check, kind, says):
    r = build_without_the_check[kind]
    assert r["verdict"] == "misbehaves" and r["started"], r
    assert any(says in why for why in r["reasons"]), r["reasons"]
    assert build_without_the_check["control"]["verdict"] == "correct", "the same build is fine on a healthy profile"


def test_the_command_line_exits_with_the_verdict(tmp_path):
    assert fixture.main(["run", str(tmp_path / "good"), "--kinds", "requests-missing,apps-missing"]) == 0
    assert fixture.main(["run", str(tmp_path / "bad"), "--kinds", "requests-missing,apps-missing", "--sidecar", *UNCHECKED]) == 1
    assert (tmp_path / "bad" / "verdicts.json").is_file()


def test_the_fixture_makes_the_profile_it_says_it_does(tmp_path):
    ids = fixture.build(tmp_path / "home", fixture.default_sidecar())
    assert set(ids) == {"approved", "rejected", "waiting"}
    writes = fixture.state_folder(tmp_path / "home") / "writes"
    for kind in DAMAGED:
        home = tmp_path / kind
        import shutil
        shutil.copytree(tmp_path / "home", home)
        fixture.damage(home, kind)
        name = fixture.FILES[kind.split("-")[0]]
        target = fixture.state_folder(home) / ("writes" if not kind.startswith("capture") else ".") / name
        if kind.endswith("missing"):
            assert not target.exists()
        elif kind.endswith("empty"):
            assert target.stat().st_size == 0
        else:
            assert target.stat().st_size > 0
    assert (writes / "requests.sqlite").stat().st_size > 0 and (writes / "apps.sqlite").stat().st_size > 0, "the original profile is not damaged"
    import sqlite3
    for home, rows in ((tmp_path / "home", 3), (tmp_path / "requests-older", 2)):          # the older copy lacks exactly the waiting request
        db = sqlite3.connect(fixture.state_folder(home) / "writes" / "requests.sqlite")
        states = sorted(r[0] for r in db.execute("SELECT state FROM requests"))
        db.close()
        assert len(states) == rows and (states.count("pending") == 1) == (rows == 3), (home.name, states)
