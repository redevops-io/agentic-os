"""The native approval rehearsal's check 15 read the request's own summary text ("Install the application ... approved app", "... rejected app") for the words
approved and rejected, so it passed for a request that was still pending. It reads the state fields now; every wrong state is a negative control here."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ACC = Path(__file__).resolve().parent.parent / "packaging" / "acceptance"
spec = importlib.util.spec_from_file_location("native_approval_agent", ACC / "native_approval_agent.py")
na = importlib.util.module_from_spec(spec)
spec.loader.exec_module(na)

A_DONE = {"output": {"action": "apps.request_install", "decided_by": "local-owner", "executed": True, "read_back": "installed; digest x", "record": "native-test-approved@1",
                     "state": "executed_verified", "summary": "Install the application Native test: approved app version 1", "verified": True}}
B_DONE = {"output": {"action": "apps.request_install", "decided_by": "local-owner", "executed": False, "record": "", "state": "rejected",
                     "summary": "Install the application Native test: rejected app version 1", "verified": False}}


def pending(done):
    out = dict(done["output"], state="pending", executed=False, decided_by="", record="", verified=False)
    return {"output": out}


def test_the_expected_end_state_has_no_problem():
    assert na.decision_outcomes(A_DONE, B_DONE) == []


def test_the_old_text_search_could_not_fail_and_the_field_check_can():
    both_pending = (json.dumps(pending(A_DONE)).lower(), json.dumps(pending(B_DONE)).lower())
    old = ('"executed": true' in both_pending[0] or "approved" in both_pending[0]) and ("reject" in both_pending[1] or "denied" in both_pending[1])
    assert old is True                                           # the old check passed with nothing decided
    assert na.decision_outcomes(pending(A_DONE), pending(B_DONE))


@pytest.mark.parametrize("status_a,status_b,why", [
    (pending(A_DONE), B_DONE, "A: state"),
    (A_DONE, pending(B_DONE), "B: state"),
    (A_DONE, {"output": dict(B_DONE["output"], state="executed_verified", executed=True)}, "B: state"),
    (A_DONE, {"output": dict(B_DONE["output"], record="native-test-rejected@1")}, "installed record"),
    ({"output": dict(A_DONE["output"], decided_by="")}, B_DONE, "no decider"),
    ({"output": dict(A_DONE["output"], verified=False)}, B_DONE, "verified"),
    ({}, B_DONE, "no output"),
    (None, None, "no output"),
    ({"raw": "bridge crashed"}, B_DONE, "no output"),
])
def test_every_wrong_end_state_is_a_problem(status_a, status_b, why):
    assert any(why in p for p in na.decision_outcomes(status_a, status_b)), na.decision_outcomes(status_a, status_b)


def test_the_rehearsal_reads_check_15_from_the_fields_and_check_18_from_the_gateways_refusal():
    src = (ACC / "rehearse_native_approval.py").read_text(encoding="utf-8")
    assert "NA.decision_outcomes(" in src and '"approved" in sa' not in src
    assert "refused in (401, 403)" in src and "tested.json" in src


def test_the_agent_is_started_exactly_as_the_apps_connect_answer_says(tmp_path):
    """Since 0.8.6 every desktop build hands an agent its bundled helper rails-mcp, the token in RAILS_TOKEN (RAILS_TOKEN_FILE set and
    empty). The rehearsal read RAILS_AGENTS_DIR from the answer (the Node bridge of earlier builds) and stopped with a KeyError."""
    helper = {"command": "/Applications/X.app/Contents/MacOS/rails-mcp", "args": [], "env": {"RAILS_TOKEN": "tok", "RAILS_TOKEN_FILE": ""}}
    cmd, env = na.server_command(helper, home=str(tmp_path))
    assert cmd == [helper["command"]] and env["RAILS_TOKEN"] == "tok" and env["RAILS_TOKEN_FILE"] == "" and env["HOME"] == str(tmp_path)
    assert set(env) == {"PATH", "HOME", "RAILS_TOKEN", "RAILS_TOKEN_FILE"}           # nothing of this process's environment
    assert na.server_token(helper) == "tok"
    tf = tmp_path / "token"
    tf.write_text("from-file\n")
    old = na.bridge_server(str(tmp_path / "agents"), str(tf))
    assert na.server_command(old)[0] == ["node", na.bridge_path(str(tmp_path / "agents"))] and na.server_token(old) == "from-file"
    with pytest.raises(SystemExit):
        na.server_token({"command": "x", "env": {"RAILS_TOKEN": "", "RAILS_TOKEN_FILE": ""}})
    src = (ACC / "rehearse_native_approval.py").read_text(encoding="utf-8")
    assert '"--server", SERVER' in src and "RAILS_AGENTS_DIR" not in src and "0o600" in src
