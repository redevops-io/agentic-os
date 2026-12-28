"""PostgresEventStore against a real Postgres: a second store instance resumes what the first one wrote.

Runs when ``AGENTIC_OS_TEST_POSTGRES_DSN`` names a THROWAWAY server (see test_sql_log_integrity.py); the ``postgres`` job of tests.yml does."""
import os
import uuid

import pytest

from agentic_os.mission.event_backends import PostgresEventStore
from agentic_os.mission.store import MissionRepository

DSN = os.environ.get("AGENTIC_OS_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_OS_TEST_POSTGRES_DSN is not set")


@pytest.fixture
def dsn():
    import psycopg
    schema = f"t_{uuid.uuid4().hex}"
    with psycopg.connect(DSN, autocommit=True) as con:
        con.execute(f"CREATE SCHEMA {schema}")
    yield f"{DSN} options='-c search_path={schema}'"
    with psycopg.connect(DSN, autocommit=True) as con:
        con.execute(f"DROP SCHEMA {schema} CASCADE")


def test_postgres_backend_conformance(dsn):
    store = PostgresEventStore(dsn)
    seen = []
    store.subscribe(seen.append)
    a = store.append("A", "m1", {"n": 1})
    b = store.append("B", "m1", {"n": 2})
    store.append("C", "m2", {"n": 3})
    assert a.seq < b.seq                                # DB-assigned sequence
    assert [e.type for e in store.for_mission("m1")] == ["A", "B"]
    assert store.mission_ids() == ["m1", "m2"]
    assert [e.type for e in seen] == ["A", "B", "C"]
    store.close()


def test_two_instances_share_the_ledger_A_creates_B_resumes(dsn):
    # instance A (one "device") creates a mission
    a = PostgresEventStore(dsn)
    a.append("MissionOpened", "shared-mission", {"goal": "review repo"})
    a.append("StepDone", "shared-mission", {"step": 1})
    a.close()
    # instance B (another "device", same shared DSN) rehydrates it by fold — never saw A's memory
    b = PostgresEventStore(dsn)
    timeline = MissionRepository(b).timeline("shared-mission")
    assert [t["type"] for t in timeline] == ["MissionOpened", "StepDone"]
    b.close()
