S = 7402

# Independent check calculation

The arithmetic below was worked by hand from the brief and from published prices. It does not
use the code. `scripts/check_calculation.py` then compares each result with the value the code
computes or a test measured (raw output: `docs/measurements/check_calculation.json`).
**15 of 18 quantities agree within 20 %.** The three that don't are explained, not adjusted.

## 1. Personalised parameters

- 7402 = 121 × 61 + 21, so 7402 mod 121 = 21, and **B = 180 + 21 = 201 bytes** per record.
- 7402 = 7 × 1057 + 3, so 7402 mod 7 = 3, and **D = 2 + 3 = 5 hours**.
- Records to buffer: 5 h × 3,600 s / 10 s = **1,800 records**.
- Raw buffer: 1,800 × 201 = **361,800 bytes**.

The brief prints B = 241 and a 433,800-byte buffer. Those figures don't follow from its own
formula with S = 7402, and the user confirmed B = 201 (assumption A1).

## 2. Volumes at 2,000 carts

- Records: 2,000 / 10 s = **200 records/s**. Per day, 200 × 86,400 = **17,280,000**.
- Requests: one upload per cart per 60 s, so 2,000 / 60 = **33.3 requests/s**, each carrying
  60 / 10 = 6 records.
- LTE data per cart per month at B:
  - Records: 8,640 per day × 30.42 days = 262,800.
  - Data: 262,800 × 201 B = **52.8 MB**.

## 3. Load-test record counts (run A)

**Setup:** 2,000 carts start evenly over a 120 s ramp. The run lasts 120 + 600 = 720 s.

1. **Average time a cart is running:** carts start on average 60 s in, so each runs
   720 − 60 = 660 s.
2. **Records still pending at the end:** a cart samples every 10 s but uploads every 60 s. Its
   last upload falls at a random point in the final minute, so on average the last 30 s of
   samples are never sent.
3. **Acknowledged records:** 2,000 × (660 − 30) / 10 = **126,000**.

## 4. PostgreSQL bytes per v2 row

- **Table row (heap):** about 264 bytes, made up of:

  | Part | Bytes |
  |---|---:|
  | Tuple header | 24 |
  | Item pointer | 4 |
  | `cart_id` | 15 |
  | `stream_id` | 16 |
  | `seq` | 8 |
  | `boot` | 4 |
  | `schema_version` | 2 |
  | Two timestamps | 16 |
  | Eight doubles | 64 |
  | Two booleans | 2 |
  | `rssi` | 2 |
  | Two empty arrays | 32 |
  | `payload_hash` (64-character hex) | 65 |
  | Alignment padding, about | 10 |
  | **Total, about** | **264** |

- **Primary-key index:** about 52 bytes per entry: 8 header + 16 `cart_id` + 16 uuid
  + 8 `seq` + 4. Inserts from many carts interleave, so B-tree leaves are about 70 % full,
  which makes it **74 bytes** per row.
- **`(cart_id, device_ts)` index:** 8 + 16 + 8 + 4 = 36 bytes, at 70 % full = **51 bytes**.
- **Total:** 264 + 74 + 51 = **389 bytes**.
- **Growth per day at 2,000 carts:** 17,280,000 × 389 = **6.7 GB**.

## 5. Reconnection burst

- **Backlog:** 200 carts × 1,800 records = 360,000 records.
- **Fastest possible drain:** at the highest rate measured during the burst, 3,081 records/s,
  draining takes 360,000 / 3,081 = **117 s**.

## 6. Monthly cost at 2,000 carts

USD, using the prices in `costs/prices.json`, at 730 hours a month:

| Item | Arithmetic | USD |
|---|---|---:|
| RDS db.t4g.large Multi-AZ | 0.334 × 730 | 243.82 |
| RDS storage | Telemetry 6.72 GB × 14 days = 94 GB, plus the event registry 17.28 M × 400 days × 219 B = 1,514 GB; × 1.3 ≈ 2,090, so 2,100 GB × 0.262 | 550.20 |
| Fargate | 2 tasks × 730 × (1 × 0.02383 + 2 × 0.00261) | 42.41 |
| ALB + capacity units + trust store | 17.45 + (2,000 / 1,500 LCU) × 0.008 × 730 + 0.0053 × 730 | 29.11 |
| Public IPv4 | 4 × 0.005 × 730 | 14.60 |
| Internet egress | 87.6 M requests × (387 + 4,000) B = 384 GB, + 50 GB dashboard, × 0.1093 | 47.47 |
| CloudWatch Logs | 87.6 M × 309 B = 27.1 GB × 0.67 | 18.14 |
| DR transfer and storage | Daily change (6.72 + 3.78) × 1.2 = 12.6 GB: 12.6 × 30.42 × 0.086 = 33.0, plus snapshots (1,608 + 6 × 12.6) × 0.095 = 160.0 | 193.0 |
| S3 archive, delivery records, replication | 2.1 + 7.2 + 3.8 | 13.1 |
| Metrics, alarms, KMS, secrets, DNS | 7.5 + 4 + 0.8 + 0.5 | 12.8 |
| **Total** | | **≈ 1,167** |

- **Per cart:** 1,167 × 92.97 / 2,000 = **₹54.2**.
- **100 carts, the same way:** the registry is 864,000 × 400 × 219 B = 76 GB, so storage is
  (4.7 + 76) × 1.3 → 110 GB × 0.262 = 28.82, and DR ≈ 9.7. RDS t4g.small 61.32 + storage 28.82
  + Fargate 10.60 + ALB 21.71 + IPv4 14.60 + egress 2.65 + logs 0.91 + DR 9.7 + fixed 12.8 =
  $163.1. Per cart, 163.1 × 92.97 / 100 = **₹151.6**.

## 7. CAN bus load (calculated only; nothing to measure against)

- **Frame size:** a standard CAN 2.0A frame with 8 data bytes is 47 + 64 = 111 bits. Worst-case
  bit stuffing adds ⌊(34 + 64 − 1) / 4⌋ = 24 bits, giving **135 bits**.
  - At 250 kbit/s that takes 0.54 ms.
  - The bus therefore carries at most about **1,850 such frames/s**.
- **Load from the specified frames,** both broadcast at 1 Hz:
  - 0x101 carries 8 data bytes: **135 bits** worst case.
  - 0x102 uses bytes 0–3, so 4 data bytes: 47 + 32 = 79 bits, plus ⌊(34 + 32 − 1) / 4⌋ = 16
    stuffing bits, giving **95 bits**.
  - Together, 230 bit/s = **0.09 % of the bus**. Extra `fault_bits` frames sent on change add a
    few frames when a fault changes.
- **The gateway only listens.** It keeps the latest value of each signal and takes a record
  every 10 s, so it adds **no load** to the bus.
- **Conclusion:** telemetry is not a constraint on a 250 kbit/s bus. Bus capacity matters only
  for other traffic, such as BMS and motor control at 10–100 Hz.

## Comparison

| Quantity | Hand | Code / measured | Difference | Within 20 % | Source |
|---|---:|---:|---:|:-:|---|
| B, bytes per record | 201.0 | 201.0 | +0.0% | yes | scripts/check_seed.py |
| D, hours | 5.0 | 5.0 | +0.0% | yes | scripts/check_seed.py |
| Offline records | 1,800.0 | 1,800.0 | +0.0% | yes | scripts/check_seed.py |
| Raw offline buffer, bytes | 361,800.0 | 361,800.0 | +0.0% | yes | scripts/check_seed.py |
| Outbox on disk for 1,800 records incl. WAL, bytes | 361,800.0 | 1,319,750.6 | +264.8% | **no** | measured, outage demo |
| Outbox payload per record, bytes (excl. SQLite and WAL) | 201.0 | 134.7 | -33.0% | **no** | measured, outage demo (v1 dataset cart) |
| Wire bytes per record, 6 gzipped v2 records per request | 201.0 | 191.7 | -4.6% | yes | measured, wire_size.json |
| LTE data per cart per month at 60 s uploads, MB | 52.8 | 50.4 | -4.6% | yes | measured bytes/request x 43,800 |
| Records/s, 2,000 carts | 200.0 | 200.2 | +0.1% | yes | load test A, PostgreSQL |
| Requests/s, 2,000 carts | 33.3 | 33.3 | +0.1% | yes | load test A baseline, Locust |
| Acked records, run A (2,000 carts, 120 s ramp, 600 s steady) | 126,000.0 | 125,906.0 | -0.1% | yes | load test A baseline |
| PostgreSQL bytes per v2 row incl. indexes | 389.0 | 435.6 | +12.0% | yes | measured, load test A4w |
| PostgreSQL growth per day, 2,000 carts, GB | 6.7 | 7.5 | +12.4% | yes | costs/cost_model.py |
| Event registry after 400 days, 2,000 carts, GB | 1,514.0 | 1,513.7 | -0.0% | yes | costs/cost_model.py |
| Reconnection backlog drain, s (360,000 records at measured peak) | 117.0 | 568.0 | +385.5% | **no** | measured, run R baseline: last backlog record (loadtest/results/comparison.md) |
| Monthly AWS cost, 2,000 carts, USD | 1,167.0 | 1,172.3 | +0.5% | yes | costs/cost_model.py |
| Cost per cart per month, 2,000 carts, INR | 54.2 | 54.5 | +0.5% | yes | costs/cost_model.py |
| Cost per cart per month, 100 carts, INR | 151.6 | 152.8 | +0.8% | yes | costs/cost_model.py |

## Discrepancies explained

1. **Outbox on disk is 3.6× the raw buffer (+265 %).**
   - The raw figure counts only 201 bytes per record. The real file also holds:
     - the SQLite write-ahead log, measured at 1 MiB. `wal_autocheckpoint=256` and
       `journal_size_limit` keep it near that size in normal operation, but it is not a hard cap:
       it can grow while a checkpoint is blocked. That is about 80 % of the total, and it does not
       grow with the number of records;
     - B-tree pages and per-row metadata.
   - Excluding the WAL, 1,905 records took 316 KB, about 166 bytes each.
   - **Conclusion:** B × records is the right minimum for the *payload*. Gateway flash should be
     sized at about 1.5 MB for 1,800 records (`docs/outbox.md`), which is still trivial.
2. **Payload per record is 33 % below B.**
   - The demo cart sent **v1** records (6 fields), which are 134 bytes of JSON.
   - B = 201 is the planning figure for a record *on the wire*. Measured that way (6 gzipped v2
     records per request, headers and TLS included), it comes to 191.7 bytes, within 5 % of B.
3. **The burst took 4.9× the ideal drain time.**
   - 117 s assumes the server sustains its peak rate and every byte is useful. In the run:
     - 9,662 requests timed out at 30 s, and their records were resent.
     - 110,350 records arrived twice; idempotency absorbed them as duplicates.
     - Failed carts backed off for up to 300 s.
   - This is the overload behaviour documented in `docs/loadtest.md` and is item 1 of the cut list.
   - The gap is the honest measure of that weakness, not an error in the arithmetic.

**Smaller differences:**
- **Row size, +12 %:** the hand estimate leaves out page headers, free space and the BRIN
  index, and guesses B-tree fill. The model uses the measured 436.
- **Cost, under +1 %:** the hand total omits the RDS backup excess, the archive job, ECR and ALB access
  logs (about $3.4), and uses the hand-estimated (smaller) row size for storage and DR.
