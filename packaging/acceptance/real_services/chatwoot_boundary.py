"""Qualification-only wiring of the outbound boundary to Chatwoot: an adapter, three operations and a provider policy, defined HERE and not in the product.

Why it lives in the harness. Workflow W2 (the Chatwoot inbox, branch ``feat/int-w2-chatwoot``) owns the product's Chatwoot adapter and operations. This module exists so
that the boundary's ticket model, approvals, grants, idempotency and reconcile can be exercised against a REAL Chatwoot now, without duplicating or pre-empting W2's
files. What it proves is about the boundary and the real Chatwoot API; it does not qualify W2's adapter (the harness takes the adapter from ``CHATWOOT_ADAPTER=<module>:<factory>``
when W2 lands; the checks stay the same).

* ``chat.message.send``            a customer-visible reply (``comms.send`` with provider ``chatwoot``; the conversation id travels in ``lead_ref``)
* ``support.note.create``          a PRIVATE note (visible to the team only): a record write, no customer consent involved
* ``support.conversation.set_status``  open / pending / snoozed / resolved

Chatwoot's real behaviour used here (found by running it, see docs/integrations/REAL_SERVICE_TIER.md): ``api_access_token`` header; a message accepts ``source_id`` and
``content_attributes`` and keeps both, which gives a reconcile by token; ``source_id`` is NOT unique (a second post with the same one makes a second message); an invalid
status answers 500 (so the status is checked before any request); a missing conversation is 404.
"""
from __future__ import annotations

from typing import Any, Mapping

from agentic_os.agent_gateway.contracts import ApprovalPolicy, CapabilityKind, CapabilityManifest, DataClass, RiskTier
from agentic_os.agent_gateway import outbound_capabilities as oc
from agentic_os.integration import outbound
from agentic_os.integration import provider_policy_table as ppt
from agentic_os.integration.adapters import HttpAdapter, HttpRefused
from agentic_os.integration.outbox import DefiniteFailure, Effect, EffectOutbox, LookupResult, SendOutcome

STATUSES = ("open", "pending", "snoozed", "resolved")
NOTE_OP, STATUS_OP = "support.note.create", "support.conversation.set_status"


class ChatwootQualAdapter(HttpAdapter):
    def __init__(self, mint, *, base_url: str, credential: str, account_id: str, **kw: Any) -> None:
        super().__init__(mint, provider="chatwoot", base_url=base_url, credential=credential, stage_map={}, **kw)
        self.account_id = str(account_id)

    def _auth_headers(self) -> dict:
        return {"api_access_token": self._credential}

    def _acct(self, path: str) -> str:
        return f"/api/v1/accounts/{self.account_id}{path}"

    @staticmethod
    def _conv(effect: Effect) -> str:
        c = str(effect.payload.get("conversation_ref") or effect.payload.get("lead_ref") or "")
        if not c.isdigit():
            raise DefiniteFailure("the conversation reference is not a Chatwoot conversation id (nothing was sent)")
        return c

    def _deliver(self, effect: Effect, token: str) -> SendOutcome:
        op, p, conv = effect.operation, effect.payload, self._conv(effect)
        if op in ("chat.message.send", NOTE_OP):
            body = {"content": str(p.get("text") or p.get("body") or ""), "message_type": "outgoing", "private": op == NOTE_OP, "source_id": token,
                    "content_attributes": {"aos_token": token}}
            r = self._call("POST", self._acct(f"/conversations/{conv}/messages"), body=body, token=token)
            return SendOutcome("sent", provider_ref=str(r.get("id", "")))
        if op == STATUS_OP:
            status = str(p.get("status", ""))
            if status not in STATUSES:                                         # Chatwoot answers 500 to a value it does not know: never ask
                raise DefiniteFailure(f"status {status!r} is not one of {', '.join(STATUSES)} (nothing was sent)")
            r = self._call("POST", self._acct(f"/conversations/{conv}/toggle_status"), body={"status": status}, token=token)
            return SendOutcome("sent", provider_ref=f"{conv}:{(r.get('payload') or {}).get('current_status', '')}")
        raise DefiniteFailure(f"no adapter operation {op}")

    def lookup(self, effect: Effect) -> LookupResult:
        op, p = effect.operation, effect.payload
        try:
            conv = self._conv(effect)
            if op in ("chat.message.send", NOTE_OP):
                token = EffectOutbox.provider_token(effect)
                for m in (self._call("GET", self._acct(f"/conversations/{conv}/messages"), write=False).get("payload") or []):
                    if (m.get("content_attributes") or {}).get("aos_token") == token:
                        return LookupResult(True, provider_ref=str(m["id"]))
                return LookupResult(False)
            if op == STATUS_OP:
                cur = self._call("GET", self._acct(f"/conversations/{conv}"), write=False).get("status")
                return LookupResult(True, provider_ref=f"{conv}:{cur}") if cur == p.get("status") else LookupResult(False)
        except HttpRefused as e:
            return LookupResult(False) if e.status == 404 else LookupResult(None, error=str(e))
        except DefiniteFailure as e:
            return LookupResult(None, error=str(e))
        except Exception as e:  # noqa: BLE001
            return LookupResult(None, error=type(e).__name__)
        return LookupResult(None, error="no lookup for this operation")


def install() -> None:
    """Process-local registration of the two record operations, the send operation for provider ``chatwoot`` and its provider policy. Harness only."""
    outbound.SEND_OPERATIONS["chatwoot"] = "chat.message.send"
    outbound.OPS[NOTE_OP] = outbound.OutboundOp(NOTE_OP, "record", NOTE_OP, ("binding_id", "conversation_ref", "text", "idempotency_key"))
    outbound.OPS[STATUS_OP] = outbound.OutboundOp(STATUS_OP, "record", STATUS_OP, ("binding_id", "conversation_ref", "status", "idempotency_key"))
    node = {"policy_version": "2026-11-30-qualification", "restricted": False, "terms_ref": "the customer's own self-hosted Chatwoot; qualification-only policy",
            "environments": ["sandbox", "production"], "supported_operations": ["chat.message.send", NOTE_OP, STATUS_OP],
            "quotas": [{"name": "local_api_rate", "limit": 60, "period_seconds": 60, "scope": "credential"}], "cost": {"currency": "USD", "metered_by": "none", "default_cost_minor": 0}}
    orig = ppt.load_provider_policies

    def patched(path=None):
        return tuple(orig(path)) + (ppt._policy_from_node("chatwoot", node),)
    ppt.load_provider_policies = patched
    import sys
    for mod in ("tests.outbound_world", "agentic_os.integration.w1_service"):             # modules that bound the loader by name before this ran
        if mod in sys.modules and hasattr(sys.modules[mod], "load_provider_policies"):
            sys.modules[mod].load_provider_policies = patched


def manifests() -> tuple:
    def schema(required, **props):
        return oc._schema(required, **props)
    common = dict(kind=CapabilityKind.DIRECT, permissions=("crm.write",), risk_tier=RiskTier.BOUNDED_WRITE, side_effecting=True, approval_policy=ApprovalPolicy.REQUIRED,
                  idempotent=True, provider="outbound", data_classes=(DataClass.CUSTOMER_CONTENT,))
    return (
        CapabilityManifest(NOTE_OP, "Post a private note in a support conversation (visible to the team only). Qualification-only.",
                           input_schema=schema(("binding_id", "conversation_ref", "text", "idempotency_key"), conversation_ref={"type": "string"}, text={"type": "string", "maxLength": 4000}), **common),
        CapabilityManifest(STATUS_OP, "Change a support conversation's status. Qualification-only.",
                           input_schema=schema(("binding_id", "conversation_ref", "status", "idempotency_key"), conversation_ref={"type": "string"}, status={"type": "string"}), **common),
    )
