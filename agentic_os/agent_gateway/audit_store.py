"""A durable audit sink for the Agent Gateway, backed by the kernel's own append-only event log.

``InMemoryAuditSink`` (the default) loses every record when the process exits. :class:`EventStoreAuditSink`
writes each :class:`AuditEvent` as one ``agent_gateway.call`` event to an :class:`agentic_os.mission.store.EventStore`
(a JSONL file, fsync'd per append, hash-chained so an edited, removed or reordered record is detected by
``verify_chain``). It adds no dependency: the store is the one the missions already use.

Nothing is stored beyond what ``AuditEvent.as_record()`` already carries (who, which capability, the decision,
latency, evidence references); capability arguments and outputs are never part of an audit event.

The store keeps the records it has read in memory as well as on disk, so a long-lived process that serves a
large number of calls grows with them; rotate the file by restarting with a new path.
"""
from __future__ import annotations

import os
import threading
from typing import Any

from .contracts import AuditEvent

AUDIT_EVENT_TYPE = "agent_gateway.call"
AUDIT_STREAM_ID = "agent-gateway"       # one hash chain for the whole gateway audit log


REFUSED = "the agent gateway's audit log (AGENT_GATEWAY_AUDIT_PATH) cannot be used"


def startup_problem(path: str) -> str:
    """Why :meth:`EventStoreAuditSink.from_path` would refuse the log that is at ``path``, or "". Writes nothing."""
    from ..mission.store import EventStore  # noqa: PLC0415
    if not path or not os.path.isfile(path):
        return ""
    try:
        store = EventStore(path, strict=False)
        try:
            report = store.check_anchor()
        finally:
            store.close()
    except (OSError, ValueError, KeyError) as e:
        return f"{REFUSED}: {path}: {type(e).__name__}"
    return "" if report.ok else f"{REFUSED}: {path}: {report.reason}"


class EventStoreAuditSink:
    """Implements :class:`agentic_os.agent_gateway.AuditSink` over any ``EventStoreProtocol``."""

    def __init__(self, store: Any, stream_id: str = AUDIT_STREAM_ID) -> None:
        self._store = store
        self._stream_id = stream_id
        self._lock = threading.Lock()
        self._kept: "list[AuditEvent]" = []

    @classmethod
    def from_path(cls, path: str) -> "EventStoreAuditSink":
        """Open (or create) the JSONL audit log at ``path``. A log that cannot be written stops startup instead of the first request:
        ``OSError`` for a path, ``LogIntegrityError`` (naming the command that accepts it) for a log with records and no checkpoint."""
        from ..mission.integrity import LogIntegrityError  # noqa: PLC0415 - keep these out of the gateway's import path
        from ..mission.store import EventStore  # noqa: PLC0415

        try:
            sink = cls(EventStore(path))
            sink.ready()
        except LogIntegrityError as e:
            raise LogIntegrityError(f"{REFUSED}: {e}") from None
        return sink

    def ready(self) -> None:
        """Raise if a call could not be recorded now. The gateway asks before it runs one. A record that could not be written when its
        call had already acted is written first, so nothing runs until it is in the log."""
        with self._lock:
            while self._kept:
                self._append(self._kept[0])
                self._kept.pop(0)
            check = getattr(self._store, "check_writable", None)
            if check is not None:
                check()

    def keep(self, event: AuditEvent) -> None:
        """The call acted and its record could not be written: hold it for :meth:`ready`."""
        with self._lock:
            self._kept.append(event)

    def _append(self, event: AuditEvent) -> Any:
        return self._store.append(AUDIT_EVENT_TYPE, self._stream_id, event.as_record())

    def record(self, event: AuditEvent) -> str:
        return f"audit_{self._append(event).seq}"

    def events(self) -> list:
        return list(self._store.for_mission(self._stream_id))
