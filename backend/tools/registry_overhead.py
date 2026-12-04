# S = 7402
"""Ingestion cost with and without event_registry, same database, same batches, interleaved.

Run from backend/ with the API stopped or idle:  ../.venv/bin/python -m tools.registry_overhead
Uses the test database (<db>_test), never development data. "without" is the pre-registry insert
path (commit 37cb0ed): telemetry ON CONFLICT DO NOTHING, hashes read back from telemetry.
"""
import json
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import ingest
from app.config import settings
from app.models import Telemetry
from app.protocol import EventStatus, parse_batch

OUT = Path(__file__).resolve().parents[2] / "docs" / "measurements" / "registry_overhead.json"
BATCHES, EVENTS = 1500, 6


def store_without_registry(session, parsed):
    env, events = parsed.envelope, sorted(parsed.events, key=lambda e: e.seq)
    ingest._flag_against_stored_predecessor(session, events, env.sample_interval_s)
    stored = set(session.scalars(insert(Telemetry).values([e.model_dump() for e in events])
                                 .on_conflict_do_nothing(index_elements=["cart_id", "stream_id", "seq"])
                                 .returning(Telemetry.seq)))
    skipped = [e.seq for e in events if e.seq not in stored]
    existing = dict(session.execute(select(Telemetry.seq, Telemetry.payload_hash).where(
        Telemetry.cart_id == env.cart_id, Telemetry.stream_id == env.stream_id, Telemetry.seq.in_(skipped))).all()) if skipped else {}
    statuses = [EventStatus.STORED if e.seq in stored else
                EventStatus.DUPLICATE if existing.get(e.seq) == e.payload_hash else EventStatus.CONFLICT for e in events]
    newest = max((e for e in events if e.seq in stored), key=lambda e: e.seq, default=None)
    ingest.update_cart_state(session, env.cart_id, events[0].received_at, newest)
    return statuses


def body(cart, stream, k):
    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 3_600_000
    return json.dumps({"cart_id": cart, "stream_id": str(stream), "events": [
        {"schema_version": 2, "seq": k * EVENTS + i + 1, "boot": 1, "ts": t0 + (k * EVENTS + i) * 10_000,
         "cabin_temp_c": 4.5 + i * 0.1, "door_open": False, "compressor_on": i % 2 == 0, "soc_pct": 90.0,
         "battery_v": 51.2, "lat": 12.97, "lon": 77.59, "rssi_dbm": -85} for i in range(EVENTS)]}).encode()


def timed(engine, fn, raw):
    parsed = parse_batch(raw, datetime.now(timezone.utc))
    start = time.perf_counter()
    with Session(engine) as s, s.begin():
        fn(s, parsed)
    return (time.perf_counter() - start) * 1000


def stats(ms):
    q = statistics.quantiles(ms, n=100)
    return {"n": len(ms), "mean_ms": round(statistics.fmean(ms), 3), "p50_ms": round(q[49], 3),
            "p95_ms": round(q[94], 3), "p99_ms": round(q[98], 3), "batches_per_s_one_connection": round(1000 / statistics.fmean(ms), 1)}


def main():
    url = make_url(settings.database_url)
    engine = create_engine(url.set(database=f"{url.database}_test"))
    with engine.begin() as c:
        c.execute(text("TRUNCATE telemetry, event_registry, carts, ingest_conflicts RESTART IDENTITY"))
    paths = {"without_registry": store_without_registry, "with_registry": ingest.store_batch}
    streams = {name: (f"bench-{name[:4]}", uuid4()) for name in paths}
    new = {name: [] for name in paths}
    dup = {name: [] for name in paths}
    for k in range(BATCHES):
        order = list(paths) if k % 2 == 0 else list(paths)[::-1]
        for name in order:
            cart, stream = streams[name]
            raw = body(cart, stream, k)
            new[name].append(timed(engine, paths[name], raw))
            dup[name].append(timed(engine, paths[name], raw))
    with engine.connect() as c:
        sizes = dict(c.execute(text("SELECT 'telemetry', pg_total_relation_size('telemetry') UNION ALL "
                                    "SELECT 'event_registry', pg_total_relation_size('event_registry')")).all())
    result = {"S": 7402, "method": __doc__.strip().splitlines()[0], "batches": BATCHES, "events_per_batch": EVENTS,
              "measured_at": datetime.now(timezone.utc).isoformat(),
              "new_events": {k: stats(v) for k, v in new.items()},
              "duplicate_resend": {k: stats(v) for k, v in dup.items()},
              "relation_bytes_after": sizes}
    for kind in ("new_events", "duplicate_resend"):
        a, b = result[kind]["without_registry"]["mean_ms"], result[kind]["with_registry"]["mean_ms"]
        result[kind]["overhead_mean_pct"] = round((b - a) / a * 100, 1)
    OUT.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
