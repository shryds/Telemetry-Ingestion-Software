# S = 7402
import gzip
import json
import threading
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app import ingest
from app.db import SessionLocal
from app.main import app
from app.models import Cart, IngestConflict, Telemetry
from app.protocol import parse_batch

client = TestClient(app)
T0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 3_600_000


def ev(seq, temp=4.9, ts=None, version=1, boot=1):
    return {"schema_version": version, "seq": seq, "boot": boot, "ts": ts if ts is not None else T0 + seq * 10_000,
            "cabin_temp_c": temp, "door_open": False, "compressor_on": seq % 2 == 0, "soc_pct": 97.5}


def envelope(events, stream_id, cart_id="cart-001"):
    return {"cart_id": cart_id, "stream_id": str(stream_id), "events": events}


def post(env, compress=True):
    body = json.dumps(env).encode()
    headers = {"Content-Type": "application/json"}
    if compress:
        body, headers["Content-Encoding"] = gzip.compress(body), "gzip"
    return client.post("/v1/telemetry", content=body, headers=headers)


def statuses(r):
    return [x["status"] for x in r.json()["results"]]


def count(db, model=Telemetry):
    with Session(db) as s:
        return s.scalar(select(func.count()).select_from(model))


def cart(db, cart_id="cart-001"):
    with Session(db) as s:
        return s.get(Cart, cart_id)


@pytest.fixture
def stream():
    return uuid4()


def test_normal_ingestion_stores_events_and_cart_state(db, stream):
    r = post(envelope([ev(1), ev(2), ev(3, temp=5.2)], stream))
    assert r.status_code == 200
    assert statuses(r) == ["stored"] * 3
    assert count(db) == 3
    c = cart(db)
    assert (c.latest_stream_id, c.latest_seq, c.cabin_temp_c) == (stream, 3, 5.2)
    assert c.last_received_at is not None


def test_uncompressed_body_is_accepted(db, stream):
    assert statuses(post(envelope([ev(1)], stream), compress=False)) == ["stored"]


def test_duplicate_batch_is_acknowledged_without_new_rows(db, stream):
    env = envelope([ev(1), ev(2)], stream)
    post(env)
    r = post(env)
    assert r.status_code == 200 and statuses(r) == ["duplicate", "duplicate"]
    assert count(db) == 2


def test_old_replay_does_not_regress_latest_state_but_records_contact(db, stream):
    post(envelope([ev(1), ev(2), ev(3)], stream))
    post(envelope([ev(4), ev(5), ev(6, temp=6.1)], stream))
    before = cart(db)
    r = post(envelope([ev(1), ev(2), ev(3)], stream))
    assert statuses(r) == ["duplicate"] * 3
    after = cart(db)
    assert (after.latest_seq, after.cabin_temp_c) == (6, 6.1)
    assert after.last_received_at > before.last_received_at
    assert count(db) == 6


def test_out_of_order_batches_keep_newest_state(db, stream):
    assert statuses(post(envelope([ev(4), ev(5), ev(6, temp=6.6)], stream))) == ["stored"] * 3
    assert statuses(post(envelope([ev(1), ev(2), ev(3, temp=3.3)], stream))) == ["stored"] * 3
    c = cart(db)
    assert (c.latest_seq, c.cabin_temp_c) == (6, 6.6)
    assert count(db) == 6


def test_events_within_a_batch_may_arrive_unsorted(db, stream):
    r = post(envelope([ev(3), ev(1), ev(2)], stream))
    assert [x["seq"] for x in r.json()["results"]] == [3, 1, 2]
    assert statuses(r) == ["stored"] * 3
    assert cart(db).latest_seq == 3


def test_conflicting_payload_keeps_first_version_and_is_audited(db, stream):
    post(envelope([ev(1, temp=4.0)], stream))
    r = post(envelope([ev(1, temp=9.9)], stream))
    assert statuses(r) == ["conflict"]
    with Session(db) as s:
        assert s.scalar(select(Telemetry.cabin_temp_c)) == 4.0
        c = s.scalars(select(IngestConflict)).one()
        assert c.seq == 1 and c.stored_hash != c.incoming_hash and c.incoming["cabin_temp_c"] == 9.9


def test_in_batch_conflict_is_audited(db, stream):
    r = post(envelope([ev(1, temp=4.0), ev(1, temp=9.9)], stream))
    assert statuses(r) == ["stored", "conflict"]
    assert count(db, IngestConflict) == 1


def test_v1_retry_reencoded_as_v2_is_duplicate_not_conflict(db, stream):
    post(envelope([ev(1, version=1)], stream))
    assert statuses(post(envelope([ev(1, version=2)], stream))) == ["duplicate"]


def test_unsupported_and_invalid_events_do_not_block_valid_ones(db, stream):
    bad = ev(2) | {"soc_pct": 140}
    r = post(envelope([ev(1), bad, ev(3, version=7), ev(4)], stream))
    assert r.status_code == 200
    assert statuses(r) == ["stored", "invalid", "unsupported_version", "stored"]
    assert count(db) == 2


def test_batch_of_only_invalid_events_still_records_contact(db, stream):
    r = post(envelope([ev(1) | {"soc_pct": -3}], stream))
    assert statuses(r) == ["invalid"]
    c = cart(db)
    assert c.last_received_at is not None and c.latest_seq is None


def test_envelope_error_stores_nothing(db, stream):
    r = post(envelope([ev(1)], "not-a-uuid"))
    assert r.status_code == 422
    assert count(db) == 0 and count(db, Cart) == 0


@pytest.mark.parametrize("body,headers,code", [
    (b"\x1f\x8b garbage", {"Content-Encoding": "gzip"}, 400),
    (b"{}", {"Content-Encoding": "br"}, 415),
])
def test_body_errors(db, body, headers, code):
    assert client.post("/v1/telemetry", content=body, headers=headers).status_code == code


def test_failure_inside_transaction_rolls_back_and_returns_503(db, stream, monkeypatch):
    def fail(*args, **kwargs):
        raise OperationalError("UPDATE carts", {}, Exception("simulated failure after telemetry insert"))

    monkeypatch.setattr(ingest, "update_cart_state", fail)
    r = post(envelope([ev(1), ev(2)], stream))
    assert r.status_code == 503 and r.headers["Retry-After"] == "5"
    assert count(db) == 0, "telemetry inserted earlier in the transaction must be rolled back"

    monkeypatch.undo()
    r = post(envelope([ev(1), ev(2)], stream))
    assert statuses(r) == ["stored", "stored"], "after rollback the retry stores, not deduplicates"


def test_database_unreachable_returns_503(db, stream):
    dead = sessionmaker(create_engine("postgresql+psycopg://x:y@127.0.0.1:1/none", connect_args={"connect_timeout": 1}))

    def dead_session():
        with dead() as s:
            yield s

    app.dependency_overrides[ingest.get_session] = dead_session
    try:
        r = post(envelope([ev(1)], stream))
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 503
    assert count(db) == 0


def _run_concurrently(bodies):
    """Ingest each body in its own thread and transaction, released together by a barrier."""
    barrier = threading.Barrier(len(bodies))
    results, errors = [None] * len(bodies), []

    def worker(i, body):
        parsed = parse_batch(body, datetime.now(timezone.utc))
        try:
            with SessionLocal() as s, s.begin():
                s.connection()  # connect before the barrier so the inserts genuinely overlap
                barrier.wait()
                results[i] = ingest.store_batch(s, parsed)
        except Exception as exc:  # surfaced in the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i, b)) for i, b in enumerate(bodies)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    return results


def test_concurrent_identical_batches_store_each_event_exactly_once(db, stream):
    body = json.dumps(envelope([ev(i) for i in range(1, 101)], stream)).encode()
    results = _run_concurrently([body] * 8)
    stored_per_seq = {}
    for res in results:
        for r in res:
            stored_per_seq[r.seq] = stored_per_seq.get(r.seq, 0) + (r.status == "stored")
            assert r.status in ("stored", "duplicate")
    assert set(stored_per_seq.values()) == {1}
    assert count(db) == 100
    assert cart(db).latest_seq == 100


def test_concurrent_overlapping_batches_in_opposite_order_all_succeed(db):
    # With the seq sort removed from store_batch, this raised DeadlockDetected in 2 of 5 runs during
    # development. It is timing-dependent, so the ordering invariant is also checked deterministically below.
    stream = uuid4()
    forward = json.dumps(envelope([ev(i) for i in range(1, 501)], stream)).encode()
    backward = json.dumps(envelope([ev(i) for i in range(500, 0, -1)], stream)).encode()
    results = _run_concurrently([forward, backward] * 2)
    assert sum(r.status == "stored" for res in results for r in res) == 500


def test_rows_reach_postgres_in_seq_order(db, stream):
    # Same lock order for every transaction is what prevents insert-vs-insert deadlocks.
    captured = []

    def capture(conn, cursor, statement, params, context, executemany):
        if statement.startswith("INSERT INTO telemetry"):
            captured.append([params[k] for k in sorted((k for k in params if k.startswith("seq_m")),
                                                       key=lambda k: int(k.removeprefix("seq_m")))])

    event.listen(db, "before_cursor_execute", capture)
    try:
        post(envelope([ev(5), ev(2), ev(9), ev(1)], stream))
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert captured == [[1, 2, 5, 9]]


def test_cross_batch_clock_gap_and_temperature_step_are_flagged(db, stream):
    post(envelope([ev(1, temp=3.64)], stream))
    post(envelope([ev(2, temp=38.51, ts=T0 + 20_000)], stream))         # 10 s later, +34.9 °C
    post(envelope([ev(3, temp=38.4, ts=T0 + 20_000 + 2_230_000)], stream))  # +2,230 s, consecutive seq
    with Session(db) as s:
        flags = dict(s.execute(select(Telemetry.seq, Telemetry.flags)).all())
    assert flags == {1: [], 2: ["suspect_step"], 3: ["ts_gap"]}


def test_gateway_storage_reset_switches_stream_only_for_newer_data(db, stream):
    post(envelope([ev(10)], stream))
    stale = uuid4()
    post(envelope([ev(1, ts=T0 - 3_600_000)], stale))   # new stream, older clock: not "latest"
    assert cart(db).latest_stream_id == stream
    fresh = uuid4()
    post(envelope([ev(1, ts=T0 + 3_600_000)], fresh))   # new stream, newer data: becomes latest
    c = cart(db)
    assert (c.latest_stream_id, c.latest_seq) == (fresh, 1)
    assert count(db) == 3, "seq 1 in different streams are distinct events"


def test_large_ack_is_gzipped(db, stream):
    r = post(envelope([ev(i) for i in range(1, 501)], stream))
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip"
    assert len(r.json()["results"]) == 500


def test_metrics_count_responses_and_event_statuses(db, stream):
    before = client.get("/v1/ingest/metrics").json()
    post(envelope([ev(1), ev(2)], stream))
    post(envelope([ev(1), ev(3) | {"soc_pct": 500}], stream))
    post(envelope([ev(1)], "bad-stream"))
    after = client.get("/v1/ingest/metrics").json()

    def delta(section, key):
        return after[section].get(key, 0) - before[section].get(key, 0)

    assert after["requests"] - before["requests"] == 3
    assert (delta("responses_by_status", "200"), delta("responses_by_status", "422")) == (2, 1)
    assert (delta("events_by_status", "stored"), delta("events_by_status", "duplicate"),
            delta("events_by_status", "invalid")) == (2, 1, 1)
    assert after["latency_ms"]["p50"] is not None
    assert sum(m["events"] for m in after["stored_per_minute"]) == 2


def test_overload_is_shed_with_503_and_nothing_stored(db, stream, monkeypatch):
    monkeypatch.setattr(ingest, "_inflight", threading.BoundedSemaphore(1))
    ingest._inflight.acquire()  # another request holds the only slot
    try:
        r = post(envelope([ev(1)], stream))
    finally:
        ingest._inflight.release()
    assert r.status_code == 503 and r.headers["Retry-After"] == "5" and "results" not in r.json()
    assert count(db) == 0
    assert statuses(post(envelope([ev(1)], stream))) == ["stored"], "admitted again once a slot is free"
    assert client.get("/v1/ingest/metrics").json()["shed_503"] >= 1


def ev3(seq, **over):
    return {"schema_version": 3, "seq": seq, "boot": 1, "ts": T0 + seq * 10_000, "cabin_temp_1_c": 4.9,
            "cabin_temp_2_c": 5.2, "door_open": False, "compressor_state": 2, "fan_state": 1, "soc_pct": 88.5,
            "battery_v": 24.3, "battery_a": -11.8, "fault_bits": 0x0010, "gps_speed_kmh": 12.5} | over


def test_v3_event_is_stored_and_served_with_raw_can_values(db, stream):
    r = post(envelope([ev3(1), ev3(2, fan_state=3, cabin_temp_2_c=None)], stream))
    assert statuses(r) == ["stored", "stored"]
    c = cart(db)
    assert (c.cabin_temp_c, c.cabin_temp_2_c, c.compressor_state, c.fan_state, c.fault_bits) == (4.9, None, 2, 3, 0x0010)
    assert c.compressor_on is None
    latest = client.get("/v1/carts/cart-001/latest").json()
    assert latest["fan_state"] == 3 and latest["compressor_state"] == 2 and latest["compressor_on"] is None
    assert latest["gps_speed_kmh"] == 12.5 and latest["cabin_temp_2_c"] is None
    summary = client.get("/v1/carts/cart-001").json()
    assert summary["fan_state"] == 3 and summary["fault_bits"] == 0x0010


def test_v3_retry_is_duplicate_and_changed_state_is_conflict(db, stream):
    post(envelope([ev3(1)], stream))
    assert statuses(post(envelope([ev3(1)], stream))) == ["duplicate"]
    assert statuses(post(envelope([ev3(1, compressor_state=3)], stream))) == ["conflict"]
    with Session(db) as s:
        assert s.scalar(select(Telemetry.compressor_state)) == 2


def test_v3_event_with_no_frames_is_stored_as_nulls(db, stream):
    r = post(envelope([{"schema_version": 3, "seq": 1, "boot": 1, "ts": T0}], stream))
    assert statuses(r) == ["stored"]
    with Session(db) as s:
        row = s.scalars(select(Telemetry)).one()
    assert (row.cabin_temp_c, row.door_open, row.soc_pct, row.compressor_state) == (None, None, None, None)
