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
                    "LISTMONK_API_USER=rails-suite\nLISTMONK_API_TOKEN=sekret-listmonk\nMETABASE_ADMIN_EMAIL=admin@example.com\n"
                    "METABASE_ADMIN_PASSWORD=sekret-metabase\nOUTREACH_BASIC_AUTH=operator:sekret-basic\nTWENTY_API_KEY=\n")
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
    manifest = state / "connection-manifest.json"
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
    text = manifest.read_text()
    assert "sekret" not in text and "sekret" not in capsys.readouterr().out
    doc = json.loads(text)
    assert doc["schema"] == "aos.suite-manifest/v1" and doc["suite"] == "community"
    assert doc["env_dir"] == str(state)                                # the suite's own state folder, where model.env goes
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


def test_every_reference_in_the_manifest_resolves_to_a_non_empty_key(boot, capsys, monkeypatch):
    """A service whose key line is empty loses its references and is reported, so the manifest never points at an empty key."""
    mod, state = boot
    monkeypatch.setattr(mod, "active_cores", lambda: ["lago", "twenty"])
    monkeypatch.setattr(mod, "active_suites", lambda: [])
    for core in ("lago", "twenty"):
        monkeypatch.setitem(mod.CHECKS, core, lambda: "ready")
    assert mod.verify() == 1                                            # twenty's key is empty: not every service is ready
    doc = json.loads((state / "connection-manifest.json").read_text())
    keys = dict(line.split("=", 1) for line in (state / "keys.env").read_text().splitlines() if "=" in line)
    for svc in doc["services"]:
        for name in mod.refs_of([svc.get("auth"), svc.get("connection")]):
            assert keys.get(name), f"{svc['id']} refers to {name}, which is empty in keys.env"
    twenty = {s["id"]: s for s in doc["services"]}["twenty"]
    assert "connection" not in twenty and "key_ref" not in twenty["auth"] and twenty["missing_keys"] == ["TWENTY_API_KEY"]
    assert twenty["status"].startswith("keys missing in keys.env: TWENTY_API_KEY")
    assert "sekret" not in capsys.readouterr().out


def test_a_core_without_its_key_yet_gets_no_connection(boot, monkeypatch):
    mod, _ = boot
    assert mod.connection("twenty", "http://127.0.0.1:3010") is None
    assert mod.connection("lago", "http://127.0.0.1:3020")["fields"]["api_key"] == {"ref": "LAGO_API_KEY"}


def test_non_secret_identifiers_are_plain_fields_and_only_the_four_ref_fields_name_secrets(boot, monkeypatch):
    """Chatwoot account_id and Umami website_id are identifiers, not secrets: plain values, never refs. A secret is named only by
    `ref` (in connection.fields, as {"ref": NAME}) or by auth's key_ref / secret_ref / user_ref / ref."""
    mod, _ = boot
    monkeypatch.setattr(mod, "K", {"CHATWOOT_API_TOKEN": "sekret-cw", "CHATWOOT_ACCOUNT_ID": "1", "UMAMI_ADMIN_USER": "admin",
                                   "UMAMI_ADMIN_PASS": "sekret-um", "UMAMI_WEBSITE_ID": "0b4f6a52-0000-4000-8000-000000000001"})
    cw = mod.connection("chatwoot", "http://127.0.0.1:3003")["fields"]
    um = mod.connection("umami", "http://127.0.0.1:3006")["fields"]
    assert cw["account_id"] == "1" and cw["api_token"] == {"ref": "CHATWOOT_API_TOKEN"}
    assert um["website_id"] == "0b4f6a52-0000-4000-8000-000000000001" and um["username"] == "admin"
    assert um["password"] == {"ref": "UMAMI_ADMIN_PASS"}
    assert mod.REF_FIELDS == ("ref", "key_ref", "secret_ref", "user_ref")
    for _provider, spec in mod.CONNECTIONS.values():
        for field, v in spec.items():
            assert not isinstance(v, dict) or set(v) == {"ref"}, field
    for core in mod.CORES:
        auth = mod.CORES[core][5]
        assert not [k for k in auth if k.endswith("ref") and k not in mod.REF_FIELDS], core
    doc = (APPS / "MANIFEST.md").read_text(encoding="utf-8")
    assert "Import suite connections" in doc and "keys.env" in doc and "ignored" not in doc
    for check in ("`.rails-suite-state`", "symbolic link", "group or others", "home folder", "Store build", "O_NOFOLLOW",
                  "**Chooser import**", "**Path import**", "`secrets.path`", "A parent folder may be one"):
        assert check in doc, check


def test_the_manifest_schema_is_documented():
    doc = (APPS / "MANIFEST.md").read_text(encoding="utf-8")
    assert "aos.suite-manifest/v1" in doc and '{"ref":' in doc
    for kind in ("bearer", "frappe_token", "header", "token_pair", "password_login", "basic"):
        assert f"`{kind}`" in doc



# ---- suite.sh itself, against a stand-in for docker (nothing is started; the stand-in records the calls) -------------------
FAKE_DOCKER = """#!/bin/sh
log="$FAKE_DOCKER_LOG"
for n in AGENTIC_OS_CONTROL_TOKEN LAGO_API_KEY TWENTY_PORT; do
  eval "v=\\${$n+set}"; [ -z "$v" ] || echo "ENV-LEAK $n" >> "$log"
done
echo "docker $*" >> "$log"
case "$*" in *"suite_bootstrap.py verify"*)      # the bootstrap's last step writes the manifest into the state folder (mounted at /state)
  for a in "$@"; do case "$a" in *:/state) (umask 077; echo '{"schema": "aos.suite-manifest/v1"}' > "${a%:/state}/connection-manifest.json");; esac; done;;
esac
case "$*" in *"suite_bootstrap.py verify"*) [ -z "${FAKE_VERIFY_FAIL:-}" ] || exit 1;; *"down --volumes"*) [ -z "${FAKE_DOWN_FAIL:-}" ] || exit 1;; esac
case "$*" in
  *"config --images"*) [ -z "${FAKE_IMAGES:-}" ] || printf '%s\\n' $FAKE_IMAGES; exit 0;;
  "image inspect"*) exit 1;;
  pull*) if [ -n "${FAKE_PULL_FAIL:-}" ]; then echo "Error response from daemon: denied" >&2; exit 1; fi; exit 0;;
esac
exit 0
"""


@pytest.fixture
def suite_run(tmp_path):
    if sys.platform.startswith("win"):
        pytest.skip("bash script")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "docker.log"

    def run(*args, state=None, **env):
        e = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin", "HOME": str(home), "FAKE_DOCKER_LOG": str(log),
             "SUITE_STATE_DIR": str(state or tmp_path / "state"), **env}
        return subprocess.run(["bash", str(SUITE_SH), "--project", "t1", *args], env=e, capture_output=True, text=True, timeout=120)

    def keys(state=None):
        f = Path(state or tmp_path / "state") / "keys.env"
        return dict(line.split("=", 1) for line in f.read_text().splitlines() if "=" in line and not line.startswith("#"))

    run.keys, run.log, run.home, run.tmp = keys, log, home, tmp_path
    return run


def test_a_value_exported_in_the_shell_never_replaces_the_keys_file(suite_run):
    shell_token = "shell-token-" + "ab" * 16
    r = suite_run("up", "security-compliance", AGENTIC_OS_CONTROL_TOKEN=shell_token, LAGO_API_KEY="shell-lago", TWENTY_PORT="3110")
    assert r.returncode == 0, r.stderr
    k = suite_run.keys()
    assert re.fullmatch(r"[0-9a-f]{64}", k["AGENTIC_OS_CONTROL_TOKEN"]) and k["LAGO_API_KEY"] == ""      # generated, not taken
    assert k["TWENTY_PORT"] == "3110" and k["TWENTY_SERVER_URL"] == "http://localhost:3110"           # a first-run setting is taken
    assert "ENV-LEAK" not in suite_run.log.read_text()                                                 # docker never saw them
    assert "ignored from your shell: AGENTIC_OS_CONTROL_TOKEN LAGO_API_KEY" in r.stdout
    state = (suite_run.tmp / "state").resolve()
    assert f"Connection manifest: {state}/connection-manifest.json" in r.stdout          # an absolute path, and the next step
    assert "Next: import it in the desktop: Apps › Import suite connections" in r.stdout
    for f in (state / "keys.env", state / "connection-manifest.json"):                 # what the importer requires of keys.env
        st = f.lstat()
        assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_uid == os.getuid()
    assert shell_token not in r.stdout + r.stderr and "shell-lago" not in r.stdout + r.stderr
    r2 = suite_run("up", AGENTIC_OS_CONTROL_TOKEN="another-" + shell_token, TWENTY_PORT="3999")
    assert r2.returncode == 0, r2.stderr
    k2 = suite_run.keys()
    assert k2["AGENTIC_OS_CONTROL_TOKEN"] == k["AGENTIC_OS_CONTROL_TOKEN"] and k2["TWENTY_PORT"] == "3110"   # kept; later shell values ignored
    assert "TWENTY_PORT" in r2.stdout.split("ignored from your shell:", 1)[1].splitlines()[0]


def test_an_image_that_cannot_be_pulled_is_built_from_the_checkout(suite_run):
    r = suite_run("up", "finance", FAKE_IMAGES="ghcr.io/redevops-io/rails-suite-finance:0.8.6", FAKE_PULL_FAIL="1")
    assert r.returncode == 0, r.stderr
    assert "could not be pulled" in r.stdout and "Building the suite images from this checkout" in r.stdout
    k = suite_run.keys()
    assert k["SUITE_REGISTRY"] == "local/t1" and k["SUITE_VERSION"] == "dev"
    assert any("compose.build.yml" in line and line.rstrip().endswith(" build") for line in suite_run.log.read_text().splitlines())


def test_a_pullable_image_is_not_built(suite_run):
    r = suite_run("up", "finance", FAKE_IMAGES="ghcr.io/redevops-io/rails-suite-finance:0.8.6")
    assert r.returncode == 0, r.stderr
    assert suite_run.keys()["SUITE_REGISTRY"] == "ghcr.io/redevops-io" and "compose.build.yml" not in suite_run.log.read_text()


def test_reset_deletes_only_a_folder_suite_sh_made(suite_run):
    assert suite_run("up", "security-compliance").returncode == 0
    state = suite_run.tmp / "state"
    assert (state / ".rails-suite-state").is_file() and stat.S_IMODE(state.stat().st_mode) == 0o700
    assert suite_run("reset").returncode != 0 and state.is_dir()                # --yes is required
    r = suite_run("reset", "--yes")
    assert r.returncode == 0, r.stderr
    assert not state.exists()


@pytest.mark.parametrize("case", ["unmarked", "extra-file", "home", "symlink"])
def test_reset_refuses_any_other_folder_and_removes_nothing(suite_run, case):
    target = suite_run.tmp / "someone-elses"
    target.mkdir()
    (target / "photos.txt").write_text("keep me")
    if case == "extra-file":
        (target / ".rails-suite-state").write_text("x")
        (target / "keys.env").write_text("TENANT=x\n")
    elif case == "home":
        target = suite_run.home
        (target / ".rails-suite-state").write_text("x")
        (target / "keys.env").write_text("TENANT=x\n")
    elif case == "symlink":
        (suite_run.tmp / "link").symlink_to(target)
        target = suite_run.tmp / "link"
    before = sorted(p.name for p in Path(target).iterdir())
    r = suite_run("reset", "--yes", state=target)
    assert r.returncode != 0 and "nothing removed" in r.stderr
    assert sorted(p.name for p in Path(target).iterdir()) == before
    assert " rm " not in suite_run.log.read_text() if suite_run.log.exists() else True   # not even a container was removed


def test_up_refuses_a_state_folder_with_foreign_files(suite_run):
    target = suite_run.tmp / "docs"
    target.mkdir()
    (target / "notes.txt").write_text("keep me")
    r = suite_run("up", "security-compliance", state=target)
    assert r.returncode != 0 and "did not write" in r.stderr and sorted(p.name for p in target.iterdir()) == ["notes.txt"]


def test_make_reset_needs_an_explicit_confirmation():
    make = (APPS / "Makefile").read_text(encoding="utf-8")
    assert '[ "$(CONFIRM)" = yes ]' in make and make.index("CONFIRM") < make.index("./suite.sh reset --yes")


def test_no_password_is_made_from_a_command_that_may_fail_silently():
    """`store X "Aa1!$(openssl ...)"` stores `Aa1!` when openssl is missing; values come from rand_hex/hex32, which check the length."""
    text = SUITE_SH.read_text(encoding="utf-8")
    assert not re.search(r'store \w+ "[^"]*\$\(openssl', text)
    assert "rand_hex()" in text and '[ "${#v}" -eq $(( $1 * 2 )) ] || die' in text
    assert "rm -rf" not in text
    bundle = (APPS / "bundle-passwords.sh").read_text(encoding="utf-8")
    assert '[ "${#v}" -eq 64 ] ||' in bundle and "val=$(hex32) || exit 1" in bundle


def test_up_prints_the_manifest_path_even_when_a_service_is_not_ready(suite_run):
    """revenue/content end with Postiz `no_key`: verify exits 1, but the person still gets the path and the next step."""
    r = suite_run("up", "security-compliance", FAKE_VERIFY_FAIL="1")
    assert r.returncode != 0 and "not every service is ready" in r.stderr
    state = (suite_run.tmp / "state").resolve()
    assert f"Connection manifest: {state}/connection-manifest.json" in r.stdout and "Apps › Import suite connections" in r.stdout


def test_reset_still_cleans_up_when_compose_cannot_read_the_keys_file(suite_run):
    assert suite_run("up", "security-compliance").returncode == 0
    r = suite_run("reset", "--yes", FAKE_DOWN_FAIL="1")
    assert r.returncode == 0, r.stderr
    assert "removing this project's resources by label" in r.stdout and not (suite_run.tmp / "state").exists()


def test_reset_refuses_a_file_whose_name_starts_with_two_dots(suite_run):
    assert suite_run("up", "security-compliance").returncode == 0
    state = suite_run.tmp / "state"
    (state / "..notes").write_text("keep me")
    r = suite_run("reset", "--yes")
    assert r.returncode != 0 and "nothing removed" in r.stderr and (state / "..notes").read_text() == "keep me"
    assert (state / "keys.env").exists()


@pytest.mark.parametrize("name", [".model.env.4f2a9c.tmp", "model.env.4f2a9c1d.tmp"])
def test_reset_removes_the_desktop_apps_model_env_temp_file_old_and_new_name(suite_run, name):
    """The desktop app writes model.env through a temp file: `.model.env.<x>.tmp` before, `model.env.<hex>.tmp` now.
    A leftover one is known to reset, and removed by name, so the folder is empty for rmdir."""
    assert suite_run("up", "security-compliance").returncode == 0
    state = suite_run.tmp / "state"
    (state / name).write_text("MODEL=x\n")
    r = suite_run("reset", "--yes")
    assert r.returncode == 0, r.stderr
    assert not state.exists()


@pytest.mark.parametrize("name", [".notes.tmp", ".model.env", ".keys.env.tmp.1"])
def test_reset_refuses_any_other_dot_file_and_removes_nothing(suite_run, name):
    """reset removes dot files only by name (the marker, .model.env.*.tmp); any other one would be left behind after the
    volumes are gone, so it is refused before anything is removed."""
    assert suite_run("up", "security-compliance").returncode == 0
    state = suite_run.tmp / "state"
    (state / name).write_text("keep me")
    r = suite_run("reset", "--yes")
    assert r.returncode != 0 and "nothing removed" in r.stderr and (state / name).read_text() == "keep me"
    assert (state / "keys.env").exists() and "down --volumes" not in suite_run.log.read_text()


def test_fresh_supplier_preserves_customer_group(boot, monkeypatch):
    mod, _ = boot
    created = {}

    class Site:
        def get(self, path, params):
            for kind in ("Customer", "Supplier", "Item"):
                if path.endswith(kind + "%20Group"):
                    return {"data": [{"name": kind + " group"}]}
            return {"data": []}

        def post(self, path, json_body):
            kind = json_body["doctype"]
            created[kind] = json_body
            return {"data": {"name": kind + "-001"}}

    monkeypatch.setattr(mod, "erp_api", Site)
    monkeypatch.setattr(mod, "tenant_name", lambda: "Company")
    monkeypatch.setattr(mod, "DATASET", {"items": [], "accounts": [
        {"key": "a", "name": "Customer A", "contact": {"email": "a@example.org"}}]})
    out = {}
    mod.seed_erpnext(out)
    assert created["Customer"]["customer_group"] == "Customer group"
    assert created["Supplier"]["supplier_group"] == "Supplier group"
    assert out["erpnext"]["replacement_supplier"] == "Supplier-001"


def test_the_seed_adds_the_previous_fiscal_year_when_back_dated_entries_fall_in_it(boot, monkeypatch):
    """On 1 January the wizard's fiscal year is the new one, but the seed posts invoices 45 and 20 days back and a payment 5 days back:
    ERPNext answered FiscalYearError (HTTP 417) and the whole bootstrap failed until mid-February."""
    import datetime as dt
    mod, _ = boot
    fiscal = [("2027-01-01", "2027-12-31")]                          # what the setup wizard made
    order = []

    class Site:
        def get(self, path, params):
            if path.endswith("Fiscal%20Year"):
                flt = json.loads(params["filters"])
                day = flt[0][2]
                assert flt[1][2] == day and flt[2] == ["disabled", "=", 0]
                return {"data": [{"name": s[:4]} for s, e in fiscal if s <= day <= e]}
            for kind in ("Customer", "Supplier", "Item"):
                if path.endswith(kind + "%20Group"):
                    return {"data": [{"name": kind + " group"}]}
            return {"data": []}

        def post(self, path, json_body):
            if path.endswith("get_payment_entry"):
                return {"message": {"references": [{}]}}
            if path.endswith("frappe.client.submit"):
                return {"message": {"name": json_body["doc"].get("name", "PE-001")}}
            kind = json_body["doctype"]
            order.append((kind, json_body.get("posting_date") or json_body.get("year")))
            if kind == "Fiscal Year":
                fiscal.append((json_body["year_start_date"], json_body["year_end_date"]))
            return {"data": {"name": kind + "-001"}}

    monkeypatch.setattr(mod, "erp_api", Site)
    monkeypatch.setattr(mod, "tenant_name", lambda: "Company")
    monkeypatch.setattr(mod, "today", lambda: dt.date(2027, 1, 1))
    monkeypatch.setattr(mod, "DATASET", {"items": [], "accounts": [
        {"key": "a", "name": "Customer A", "contact": {"email": "a@example.org"},
         "invoices": [{"ref": "INV-1", "days_ago": 45, "terms_days": 30, "lines": [],
                       "payment": {"reference": "PAY-1", "days_ago": 5, "amount": 1, "remarks": "r"}}]}]})
    mod.seed_erpnext({})
    years = [y for k, y in order if k == "Fiscal Year"]
    assert years == ["2026"]                                           # added once; 2027 already existed
    assert order.index(("Fiscal Year", "2026")) < order.index(("Sales Invoice", "2026-11-17"))
    assert ("Payment Entry", "2026-12-27") in order

    order.clear()
    mod.seed_erpnext({})                                               # a second run adds nothing
    assert [y for k, y in order if k == "Fiscal Year"] == []
