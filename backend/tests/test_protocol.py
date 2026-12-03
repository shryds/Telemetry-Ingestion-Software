# S = 7402
import gzip
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.protocol import (
    FINAL_STATUSES, MAX_BODY_BYTES, MAX_EVENTS_PER_BATCH, BatchError, EventStatus, decode_body, encode_batch,
    parse_batch,
)

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
NOW_MS = int(NOW.timestamp() * 1000)
STREAM = str(uuid4())


def v1(seq, ts_offset_s=0, **over):
    e = {"schema_version": 1, "seq": seq, "boot": 3, "ts": NOW_MS - 60_000 + ts_offset_s * 1000,
         "cabin_temp_c": 4.94, "door_open": False, "compressor_on": True, "soc_pct": 97.5}
    return e | over


def v2(seq, ts_offset_s=0, **over):
    e = v1(seq, ts_offset_s) | {"schema_version": 2, "probe_temp_c": 5.1, "ambient_temp_c": 33.0,
                                "battery_v": 51.2, "rssi_dbm": -87, "delivery_id": "DLV-1001"}
    return e | over


def batch(events, **over):
    return {"cart_id": "cart-007", "stream_id": STREAM, "sent_at": NOW_MS, "events": events} | over


def parse(envelope):
    return parse_batch(json.dumps(envelope).encode(), NOW)


def status_of(parsed):
    return {r.index: r.status for r in parsed.results}


def test_v1_event_is_normalised_with_absent_fields_null():
    p = parse(batch([v1(1)]))
    assert p.results == []
    e = p.events[0]
    assert e.schema_version == 1 and e.cart_id == "cart-007" and e.seq == 1
    assert e.device_ts == NOW - timedelta(seconds=60)
    assert e.received_at == NOW
    assert e.probe_temp_c is None and e.delivery_id is None and e.fault_codes == []
    assert e.event_id == f"cart-007/{STREAM}/1"


def test_v1_and_v2_mixed_in_one_batch():
    p = parse(batch([v1(1), v2(2, 10)]))
    assert [e.schema_version for e in p.events] == [1, 2]
    assert p.events[1].delivery_id == "DLV-1001"


def test_v2_missing_optional_fields_are_accepted():
    e = {k: v for k, v in v2(1).items() if k not in ("probe_temp_c", "ambient_temp_c", "battery_v", "rssi_dbm", "delivery_id")}
    p = parse(batch([e]))
    assert p.results == [] and p.events[0].ambient_temp_c is None


def test_v2_allows_null_cabin_temp_but_v1_does_not():
    p = parse(batch([v2(1, cabin_temp_c=None), v1(2, 10, cabin_temp_c=None)]))
    assert p.events[0].cabin_temp_c is None
    assert status_of(p) == {1: EventStatus.INVALID}


def test_v2_required_field_missing_is_invalid():
    e = v2(1)
    del e["soc_pct"]
    p = parse(batch([e]))
    assert status_of(p) == {0: EventStatus.INVALID} and "soc_pct" in p.results[0].detail


def test_payload_hash_ignores_schema_version_and_number_formatting():
    a = parse(batch([v1(1, cabin_temp_c=5)])).events[0]
    b = parse(batch([v1(1, cabin_temp_c=5.0) | {"schema_version": 2}])).events[0]
    assert a.payload_hash == b.payload_hash


@pytest.mark.parametrize("version", [0, 3, 99, "1", None, True])
def test_unsupported_schema_version_is_retryable(version):
    e = v1(1, schema_version=version)
    if version is None:
        del e["schema_version"]
    p = parse(batch([e, v1(2, 10)]))
    assert status_of(p) == {0: EventStatus.UNSUPPORTED_VERSION}
    assert EventStatus.UNSUPPORTED_VERSION not in FINAL_STATUSES
    assert [e.seq for e in p.events] == [2]


@pytest.mark.parametrize("field,value", [
    ("cabin_temp_c", 150.0),        # outside the sensor's range
    ("cabin_temp_c", "4.9"),        # string, not number
    ("cabin_temp_c", True),         # bool is not a number
    ("soc_pct", -1),
    ("soc_pct", 100.5),
    ("door_open", 1),               # int is not a bool
    ("seq", 0),
    ("seq", 1.5),
    ("ts", -5),
    ("unexpected_field", 1),
])
def test_invalid_values_are_rejected_per_event(field, value):
    p = parse(batch([v1(1) | {field: value}, v1(2, 10)]))
    assert status_of(p) == {0: EventStatus.INVALID}
    assert len(p.events) == 1


def test_nan_is_invalid():
    body = json.dumps(batch([v1(1)])).replace("4.94", "NaN").encode()
    p = parse_batch(body, NOW)
    assert status_of(p) == {0: EventStatus.INVALID}


def test_implausible_but_representable_reading_is_accepted():
    # Cart 30's 44 °C step fault: stored and flagged downstream, not rejected at the protocol layer.
    p = parse(batch([v1(1, cabin_temp_c=44.0)]))
    assert p.results == [] and p.events[0].cabin_temp_c == 44.0


def test_partial_batch_keeps_valid_events_and_reports_each_failure():
    p = parse(batch([v1(1), v1(2, 10, soc_pct=200), v1(3, 20, schema_version=9), v1(4, 30)]))
    assert [e.seq for e in p.events] == [1, 4]
    assert status_of(p) == {1: EventStatus.INVALID, 2: EventStatus.UNSUPPORTED_VERSION}
    assert {r.seq for r in p.results} == {2, 3}


def test_repeated_seq_in_batch_identical_is_duplicate_different_is_conflict():
    p = parse(batch([v1(1), v1(1), v1(1, cabin_temp_c=9.9)]))
    assert len(p.events) == 1
    assert status_of(p) == {1: EventStatus.DUPLICATE, 2: EventStatus.CONFLICT}


@pytest.mark.parametrize("envelope,code", [
    (batch([]), 422),
    (batch([v1(1)], cart_id="cart 7!"), 422),
    (batch([v1(1)], stream_id="not-a-uuid"), 422),
    (batch([v1(i) for i in range(1, MAX_EVENTS_PER_BATCH + 2)]), 422),
    ({"cart_id": "cart-007", "events": [v1(1)]}, 422),
])
def test_envelope_errors_reject_whole_batch(envelope, code):
    with pytest.raises(BatchError) as exc:
        parse(envelope)
    assert exc.value.status_code == code


def test_malformed_json_rejects_whole_batch():
    with pytest.raises(BatchError) as exc:
        parse_batch(b'{"cart_id": "c1", "events": [', NOW)
    assert exc.value.status_code == 422


def test_clock_offset_is_measured_from_sent_at():
    p = parse(batch([v1(1)], sent_at=NOW_MS - 120_000))
    assert p.events[0].clock_offset_ms == 120_000
    assert "clock_skew" not in p.events[0].flags
    p = parse(batch([v1(1)], sent_at=NOW_MS - 3_600_000))
    assert "clock_skew" in p.events[0].flags


def test_unset_and_future_clocks_are_flagged_not_rejected():
    unset = parse(batch([v1(1, ts=5_000)]))
    ahead = parse(batch([v1(1, ts=NOW_MS + 3_600_000)]))
    assert unset.results == [] and ahead.results == []
    assert unset.events[0].flags == ["clock_unset"]
    assert ahead.events[0].flags == ["clock_ahead"]


def test_timestamp_regression_within_same_boot_is_flagged():
    p = parse(batch([v1(1, 0), v1(2, 10), v1(3, -100)]))
    assert p.events[2].flags == ["ts_regression"]


def test_forward_jump_with_consecutive_seq_is_flagged_as_ts_gap():
    # Mirrors cart 36: +2,230 s between consecutive samples.
    p = parse(batch([v1(1, -2300), v1(2, -2290), v1(3, -60)]))
    assert p.events[2].flags == ["ts_gap"]
    assert p.events[1].flags == []


def test_seq_gap_is_not_flagged_as_clock_problem():
    # Missing seq values are a data gap (events not sent yet or lost), not a clock fault.
    p = parse(batch([v1(1, -600), v1(40, -210)]))
    assert all(e.flags == [] for e in p.events)


def test_reboot_breaks_timestamp_continuity_without_flags():
    p = parse(batch([v1(10, 0), v1(11, -500, boot=4)]))
    assert all(e.flags == [] for e in p.events)


def test_gzip_round_trip():
    body, headers = encode_batch(batch([v1(1), v2(2, 10)]))
    assert headers["Content-Encoding"] == "gzip"
    p = parse_batch(decode_body(body, headers["Content-Encoding"]), NOW)
    assert len(p.events) == 2


@pytest.mark.parametrize("body,encoding,code", [
    (b"x" * (MAX_BODY_BYTES + 1), None, 413),
    (gzip.compress(b"{" + b" " * (MAX_BODY_BYTES + 10) + b"}"), "gzip", 413),   # small on the wire, huge expanded
    (b"not gzip", "gzip", 400),
    (gzip.compress(b"{}")[:-6], "gzip", 400),
    (b"{}", "br", 415),
])
def test_decode_body_limits(body, encoding, code):
    with pytest.raises(BatchError) as exc:
        decode_body(body, encoding)
    assert exc.value.status_code == code


def test_temperature_step_between_consecutive_samples_is_flagged():
    # Mirrors cart 30: 3.64 -> 38.51 °C in one 10 s sample with the door closed.
    p = parse(batch([v1(1, 0, cabin_temp_c=3.64), v1(2, 10, cabin_temp_c=38.51), v1(3, 20, cabin_temp_c=38.67)]))
    assert [e.flags for e in p.events] == [[], ["suspect_step"], []]


def test_temperature_step_across_a_seq_gap_is_not_flagged():
    p = parse(batch([v1(1, -600, cabin_temp_c=3.6), v1(50, -110, cabin_temp_c=12.0)]))
    assert all(e.flags == [] for e in p.events)
