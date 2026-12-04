S = 7402

# Load testing at 2,000 and 4,000 carts

All figures below were measured on one laptop, with raw outputs in `loadtest/results/`. **They
show how this implementation behaves on this machine. They do not certify production capacity.**

## Summary

| Question | Answer |
|---|---|
| **Scenario A (mandatory):** 2,000 carts, 200 records/s | **Met in every configuration.** Throughput was 200.0 / 200.2 records/s, with 0 records lost. The final configuration had p50 22 ms and p95 670 ms. |
| **Scenario B (stress):** 4,000 carts, 400 records/s | **Met.** Throughput was 400.0 / 400.1 records/s, with p50 15 ms and p95 39 ms. |
| Records lost or stored twice, in any of the 15 runs | **None.** In every run, rows = distinct identities with no seq gaps, and every acknowledged record is in PostgreSQL. |
| Where it breaks on this laptop | About **200–250 single-record requests/s**, or about **3,000 records/s** in 500-record batches. Beyond that, latency grows to client timeouts. |
| Reconnection burst | 360,000 backlog records from 200 carts. Stored at up to 3,081 records/s, but live uploads from the other 1,800 carts were delayed by tens of seconds while the backlog drained. **Not solved:** see *Improvements*. |

Production batching (6 records per request every 60 s) needs only 33 requests/s for
Scenario A and 67 requests/s for Scenario B. That is under a third of the single-record limit
measured here.

## Method

- **Client:** `loadtest/locustfile.py`. One Locust user is one cart: its own `cart_id`
  (`<run>-0001`…), its own `stream_id` and its own seq counter.
  - Each cart samples a schema v2 record (about 290 B of JSON) every 10 s of wall time.
    Uploads are gzipped.
  - Each cart starts at a random phase within its sample interval and its upload interval.
  - Unacknowledged records are kept and resent. On 503 the cart waits for the larger of
    Retry-After and full-jitter backoff, as the gateway does.
- **Scenarios:**

  | ID | Carts | Upload | Ramp | Steady | Purpose |
  |---|---|---|---|---|---|
  | A | 2,000 | every 60 s (~6 records) | 120 s | 600 s | Mandatory target, production batching |
  | B | 4,000 | every 60 s | 180 s | 600 s | Double scale |
  | A1x, B1x | 2,000 / 4,000 | every 10 s (1 record) | 120 / 180 s | 300 s | Same records/s, 6× the requests: the cost of not batching |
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

Reproduce (about 52 min for all five; each run is independent):

```bash
docker compose up -d
.venv/bin/pip install -r loadtest/requirements.txt
.venv/bin/python -m loadtest.run --scenario A --carts 2000 --ramp-s 120 --steady-s 600
.venv/bin/python -m loadtest.run --scenario B --carts 4000 --ramp-s 180 --steady-s 600
.venv/bin/python -m loadtest.run --scenario A1x --carts 2000 --ramp-s 120 --steady-s 300 --upload-interval-s 10
.venv/bin/python -m loadtest.run --scenario B1x --carts 4000 --ramp-s 180 --steady-s 300 --upload-interval-s 10
.venv/bin/python -m loadtest.run --scenario R --carts 2000 --ramp-s 120 --steady-s 480 --burst-carts 200 --burst-backlog 1800
.venv/bin/python -m loadtest.report        # comparison.md + plots
```

## Configurations tested

Every configuration and its results are kept.

| Configuration | What it is | Run IDs |
|---|---|---|
| **Baseline** | 1 uvicorn worker, uvicorn access log on | `A12032210`, `B12032222`, `A1x12032236`, `B1x12032244`, `R12032252` |
| **Attempt 1 (failed)** | 4 uvicorn workers, access log off | `*4w*` |
| **Final** | 4 gunicorn workers + per-process load shedding (at most 4 ingest requests in flight; beyond that, an immediate 503 with `Retry-After: 5`) | `*4s*` |

## Results

| Run | API configuration | Expected rec/s | Achieved rec/s (steady, from PostgreSQL) | HTTP req/s | p50 / p95 / p99 ms | Failed / total requests | Acked | Rows | Duplicates absorbed | Gaps | API CPU avg / max % | DB CPU avg / max % | Locust CPU max % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | baseline | 200 | **200.0** | 33.3 | 20 / 1,100 / 9,300 | 0 / 19,985 | 125,906 | 125,906 | 0 | 0 | 37 / 208 | 7 / 47 | 23 |
| B | baseline | 400 | **400.0** | 66.6 | 16 / 39 / 64 | 0 / 39,974 | 263,991 | 263,991 | 0 | 0 | 39 / 59 | 6 / 28 | 20 |
| A1x | baseline | 200 | 193.2 | 189.5 | 330 / 13,000 / 14,000 | 0 / 56,839 | 69,728 | 70,678 | 0 | 0 | 99 / 133 | 30 / 58 | 43 |
| B1x | baseline | 400 | 375.9 | 190.9 | 10,000 / 30,000 / 30,000 | 24,579 / 57,284 | 129,855 | 138,798 | 11,028 | 0 | 107 / 127 | 38 / 107 | 59 |
| R | baseline | 200 + backlog | — | 40.7 | 29,000 / 30,000 / 30,000 | 9,662 / 19,536 | 461,549 | 461,549 | 110,350 | 0 | 83 / 113 | 15 / 64 | 31 |
| A | attempt 1 | 200 | 200.0 | 33.3 | 17 / 34 / 92 | 0 / 19,988 | 125,906 | 125,906 | 0 | 0 | 38 / 396 | 7 / 132 | 20 |
| B | attempt 1 | 400 | 399.9 | 66.7 | 21 / 7,000 / 12,000 | 0 / 39,993 | 263,972 | 263,972 | 0 | 0 | 144 / 561 | 39 / 334 | 43 |
| A1x | attempt 1 | 200 | 198.4 | 153.9 | 6,200 / 27,000 / 30,000 | 1,160 / 46,163 | 69,576 | 70,645 | 1,134 | 0 | 306 / 499 | 118 / 298 | 84 |
| B1x | attempt 1 | 400 | 395.7 | 129.1 | 28,000 / 32,000 / 40,000 | 26,526 / 38,734 | 81,392 | 116,267 | 18,766 | 0 | 370 / 768 | 148 / 1,747 | 91 |
| R | attempt 1 | 200 + backlog | — | 30.7 | 10,000 / 30,000 / 34,000 | 14,741 / 14,741 | 17,520 | 115,455 | 0 | 0 | 468 / 797 | 95 / 1,241 | 68 |
| A | **final** | 200 | **200.2** | 34.7 | 22 / 670 / 1,500 | 891 / 20,840 | 125,964 | 125,964 | 0 | 0 | 81 / 544 | 27 / 255 | 29 |
| B | **final** | 400 | **400.1** | 66.9 | 15 / 39 / 140 | 147 / 40,146 | 264,043 | 264,043 | 0 | 0 | 49 / 215 | 11 / 98 | 29 |
| A1x | **final** | 200 | 199.3 | 199.8 | 17 / 2,800 / 5,700 | 3,698 / 59,944 | 69,610 | 70,267 | 0 | 0 | 126 / 573 | 22 / 207 | 66 |
| B1x | **final** | 400 | 243.4 | 242.0 | 3,700 / 32,000 / 50,000 | 37,442 / 72,596 | 116,716 | 123,718 | 1,973 | 0 | 341 / 790 | 79 / 310 | 84 |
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
- `throughput_A_vs_B_*.png`: records/s from PostgreSQL, with the expected-rate lines;
- `latency_A_vs_B_*.png`: p95 over time;
- `latency_by_scenario.png`: p50/p95/p99, baseline vs final;
- `reconnection_burst_*.png`: records/s and live vs backlog p95 during the burst.

## Findings

1. **The required load is easy for this design.** With 60 s batching, Scenario B needs
   67 requests/s.
   - The API averaged 0.4–0.5 of a core and PostgreSQL about 0.1.
   - Its table grew by 101–110 MB per 264,000 rows, about 400 B per row including indexes.
     That figure feeds the Stage 10 storage model.
2. **Batching is what makes it easy.** The same 200 records/s sent one per request (A1x) needed
   190 requests/s, and saturated the single worker at 99 % of a core: p95 rose from 39 ms to 13 s.
   **On this hardware, the per-request cost (HTTP, gzip, JSON, validation, one transaction)
   dominates, not the per-record cost.**
3. **Scenario A's tail in the baseline was a ~40 s stall, not load.**
   - API handler time rose to 4.4 s between about 22:17:30 and 22:18:10 UTC, three minutes into
     a timed PostgreSQL checkpoint. Before and after, handler p50 was 11–13 ms. Neither the API
     nor the DB logged an error.
   - Probable cause: an I/O pause in the Docker VM during the checkpoint. **Unproven.**
   - B, which ran later at twice the load, had no such stall.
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
   - **B1x and R:** the client and both containers compete for the same 8 cores. Locust itself
     peaked at 84–91 % of a core, the API at up to 7.9 cores and PostgreSQL at up to 6.4.
     Neither configuration sustains B1x; the final one is worse at 243 records/s.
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
| Client and server on one laptop | Run Locust on a separate host. Production runs the API on its own instances (Stage 10). | Removes the measurement interference seen in B1x and R. |

## Limitations

- **Single machine:** client, API and database on one fanless laptop. It heats up under
  sustained load, and macOS may throttle without logging a thermal warning; none was recorded.
- **Short runs:** at most 13 minutes, which doesn't show long-term table growth, autovacuum
  cycles or index bloat.
- **Run conditions differ:**
  - The baseline runs were at night.
  - Attempt 1 ran just after the laptop woke from sleep, while it was in use.
  - The final runs used `caffeinate`, on battery, then charging.
- **Locust is near its limit** in the unbatched 4,000-cart runs (84–91 % of a core), so those
  latencies partly include client-side delay.
- **Not tested:** TLS. Real cellular latency and loss are not modelled.

## Clean-start rerun (Stage 11)

The README commands were rerun on 2026-12-04 in a fresh copy of the repository, with a fresh
virtualenv, a fresh Compose project and an empty database volume. It used the same laptop and the
final configuration (4 gunicorn workers + shedding). Raw outputs: `loadtest/results/clean_start/`.

| Run | Records/s (PostgreSQL) | HTTP req/s | p50 / p95 / p99 ms | Failed (all 503 sheds) / total | Acked = rows = distinct | Gaps |
|---|---:|---:|---|---|---|---:|
| A, 2,000 carts, exact README command | **200.0** | 33.3 | 18 / 74 / 160 | 8 / 19,992 | 125,793 | 0 |
| B, 4,000 carts, exact README command | **399.1** | 81.4 | 55 / **16,000** / 17,000 | 11,424 / 48,858 | 264,375 | 0 |
| B, 4,000 carts, 120 s steady (smoke) | (window too short) | 90.3 | 1,100 / 10,000 / 11,000 | 3,473 / 10,812 | 71,712 | 0 |

**Reproduced:**
- **Throughput:** both targets.
- **Integrity:** every acknowledged record stored once, no gaps.
- **Scenario A:** its latency reproduced, and was better than the Stage 9 run.

**Not reproduced: Scenario B's latency.** p95 was 16 s, against 39 ms in Stage 9.

**What the API logs show:**
- **The slowdown came in episodes.** In three windows of about one minute (08:53, 08:55–56,
  08:59–09:00 UTC), server handler p50 rose from 9 ms to 190–290 ms, with a maximum of 2.9 s.
  Between them, handler p50 was 9–14 ms.
- **Autovacuum:** it processed the cart-state table at 08:52 and `telemetry` at 08:58, which may
  explain two of the episodes. **Unproven.**
- **Client latency far exceeded handler time.** The handler never took more than 3 s, while clients
  saw a 16 s p95. Most of the client delay is therefore queueing before the handler and retries,
  not database work.
- **The retries synchronise.** Gateways and the Locust client wait `max(Retry-After, jitter)`.
  For the first retries, the jitter (0–4 s) is below the fixed `Retry-After: 5`, so every shed cart
  returns exactly 5 s later, all at once. The API log shows these waves, for example 1,113 sheds in
  one 10 s bucket.

  **This is a design flaw:** jitter should be added on top of `Retry-After`. It is now part of
  cut list item 2.

**Conclusion:** at 4,000 carts on this laptop, latency depends on transient database pauses,
which the retry rule amplifies. **The Stage 9 p95 of 39 ms should not be quoted without this
rerun.**
