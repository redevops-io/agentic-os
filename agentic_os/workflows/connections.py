"""What a workflow reads from: the applications the person connected (``agentic_os.app_connections``), never environment variables.

Writes never go through here: they are governed writes, performed by ``GovernedWrites`` with its own writers after a person approves. The
lookups a template makes before proposing anything use the same connections, read at the moment of use: an app disconnected meanwhile is
not connected. Two applications have no writer (Lago and Listmonk are only read): they get the small strict readers below.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import quote

from agentic_os.governed_writes.apps import NotApplied, _Http, writer_from_fields

APPS = ("twenty", "erpnext", "chatwoot", "lago", "listmonk")


@dataclass
class LagoReader(_Http):
    """Lago's invoices and customers, read only. Unreadable raises (``NotApplied``); it is never taken for "none"."""
    base_url: str
    api_key: str
    timeout: float = 15.0
    transport: Any = None

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}

    def overdue_invoices(self, *, limit: int = 50) -> List[dict]:
        out = self._call("GET", "/api/v1/invoices", params={"payment_overdue": "true", "per_page": str(limit), "page": "1"})
        return list((out or {}).get("invoices") or [])

    def invoice(self, lago_id: str) -> dict:
        out = self._call("GET", f"/api/v1/invoices/{quote(lago_id, safe='')}")
        inv = (out or {}).get("invoice")
        if not isinstance(inv, dict):
            raise NotApplied("Lago's answer had no invoice")
        return inv


@dataclass
class ListmonkReader(_Http):
    """Whether a person may be written to, as Listmonk knows it: blocklisted, or unsubscribed from every list. Read only."""
    base_url: str
    api_user: str
    api_token: str
    timeout: float = 15.0
    transport: Any = None

    def _headers(self) -> Dict[str, str]:
        tok = base64.b64encode(f"{self.api_user}:{self.api_token}".encode()).decode()
        return {"Authorization": f"Basic {tok}", "Accept": "application/json"}

    def subscriber(self, email: str) -> Optional[dict]:
        safe = email.replace("'", "''")
        out = self._call("GET", "/api/subscribers", params={"per_page": "5", "query": f"subscribers.email = '{safe}'"})
        rows = list(((out or {}).get("data") or {}).get("results") or [])
        return next((r for r in rows if str(r.get("email") or "").lower() == email.lower()), None)


class Connections:
    """``writers``: the governed writes' writers (a live mapping); ``fields(app)``: the stored fields of a connected app, or None."""

    def __init__(self, writers: Mapping[str, Any], fields: Callable[[str], Optional[Dict[str, str]]],
                 transport: Any = None) -> None:
        self._writers, self._fields, self._transport = writers, fields, transport

    @classmethod
    def from_app_connections(cls, writers: Mapping[str, Any], connections: Callable[[], Any]) -> "Connections":
        def fields(app: str) -> Optional[Dict[str, str]]:
            conns = connections()
            try:
                return conns.fields(app) if conns is not None and conns.has(app) else None
            except Exception:  # noqa: BLE001 - unreadable is not connected
                return None
        return cls(writers, fields)

    def client(self, app: str) -> Any:
        if self.problem(app):                           # the person's connection is unusable: not the deployment's one in its place
            return None
        if app in ("twenty", "erpnext", "chatwoot"):
            w = self._writers.get(app) if self._writers is not None else None
            if w is None:
                f = self._fields(app)
                w = writer_from_fields(app, f) if f else None
                if w is not None and self._transport is not None:
                    w.transport = self._transport
            return w
        f = self._fields(app)
        if not f:
            return None
        from agentic_os.app_connections import address_problem  # noqa: PLC0415
        base = str(f.get("base_url") or "").strip().rstrip("/")
        if not base or address_problem(base):
            return None
        if app == "lago" and f.get("api_key"):
            return LagoReader(base, str(f["api_key"]), transport=self._transport)
        if app == "listmonk" and f.get("api_user") and f.get("api_token"):
            return ListmonkReader(base, str(f["api_user"]), str(f["api_token"]), transport=self._transport)
        return None

    def problem(self, app: str) -> str:
        """Why a stored connection of ``app`` cannot be used as it is, or "" (not connected, or usable)."""
        if app != "chatwoot":
            return ""
        f = self._fields(app)                           # the person's own connection: its problem is said even where the deployment has one
        if not f:
            return ""
        from agentic_os.app_connections import CHATWOOT_NO_ACCOUNT, chatwoot_account  # noqa: PLC0415
        return "" if chatwoot_account(f) else CHATWOOT_NO_ACCOUNT

    def connected(self) -> Dict[str, bool]:
        return {app: self.client(app) is not None for app in APPS}

    def web(self, app: str) -> str:
        """The address the person opens the app at (for links into the real application), or ""."""
        c = self.client(app)
        return str(getattr(c, "base_url", "") or "").rstrip("/")


def link(base: str, app: str, kind: str, ident: Any, extra: Optional[Mapping[str, Any]] = None) -> str:
    """A link into the real application, for the person to open. "" when the app's address is unknown."""
    if not base or ident in (None, ""):
        return ""
    ident_s = quote(str(ident), safe="")
    if app == "twenty":
        return f"{base}/object/{kind}/{ident_s}"
    if app == "erpnext":
        return f"{base}/app/{kind.lower().replace(' ', '-')}/{ident_s}"
    if app == "chatwoot":
        account = str((extra or {}).get("account_id") or "").strip()
        if not (account.isascii() and account.isdigit()):
            return ""                                   # no account, no link: never account 1
        return f"{base}/app/accounts/{account}/conversations/{ident_s}"
    if app == "lago":
        return f"{base}/customer/{ident_s}"
    return ""


def dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


__all__ = ["APPS", "Connections", "LagoReader", "ListmonkReader", "link"]
