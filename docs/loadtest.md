S = 7402

# Load testing at 2,000 carts

All figures below were measured on one laptop, with raw outputs in `loadtest/results/`. **They
show how this implementation behaves on this machine. They do not certify production capacity.**

## Summary

| Question | Answer |
|---|---|
| **Scenario A (mandatory):** 2,000 carts, 200 records/s | **Met in every configuration.** Throughput was 200.0 / 200.2 records/s, with 0 records lost. The final configuration had p50 22 ms and p95 670 ms. |
| Records lost or stored twice, in any of the 9 runs | **None.** In every run, rows = distinct identities with no seq gaps, and every acknowledged record is in PostgreSQL. |
| Where it breaks on this laptop | About **200 single-record requests/s**, or about **3,000 records/s** in 500-record batches. Beyond that, latency grows to client timeouts. |
| Reconnection burst | 360,000 backlog records from 200 carts. Stored at up to 3,081 records/s, but live uploads from the other 1,800 carts were delayed by tens of seconds while the backlog drained. **Not solved:** see *Improvements*. |

Production batching (6 records per request every 60 s) needs only 33 requests/s for
Scenario A. That is about a sixth of the single-record limit measured here.

## Method

- **Client:** `loadtest/locustfile.py`. One Locust user is one cart: its own `cart_id`
  (`<run>-0001`…), its own `stream_id` and its own seq counter.
  - Each cart samples a schema v2 record (about 290 B of JSON) every 10 s of wall time.
    Uploads are gzipped.
  - Each cart starts at a random phase within its sample interval and its upload interval.
  - Unacknowledged records are kept and resent. On 503 the cart waits for the larger of
    Retry-After and full-jitter backoff, as the gateway did (runs before revision `3ef63a4`;
    later runs add the jitter on top of Retry-After).
- **Scenarios:**

  | ID | Carts | Upload | Ramp | Steady | Purpose |
  |---|---|---|---|---|---|
  | A | 2,000 | every 60 s (~6 records) | 120 s | 600 s | Mandatory target, production batching |
  | A1x | 2,000 | every 10 s (1 record) | 120 s | 300 s | Same records/s, 6× the requests: the cost of not batching |
  | R | 2,000, including 200 reconnecting | 60 s | 120 s | 480 s | Reconnection burst |

  - **R in detail:** 200 carts, 10 % of the fleet, start with **1,800 buffered records each**,
    i.e. the D = 5 h outage. That's 360,000 records in total.
    - Their backlog timestamps are in the past, prefilled rather than accumulated over 5 real
      hours.
    - They reconnect at a random moment in their first 60 s, then drain in 500-record batches
      every 5 s, as the gateway does.
    - The other 1,800 carts upload normally throughout.
- **Measurement and reconciliation** (`loadtest/run.py`):
  - **Isolation:** each run uses its own cart-ID prefix, and is reconciled only against those rows.
  - **Throughput:** "achieved records/s" is read from **PostgreSQL** (`received_at` of stored
    rows). It covers the steady window, excluding the first 60 s after the ramp and the last 60 s.
  - **Latency:** p50/p95/p99 come from Locust, with statistics reset when the ramp ends.
  - **Resources:** `docker stats` for the API and DB containers, and psutil for the Locust
    process, sampled every 5 s.
  - **PostgreSQL counters:** transactions, inserted tuples, rollbacks and deadlocks.
- **Machine:**
  - Apple M1 MacBook Air, 8 cores (4 performance + 4 efficiency), 8 GB RAM, fanless, macOS 27.2.
  - Docker Desktop VM with 8 vCPUs and 3.8 GiB, running PostgreSQL 16 and the API.
  - Locust runs on the same machine, so the client and server compete for CPU.
  - Runs are at most 13 minutes long, so slow effects such as autovacuum, table growth and
    WAL/checkpoint cycles are only partly exercised.

Reproduce (about 30 min for all three; each run is independent):

```bash
docker compose up -d
.venv/bin/pip install -r loadtest/requirements.txt
.venv/bin/python -m loadtest.run --scenario A --carts 2000 --ramp-s 120 --steady-s 600
.venv/bin/python -m loadtest.run --scenario A1x --carts 2000 --ramp-s 120 --steady-s 300 --upload-interval-s 10
.venv/bin/python -m loadtest.run --scenario R --carts 2000 --ramp-s 120 --steady-s 480 --burst-carts 200 --burst-backlog 1800
.venv/bin/python -m loadtest.report        # comparison.md + plots
```

## Configurations tested

Every configuration and its results are kept.

| Configuration | What it is | Run IDs |
|---|---|---|
| **Baseline** | 1 uvicorn worker, uvicorn access log on | `A12032210`, `A1x12032236`, `R12032252` |
| **Attempt 1 (failed)** | 4 uvicorn workers, access log off | `*4w*` |
| **Final** | 4 gunicorn workers + per-process load shedding (at most 4 ingest requests in flight; beyond that, an immediate 503 with `Retry-After: 5`) | `*4s*` |

## Results

| Run | API configuration | Expected rec/s | Achieved rec/s (steady, from PostgreSQL) | HTTP req/s | p50 / p95 / p99 ms | Failed / total requests | Acked | Rows | Duplicates absorbed | Gaps | API CPU avg / max % | DB CPU avg / max % | Locust CPU max % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | baseline | 200 | **200.0** | 33.3 | 20 / 1,100 / 9,300 | 0 / 19,985 | 125,906 | 125,906 | 0 | 0 | 37 / 208 | 7 / 47 | 23 |
| A1x | baseline | 200 | 193.2 | 189.5 | 330 / 13,000 / 14,000 | 0 / 56,839 | 69,728 | 70,678 | 0 | 0 | 99 / 133 | 30 / 58 | 43 |
| R | baseline | 200 + backlog | — | 40.7 | 29,000 / 30,000 / 30,000 | 9,662 / 19,536 | 461,549 | 461,549 | 110,350 | 0 | 83 / 113 | 15 / 64 | 31 |
| A | attempt 1 | 200 | 200.0 | 33.3 | 17 / 34 / 92 | 0 / 19,988 | 125,906 | 125,906 | 0 | 0 | 38 / 396 | 7 / 132 | 20 |
| A1x | attempt 1 | 200 | 198.4 | 153.9 | 6,200 / 27,000 / 30,000 | 1,160 / 46,163 | 69,576 | 70,645 | 1,134 | 0 | 306 / 499 | 118 / 298 | 84 |
| R | attempt 1 | 200 + backlog | — | 30.7 | 10,000 / 30,000 / 34,000 | 14,741 / 14,741 | 17,520 | 115,455 | 0 | 0 | 468 / 797 | 95 / 1,241 | 68 |
| A | **final** | 200 | **200.2** | 34.7 | 22 / 670 / 1,500 | 891 / 20,840 | 125,964 | 125,964 | 0 | 0 | 81 / 544 | 27 / 255 | 29 |
| A1x | **final** | 200 | 199.3 | 199.8 | 17 / 2,800 / 5,700 | 3,698 / 59,944 | 69,610 | 70,267 | 0 | 0 | 126 / 573 | 22 / 207 | 66 |
| R | **final** | 200 + backlog | — | 43.7 | 4,900 / 36,000 / 49,000 | 14,768 / 20,995 | 382,669 | 397,023 | 51,146 | 0 | 462 / 1,186 | 137 / 643 | 51 |

**How to read the columns:**
- **Failed requests** include 503s from shedding. Those records stay with the cart and are resent;
  none are lost.
- **Rows > Acked** means records the server committed whose ack the client never received (it
  timed out, or the request was in flight when the test stopped). They are retried and answered
  `duplicate`; the "Duplicates absorbed" column counts those.
- **CPU % is per core:** 100 % is one core, and the Docker VM has 8.

| Burst run | Backlog records stored (of 360,000) | Last backlog record stored at | Peak records/s (10 s mean) |
|---|---|---|---|
| R baseline | **360,000** | 568 s after test start | 3,081 |
| R attempt 1 | 114,000 | 839 s | 2,250 |
| R final | 309,100 when the run ended | 605 s | 2,850 |

**Plots in `loadtest/results/plots/`:**
- `throughput_A_*.png`: records/s from PostgreSQL, with the expected-rate line;
- `latency_A_*.png`: p95 over time;
- `latency_by_scenario.png`: p50/p95/p99, baseline vs final;
- `reconnection_burst_*.png`: records/s and live vs backlog p95 during the burst.

## Findings

1. **The required load is easy for this design.** With 60 s batching, Scenario A needs
   33 requests/s.
   - In the baseline run, the API averaged 0.4 of a core and PostgreSQL under 0.1.
   - The table grew by 402–436 B per row, indexes included, across the steady A runs. The highest
     figure, 436, feeds the Stage 10 storage model.
2. **Batching is what makes it easy.** The same 200 records/s sent one per request (A1x) needed
   190 requests/s, and saturated the single worker at 99 % of a core: p50 rose from 20 ms to 330 ms,
   and p95 to 13 s.
   **On this hardware, the per-request cost (HTTP, gzip, JSON, validation, one transaction)
   dominates, not the per-record cost.**
3. **Scenario A's tail in the baseline was a ~40 s stall, not load.**
   - API handler time rose to 4.4 s between about 22:17:30 and 22:18:10 UTC, three minutes into
     a timed PostgreSQL checkpoint. Before and after, handler p50 was 11–13 ms. Neither the API
     nor the DB logged an error.
   - Probable cause: an I/O pause in the Docker VM during the checkpoint. **Unproven.**
   - With load shedding, the equivalent stalls in the final A run produced 891 fast 503s
     (retried, nothing lost) instead of 9 s waits: p99 fell from 9.3 s to 1.5 s.
4. **Attempt 1 failed in an instructive way.**
   - uvicorn's multi-worker supervisor pings each worker and **kills any that doesn't answer
     within 5 s**. Under saturation it killed busy workers 27 times, resetting every connection
     on them (`HTTP 0`); clients retried, adding more load.
   - Those runs also started right after the laptop woke from sleep, while it was in use.
   - The kill is not configurable in uvicorn 0.34. **Fix:** gunicorn now supervises the workers,
     with a 60 s worker timeout.
5. **Load shedding helps until the machine itself is saturated.**
   - **A1x:** 199.3 of 200 records/s, against 193.2 in the baseline. p50 fell from 330 ms to
     17 ms, and p95 from 13 s to 2.8 s.
   - **R:** the client and both containers compete for the same 8 cores, so the burst
     saturates the machine itself, not just the API.
   - **The admission limit was tuned once.** The first value, 15 requests per worker, still let
     500-event batches queue behind Python's GIL for 18 s at p95 in a smoke run. 4 brought that
     to 2.6 s, so 4 is used.
6. **Reconnection burst: no data lost, but a backlog drain degrades live data.**
   - **Baseline:** stored all 360,000 records in about 9.5 min. Live uploads waited up to the
     30 s client timeout for about 6 minutes, and **110,350 records were resent** after their
     batches timed out, though they had already committed.
   - **Final:** cut duplicates to 51,146, but throughput collapsed between about 150 and 350 s.
     By the end, 71 carts had nothing stored: 65 of the 1,800 live carts and 6 of the 200
     reconnecting ones. Repeated 503s had pushed their exponential backoff towards 300 s.
   - Handler times of up to 57 s in that window suggest the resent batches waited on row locks
     held by the original, still-running transactions for the same keys. That's a hypothesis
     consistent with the duplicate count, not a proven cause.
   - **Overall:** shedding without priorities treats a 5-hour-old backlog batch the same as a
     live reading.
7. **No deadlocks in any run.** The seq-ordered inserts held up: the PostgreSQL deadlock
   counter stayed at 0 throughout. Rollbacks appear only where shedding or timeouts occurred.

## Bottlenecks and improvements (not implemented; see the Stage 11 cut list)

| Bottleneck | Improvement | Expected effect |
|---|---|---|
| Per-request CPU (Python parsing and validation, one transaction per request) | Keep 60 s batching in the protocol. A cheaper bulk path: orjson, a single `INSERT … SELECT FROM unnest(...)`. | Fewer CPU-seconds per record. Not measured. |
| A backlog drain competing with live data | **Two admission classes:** batches whose newest record is fresh are always admitted, and backlog batches share a small pool. Or have the server advise the drain rate per cart. | Live data stays fast during a burst. |
| Repeated 503s push carts to the 300 s backoff cap | Cap backoff lower after 503 + Retry-After (the server said when to return). Smaller drain batches (100). | No cart starves. |
| Client timeout shorter than server work under load, so committed work is resent | A server-side statement timeout below the client timeout. Admission limits sized so admitted work completes. | Duplicates fall towards zero. |
| Client and server on one laptop | Run Locust on a separate host. Production runs the API on its own instances (Stage 10). | Removes the measurement interference seen in A1x and R. |

## Limitations

- **Single machine:** client, API and database on one fanless laptop. It heats up under
  sustained load, and macOS may throttle without logging a thermal warning; none was recorded.
- **Short runs:** at most 13 minutes, which doesn't show long-term table growth, autovacuum
  cycles or index bloat.
- **Run conditions differ:**
  - The baseline runs were at night.
  - Attempt 1 ran just after the laptop woke from sleep, while it was in use.
  - The final runs used `caffeinate`, on battery, then charging.
- **Locust is near its limit** in the unbatched runs (up to 84 % of a core), so those latencies
  partly include client-side delay.
- **Not tested:** TLS. Real cellular latency and loss are not modelled.

## Clean-start rerun (Stage 11)

The README command for Scenario A was rerun on 2026-12-04 in a fresh copy of the repository,
with a fresh virtualenv, a fresh Compose project and an empty database volume. It used the same
laptop and the final configuration (4 gunicorn workers + shedding). Raw output:
`loadtest/results/clean_start/`.

| Run | Records/s (PostgreSQL) | HTTP req/s | p50 / p95 / p99 ms | Failed (all 503 sheds) / total | Acked = rows = distinct | Gaps |
|---|---:|---:|---|---|---|---:|
| A, 2,000 carts, exact README command | **200.0** | 33.3 | 18 / 74 / 160 | 8 / 19,992 | 125,793 | 0 |

Throughput, integrity and latency all reproduced; latency was better than in the Stage 9 run.

**A design flaw found while reviewing the retry path:**
- Gateways and the Locust client wait `max(Retry-After, jitter)` after a 503.
- For the first retries, the jitter is uniform over 0–4 s, which is always below the fixed
  `Retry-After: 5`.
- So every cart shed in the same moment returns exactly 5 s later, together: a synchronised retry
  wave.
- **Fixed in revision `3ef63a4`:** gateways and the load client now wait `Retry-After` plus
  full-jitter backoff (capped at 300 s). Tests check that 50 carts shed together spread their first
  retry over 7–11 s with none at exactly Retry-After. The reconnection burst was not re-run with
  the fix, so its effect on burst recovery is not measured.

## Final run on the submitted code (revision `559280b`)

One 2,000-cart run after the schema v3, event registry, retry and reconciliation changes. Same
laptop and command as Scenario A, plus a 120 s drain phase in which carts stop sampling but keep
uploading. Raw output: `loadtest/results/A12041047/`. The earlier runs above are kept unchanged.

| | Final (`559280b`) | Previous final config (A4s12040550) | Clean start (A12040829) |
|---|---:|---:|---:|
| Records/s (PostgreSQL, steady window) | **199.2** | 200.2 | 200.0 |
| HTTP requests/s | 40.1 | 34.7 | 33.3 |
| p50 / p95 / p99 | 33 ms / **3.7 s / 14 s** | 22 / 670 / 1,500 ms | 18 / 74 / 160 ms |
| Requests shed (503), of total | **2,776 / 24,057 (11.5 %)** | 891 / 20,840 | 8 / 19,992 |
| API / DB CPU, average | 1.27 / 0.30 cores | 0.81 / 0.27 | — |
| Deadlocks | 0 | 0 | 0 |

**Reconciliation by event identity** (new in this run). Every cart reports how many seqs it
generated, how far it was acknowledged, and what was still buffered. Each identity is checked
against PostgreSQL:

| Quantity | Count |
|---|---:|
| Unique records generated | 131,699 |
| Transmission attempts (records sent, including resends after 503) | 149,746 |
| Persisted (distinct identities in PostgreSQL) | 131,699 |
| Acknowledged (`stored` or `duplicate`) | 131,699 |
| Acknowledged but not persisted | 0 |
| Duplicate transmissions answered `duplicate` | 0 |
| Conflicts / permanently rejected | 0 / 0 |
| Pending in carts after the drain phase | 0 |
| Unaccounted (generated − persisted − still buffered − rejected) | **0** |
| Carts with zero stored records | 0 of 2,000 |

**What this shows and doesn't:**
- **No record was lost** in this run: every generated identity was persisted exactly once and
  acknowledged, and nothing was left buffered. The 18,047 resends after 503s were all retries of
  records the server had not stored.
- **Latency regressed and is not explained.** p95 rose to 3.7 s and 11.5 % of requests were shed,
  against 670 ms in the previous final-configuration run. Candidates, none verified:
  - the database is larger: 3.2 million telemetry rows plus a 0.7 GB registry;
  - the registry adds +12 % per new-event batch (measured below);
  - laptop conditions (the run followed hours of builds and tests).

  Throughput held at 199.2 of 200 records/s.
- **Not re-run with the new code:** the reconnection burst and the 4,000-cart stress test. The
  effect of the retry fix on burst recovery is therefore not measured.

**Registry overhead:**
- **Storage under live ingestion:** the registry grew by 25,313,280 B for 131,699 identities,
  **192 B per record**; telemetry grew by 401 B per record. The backfill measured 219 B per
  identity; the cost model uses 219.
- **Latency:** `docs/measurements/registry_overhead.json`, from `cd backend &&
  ../.venv/bin/python -m tools.registry_overhead`. It ran 1,500 batches of 6 events per path,
  interleaved, on the same database, one connection:

  | Path | New events: mean / p95 per batch | Duplicate resend: mean |
  |---|---:|---:|
  | Without registry | 14.7 / 31.6 ms | 15.4 ms |
  | With registry | 16.5 / 35.9 ms (**+11.8 %**) | 11.4 ms (−25.8 %) |

  Resends are cheaper with the registry: the duplicate check reads a narrow table instead of
  attempting a telemetry insert.

