"""The installed-facts fixture builder never reads the sealed blind set, whatever a pack, a link, a case id, an alias or an output path says.

Every "sealed" folder here is a stand-in in a temporary directory; the real blind set is never touched.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "packaging/acceptance/installed_facts/fixtures.py"
SECRET = "SEALED SECRET TEXT"


def _load(monkeypatch=None, env=None):
    if monkeypatch is not None and env is not None:
        monkeypatch.setenv("AA_SEALED_DIRS", env)
    spec = importlib.util.spec_from_file_location("installed_facts_fixtures_t", FIXTURES)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pack(root: Path, cid: str, text: str = "MASTER SERVICES AGREEMENT text.", question: str = "q?") -> Path:
    (root / "cases" / "legal").mkdir(parents=True, exist_ok=True)
    (root / "docs" / cid).mkdir(parents=True, exist_ok=True)
    (root / "docs" / cid / "B0.txt").write_text(text)
    (root / "cases" / "legal" / f"{cid}.json").write_text(json.dumps({"id": cid, "question": question, "public_safe": True, "expect": {}}))
    return root


@pytest.fixture
def fx(tmp_path, monkeypatch):
    sealed = tmp_path / "Sealed" / "blind-amendments-v1"
    _pack(sealed, "S01", SECRET, question="SEALED QUESTION?")
    mod = _load()
    monkeypatch.setattr(mod, "SEALED", [str(sealed)])
    mod.sealed_dir = sealed
    return mod


def _out(tmp_path: Path, name: str = "out") -> Path:
    o = tmp_path / "work" / name
    o.mkdir(parents=True)
    return o


def _never_copied(out: Path) -> None:
    for p in out.rglob("*"):
        if p.is_file() and not p.is_symlink():
            t = p.read_text(errors="replace")
            assert SECRET not in t and "SEALED QUESTION" not in t, p


def _case_insensitive(p: Path) -> bool:
    alt = Path(str(p).swapcase())
    try:
        return alt.exists() and os.stat(alt).st_ino == os.stat(p).st_ino
    except OSError:
        return False


def _refused(fx, out, packs):
    with pytest.raises(fx.Refused):
        fx.build(str(out), [str(p) for p in packs])
    _never_copied(out)


def test_a_plain_pack_is_built(fx, tmp_path):
    pack = _pack(tmp_path / "packs" / "p", "L90")
    out = _out(tmp_path)
    m = fx.build(str(out), [str(pack)])
    assert any(f["id"] == "pack1-L90" for f in m["fixtures"]) and (out / "folders" / "pack1-L90" / "B0.txt").read_text().startswith("MASTER")
    assert any(f["id"] == "public-L13" for f in m["fixtures"])


def test_the_sealed_default_is_kept_and_extra_dirs_are_added(monkeypatch, tmp_path):
    mod = _load(monkeypatch, str(tmp_path / "x") + os.pathsep + str(tmp_path / "y"))
    assert mod.SEALED[0].endswith(os.path.join("desktop-next", "blind-amendments-v1")) and len(mod.SEALED) == 3


def test_the_sealed_set_itself_inside_or_around_is_refused(fx, tmp_path):
    for p in (fx.sealed_dir, fx.sealed_dir / "docs", fx.sealed_dir.parent, tmp_path):
        _refused(fx, _out(tmp_path, f"o{abs(hash(str(p)))}"), [p])


def test_a_case_variant_of_the_sealed_set_is_refused(fx, tmp_path):
    if not _case_insensitive(fx.sealed_dir):
        pytest.skip("this filesystem is case-sensitive: a case variant is another folder")
    variant = Path(str(fx.sealed_dir).replace("Sealed", "SEALED").replace("blind-amendments-v1", "BLIND-Amendments-V1"))
    _refused(fx, _out(tmp_path), [variant])


def test_a_firmlink_alias_of_the_sealed_set_is_refused(fx, tmp_path):
    alias = Path("/System/Volumes/Data" + os.path.realpath(fx.sealed_dir))
    if sys.platform != "darwin" or not alias.is_dir():
        pytest.skip("no /System/Volumes/Data firmlink here")
    _refused(fx, _out(tmp_path), [alias])


def test_a_link_to_the_sealed_set_under_another_name_is_refused(fx, tmp_path):
    link = tmp_path / "harmless-pack"
    link.symlink_to(fx.sealed_dir, target_is_directory=True)
    _refused(fx, _out(tmp_path), [link])


def test_a_linked_docs_folder_or_file_inside_a_pack_is_refused(fx, tmp_path):
    pack = _pack(tmp_path / "packs" / "p", "L91")
    shutil.rmtree(pack / "docs" / "L91")
    (pack / "docs" / "L91").symlink_to(fx.sealed_dir / "docs" / "S01", target_is_directory=True)
    _refused(fx, _out(tmp_path, "a"), [pack])
    pack2 = _pack(tmp_path / "packs" / "p2", "L92")
    (pack2 / "docs" / "L92" / "Z.txt").symlink_to(fx.sealed_dir / "docs" / "S01" / "B0.txt")
    _refused(fx, _out(tmp_path, "b"), [pack2])


def test_a_hard_linked_sealed_document_is_refused(fx, tmp_path):
    pack = _pack(tmp_path / "packs" / "p", "L93")
    os.link(fx.sealed_dir / "docs" / "S01" / "B0.txt", pack / "docs" / "L93" / "Z.txt")
    _refused(fx, _out(tmp_path), [pack])


def test_a_hard_linked_sealed_case_is_refused(fx, tmp_path):
    pack = _pack(tmp_path / "packs" / "p", "S01", "plain")
    (pack / "cases" / "legal" / "S01.json").unlink()
    os.link(fx.sealed_dir / "cases" / "legal" / "S01.json", pack / "cases" / "legal" / "S01.json")
    out = _out(tmp_path)
    _refused(fx, out, [pack])
    assert not (out / "fixtures.json").exists()


def test_a_folder_swapped_for_a_link_between_check_and_copy_is_refused(fx, tmp_path, monkeypatch):
    pack = _pack(tmp_path / "packs" / "p", "L95")
    target = pack / "docs" / "L95"

    def swap(stage, path):
        if stage == "before-copy" and Path(path) == target and not target.is_symlink():
            shutil.rmtree(target)
            target.symlink_to(fx.sealed_dir / "docs" / "S01", target_is_directory=True)
    monkeypatch.setattr(fx, "TEST_HOOK", swap)
    _refused(fx, _out(tmp_path), [pack])


@pytest.mark.parametrize("cid", ["../../Sealed/blind-amendments-v1/docs/S01", "..", "a/b", "S01 ", ""])
def test_a_case_id_that_is_not_a_plain_name_is_refused(fx, tmp_path, cid):
    pack = _pack(tmp_path / "packs" / "p", "L96")
    (pack / "cases" / "legal" / "evil.json").write_text(json.dumps({"id": cid, "question": "q?", "public_safe": True}))
    _refused(fx, _out(tmp_path), [pack])


def test_a_missing_empty_or_partial_pack_is_refused(fx, tmp_path):
    _refused(fx, _out(tmp_path, "a"), [tmp_path / "no-such-pack"])
    notpack = tmp_path / "packs" / "np"
    (notpack / "docs").mkdir(parents=True)
    _refused(fx, _out(tmp_path, "b"), [notpack])
    empty = tmp_path / "packs" / "empty"
    (empty / "cases" / "legal").mkdir(parents=True)
    (empty / "docs").mkdir()
    _refused(fx, _out(tmp_path, "c"), [empty])
    partial = _pack(tmp_path / "packs" / "partial", "L97")
    (partial / "cases" / "legal" / "L98.json").write_text(json.dumps({"id": "L98", "question": "q?", "expect": {}}))
    _refused(fx, _out(tmp_path, "d"), [partial])


def test_the_output_directory_is_guarded_before_anything_is_removed(fx, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    keep = tmp_path / "home" / "folders" / "keep.txt"
    keep.parent.mkdir()
    keep.write_text("x")
    bad = [tmp_path / "home", fx.sealed_dir, fx.sealed_dir / "docs", Path(os.sep)]
    if _case_insensitive(fx.sealed_dir):
        bad.append(Path(str(fx.sealed_dir).replace("blind-amendments-v1", "BLIND-AMENDMENTS-V1")))
    before = sorted(p.name for p in fx.sealed_dir.iterdir())
    for b in bad:
        with pytest.raises(fx.Refused):
            fx.build(str(b), [])
    assert sorted(p.name for p in fx.sealed_dir.iterdir()) == before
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
        fx.build(str(out), [str(fx.sealed_dir)])
    assert sorted(p.name for p in (out / "folders").iterdir()) == before


# ── third review: links into sealed SUBFOLDERS, ancestor races, self-checks ────────────────────────────────────────────────────────
def test_a_link_into_a_sealed_subfolder_is_refused_as_pack_and_as_output(fx, tmp_path):
    _pack(fx.sealed_dir / "inner" / "pk", "S02", SECRET)
    lnk = tmp_path / "lnk"
    lnk.symlink_to(fx.sealed_dir / "inner", target_is_directory=True)
    _refused(fx, _out(tmp_path), [lnk / "pk"])
    before = sorted(p.name for p in (fx.sealed_dir / "inner").iterdir())
    with pytest.raises(fx.Refused):
        fx.build(str(lnk / "out"), [])
    assert sorted(p.name for p in (fx.sealed_dir / "inner").iterdir()) == before


@pytest.mark.skipif(not getattr(os, "O_NOFOLLOW", 0) or os.open not in os.supports_dir_fd, reason="needs directory descriptors")
def test_an_ancestor_swapped_after_the_name_checks_is_caught_by_the_descriptor_walk(fx, tmp_path, monkeypatch):
    _pack(fx.sealed_dir / "inner" / "pk", "S03", SECRET)
    outer = tmp_path / "packs" / "A"
    pack = _pack(outer / "pk", "L99")
    real = fx.SG.Guard.check_path

    def check_then_swap(self, path, what):
        real(self, path, what)
        if what == "the pack" and Path(path) == pack and not outer.is_symlink():
            os.rename(outer, str(outer) + ".old")                    # the race: after every name check, before the open
            outer.symlink_to(fx.sealed_dir / "inner", target_is_directory=True)
    monkeypatch.setattr(fx.SG.Guard, "check_path", check_then_swap)
    _refused(fx, _out(tmp_path), [pack])


def test_a_missing_sealed_root_stops_the_run_unless_its_absence_is_declared(fx, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(fx, "SEALED", [str(tmp_path / "gone")])
    monkeypatch.delenv("AA_SEALED_ABSENT_OK", raising=False)
    with pytest.raises(fx.Refused, match="missing"):
        fx.build(str(_out(tmp_path, "a")), [])
    monkeypatch.setenv("AA_SEALED_ABSENT_OK", "1")
    fx.build(str(_out(tmp_path, "b")), [])


def test_zero_or_unstable_inodes_stop_the_run(fx, tmp_path, monkeypatch):
    real = os.stat

    class Zero:
        def __init__(self, st):
            self._st = st

        def __getattr__(self, k):
            return 0 if k == "st_ino" else getattr(self._st, k)

    def zero_for_sealed(p, *a, **k):
        st = real(p, *a, **k)
        return Zero(st) if str(p) == str(fx.sealed_dir) else st
    monkeypatch.setattr(fx.SG.os, "stat", zero_for_sealed)
    with pytest.raises(fx.Refused, match="inode"):
        fx.build(str(_out(tmp_path)), [])


def test_packs_are_named_datasets(fx, tmp_path):
    pack = _pack(tmp_path / "packs" / "p", "L90")
    m = fx.build(str(_out(tmp_path, "a")), [("pack2", str(pack))])
    assert any(f["id"] == "pack2-L90" and f["dataset"] == "pack2" for f in m["fixtures"]) and m["datasets"] == ["public", "pack2"]
    for bad in ("public", "Pack", "../x"):
        with pytest.raises(fx.Refused):
            fx.build(str(_out(tmp_path, f"b{abs(hash(bad))}")), [(bad, str(pack))])


# ── fourth review ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX password database")
def test_the_sealed_root_comes_from_the_account_not_from_home(monkeypatch, tmp_path):
    import pwd
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    mod = _load()
    assert mod.SEALED[0] == os.path.join(pwd.getpwuid(os.getuid()).pw_dir, "qualification", "desktop-next", "blind-amendments-v1")


def test_absence_is_honoured_only_on_a_ci_runner(fx, tmp_path, monkeypatch):
    monkeypatch.setattr(fx, "SEALED", [str(tmp_path / "gone")])
    monkeypatch.setenv("AA_SEALED_ABSENT_OK", "1")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(fx.Refused, match="missing"):
        fx.build(str(_out(tmp_path, "a")), [])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    fx.build(str(_out(tmp_path, "b")), [])


def test_a_refused_output_creates_nothing(fx, tmp_path):
    inside = fx.sealed_dir / "new-out"
    with pytest.raises(fx.Refused):
        fx.build(str(inside), [])
    assert not inside.exists()
    lnk = tmp_path / "lnk2"
    lnk.symlink_to(fx.sealed_dir, target_is_directory=True)
    with pytest.raises(fx.Refused):
        fx.build(str(lnk / "made-through-a-link"), [])
    assert not (fx.sealed_dir / "made-through-a-link").exists()


@pytest.mark.parametrize("name", ["constructor", "prototype", "hasownproperty", "tostring", "public", "generated"])
def test_reserved_pack_names_are_refused(fx, tmp_path, name):
    pack = _pack(tmp_path / "packs" / "p", "L90")
    with pytest.raises(fx.Refused):
        fx.build(str(_out(tmp_path)), [(name, str(pack))])


def test_fixture_id_collisions_and_reserved_names_in_any_case_are_refused(fx, tmp_path):
    p1, p2 = _pack(tmp_path / "packs" / "p1", "b-c"), _pack(tmp_path / "packs" / "p2", "c")
    with pytest.raises(fx.Refused, match="used twice"):
        fx.build(str(_out(tmp_path, "a")), [("a", str(p1)), ("a-b", str(p2))])
    p3 = _pack(tmp_path / "packs" / "p3", "family")
    for name in ("gen", "constructor"):
        with pytest.raises(fx.Refused):
            fx.build(str(_out(tmp_path, f"b{name}")), [(name, str(p3))])
    assert "hasownproperty" in fx.RESERVED and "__definegetter__" in fx.RESERVED and all(n == n.lower() for n in fx.RESERVED)


def test_public_cases_carry_their_slot_hints(fx, tmp_path):
    m = fx.build(str(_out(tmp_path)), [])
    l18 = next(f for f in m["fixtures"] if f["id"] == "public-L18")
    assert l18["slot_hints"] == ["cure period"]


def test_the_public_cases_name_the_slot_of_their_figure(fx, tmp_path):
    m = {f["id"]: f for f in fx.build(str(_out(tmp_path)), [])["fixtures"]}
    assert m["public-L13"]["slot_hints"] == ["Warranty Period"] and m["public-L14"]["slot_hints"] == ["Monthly Fee"]
    assert m["public-L15"]["slot_hints"] == ["Liability Cap"] and m["public-L16"]["slot_hints"] == ["Monthly Fee"]
    assert m["public-L18"]["slot_hints"] == ["cure period"]                                   # no explicit slot: its phrase is the clause term
    assert m["public-L17"]["slot_hints"] == ["Monthly Fee"]
    assert {m[f"public-L{n}"]["slot_hints_from"] for n in (13, 14, 15, 16, 17)} == {"slot"} and m["public-L18"]["slot_hints_from"] == "phrases"
