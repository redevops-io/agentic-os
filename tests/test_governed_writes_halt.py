"""The tenant's kill switch (the outbound boundary's halt) also stops an approved governed write at the last moment. FIXTURE-TESTED (the writes fakes)."""
from __future__ import annotations

import pytest

from tests.test_governed_writes import World, _changes, _env   # noqa: F401  (the fixture and the world of the governed-writes tests)


def test_a_halted_tenant_s_approved_change_is_not_performed_and_can_be_proposed_again_after_resume(tmp_path):
    w = World(tmp_path)
    halted = {"acme": False}
    w.writes.halted = lambda tenant: halted.get(tenant, False)
    r = w.ask("crm.request_person")
    halted["acme"] = True                                                   # the person throws the kill switch after approval was asked for, before it is given
    done = w.approve(r["request_id"])
    assert done["executed"] is False and done["state"] == "failed" and "kill switch" in (done.get("note") or "")
    assert _changes(w.apps) == []
    halted["acme"] = False
    again = w.ask("crm.request_person", key="key-00000002")
    assert w.approve(again["request_id"])["state"] == "executed_verified" and len(_changes(w.apps)) >= 1
