"""Durable continuation gate shared across providers and channels.

Use one stable business action key per follow-up, assigned by the host. Inject
Context extract_wait bound to an independent verifier and a trusted clock at
startup. Poll due() and call claim() immediately before governed execution.
A claim survives crashes. Reconcile ambiguous claims before any further work.
This gate never grants execution authority or initiates external actions.
"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime


def _stamp(t):
    if not isinstance(t, datetime) or t.tzinfo is None or t.utcoffset() is None:
        raise ValueError("aware timestamp required")
    return t.astimezone(UTC).isoformat(timespec="microseconds")


class WaitQueue:
    def __init__(self, path, extract_verified, *, clock=lambda: datetime.now(UTC)):
        self.path, self.extract, self.clock = path, extract_verified, clock
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS continuation_floor(
                tenant TEXT, action TEXT, deadline TEXT NOT NULL, source BLOB NOT NULL,
                claimed TEXT, PRIMARY KEY(tenant,action))""")

    def register(self, source: bytes):
        row = self.extract(source)
        deadline = _stamp(datetime.fromisoformat(row["not_before"]))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """INSERT INTO continuation_floor VALUES(?,?,?,?,NULL)
              ON CONFLICT(tenant,action) DO UPDATE SET
              deadline=excluded.deadline,source=excluded.source
              WHERE excluded.deadline > deadline AND claimed IS NULL""",
                (row["tenant"], row["action"], deadline, source),
            )

    def eligible(self, tenant, action, candidates):
        """Planning only. A later extension can invalidate an earlier choice."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT deadline FROM continuation_floor WHERE tenant=? AND action=? AND claimed IS NULL",
                (tenant, action),
            ).fetchone()
        return tuple(t for t in candidates if row and _stamp(t) >= row[0])

    def due(self, tenant):
        with closing(sqlite3.connect(self.path)) as db:
            return tuple(
                r[0]
                for r in db.execute(
                    "SELECT action FROM continuation_floor WHERE tenant=? AND deadline<=? AND claimed IS NULL ORDER BY deadline,action",
                    (tenant, _stamp(self.clock())),
                )
            )

    def claim(self, tenant, action):
        """Atomic single-use reservation. Recheck source and live time under lock."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT deadline,source FROM continuation_floor WHERE tenant=? AND action=? AND claimed IS NULL",
                (tenant, action),
            ).fetchone()
            if not row:
                return False
            proof = self.extract(row[1])
            if (
                proof["tenant"],
                proof["action"],
                _stamp(datetime.fromisoformat(proof["not_before"])),
            ) != (tenant, action, row[0]):
                raise ValueError("evidence mismatch")
            now = _stamp(self.clock())
            if now < row[0]:
                return False
            db.execute(
                "UPDATE continuation_floor SET claimed=? WHERE tenant=? AND action=?",
                (now, tenant, action),
            )
            return True

    def cancel(self, tenant, action):
        """Terminal cancellation by trusted host, including before registration.
        A false return requires reconciliation. An in-flight operation cannot be recalled.
        """
        with closing(sqlite3.connect(self.path)) as db, db:
            return (
                db.execute(
                    """INSERT INTO continuation_floor VALUES(?,?,'',X'','cancelled')
                ON CONFLICT(tenant,action) DO UPDATE SET claimed='cancelled'
                WHERE claimed IS NULL""",
                    (tenant, action),
                ).rowcount
                == 1
            )

    def supersede(self, previous: bytes, replacement: bytes):
        """Trusted host only. Authenticate explicit replacement separately from
        routine extensions. Reject stale callbacks and already consumed actions.
        """
        proof = self.extract(replacement)
        deadline = _stamp(datetime.fromisoformat(proof["not_before"]))
        with closing(sqlite3.connect(self.path)) as db, db:
            return (
                db.execute(
                    """UPDATE continuation_floor SET source=?,deadline=?
                WHERE tenant=? AND action=? AND source=? AND claimed IS NULL""",
                    (replacement, deadline, proof["tenant"], proof["action"], previous),
                ).rowcount
                == 1
            )
