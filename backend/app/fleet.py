# S = 7402
"""Fleet monitoring API.

Two clocks are kept apart throughout: device_ts (when the cart took the reading, per its own
clock) and received_at (when the server stored it). Connectivity is always judged on server
time, because a cart's clock can be wrong (docs/dataset_findings.md, D2).
"""
import base64
import json
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Integer, case, cast, func, literal, or_, select, text, tuple_
from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal
from .models import Cart, Telemetry
from .quality import CONTEXT, Reading, excursions, excursions_in_window

router = APIRouter(prefix="/v1", tags=["fleet"])

MAX_RANGE = timedelta(days=7)
DEFAULT_RANGE = timedelta(hours=6)
STUCK_WINDOW = 30

ConnectivityStatus = Literal["online", "delayed", "offline"]
TempStatus = Literal["in_range", "out_of_range", "unknown"]
BatteryLevel = Literal["ok", "low", "critical", "unknown"]


def get_session():
    with SessionLocal() as session:
        yield session


# --- response models ------------------------------------------------------------------------

class Connectivity(BaseModel):
    status: ConnectivityStatus
    last_received_at: datetime
    seconds_since_contact: int
    latest_event_at: datetime | None
    data_lag_s: int | None  # received - device time of the latest reading; large after an outage backlog


class Battery(BaseModel):
    soc_pct: float | None
    level: BatteryLevel


class CartSummary(BaseModel):
    cart_id: str
    connectivity: Connectivity
    cabin_temp_c: float | None
    temp_status: TempStatus
    door_open: bool | None
    compressor_on: bool | None
    cabin_temp_2_c: float | None = None
    compressor_state: int | None = None
    fan_state: int | None = None
    fault_bits: int | None = None
    battery: Battery
    latest_flags: list[str]


class CartPage(BaseModel):
    items: list[CartSummary]
    total: int
    limit: int
    offset: int


class Excursion(BaseModel):
    kind: Literal["above", "below"]
    start: datetime
    end: datetime
    samples: int
    duration_s: int
    min_c: float
    max_c: float
    classification: Literal["credible", "suspect"]


class SensorHealth(BaseModel):
    stuck: bool
    identical_recent_samples: int


class BatteryDetail(Battery):
    drain_pct_per_h: float | None
    hours_to_empty: float | None


class CartDetail(CartSummary):
    first_seen_at: datetime
    latest_stream_id: UUID | None
    latest_seq: int | None
    battery: BatteryDetail
    sensor: SensorHealth
    current_excursion: Excursion | None


class TelemetryPoint(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    stream_id: UUID
    seq: int
    boot: int
    schema_version: int
    device_ts: datetime
    received_at: datetime
    cabin_temp_c: float | None
    door_open: bool | None
    compressor_on: bool | None
    soc_pct: float | None
    cabin_temp_2_c: float | None = None
    compressor_state: int | None = None
    fan_state: int | None = None
    fault_bits: int | None = None
    probe_temp_c: float | None = None
    ambient_temp_c: float | None = None
    battery_v: float | None = None
    battery_a: float | None = None
    lat: float | None = None
    lon: float | None = None
    gps_speed_kmh: float | None = None
    rssi_dbm: int | None = None
    delivery_id: str | None = None
    flags: list[str]


class TelemetryPage(BaseModel):
    items: list[TelemetryPoint]
    next_cursor: str | None


class SeriesBucket(BaseModel):
    bucket_start: datetime
    samples: int
    temp_min_c: float | None
    temp_avg_c: float | None
    temp_max_c: float | None
    soc_min_pct: float | None
    door_open_samples: int
    compressor_duty: float | None
    flagged_samples: int


class FleetOverview(BaseModel):
    generated_at: datetime
    total_carts: int
    connectivity: dict[ConnectivityStatus, int]
    temperature: dict[str, int]
    battery: dict[BatteryLevel, int]
    sensor_stuck: int
    events_received_last_5_min: int
    events_received_last_hour: int


class StatusCount(BaseModel):
    counts: dict[str, int]
    carts: list[CartSummary]


# --- shared expressions ---------------------------------------------------------------------

def _exprs(now: datetime):
    age = func.extract("epoch", literal(now) - Cart.last_received_at)
    connectivity = case((age <= settings.online_within_s, "online"),
                        (age <= settings.offline_after_s, "delayed"), else_="offline")
    temp = case((Cart.cabin_temp_c.is_(None), "unknown"),
                (or_(Cart.cabin_temp_c < settings.spec_min_c, Cart.cabin_temp_c > settings.spec_max_c), "out_of_range"),
                else_="in_range")
    battery = case((Cart.soc_pct.is_(None), "unknown"), (Cart.soc_pct < settings.critical_battery_pct, "critical"),
                   (Cart.soc_pct < settings.low_battery_pct, "low"), else_="ok")
    return connectivity, temp, battery


def _summary(c: Cart, now: datetime, connectivity: str, temp: str, battery: str) -> dict:
    lag = int((c.latest_received_at - c.latest_device_ts).total_seconds()) if c.latest_device_ts else None
    return {
        "cart_id": c.cart_id,
        "connectivity": {"status": connectivity, "last_received_at": c.last_received_at,
                         "seconds_since_contact": int((now - c.last_received_at).total_seconds()),
                         "latest_event_at": c.latest_device_ts, "data_lag_s": lag},
        "cabin_temp_c": c.cabin_temp_c, "temp_status": temp, "door_open": c.door_open,
        "compressor_on": c.compressor_on, "cabin_temp_2_c": c.cabin_temp_2_c, "compressor_state": c.compressor_state,
        "fan_state": c.fan_state, "fault_bits": c.fault_bits, "battery": {"soc_pct": c.soc_pct, "level": battery},
        "latest_flags": c.latest_flags or [],
    }


def _cart_or_404(session: Session, cart_id: str) -> Cart:
    cart = session.get(Cart, cart_id)
    if cart is None:
        raise HTTPException(404, f"cart {cart_id!r} not found")
    return cart


def _range(cart: Cart, from_: datetime | None, to: datetime | None) -> tuple[datetime, datetime]:
    """Default window: the 6 h of device time up to the cart's latest reading."""
    end = to or (cart.latest_device_ts + timedelta(microseconds=1) if cart.latest_device_ts else datetime.now(timezone.utc))
    start = from_ or end - DEFAULT_RANGE
    if start.tzinfo is None or end.tzinfo is None:
        raise HTTPException(400, "from/to must include a timezone, e.g. 2026-12-01T10:00:00Z")
    if start >= end:
        raise HTTPException(400, "from must be before to")
    if end - start > MAX_RANGE:
        raise HTTPException(400, f"range exceeds {MAX_RANGE.days} days")
    return start, end


def _readings(session: Session, cart_id: str, start: datetime, end: datetime) -> list[Reading]:
    rows = session.execute(
        select(Telemetry.device_ts, Telemetry.cabin_temp_c, Telemetry.flags)
        .where(Telemetry.cart_id == cart_id, Telemetry.device_ts >= start, Telemetry.device_ts < end)
        .order_by(Telemetry.device_ts, Telemetry.seq)
    ).all()
    return [Reading(*r) for r in rows]


def stuck_carts(session: Session, cart_ids: list[str] | None = None) -> dict[str, int]:
    """Per cart, the length of the unbroken run of identical readings ending at the latest one (max 30)."""
    sql = text("""
        SELECT c.cart_id, ARRAY(
            SELECT cabin_temp_c FROM telemetry t WHERE t.cart_id = c.cart_id
            ORDER BY device_ts DESC, seq DESC LIMIT :n) AS recent
        FROM carts c WHERE CAST(:ids AS text[]) IS NULL OR c.cart_id = ANY(:ids)
    """)
    runs = {}
    for cart_id, recent in session.execute(sql, {"n": STUCK_WINDOW, "ids": cart_ids}):
        n = 0
        while n < len(recent) and recent[n] is not None and recent[n] == recent[0]:
            n += 1
        runs[cart_id] = n
    return runs


def current_excursion(session: Session, cart: Cart) -> dict | None:
    """The out-of-range episode the latest reading belongs to, classified using up to 24 h of history."""
    if cart.cabin_temp_c is None or settings.spec_min_c <= cart.cabin_temp_c <= settings.spec_max_c:
        return None
    end = cart.latest_device_ts + timedelta(microseconds=1)
    eps = excursions(_readings(session, cart.cart_id, end - timedelta(hours=24), end),
                     settings.spec_min_c, settings.spec_max_c)
    return eps[-1] if eps and eps[-1]["end"] == cart.latest_device_ts else None


# --- endpoints ------------------------------------------------------------------------------

@router.get("/fleet/overview", response_model=FleetOverview)
def fleet_overview(session: Session = Depends(get_session)):
    now = datetime.now(timezone.utc)
    connectivity, temp, battery = _exprs(now)
    counts = {name: dict(session.execute(select(expr, func.count()).group_by(expr)).all())
              for name, expr in (("connectivity", connectivity), ("temp", temp), ("battery", battery))}

    temperature = {"in_range": counts["temp"].get("in_range", 0), "unknown": counts["temp"].get("unknown", 0),
                   "out_of_range_credible": 0, "out_of_range_suspect": 0}
    for cart in session.scalars(select(Cart).where(temp == "out_of_range")):
        ep = current_excursion(session, cart)
        key = "out_of_range_suspect" if ep and ep["classification"] == "suspect" else "out_of_range_credible"
        temperature[key] += 1

    received = lambda since: session.scalar(  # noqa: E731
        select(func.count()).select_from(Telemetry).where(Telemetry.received_at >= now - since))
    return FleetOverview(
        generated_at=now,
        total_carts=sum(counts["connectivity"].values()),
        connectivity={k: counts["connectivity"].get(k, 0) for k in ("online", "delayed", "offline")},
        temperature=temperature,
        battery={k: counts["battery"].get(k, 0) for k in ("ok", "low", "critical", "unknown")},
        sensor_stuck=sum(1 for n in stuck_carts(session).values() if n >= STUCK_WINDOW),
        events_received_last_5_min=received(timedelta(minutes=5)),
        events_received_last_hour=received(timedelta(hours=1)),
    )


@router.get("/carts", response_model=CartPage)
def list_carts(
    q: str | None = Query(None, max_length=32, description="cart_id substring"),
    status: ConnectivityStatus | None = None,
    temp_status: TempStatus | None = None,
    battery: BatteryLevel | None = None,
    sort: Literal["cart_id", "last_received_at", "cabin_temp_c", "soc_pct"] = "cart_id",
    order: Literal["asc", "desc"] = "asc",
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_session),
):
    now = datetime.now(timezone.utc)
    connectivity, temp, batt = _exprs(now)
    conds = []
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conds.append(Cart.cart_id.ilike(f"%{escaped}%"))
    for expr, value in ((connectivity, status), (temp, temp_status), (batt, battery)):
        if value:
            conds.append(expr == value)
    sort_col = getattr(Cart, sort)
    ordering = (sort_col.desc() if order == "desc" else sort_col.asc()).nulls_last()
    total = session.scalar(select(func.count()).select_from(Cart).where(*conds))
    rows = session.execute(select(Cart, connectivity, temp, batt).where(*conds)
                           .order_by(ordering, Cart.cart_id).limit(limit).offset(offset)).all()
    return CartPage(items=[_summary(c, now, *s) for c, *s in rows], total=total, limit=limit, offset=offset)


@router.get("/carts/{cart_id}", response_model=CartDetail)
def cart_detail(cart_id: str, session: Session = Depends(get_session)):
    now = datetime.now(timezone.utc)
    connectivity, temp, batt = _exprs(now)
    row = session.execute(select(Cart, connectivity, temp, batt).where(Cart.cart_id == cart_id)).one_or_none()
    if row is None:
        raise HTTPException(404, f"cart {cart_id!r} not found")
    cart, *statuses = row
    body = _summary(cart, now, *statuses)

    drain = hours_left = None
    if cart.latest_device_ts and cart.soc_pct is not None:
        earlier = session.execute(
            select(Telemetry.device_ts, Telemetry.soc_pct)
            .where(Telemetry.cart_id == cart_id, Telemetry.device_ts <= cart.latest_device_ts - timedelta(hours=1))
            .order_by(Telemetry.device_ts.desc()).limit(1)).first()
        if earlier:
            hours = (cart.latest_device_ts - earlier.device_ts).total_seconds() / 3600
            drain = round((earlier.soc_pct - cart.soc_pct) / hours, 3)
            hours_left = round(cart.soc_pct / drain, 1) if drain > 0 else None
    same = stuck_carts(session, [cart_id]).get(cart_id, 0)
    body["battery"] |= {"drain_pct_per_h": drain, "hours_to_empty": hours_left}
    return CartDetail(**body, first_seen_at=cart.first_seen_at, latest_stream_id=cart.latest_stream_id,
                      latest_seq=cart.latest_seq, sensor={"stuck": same >= STUCK_WINDOW, "identical_recent_samples": same},
                      current_excursion=current_excursion(session, cart))


@router.get("/carts/{cart_id}/latest", response_model=TelemetryPoint)
def latest_telemetry(cart_id: str, session: Session = Depends(get_session)):
    cart = _cart_or_404(session, cart_id)
    if cart.latest_seq is None:
        raise HTTPException(404, f"cart {cart_id!r} has no stored telemetry")
    return session.get(Telemetry, (cart_id, cart.latest_stream_id, cart.latest_seq))


def _encode_cursor(row: Telemetry, field: str) -> str:
    return base64.urlsafe_b64encode(json.dumps(
        [getattr(row, field).isoformat(), str(row.stream_id), row.seq]).encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, UUID, int]:
    try:
        ts, stream, seq = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return datetime.fromisoformat(ts), UUID(stream), int(seq)
    except (ValueError, TypeError):
        raise HTTPException(400, "invalid cursor")


@router.get("/carts/{cart_id}/telemetry", response_model=TelemetryPage)
def telemetry_history(
    cart_id: str,
    from_: datetime | None = Query(None, alias="from"),
    to: datetime | None = None,
    time_field: Literal["device_ts", "received_at"] = Query(
        "device_ts", description="filter and order by the cart's clock or the server's"),
    limit: int = Query(1000, ge=1, le=5000),
    cursor: str | None = None,
    session: Session = Depends(get_session),
):
    cart = _cart_or_404(session, cart_id)
    start, end = _range(cart, from_, to)
    ts_col = getattr(Telemetry, time_field)
    # Keyset pagination on (time, stream_id, seq): stable under concurrent inserts, unlike OFFSET.
    key = tuple_(ts_col, Telemetry.stream_id, Telemetry.seq)
    stmt = (select(Telemetry).where(Telemetry.cart_id == cart_id, ts_col >= start, ts_col < end)
            .order_by(ts_col, Telemetry.stream_id, Telemetry.seq).limit(limit + 1))
    if cursor:
        stmt = stmt.where(key > tuple_(*map(literal, _decode_cursor(cursor))))
    rows = session.scalars(stmt).all()
    next_cursor = _encode_cursor(rows[limit - 1], time_field) if len(rows) > limit else None
    return TelemetryPage(items=rows[:limit], next_cursor=next_cursor)


@router.get("/carts/{cart_id}/telemetry/series", response_model=list[SeriesBucket])
def telemetry_series(
    cart_id: str,
    from_: datetime | None = Query(None, alias="from"),
    to: datetime | None = None,
    bucket_s: int = Query(60, ge=10, le=86_400),
    session: Session = Depends(get_session),
):
    """Downsampled history for charts, by device time."""
    cart = _cart_or_404(session, cart_id)
    start, end = _range(cart, from_, to)
    if (end - start).total_seconds() / bucket_s > 5000:
        raise HTTPException(400, "too many buckets; increase bucket_s")
    bucket = func.date_bin(text(f"interval '{bucket_s} seconds'"), Telemetry.device_ts, literal(start))
    rows = session.execute(
        select(bucket.label("b"), func.count(), func.min(Telemetry.cabin_temp_c), func.avg(Telemetry.cabin_temp_c),
               func.max(Telemetry.cabin_temp_c), func.min(Telemetry.soc_pct),
               func.count().filter(Telemetry.door_open), func.avg(cast(Telemetry.compressor_on, Integer)),
               func.count().filter(func.cardinality(Telemetry.flags) > 0))
        .where(Telemetry.cart_id == cart_id, Telemetry.device_ts >= start, Telemetry.device_ts < end)
        .group_by("b").order_by("b")).all()
    return [SeriesBucket(bucket_start=b, samples=n, temp_min_c=lo, temp_avg_c=round(avg, 3) if avg is not None else None,
                         temp_max_c=hi, soc_min_pct=soc, door_open_samples=door, compressor_duty=round(duty, 3) if duty is not None else None,
                         flagged_samples=flagged)
            for b, n, lo, avg, hi, soc, door, duty, flagged in rows]


@router.get("/carts/{cart_id}/excursions", response_model=list[Excursion])
def cart_excursions(
    cart_id: str,
    from_: datetime | None = Query(None, alias="from"),
    to: datetime | None = None,
    classification: Literal["credible", "suspect"] | None = None,
    session: Session = Depends(get_session),
):
    cart = _cart_or_404(session, cart_id)
    start, end = _range(cart, from_, to)
    context = _readings(session, cart_id, start - CONTEXT, end + CONTEXT)
    eps = excursions_in_window(context, start, end, settings.spec_min_c, settings.spec_max_c)
    return [e for e in eps if classification is None or e["classification"] == classification]


def _status_list(session: Session, expr_index: int, keys: tuple[str, ...], exclude: str) -> StatusCount:
    now = datetime.now(timezone.utc)
    exprs = _exprs(now)
    expr = exprs[expr_index]
    counts = dict(session.execute(select(expr, func.count()).group_by(expr)).all())
    rows = session.execute(select(Cart, *exprs).where(expr != exclude).order_by(Cart.cart_id)).all()
    return StatusCount(counts={k: counts.get(k, 0) for k in keys}, carts=[_summary(c, now, *s) for c, *s in rows])


@router.get("/fleet/connectivity", response_model=StatusCount)
def fleet_connectivity(session: Session = Depends(get_session)):
    """Counts per status, and every cart that is not online."""
    return _status_list(session, 0, ("online", "delayed", "offline"), exclude="online")


@router.get("/fleet/battery", response_model=StatusCount)
def fleet_battery(session: Session = Depends(get_session)):
    """Counts per battery level, and every cart that is not ok."""
    return _status_list(session, 2, ("ok", "low", "critical", "unknown"), exclude="ok")
