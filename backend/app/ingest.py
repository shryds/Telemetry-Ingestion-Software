# S = 7402
"""Telemetry ingestion: POST /v1/telemetry.

Guarantee: a 200 response is sent only after the batch's transaction has committed. Every event
reported as stored or duplicate is durably in PostgreSQL at that point. Retries are safe because
the event identity (cart_id, stream_id, seq) is the primary key of event_registry, which is written
in the same transaction as telemetry and keeps identities after their telemetry rows are archived.
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal
from .metrics import ingest_metrics
from .models import Cart, EventRegistry, IngestConflict, Telemetry
from .protocol import (
    SCHEMAS, BatchAck, BatchEnvelope, BatchError, EventResult, EventStatus, ParsedBatch, TelemetryEvent, decode_body,
    pair_flags, parse_batch,
)

log = logging.getLogger(__name__)
router = APIRouter()
# Per-process admission limit. Past it, a request is refused at once with 503 + Retry-After instead
# of queueing: in the Stage 9 burst test, queueing pushed every request past the gateways' 30 s
# timeout, and the timed-out batches (already committed) were resent as duplicates, adding load.
_inflight = threading.BoundedSemaphore(settings.ingest_max_inflight)

LATEST_COLUMNS = ("latest_stream_id", "latest_seq", "latest_device_ts", "latest_received_at",
                  "cabin_temp_c", "door_open", "compressor_on", "soc_pct", "latest_flags",
                  "cabin_temp_2_c", "compressor_state", "fan_state", "fault_bits")


def _flag_against_stored_predecessor(session: Session, events: list[TelemetryEvent], interval_s: int) -> None:
    """Apply neighbour checks across the batch boundary, using the last stored event before the batch."""
    first = events[0]
    prev = session.execute(
        select(Telemetry.seq, Telemetry.boot, Telemetry.device_ts, Telemetry.cabin_temp_c)
        .where(Telemetry.cart_id == first.cart_id, Telemetry.stream_id == first.stream_id, Telemetry.seq < first.seq)
        .order_by(Telemetry.seq.desc()).limit(1)
    ).first()
    if prev:
        for flag in pair_flags(prev.seq, prev.boot, prev.device_ts, prev.cabin_temp_c, first, interval_s):
            if flag not in first.flags:
                first.flags.append(flag)


def update_cart_state(session: Session, cart_id: str, received_at: datetime, newest: TelemetryEvent | None) -> None:
    """Record contact and, if `newest` is newer than the stored latest reading, advance it.

    Runs as one INSERT .. ON CONFLICT DO UPDATE, so concurrent batches for the same cart serialise
    on the row lock and each sees the other's committed state. Newer means: same stream and higher
    seq, or (after a gateway storage reset) a different stream and a later device timestamp.
    A replayed old batch therefore never moves the latest reading backwards.
    """
    latest = dict.fromkeys(LATEST_COLUMNS)
    if newest:
        latest |= {"latest_stream_id": newest.stream_id, "latest_seq": newest.seq,
                   "latest_device_ts": newest.device_ts, "latest_received_at": newest.received_at,
                   "cabin_temp_c": newest.cabin_temp_c, "door_open": newest.door_open,
                   "compressor_on": newest.compressor_on, "soc_pct": newest.soc_pct, "latest_flags": newest.flags,
                   "cabin_temp_2_c": newest.cabin_temp_2_c, "compressor_state": newest.compressor_state,
                   "fan_state": newest.fan_state, "fault_bits": newest.fault_bits}

    stmt = insert(Cart).values(cart_id=cart_id, first_seen_at=received_at, last_received_at=received_at, **latest)
    new = stmt.excluded
    is_newer = and_(new.latest_seq.is_not(None), or_(
        Cart.latest_seq.is_(None),
        and_(Cart.latest_stream_id == new.latest_stream_id, new.latest_seq > Cart.latest_seq),
        and_(Cart.latest_stream_id != new.latest_stream_id, new.latest_device_ts > Cart.latest_device_ts),
    ))
    stmt = stmt.on_conflict_do_update(
        index_elements=[Cart.cart_id],
        set_={"last_received_at": func.greatest(Cart.last_received_at, new.last_received_at),
              **{c: case((is_newer, new[c]), else_=getattr(Cart, c)) for c in LATEST_COLUMNS}},
    )
    session.execute(stmt)


def store_batch(session: Session, parsed: ParsedBatch) -> list[EventResult]:
    """Persist a parsed batch inside the caller's transaction and return one result per event."""
    env = parsed.envelope
    results = list(parsed.results)
    # Insert in seq order: two concurrent batches with overlapping events then acquire their
    # key locks in the same order and cannot deadlock against each other.
    events = sorted(parsed.events, key=lambda e: e.seq)
    stored: set[int] = set()
    conflicts: list[tuple[TelemetryEvent, str | None]] = [(e, None) for e in parsed.conflicts]

    if events:
        _flag_against_stored_predecessor(session, events, env.sample_interval_s)
        # The registry claims identities. ON CONFLICT DO NOTHING waits for any other transaction
        # inserting the same key to commit or abort, so exactly one request ever claims an event.
        stored = set(session.scalars(
            insert(EventRegistry).values([
                {"cart_id": e.cart_id, "stream_id": e.stream_id, "seq": e.seq,
                 "payload_hash": bytes.fromhex(e.payload_hash), "first_received_at": e.received_at} for e in events])
            .on_conflict_do_nothing(index_elements=["cart_id", "stream_id", "seq"])
            .returning(EventRegistry.seq)
        ))
        if stored:
            # No ON CONFLICT here: a telemetry row without a registry row would be an inconsistency,
            # and failing (503, rollback) is better than silently choosing one of two payloads.
            session.execute(insert(Telemetry).values([e.model_dump() for e in events if e.seq in stored]))
        skipped = [e for e in events if e.seq not in stored]
        existing = {}
        if skipped:
            existing = {seq: h.hex() for seq, h in session.execute(
                select(EventRegistry.seq, EventRegistry.payload_hash).where(
                    EventRegistry.cart_id == env.cart_id, EventRegistry.stream_id == env.stream_id,
                    EventRegistry.seq.in_([e.seq for e in skipped]))
            ).all()}
        for e in events:
            if e.seq in stored:
                status = EventStatus.STORED
            elif existing.get(e.seq) == e.payload_hash:
                status = EventStatus.DUPLICATE
            else:
                status = EventStatus.CONFLICT
                conflicts.append((e, existing.get(e.seq)))
            results.append(EventResult(index=e.index, seq=e.seq, status=status))

    if conflicts:
        session.execute(insert(IngestConflict).values([
            {"cart_id": e.cart_id, "stream_id": e.stream_id, "seq": e.seq, "stored_hash": stored_hash,
             "incoming_hash": e.payload_hash, "incoming": e.model_dump(mode="json")}
            for e, stored_hash in conflicts]))
        log.warning("ingest conflicts", extra={"cart_id": env.cart_id, "stream_id": str(env.stream_id),
                                               "seqs": [e.seq for e, _ in conflicts]})

    newest = max((e for e in events if e.seq in stored), key=lambda e: e.seq, default=None)
    update_cart_state(session, env.cart_id, events[0].received_at if events else datetime.now(timezone.utc), newest)
    return sorted(results, key=lambda r: r.index)


async def _raw_body(request: Request) -> bytes:
    return await request.body()


def _request_schema() -> dict:
    # The body is read as raw bytes (it may be gzipped), so FastAPI cannot infer its schema.
    schema = BatchEnvelope.model_json_schema()
    schema["properties"]["events"]["items"] = {"oneOf": [m.model_json_schema() for m in SCHEMAS.values()]}
    return {"requestBody": {"required": True, "description": "JSON, optionally sent with Content-Encoding: gzip",
                            "content": {"application/json": {"schema": schema}}}}


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def get_session():
    with SessionLocal() as session:
        yield session


@router.post("/v1/telemetry", response_model=BatchAck, response_model_exclude_none=True,
             openapi_extra=_request_schema(),
             responses={400: {}, 413: {}, 415: {}, 422: {}, 503: {"description": "Storage unavailable or server overloaded; nothing stored, retry after Retry-After"}})
def ingest(body: bytes = Depends(_raw_body), content_encoding: str | None = Header(None),
           session: Session = Depends(get_session)):
    started = time.perf_counter()
    if not _inflight.acquire(blocking=False):
        ingest_metrics.record(503, started, shed=True)
        log.info("ingest shed", extra={"status": 503, "ms": _ms(started)})
        return JSONResponse({"detail": "overloaded, nothing stored, retry later"}, status_code=503,
                            headers={"Retry-After": "5"})
    try:
        return _ingest(body, content_encoding, session, started)
    finally:
        _inflight.release()


def _ingest(body: bytes, content_encoding: str | None, session: Session, started: float):
    received_at = datetime.now(timezone.utc)
    try:
        parsed = parse_batch(decode_body(body, content_encoding), received_at)
    except BatchError as exc:
        ingest_metrics.record(exc.status_code, started)
        log.info("ingest rejected", extra={"status": exc.status_code, "detail": str(exc.detail)[:200],
                                           "ms": _ms(started)})
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    try:
        with session.begin():
            results = store_batch(session, parsed)
    except DBAPIError:
        # The transaction rolled back, so nothing from this batch is stored. 503 tells the
        # device to keep every event and retry; retrying is safe because ingest is idempotent.
        log.exception("ingest failed, nothing stored", extra={
            "status": 503, "cart_id": parsed.envelope.cart_id, "stream_id": str(parsed.envelope.stream_id),
            "events": len(parsed.envelope.events), "ms": _ms(started)})
        ingest_metrics.record(503, started)
        return JSONResponse({"detail": "storage unavailable, retry later"}, status_code=503,
                            headers={"Retry-After": "5"})

    # Reached only after commit.
    statuses = [r.status for r in results]
    ingest_metrics.record(200, started, statuses)
    log.info("ingest committed", extra={
        "status": 200, "cart_id": parsed.envelope.cart_id, "stream_id": str(parsed.envelope.stream_id),
        "events": len(results), "ms": _ms(started),
        "counts": {s: statuses.count(s) for s in sorted(set(statuses))}})
    return BatchAck(cart_id=parsed.envelope.cart_id, stream_id=parsed.envelope.stream_id,
                    received_at=received_at, results=results)


@router.get("/v1/ingest/metrics", tags=["ingestion"])
def metrics(session: Session = Depends(get_session)):
    """Ingestion counters for this API process, plus events stored per minute (last 15 min) from PostgreSQL."""
    now = datetime.now(timezone.utc)
    minute = func.date_trunc("minute", Telemetry.received_at)
    per_minute = session.execute(
        select(minute, func.count()).where(Telemetry.received_at >= now - timedelta(minutes=15))
        .group_by(minute).order_by(minute)).all()
    conflicts = session.scalar(select(func.count()).select_from(IngestConflict))
    return ingest_metrics.snapshot() | {
        "generated_at": now, "conflicts_recorded": conflicts,
        "stored_per_minute": [{"minute": m, "events": n} for m, n in per_minute],
    }
