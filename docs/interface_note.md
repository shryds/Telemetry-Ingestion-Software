S = 7402

# Interface note

These are the numbers other teams can design against. **Measured** means run in this
repository; **designed** means fixed in the protocol or code; *assumption* means it needs
confirming.

## Electronics and gateway firmware

| Interface | Requirement | Basis |
|---|---|---|
| **Sampling** | 1 record every 10 s: cabin temperature (°C, 0.01), door, compressor, SoC (%). v2 adds probe and ambient temperature, battery V/A, GPS, RSSI and fault codes. | Brief |
| **CAN bus, 250 kbit/s** | About 3 frames per record: ≤ 0.03 % of the bus if polled, 0 % if the gateway only listens. The worst-case 8-byte frame is 135 bits (0.54 ms). | Calculated |
| **Record on the wire** | B = **201 bytes** planned. Measured **191.7 bytes** per record (6 gzipped v2 records per request, headers and TLS included). | Measured |
| **Upload** | `POST /v1/telemetry`, gzip JSON, **every 60 s** (about 6 records). Backlog: **500 records per request, one request per 5 s**. At most 500 records and 1 MB per request. | Designed |
| **Offline storage** | At least **1,800 records = 5 h** (361,800 bytes raw). Measured **1.40 MB** on disk for 1,905 records, including a fixed 1 MiB WAL. **Reserve 4 MB of flash.** SQLite `synchronous=FULL`: fsync per sample. Delete only after the ack (`stored`/`duplicate`). | Measured; SIGKILL tested, power cut not (A39) |
| **Identity and clock** | Persistent `stream_id` (UUID) plus a `seq` that **never repeats or resets**; `boot` increments each power-on; a storage wipe means a new `stream_id`. Timestamps in epoch **ms**, synced via LTE/NTP. A wrong clock is flagged, not rejected. Send `sent_at`. | Designed; cart 36's clock jumped +37 min |
| **Retries** | Full-jitter backoff, [0, min(300 s, 2 s × 2ⁿ)]. On 503, wait `Retry-After` **plus** jitter; the simulator still waits `max()` of the two (cut list #2). On 413, halve the batch. | Designed |
| **LTE data per cart per month** | **50 MB** with connection reuse; **about 310 MB** with a new TLS handshake per upload (handshake estimated). **Size the SIM plan at 300+ MB, or implement TLS resumption.** | Measured + estimate |
| **Device security (production)** | Per-cart X.509 certificate, CN = `cart_id`, key generated on the device; mTLS on port **8443**. | Designed, not built |

## Business and operations

| Interface | Commitment | Basis |
|---|---|---|
| **Temperature** | 2–8 °C. An excursion is consecutive readings outside the range. A > 5 °C jump in 10 s is a **sensor fault**, not a breach. | Cart 30's fault |
| **Delivery verdict** | `in_range`, `excursion` (credible, with seconds out of range), or `unverifiable` (coverage < 90 %, stuck sensor, suspect only). Final **24 h** after the delivery closes. | A33, A50 |
| **Retention** | Delivery temperature records kept **1 year**, write-once (S3 Object Lock). Telemetry kept 14 days live and 1 year in the archive. | Designed |
| **Status** | Online: last upload ≤ 180 s ago; delayed ≤ 15 min; offline beyond. Battery low < 20 %, critical < 10 %. | A30, A31 (confirm) |
| **Data guarantee** | **At-least-once delivery, idempotent storage:** each acked record is stored exactly once. Not exactly-once processing. 0 lost or stored twice across 18 load runs and 10 failure scenarios. | Measured |
| **Capacity (one laptop)** | 2,000 carts: 200 records/s held, p95 74–670 ms. 4,000 carts: 400 records/s held, but p95 **39 ms in one run and 16 s in a rerun**. A 360,000-record reconnection drains in about 10 min and slows live data. | Measured |
| **Cost** | **₹23.27 per cart per month** at 2,000 carts (₹27.46 with GST), against the ₹60 target. ₹123.50 at 100 carts. SIM excluded. | Prices of 2026-12-04 |
| **Residency and recovery** | All data in India: Mumbai, with Hyderabad backups. AZ failure: 0 acked data lost, about 2 min to recover. Region loss: up to **24 h** of data lost (A49). | Designed |
