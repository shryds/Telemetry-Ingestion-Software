S = 7402

# Device-to-cloud telemetry protocol

Implementation: `backend/app/protocol.py` (validation) and `backend/app/ingest.py`
(`POST /v1/telemetry`, persistence). Tests: `backend/tests/test_protocol.py`,
`backend/tests/test_ingest.py`. Storage design: [`database.md`](database.md).

## Transport

- `POST /v1/telemetry` over HTTPS. In production, the device is authenticated by a per-device
  credential, and the server checks that `cart_id` matches the authenticated identity.
- JSON body, sent with `Content-Encoding: gzip`. The server also accepts uncompressed JSON.
- Limits:
  - at most **500 events** per batch;
  - at most **1 MB** of body after decompression;
  - decompression is bounded, so a gzip bomb cannot exhaust memory.
- The `/v1/` in the URL versions the *envelope* (the batch wrapper). Each *record* is
  versioned separately with `schema_version`.

## Envelope

| Field | Type | Notes |
|---|---|---|
| `cart_id` | string `[A-Za-z0-9_-]{1,32}` | |
| `stream_id` | UUID | Created once, when the gateway's outbox database is created. |
| `sent_at` | int, epoch ms, optional | Device clock at send time. Used to estimate the device's clock offset. |
| `sample_interval_s` | int, default 10 | Used to detect timestamp gaps. |
| `events` | 1–500 records | Each record can use a different `schema_version`. |

If the envelope itself is invalid (malformed JSON, bad cart ID or stream ID, empty or oversize batch),
**the whole request is rejected** with 4xx. The device can't fix this by retrying the same bytes,
so it should log the error and alert.

## Event identity

**`(cart_id, stream_id, seq)`**, written as `cart-007/6f1c…/1042`.

- `seq` starts at 1 and is assigned **when the event is written to the outbox**, in the same
  SQLite transaction. It is stored on disk, so it keeps counting across process restarts,
  power loss and retries. A retry sends the stored bytes again, with the same `seq`.
- `stream_id` protects against losing that counter. If the gateway's storage is wiped or
  replaced, `seq` starts again at 1. The new `stream_id` keeps these events from colliding with
  ones already stored.
- `boot` is a counter that goes up on every gateway restart. It isn't part of the identity. It
  tells the server when a jump in timestamps is explained by a reboot.
- **Timestamps are never part of the identity.** The supplied dataset shows why: cart 36's
  clock jumped +2,230 s, and a reset clock can produce timestamps that were already used.

## Schema versions

**v1** carries exactly the six signals in the supplied dataset. The dataset replay uses v1, so
unavailable sensors are absent rather than invented.

| Field | Type | Required |
|---|---|---|
| `schema_version` | `1` | yes |
| `seq` | int ≥ 1 | yes |
| `boot` | int ≥ 0 | yes |
| `ts` | int, device epoch ms | yes |
| `cabin_temp_c` | number, −50…100 | yes |
| `door_open` | bool | yes |
| `compressor_on` | bool | yes |
| `soc_pct` | number, 0…100 | yes |

**v2** extends v1 with optional sensors. It includes all v1 fields, with these changes:
- **`cabin_temp_c` may be `null`.** If the sensor read fails, the device reports null instead
  of a stale or default value. A stale or default value is exactly what produced the
  5.00 °C flatlines on carts 1 and 37.
- **New optional fields:**
  - `probe_temp_c`, `ambient_temp_c` (number, −50…100)
  - `battery_v` (0…100), `battery_a` (−500…500)
  - `lat`, `lon`, `rssi_dbm` (−150…0)
  - `delivery_id` (string)
  - `fault_codes` (list of up to 16 codes)

  The device omits any field its hardware doesn't provide, and the server stores it as null.

**v3** mirrors the platform's CAN frames 0x101 and 0x102, plus the gateway's own GPS fix and
modem signal strength. It is what production firmware sends; v1 and v2 remain accepted unchanged.

| Field | CAN source | Type and range (what the encoding can represent) |
|---|---|---|
| `cabin_temp_1_c` | 0x101 bytes 0–1, 0.1 °C, offset −40 | number, −40…6,513.5, or null |
| `cabin_temp_2_c` | 0x101 bytes 2–3, 0.1 °C, offset −40 | number, −40…6,513.5, or null |
| `door_open` | 0x101 byte 4, bit 0 | bool or null |
| `compressor_state` | 0x101 byte 4, bits 1–2 | int 0…3 or null, **raw value** |
| `fan_state` | 0x101 byte 4, bits 3–4 | int 0…3 or null, **raw value** |
| `battery_v` | 0x101 byte 5, 0.1 V | number, 0…25.5, or null |
| `battery_a` | 0x101 bytes 6–7, 0.1 A, signed | number, −3,276.8…3,276.7, or null |
| `soc_pct` | 0x102 byte 0, 0.5 % | number, 0…127.5, or null |
| `fault_bits` | 0x102 bytes 1–2, bitfield | int 0…65,535 or null, **raw value** |
| `gps_speed_kmh` | 0x102 bytes 2–3, 0.1 km/h | number, 0…6,553.5, or null |
| `lat`, `lon`, `rssi_dbm`, `delivery_id` | gateway, not CAN | as in v2 |

- **Every signal is nullable.** If a frame was not received since the last record, its signals
  are null; the gateway never repeats an old value or substitutes a default.
- **Raw states, not interpretations.** The specification gives the bit positions of the compressor
  and fan states but not what 0–3 mean, and does not name the fault bits. The record carries the
  raw values, the API returns them, and the dashboard shows "state 2". v3 does not fill
  `compressor_on`; deriving it would mean guessing which states count as "on".
- **Ranges are the encoding's, not physics.** The specification marks only pack current as
  signed, so the other signals are read as unsigned: temperatures cannot go below −40 °C, and SOC
  can encode up to 127.5 %. A representable but implausible value is stored and can be flagged,
  never rejected, because rejection would make the device delete it.
- **Storage:** sensor 1 is stored in `cabin_temp_c`, the column that holds the single cabin
  sensor of v1/v2, so excursion detection and existing queries keep working. Sensor 2 has its own
  column.
- **Sampling:** CAN frames arrive at 1 Hz and a record is taken every 10 s. The record carries
  the most recent value of each signal at sampling time. It does not average.

**Ambiguities in the supplied CAN specification (not resolved here):**
1. **0x102 byte 2 is assigned twice:** to `fault_bits` (bytes 1–2) and to `gps_speed` (bytes
   2–3). One of the two definitions is wrong, and the specification doesn't say which. v3 keeps
   both signals as separate fields with the full ranges of both readings, so whichever is correct
   can be carried. The decoding has to be confirmed with the electronics team before firmware is
   written.
2. **Pack voltage is 1 byte at 0.1 V,** so at most 25.5 V. That fits a 24 V pack only up to
   about 25.5 V; a fully charged 24 V lithium pack (about 29 V) or a 48 V pack would not fit.
   Either the pack is low-voltage or the scaling is wrong. v3 enforces 0…25.5 V as written.
3. **Byte order is not stated** for the 2-byte signals. This matters to the gateway's decoder,
   not to this protocol, which carries decoded values.
4. **`fault_bits` is sent "on change".** The record carries the latest value received, so a fault
   that set and cleared between two records is not visible. The bit meanings are not given.

**Compatibility rules:**
- All versions are converted into one internal record. Fields that a v1 event doesn't carry are
  stored as null; they are not made up.
- A batch can mix v1, v2 and v3 events. The outbox can still hold events recorded before a firmware
  upgrade, so the version is set per event.
- **v1 and v2 payload hashes are unchanged by v3.** The v3-only signals enter the hash only
  when present, and a test pins the hashes computed before v3 existed. Retries of events stored
  before the upgrade therefore remain duplicates, not conflicts.
- Unknown fields are rejected (`extra="forbid"`). A device that needs a new field must send it
  under a new `schema_version`, so the server never silently drops data it doesn't understand.
- Types are strict: `true` is not accepted as `1`, `"4.9"` is not accepted as `4.9`, and NaN and
  infinity are rejected.

## Acknowledgement

A response of `200` means the envelope was accepted. It contains **one result per event**, and
the device decides what to do with each event from its own status:

| Status | Meaning | Device action |
|---|---|---|
| `stored` | Newly and durably stored | Delete from outbox |
| `duplicate` | Already stored with an identical payload | Delete from outbox |
| `conflict` | Already stored with a **different** payload under the same identity. The server keeps the first version and writes the incoming one to `ingest_conflicts`. | Move to local dead-letter table and raise an alert. Do not retry. |
| `invalid` | Fails validation, so it can never succeed | Move to dead-letter table |
| `unsupported_version` | Server does not know this `schema_version` yet | **Keep** and retry later with backoff |

Rules:
- **Delete only on a final status.** The device removes an event from the outbox only if the
  result says `stored`, `duplicate`, `conflict` or `invalid`. Anything else keeps the event in
  the outbox: a timeout, a lost response, a 5xx, a 429, or an event missing from the results.
- **No 200 before commit.** The server returns 200 only after the database transaction has
  committed. Any database error rolls the whole batch back and returns 503.
- **Duplicates come from lost acknowledgements.** If an ack is lost, the device sends the
  same events again, and the server answers `duplicate`.
- **The guarantee is at-least-once delivery plus idempotent storage.** Each event is stored
  once. This is *not* exactly-once processing end to end.

The conflict check compares a SHA-256 hash of the measured values (`boot`, `ts` and all
measurement fields), not the raw bytes. A v1 event and the same event re-encoded as v2 are
therefore a `duplicate`, not a `conflict`. The same applies to `5` vs `5.0` and to key order.

## Behaviour summary

| Situation | Behaviour |
|---|---|
| Unsupported schema version | That event gets `unsupported_version` and stays in the outbox. Other events in the batch are processed. |
| Missing optional field (v2) | Stored as null. |
| Missing required field, wrong type, out of the sensor's range | `invalid` for that event only. |
| Implausible but possible value (e.g. 44 °C cabin) | **Accepted.** Stored with quality flags (e.g. `suspect_step`). The protocol never discards a possibly-real cold-chain reading. |
| Partial batch failure | Valid events are stored. Each failure is reported by `index` and `seq`. |
| Same `seq` twice in one batch | The first is processed. A later identical copy is `duplicate`, a differing one is `conflict`. |
| Replayed batch | Every event comes back `duplicate`. Nothing is stored twice. |
| Device clock wrong | Never rejected. The event is stored with flags (below), and the server also records its own `received_at`. |
| Device restart | `boot` goes up and `seq` keeps counting. A timestamp jump across a reboot is not flagged. |
| Gateway storage wiped | New `stream_id`, `seq` starts at 1, no collision. |

## Clock handling

Every event stores two times:
- `device_ts`: when the sample was taken, according to the cart.
- `received_at`: when the server received it, according to the server.

When `sent_at` is present, the server estimates `clock_offset_ms = received_at − sent_at`. This
includes network latency, so it's accurate to within about a second, which is enough for this
check. Flags are recorded, never used to reject:

| Flag | Rule |
|---|---|
| `clock_unset` | `ts` before 2024-01-01, i.e. the RTC was never set |
| `clock_ahead` | `ts` more than 5 min after `received_at` |
| `clock_skew` | \|offset\| > 5 min |
| `ts_regression` | `ts` goes backwards while `seq` goes forward, same boot |
| `ts_gap` | Consecutive `seq` but a `ts` gap > 3 × interval, same boot (the cart 36 pattern) |
| `suspect_step` | Consecutive `seq`, ≤ 3 × interval apart, cabin temperature changes > 5 °C (the cart 30 pattern) |

The last three compare each event with the nearest earlier event of the same stream: within the
batch, and for the first event of a batch, with the last stored event before it. An event that
arrives out of order is compared with its stored predecessor, but events already stored after it
are not re-flagged.

## Example

Request:

```json
{
  "cart_id": "cart-007",
  "stream_id": "6f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e",
  "sent_at": 1764936005000,
  "sample_interval_s": 10,
  "events": [
    {"schema_version": 1, "seq": 1041, "boot": 3, "ts": 1764935980000,
     "cabin_temp_c": 4.94, "door_open": false, "compressor_on": true, "soc_pct": 97.5},
    {"schema_version": 2, "seq": 1042, "boot": 3, "ts": 1764935990000,
     "cabin_temp_c": 5.03, "door_open": false, "compressor_on": true, "soc_pct": 97.5,
     "ambient_temp_c": 33.4, "rssi_dbm": -91, "delivery_id": "DLV-1001"},
    {"schema_version": 2, "seq": 1043, "boot": 3, "ts": 1764936000000,
     "cabin_temp_c": 5.1, "door_open": false, "compressor_on": true, "soc_pct": 140.0},
    {"schema_version": 3, "seq": 1044, "boot": 3, "ts": 1764936010000,
     "cabin_temp_c": 5.2, "door_open": false, "compressor_on": true, "soc_pct": 97.49, "humidity_pct": 61}
  ]
}
```

Response (`200`):

```json
{
  "cart_id": "cart-007",
  "stream_id": "6f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e",
  "received_at": "2026-12-05T12:00:06.200000Z",
  "results": [
    {"index": 0, "seq": 1041, "status": "stored"},
    {"index": 1, "seq": 1042, "status": "stored"},
    {"index": 2, "seq": 1043, "status": "invalid", "detail": "soc_pct: Input should be less than or equal to 100"},
    {"index": 3, "seq": 1044, "status": "unsupported_version", "detail": "schema_version 3 not in [1, 2]"}
  ]
}
```

The device deletes 1041–1043 from its outbox and keeps 1044.

Whole-request errors return no per-event results. The device keeps every event and retries,
unless the code is a 4xx that can't succeed on retry:

| Code | Cause | Device action |
|---|---|---|
| 400 | Malformed or truncated gzip body | Do not retry the same bytes; alert |
| 413 | Body or decompressed body over 1 MB | Split the batch and resend |
| 415 | Unsupported `Content-Encoding` | Fix the client; alert |
| 422 | Invalid envelope or malformed JSON | Do not retry the same bytes; alert |
| 503 | Database unavailable or transaction failed; nothing stored. Sent with `Retry-After: 5`. | Retry with exponential backoff and jitter |
| 429 | Rate limited (load balancer or proxy in production; not emitted by the app) | Same as 503 |

## Wire size vs B = 201 bytes

The assignment assumes **B = 201 bytes per telemetry record on the wire**. Measured with
`cd backend && ../.venv/bin/python -m tools.wire_size` (raw output:
`docs/measurements/wire_size.json`):

- **Single event, compact JSON:** v1 = **134 bytes** (dataset row); v2 = **305 bytes** (all optional fields present); v3 = **317 bytes** (every CAN signal present).
- **Per-record totals:** the table below counts everything on the wire, divided by the number of records in the batch:
  - request and response HTTP headers;
  - the ack body;
  - TLS 1.3 record overhead (22 bytes per record);
  - TCP/IP headers (40 bytes per 1,400-byte segment).

  It assumes a persistent connection, so it excludes the handshake.

| Records per request | v1 JSON | v1 gzip | v2 JSON | v2 gzip | v3 JSON | v3 gzip |
|---:|---:|---:|---:|---:|---:|---:|
| 1 (every 10 s) | 904 | 870 | 1,071 | 968 | 1,088 | 982 |
| 6 (every 1 min) | 266 | 158 | 443 | 192 | 456 | 195 |
| 30 (every 5 min) | 168 | 42 | 343 | 61 | 357 | 62 |
| 180 (30 min backlog) | 147 | 18 | 324 | 34 | 337 | 34 |
| 500 (max batch) | 145 | 15 | 322 | 30 | 335 | 30 |

What this means:
- **Sending one record per request costs 4–5× B.** HTTP headers and the ack dominate.
  The gateway therefore uploads in batches: every 60 s normally, and in 500-event batches when
  draining a backlog.
- **At 6 records per request with gzip, a full v3 record costs about 195 bytes** (v2: 192), which
  is close to B. B = 201 is a sensible planning figure for a record sent once a minute.
- **The gzip figures are optimistic.** `seq` and `ts` go up by a fixed step and the synthetic v2
  and v3 values are regular, so they compress better than real field data would. Stage 10 sizes costs
  on B = 201, not on these best-case numbers.
- **The TLS handshake is not included.** A full handshake is about 5 KB and a resumed one about
  0.6 KB; these are estimates, not measurements. On an unreliable LTE link that reconnects
  often, handshakes can dominate. That is why the gateway uses keep-alive connections and
  TLS session resumption.
- **Not counted at all:** cellular link-layer overhead and TCP ACK packets.

The design numbers are B = 201 bytes and 1,800 records, which gives the 361,800-byte raw buffer.
The SQLite outbox stores each record as JSON plus its outbox metadata. Its real on-disk size is
measured in Stage 5.
