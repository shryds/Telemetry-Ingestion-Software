# S = 7402
"""Device-to-cloud telemetry protocol. Specification and examples: docs/protocol.md."""
import gzip
import hashlib
import json
import zlib
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_EVENTS_PER_BATCH = 500
MAX_BODY_BYTES = 1_000_000
CLOCK_TOLERANCE = timedelta(minutes=5)
# A device timestamp before this means the RTC was never set (e.g. 1970 after a cold boot).
CLOCK_VALID_FROM = datetime(2024, 1, 1, tzinfo=timezone.utc)
TS_GAP_FACTOR = 3

CartId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")]
# Limits are the sensor's representable range, not the 2–8 °C spec: an implausible but
# representable reading (cart 30's 44 °C) is stored and flagged later, never rejected here.
Temp = Annotated[float, Field(ge=-50, le=100, allow_inf_nan=False)]
Pct = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]


class _Wire(BaseModel):
    # strict: JSON true is not accepted as 1, "5.0" is not accepted as a float.
    model_config = ConfigDict(strict=True, extra="forbid")


class EventV1(_Wire):
    """The six signals present in the supplied dataset."""

    schema_version: Literal[1]
    seq: int = Field(ge=1)
    boot: int = Field(ge=0)
    ts: int = Field(ge=0, description="Device time, Unix epoch milliseconds")
    cabin_temp_c: Temp
    door_open: bool
    compressor_on: bool
    soc_pct: Pct


class EventV2(_Wire):
    """Production record. Optional fields are omitted when the hardware does not provide them."""

    schema_version: Literal[2]
    seq: int = Field(ge=1)
    boot: int = Field(ge=0)
    ts: int = Field(ge=0)
    cabin_temp_c: Temp | None = Field(description="null when the sensor read failed; never substituted")
    door_open: bool
    compressor_on: bool
    soc_pct: Pct
    probe_temp_c: Temp | None = None
    ambient_temp_c: Temp | None = None
    battery_v: float | None = Field(None, ge=0, le=100, allow_inf_nan=False)
    battery_a: float | None = Field(None, ge=-500, le=500, allow_inf_nan=False)
    lat: float | None = Field(None, ge=-90, le=90, allow_inf_nan=False)
    lon: float | None = Field(None, ge=-180, le=180, allow_inf_nan=False)
    rssi_dbm: int | None = Field(None, ge=-150, le=0)
    delivery_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    fault_codes: list[Annotated[str, Field(pattern=r"^[A-Z0-9_]{1,16}$")]] = Field(default_factory=list, max_length=16)


SCHEMAS: dict[int, type[_Wire]] = {1: EventV1, 2: EventV2}


class BatchEnvelope(_Wire):
    cart_id: CartId
    stream_id: UUID
    sent_at: int | None = Field(None, ge=0, description="Device time at send, epoch ms; used to estimate clock offset")
    sample_interval_s: int = Field(10, ge=1, le=3600)
    events: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_EVENTS_PER_BATCH)


class EventStatus(StrEnum):
    STORED = "stored"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"
    INVALID = "invalid"
    UNSUPPORTED_VERSION = "unsupported_version"


# The device may delete an event from its outbox only for these statuses. Anything else,
# including any non-2xx response or a lost response, means "keep it and retry later".
FINAL_STATUSES = frozenset({EventStatus.STORED, EventStatus.DUPLICATE, EventStatus.CONFLICT, EventStatus.INVALID})

MEASUREMENTS = ("cabin_temp_c", "door_open", "compressor_on", "soc_pct", "probe_temp_c", "ambient_temp_c",
                "battery_v", "battery_a", "lat", "lon", "rssi_dbm", "delivery_id", "fault_codes")


class TelemetryEvent(BaseModel):
    """Version-independent form of an accepted event, as persisted."""

    cart_id: str
    stream_id: UUID
    seq: int
    boot: int
    schema_version: int
    device_ts: datetime
    received_at: datetime
    clock_offset_ms: int | None
    cabin_temp_c: float | None
    door_open: bool
    compressor_on: bool
    soc_pct: float
    probe_temp_c: float | None = None
    ambient_temp_c: float | None = None
    battery_v: float | None = None
    battery_a: float | None = None
    lat: float | None = None
    lon: float | None = None
    rssi_dbm: int | None = None
    delivery_id: str | None = None
    fault_codes: list[str] = []
    flags: list[str] = []
    payload_hash: str

    @property
    def event_id(self) -> str:
        return f"{self.cart_id}/{self.stream_id}/{self.seq}"


class EventResult(BaseModel):
    index: int
    seq: int | None = None
    status: EventStatus
    detail: str | None = None


class BatchAck(BaseModel):
    cart_id: str
    stream_id: UUID
    received_at: datetime
    results: list[EventResult]


class BatchError(Exception):
    def __init__(self, status_code: int, detail: Any):
        self.status_code = status_code
        self.detail = detail


class ParsedBatch(BaseModel):
    envelope: BatchEnvelope
    events: list[TelemetryEvent]
    # Results decided during parsing (invalid, unsupported, in-batch duplicates and conflicts).
    results: list[EventResult]


def decode_body(body: bytes, content_encoding: str | None) -> bytes:
    encoding = (content_encoding or "identity").strip().lower()
    if encoding == "identity":
        if len(body) > MAX_BODY_BYTES:
            raise BatchError(413, f"body exceeds {MAX_BODY_BYTES} bytes")
        return body
    if encoding != "gzip":
        raise BatchError(415, f"unsupported content-encoding: {encoding}")
    # Decompress incrementally so a small gzip bomb cannot expand past the limit in memory.
    d = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(body, MAX_BODY_BYTES + 1)
    except zlib.error:
        raise BatchError(400, "malformed gzip body")
    if len(out) > MAX_BODY_BYTES or d.unconsumed_tail:
        raise BatchError(413, f"decompressed body exceeds {MAX_BODY_BYTES} bytes")
    if not d.eof:
        raise BatchError(400, "truncated gzip body")
    return out


def payload_hash(event: _Wire) -> str:
    """Hash of what the device measured, independent of schema version and JSON formatting.

    A v1 event and a v2 event with the same values and absent optional fields hash equal, so a
    retry re-encoded after a firmware upgrade is a duplicate, not a conflict.
    """
    data = event.model_dump()
    canonical = {k: data.get(k) for k in ("boot", "ts", *MEASUREMENTS)}
    canonical["fault_codes"] = canonical["fault_codes"] or []
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _strict_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _from_ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _clock_flags(events: list[TelemetryEvent], interval_s: int, received_at: datetime) -> None:
    """Flag clock problems visible inside one batch. Flags never cause rejection."""
    for e in events:
        if e.device_ts < CLOCK_VALID_FROM:
            e.flags.append("clock_unset")
        elif e.device_ts > received_at + CLOCK_TOLERANCE:
            e.flags.append("clock_ahead")
        if e.clock_offset_ms is not None and abs(e.clock_offset_ms) > CLOCK_TOLERANCE.total_seconds() * 1000:
            e.flags.append("clock_skew")

    ordered = sorted(events, key=lambda e: e.seq)
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.boot != prev.boot:
            continue  # a reboot legitimately breaks timestamp continuity
        dt = (cur.device_ts - prev.device_ts).total_seconds()
        if dt < 0:
            cur.flags.append("ts_regression")
        elif cur.seq == prev.seq + 1 and dt > TS_GAP_FACTOR * interval_s:
            # Consecutive sequence numbers prove no sample was lost, so a large time gap is a
            # clock jump or a sampling pause (cart 36 in the supplied dataset).
            cur.flags.append("ts_gap")


def parse_batch(body: bytes, received_at: datetime) -> ParsedBatch:
    """Validate a batch. Envelope errors raise BatchError; event errors are reported per event."""
    try:
        envelope = BatchEnvelope.model_validate_json(body)
    except ValidationError as exc:
        raise BatchError(422, exc.errors(include_url=False, include_context=False, include_input=False))

    offset_ms = _epoch_ms(received_at) - envelope.sent_at if envelope.sent_at is not None else None
    results: list[EventResult] = []
    events: list[TelemetryEvent] = []
    seen: dict[int, str] = {}

    for index, raw in enumerate(envelope.events):
        seq = _strict_int(raw.get("seq"))
        version = raw.get("schema_version")
        schema = SCHEMAS.get(_strict_int(version))
        if schema is None:
            results.append(EventResult(index=index, seq=seq, status=EventStatus.UNSUPPORTED_VERSION,
                                       detail=f"schema_version {version!r} not in {sorted(SCHEMAS)}"))
            continue
        try:
            wire = schema.model_validate(raw)
        except ValidationError as exc:
            detail = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            results.append(EventResult(index=index, seq=seq, status=EventStatus.INVALID, detail=detail))
            continue

        digest = payload_hash(wire)
        if wire.seq in seen:
            status = EventStatus.DUPLICATE if seen[wire.seq] == digest else EventStatus.CONFLICT
            results.append(EventResult(index=index, seq=wire.seq, status=status, detail="repeated within batch"))
            continue
        seen[wire.seq] = digest

        data = wire.model_dump(exclude={"ts"})
        events.append(TelemetryEvent(
            **data, cart_id=envelope.cart_id, stream_id=envelope.stream_id,
            device_ts=_from_ms(wire.ts), received_at=received_at, clock_offset_ms=offset_ms, payload_hash=digest,
        ))

    _clock_flags(events, envelope.sample_interval_s, received_at)
    return ParsedBatch(envelope=envelope, events=events, results=results)


def encode_batch(envelope: dict, compress: bool = True) -> tuple[bytes, dict[str, str]]:
    """Device-side encoding: compact JSON, optionally gzipped. Returns body and headers."""
    body = json.dumps(envelope, separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json"}
    if compress:
        body = gzip.compress(body, mtime=0)
        headers["Content-Encoding"] = "gzip"
    return body, headers
