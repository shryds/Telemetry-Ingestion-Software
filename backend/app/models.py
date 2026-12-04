# S = 7402
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, Double, Index, Integer, LargeBinary, SmallInteger, String, Text, Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class EventRegistry(Base):
    """Every event identity ever accepted, kept after its telemetry row is archived out of hot storage.

    The primary key is the authority for "stored" vs "duplicate" vs "conflict". It contains no
    timestamp, so it stays global if telemetry is partitioned by time. Retention: docs/database.md.
    """

    __tablename__ = "event_registry"

    cart_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stream_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payload_hash: Mapped[bytes] = mapped_column(LargeBinary)
    first_received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (CheckConstraint("octet_length(payload_hash) = 32", name="ck_event_registry_hash_len"),)


class Telemetry(Base):
    """One row per accepted event. Its primary key repeats the identity as a second safeguard."""

    __tablename__ = "telemetry"

    cart_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    stream_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    boot: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(SmallInteger)
    device_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    clock_offset_ms: Mapped[int | None] = mapped_column(BigInteger)
    cabin_temp_c: Mapped[float | None] = mapped_column(Double)
    door_open: Mapped[bool | None] = mapped_column(Boolean)
    compressor_on: Mapped[bool | None] = mapped_column(Boolean)
    soc_pct: Mapped[float | None] = mapped_column(Double)
    cabin_temp_2_c: Mapped[float | None] = mapped_column(Double)
    compressor_state: Mapped[int | None] = mapped_column(SmallInteger)
    fan_state: Mapped[int | None] = mapped_column(SmallInteger)
    fault_bits: Mapped[int | None] = mapped_column(Integer)
    gps_speed_kmh: Mapped[float | None] = mapped_column(Double)
    probe_temp_c: Mapped[float | None] = mapped_column(Double)
    ambient_temp_c: Mapped[float | None] = mapped_column(Double)
    battery_v: Mapped[float | None] = mapped_column(Double)
    battery_a: Mapped[float | None] = mapped_column(Double)
    lat: Mapped[float | None] = mapped_column(Double)
    lon: Mapped[float | None] = mapped_column(Double)
    rssi_dbm: Mapped[int | None] = mapped_column(SmallInteger)
    delivery_id: Mapped[str | None] = mapped_column(String(64))
    fault_codes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    flags: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    payload_hash: Mapped[str] = mapped_column(String(64))

    __table_args__ = (
        Index("ix_telemetry_cart_device_ts", "cart_id", "device_ts"),
        # BRIN: tiny index for time-range scans (archival, ops queries) on append-mostly data.
        Index("ix_telemetry_received_at_brin", "received_at", postgresql_using="brin"),
    )


class Cart(Base):
    """Fleet state. Latest-reading columns only move forward (see ingest.update_cart_state)."""

    __tablename__ = "carts"

    cart_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    latest_stream_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    latest_seq: Mapped[int | None] = mapped_column(BigInteger)
    latest_device_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    latest_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cabin_temp_c: Mapped[float | None] = mapped_column(Double)
    door_open: Mapped[bool | None] = mapped_column(Boolean)
    compressor_on: Mapped[bool | None] = mapped_column(Boolean)
    soc_pct: Mapped[float | None] = mapped_column(Double)
    cabin_temp_2_c: Mapped[float | None] = mapped_column(Double)
    compressor_state: Mapped[int | None] = mapped_column(SmallInteger)
    fan_state: Mapped[int | None] = mapped_column(SmallInteger)
    fault_bits: Mapped[int | None] = mapped_column(Integer)
    latest_flags: Mapped[list[str] | None] = mapped_column(ARRAY(Text))


class IngestConflict(Base):
    """Same event identity, different payload. The first stored version is kept; this is the audit trail."""

    __tablename__ = "ingest_conflicts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    cart_id: Mapped[str] = mapped_column(String(32))
    stream_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(BigInteger)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    stored_hash: Mapped[str | None] = mapped_column(String(64))
    incoming_hash: Mapped[str] = mapped_column(String(64))
    incoming: Mapped[dict] = mapped_column(JSONB)

    __table_args__ = (Index("ix_ingest_conflicts_event", "cart_id", "stream_id", "seq"),)


class Delivery(Base):
    """A delivery is a cart plus a time window; its temperature record is the cart's telemetry
    with device_ts inside [started_at, ended_at). `synthetic` marks demonstration data."""

    __tablename__ = "deliveries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    cart_id: Mapped[str] = mapped_column(String(32))
    reference: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    synthetic: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_deliveries_cart_started", "cart_id", "started_at"),
        Index("uq_deliveries_reference", "reference", unique=True),
    )
