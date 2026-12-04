S = 7402

# Refrigerated Delivery Cart: Telemetry Ingestion and Fleet API

**Final report.** S = 7402, B = 201 bytes, D = 5 h. Repository: `Telemetry-Ingestion-Software`.
Everything described as *measured* was run on the test machine in §7. Everything described as
*designed* has not been deployed.

## 1. Executive summary and requirements

A cart gateway samples its cabin every 10 s and writes each record to a durable SQLite outbox. It
uploads versioned, gzipped batches every 60 s to a FastAPI service. The service stores each event
exactly once in PostgreSQL and acknowledges it only after COMMIT. A fleet API and a React dashboard
sit on top. The production design targets AWS Mumbai, with disaster-recovery copies in Hyderabad.

| # | Mandatory deliverable | Status | Evidence |
|---|---|---|---|
| 1 | Protocol with schema versioning | **Done**: v1 and v2 coexist per event | §4, `docs/protocol.md` |
| 2 | Offline buffer surviving D = 5 h | **Done**: 1,905 records survived a SIGKILL; 0 lost | §5, outage demo |
| 3 | Idempotent ingestion | **Done**: 0 rows stored twice in 11 load runs and 11 failure scenarios | §5, §8 |
| 4 | Fleet API and specification | **Done**: OpenAPI 3.1, 16 paths (18 operations) | §6, `docs/openapi.json` |
| 5 | Load test at 2,000 carts, executed | **Done**: 200.2 records/s, p95 670 ms | §7–8 |
| 6 | ₹ per cart per month at 100 and 2,000 carts | **Done**: ₹152.78 and **₹54.50** | §10 |
| 7 | Data-residency design | **Done** (designed) | §9 |
| 8 | Assumptions log | **Done**: A1–A55 | Appendix D |
| 9 | Interface note | **Done** | §11 |
| 10 | Prioritised cut list | **Done**, including a one-week plan | §12 |
| 11 | Independent check calculation | **Done**: 15/18 within 20 %; 3 explained | §11, Appendix B |
| 12 | AI usage log | **Done** | Appendix F |
| 13 | Reproducible source and README | **Done**; clean-start check in Appendix E | `README.md` |

**Guarantee, stated precisely:**
- **At-least-once delivery from the cart, with idempotent storage.** Every acknowledged event is
  stored once, and a replay is answered `duplicate`.
- **This is not exactly-once processing:** the same event may cross the network several times.

**Results:**
- The ₹60 target is met at 2,000 carts in the base case: **₹54.50 per cart** (₹64.30 with GST; pessimistic case ₹81.49). Most of it is the 400-day deduplication registry.
- **Main weaknesses found:**
  - A mass reconnection of 360,000 buffered records delays live data by minutes.
  - Until the final revision, every cart shed by a 503 retried exactly 5 s later, together
    (`max(Retry-After, jitter)`). Fixed: jitter is now added on top of Retry-After.
  - The burst is item 2 of the cut list. Throughput and integrity held in every run.

## 2. Architecture and design decisions

**Shape:** a modular monolith. One FastAPI application (ingest, fleet API, metrics), one PostgreSQL
database, and a separate simulator. There is no message broker: Stage 9 measured the required load
at under half a CPU core, so Kafka, Redis or Celery would add failure modes without a demonstrated
need.

| Decision | Problem solved | Alternatives and trade-off | At production scale |
|---|---|---|---|
| **Identity = (cart_id, stream_id, seq)**, the primary key | Duplicates and clock faults (dataset D1, D2) | A timestamp key fails on cart 36's +37 min jump. A server-assigned ID cannot detect replays. | Unchanged. Partitions add `device_ts` to the key (`docs/database.md`). |
| **Ack only after COMMIT;** a database error returns 503 + Retry-After | Never acknowledging data that is not durable | Async queue then ack: faster, but the ack would mean "queued", not "stored" | RDS Multi-AZ makes the COMMIT synchronous across two AZs |
| **Per-event results in one 200 response** | Partial batches: one bad event must not block 499 good ones | All-or-nothing batches are simpler, but a single invalid event would block the outbox forever | Unchanged |
| **Payload hash distinguishes duplicate from conflict** | A replay is harmless; the same identity with different values is a bug to surface | Byte comparison would flag v1→v2 re-encoding and `5` vs `5.0` as conflicts | Store the hash as 32 raw bytes (−10 % row) |
| **Flag suspect data; never drop or "fix" it** | Cart 30's 35 °C step is a sensor fault, but deleting it would destroy evidence | Rejecting implausible values loses a possibly real breach | Same rules, plus a second probe if the hardware allows |
| **SQLite outbox, WAL, `synchronous=FULL`, delete on ack** | Survive 5 h offline and power loss | A flat file or ring buffer has no transactions. Bigger embedded databases don't run on a gateway. | Same. Upload on a separate thread in firmware. |
| **Load shedding** at 4 in-flight requests per worker; 503 + Retry-After | Overload produced 30 s waits and resends of already committed data | Unbounded queueing: no errors, but tail latency grew to client timeouts | Priority for live data over backlog (cut list #2) |

## 3. Dataset findings

`dataset/telemetry_7402.csv`:
- **Size:** 173,479 rows, 40 carts, 12 h. After removing duplicates there are 172,800 unique
  (cart, ts) samples, exactly 4,320 per cart, so **no telemetry is missing**.
- **Integrity:** analysis verifies the file's SHA-256 and never writes to it.

| ID | Finding | Evidence | Design response |
|---|---|---|---|
| D1 | **679 duplicate rows** on all 40 carts, each byte-identical to the row before it | Looks like retransmission after a lost ack | Idempotent ingestion; `duplicate` vs `conflict` |
| D2 | **Cart 36 clock jump of +2,230 s** that is not lost data | Still 4,320 samples; the temperature change matches 10 s, not 37 min | Sequence numbers for identity; keep `received_at`; flag the clock |
| F1 | **Cart 30 step fault:** +34.9 °C in one 10 s step, held for 3 h, then back | The fleet's 99.9th-percentile step is 0.39 °C, and the compressor behaves as if the cabin were cold | `suspect_step` flag. Excursions classed *suspect* vs *credible*. **All 1,079 readings above 8 °C in the dataset come from this fault.** |
| F2 | **Carts 1 and 37 stuck at 5.00 °C** for 8 h while the compressor cycles | No other cart repeats a value more than 5 times | Stuck-sensor detection. A delivery covering it is `quality_suspect`, not `readings_in_range`. |
| O1–O3 | Short-cycling carts (23, 26, 27), cart 12's drifting cut-out, 19 door events | Within 2–8 °C | Maintenance indicators, separate from cold-chain alerts |

The most dangerous fault is F2, because it hides excursions; F1 invents one. A naive
"> 8 °C = breach" rule would have reported a 3-hour cold-chain failure on cart 30 and nothing on
carts 1 and 37.

![Cart 30 step fault](../analysis/output/02_cart30_step_fault.png){width=78%}

## 4. Protocol and schema versioning

**Envelope:** `POST /v1/telemetry` with body
`{cart_id, stream_id, sent_at?, events: [1–500]}`.
- **Encoding:** gzip-encoded JSON.
- **Limits:** at most 1 MB decompressed, with bounded decompression so a gzip bomb is rejected.
- **Versioning per event:** each event carries its own `schema_version`, so a gateway can upload
  old v1 events after a firmware update to v2 in the same batch.
  - v1 is the dataset's 6 fields.
  - v2 adds probe and ambient temperature, battery V/A, GPS, RSSI, fault codes and delivery ID.
  - An unknown version is answered `unsupported_version`, and the event **stays in the outbox**
    instead of being lost.

**Per-event statuses:**

| Status | Meaning | Outbox action |
|---|---|---|
| `stored` | Newly and durably stored | Delete |
| `duplicate` | Already stored with an identical payload | Delete |
| `conflict` | Already stored with a **different** payload under the same identity | Dead-letter |
| `invalid` | Fails validation, so it can never succeed | Dead-letter |
| `unsupported_version` | Server does not know this schema version yet | Keep and retry |

A timeout, a lost response or a 5xx means *keep and retry*.

**Clock handling:** device time is stored but never trusted for identity or connectivity. Events
are flagged `clock_unset`, `clock_ahead` or `clock_skew`.

**Wire size (measured):** for 6 gzipped v2 records per request, everything on the wire comes to
**191.7 bytes per record**, against the planning figure B = 201. Single-record uploads would cost
4.5 × B, which is why the gateway batches every 60 s.

## 5. Offline buffering and idempotency

**The outbox, measured:**
- **Sizing:** D = 5 h is 1,800 records, a raw buffer of 361,800 bytes. On disk, the outbox
  holds **1,905 records in 1.40 MB**, including the WAL, which checkpoints keep near 1 MiB (not a hard cap).
- **Write path:** a sample is fsynced before it counts as stored.
- **Upload pacing:**
  - Normal operation: 60 s batches.
  - Backlog: 500-record batches, one every 5 s.
- **Failures:** full-jitter backoff up to 300 s; `Retry-After` is honoured.

**Outage demo** (`simulator.outage_demo`, accelerated time, dataset cart 30):
1. One hour online.
2. Link cut for 5 h, during which 1,905 records accumulate.
3. **SIGKILL** of the gateway: SQLite integrity check `ok`; nothing lost.
4. Restart, with 19 acks deliberately dropped.

**Reconciliation:**
- **Records:** 2,625 generated = **2,625 rows** = 2,625 distinct `seq`. **0 missing, 0 stored
  twice**, and 0 value mismatches against the source CSV.
- **Duplicates:** 95 duplicates were acknowledged after the lost acks, exactly as designed.

**Global deduplication (event registry):** an event's identity is `(cart_id, stream_id, seq)`.
Every accepted identity is recorded in `event_registry` (primary key on that triple, plus the
32-byte SHA-256 payload hash and first receipt time). The registry, not the telemetry table, decides
the outcome. Each request runs in one transaction:
1. `INSERT … ON CONFLICT DO NOTHING RETURNING` claims the batch's identities in the registry, in
   `seq` order;
2. only the claimed events are written to `telemetry`;
3. unclaimed events are compared with the stored hash: the same hash is `duplicate`, a different
   one is `conflict`. The first version is kept and the conflict is logged.

The ack is sent only after COMMIT. Any failure rolls back the claims with the rows, so a retry
gets `stored` and is never wrongly told `duplicate`. Two requests racing for one identity
serialise on the primary key, so exactly one gets `stored`. Tests cover this within one process
and across two API processes.

Hot telemetry is kept for 14 days, but registry rows for **400 days** (A55), covering the 1-year
archive and finalisation. A replay of an event already moved out of hot storage is still answered
`duplicate` (tested by deleting the telemetry row). After 400 days a replay would be stored again.

Migration 0004 backfilled 3,181,405 existing identities under a table lock and aborts on any
mismatch. `tools.check_registry` verifies that every telemetry row has a registry entry with the
same hash.

Measured cost:
- **Latency:** +11.8 % per new-event batch, and −25.8 % for duplicate resends.
- **Storage:** 192–219 B per identity, about 1.5 TB at 2,000 carts. That is over half the
  2,000-cart bill (§10); a per-stream high-water mark is cut list item 12.

**End-to-end suite:** 11 scenarios with real processes:

| Scenario | What it does |
|---|---|
| Gateway crash | Gateway SIGKILLed mid-outage |
| API crash | API SIGKILLed mid-upload |
| Database outage | Database cut through a TCP proxy, which gives 503s |
| Commit failure | A trigger that fails at COMMIT; this proves no ack is sent first |
| Lost acks | Acks dropped after commit |
| Concurrent retries | 8 identical requests sent at once |
| Two API processes | The same events sent to two API processes; each identity is claimed once |
| Out-of-order batches | Batches arrive in a different order from `seq` |
| Chaos | Mixed failures, then a check of cart-state consistency |
| Mixed versions | v1 and v2 events in the same stream |
| Delivery records | Retrieval of delivery records |

All 11 pass. A mutation test (acknowledging before commit) is caught by the commit-failure
scenario.

## 6. Fleet API

FastAPI with OpenAPI 3.1 (`docs/openapi.json`), 16 paths (18 operations):
- **Fleet:** fleet overview, carts list, cart detail and history (downsampled for charts).
- **Quality:** excursions, connectivity, battery, sensor health.
- **Deliveries:** delivery records with verdicts.
- **Operations:** ingest metrics, plus `/health` and `/ready`.

**Rules:**
- **Connectivity uses server receipt time,** never the device clock:
  - online: last upload ≤ 180 s ago;
  - delayed: ≤ 15 min;
  - offline: longer.
- **Excursions:**
  - an excursion is consecutive readings outside 2–8 °C;
  - it is classed *suspect* if it starts or ends with a > 5 °C step in 10 s; otherwise it is
    *credible*;
  - classification uses 12 h of context, so a window that starts inside cart 30's fault is not
    reported as a credible breach.
- **Delivery verdict:**
  - `excursion`: a confirmed, credible excursion;
  - `quality_suspect`: stuck sensor, only suspect excursions, or unreliable timestamps;
  - `insufficient_data`: coverage < 90 %, any gap over 5 min, or missing temperatures;
  - `readings_in_range` otherwise: the available readings were in range, which is not proof for
    the time between them (`no_data` if there are no readings).
  - On 160 synthetic deliveries over the dataset: 153 `readings_in_range`; 7 `quality_suspect`
    (six over carts 1 and 37's flatline, one inside cart 30's fault); 0 `excursion`.

**Dashboard** (React, Vite, Recharts; four screenshots in `docs/screenshots/`):
- **Views:** fleet, cart and engineering views. The cart charts show temperature with the 2/8 °C
  limits and excursion bands, SoC, compressor duty and door.
- **Fault injection** lives in a separate simulator control service (port 8100) that the
  production API never exposes.

## 7. Load testing methodology

- **Client:** Locust, one user per cart.
  - Each cart samples a v2 record every 10 s of wall time and uploads every 60 s (about 6 records,
    gzipped).
  - Carts start at random phases.
  - Unacknowledged records are resent with the gateway's backoff rules.
- **Run isolation:** each run uses its own cart-ID prefix, and is **reconciled against
  PostgreSQL**:
  - rows = distinct identities;
  - no seq gaps;
  - acknowledged records ≤ rows.
- **Measures:**
  - Throughput: records/s from `received_at` over the steady window.
  - HTTP requests/s and latency percentiles: from Locust.
  - Resources: CPU and memory of the API, database and Locust from `docker stats`/psutil every 5 s.
  - Database: `pg_stat_database` deltas.

| Scenario | Carts | Upload interval | Ramp + steady | Purpose |
|---|---|---|---|---|
| **A** | 2,000 | 60 s | 120 + 600 s | Mandatory target: 200 records/s |
| A1x | 2,000 | 10 s (1 record per request) | 120 + 300 s | The cost of not batching |
| **R** | 2,000, of which 200 reconnect with 1,800 buffered records each | 60 s | 120 + 480 s | Reconnection burst after an outage |

**Machine:** Apple M1 MacBook Air, 8 cores, 8 GB RAM, fanless.
- Docker Desktop VM: 8 vCPU, 3.8 GiB, running PostgreSQL 16 and the API.
- Locust ran on the same machine, which is a stated limitation.

**Three API configurations, all kept:**
1. **Baseline:** 1 uvicorn worker.
2. **Failed attempt:** 4 uvicorn workers. uvicorn's supervisor killed busy workers 27 times,
   resetting connections.
3. **Final:** 4 gunicorn workers with load shedding.

## 8. Load test results and comparison

| Run | Config | Records/s (PostgreSQL) | HTTP req/s | p50 / p95 / p99 ms | Failed / total req | Acked = rows | Stored twice |
|---|---|---:|---:|---|---|---|---:|
| **A** | baseline | 200.0 | 33.3 | 20 / 1,100 / 9,300 | 0 / 19,985 | 125,906 = 125,906 | 0 |
| **A** | **final** | **200.2** | 34.7 | **22 / 670 / 1,500** | 891\* / 20,840 | 125,964 = 125,964 | 0 |
| **A** | **submitted code** (`559280b`) | **199.2** | 40.1 | 33 / **3,700 / 14,000** | 2,776\* / 24,057 | 131,699 = 131,699 | 0 |
| A1x | baseline → final | 193.2 → **199.3** | 190 → 200 | p95 13,000 → **2,800** | 0 → 3,698\* | — | 0 |
| R | baseline → final | burst peak 3,081 → 2,850 | 41 → 44 | p95 30,000 → 36,000 | 9,662 → 14,768 | 461,549 / 397,023 rows | 0 |

\* Most are immediate 503 sheds. The records stayed in the cart's buffer and were resent; none
were lost. Across all 10 Stage 9 and final runs: **no row was stored twice, and no seq gaps.**

![Throughput A](../loadtest/results/plots/throughput_A4s.png){width=72%}

![Latency by scenario](../loadtest/results/plots/latency_by_scenario.png){width=92%}

**Findings:**
1. **The required load is easy with batching.** Scenario A needs 33 requests/s. In the baseline,
   the API averaged 0.4 of a core and PostgreSQL under 0.1.
2. **Per-request cost dominates on this hardware, not per-record cost.** The same 200 records/s
   as single-record requests (A1x) saturated one worker: p50 rose from 20 ms to 330 ms, and p95
   to 13 s.
3. **Baseline A's tail was a ~40 s stall, not load.**
   - Handler time reached 4.4 s during a PostgreSQL checkpoint, probably an I/O pause in the
     Docker VM (unproven).
   - With shedding, equivalent stalls produced fast 503s instead: p99 fell from 9.3 s to 1.5 s.
4. **Unbatched uploads and the burst saturate the machine itself.** Client and server share
   8 cores, and Locust reached up to 84 % of a core.
5. **Reconnection burst:**
   - **Baseline:** stored all 360,000 backlog records within 568 s. Live uploads waited up to
     30 s for about 6 minutes, and 110,350 committed records were resent; idempotency absorbed
     them.
   - **Final:** cut resends to 51,146, but a stall left 71 carts with nothing stored by the end
     (65 of the 1,800 live carts and 6 of the 200 reconnecting ones).
   - **Neither is acceptable for live cold-chain visibility.** The fix is to admit live data
     ahead of backlog (cut list #2).
6. **0 deadlocks in every run.**

**Submitted code, reconciled per identity (run A12041047):** after the registry, retry and
verdict changes, with a 120 s drain phase. 131,699 records generated = persisted = acknowledged;
0 still buffered, 0 unaccounted, 0 carts without data. 18,047 resends after 503s were all of
unstored records. **Latency regressed** (p95 3.7 s, 11.5 % of requests shed, against 670 ms
before), and the cause is not established: a larger database (3.2 M rows plus a 0.7 GB registry),
the measured +12 % registry cost per batch, and laptop conditions are candidates. The registry grew
by **192 B per record** under live ingestion. The burst and 4,000-cart runs were not repeated on
this code.

**Clean-start rerun (Stage 11):** the README command for Scenario A was run in a fresh copy of
the repository, with an empty database. It reproduced: 200.0 records/s, p95 74 ms,
125,793 acked = rows, 0 gaps.

**Retry synchronisation (found reviewing the retry path, fixed):** shed carts used to wait
`max(Retry-After, jitter)`. Early jitter (0–4 s) is always below the fixed 5 s, so carts shed
together returned together. Gateway and load client now wait Retry-After plus jitter (tested).

The final configuration is better for steady and unbatched load, and not clearly better for the
burst. All three configurations' results are reported; none
was discarded. **This laptop benchmark does not certify production capacity.**

## 9. Production architecture and data residency

**Status: designed, not deployed** (`docs/architecture.md`).

**Mumbai (`ap-south-1`), across 2 AZs:**
- **Load balancer:** an ALB with two listeners.
  - :8443 for devices, with **mTLS** against our device CA and a CRL; the certificate CN must
    equal `cart_id`.
  - :443 for people, with an OIDC login against the client's identity provider.
- **Compute:** ECS Fargate (ARM), 2 tasks, auto-scaling, with load shedding.
- **Database:** RDS PostgreSQL 16 **Multi-AZ**. Its synchronous standby means an acked record
  survives an AZ failure.
  - Telemetry is partitioned by day, with **14 days hot**.
  - A nightly job writes older days to zstd **Parquet** in S3. It verifies row count and checksum
    before `DROP`.
  - Lifecycle: Standard for 30 days, then Glacier Instant Retrieval, expiring at 1 year.
- **Delivery records:** finalised 24 h after delivery (late backlog data arrives within D = 5 h).
  Written to S3 with **Object Lock in compliance mode for 1 year**.
- **Monitoring and logs:** CloudWatch Logs (JSON, 30 days), embedded metrics and alarms: shed
  rate, p95, CPU credits, archive job missing, backup failure.
- **Encryption:**
  - In transit: TLS 1.2/1.3 at the edge; tasks connect to RDS with `verify-full`; S3 bucket
    policies deny non-TLS requests.
  - At rest: customer-managed KMS keys per data class.

**Hyderabad (`ap-south-2`), for disaster recovery only:**
- **Backups:** AWS Backup copies daily RDS snapshots into a locked vault, under a Hyderabad
  KMS key.
- **Archive:** S3 replication of the archive.
- No running servers.

**Recovery objectives:**

| Failure | Data lost (RPO) | Time to recover (RTO) |
|---|---|---|
| One AZ fails | **0** | 1–2 min (RDS failover) |
| Mumbai region lost | **Up to 24 h** | Hours |

The 24 h regional RPO is a cost trade-off flagged for the client. Continuous cross-region backups
are the upgrade path.

**Residency, enforced rather than declared:**
1. **Region lock:** a service control policy denies every action outside `ap-south-1` and
   `ap-south-2`, except IAM, Route 53, Organizations, Support and billing.
2. **No global caches:** CloudFront and Global Accelerator are denied, because both carry
   traffic or caches outside India.
3. **Replication control:** only the reviewed Terraform role may configure replication or
   snapshot copies.
4. **No foreign processors:** no third-party log or APM SaaS. Log lines carry IDs and counts,
   never readings or GPS.
5. **Data mapping:** every data category is mapped to its region, including backups, replicas,
   CloudTrail and ALB logs. Edge cases are named: global services' API events, and engineers
   accessing from abroad, which is flagged for the client's legal review under the DPDP Act.
6. **Verification:** AWS Config across all regions, plus IAM Access Analyzer.

**Access control:**
- **People:** IAM Identity Center with MFA; no long-lived keys; a break-glass admin that pages on use.
- **Least-privilege roles:** task roles may write S3 objects but not delete them.
- **Database:** separate roles for ingest, reads and archiving.
- Several of these parts are designed but not built (cut list #1, #5).

## 10. Cost analysis and key drivers

Prices come from the **official AWS Price List API**: 36 SKUs, Mumbai and Hyderabad, retrieved
2026-12-04, with SKU, URL and publication date recorded.
- **Exchange rate:** USD/INR **92.97** (ECB reference, 2026-12-03).
- **Tax and tiers:** GST shown separately. No free tiers applied.
- **Steady state:** the model costs the month after year 1, when a full year is retained.
- **Reproducible:** `python -m costs.fetch_prices && python -m costs.cost_model`.

| | 100 carts | 2,000 carts |
|---|---:|---:|
| Records/s · per day | 10 · 864,000 | 200 · 17.28 M |
| Telemetry at B = 201 B, per month · per year | 5.3 GB · 63 GB | 105.6 GB · 1,268 GB |
| Ingest requests/s · per month | 1.7 · 4.4 M | 33.3 · 87.6 M |
| Offline buffer per cart (raw) | 361,800 B | 361,800 B |
| PostgreSQL hot data (14 days, 436 B per row measured) | 5.3 GB | 105.5 GB |
| Event registry (400 days, 219 B per identity measured) | 76 GB | 1,514 GB |
| RDS storage provisioned (hot data + registry, × 1.3) | 110 GB | 2,110 GB |
| Retained 1 year: archive (Parquet) + delivery records | 16 + 10 GB | 315 + 191 GB |
| **Monthly AWS cost** | **₹15,278** ($164.34) | **₹1,08,990** ($1,172.32) |
| **Per cart per month** (with GST) | **₹152.78** (₹180.28) | **₹54.50** (₹64.30) |

**The biggest drivers at 2,000 carts:**
1. **Database storage: 47 %** ($553 of $1,172). It is mostly the 400-day deduplication registry:
   1.5 TB of identities at a measured 219 B each.
2. **RDS Multi-AZ db.t4g.large: 21 %.** Kept Multi-AZ for durability.
3. **Disaster recovery: 17 %.** Hyderabad snapshot copies of the same database.

**Verdict: ₹60 is met at 2,000 carts in the base case (₹54.50), with little margin.**
- With GST it is ₹64.30, and the pessimistic combination is ₹81.49: both above target.
- Without the registry the model gave ₹23.27. A per-stream high-water mark (cut list) would
  remove most registry storage while keeping replay protection.
- The pilot's ₹152.78 is mostly fixed cost, so linear extrapolation from it is wrong.
- **Batching matters:** 10 s uploads would raise the cost to ₹70.40 per cart even before
  rescaling compute.
- **Excluded:** SIM, an AWS Support plan, staging (about ₹6 per cart), WAF, GuardDuty and
  engineering time.

## 11. Interface note and independent check calculation

**Interface note** (one page: `docs/interface_note.md`).

*Electronics:*
- **CAN:** about 3 frames per record, ≤ 0.03 % of a 250 kbit/s bus.
- **Wire size:** 201 B per record planned, 191.7 measured.
- **Upload:** every 60 s; backlog in 500 records per 5 s; ≤ 500 records and ≤ 1 MB per request.
- **Flash:** reserve 4 MB; 1.40 MB measured for 1,905 records.
- **Durability:** fsync per sample.
- **Identity and clock:** `stream_id` + never-repeating `seq` + `boot`; epoch-ms clock synced over
  LTE/NTP.
- **LTE data:** 50 MB per cart per month with connection reuse, about 310 MB worst case. Size the
  SIM plan accordingly, or implement TLS session resumption.

*Business:*
- **Rules:** 2–8 °C limits, the excursion classes and the verdicts.
- **Retention and status:** 1-year write-once records; online/delayed/offline at 180 s and
  15 min.
- **Guarantee:** at-least-once with idempotent storage.
- **Capacity:** measured on a laptop.
- **Cost, residency and recovery:** ₹54.50 per cart; data in India; RPO 0 per AZ and 24 h per
  region.

**Check calculation, S = 7402** (worked by hand; `docs/check_calculation.md`):
- **Seed:** 7402 = 121 × 61 + 21, so **B = 201**; 7402 = 7 × 1057 + 3, so **D = 5 h**.
- **Buffer:** 1,800 records, **361,800 B**.
- **Load:** 2,000 carts give **200 records/s** and **33.3 requests/s**.
- **Run A acknowledged records:** 2,000 × (720 − 60 − 30) / 10 = **126,000**.
- **Cost:** about **$1,167**, i.e. ₹54.2 per cart.

| Quantity | Hand | Code / measured | Diff |
|---|---:|---:|---:|
| B · D · buffer | 201 · 5 · 361,800 | 201 · 5 · 361,800 | 0 % |
| Wire bytes per record (6 gzipped v2) | 201 | 191.7 | −4.6 % |
| Records/s at 2,000 carts | 200 | 200.2 | +0.1 % |
| Acked records, run A | 126,000 | 125,906 | −0.1 % |
| PostgreSQL bytes per v2 row | 389 | 435.7 | +12 % |
| Cost at 2,000 carts (USD) · per cart (₹) | 1,167 · 54.2 | 1,172.3 · 54.50 | +0.5 % |
| **Outbox on disk for 1,800 records** | 361,800 | 1,319,751 | **+265 %** |
| **Outbox payload per record** | 201 | 134.7 | **−33 %** |
| **Burst drain time (s)** | 117 | 568 | **+386 %** |

**The three discrepancies are explained, not forced to agree:**
1. **Outbox on disk:** the SQLite WAL measured 1 MiB, about 80 % of the file, independent of
   record count (kept near that size by checkpoints, not a hard cap).
2. **Payload per record:** the demo cart sent v1 records of 134 B; B is a planning figure for a
   record on the wire, and measured that way it comes within 5 %.
3. **Burst drain time:** the ideal drain assumes peak throughput with no waste. The run had
   timeouts, 110,350 resends and backoff, which is the weakness in §8.

## 12. Assumptions, limitations and prioritised cut list

**Key assumptions** (all 50 are in Appendix D):
- **A1:** B = 201, confirmed by the user.
- **A30–A33:** connectivity thresholds and verdict rules; to confirm with the client.
- **A39:** power loss was simulated by SIGKILL only.
- **A41:** 60 s batching.
- **A43:** the shedding limit is tuned for a laptop.
- **A46:** 8 deliveries per cart per day.
- **A48:** TLS handshake per upload.
- **A49:** 24 h regional RPO, a client decision.

**Limitations:**
- **Benchmark:** one fanless laptop running client and server, with runs of 13 minutes or less.
- **Not tested:** TLS, real LTE, real power cuts and gateway hardware.
- **Production:** the AWS design is not deployed; the cost model's instance sizes come from the
  laptop benchmark.
- **Security:** the prototype has no authentication.

| # | Cut-list item (priority order) | Why |
|---|---|---|
| 1 | Device mTLS identity, and `cart_id` must equal the certificate CN | Any client can currently write as any cart |
| 2 | Overload handling: live-before-backlog admission, backoff cap, smaller drain batches, statement timeout | Minutes of live-data delay in the burst; synchronised retries after a 503 |
| 3 | Daily partitions and a verified nightly Parquet archive | 7.5 GB a day of unbounded growth |
| 4 | Delivery record finaliser with Object Lock | 1-year write-once obligation |
| 5 | OIDC roles, customer scoping, per-role database users | No authentication today |
| 6 | Power-loss test on real hardware; firmware upload thread | Only SIGKILL tested |
| 7 | TLS session resumption; measure on a real SIM | 50 vs 310 MB per month of SIM data |
| 8–12 | Production metrics, Terraform and restore drill, re-flagging out-of-order data, row and bulk-path savings, frontend tests | Observability, reproducibility, cost, UI |

**With one more week:**
- Day 1: #1 and database roles.
- Day 2: #2, then rerun R three times, and A.
- Day 3: #3.
- Day 4: #4 and OIDC checks.
- Day 5: metrics, then rerun all benchmarks.

Each day has a test-based "done when" in `docs/cut_list.md`.

<!-- APPENDICES -->

# Appendices

## Appendix A. Load test comparison (raw, generated)

Generated by `python -m loadtest.report` from `loadtest/results/*/summary.json`. Raw Locust CSVs,
HTML reports, logs and resource samples for every run are in `loadtest/results/<run>/`.

<!-- include: loadtest/results/comparison.md -->

![Reconnection burst, baseline](../loadtest/results/plots/reconnection_burst_baseline.png){width=80%}

## Appendix B. Check calculation (full)

<!-- include: docs/check_calculation.md -->

## Appendix C. Cost model line items and prices (generated)

<!-- include: costs/results.md -->

## Appendix D. Assumptions log

<!-- include: docs/assumptions.md -->

## Appendix E. Test evidence and clean-start reproducibility check

<!-- include: docs/submission_checklist.md -->

## Appendix F. AI usage log

<!-- include: docs/ai_usage.md -->
