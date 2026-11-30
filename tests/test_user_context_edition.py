"""The edition boundary for user context, local retrieval and model egress (docs/EDITION_BOUNDARY.md, decision B4 and the Community rows).

Community: one person, local files, session-scoped source leases, governance and approvals. Enterprise: sharing with access control, permission-aware
retrieval, granular authorization, formal assurance. These checks pin the seams; they cannot read what an enterprise adapter does.
"""
from __future__ import annotations

import ast
import dataclasses
import re
from pathlib import Path

from agentic_os.user_context.model import Entry

ROOT = Path(__file__).resolve().parent.parent
DOC = (ROOT / "docs" / "EDITION_BOUNDARY.md").read_text()
NEW_COMMUNITY = ("agentic_os/user_context", "agentic_os/knowledge", "agentic_os/model_egress.py", "agentic_os/sidekick/followup.py", "agentic_os/projects/context_api.py",
                 "agentic_os/user_context/relationships", "agentic_os/knowledge/session_graphs.py", "agentic_os/projects/memory_api.py")


def python_files(rel: str):
    p = ROOT / rel
    return sorted(p.rglob("*.py")) if p.is_dir() else [p]


def test_this_edition_imports_nothing_from_the_retrieval_library_except_its_store():
    """The only thing agentic_os takes from redevops_rag is the optional store class, lazily, in sources_rag.default_rag. Retrieval that decides per principal or
    per document is Enterprise (docs/EDITION_BOUNDARY.md, B4): nothing else may be imported from that library, at module level or lazily."""
    seen = []
    for p in sorted((ROOT / "agentic_os").rglob("*.py")):
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "redevops_rag":
                seen.append((p.name, node.module, tuple(sorted(a.name for a in node.names))))
            elif isinstance(node, ast.Import):
                seen += [(p.name, a.name, ()) for a in node.names if a.name.split(".")[0] == "redevops_rag"]
    assert seen == [("sources_rag.py", "redevops_rag", ("RAG",))], seen


def test_the_desktop_sidecar_explicitly_excludes_redevops_rag_and_its_ml_stack():
    spec = (ROOT / "packaging" / "redevops-sidecar.spec").read_text()
    excludes = re.search(r"excludes=\[(.*?)\]", spec, re.S).group(1)
    assert all(f'"{m}"' in excludes for m in ("redevops_rag", "sentence_transformers", "torch"))
    hidden = spec[:spec.index("excludes=")]
    assert "redevops_rag" not in hidden.replace('"redevops_rag"', "")


def test_a_context_entry_has_no_owner_audience_or_sharing_field():
    """Adding one is an edition decision (organizational sharing is Enterprise); this fails until the boundary document and this test change together."""
    assert {f.name for f in dataclasses.fields(Entry)} == {"id", "kind", "level", "ref", "key", "value", "text", "enabled", "source", "created", "updated", "version"}


def test_the_new_community_modules_carry_no_per_principal_or_per_document_permission_vocabulary():
    rx = re.compile(r"\b(acl|allow_?list|principal|role_based|rbac|abac|per_document|tenant_provision)\b", re.I)
    hits = []
    for rel in NEW_COMMUNITY:
        for p in python_files(rel):
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if rx.search(line) and not line.lstrip().startswith(("#", '"""', "*")) and "principal" not in line.lower().replace("person.principal", ""):
                    hits.append((p.name, i, line.strip()[:90]))
    assert hits == [], hits


def test_the_boundary_document_places_user_context_and_the_retrieval_authorization_decision():
    for needle in ("User context for Sidekick and applications", "Local knowledge retrieval over folders the person registers", "Model egress authorization",
                   "Organizational context sharing with access control", "| B4 |"):
        assert needle in DOC, needle
