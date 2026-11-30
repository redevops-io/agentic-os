"""The legacy governed-write capabilities (app records, media and social posts, market watches and plans, payment corrections) are propose-only: a call to one of them
opens a request and never reaches a provider; the write happens after a person approves, inside GovernedWrites (``test_boundary_equivalence.py``).

FIXTURE-TESTED. Two parts: (1) a static one: the four gateway files import no HTTP, mail, socket or subprocess client and call none of the provider writers' write methods,
so a capability handler in them has no way to act on its own; (2) a dynamic one over the mounted gateway in the production profile: each changing capability, called by an
agent, leaves the provider untouched until a person approves, and an agent that is not allowed to ask cannot open a request at all.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

from tests.test_agent_gateway_governed_writes import ALL, APPROVER, INVOICE, decide, invoke, offered, world   # noqa: F401  (the mounted gateway in the production profile)

ROOT = pathlib.Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "agentic_os" / "agent_gateway"
PROPOSE_ONLY_FILES = ("app_record_capabilities.py", "media_capabilities.py", "market_capabilities.py", "economics_capabilities.py")
NET = {"httpx", "requests", "urllib", "smtplib", "imaplib", "socket", "subprocess", "boto3", "aiohttp", "http"}
#: the write methods of the provider clients the governed writes drive (governed_writes/apps.py, media.py, market.py); a propose-only file must not call one
WRITER_METHODS = {"add_comment", "add_private_note", "create_draft", "create_draft_purchase_order", "create_company", "create_person", "submit", "cancel", "add_lineage_note",
                  "create_post", "upload", "create_credit_note", "perform"}


@pytest.mark.parametrize("name", PROPOSE_ONLY_FILES)
def test_a_propose_only_capability_performs_nothing_until_a_person_approves_and_imports_no_provider_client(name):
    tree = ast.parse((GATEWAY / name).read_text())
    imported = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imported |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and not n.level:
            imported.add((n.module or "").split(".")[0])
    assert not imported & NET, f"{name} imports {sorted(imported & NET)}: a propose-only file must have no way to act on its own"
    calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not calls & WRITER_METHODS, f"{name} calls a provider writer's write method: {sorted(calls & WRITER_METHODS)}"
    assert "side_effecting" in (GATEWAY / name).read_text()


def test_every_changing_capability_opens_a_request_and_the_provider_is_untouched_until_approval(world):
    c, agent, fake, *_ = world
    who = agent(ALL)
    asked = {
        "erp.request_comment": dict(**INVOICE, text="please check", idempotency_key="po-comment-0001"),
        "erp.request_draft_purchase_order": dict(supplier="Steelco", schedule_date="2026-12-01", items=[{"item_code": "BOLT", "qty": 5, "rate": 2.5}], idempotency_key="po-draft-0001"),
        "support.request_private_note": dict(conversation_id=7, text="Looking into it", idempotency_key="po-note-0001"),
        "crm.request_company": dict(name="Newco", domain="newco.example", idempotency_key="po-co-0001"),
        "crm.request_person": dict(first_name="Dana", last_name="Rivera", email="dana@newco.example", idempotency_key="po-person-0001"),
    }
    assert set(asked) <= offered(c, who)
    rids = {}
    for tool, args in asked.items():
        out = invoke(c, who, tool, **args)
        assert out["status"] == "ok" and out["output"]["state"] == "pending" and out["output"]["executed"] is False, (tool, out)
        rids[tool] = out["output"]["request_id"]
        assert not fake.posts, f"{tool} reached the provider before any approval"
    assert fake.posts == []
    # an agent without the propose grants is not offered them and cannot open a request
    reader = agent(["erp.read", "support.read", "crm.records.read"])
    for tool, args in asked.items():
        assert tool not in offered(c, reader)
        assert invoke(c, reader, tool, **args)["status"] == "denied"
    assert fake.posts == []
    # approval is the only thing that performs one of them
    assert decide(c, APPROVER, rids["crm.request_company"]).json()["state"] == "executed_verified"
    assert fake.posts and all("compan" in path for path, _ in fake.posts)            # exactly the approved one, and nothing of the other four
