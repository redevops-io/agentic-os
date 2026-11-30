"""The edition boundary for relationship memory (docs/EDITION_BOUNDARY.md; graph contract, "Edition boundary").

Community: a local graph of ONE person, governance (provenance, retention, deletion, review of imports) and basic source authorization (scope-only). Enterprise:
per-node and per-edge authorization, permission-aware traversal, shared and cross-user graphs, organisation sharing, cross-host revocation. These checks pin
the seams from names: they cannot read what an enterprise adapter does.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from tests._relmem_helpers import needs_graph

ROOT = Path(__file__).resolve().parent.parent
FILES = sorted((ROOT / "agentic_os" / "user_context" / "relationships").glob("*.py")) + [ROOT / "agentic_os" / "knowledge" / "session_graphs.py", ROOT / "agentic_os" / "projects" / "memory_api.py"]
#: names that would turn a scope-only graph into a per-principal one (the port's own list, minus the audit label ``actor`` and the agent's ``grants`` that the
#: person gives, which decide nothing about a node or an edge)
FORBIDDEN = {"principal", "user_id", "caller", "subject_id", "roles", "role", "permissions", "identity", "claims", "credential", "credentials", "token",
             "session_token", "acl", "viewer", "requester", "audience", "shared_with", "visible_to", "owner_id", "tenant_id"}


def names(tree):
    for n in ast.walk(tree):
        if isinstance(n, ast.arg):
            yield n.arg, n.lineno
        elif isinstance(n, ast.keyword) and n.arg:
            yield n.arg, n.value.lineno
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and re.fullmatch(r"[a-z_]+", n.value):
            yield n.value, n.lineno                                 # a dictionary key or a field name in a config document


def test_no_function_argument_keyword_or_field_of_relationship_memory_is_per_principal():
    hits = [(p.name, ln, n) for p in FILES for n, ln in names(ast.parse(p.read_text(encoding="utf-8"))) if n in FORBIDDEN]
    assert hits == [], hits


@needs_graph
def test_the_port_the_memory_uses_takes_a_scope_and_nothing_about_who_is_asking():
    from agentic_os.user_context.relationships import provider
    g = provider.load()
    import inspect
    from runtime_contracts.graph import PORT_FORBIDDEN_PARAMETERS, PORT_METHODS
    for m in PORT_METHODS:
        params = set(inspect.signature(getattr(g.Extended, m)).parameters)
        assert not params & PORT_FORBIDDEN_PARAMETERS, (m, params & PORT_FORBIDDEN_PARAMETERS)
    for extra in ("list_edges", "delete_edges", "set_retention", "touch_nodes", "purge_orphans", "scan_for_remnants"):     # what this package adds takes a scope too
        assert next(iter(inspect.signature(getattr(g.Extended, extra)).parameters)) == "self"
        assert list(inspect.signature(getattr(g.Extended, extra)).parameters)[1] == "scope"
        assert not set(inspect.signature(getattr(g.Extended, extra)).parameters) & PORT_FORBIDDEN_PARAMETERS


def test_the_settings_document_has_no_owner_audience_or_sharing_field():
    from agentic_os.user_context.relationships.service import _default_config
    cfg = _default_config()
    assert set(cfg) == {"schema", "version", "revision", "categories", "restricted_providers"}
    assert set(next(iter(cfg["categories"].values()))) == {"enabled", "retention_days", "enabled_at", "learning", "restricted_sources"}


@needs_graph
def test_only_scopes_of_kind_user_memory_and_session_document_exist_and_neither_has_a_shared_form():
    from agentic_os.user_context.relationships import provider
    kinds = {k.value for k in provider.load().ScopeKind}
    assert kinds == {"user_memory", "session_document"}


def test_the_boundary_document_and_catalogue_place_relationship_memory_and_keep_graph_authorization_enterprise():
    doc = (ROOT / "docs" / "EDITION_BOUNDARY.md").read_text()
    cat = json.loads((ROOT / "docs" / "edition_boundary.json").read_text())
    assert "Relationship memory:" in doc and "Scope-only" in doc and "user_context/relationships" in doc
    assert any(c["test"] == "tests/test_relationship_memory_edition.py" for c in cat["community"])
    assert any("graph" in c["capability"] and "authorization" in c["capability"] for c in cat["enterprise_only"])
