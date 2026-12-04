S = 7402

# Database design and idempotent ingestion

Code: `backend/app/models.py`, `backend/app/ingest.py`, migration
`backend/alembic/versions/0001_telemetry_carts_and_ingest_conflicts.py`.
Tests: `backend/tests/test_ingest.py`, which runs against a separate `cartdb_test` database.

## Tables

| Table | Key | Purpose |
|---|---|---|
| `event_registry` | **PK `(cart_id, stream_id, seq)`** | Every event identity ever accepted: the 32-byte `payload_hash` and `first_received_at`. Kept after the telemetry row leaves hot storage. **This is the deduplication authority.** |
| `telemetry` | PK `(cart_id, stream_id, seq)` | One row per accepted event: all measurements, `device_ts`, `received_at`, `clock_offset_ms`, quality `flags`, `payload_hash`. |
| `carts` | PK `cart_id` | Fleet state: `first_seen_at`, `last_received_at` (last contact), and the latest reading with its identity. |
| `ingest_conflicts` | surrogate id | Audit trail of events that reused an identity with a different payload. |

Indexes on `telemetry`:
- **Primary key:** a second safeguard against duplicates, and finds the previous event in the same stream.
- **`(cart_id, device_ts)`:** a cart's history over a time range, which is the main Fleet API query.
- **BRIN on `received_at`:** about 24 KB for 100k rows. It supports "everything received between
  X and Y", for archiving and operations, at almost no cost, because rows are appended roughly in
  arrival order.

## Identity

**The event identity `(cart_id, stream_id, seq)` is the primary key of `event_registry`.**
Duplicates are therefore prevented by a database constraint, not by application logic that could
race. The key contains no timestamp, neither device nor arrival time, so it stays global whatever
the telemetry table's partitioning or retention (see `protocol.md`, and cart 36 in
`dataset_findings.md`).

`telemetry` keeps the same primary key. A telemetry row without a registry row is therefore an
inconsistency, and the insert fails (503, rollback) rather than silently picking one payload.

## Ingestion transaction

One HTTP request means one cart, one batch and one transaction:

1. **Validate** with `parse_batch`. Invalid or unsupported events become per-event results and
   are never stored. Nothing touches the database yet.
2. **Sort** the valid events by `seq`.
3. **Look up the last stored event before the batch** in the same stream, and run the same
   neighbour checks on the batch's first event (`ts_gap`, `ts_regression`, `suspect_step`).
4. **Claim the identities** with `INSERT INTO event_registry … ON CONFLICT (cart_id, stream_id,
   seq) DO NOTHING RETURNING seq`. The returned seqs are exactly the events this request owns.
5. **Insert telemetry rows** for the claimed events only, in the same transaction.
6. **Classify the events that were not claimed.** Each is compared with the registry's
   `payload_hash`: an equal hash means `duplicate`, a different one means `conflict`. The
   registry is used, not telemetry, so this works after the row was archived. Conflicts are
   written to `ingest_conflicts`, and the original is kept.
7. **Update the cart's state** with one `INSERT … ON CONFLICT (cart_id) DO UPDATE`:
   - `last_received_at` always moves to `GREATEST(old, now)`;
   - the latest-reading columns move only if the newest stored event is newer (defined below).
8. **Commit.** The 200 ack is built only after the commit returns. Any database error rolls
   everything back, registry claims included, and returns `503` with `Retry-After`. Nothing is
   left half-written, so the retry stores the events normally.

**Guarantees:**
- **No acknowledgement for undurable data.** An event is acknowledged as `stored` or
  `duplicate` only once a committed row exists.
- **Retries never create a second row**, no matter how many times or how concurrently the device
  retries, and even after the first copy has left hot storage, so storage is idempotent. The
  window of that guarantee is the registry retention (below).
- **Delivery is at-least-once.** The device may send an event many times; the database keeps
  one copy. This is not exactly-once processing: anything downstream that reacts to a send
  must itself be idempotent.

**Durability:**
- PostgreSQL commits are durable once the write-ahead log is flushed (`synchronous_commit=on`,
  the default).
- In production, RDS Multi-AZ replicates synchronously to a standby before acknowledging the commit.

## Concurrency

| Situation | What happens |
|---|---|
| Two requests insert the same event at once | Postgres makes the second registry insert wait until the first transaction commits or aborts. If the first commits, the second skips the row and reports `duplicate` (or `conflict`). If it aborts, the second claims it. Exactly one `stored` per event. Tested with 8 concurrent batches in one process, including 2 with different payloads, and with 8 requests split between two API processes. |
| Two overlapping batches in different orders | Each transaction inserts in `seq` order, so key locks are taken in the same order and these two can't deadlock against each other. During development, with the sort removed, the opposite-order test raised `DeadlockDetected` in 2 of 5 runs. A deterministic test now checks the insert order. |
| Two batches update the same cart row | The upsert takes the row lock, so they run one after the other. Each one's `CASE` is evaluated against the other's committed state, so the newer reading always wins. |
| Batches for different carts | No shared rows, so no contention apart from the table's insert path. |

## Latest state never goes backwards

A reading replaces the cart's latest reading only if it is newer:
- **Same `stream_id` and a higher `seq`:** the normal case. `seq` is the device's own ordering,
  so it doesn't depend on the clock.
- **Different `stream_id` and a later `device_ts`:** after a gateway storage reset, `seq` starts
  again at 1 and can't be compared with the old stream, so device time is the only ordering left.
  If the new stream's clock is unset, the cart's latest reading won't advance until the clock is
  set. That case is flagged `clock_unset` and visible in the data.

A replay of old events (all `duplicate`) still updates `last_received_at`, because the cart did
contact the server, but it never changes the latest reading. Out-of-order batches, where seq
4–6 arrives before 1–3, leave seq 6 as the latest. Both cases are tested.

## Measured storage

Measured on 100,000 v1-shaped rows (optional v2 columns null) in PostgreSQL 16:

| Component | Bytes per row |
|---|---:|
| Table data (heap) | 234.1 |
| Primary key index | 59.3 |
| `(cart_id, device_ts)` index | 40.8 |
| BRIN index | ≈ 0 (24 KB total) |
| **Total** | **335.1** |

The `payload_hash` is stored as 64-character hex text, which is about 65 bytes of the 234.
Storing it as 32 raw bytes would save about 10% of the row. This is on the cut list.

## Production scale

**Volumes:**

| | 100 carts | 2,000 carts |
|---|---:|---:|
| Events per day | 864,000 | 17,280,000 |
| Postgres size per day, at 335 bytes per row | 0.29 GB | 5.8 GB |
| Postgres size per year | 106 GB | 2.1 TB |

**Approach:** keeping a full year in Postgres at 2,000 carts is the wrong cost profile.

- **Partition `telemetry` by `device_ts` into daily partitions.** Native Postgres partitioning
  requires the primary key to include the partition key, so the key becomes
  `(cart_id, stream_id, seq, device_ts)`.
  - **Deduplication does not depend on this key.** `event_registry` is not partitioned, so a
    copy with a different `device_ts`, which would land in another partition, is still caught as
    a `conflict` (tested).
  - Partitioning by `received_at` was rejected: a day's partition should hold a day of
    measurements, not a day of arrivals.
  - Events with an unset clock (1970) go to a default partition.
- **Keep about 14 days hot in Postgres** for the dashboard, recent history and late-arriving
  backlog. That's about 81 GB at 2,000 carts.
- **Archive nightly.** Export each closed day's partition to compressed Parquet in S3 in the
  Mumbai region (ap-south-1). Verify the row counts and checksum against Postgres, then
  `DETACH` and `DROP` the partition. Dropping a partition is instant and leaves nothing to
  vacuum, unlike `DELETE`.
- **Serve old history from the archive.** Queries older than the hot window read Parquet,
  through Athena or by the API fetching the object. Delivery temperature records are generated
  when the delivery closes and stored for one year with S3 Object Lock. The details and costs
  are in [`architecture.md`](architecture.md) and [`costs.md`](costs.md).
- **Late data:**
  - Events from a cart offline for up to 14 days are inserted normally.
  - Events older than the hot window would need a "late archive" path. Five-hour outages are
    well inside that window.
- **Indexes per partition:**
  - Keep the primary key and `(cart_id, device_ts)`.
  - Add a partial index such as `WHERE cabin_temp_c > 8 OR cabin_temp_c < 2` if excursion
    queries need it (Stage 6).
- **Write path:** about 200 events per second at 2,000 carts, which is about 33 multi-row inserts
  per second if carts send every 60 s. That is modest for one Postgres instance. Stage 9
  measures it.

## Event registry: retention and replay protection

**Policy:**
- Registry rows are kept for **400 days** after `first_received_at`: the 1-year archive, plus the
  24 h delivery-record finalisation, plus a margin.
- Archiving deletes telemetry (by `DROP` of a partition); it **never** touches the registry.
- After 400 days, a purge job (`DELETE … WHERE first_received_at < now() - interval '400 days'`,
  in small batches) would remove registry rows. It is designed, not implemented, because nothing
  in this prototype is that old.

**Guarantee:** an event whose identity was first accepted within the last 400 days is never
stored a second time. That holds after its telemetry row has been archived out of hot storage,
under concurrent retries from any number of API processes, and when a copy carries a different
timestamp or payload. Replays are answered `duplicate` (same payload) or `conflict` (different
payload), and the original is kept.

**Limits:**
- **Beyond 400 days the registry has forgotten the identity,** and a replay would be stored
  again. That requires a gateway to hold an event whose ack it never received for more than
  400 days, for example a cart powered off for over a year right after an upload.
- **The registry is large.** Measured at 219 bytes per identity (123 B row, 95 B primary-key
  index) on the 3.18 million rows backfilled in development. At 2,000 carts, 400 days is about
  6.9 billion identities, about **1.5 TB**, far more than the 14-day hot telemetry (about 81 GB).
  The cost is in `costs.md`. A per-stream high-water mark, which replaces old registry rows by
  "seq ≤ N was already stored", would cut this to a few weeks of rows; it is on the cut list.
- **One database:** the guarantee holds within one PostgreSQL primary. A regional failover to a
  restored snapshot loses registry rows written after the snapshot (A49), together with their
  telemetry.

**Migration (0004) and consistency:**
1. Stop ingestion. Gateways buffer for at least 5 h, so a pause of minutes loses nothing.
2. `alembic upgrade head` creates the registry, takes a `SHARE` lock on `telemetry` so that no
   writer can add a row, copies every identity and hash, and compares the two tables. **Any
   difference aborts the migration and rolls everything back.** Measured on the development
   database: 3,181,405 rows in 88 s.
3. Start the new API version, which writes both tables.
4. `cd backend && ../.venv/bin/python -m tools.check_registry` reports telemetry rows without a
   registry row and hash mismatches (both must be 0), and registry rows whose telemetry was
   archived (expected).

## Not implemented here

- Partitioning, archiving, the registry purge and Object Lock. These are designed above and in
  Stage 10, not built.
- Device authentication, so `cart_id` is trusted from the request body.
- Re-flagging stored events when an out-of-order event arrives before them.
