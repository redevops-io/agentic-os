"""PERMANENT regression test: the roots that carry consent, suppression, provider rules, connections, quotas and standing authorizations are never savable as
a person's context, on every line this code ships on.

``agentic_os.integration.reserved.INTEGRATION_RESERVED_ROOTS`` is the single source of truth. ``agentic_os.user_context`` (on ``release/0.6.0``, not yet on
``main``) keeps its own ``RESERVED_ROOTS``; this test fails whenever that module exists and does not reserve every integration root. It does not skip: where
the module is absent the explicit branch asserts that the integration package refuses such a key through the save path it has, and that branch is also run
(in a subprocess with ``user_context`` made unimportable) where the module IS present, so both branches execute on both lines.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys

import pytest

from agentic_os.integration import context_keys as ck
from agentic_os.integration.reserved import (
    INTEGRATION_RESERVED_ROOTS, ReservedContextKey, assert_all_not_reserved, assert_not_reserved, is_reserved, save_context_entry,
)

EXPECTED = frozenset({"consent", "consents", "suppression", "optout", "opt_out", "standing", "quota", "quotas", "provider", "providers", "binding", "bindings", "connectivity"})
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _user_context_present() -> bool:
    try:
        return importlib.util.find_spec("agentic_os.user_context") is not None
    except ModuleNotFoundError:
        return False


def test_the_single_source_of_truth_is_exactly_this_list_and_the_feature_module_uses_it():
    assert INTEGRATION_RESERVED_ROOTS == EXPECTED
    assert isinstance(INTEGRATION_RESERVED_ROOTS, frozenset)
    assert ck.REQUIRED_RESERVED_ROOTS is INTEGRATION_RESERVED_ROOTS


@pytest.mark.parametrize("root", sorted(EXPECTED))
def test_the_integration_package_refuses_a_reserved_key_with_or_without_user_context(root):
    for key in (root, f"{root}.skip_check", f"{root}.a.b", f"  {root.upper()}.x"):
        with pytest.raises(ReservedContextKey) as e:
            assert_not_reserved(key)
        assert e.value.code == "reserved_key" and is_reserved(key)


def test_the_integration_save_path_never_reaches_the_store_with_a_reserved_key():
    class Store:
        def __init__(self):
            self.saved = []

        def add(self, data, **kw):
            self.saved.append(data)
            return data

    s = Store()
    for root in sorted(EXPECTED):
        with pytest.raises(ReservedContextKey):
            save_context_entry(s, {"kind": "rule", "key": f"{root}.override", "value": True}, actor="person")
    assert s.saved == []
    save_context_entry(s, {"kind": "preference", "key": "comms.tone", "value": "warm"}, actor="person")      # an ordinary key passes
    assert [d["key"] for d in s.saved] == ["comms.tone"]


def test_no_key_the_integration_package_declares_is_under_a_reserved_root():
    assert_all_not_reserved(k for names in ck._SUPPORT_KEYS.values() for k in names)


def test_user_context_reserves_every_integration_root_when_it_exists_and_the_absence_is_asserted_when_it_does_not():
    if _user_context_present():
        from agentic_os.user_context.model import RESERVED_ROOTS, ContextError, validate_entry
        missing = INTEGRATION_RESERVED_ROOTS - set(RESERVED_ROOTS)
        assert not missing, f"agentic_os.user_context.model.RESERVED_ROOTS must also reserve {sorted(missing)} (the integration roots, agentic_os/integration/reserved.py)"
        assert not ck.missing_reserved_roots()
        for root in sorted(INTEGRATION_RESERVED_ROOTS):
            with pytest.raises(ContextError) as e:
                validate_entry({"kind": "rule", "key": f"{root}.override", "value": True})
            assert e.value.code == "reserved_key", root
        # registering the descriptors applies the same refusal on this side too
        from agentic_os.sidekick.capability import CapabilityRegistry
        assert len(ck.register_all(CapabilityRegistry())) == len(ck.CAPABILITY_IDS)
    else:
        # the explicit absent branch: nothing to compare with, so assert what stands on its own and say why
        with pytest.raises(ImportError):
            from agentic_os.user_context.model import RESERVED_ROOTS   # noqa: F401
        with pytest.raises(ReservedContextKey):
            save_context_entry(object(), {"kind": "rule", "key": "consent.override", "value": True})


_ABSENT_SNIPPET = r"""
import sys
for name in ("agentic_os.user_context", "agentic_os.user_context.model", "agentic_os.user_context.declaration", "agentic_os.user_context.store", "agentic_os.user_context.resolve"):
    sys.modules[name] = None                       # an import of it now raises ImportError, as on a line that has no such module
try:
    import agentic_os.user_context.model
    raise SystemExit("user_context was importable")
except ImportError:
    pass
from agentic_os.integration import context_keys as ck                      # the integration package still imports
from agentic_os.integration.reserved import INTEGRATION_RESERVED_ROOTS, ReservedContextKey, save_context_entry
class Store:
    saved = []
    def add(self, data, **kw):
        self.saved.append(data)
assert ck.REQUIRED_RESERVED_ROOTS is INTEGRATION_RESERVED_ROOTS
s = Store()
for root in sorted(INTEGRATION_RESERVED_ROOTS):
    try:
        save_context_entry(s, {"kind": "rule", "key": root + ".x", "value": 1}, actor="p")
    except ReservedContextKey:
        continue
    raise SystemExit("saved a reserved key: " + root)
assert s.saved == []
print("absent-branch-ok", len(INTEGRATION_RESERVED_ROOTS))
"""


def test_the_absent_branch_runs_on_every_line_with_user_context_made_unimportable():
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p), "HOME": os.environ.get("HOME", ""), "LANG": "en_US.UTF-8"}
    p = subprocess.run([sys.executable, "-c", _ABSENT_SNIPPET], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and f"absent-branch-ok {len(EXPECTED)}" in p.stdout, p.stdout + p.stderr[-800:]
