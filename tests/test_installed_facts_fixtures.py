"""The installed-facts fixture builder never reads the sealed blind set, whatever a pack, a link, a case id or an output path says.

Every "sealed" folder here is a fake one in a temporary directory; the real blind set is never touched.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("installed_facts_fixtures", ROOT / "packaging/acceptance/installed_facts/fixtures.py")


@pytest.fixture
def fx(tmp_path, monkeypatch):
    mod = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(mod)
    sealed = tmp_path / "sealed" / "blind-amendments-v1"
    _pack(sealed, "S01", "SEALED SECRET TEXT")
    monkeypatch.setattr(mod, "SEALED", [os.path.realpath(sealed)])
    mod._sealed_dir = sealed
    return mod


def _pack(root: Path, cid: str, text: str = "MASTER SERVICES AGREEMENT text.") -> Path:
    (root / "cases" / "legal").mkdir(parents=True, exist_ok=True)
    (root / "docs" / cid).mkdir(parents=True, exist_ok=True)
    (root / "docs" / cid / "B0.txt").write_text(text)
    (root / "cases" / "legal" / f"{cid}.json").write_text(json.dumps({"id": cid, "question": "q?", "public_safe": True, "expect": {}}))
    return root


def _out(tmp_path: Path) -> Path:
    o = tmp_path / "work" / "out"
    o.mkdir(parents=True)
    return o


def _never_copied(out: Path) -> None:
    for p in out.rglob("*"):
        if p.is_file():
            assert "SEALED SECRET TEXT" not in p.read_text(errors="replace")


def test_a_plain_pack_is_built(fx, tmp_path):
    pack = _pack(tmp_path / "packs" / "p", "L90")
    out = _out(tmp_path)
    m = fx.build(str(out), [str(pack)])
    assert any(f["id"] == "pack1-L90" for f in m["fixtures"]) and (out / "folders" / "pack1-L90" / "B0.txt").exists()
    assert any(f["id"] == "public-L13" for f in m["fixtures"])            # the public pack is always there


def test_the_sealed_set_itself_is_refused(fx, tmp_path):
    out = _out(tmp_path)
    with pytest.raises(fx.Refused):
        fx.build(str(out), [str(fx._sealed_dir)])
    _never_copied(out)


def test_a_folder_inside_or_around_the_sealed_set_is_refused(fx, tmp_path):
    out = _out(tmp_path)
    for p in (fx._sealed_dir / "docs", fx._sealed_dir.parent, tmp_path):
        with pytest.raises(fx.Refused):
            fx.build(str(out), [str(p)])
    _never_copied(out)


def test_a_link_to_the_sealed_set_under_another_name_is_refused(fx, tmp_path):
    link = tmp_path / "harmless-pack"
    link.symlink_to(fx._sealed_dir, target_is_directory=True)
    out = _out(tmp_path)
    with pytest.raises(fx.Refused):
        fx.build(str(out), [str(link)])
    _never_copied(out)


def test_a_linked_docs_folder_inside_a_pack_is_refused(fx, tmp_path):
    pack = _pack(tmp_path / "packs" / "p", "L91")
    target = pack / "docs" / "L91"
    for f in target.iterdir():
        f.unlink()
    target.rmdir()
    target.symlink_to(fx._sealed_dir / "docs" / "S01", target_is_directory=True)
    out = _out(tmp_path)
    with pytest.raises(fx.Refused):
        fx.build(str(out), [str(pack)])
    _never_copied(out)


def test_a_linked_file_inside_a_pack_is_refused(fx, tmp_path):
    pack = _pack(tmp_path / "packs" / "p", "L92")
    (pack / "docs" / "L92" / "Z.txt").symlink_to(fx._sealed_dir / "docs" / "S01" / "B0.txt")
    out = _out(tmp_path)
    with pytest.raises(fx.Refused):
        fx.build(str(out), [str(pack)])
    _never_copied(out)


@pytest.mark.parametrize("cid", ["../../sealed/blind-amendments-v1/docs/S01", "..", "a/b", "S01 ", ""])
def test_a_case_id_that_is_not_a_plain_name_is_refused(fx, tmp_path, cid):
    pack = _pack(tmp_path / "packs" / "p", "L93")
    (pack / "cases" / "legal" / "evil.json").write_text(json.dumps({"id": cid, "question": "q?", "public_safe": True}))
    out = _out(tmp_path)
    with pytest.raises(fx.Refused):
        fx.build(str(out), [str(pack)])
    _never_copied(out)


def test_the_output_directory_is_guarded_before_anything_is_removed(fx, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    keep = tmp_path / "home" / "folders" / "keep.txt"
    keep.parent.mkdir()
    keep.write_text("x")
    for bad in (tmp_path / "home", fx._sealed_dir, fx._sealed_dir / "docs", Path(os.sep)):
        with pytest.raises(fx.Refused):
            fx.build(str(bad), [])
    link = tmp_path / "outlink"
    link.symlink_to(_out(tmp_path), target_is_directory=True)
    with pytest.raises(fx.Refused):
        fx.build(str(link), [])
    assert keep.exists()


def test_a_refused_pack_removes_nothing(fx, tmp_path):
    out = _out(tmp_path)
    fx.build(str(out), [])
    before = sorted(p.name for p in (out / "folders").iterdir())
    with pytest.raises(fx.Refused):
        fx.build(str(out), [str(fx._sealed_dir)])
    assert sorted(p.name for p in (out / "folders").iterdir()) == before
