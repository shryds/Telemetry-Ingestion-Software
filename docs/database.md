S = 7402

# Database design and idempotent ingestion

Code: `backend/app/models.py`, `backend/app/ingest.py`, migration
`backend/alembic/versions/0001_telemetry_carts_and_ingest_conflicts.py`.
Tests: `backend/tests/test_ingest.py`, which runs against a separate `cartdb_test` database.

## Tables

| Table | Key | Purpose |
|---|---|---|
| `telemetry` | **PK `(cart_id, stream_id, seq)`** | One row per accepted event: all measurements, `device_ts`, `received_at`, `clock_offset_ms`, quality `flags`, `payload_hash`. |
| `carts` | PK `cart_id` | Fleet state: `first_seen_at`, `last_received_at` (last contact), and the latest reading with its identity. |
| `ingest_conflicts` | surrogate id | Audit trail of events that reused an identity with a different payload. |

Indexes on `telemetry`:
- **Primary key:** detects duplicates and finds the previous event in the same stream.
- **`(cart_id, device_ts)`:** a cart's history over a time range, which is the main Fleet API query.
- **BRIN on `received_at`:** about 24 KB for 100k rows. It supports "everything received between
  X and Y", for archiving and operations, at almost no cost, because rows are appended roughly in
  arrival order.

## Identity

**The event identity `(cart_id, stream_id, seq)` is the primary key itself.** Duplicates are
therefore prevented by a database constraint, not by application logic that could race.
Timestamps are never part of the key (see `protocol.md`, and cart 36 in `dataset_findings.md`).

## Ingestion transaction

One HTTP request means one cart, one batch and one transaction:

1. **Validate** with `parse_batch`. Invalid or unsupported events become per-event results and
   are never stored. Nothing touches the database yet.
2. **Sort** the valid events by `seq`.
3. **Look up the last stored event before the batch** in the same stream, and run the same
   neighbour checks on the batch's first event (`ts_gap`, `ts_regression`, `suspect_step`).
4. **Insert** with `INSERT … ON CONFLICT (cart_id, stream_id, seq) DO NOTHING RETURNING seq`.
   The returned seqs are exactly the events this request stored.
5. **Classify the events that were not inserted.** Each is compared with the stored
   `payload_hash`: an equal hash means `duplicate`, a different one means `conflict`. Conflicts
   are written to `ingest_conflicts`.
6. **Update the cart's state** with one `INSERT … ON CONFLICT (cart_id) DO UPDATE`:
   - `last_received_at` always moves to `GREATEST(old, now)`;
   - the latest-reading columns move only if the newest stored event is newer (defined below).
7. **Commit.** The 200 ack is built only after the commit returns. Any database error rolls
   everything back and returns `503` with `Retry-After`.

**Guarantees:**
- **No acknowledgement for undurable data.** An event is acknowledged as `stored` or
  `duplicate` only once a committed row exists.
- **Retries never create a second row**, no matter how many times or how concurrently the device
  retries, so storage is idempotent.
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
| Two requests insert the same event at once | Postgres makes the second insert wait until the first transaction commits or aborts. If the first commits, the second skips the row and reports `duplicate`. If it aborts, the second inserts. Exactly one `stored` per event. 8 concurrent identical batches are tested. |
| Two overlapping batches in different orders | Each transaction inserts in `seq` order, so key locks are taken in the same order and they can't deadlock. During development, with the sort removed, the opposite-order test raised `DeadlockDetected` in 2 of 5 runs. A deterministic test now checks the insert order. |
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
  - A retry carries the same `device_ts`, because the outbox resends stored bytes. It lands in the
    same partition, so **duplicate detection is unchanged**.
  - The cost is that a *conflict* with a different `device_ts` goes to a different partition and
    isn't detected. That only happens if the device re-encodes an old event with a new
    timestamp, which the outbox design prevents. This trade-off is accepted.
  - Partitioning by `received_at` was rejected. A retry arriving after midnight would land in a
    new partition and be stored twice.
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

## Not implemented here

- Partitioning, archiving and Object Lock. These are designed above and in Stage 10, not built.
- Device authentication, so `cart_id` is trusted from the request body.
- Re-flagging stored events when an out-of-order event arrives before them.
