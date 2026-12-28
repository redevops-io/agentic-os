"""The sidecar's `extract-text` subcommand: one JSON object on stdout, no server, nothing created (packaging/sidecar_main.py)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENTRY = REPO / "packaging" / "sidecar_main.py"
CHECK = REPO / "packaging" / "check-sidecar-cli.py"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


main_mod = _load(ENTRY, "_sidecar_main_knowledge")
check = _load(CHECK, "_check_sidecar_cli_knowledge")


@pytest.mark.parametrize("argv,action", [
    (["extract-text", "a.pdf"], "extract-text"), (["extract-text", "--max-bytes", "5", "a.pdf"], "extract-text"), (["extract-text", "--", "-a.pdf"], "extract-text"),
    (["extract-text"], "error"), (["extract-text", "-h"], "help"), (["extract-text", "--help"], "help"), (["EXTRACT-TEXT", "a"], "error"),
    # the existing commands are unchanged
    (["serve"], "serve"), (["bootstrap"], "bootstrap"), ([], "error"), (["serve", "x"], "error"),
])
def test_parse_args(argv, action):
    assert main_mod.parse_args(argv)[0] == action


def test_usage_names_the_subcommand_and_stays_ascii():
    main_mod.USAGE.encode("ascii")
    assert "extract-text" in main_mod.USAGE


def _run(args, tmp_path):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"), "PYTHONPATH": str(REPO)}
    (tmp_path / "home").mkdir(exist_ok=True)
    before = sorted(os.listdir(tmp_path / "home"))
    p = subprocess.run([sys.executable, str(ENTRY), *args], env=env, cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    assert sorted(os.listdir(tmp_path / "home")) == before                  # no state directory, no launch code, nothing written
    return p


def test_extract_text_prints_one_json_object_and_starts_nothing(tmp_path):
    f = tmp_path / "note.md"
    f.write_text("hello subcommand\n", encoding="utf-8")
    p = _run(["extract-text", str(f)], tmp_path)
    assert p.returncode == 0 and p.stderr == b""
    out = json.loads(p.stdout.decode("utf-8"))
    assert out["status"] == "ok" and out["text"] == "hello subcommand\n" and out["locator"] == []
    assert b"launch" not in p.stdout.lower()


def test_extract_text_reports_a_skip_and_honours_max_bytes(tmp_path):
    f = tmp_path / "big.txt"
    f.write_text("x" * 100)
    out = json.loads(_run(["extract-text", "--max-bytes", "10", str(f)], tmp_path).stdout)
    assert (out["status"], out["reason"]) == ("skipped", "too_large")
    out = json.loads(_run(["extract-text", str(tmp_path / "missing.txt")], tmp_path).stdout)
    assert out["reason"] == "unreadable"


def test_bad_arguments_fail_closed(tmp_path):
    for args in (["extract-text"], ["extract-text", "--bogus", "x"], ["extract-text", "a", "b"], ["extract-text", "--max-bytes", "nan", "a"]):
        p = _run(args, tmp_path)
        assert p.returncode == 2 and p.stdout == b"", args


def test_the_check_script_covers_the_new_command(capsys):
    assert any(a[:1] == ["extract-text"] for a, _rc, _s in check.CASES)
    assert check.main(["--python-entry", str(ENTRY)]) == 0
