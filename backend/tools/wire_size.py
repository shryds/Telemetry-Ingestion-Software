# S = 7402
"""Measure the serialised size of telemetry batches and compare with B = 201 bytes.

Run from backend/:  ../.venv/bin/python -m tools.wire_size
Body and ack sizes are measured from real encodings. HTTP header sizes are measured from the
exact header block the gateway would send. TLS and TCP/IP overheads are protocol constants
applied arithmetically (marked "estimated"), since no TLS endpoint runs locally.
"""
import csv
import gzip
import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from app.protocol import BatchAck, EventResult, EventStatus, encode_batch

S = 7402
B = 180 + S % 121
ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "dataset" / "telemetry_7402.csv"
OUT = ROOT / "docs" / "measurements" / "wire_size.json"

BATCH_SIZES = (1, 6, 30, 180, 500)
STREAM = UUID("6f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e")
BASE_MS = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp() * 1000)
RECORDS_PER_MONTH = 30 * 24 * 360

TLS13_RECORD_OVERHEAD = 22     # 5-byte header + 1-byte inner content type + 16-byte AEAD tag
TLS_MAX_RECORD = 16_384
TCPIP_HEADER = 40              # IPv4 20 + TCP 20, no options
MSS = 1_400
TLS_FULL_HANDSHAKE_EST = 5_000  # ECDSA chain; varies with certificate size
TLS_RESUMED_HANDSHAKE_EST = 600


def dataset_events(cart_id="1", n=500):
    events = []
    with open(DATASET) as f:
        for row in csv.DictReader(f):
            if row["cart_id"] != cart_id:
                continue
            events.append({"schema_version": 1, "seq": len(events) + 1, "boot": 1,
                           "ts": BASE_MS + int(row["ts_s"]) * 1000, "cabin_temp_c": float(row["cabin_temp"]),
                           "door_open": row["door"] == "1", "compressor_on": row["compressor"] == "1",
                           "soc_pct": float(row["soc_pct"])})
            if len(events) == n:
                break
    return events


def synthetic_v2(n=500):
    # Plausible full-sensor values; only used for size measurement.
    return [{"schema_version": 2, "seq": i + 1, "boot": 1, "ts": BASE_MS + i * 10_000,
             "cabin_temp_c": round(4.5 + (i % 37) * 0.07, 2), "door_open": i % 90 == 0, "compressor_on": (i // 40) % 2 == 0,
             "soc_pct": round(97.5 - i * 0.002, 2), "probe_temp_c": round(4.8 + (i % 23) * 0.05, 2),
             "ambient_temp_c": round(31.0 + (i % 11) * 0.3, 1), "battery_v": round(51.8 - i * 0.001, 2),
             "battery_a": round(-6.4 - (i % 7) * 0.1, 2), "lat": round(12.97194 + i * 1e-5, 5),
             "lon": round(77.59369 + i * 1e-5, 5), "rssi_dbm": -85 - i % 9, "delivery_id": "DLV-20261201-0042",
             "fault_codes": []} for i in range(n)]


def synthetic_v3(n=500):
    # Every CAN signal present, at CAN resolution; only used for size measurement.
    return [{"schema_version": 3, "seq": i + 1, "boot": 1, "ts": BASE_MS + i * 10_000,
             "cabin_temp_1_c": round(4.5 + (i % 37) * 0.1, 1), "cabin_temp_2_c": round(4.8 + (i % 23) * 0.1, 1),
             "door_open": i % 90 == 0, "compressor_state": (i // 40) % 4, "fan_state": (i // 25) % 4,
             "battery_v": round(24.8 - i * 0.001, 1), "battery_a": round(-12.4 - (i % 7) * 0.1, 1),
             "soc_pct": round(97.5 - (i // 100) * 0.5, 1), "fault_bits": 0 if i % 200 else 0x0104,
             "gps_speed_kmh": round((i % 60) * 0.7, 1), "lat": round(12.97194 + i * 1e-5, 5),
             "lon": round(77.59369 + i * 1e-5, 5), "rssi_dbm": -85 - i % 9, "delivery_id": "DLV-20261201-0042"}
            for i in range(n)]


def request_headers(body_len, compressed):
    lines = ["POST /v1/telemetry HTTP/1.1", "Host: ingest.cart-telemetry.example.in",
             "Authorization: Bearer " + "x" * 43, "Content-Type: application/json",
             f"Content-Length: {body_len}", "Accept-Encoding: gzip", "User-Agent: cart-gw/2.1.0"]
    if compressed:
        lines.append("Content-Encoding: gzip")
    return len(("\r\n".join(lines) + "\r\n\r\n").encode())


def response_bytes(n):
    ack = BatchAck(cart_id="cart-001", stream_id=STREAM, received_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                   results=[EventResult(index=i, seq=i + 1, status=EventStatus.STORED) for i in range(n)])
    body = ack.model_dump_json(exclude_none=True).encode()
    gz = gzip.compress(body, mtime=0)
    use_gzip = len(gz) < len(body)
    body_len = len(gz) if use_gzip else len(body)
    lines = ["HTTP/1.1 200 OK", "date: Tue, 01 Dec 2026 00:00:00 GMT", "server: uvicorn",
             f"content-length: {body_len}", "content-type: application/json"] + (["content-encoding: gzip"] if use_gzip else [])
    return len(body), body_len, len(("\r\n".join(lines) + "\r\n\r\n").encode())


def tls_overhead(n_bytes):
    return math.ceil(n_bytes / TLS_MAX_RECORD) * TLS13_RECORD_OVERHEAD


def tcpip_overhead(n_bytes):
    return math.ceil(n_bytes / MSS) * TCPIP_HEADER


def measure(events, n, compress):
    envelope = {"cart_id": "cart-001", "stream_id": str(STREAM), "sent_at": BASE_MS, "events": events[:n]}
    raw, _ = encode_batch(envelope, compress=False)
    body, _ = encode_batch(envelope, compress=compress)
    req_h = request_headers(len(body), compress)
    ack_raw, ack_wire, resp_h = response_bytes(n)
    http = req_h + len(body) + resp_h + ack_wire
    tls = tls_overhead(req_h + len(body)) + tls_overhead(resp_h + ack_wire)
    tcpip = tcpip_overhead(req_h + len(body)) + tcpip_overhead(resp_h + ack_wire)
    total = http + tls + tcpip
    return {"events": n, "gzip": compress, "json_body": len(raw), "wire_body": len(body),
            "request_headers": req_h, "ack_json": ack_raw, "ack_wire": ack_wire, "response_headers": resp_h,
            "tls_records_est": tls, "tcpip_headers_est": tcpip, "total_per_request": total,
            "per_record_payload": round(len(body) / n, 1), "per_record_total": round(total / n, 1),
            "ratio_to_B": round(total / n / B, 2)}


def main():
    v1 = dataset_events()
    v2 = synthetic_v2()
    v3 = synthetic_v3()
    schemas = (("v1_dataset", v1), ("v2_synthetic", v2), ("v3_synthetic", v3))
    single = {name: statistics.median(len(json.dumps(e, separators=(",", ":"))) for e in evs) for name, evs in schemas}
    rows = [measure(evs, n, gz) | {"schema": name}
            for name, evs in schemas
            for gz in (False, True) for n in BATCH_SIZES]
    result = {
        "S": S, "B": B, "single_event_json_bytes_median": single,
        "assumptions": {"tls13_record_overhead": TLS13_RECORD_OVERHEAD, "tcpip_header": TCPIP_HEADER, "mss": MSS,
                        "tls_full_handshake_est": TLS_FULL_HANDSHAKE_EST,
                        "tls_resumed_handshake_est": TLS_RESUMED_HANDSHAKE_EST,
                        "connection": "persistent HTTP/1.1 keep-alive; handshake cost excluded from per-request rows"},
        "rows": rows,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2) + "\n")

    print(f"B = {B} bytes; single event JSON median: {single}")
    print(f"{'schema':13} {'gzip':5} {'n':>4} {'body':>7} {'req+resp+tls+ip':>16} {'B/rec payload':>14} {'B/rec total':>12} {'xB':>5}")
    for r in rows:
        print(f"{r['schema']:13} {str(r['gzip']):5} {r['events']:>4} {r['wire_body']:>7} {r['total_per_request']:>16} "
              f"{r['per_record_payload']:>14} {r['per_record_total']:>12} {r['ratio_to_B']:>5}")
    print(f"wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
