S = 7402

# Device outbox and cart simulator

Code: `simulator/` (`outbox.py`, `sources.py`, `uplink.py`, `gateway.py`, `outage_demo.py`).
Tests: `simulator/tests/`. It is a standalone package that imports nothing from the backend,
the same separation that real gateway firmware would have.

## What happens to a sample

1. **Sample.** The gateway takes a reading every 10 s: a dataset row replayed as v1, or a
   synthetic v2 reading.
2. **Store.** `Outbox.append` runs one SQLite transaction that:
   - assigns `seq = next_seq` and advances `next_seq`;
   - writes the JSON payload, stamped with `seq` and `boot`;
   - advances `source_next`, the position the replay resumes from.

   The database runs in WAL mode with `synchronous=FULL`, so the sample is fsynced to disk
   before `append` returns.
3. **Upload.** `Uploader.maybe_upload` sends at most one batch when it is due. The stored payload
   bytes are spliced into the envelope unchanged, then gzipped.
4. **Acknowledge.**
   - `stored` or `duplicate`: the event is deleted from the outbox.
   - `conflict` or `invalid`: the event moves to `dead_letter`.
   - anything else, including a missing result or a mismatched `seq`: the event stays and its
     `attempts` count goes up.

**Nothing is deleted before the server confirms it.** A crash at any point leaves either the
committed state before the transaction or after it, never half of one.

## Identity across restarts

| Stored in `meta` | Purpose |
|---|---|
| `stream_id` | UUID created with the database. A new database (wiped flash) gets a new stream, so seqs never collide. |
| `next_seq` | Next sequence number. It is persistent, so `seq` keeps counting across restarts. |
| `boot` | Incremented on every start and stamped into events. |
| `source_next` | The replay position. It advances in the same transaction as the event, so a restart neither skips nor re-records a sample. |
| `source_base_ms` | Replay time base, fixed on first start, so a restarted gateway produces identical timestamps. |
| `evicted` | Count of records dropped because the buffer was full. |

## Upload policy

| Situation | Behaviour |
|---|---|
| Normal | One upload every 60 s, about 6 records (A20). |
| Backlog | Batches of up to 500 events, one every 5 s, until empty. A 5-hour backlog (1,800) drains in 4 requests over about 15 s. |
| Link down, timeout, connection error, 5xx | Exponential backoff with **full jitter**: wait a uniform random time in [0, min(300 s, 2 s × 2ⁿ)]. |
| 503 with `Retry-After` | Wait at least `Retry-After`. |
| 413 | Halve the batch size and retry immediately. |
| Lost acknowledgement | Events stay and are resent byte-identical. The server answers `duplicate`, and only then are they deleted. |

**Preventing reconnection bursts.** When a cell tower comes back, every cart behind it reconnects
at once. Three things spread that load:
- **Full jitter** spreads the carts' first retries over the whole backoff window.
- **Paced draining** means each cart sends one 500-event batch per 5 s, not its whole backlog at once.
- **Server push-back:** the server can answer 503 with `Retry-After`, and the carts slow down.

Stage 9 measures a burst against the real server.

## Buffer sizing

| | Value |
|---|---|
| Required (D = 5 h at 10 s) | 1,800 records |
| Raw minimum (1,800 × B = 201 B) | 361,800 B |
| **Configured capacity** | **8,640 records (24 h), a 4.8× safety margin** |
| When full | The oldest pending record is evicted. **The loss is recorded, not silent:** `evicted` counts the records, `evicted_through_seq` says which seqs are gone (so a gap in the server's data can be explained), and a warning is logged. `capacity_warning` turns on at 80 % full, before anything is lost, and is shown by the simulator's status. |

Why 24 h:
- Flash on an LTE gateway is measured in GB, and 8,640 synthetic v2 records measure about 3.3 MB including the WAL.
- A night parked in a basement, or a cart left out of coverage between shifts, should not lose
  data.

**Why evict the oldest:** refusing new samples would lose the *current* cabin temperature,
which is the reading an operator needs most.

### Measured on disk

From `docs/measurements/outage_demo.json`. The database size per record is measured after a
checkpoint, which folds the WAL back into the main database file.

| | Bytes per record | For 1,800 records |
|---|---:|---:|
| v1 payload, the JSON alone (dataset replay) | 134.7 | 242,460 |
| v1 in the SQLite database | 169.9 | 305,820 |
| v2 synthetic in the SQLite database (220 B JSON: ambient, battery V, GPS, RSSI) | 256.5 | 461,700 |
| WAL, truncated back to 1 MiB after each checkpoint (`wal_autocheckpoint=256`, `journal_size_limit`); not a hard cap, it grows if a checkpoint is blocked | — | ≈ 1,048,576 |
| **Raw minimum, 1,800 × 201** | **201** | **361,800** |

**Comparison with the independent calculation:**
- **v1 records:** 15% *below* 361,800, because the six-field v1 record is smaller than B.
- **v2 records:** 28% *above* it, because the synthetic v2 JSON record (220 B) is larger than B.
  With every optional field present (305 B, see `protocol.md`) it would be larger still, about
  1.5× the raw minimum.
- **Including the WAL,** the outbox needs about 1.4–1.5 MB for 1,800 records. The WAL is a fixed
  overhead, not a per-record cost. When the gateway was killed with 1,905 records pending, the
  files measured 315 KB of database, 1,048,576 B of WAL and 32 KB of shared memory.
- **Without the WAL cap,** SQLite's default lets the WAL grow to about 4 MB. The first run measured
  4.41 MB on disk, which is why the cap was added.

**Flash wear:**
- Each sample is a small fsynced commit, so a few KB are written per sample, which comes to tens of
  MB a day.
- That's well within eMMC endurance. Real hardware would still need its write volume measured.

## Outage demonstration

```bash
docker compose up -d
.venv/bin/python -m simulator.outage_demo     # ~20 s wall time
```

**This is an accelerated simulation.** The recorded run generated 2,625 samples (7.3 simulated
hours) in 18 seconds of wall time. It shows the durability and recovery logic under a real process crash. It is **not
a real-duration endurance test**: it does not show behaviour over 5 real hours, flash wear, clock
drift or real cellular conditions.

Steps. Each runs the gateway as a separate OS process against the running API, and every check
reads PostgreSQL directly:

1. **Normal transmission:** 360 samples (1 h simulated), all acknowledged; the outbox is empty.
2. **Connectivity lost:** the gateway is restarted with the link down and keeps sampling.
3. **Accumulation:** the outbox depth reaches ≥ 1,900, against a required 1,800.
4. **Termination:** the gateway is killed with `SIGKILL` mid-run. There is no clean shutdown.
5. **Persistence:** `PRAGMA integrity_check` is `ok`. Pending = `next_seq − 1 − 360`, and
   `source_next = next_seq − 1`.
6. **Network restored:** the gateway restarts with the link up. It records 360 more samples and
   drains the backlog **while 25% of acknowledgements are deliberately dropped**.
7. **Upload:** the backlog drains completely.
8. **No duplicates:** the number of rows equals the number of distinct `seq` values.
9. **No loss:** `seq` 1..N are all present, and each stored value equals the source sample.

Result of the recorded run:

| Check | Result |
|---|---|
| Pending at kill | 1,905 (seq 361–2265) |
| Generated / rows in Postgres / distinct seq | 2,625 / 2,625 / 2,625 |
| Missing seqs, duplicate rows, value mismatches | 0 / 0 / 0 |
| Resends answered `duplicate` after lost acks | 95 |
| Boots seen in stored data | 1, 2, 3 (one per process start) |
| Flags stored | `suspect_step` at seq 1082 and 2161: cart 30's sensor step and its return |

The lost acks are random, so the duplicate count varies between runs: 95, 575 and 1,506 were seen.
The loss and duplicate checks are asserted on every run.

## Running a gateway

```bash
# Dataset cart 36, accelerated, upload until empty
.venv/bin/python -m simulator.gateway --cart-id cart-036 --db /tmp/cart-036.sqlite \
    --dataset-cart 36 --until-drained

# Synthetic v2 cart in real time, with an injected stuck sensor after 1 h
.venv/bin/python -m simulator.gateway --cart-id syn-001 --db /tmp/syn-001.sqlite \
    --source synthetic --speed 1 --fault-stuck-at 360
```

Reusing the same `--db` resumes the same cart: same stream, `seq` continues, and the replay picks up
where it stopped.

## Limitations

- The gateway runs sampling and uploading in one loop. A slow request (10 s timeout) can delay the
  next sample in real-time mode. Real firmware would upload on a separate thread or task; SQLite in
  WAL mode supports one writer and concurrent readers.
- In accelerated mode `sent_at` is omitted, because the device clock is simulated and an offset
  would be meaningless.
- Exact duplicate rows in the dataset are replayed once. That is a design decision (A9), not
  data loss.
- Power-loss safety relies on SQLite and the OS honouring fsync. A process kill was tested; a real
  power cut was not.
