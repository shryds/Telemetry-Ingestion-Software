# S = 7402
"""Deliveries and their temperature records.

The supplied dataset has no delivery identifiers, so association is by time window: a delivery
is (cart_id, started_at, ended_at), and its record is that cart's telemetry with device_ts inside
the window. Windows use device time because that is when the goods experienced the temperature;
clock flags on the readings show when that time is untrustworthy. Deliveries created for
demonstration are stored with synthetic=true and every response carries that flag.
"""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import settings
from .fleet import Excursion, _readings, get_session
from .models import Cart, Delivery, Telemetry
from .quality import CONTEXT, delivery_verdict

router = APIRouter(prefix="/v1/deliveries", tags=["deliveries"])


class DeliveryCreate(BaseModel):
    cart_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")
    reference: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    started_at: datetime
    ended_at: datetime | None = None
    synthetic: bool = False

    @model_validator(mode="after")
    def _check(self):
        for ts in (self.started_at, self.ended_at):
            if ts is not None and ts.tzinfo is None:
                raise ValueError("timestamps must include a timezone")
        if self.ended_at is not None and self.ended_at <= self.started_at:
            raise ValueError("ended_at must be after started_at")
        return self


class DeliveryClose(BaseModel):
    ended_at: datetime


class DeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cart_id: str
    reference: str
    started_at: datetime
    ended_at: datetime | None
    synthetic: bool


class DeliveryPage(BaseModel):
    items: list[DeliveryOut]
    total: int
    limit: int
    offset: int


class Flatline(BaseModel):
    start: datetime
    end: datetime
    samples: int
    value_c: float


class Reading(BaseModel):
    device_ts: datetime
    received_at: datetime
    cabin_temp_c: float | None
    door_open: bool | None
    compressor_on: bool | None
    flags: list[str]


class TemperatureRecord(BaseModel):
    delivery: DeliveryOut
    window_start: datetime
    window_end: datetime
    open: bool
    spec_min_c: float
    spec_max_c: float
    verdict: Literal["excursion", "quality_suspect", "insufficient_data", "readings_in_range", "no_data"] = Field(
        description="Only 'excursion' is a finding about the goods. 'readings_in_range' means every available reading "
                    "was credible and in range with no gap over 5 min; it is not proof for unobserved time.")
    reasons: list[str]
    samples: int
    expected_samples: int
    coverage: float
    max_gap_s: int
    min_c: float | None
    max_c: float | None
    mean_c: float | None
    seconds_out_of_range: int
    excursions: list[Excursion]
    flatlines: list[Flatline]
    readings: list[Reading] | None = None


def _get(session: Session, delivery_id: int) -> Delivery:
    d = session.get(Delivery, delivery_id)
    if d is None:
        raise HTTPException(404, f"delivery {delivery_id} not found")
    return d


@router.post("", response_model=DeliveryOut, status_code=201)
def create_delivery(body: DeliveryCreate, session: Session = Depends(get_session)):
    if session.get(Cart, body.cart_id) is None:
        raise HTTPException(404, f"cart {body.cart_id!r} not found")
    d = Delivery(**body.model_dump())
    session.add(d)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(409, f"delivery reference {body.reference!r} already exists")
    return d


@router.patch("/{delivery_id}", response_model=DeliveryOut)
def close_delivery(delivery_id: int, body: DeliveryClose, session: Session = Depends(get_session)):
    d = _get(session, delivery_id)
    if body.ended_at.tzinfo is None or body.ended_at <= d.started_at:
        raise HTTPException(400, "ended_at must be timezone-aware and after started_at")
    if d.ended_at is not None:
        raise HTTPException(409, "delivery already closed")
    d.ended_at = body.ended_at
    session.commit()
    return d


@router.get("", response_model=DeliveryPage)
def list_deliveries(cart_id: str | None = None, synthetic: bool | None = None,
                    limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
                    session: Session = Depends(get_session)):
    conds = []
    if cart_id:
        conds.append(Delivery.cart_id == cart_id)
    if synthetic is not None:
        conds.append(Delivery.synthetic == synthetic)
    total = session.scalar(select(func.count()).select_from(Delivery).where(*conds))
    items = session.scalars(select(Delivery).where(*conds).order_by(Delivery.started_at.desc(), Delivery.id)
                            .limit(limit).offset(offset)).all()
    return DeliveryPage(items=items, total=total, limit=limit, offset=offset)


@router.get("/{delivery_id}", response_model=DeliveryOut)
def get_delivery(delivery_id: int, session: Session = Depends(get_session)):
    return _get(session, delivery_id)


@router.get("/{delivery_id}/temperature-record", response_model=TemperatureRecord)
def temperature_record(delivery_id: int, include_readings: bool = False, session: Session = Depends(get_session)):
    """Cold-chain record for one delivery. An open delivery is evaluated up to the cart's latest reading."""
    d = _get(session, delivery_id)
    cart = session.get(Cart, d.cart_id)
    end = d.ended_at or (cart.latest_device_ts if cart and cart.latest_device_ts else d.started_at)
    context = _readings(session, d.cart_id, d.started_at - CONTEXT, end + CONTEXT)
    summary = delivery_verdict(context, d.started_at, end, settings.spec_min_c, settings.spec_max_c)
    record = TemperatureRecord(delivery=d, window_start=d.started_at, window_end=end, open=d.ended_at is None,
                               spec_min_c=settings.spec_min_c, spec_max_c=settings.spec_max_c, **summary)
    if include_readings:
        record.readings = [Reading(**r) for r in session.execute(
            select(Telemetry.device_ts, Telemetry.received_at, Telemetry.cabin_temp_c, Telemetry.door_open,
                   Telemetry.compressor_on, Telemetry.flags)
            .where(Telemetry.cart_id == d.cart_id, Telemetry.device_ts >= d.started_at, Telemetry.device_ts < end)
            .order_by(Telemetry.device_ts, Telemetry.seq)).mappings()]
    return record
