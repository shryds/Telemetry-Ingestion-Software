# S = 7402
"""Global deduplication through event_registry (docs/database.md, "Event registry")."""
import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models import EventRegistry, IngestConflict, Telemetry
from app.protocol import parse_batch
from tests.conftest import BACKEND
from tests.test_ingest import T0, _run_concurrently, count, envelope, ev, post, statuses
from tools.check_registry import check


@pytest.fixture
def stream():
    return uuid4()


def registry_hash(db, stream, seq):
    with Session(db) as s:
        return s.scalar(select(EventRegistry.payload_hash).where(EventRegistry.stream_id == stream, EventRegistry.seq == seq))


def consistent(db):
    with db.connect() as conn:
        return check(conn)


def test_new_event_writes_registry_and_telemetry_together(db, stream):
    assert statuses(post(envelope([ev(1), ev(2)], stream))) == ["stored", "stored"]
    assert count(db) == count(db, EventRegistry) == 2
    assert len(registry_hash(db, stream, 1)) == 32
    assert consistent(db)["consistent"]


def test_identical_duplicate_is_acknowledged_without_new_rows(db, stream):
    post(envelope([ev(1)], stream))
    assert statuses(post(envelope([ev(1)], stream))) == ["duplicate"]
    assert count(db) == count(db, EventRegistry) == 1


def test_lost_ack_after_commit_retry_is_duplicate(db, stream):
    body = envelope([ev(i) for i in range(1, 7)], stream)
    first = post(body)  # the gateway never sees this response
    assert first.status_code == 200
    assert statuses(post(body)) == ["duplicate"] * 6
    assert count(db) == 6


@pytest.mark.parametrize("change", [{"temp": 9.9}, {"ts": T0 + 5}, {"boot": 2}])
def test_same_identity_different_payload_or_timestamp_is_conflict(db, stream, change):
    post(envelope([ev(1)], stream))
    assert statuses(post(envelope([ev(1, **change)], stream))) == ["conflict"]
    with Session(db) as s:
        row = s.scalars(select(Telemetry)).one()
        assert (row.cabin_temp_c, row.boot) == (4.9, 1), "the original is preserved"
        assert s.scalar(select(func.count()).select_from(IngestConflict)) == 1


def test_same_identity_on_a_different_day_is_caught_without_relying_on_telemetry_keys(db, stream):
    # Under time partitioning these two copies would land in different partitions, where a
    # telemetry primary key could not see both. The registry key has no timestamp.
    post(envelope([ev(1, ts=T0)], stream))
    later = T0 + 30 * 86_400_000
    assert statuses(post(envelope([ev(1, ts=later)], stream))) == ["conflict"]
    assert count(db) == 1


def test_replay_after_removal_from_hot_storage_is_not_stored_again(db, stream):
    post(envelope([ev(i) for i in range(1, 11)], stream))
    with db.begin() as conn:  # what the archive job does after copying rows to S3
        conn.execute(text("DELETE FROM telemetry WHERE seq <= 5"))
    r = post(envelope([ev(i) for i in range(1, 11)] + [ev(3, temp=7.7)], stream))
    assert statuses(r) == ["duplicate"] * 10 + ["conflict"]
    assert count(db) == 5 and count(db, EventRegistry) == 10
    result = consistent(db)
    assert result["consistent"] and result["registry_only_archived"] == 5


def test_mixed_batch_of_new_duplicate_conflict_and_invalid(db, stream):
    post(envelope([ev(1), ev(2)], stream))
    r = post(envelope([ev(1), ev(2, temp=8.8), ev(3), ev(3), ev(4, temp=999), ev(5)], stream))
    assert statuses(r) == ["duplicate", "conflict", "stored", "duplicate", "invalid", "stored"]
    assert count(db) == count(db, EventRegistry) == 4


def test_failure_between_registry_and_telemetry_insert_leaves_neither(db, stream):
    def fail_on_telemetry_insert(conn, cursor, statement, *args):
        if statement.startswith("INSERT INTO telemetry"):
            raise OperationalError(statement, {}, Exception("simulated failure after the registry insert"))

    from app.db import engine
    event.listen(engine, "before_cursor_execute", fail_on_telemetry_insert)
    try:
        r = post(envelope([ev(1), ev(2)], stream))
    finally:
        event.remove(engine, "before_cursor_execute", fail_on_telemetry_insert)
    assert r.status_code == 503
    assert count(db) == count(db, EventRegistry) == 0, "the registry claim must roll back with telemetry"
    assert statuses(post(envelope([ev(1), ev(2)], stream))) == ["stored", "stored"]


def test_concurrent_duplicates_claim_each_identity_once(db, stream):
    body = json.dumps(envelope([ev(i) for i in range(1, 201)], stream)).encode()
    changed = json.dumps(envelope([ev(i, temp=6.6) for i in range(1, 201)], stream)).encode()
    results = _run_concurrently([body] * 6 + [changed] * 2)
    stored = [r.seq for res in results for r in res if r.status == "stored"]
    assert sorted(stored) == list(range(1, 201)), "each identity stored exactly once"
    assert count(db) == count(db, EventRegistry) == 200
    assert consistent(db)["consistent"]


def test_telemetry_row_without_registry_row_fails_loudly(db, stream):
    post(envelope([ev(1)], stream))
    with db.begin() as conn:
        conn.execute(text("DELETE FROM event_registry"))
    r = post(envelope([ev(1)], stream))
    assert r.status_code == 503, "an inconsistent identity is not silently re-registered"
    assert not consistent(db)["consistent"]


def test_migration_backfills_registry_from_existing_telemetry(db):
    cfg = Config(str(BACKEND / "alembic.ini"))
    rows = []
    for k in range(3):
        parsed = parse_batch(json.dumps(envelope([ev(i) for i in range(1, 51)], uuid4(), f"cart-{k}")).encode(),
                             datetime.now(timezone.utc))
        rows += [e.model_dump() for e in parsed.events]
    command.downgrade(cfg, "0003")
    try:
        with Session(db) as s, s.begin():
            s.execute(Telemetry.__table__.insert(), rows)
        command.upgrade(cfg, "head")
    finally:
        command.upgrade(cfg, "head")
    result = consistent(db)
    assert result["telemetry_rows"] == result["registry_rows"] == 150 and result["consistent"]
    with Session(db) as s:
        t = s.scalars(select(Telemetry).limit(1)).one()
        assert registry_hash(db, t.stream_id, t.seq).hex() == t.payload_hash
        assert s.scalar(select(EventRegistry.first_received_at).where(EventRegistry.seq == t.seq,
                        EventRegistry.stream_id == t.stream_id)) == t.received_at


def test_consistency_check_detects_a_hash_mismatch(db, stream):
    post(envelope([ev(1)], stream))
    with db.begin() as conn:
        conn.execute(text("UPDATE event_registry SET payload_hash = sha256('x'::bytea)"))
    result = consistent(db)
    assert result["hash_mismatches"] == 1 and not result["consistent"]
