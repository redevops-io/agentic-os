"""WX-1: the launcher's "Check this device" llm line tells the truth about the model chosen in the app.

Before: with a keyed model chosen in Settings › Models (its key in the app's credential store, Test answering), the report still said
"No LLM configured. Recommended free option: Groq ..." because it read only environment variables, PAIR and a local port. Now the line names
the model chosen in the app and where its key is, says when that key cannot be read (a locked keychain), and recommends a free option only
when nothing is configured anywhere (now in words that name no vendor: B8-01 F9). No key, and no part of the credential store's key, is ever printed.
"""
from __future__ import annotations

import base64
import io
import json
import os

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os.mission import bootstrap as boot
from agentic_os.mission import container_runtime as cr
from agentic_os.mission import device_posture as dp
from agentic_os.model_egress import ModelEgress, credential_name

MODEL_KEY = "gsk_TESTONLY_not_a_real_key_0001"
STORE_KEY = bytes(range(1, 33))
GROQ = "https://api.groq.com/openai/v1"
ENGINE = cr.RuntimeCheck(cr.NOT_REACHABLE, "docker", cr.SNAP_INTERFACE, "/var/run/docker.sock", "No container engine answered.", "")


def _enc(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode().rstrip("=")


@pytest.fixture
def quiet_device(monkeypatch, tmp_path):
    """Everything but the llm line decided here, and no state of the person running the tests read."""
    monkeypatch.setattr(cr, "check", lambda: ENGINE)
    monkeypatch.setattr(dp, "_probe_platform", lambda: "darwin-arm64")
    monkeypatch.setattr(dp, "containment_unsupported_reason", lambda: "no RLIMIT_AS")
    monkeypatch.setattr(dp, "_probe_tailscale", lambda: False)
    monkeypatch.setattr(dp, "_probe_gpu", lambda: "")
    for k in [k for k in os.environ if k.endswith("_API_KEY") or k.startswith(("RDO_LLM_", "OPENAI", "GROQ", "MODEL_", "RDO_LOCAL"))]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RDO_DISABLE_PAIR", "1")
    monkeypatch.setenv("AGENTIC_OS_USER_CONTEXT_DIR", str(tmp_path / "context"))
    return tmp_path


@pytest.fixture
def creds(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "credentials"))
    assert c.open(STORE_KEY, "macos-keychain")
    return c


def _chosen(directory, creds, **kw) -> ModelEgress:
    eg = ModelEgress(directory, credentials=creds)
    eg.authorize(GROQ, categories=["question", "knowledge"], model="llama-3.3-70b-versatile", allow_external=True, key=MODEL_KEY, **kw)
    return eg


def _llm_lines(out: str):
    lines = out.splitlines()
    at = next(i for i, ln in enumerate(lines) if ln.startswith("  llm    : "))
    return lines[at:]


def _no_secret(out: str):
    assert MODEL_KEY not in out and _enc(STORE_KEY) not in out and "gsk_" not in out


def test_a_model_chosen_in_the_app_is_named_with_its_key_in_the_os_credential_store(quiet_device, creds, capsys):
    eg = _chosen(quiet_device / "context", creds)
    assert boot.device_report(egress=eg) == 0
    out = capsys.readouterr().out
    llm = _llm_lines(out)
    # B8-01: "selected" is the person's choice; nothing probes whether the model answers, so the head no longer claims it does
    assert llm[0] == "  llm    : Groq (llama-3.3-70b-versatile at https://api.groq.com/openai), selected in Settings › Models."
    assert llm[1] == ("           key: saved, encrypted, with this app's other keys; it can be read now. The key that unlocks them is in your "
                      "macOS Keychain, in an item that belongs to this app.")
    assert "No LLM configured" not in out and "console.groq.com/keys" not in out and "get a free key" not in out
    _no_secret(out)


def test_nothing_configured_anywhere_says_where_to_add_a_model_naming_no_vendor(quiet_device, creds, capsys):
    """B8-01 F9: with nothing chosen and nothing found, the check says what the Model view says, and names no provider: the app needs none in
    particular (any provider's key, or a model server that speaks the OpenAI API)."""
    assert boot.device_report(egress=ModelEgress(quiet_device / "context", credentials=creds)) == 0
    out = capsys.readouterr().out
    assert f"  llm    : {boot.NO_MODEL_WORDS}\n           {boot.NO_MODEL_NEXT}\n" in out
    assert "No model is chosen yet" in out and "Settings › Models" in out
    from agentic_os.mission.default_llm import REGISTRY
    for vendor in [p.name for p in REGISTRY] + ["groq.com", "get a free key", "Recommended free option"]:
        assert vendor not in out, vendor


@pytest.mark.parametrize("var", ["GROQ_API_KEY", "OPENAI_API_KEY"])
def test_nothing_chosen_in_the_app_keeps_what_the_environment_provides(var, quiet_device, creds, capsys, monkeypatch):
    """The check still reads the environment (resolve_llm's own behaviour, unchanged: the variable is found, so no free option is
    recommended), but a key variable alone chooses no model: the check says so, as the Model view, Settings and Sidekick do, and names the
    variable, never "using your <vendor> credentials" (B8-01 N-L9)."""
    from agentic_os.mission.default_llm import REGISTRY, resolve_llm
    monkeypatch.setenv(var, "x")
    assert resolve_llm().source == "user_creds" and resolve_llm().api_key_env == var
    assert boot.device_report(egress=ModelEgress(quiet_device / "context", credentials=creds)) == 0
    out = capsys.readouterr().out
    assert (f"  llm    : No model is chosen in Settings › Models, so none is selected for Sidekick. {var} is set in this environment; that "
            f"alone does not choose a model.\n           {boot.NO_MODEL_NEXT}\n") in out
    assert "No LLM configured" not in out and "using your" not in out and "credentials" not in out.split("  llm    : ", 1)[1]
    for vendor in [p.name for p in REGISTRY] + ["OpenAI credentials", "groq.com", "get a free key"]:   # "the OpenAI API" names the protocol
        assert vendor not in out, vendor


def test_a_locked_keychain_is_said_instead_of_no_llm_configured(quiet_device, creds, capsys):
    _chosen(quiet_device / "context", creds)
    closed = dc.DesktopCredentials(str(quiet_device / "credentials"))  # the launcher could not read the store's key: it stays closed
    closed.expect_launcher()
    eg = ModelEgress(quiet_device / "context", credentials=closed)
    problem = "The computer's keychain did not answer in time (it may be waiting for you to unlock it)."
    assert boot.device_report(egress=eg, keychain_problem=problem, key_offered=True) == 0
    out = capsys.readouterr().out
    llm = _llm_lines(out)
    # B8-01: the head no longer says the model answers while its key cannot be read
    assert llm[0] == ("  llm    : Groq (llama-3.3-70b-versatile at https://api.groq.com/openai), selected in Settings › Models, but it cannot "
                      "answer now: its key cannot be read (the app's credential store is not open).")
    assert llm[1].startswith("           key: saved, encrypted, with this app's other keys, but it cannot be read now: " + problem)
    assert "No LLM configured" not in out and "get a free key" not in out
    _no_secret(out)


def test_a_key_that_no_longer_decrypts_is_said(quiet_device, creds, capsys):
    eg = _chosen(quiet_device / "context", creds)
    creds.delete(credential_name(eg.list()[0].id))                   # the record still says a key is kept; the store has none
    assert boot.device_report(egress=eg) == 0
    out = capsys.readouterr().out
    assert _llm_lines(out)[1] == ("           key: saved, encrypted, with this app's other keys, but it is missing: the open store does not hold it. "
                                  "Enter the key again in Settings › Models.")


def test_from_a_terminal_the_key_is_not_claimed_read(quiet_device, creds, capsys):
    _chosen(quiet_device / "context", creds)
    eg = ModelEgress(quiet_device / "context", credentials=dc.DesktopCredentials(str(quiet_device / "credentials")))
    assert boot.device_report(egress=eg) == 0
    out = capsys.readouterr().out
    assert "not read by this check: it was not given the key that unlocks them" in out and "can be read now" not in out


def test_a_damaged_model_list_is_said(quiet_device, creds, capsys):
    (quiet_device / "context").mkdir(parents=True)
    (quiet_device / "context" / "model-egress.json").write_text("{not json", encoding="utf-8")
    assert boot.device_report(egress=ModelEgress(quiet_device / "context", credentials=creds)) == 0
    out = capsys.readouterr().out
    assert "  llm    : the models chosen in Settings › Models cannot be read (their settings file is damaged)" in out
    assert "No LLM configured" not in out


def test_a_local_model_without_a_key_says_so(quiet_device, creds, capsys):
    eg = ModelEgress(quiet_device / "context", credentials=creds)
    eg.authorize("http://127.0.0.1:11434", categories=["question"], model="llama3.2:latest")
    assert boot.device_report(egress=eg) == 0
    llm = _llm_lines(capsys.readouterr().out)
    assert llm[0] == "  llm    : llama3.2:latest at http://127.0.0.1:11434, selected in Settings › Models."
    assert llm[1] == "           key: none is kept or named for it."


def test_the_launchers_stdin_line_opens_the_store_and_the_report_reads_the_key(quiet_device, creds, capsys, monkeypatch):
    _chosen(quiet_device / "context", creds)
    fresh = dc.DesktopCredentials(str(quiet_device / "credentials"))
    monkeypatch.setattr(dc, "CREDENTIALS", fresh)                    # the sidecar process's one store, opened by the line
    line = json.dumps({"credentials_key": _enc(STORE_KEY), "credentials_store": "windows-credential-manager"}).encode() + b"\n"
    assert boot._main([boot.KEY_REQUEST_FLAG], io.BytesIO(line)) == 0
    out = capsys.readouterr().out
    assert fresh.available and "it can be read now. The key that unlocks them is in Windows Credential Manager" in out
    _no_secret(out)


def test_the_launchers_keychain_problem_line_reaches_the_report(quiet_device, creds, capsys, monkeypatch):
    _chosen(quiet_device / "context", creds)
    fresh = dc.DesktopCredentials(str(quiet_device / "credentials"))
    monkeypatch.setattr(dc, "CREDENTIALS", fresh)
    line = json.dumps({"keychain_problem": "The keyring is locked.\nUnlock it."}).encode() + b"\n"
    assert boot._main([boot.KEY_REQUEST_FLAG], io.BytesIO(line)) == 0
    out = capsys.readouterr().out
    assert not fresh.available and "but it cannot be read now: The keyring is locked. Unlock it." in out


def test_a_bad_stdin_line_opens_nothing_and_prints_nothing_of_it(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "c"))
    for raw in (b"", b"not json", b"[1]", json.dumps({"credentials_key": "short"}).encode(), b"\xff\xfe"):
        assert boot.open_launcher_key(raw, credentials=c) == ""
    assert not c.available and c.launcher
