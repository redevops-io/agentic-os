"""The Chatwoot adapter of the outbound boundary (workflow W2): a reply, a private note, an assignment and a status change in one conversation of the customer's own
inbox. A :class:`GovernedAdapter`: it acts only when handed a dispatch ticket the boundary issued for that effect.

**FIXTURE-TESTED.** The request shapes are those of Chatwoot's documented Application API (``api_access_token`` header; ``POST /api/v1/accounts/{account}/conversations/{id}/messages``
with ``content``, ``message_type``, ``private`` and, for a WhatsApp template, ``template_params``; ``POST .../toggle_status``; ``POST .../assignments``), exercised against
``chatwoot_sim`` and ``httpx.MockTransport``. Nothing here has run against a Chatwoot. Which Chatwoot version and which channel features are enterprise-gated were not checked.

``conversation_ref`` is ``<account id>/<conversation id>``: the effect carries which account's conversation it belongs to, so one connection can serve several accounts.

Outcome rules are the boundary's: the request never left, or Chatwoot answered a 4xx -> :class:`DefiniteFailure` (nothing happened); a timeout, a 5xx, a dropped connection or an
unreadable answer -> **unknown** (the message may exist) and the outbox never resends it.

**Reconciliation is honest about what it can know.** Chatwoot has no idempotency header. The adapter sends the effect's token as ``echo_id`` and in ``content_attributes.aos_token``
so a later lookup can find the message in the conversation. Whether this Chatwoot returns either of them is UNVERIFIED (a real-service run must confirm it): until the connection is
told ``echo_verified`` the lookup answers *found* when it sees the token and otherwise **cannot say** (never "absent": an absent finding lets a person release the effect for a
second send, which would be a duplicate if Chatwoot had stored the message but not echoed the marker).
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from .outbox import DefiniteFailure, Effect, EffectOutbox, LookupResult, SendOutcome
from .outbound import GovernedAdapter, TicketMint

OPERATIONS = ("chat.message.send", "support.note.create", "support.conversation.assign", "support.conversation.set_status")


def split_ref(conversation_ref: str) -> tuple:
    """``("1", "42")`` from ``"1/42"``; a malformed reference is a definite failure (nothing was asked of Chatwoot)."""
    acct, sep, conv = str(conversation_ref or "").partition("/")
    if not sep or not acct.isdigit() or not conv.isdigit():
        raise DefiniteFailure("conversation_ref must be <account id>/<conversation id>")
    return acct, conv


class ChatwootAdapter(GovernedAdapter):
    provider = "chatwoot"

    def __init__(self, mint: TicketMint, *, base_url: str, credential: str, transport: Any = None, timeout: float = 10.0, echo_verified: bool = False,
                 owners: Optional[Mapping[str, int]] = None) -> None:
        super().__init__(mint)
        self.base_url, self._credential, self.transport, self.timeout = base_url.rstrip("/"), credential, transport, timeout
        self.echo_verified = echo_verified
        self.owners = {str(k).lower(): int(v) for k, v in (owners or {}).items()}

    # ── the wire ─────────────────────────────────────────────────────────────────────────────────────
    def _call(self, method: str, path: str, *, body: Optional[dict] = None, params: Optional[dict] = None) -> Any:
        import httpx   # noqa: PLC0415
        headers = {"api_access_token": self._credential, "Content-Type": "application/json", "Accept": "application/json"}
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as c:
                r = c.request(method, f"{self.base_url}{path}", json=body, params=params, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise DefiniteFailure("the inbox could not be reached") from None                    # the request never left
        except httpx.TimeoutException:
            raise TimeoutError("the inbox did not answer in time") from None                      # it may have done the work
        except httpx.TransportError:
            raise ConnectionError("the connection dropped") from None                             # likewise
        if 400 <= r.status_code < 500 and r.status_code != 408:
            raise DefiniteFailure(f"the inbox refused the request (HTTP {r.status_code})")
        if r.status_code >= 500 or r.status_code == 408:
            raise ConnectionError(f"the inbox answered HTTP {r.status_code}: not known whether it was done")
        try:
            return r.json() if r.content else {}
        except ValueError:
            raise ConnectionError("the inbox's answer could not be read: not known whether it was done") from None

    @staticmethod
    def _conv(acct: str, conv: str) -> str:
        return f"/api/v1/accounts/{acct}/conversations/{conv}"

    # ── the effects ──────────────────────────────────────────────────────────────────────────────────
    def _deliver(self, effect: Effect, token: str) -> SendOutcome:
        op, p = effect.operation, effect.payload
        acct, conv = split_ref(str(p.get("conversation_ref") or ""))
        base = self._conv(acct, conv)
        if op in ("chat.message.send", "support.note.create"):
            private = op == "support.note.create"
            text = str(p.get("text") if not private else p.get("body", p.get("text")) or "")
            body: dict = {"content": text, "message_type": "outgoing", "private": private, "echo_id": token, "content_attributes": {"aos_token": token}}
            if not private and p.get("template_ref"):
                body["template_params"] = {"name": str(p["template_ref"]), "category": (effect.template_class or "UTILITY").upper(),
                                           "language": str(p.get("template_language") or "en_US"), "processed_params": dict(p.get("template_params") or {})}
            made = self._call("POST", f"{base}/messages", body=body)
            return SendOutcome("sent", provider_ref=str(made.get("id", "")))
        if op == "support.conversation.assign":
            made = self._call("POST", f"{base}/assignments", body={"assignee_id": self._assignee(str(p.get("assignee") or ""))})
            return SendOutcome("sent", provider_ref=str(made.get("id", p.get("assignee", ""))))
        if op == "support.conversation.set_status":
            made = self._call("POST", f"{base}/toggle_status", body={"status": str(p.get("status") or "")})
            return SendOutcome("sent", provider_ref=str((made.get("payload") or {}).get("current_status") or p.get("status") or ""))
        raise DefiniteFailure(f"no adapter operation {op}")

    def _assignee(self, name: str) -> int:
        n = name.strip().lower()
        if n.isdigit():
            return int(n)
        if n in self.owners:
            return self.owners[n]
        raise DefiniteFailure(f"no agent id is known for {name!r}: map the owner's name to an agent id on the connection")

    # ── reconciliation ───────────────────────────────────────────────────────────────────────────────
    def lookup(self, effect: Effect) -> LookupResult:
        op, p = effect.operation, effect.payload
        try:
            acct, conv = split_ref(str(p.get("conversation_ref") or ""))
            base = self._conv(acct, conv)
            if op in ("chat.message.send", "support.note.create"):
                token = EffectOutbox.provider_token(effect)
                rows = (self._call("GET", f"{base}/messages").get("payload")) or []
                for m in rows:
                    marker = str(m.get("echo_id") or "") == token or str((m.get("content_attributes") or {}).get("aos_token") or "") == token
                    if marker:
                        return LookupResult(True, provider_ref=str(m.get("id", "")))
                if self.echo_verified:
                    return LookupResult(False)
                return LookupResult(None, error="the marker was not found, and it is not verified that this inbox returns it: cannot say whether the message exists")
            info = self._call("GET", base)
            if op == "support.conversation.set_status":
                return LookupResult(True, provider_ref=str(info.get("status", ""))) if str(info.get("status", "")) == str(p.get("status", "")) else \
                    LookupResult(False) if self.echo_verified else LookupResult(None, error="the status differs; cannot say")
            if op == "support.conversation.assign":
                want = self._assignee(str(p.get("assignee") or ""))
                have = ((info.get("meta") or {}).get("assignee") or {}).get("id")
                return LookupResult(True, provider_ref=str(have)) if have == want else \
                    LookupResult(False) if self.echo_verified else LookupResult(None, error="the assignee differs; cannot say")
        except DefiniteFailure as e:
            if "HTTP 404" in str(e):
                return LookupResult(False)                                    # the inbox answered "no such conversation": a definite absence
            return LookupResult(None, error=str(e)[:120])
        except Exception as e:  # noqa: BLE001
            return LookupResult(None, error=type(e).__name__)
        return LookupResult(None, error="no lookup for this operation")
