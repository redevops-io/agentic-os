"""Fixtures for the relationship-memory tests: an injectable clock and a way to build a memory that does not touch the real per-user folder."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_os.user_context.model import Entry


class Clock:
    def __init__(self, start: datetime = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now = self.now + timedelta(**kw)


def graph_available() -> bool:
    try:
        from agentic_os.user_context.relationships import provider
        provider.load()
        return True
    except Exception:                                                     # noqa: BLE001
        return False


needs_graph = pytest.mark.skipif(not graph_available(), reason="runtime-contracts graph contracts (aos.graph/v1, SQLite provider) are not installed")


def entry(eid="uc_a1", kind="preference", key="followup.owner", value="Sam", level="global", ref="", version=1, enabled=True, source="user", text="") -> Entry:
    return Entry(id=eid, kind=kind, level=level, ref=ref, key=key, value=value, text=text, enabled=enabled, source=source, version=version)


def applied(rule="won-deal", rid="rec_fu_1", step="s1", trigger="deal-1", app="crm", coll="tasks", proposal="fp_1") -> dict:
    return {"step_id": step, "rule_id": rule, "rule_title": "Won deal", "app": app, "collection": coll, "record_id": rid,
            "trigger": {"app": "crm", "collection": "deals", "record_id": trigger}, "proposal_id": proposal, "values_digest": "d" * 64}


# ── provider terms ──────────────────────────────────────────────────────────────────────────────────────────
from types import SimpleNamespace


def provider_policy(provider, *, restricted=False, **by_class):
    """A ProviderPolicy-shaped object (``.restricted``, ``.data_use`` of ``.data_class.value`` / ``.retention_days`` / ``.learning_allowed`` / ``.training_allowed``): the part of
    runtime_contracts.integration (I-1) that memory reads. ``by_class``: ``derived_relationships=dict(retention_days=7)`` and so on. See ``real_provider_policy`` for the real class."""
    classes = ("raw_messages", "derived_relationships", "embeddings", "caches", "execution_traces", "runtime_learning")
    rows = [SimpleNamespace(data_class=SimpleNamespace(value=c), **{"retention_days": None, "learning_allowed": False, "training_allowed": False, "learning_basis": "", **by_class.get(c, {})})
            for c in classes]
    return SimpleNamespace(provider=provider, restricted=restricted, data_use=tuple(rows))


def real_provider_policy():
    """The real ``runtime_contracts.integration`` (PR #49) when ``RUNTIME_CONTRACTS_I1`` points at a checkout of it, else None. Its ``integration`` package is copied to a temporary
    directory and added to ``runtime_contracts``' path, so it is read, never imported from the checkout and never changed."""
    import importlib
    import os
    import shutil
    import tempfile
    src = os.environ.get("RUNTIME_CONTRACTS_I1", "")
    if not src or not os.path.isdir(os.path.join(src, "runtime_contracts", "integration")):
        return None
    import runtime_contracts
    tmp = tempfile.mkdtemp(prefix="rc-i1-")
    shutil.copytree(os.path.join(src, "runtime_contracts", "integration"), os.path.join(tmp, "integration"))
    runtime_contracts.__path__.append(tmp)
    try:
        return importlib.import_module("runtime_contracts.integration")
    except Exception:                                                     # noqa: BLE001
        return None
