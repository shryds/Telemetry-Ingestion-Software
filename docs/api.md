S = 7402

# Fleet API

- **Machine-readable spec:** [`openapi.json`](openapi.json). Regenerate it with
  `cd backend && ../.venv/bin/python -m tools.export_openapi`.
- **Interactive docs:** `http://localhost:8000/docs` while the API is running.
- **Code:** `backend/app/fleet.py`, `backend/app/deliveries.py`, `backend/app/quality.py`.
- **Ingestion** (`POST /v1/telemetry`) is described in [`protocol.md`](protocol.md).

Every timestamp is ISO 8601 in UTC. Query parameters `from` and `to` must include a timezone,
e.g. `2026-12-03T10:00:00Z`.

## Two clocks

| Field | Meaning | Used for |
|---|---|---|
| `device_ts` | When the cart took the reading, by the cart's clock | History, charts, excursions, delivery windows: when the goods experienced the temperature |
| `received_at` | When the server stored the reading | Connectivity, ingestion monitoring |

**Connectivity never uses device time.** A cart's clock can be wrong (cart 36 jumped 37 minutes)
and data can arrive hours late after an outage. `data_lag_s` = latest `received_at` − latest
`device_ts`. It is large while a backlog is being uploaded.

## Status definitions

All statuses are computed at request time from the `carts` table.

| Status | Rule |
|---|---|
| `online` | Last contact ≤ 180 s ago. That's 3 missed uploads at the normal 60 s interval. |
| `delayed` | Last contact ≤ 15 min ago |
| `offline` | Last contact > 15 min ago |
| `temp_status` | `in_range` if 2 ≤ latest cabin temperature ≤ 8 °C; `out_of_range` otherwise; `unknown` if null |
| battery `level` | `critical` < 10 %, `low` < 20 %, else `ok`; `unknown` if no reading |
| sensor `stuck` | The 30 latest readings (5 min) are bit-identical. Healthy carts in the dataset never repeat a value more than 5 times. |

"Contact" means any valid ingestion request, including a request containing only duplicates.

The thresholds are settings in `app/config.py`.

## Excursions

An excursion is a run of consecutive readings outside 2–8 °C. A missing reading ends it.

| Classification | Rule |
|---|---|
| `suspect` | The step into or out of the episode was flagged `suspect_step` (> 5 °C in 10 s). A cabin can't change temperature that fast, so this is a sensor fault (cart 30). |
| `credible` | Otherwise. Treated as a real cold-chain breach. |

**Classification uses up to 12 h of readings either side of the requested window.** Otherwise a
window lying entirely inside a fault would never see the flagged entry or exit step. That
happened with the real dataset: synthetic delivery `SYN-030-2` sat inside cart 30's 3-hour
sensor fault and was first reported as a credible 90-minute breach. Episodes are then clipped to
the requested window when counting samples and duration.

## Endpoints

| Method and path | Purpose | Main parameters |
|---|---|---|
| `GET /health` | Liveness, with no database access | |
| `GET /ready` | Readiness: whether the database answers | |
| `GET /v1/fleet/overview` | Totals by connectivity, temperature (credible / suspect), battery; stuck sensors; events received in the last 5 min and last hour | |
| `GET /v1/carts` | Paginated fleet table | `q` (substring of cart_id), `status`, `temp_status`, `battery`, `sort` (`cart_id`, `last_received_at`, `cabin_temp_c`, `soc_pct`), `order`, `limit` ≤ 500, `offset` |
| `GET /v1/carts/{id}` | Summary, plus battery drain over the last hour and hours to empty, sensor health, and the current excursion | |
| `GET /v1/carts/{id}/latest` | Latest stored reading with every field | |
| `GET /v1/carts/{id}/telemetry` | Raw history, keyset-paginated | `from`, `to`, `time_field` (`device_ts` or `received_at`), `limit` ≤ 5000, `cursor` |
| `GET /v1/carts/{id}/telemetry/series` | Downsampled history for charts: min/avg/max temperature, SOC, door samples, compressor duty, flagged samples | `from`, `to`, `bucket_s` (10 s – 1 day, ≤ 5,000 buckets) |
| `GET /v1/carts/{id}/excursions` | Excursion episodes | `from`, `to`, `classification` |
| `GET /v1/ingest/metrics` | Ingestion counters for this API process (responses, event statuses, latency p50/p95/p99 over the last 2,000 requests) plus events stored per minute for 15 min from PostgreSQL | |
| `GET /v1/fleet/connectivity` | Counts per status, and every cart that isn't online | |
| `GET /v1/fleet/battery` | Counts per level, and every cart that isn't ok | |
| `POST /v1/deliveries` | Create a delivery | body: `cart_id`, `reference`, `started_at`, `ended_at`?, `synthetic` |
| `PATCH /v1/deliveries/{id}` | Close a delivery | body: `ended_at` |
| `GET /v1/deliveries` | List deliveries | `cart_id`, `synthetic`, `limit`, `offset` |
| `GET /v1/deliveries/{id}` | One delivery | |
| `GET /v1/deliveries/{id}/temperature-record` | Cold-chain record for the delivery | `include_readings` |

**Time ranges.** When `from` and `to` are omitted, the window is the 6 h of device time up to the
cart's latest reading. The maximum range is 7 days. For longer periods, use the series endpoint
with larger buckets. In production, history older than the hot window comes from the archive
(`database.md`).

**Pagination.**
- **The cart list** uses `limit`/`offset` and returns `total`. Fleets are small (2,000 carts) and
  operators want "page 3 of 40".
- **Telemetry history** uses an opaque `cursor` over `(time, stream_id, seq)`.
  - Unlike `OFFSET`, it doesn't skip or repeat rows when new data arrives between pages.
  - It doesn't get slower deeper into the history.
  - `next_cursor` is null on the last page.

## Deliveries

The dataset has no delivery identifiers, so a delivery is defined minimally as a cart plus a time
window `[started_at, ended_at)`. Its temperature record is that cart's telemetry with `device_ts`
inside the window.
- **While open** (`ended_at` is null), it's evaluated up to the cart's latest reading.
- **Expected integration:** a dispatch system would `POST` a delivery at pickup and `PATCH` it at
  hand-over.
- **v2 field:** `delivery_id` is reserved in the schema so a cart could tag readings directly
  later. It isn't used for association yet.

**`synthetic`.** Every delivery carries `synthetic` (default `false`). `simulator/load_dataset.py`
creates 160 demonstration deliveries over the replayed dataset: 4 per cart, 90 min each,
references `SYN-…`, all `synthetic=true`. **They are not real delivery data.**

Temperature record verdicts, in priority order:

| Verdict | Meaning |
|---|---|
| `excursion` | **Confirmed:** at least one credible excursion inside the window. `seconds_out_of_range` gives its total length. |
| `quality_suspect` | **Suspected sensor or data problem:** a stuck sensor, only suspect excursions, or unreliable timestamps (`clock_*`, `ts_gap`, `ts_regression` flags) |
| `insufficient_data` | **Not enough evidence:** coverage < 90 % of expected samples, **any gap longer than 5 min** (`max_gap_s`, window edges included), or readings without temperature |
| `readings_in_range` | Every available reading is credible and in range, with no gap over 5 min. It is **not proof** that the goods stayed in range between readings. |
| `no_data` | No readings in the window |

`reasons` lists every problem found, not just the one that decided the verdict.

Verdicts for the 160 synthetic deliveries on the real dataset:
- **153 `readings_in_range`.**
- **7 `quality_suspect`:**
  - `SYN-001-2/3/4` and `SYN-037-2/3/4`: stuck sensors;
  - `SYN-030-2`: inside cart 30's sensor fault.
- **0 `excursion`.** The dataset contains no credible excursion.

## Errors

FastAPI's standard error shape: `{"detail": "..."}`. For 422 errors, `detail` is a list of field errors.

| Code | When |
|---|---|
| 400 | Bad time range (from ≥ to, > 7 days, no timezone), invalid cursor, too many buckets |
| 404 | Unknown cart or delivery; cart with no telemetry (`/latest`) |
| 409 | Duplicate delivery reference; closing an already closed delivery |
| 422 | Parameter or body validation, e.g. `limit=0`, non-ISO timestamp, `ended_at` before `started_at` |
| 503 | Database unavailable (`/ready`, ingestion), or ingestion overloaded: more than `INGEST_MAX_INFLIGHT` (4) requests in flight in this API process. Nothing is stored; retry after `Retry-After`. |

## Examples

```bash
curl -s localhost:8000/v1/fleet/overview
curl -s 'localhost:8000/v1/carts?temp_status=out_of_range&sort=cabin_temp_c&order=desc'
curl -s 'localhost:8000/v1/carts/cart-030/excursions?from=2026-12-03T00:00:00Z&to=2026-12-04T00:00:00Z'
curl -s 'localhost:8000/v1/carts/cart-036/telemetry/series?bucket_s=300'
curl -s 'localhost:8000/v1/deliveries?cart_id=cart-030'
curl -s localhost:8000/v1/deliveries/1/temperature-record
```

## Not implemented

- **Authentication and authorisation:** there are none. Production needs operator accounts, with
  a scope per customer, and device credentials (Stage 10).
- **Battery drain:** a straight-line estimate over the last hour. With 0.01 % SOC resolution it's
  noisy at low drain rates.
- **Stuck-sensor detection:** only looks at the latest 30 readings. Historical flatlines are
  reported per delivery.
