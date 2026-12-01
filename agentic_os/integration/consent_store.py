"""The consent store: one append-only, tenant-scoped record of who agreed to what, and who asked us to stop.

Two things live here and they are kept apart on purpose:

* **Consent** (``runtime_contracts.integration.ConsentRecord``): purpose- and channel-specific, evidenced, revocable.
  The key is ``(tenant, subject, channel, purpose)``. Nothing is inferred: no record, another channel, another purpose, an
  expired or revoked grant all answer *not consented*.
* **Suppression**: a blanket "do not contact" on a channel (or on every channel) for any purpose. It is what a bounce, a
  complaint, an unsubscribe and an inbound STOP produce, and it is checked **before** consent: a suppressed subject is
  refused whatever the consent history says. Lifting a suppression is its own recorded act with evidence.

Both are append-only (SQLite triggers refuse ``UPDATE`` and ``DELETE``), so the history of what was agreed, withdrawn and
lifted is reconstructible. Every query is bound to the tenant.

Connectivity bindings. A grant remembers which binding captured it (``captured_via``). When a send is about to go through a
*different* binding, :meth:`ConsentStore.check` refuses (``binding_changed``) until the tenant records an explicit
:meth:`carry_over` between the two bindings: consent does not follow a change of provider silently. A grant captured
outside any binding (an import, an owner entry) has no ``captured_via`` and holds for every binding. **A revocation or a
suppression is never scoped to a binding**, so switching provider cannot resurrect a contact who opted out.

This is what the three older suppression mechanisms feed (see the adapters in ``intelligence/email/bridge.py``,
``world/outreach.py`` and ``support_autonomy.py``): they keep their own files and tests, and mirror into this store.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Callable, Iterable, List, Optional

from runtime_contracts.integration import (
    ConsentRecord, ConsentState, consent_decision, normalize_subject,
)
from runtime_contracts.integration._common import instant, require_ident, require_text

from ._sqlite import SqliteFile

ALL_CHANNELS = "*"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS consent_records(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, record_id TEXT NOT NULL UNIQUE,
  tenant TEXT NOT NULL, subject TEXT NOT NULL, channel TEXT NOT NULL, purpose TEXT NOT NULL,
  state TEXT NOT NULL, recorded_at REAL NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS consent_key ON consent_records(tenant, subject, channel, purpose);
CREATE TABLE IF NOT EXISTS suppressions(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant TEXT NOT NULL, subject TEXT NOT NULL, channel TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('suppressed','lifted')),
  recorded_at REAL NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL, evidence_ref TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS suppression_key ON suppressions(tenant, subject, channel);
CREATE TABLE IF NOT EXISTS consent_carryovers(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant TEXT NOT NULL, from_binding TEXT NOT NULL, to_binding TEXT NOT NULL, recorded_at REAL NOT NULL,
  actor TEXT NOT NULL, evidence_ref TEXT NOT NULL, UNIQUE(tenant, from_binding, to_binding));
""" + "".join(f"""
CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t} BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t} BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
""" for t in ("consent_records", "suppressions", "consent_carryovers"))


@dataclass(frozen=True)
class ConsentCheck:
    allowed: bool
    reason: str                       # granted | no_record | revoked | expired | suppressed | binding_changed | carried_over
    record_id: str = ""

    def canonical_form(self) -> dict:
        return {"allowed": self.allowed, "reason": self.reason, "record_id": self.record_id}


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class ConsentStore:
    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="consent store")

    def close(self) -> None:
        self._db.close()

    # ── consent ──────────────────────────────────────────────────────────────────────────────────────
    def record(self, rec: ConsentRecord) -> str:
        """Append one record (idempotent on its content hash). Returns its ``record_id``."""
        rid = rec.record_id
        with self._db.tx() as c:
            c.execute("INSERT OR IGNORE INTO consent_records(record_id,tenant,subject,channel,purpose,state,recorded_at,body) VALUES(?,?,?,?,?,?,?,?)",
                      (rid, rec.tenant, normalize_subject(rec.subject), rec.channel, rec.purpose, rec.state.value,
                       instant(rec.recorded_at, what="recorded_at").timestamp(), json.dumps(rec.canonical_form(), sort_keys=True)))
        return rid

    def grant(self, tenant: str, subject: str, channel: str, purpose: str, *, source: str, evidence_ref: str,
              captured_via: str = "", expires_at: str = "", at: Optional[float] = None, note: str = "") -> str:
        return self.record(ConsentRecord(tenant=tenant, subject=subject, channel=channel, purpose=purpose, state=ConsentState.GRANTED,
                                         recorded_at=_iso(self.clock() if at is None else at), source=source, evidence_ref=evidence_ref,
                                         captured_via=captured_via, expires_at=expires_at, note=note))

    def revoke(self, tenant: str, subject: str, channel: str, purpose: str, *, source: str, evidence_ref: str = "",
               at: Optional[float] = None, note: str = "") -> str:
        return self.record(ConsentRecord(tenant=tenant, subject=subject, channel=channel, purpose=purpose, state=ConsentState.REVOKED,
                                         recorded_at=_iso(self.clock() if at is None else at), source=source, evidence_ref=evidence_ref, note=note))

    def history(self, tenant: str, subject: str) -> List[ConsentRecord]:
        with self._db.tx() as c:
            rows = c.execute("SELECT body FROM consent_records WHERE tenant=? AND subject=? ORDER BY seq",
                             (tenant, normalize_subject(subject))).fetchall()
        return [_load(r["body"]) for r in rows]

    # ── suppression ──────────────────────────────────────────────────────────────────────────────────
    def suppress(self, tenant: str, subject: str, channel: str = ALL_CHANNELS, *, reason: str = "", source: str,
                 evidence_ref: str = "", at: Optional[float] = None) -> bool:
        """Block ``subject`` on ``channel`` (or every channel) for every purpose. Returns True when this changed the state."""
        return self._append_suppression(tenant, subject, channel, "suppressed", reason, source, evidence_ref, at)

    def lift_suppression(self, tenant: str, subject: str, channel: str = ALL_CHANNELS, *, source: str, evidence_ref: str,
                         at: Optional[float] = None) -> bool:
        """Lift a suppression. Needs evidence: it is a decision someone can be asked about."""
        require_text(evidence_ref, what="evidence_ref")
        return self._append_suppression(tenant, subject, channel, "lifted", "", source, evidence_ref, at)

    def _append_suppression(self, tenant, subject, channel, state, reason, source, evidence_ref, at) -> bool:
        require_ident(tenant, what="tenant")
        subj = normalize_subject(subject)
        if not channel == ALL_CHANNELS:
            require_ident(channel, what="channel")
        require_text(source, what="source")
        ts = self.clock() if at is None else at
        with self._db.tx() as c:
            if self._suppressed_at(c, tenant, subj, channel) == (state == "suppressed"):
                return False                                          # already in that state: nothing appended
            c.execute("INSERT INTO suppressions(tenant,subject,channel,state,recorded_at,reason,source,evidence_ref) VALUES(?,?,?,?,?,?,?,?)",
                      (tenant, subj, channel, state, ts, str(reason)[:200], source, evidence_ref))
        return True

    @staticmethod
    def _suppressed_at(c, tenant: str, subject: str, channel: str) -> bool:
        row = c.execute("SELECT state FROM suppressions WHERE tenant=? AND subject=? AND channel=? "
                        "ORDER BY seq DESC LIMIT 1", (tenant, subject, channel)).fetchone()
        return row is not None and row["state"] == "suppressed"

    def is_suppressed(self, tenant: str, subjects: Iterable[str], channel: str) -> bool:
        """True when any of ``subjects`` (an address, its domain, an unsubscribe token: all spellings of one contact) is suppressed on
        ``channel`` or on every channel."""
        norm = [normalize_subject(s) for s in subjects if s and str(s).strip()]
        with self._db.tx() as c:
            return any(self._suppressed_at(c, tenant, s, ch) for s in norm for ch in {channel, ALL_CHANNELS})

    # ── bindings ─────────────────────────────────────────────────────────────────────────────────────
    def carry_over(self, tenant: str, from_binding: str, to_binding: str, *, actor: str, evidence_ref: str) -> bool:
        """Record that ``actor`` explicitly lets grants captured through ``from_binding`` stand for ``to_binding``. Never implicit."""
        for what, v in (("from_binding", from_binding), ("to_binding", to_binding), ("actor", actor), ("evidence_ref", evidence_ref)):
            require_text(v, what=what)
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO consent_carryovers(tenant,from_binding,to_binding,recorded_at,actor,evidence_ref) VALUES(?,?,?,?,?,?)",
                            (tenant, from_binding, to_binding, self.clock(), actor, evidence_ref))
            return cur.rowcount == 1

    def captured_via_count(self, tenant: str, binding_id: str) -> int:
        """How many consent records were captured through this connection (what would be answered ``binding_changed`` on another one)."""
        with self._db.tx() as c:
            rows = c.execute("SELECT body FROM consent_records WHERE tenant=?", (tenant,)).fetchall()
        return sum(1 for r in rows if _load(r["body"]).captured_via == binding_id)

    def carried_over(self, tenant: str, from_binding: str, to_binding: str) -> bool:
        with self._db.tx() as c:
            return self._carried(c, tenant, from_binding, to_binding)

    def _carried(self, c, tenant: str, frm: str, to: str) -> bool:
        return c.execute("SELECT 1 FROM consent_carryovers WHERE tenant=? AND from_binding=? AND to_binding=?", (tenant, frm, to)).fetchone() is not None

    # ── the decision ─────────────────────────────────────────────────────────────────────────────────
    def check(self, tenant: str, subject: str, channel: str, purpose: str, *, at: Optional[float] = None,
              binding_id: str = "", also_suppressed_as: Iterable[str] = ()) -> ConsentCheck:
        """May ``subject`` be contacted on ``channel`` for ``purpose`` now, through ``binding_id`` (when given)? Allowed only on a granted,
        unexpired, unrevoked record of exactly this key, no suppression, and a grant that holds for the binding."""
        ts = self.clock() if at is None else at
        subj = normalize_subject(subject)
        if self.is_suppressed(tenant, [subj, *also_suppressed_as], channel):
            return ConsentCheck(False, "suppressed")
        with self._db.tx() as c:
            rows = c.execute("SELECT body FROM consent_records WHERE tenant=? AND subject=? AND channel=? AND purpose=?",
                             (tenant, subj, channel, purpose)).fetchall()
            records = [_load(r["body"]) for r in rows]
            d = consent_decision(records, tenant=tenant, subject=subj, channel=channel, purpose=purpose, at=_iso(ts))
            if not d.allowed:
                return ConsentCheck(False, d.reason.value, d.record_id)
            deciding = next(r for r in records if r.record_id == d.record_id)
            if binding_id and deciding.captured_via and deciding.captured_via != binding_id:
                if self._carried(c, tenant, deciding.captured_via, binding_id):
                    return ConsentCheck(True, "carried_over", d.record_id)
                return ConsentCheck(False, "binding_changed", d.record_id)
            return ConsentCheck(True, "granted", d.record_id)


def _load(body: str) -> ConsentRecord:
    d = json.loads(body)
    d.pop("version", None)
    d["state"] = ConsentState(d["state"])
    return ConsentRecord(**d)


@dataclass(frozen=True)
class ConsentGate:
    """What a send path holds to ask the store at execution time: the channel and purpose it sends under, and the binding it uses."""
    store: ConsentStore
    channel: str
    purpose: str
    binding_id: str = ""

    def allows(self, tenant: str, subject: str, *, also_suppressed_as: Iterable[str] = ()) -> ConsentCheck:
        return self.store.check(tenant, subject, self.channel, self.purpose, binding_id=self.binding_id, also_suppressed_as=also_suppressed_as)
