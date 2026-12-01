"""Every place in the application that asks a model, pinned: a new one has to be decided here (where can what it writes reach a person or another agent?).

The structural guarantee of agentic_os/knowledge/answer.py (a model only chooses lines; none of its words is shown) covers Sidekick. This test keeps the map honest:
the list below is every module of the application that reaches a model endpoint, with where its words can go. A module that is not on the list fails the test; a module that
is on it and no longer reaches a model fails it too. The design and the map are in docs/MODEL_OUTPUT_AND_APP_STATE.md.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

#: module -> what its model text can reach. "sidekick: chooser" = only identifiers are read from it; nothing the model writes is shown.
MODEL_CALLERS = {
    "agentic_os/sidekick_assistant.py": "sidekick: chooser (help entries by identifier); the client every other Sidekick path uses",
    "agentic_os/model_egress.py": "sidekick: wraps the client above, with the person's authorization and an audit that holds no content",
    "agentic_os/app/llm_admin.py": "settings test call: status and error class only, never a body",
    "agentic_os/app/transports.py": "hosted applications (apps/*) through agentic_os.app.llm: shown in each application's own screens, not in the desktop",
    "agentic_os/market/media.py": "market analysis library (vision): its own reports, not an application-state surface",
    "agentic_os/market/synthetic_research/elicitation.py": "synthetic research library: its own reports",
    "agentic_os/mission/models.py": "hosted mission planner (MISSION_PLANNER_BASE_URL): plan steps in a hosted mission; no runtime is bound in the desktop",
    "agentic_os/router.py": "CLI and fleet routing: printed to a developer's terminal",
}

#: files that name the call by a symbol and not by its path
SYMBOL_CALLERS = {
    "agentic_os/app/__init__.py": "re-exports the governed client for hosted applications",
    "agentic_os/app/llm.py": "the governed client for hosted applications (agentic_os.app.llm.governed_text)",
}


def _git_grep(pattern: str) -> set:
    rx = re.compile(pattern)
    return {str(p.relative_to(REPO)).replace("\\", "/") for p in (REPO / "agentic_os").rglob("*.py") if rx.search(p.read_text(encoding="utf-8", errors="replace"))}


def test_every_module_that_reaches_a_model_endpoint_is_on_the_map():
    found = _git_grep("chat/completions")
    assert found == set(MODEL_CALLERS), {"new, decide where its words go": sorted(found - set(MODEL_CALLERS)), "gone, remove from the map": sorted(set(MODEL_CALLERS) - found)}


def test_every_module_that_names_the_governed_client_is_on_the_map():
    found = _git_grep(r"GovernedLLM|governed_text") - {"agentic_os/market/synthetic_research/elicitation.py"}
    assert found == set(SYMBOL_CALLERS), sorted(found ^ set(SYMBOL_CALLERS))


def test_sidekicks_only_model_clients_are_the_two_that_read_identifiers():
    """Where Sidekick asks a model, what it keeps of the answer is identifiers: the module that composes the reply never receives text to show."""
    src = (REPO / "agentic_os/knowledge/answer.py").read_text(encoding="utf-8")
    assert "def select_lines" in src and "def read_identifiers" in src and "grounded_answer" not in src
    api = (REPO / "agentic_os/projects_api.py").read_text(encoding="utf-8")
    assert "select_lines(" in api and "grounded_answer" not in api and "MODEL_READING_LINE" not in api and "MODEL_HELP_LINE" not in api
    assistant = (REPO / "agentic_os/sidekick_assistant.py").read_text(encoding="utf-8")
    assert "read_identifiers(" in assistant and not re.search(r"text\s*=\s*raw|text=raw|\.text\s*=\s*raw", assistant)


def test_no_gateway_module_calls_a_model_and_the_bridge_never_reaches_sidekick():
    for p in (REPO / "agentic_os/agent_gateway").rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        assert not re.search(r"chat/completions|GovernedLLM|governed_text|OpenAICompat|sidekick_assistant|knowledge\.answer", text), p
    bridge = (REPO / "agentic_os/mcp_bridge/index.js").read_text(encoding="utf-8")
    assert "chat/completions" not in bridge and "/api/sidekick" not in bridge
