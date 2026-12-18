"""deploy/apps/suite.sh and its HTTP half (bootstrap/suite_bootstrap.py): static guards and the manifest writer, without Docker.

The live path (bring-up, keys, seed, read-back) needs the cores and is verified by running `./suite.sh up`; these checks keep
the properties that must not regress in review: no secret is printed or written to the manifest, the files are private, the
tenant is synthetic, and the bootstrap needs nothing but the standard library of the Projects image.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APPS = ROOT / "deploy" / "apps"
SUITE_SH = APPS / "suite.sh"
BOOT = APPS / "bootstrap" / "suite_bootstrap.py"
TENANT = json.loads((APPS / "bootstrap" / "tenant.json").read_text(encoding="utf-8"))


def test_suite_sh_is_executable_bash_that_parses():
    assert os.access(SUITE_SH, os.X_OK)
    assert SUITE_SH.read_text(encoding="utf-8").startswith("#!/usr/bin/env bash\n")
    assert subprocess.run(["bash", "-n", str(SUITE_SH)], capture_output=True).returncode == 0


def test_suite_sh_has_no_early_exit_reader_in_a_pipeline():
    """With pipefail, `cmd | grep -q` fails at random when grep exits first (SIGPIPE): has_service once skipped provisioning."""
    text = SUITE_SH.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    offenders = [line for line in text.splitlines() if re.search(r"\|\s*(grep\s+-\w*q|head\b)", line) and not line.lstrip().startswith("#")
                 and not line.lstrip().startswith("printf '%s' \"$project\"")]
    assert not offenders, offenders


def test_suite_sh_never_puts_a_secret_on_a_command_line_or_the_terminal():
    text = SUITE_SH.read_text(encoding="utf-8")
    # values reach awk and the containers through the environment (NAME=... cmd / exec -e NAME), never as an argument
    assert 'NAME="$1" VALUE="$2" awk' in text
    for line in text.splitlines():
        if re.search(r"\b(say|echo|printf)\b", line):
            assert not re.search(r"\$\(value_of [A-Z_]*(PASSWORD|SECRET|KEY|TOKEN|AUTH)", line), line
            assert "$out" not in line, line


def test_the_bootstrap_uses_only_the_standard_library():
    """It runs as `python -I` in the Projects image: no site packages of the host, nothing to install."""
    tree = ast.parse(BOOT.read_text(encoding="utf-8"))
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module and n.level == 0}
    assert mods - {"__future__"} <= set(sys.stdlib_module_names), sorted(mods - set(sys.stdlib_module_names))


def test_the_tenant_is_synthetic():
    text = json.dumps(TENANT)
    emails = re.findall(r"[\w.+-]+@[\w.-]+", text)
    assert emails and all(e.endswith(".example") for e in emails), emails
    assert TENANT["tenant"]["domain"].endswith(".example")
    for acct in TENANT["accounts"]:
        assert acct["domain"].endswith(".example")


def test_the_overdue_and_payment_correction_cases_are_seeded():
    invoices = [i for a in TENANT["accounts"] for i in a.get("invoices", [])]
    assert any(i.get("lago") and i["days_ago"] > i["terms_days"] for i in invoices)          # overdue invoice template
    assert any(i["payment"]["amount"] != sum(line["qty"] * line["rate"] for line in i["lines"])   # payment correction template
               for i in invoices if i.get("payment"))
    assert any(c.get("priority") == "urgent" for a in TENANT["accounts"] for c in a.get("conversations", []))   # escalation
    assert any(a.get("lead_only") for a in TENANT["accounts"])                               # lead to follow-up


@pytest.fixture()
def boot(tmp_path, monkeypatch):
    keys = tmp_path / "keys.env"
    keys.write_text("TENANT=Summit Roofing Co.\nLAGO_API_KEY=sekret-lago-value\nAGENTIC_OS_CONTROL_TOKEN=sekret-control\n"
                    "LISTMONK_API_USER=rails-suite\nLISTMONK_API_TOKEN=sekret-listmonk\n")
    keys.chmod(0o600)
    monkeypatch.setenv("SUITE_STATE", str(tmp_path))
    spec = importlib.util.spec_from_file_location("suite_bootstrap_under_test", BOOT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, tmp_path


def test_store_keeps_the_keys_file_private_and_prints_nothing(boot, capsys):
    mod, state = boot
    mod.store("TWENTY_API_KEY", "sekret-twenty")
    mod.store("LAGO_API_KEY", "sekret-lago-rotated")
    text = (state / "keys.env").read_text()
    assert text.count("LAGO_API_KEY=") == 1 and "LAGO_API_KEY=sekret-lago-rotated" in text and "TWENTY_API_KEY=sekret-twenty" in text
    assert stat.S_IMODE((state / "keys.env").stat().st_mode) == 0o600
    assert "sekret" not in capsys.readouterr().out


def test_the_manifest_names_keys_and_never_holds_a_value(boot, capsys, monkeypatch):
    """Schema aos.suite-manifest/v1 (what the desktop app imports): a secret field is {"ref": NAME} into secrets.path, never a value, so
    importing it leaves no app key in the manifest file."""
    mod, state = boot
    monkeypatch.setattr(mod, "active_cores", lambda: ["lago", "listmonk", "metabase"])
    monkeypatch.setattr(mod, "active_suites", lambda: [])
    for core in ("lago", "listmonk", "metabase"):
        monkeypatch.setitem(mod.CHECKS, core, lambda: "ready")
    assert mod.verify() == 0
    manifest = state / "connections.json"
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
    text = manifest.read_text()
    assert "sekret" not in text and "sekret" not in capsys.readouterr().out
    doc = json.loads(text)
    assert doc["schema"] == "aos.suite-manifest/v1" and doc["suite"] == "community" and doc["env_dir"] == str(state)
    assert doc["secrets"] == {"store": "file", "path": f"{state}/keys.env", "format": "dotenv", "mode": "0600"}
    by_id = {s["id"]: s for s in doc["services"]}
    lago = by_id["lago"]
    assert lago["kind"] == "core" and lago["url"].startswith("http://127.0.0.1:")
    assert lago["connection"] == {"provider": "lago", "fields": {"base_url": lago["url"], "api_key": {"ref": "LAGO_API_KEY"}}}
    assert by_id["listmonk"]["connection"]["fields"] == {"base_url": by_id["listmonk"]["url"], "api_user": "rails-suite",
                                                          "api_token": {"ref": "LISTMONK_API_TOKEN"}}
    assert "connection" not in by_id["metabase"]                       # no provider for it in the desktop app
    assert by_id["projects"]["kind"] == "console" and doc["tenant"]["synthetic"] is True
    for svc in doc["services"]:
        assert re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", svc["id"])


def test_a_core_without_its_key_yet_gets_no_connection(boot, monkeypatch):
    mod, _ = boot
    assert mod.connection("twenty", "http://127.0.0.1:3010") is None
    assert mod.connection("lago", "http://127.0.0.1:3020")["fields"]["api_key"] == {"ref": "LAGO_API_KEY"}


def test_the_manifest_schema_is_documented():
    doc = (APPS / "MANIFEST.md").read_text(encoding="utf-8")
    assert "aos.suite-manifest/v1" in doc and '{"ref":' in doc
    for kind in ("bearer", "frappe_token", "header", "token_pair", "password_login", "basic"):
        assert f"`{kind}`" in doc
