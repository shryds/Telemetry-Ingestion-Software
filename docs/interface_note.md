S = 7402

# Interface note

These are the numbers other teams can design against. **Measured** means run in this
repository; **designed** means fixed in the protocol or code; *assumption* means it needs
confirming.

## Electronics and gateway firmware

| Interface | Requirement | Basis |
|---|---|---|
| **Sampling** | 1 record every 10 s, schema v3: latest value of each CAN signal (two cabin temperatures, door, compressor and fan state 0–3 raw, pack V/A, SOC, fault bits, GPS speed) plus GPS position. A missing frame is sent as null. | Brief, CAN spec |
| **CAN bus, 250 kbit/s** | 0x101 (8 B) + 0x102 (4 B) at 1 Hz = 230 bit/s worst case, **0.09 %** of the bus. The gateway only listens. **Confirm:** 0x102 byte 2 is assigned to both fault bits and GPS speed; pack voltage tops out at 25.5 V. | Calculated |
| **Record on the wire** | B = **201 bytes** planned. Measured **194.5 bytes** per v3 record (6 gzipped records per request, headers and TLS included). | Measured |
| **Upload** | `POST /v1/telemetry`, gzip JSON, **every 60 s** (about 6 records). Backlog: **500 records per request, one request per 5 s**. At most 500 records and 1 MB per request. | Designed |
| **Offline storage** | At least **1,800 records = 5 h** (361,800 bytes raw). Measured **1.40 MB** on disk for 1,905 records, including a 1 MiB WAL (not a hard cap). **Reserve 4 MB of flash.** SQLite `synchronous=FULL`: fsync per sample. Delete only after the ack (`stored`/`duplicate`). | Measured; SIGKILL tested, power cut not (A39) |
| **Identity and clock** | Persistent `stream_id` (UUID) plus a `seq` that **never repeats or resets**; `boot` increments each power-on; a storage wipe means a new `stream_id`. Timestamps in epoch **ms**, synced via LTE/NTP. A wrong clock is flagged, not rejected. Send `sent_at`. | Designed; cart 36's clock jumped +37 min |
| **Retries** | Full-jitter backoff, [0, min(300 s, 2 s × 2ⁿ)]. On 503, wait `Retry-After` **plus** jitter (implemented and tested). On 413, halve the batch. | Designed |
| **LTE data per cart per month** | **50 MB** with connection reuse; **about 310 MB** with a new TLS handshake per upload (handshake estimated). **Size the SIM plan at 300+ MB, or implement TLS resumption.** | Measured + estimate |
| **Device security (production)** | Per-cart X.509 certificate, CN = `cart_id`, key generated on the device; mTLS on port **8443**. | Designed, not built |

## Business and operations

| Interface | Commitment | Basis |
|---|---|---|
| **Temperature** | 2–8 °C. An excursion is consecutive readings outside the range. A > 5 °C jump in 10 s is a **sensor fault**, not a breach. | Cart 30's fault |
| **Delivery verdict** | `excursion` (credible, seconds out of range); `quality_suspect` (stuck sensor, suspect step, unreliable clock); `insufficient_data` (coverage < 90 % or any gap > **5 min**); `readings_in_range` (all available readings credible and in range; not proof for unobserved time). Final **24 h** after close. | A33, A50, A54 |
| **Retention** | Delivery temperature records kept **1 year**, write-once (S3 Object Lock). Telemetry kept 14 days live and 1 year in the archive. | Designed |
| **Status** | Online: last upload ≤ 180 s ago; delayed ≤ 15 min; offline beyond. Battery low < 20 %, critical < 10 %. | A30, A31 (confirm) |
| **Data guarantee** | **At-least-once delivery, idempotent storage:** each acked record is stored exactly once. Not exactly-once processing. 0 lost or stored twice across 11 reconciled load runs and 11 failure scenarios; replays caught for 400 days (registry). | Measured |
| **Capacity (one laptop)** | 2,000 carts: 200 records/s held in every run, p95 74–670 ms. A 360,000-record reconnection drains in about 10 min and slows live data. | Measured |
| **Cost** | **₹54.50 per cart per month** at 2,000 carts (₹64.30 with GST), against the ₹60 target; 57 % of it is the 400-day replay registry. ₹152.78 at 100 carts. SIM excluded. | Prices of 2026-12-04 |
| **Residency and recovery** | All data in India: Mumbai, with Hyderabad backups. AZ failure: 0 acked data lost, about 2 min to recover. Region loss: up to **24 h** of data lost (A49). | Designed |
