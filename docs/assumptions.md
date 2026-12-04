S = 7402

# Assumptions log

| # | Stage | Assumption | Reason | Status |
|---|---|---|---|---|
| A1 | 0 | B = 201 bytes, not the 241 stated in the original working brief. | 180 + (7402 mod 121) = 180 + 21 = 201, computed by `scripts/check_seed.py`. The brief's 433,800-byte buffer only follows from B = 241. | Confirmed by user |
| A2 | 0 | The dataset is `dataset/telemetry_7402.csv`. | `dataset/` holds nine per-seed CSVs; the file named for S = 7402 is ours. The other eight are left untouched and untracked. | Confirmed by user |
| A3 | 0 | Only `telemetry_7402.csv` is committed to Git. | Keeps the repo reproducible without committing other candidates' data (~4.2 MB vs ~38 MB). | Confirmed by user |
| A4 | 1 | Python 3.13 rather than the system 3.14. | 3.14 is recent enough that some pinned binary wheels may be unavailable; 3.13 is installed via Homebrew. | Confirmed by user |
| A5 | 1 | Local Postgres 16 runs in Docker on host port 5433. | A host Postgres already listens on 5432; 16 is a current, supported major version and matches what RDS offers. | Open |
| A6 | 1 | Development uses conventional filenames; `7402_` prefixes are applied at packaging time. | Python modules and build tools cannot use digit-leading names. See README. | Open — pending assignment rules review |
| A7 | 1 | `/health` is liveness only; `/ready` checks the database. | Prevents an orchestrator restarting a healthy API process because the database is briefly unreachable. | Open |
| A8 | 2 | `ts_s` is seconds since a common start, not wall-clock time. | All carts start at 0 and the file has no date. | Open |
| A9 | 2 | Rows with identical (cart_id, ts_s) and identical values are retransmissions, kept once. | All 679 are byte-identical and directly follow the original; none conflict. | Open |
| A10 | 2 | A temperature step > 5 °C in 10 s with the door closed is a suspected sensor fault. | Fleet p99.9 step is 0.39 °C; cart 30's steps are 34.9 and 36.5 °C. Any threshold between ~1 and ~30 °C gives the same result on this data. | Open |
| A11 | 2 | ≥ 30 consecutive identical temperature readings (5 min) is a stuck sensor. | Healthy carts never repeat a value more than 5 times; carts 1 and 37 repeat 2,879 times. | Open |
| A12 | 2 | Short-cycling = more than 3× the fleet median compressor starts; band shift = switch point > 0.25 °C from fleet median. | Engineering judgement; flagged carts are far from these thresholds (45–48 vs 4 starts; cart 12 off-point 0.54 °C above median). | Open |
| A13 | 2 | Cart 36's +2,230 s gap is a clock jump, not lost data. | Sample count is complete (4,320), and temperature and SOC are continuous across the gap. | Open |
| A14 | 2 | Suspected-fault readings are stored unchanged and flagged, never deleted or corrected. | Cold-chain records must preserve what the device reported; interpretation is a separate layer. | Open |
| A15 | 3 | Event identity is (cart_id, stream_id, seq); seq is persisted in the outbox and stream_id is created with the outbox database. | Survives retries and restarts; timestamps cannot be identity (cart 36 clock jump); stream_id prevents collisions if gateway storage is wiped. | Open |
| A16 | 3 | Schema version is per event, not per batch. | Outbox may hold events recorded before a firmware upgrade. | Open |
| A17 | 3 | v1 = the six dataset signals; v2 adds optional production sensors (probe/ambient temp, battery V/A, GPS, RSSI, delivery_id, fault codes). | The real production field list was not supplied; v2 is a plausible superset sized near B. | Open — production spec unknown |
| A18 | 3 | Range limits for rejection are the sensor's representable range (−50…100 °C, SOC 0…100), not the 2–8 °C spec. | Implausible but representable readings must be stored and flagged, not discarded. | Open |
| A19 | 3 | Clock problems are flagged, never rejected; tolerance 5 min; RTC considered unset before 2024-01-01. | Cold-chain data is more valuable with a wrong clock than missing. | Open |
| A20 | 3 | Normal upload every 60 s (6 records), backlog drained in batches of up to 500. | Per-record wire cost is 4–5× B when sending one record per request; at 6 per request v2+gzip is ≈192 B, close to B. | Open |
| A21 | 3 | TLS handshake ≈5 KB full / ≈0.6 KB resumed; TLS 1.3 record overhead 22 B; TCP/IP 40 B per 1,400 B segment. | Protocol constants and typical certificate sizes; no TLS endpoint measured locally. | Estimate |
| A22 | 4 | Latest cart state advances on higher seq within a stream, or later device_ts across streams. | seq is the device's own ordering and independent of clock faults; across a storage reset only time can order streams. | Open |
| A23 | 4 | `last_received_at` (last contact) updates on any valid request, including all-duplicate or all-invalid batches. | A cart that is replaying or sending bad data is still connected. | Open |
| A24 | 4 | Production partitions `telemetry` daily by `device_ts`, keeping ≈14 days hot in Postgres and archiving to S3 Parquet. | Measured 335 B/row → 5.8 GB/day at 2,000 carts; partitioning by received_at would break retry dedup across midnight. | Design only |
| A25 | 4 | Conflicts between payloads with different device_ts are not detected once partitioned. | Outbox resends stored bytes, so a retry never changes device_ts. | Accepted trade-off |
| A26 | 5 | Outbox capacity 8,640 records (24 h), 4.8× the 1,800 minimum; when full, evict oldest and count it. | Measured ≈3.3 MB at capacity for synthetic v2; flash is cheap; current temperature matters more than the oldest record. | Open |
| A27 | 5 | SQLite WAL with synchronous=FULL; WAL checkpointed every 256 pages and truncated to 1 MiB (a target, not a hard cap). | Durable on power loss once append returns; default WAL grew to 4.4 MB in the first measured run. | Open |
| A28 | 5 | Backoff: full jitter, base 2 s, cap 300 s; backlog drained at one 500-event batch per 5 s. | Spreads fleet-wide reconnects; a 5 h backlog drains in ~15 s per cart. | Open — validated under load in Stage 9 |
| A29 | 5 | `sent_at` omitted in accelerated runs. | The device clock is simulated, so a computed offset would be meaningless. | Open |
| A30 | 6 | Connectivity from server receipt time: online ≤ 180 s, delayed ≤ 15 min, offline beyond. | Device clocks can be wrong; 180 s = 3 missed 60 s uploads. | Open |
| A31 | 6 | Low battery < 20 %, critical < 10 %. | Common operational thresholds; no client figure supplied. | Open — confirm with client |
| A32 | 6 | A delivery is (cart_id, started_at, ended_at) on device time; created by a dispatch system. | Dataset has no delivery IDs; device time is when goods experienced the temperature. | Open |
| A33 | 6 | Delivery verdict: credible excursion → `excursion`; stuck sensor, suspect-only excursions or unreliable timestamps → `quality_suspect`; coverage < 90 %, a gap > 5 min or null readings → `insufficient_data`; otherwise `readings_in_range`. | A record that cannot prove the temperature should not claim "in range". | Open — confirm with client |
| A34 | 6 | Excursion classification uses 12 h of context either side of the query window. | A window inside cart 30's fault was otherwise reported as a credible breach. | Open |
| A35 | 6 | All 160 demo deliveries (SYN-*) are synthetic and flagged synthetic=true. | No delivery data was supplied. | Fixed |
| A36 | 7 | Dashboard polls (10–15 s; 1 s engineering view) instead of pushing. | Few operators, 2,000 carts; simpler and stateless. | Open |
| A37 | 7 | Fault injection lives in a separate simulator control service, never in the production API. | Link drops and request replays must not be reachable in production. | Fixed |
| A38 | 7 | In-process ingestion metrics are acceptable for the prototype. | Production exports to a metrics system (Stage 9/10). | Open |
| A39 | 8 | SIGKILL of the gateway and API stands in for crashes; power loss relies on SQLite `synchronous=FULL` and was not tested on real flash. | No hardware available. | Open |
| A40 | 8 | Logs go to stdout as JSON; collection (CloudWatch) is the platform's job. | Twelve-factor; no log shipping in the app. | Fixed |
| A41 | 9 | Load-test carts send schema v2 records (~290 B JSON) gzipped, every 60 s in 6-record batches (production design). | Matches the protocol; the unbatched variant quantifies the alternative. | Fixed |
| A42 | 9 | The reconnection burst uses 200 carts (10 %) with 1,800 prefilled records each (D = 5 h). | A district-wide outage; prefilled because a 5 h real wait is impractical. | Open |
| A43 | 9 | API runs 4 gunicorn/uvicorn workers with at most 4 in-flight ingest requests each; excess gets 503 + Retry-After. | Measured in Stage 9; laptop-specific, to be re-tuned on production instances. | Open |
| A44 | 10 | Production in AWS Mumbai (ap-south-1), disaster-recovery copies in Hyderabad (ap-south-2); no data in any other region. | Both regions are in India; a service control policy enforces it. | Fixed |
| A45 | 10 | Cost model at USD/INR 92.97 (ECB reference, 2026-12-03), on-demand prices of 2026-12-04, no free tiers, GST shown separately. | Reproducible from `costs/`; GST is recoverable for a registered business. | Open: re-run before quoting |
| A46 | 10 | 8 deliveries per cart per day; a delivery record is about 32 KB gzipped JSON. | No client figure; delivery records are under 2 % of the cost either way. | Open: confirm with client |
| A47 | 10 | The archive is planned at 50 bytes per record (zstd Parquet); measured 12.8 (synthetic v2) and 8.3 (real dataset). | Field data is noisier than synthetic data; even uncompressed (201 B) adds only ₹0.8 per cart. | Open |
| A48 | 10 | Worst case: every upload opens a new TLS connection (4,000 B server handshake, estimated). | LTE carrier NAT often drops idle TCP within 60 s. | Open: measure on a real SIM |
| A49 | 10 | Regional disaster RPO is up to 24 h (daily snapshot copy); AZ failure RPO is 0 (Multi-AZ). | Cost trade-off; cross-region continuous backup is the upgrade path. | Open: client decision |
| A50 | 10 | Delivery records are finalised 24 h after a delivery closes, then written once under Object Lock. | Readings from a cart offline for up to 5 h must be included before the record is final. | Open |
| A51 | 2 | v3 carries compressor state, fan state and fault bits as raw CAN values; their meanings are not interpreted. | The CAN specification gives bit positions but not value meanings; `compressor_on` is not derived. | Open: confirm with electronics |
| A52 | 2 | The overlap of `fault_bits` (0x102 bytes 1–2) and `gps_speed` (bytes 2–3) is left unresolved; both are separate fields with full range. | One definition is wrong and the specification doesn't say which. | Open: confirm with electronics |
| A53 | 2 | CAN signals other than pack current are unsigned; v3 validates against the encodable range (e.g. pack voltage 0–25.5 V). | Only pack current is marked signed; plausibility is flagged, not enforced, so nothing representable is rejected. | Open |
| A54 | 7 | A delivery verdict needs a reading at least every 5 min; a longer gap makes it `insufficient_data` even when coverage is above 90 %. | An excursion shorter than the gap could otherwise hide in it. | Open: confirm with client |
| A55 | 3 | The event registry keeps identities for 400 days. | Covers the 1-year archive plus finalisation; a replay older than that would be stored again. | Decided by user |
