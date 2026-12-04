S = 7402

# Reliability: guarantees, failure modes and evidence

## Guarantees

| Guarantee | Mechanism |
|---|---|
| **At-least-once delivery** from gateway to PostgreSQL | Every sample is committed to the SQLite outbox (`synchronous=FULL`) before any upload. It is deleted only after an ack whose `seq` matches. |
| **Idempotent storage** | The event identity `(cart_id, stream_id, seq)` is the primary key of `event_registry`, written in the same transaction as `telemetry` and kept for 400 days, after hot storage drops the row. `INSERT … ON CONFLICT DO NOTHING` plus a payload-hash comparison classifies each retry as `duplicate` or `conflict`. |
| **No ack without durability** | A 200 response is built only after `COMMIT` returns. Any database error, including one raised *at* commit, returns 503 with no per-event results. |
| **Latest state never regresses** | The `carts` upsert only moves forward: same stream with a higher seq, or a different stream with a later device time. |

**This is not exactly-once delivery.** The network can deliver a batch more than once, and the
gateway will resend after a lost ack. "Exactly once" holds only for what is *stored*: each
identity has one row. The guarantee breaks if the gateway's flash is lost or the outbox overflows
its capacity of 8,640 samples (24 h), because the oldest samples are then evicted and counted.

## End-to-end suite (`e2e/`)

```bash
docker compose up -d db
.venv/bin/pytest e2e          # ~60 s; uses database cartdb_e2e, never dev or unit-test data
```

The suite runs the real system as separate processes:
- **API:** the real application under uvicorn, which tests can SIGKILL and restart.
- **Gateways:** real `simulator.gateway` processes with SQLite outboxes on disk.
- **PostgreSQL:** reached through a TCP proxy that tests can cut (`e2e/proxy.py`).

Every scenario ends by **reconciling against PostgreSQL directly**: rows = distinct seqs =
seq range, with no gaps. HTTP responses are never taken as proof.

| Scenario | Fault | Must hold |
|---|---|---|
| Schema compatibility | A v1 dataset gateway and a v2 synthetic gateway run side by side | Both stored completely. v1 rows have NULL for every v2-only field: nothing is invented. |
| Device outage + crash | Gateway offline, then SIGKILLed mid-run; restarted online | Buffered samples survive the kill. One stream, boots 1 and 2, contiguous seqs. |
| API crash | API SIGKILLed during uploads for 3 s, then restarted | The gateway records failures, then drains. 1,500/1,500 stored, no gaps. |
| Database outage | All DB connections cut | `POST` returns 503 with Retry-After, `/ready` returns 503, `/health` returns 200. The gateway keeps all 120 events. After restore it drains, with no gaps. |
| **Commit fails after inserts** | A deferred constraint trigger raises at `COMMIT` | 503, 0 rows, all 50 events kept in the outbox. The API log confirms the failure came from the commit. After the fault clears, 50/50 are stored. |
| Lost acks | 50 % of acks dropped | Every event is acknowledged exactly once in the end (stored + duplicate = 1,000). 1,000 rows. |
| Concurrent retries | 8 identical 200-event batches over HTTP at once | Each seq is `stored` by exactly one response. 200 rows. |
| Out-of-order batches | seq 101–200 committed before 1–100 | Latest state stays at seq 200. |
| Fleet-state consistency | 3 dataset carts with 30 % ack loss and an API SIGKILL | Each `carts.latest_*` row equals its newest stored reading. `/latest` and the overview agree. |
| Delivery history | Synthetic delivery over a gateway-uploaded hour | The temperature record's sample count equals PostgreSQL's count for the window. Coverage ≥ 99 %. |

**Evidence the commit test is meaningful.** I temporarily changed `ingest.py` to acknowledge
even when the commit failed. The test then failed (`200 != 503`). The original code was restored.

## Observability

- **Logs:** JSON, one object per line on stdout (`app/logs.py`).
  - Every request gets an `X-Request-ID`. An incoming one is honoured, otherwise one is generated.
    It is echoed in the response and attached to every log line written while serving that request.
  - Each ingest request writes one line:
    - `ingest committed`: status, cart_id, stream_id, events, ms, and counts per status;
    - `ingest rejected`: 4xx with the reason;
    - `ingest failed, nothing stored`: 503 with the stack trace.

  Captured output from one batch sent twice (the retry is answered as duplicates):

  ```json
  {"ts": "2026-12-03T21:58:49.260+00:00", "level": "INFO", "logger": "app.ingest", "msg": "ingest committed", "request_id": "5096207440cf4e7b", "status": 200, "cart_id": "cart-030", "stream_id": "c713f9a2-bf93-4016-b7a1-8bb97f023206", "events": 6, "ms": 58.2, "counts": {"stored": 6}}
  {"ts": "2026-12-03T21:58:49.279+00:00", "level": "INFO", "logger": "app.ingest", "msg": "ingest committed", "request_id": "13b8f77453a94bc5", "status": 200, "cart_id": "cart-030", "stream_id": "c713f9a2-bf93-4016-b7a1-8bb97f023206", "events": 6, "ms": 15.9, "counts": {"duplicate": 6}}
  ```
- **Metrics:** `GET /v1/ingest/metrics` gives response and event-status counters, and latency
  p50/p95/p99 over the last 2,000 requests. Events stored per minute come from PostgreSQL. The
  Engineering view shows them.
- **Health:** `/health` is liveness and never touches the database. `/ready` is readiness and
  runs `SELECT 1`. A database outage should take the instance out of the load balancer, not
  restart it.

## Known failure modes and remaining limitations

| Failure | Behaviour | Remaining risk / production change |
|---|---|---|
| Gateway storage lost or corrupted | Pending samples are lost. A new outbox creates a new `stream_id`, so no identity is ever reused. | Use industrial flash, and alert on a cart whose stream changes. |
| Outage longer than 24 h | The oldest samples are evicted and counted in `evicted`. | The count is reported but not yet uploaded. Production should send `evicted` in the envelope so gaps are explained. |
| Device clock wrong | The reading is stored and flagged (`clock_*`, `ts_gap`, `ts_regression`). Connectivity uses server time. | Delivery windows use device time, so a large clock error misplaces readings. The cart should sync time on every ack. |
| Stuck or faulty sensor | Flagged, excursions marked `suspect`, records `quality_suspect`. | Detection is heuristic (5 °C step, 30 identical samples). |
| Database down | 503, gateways back off with jitter and keep buffering. | A single PostgreSQL instance. Production uses Multi-AZ (Stage 10). |
| Ingest overload | More than 4 requests in flight per API process: an immediate 503 with `Retry-After: 5`, nothing stored. Gateways keep the events and come back later (`docs/loadtest.md`). | No priority: a backlog batch and a live reading are shed alike. |
| API crash mid-request | The transaction is rolled back by PostgreSQL. The gateway sees a network error and retries. | None for data. In-process metrics reset. |
| Poison event (invalid) | `invalid`: final, moved to the gateway's dead-letter table, other events still stored. | The dead-letter table isn't uploaded for diagnosis yet. |
| Same seq, different payload | `conflict`: the first version is kept, the second is audited in `ingest_conflicts`. | Needs an alert. It means a gateway bug or a reused identity. |

**What the e2e suite does not prove:**
- **Power loss:** SIGKILL is not power loss. `synchronous=FULL` is relied on for that, and was
  not tested on real flash.
- **Real network behaviour:** the cellular link is simulated by a flag, and the proxy is not
  real packet loss or latency.
- **Durations:** the runs are accelerated, not real-duration endurance tests.
