S = 7402

# Prioritised cut list

Everything below was deliberately left out of this submission. Items are ordered by the
assignment's priorities: correctness, then durability, idempotency, reproducibility,
observability, cost, performance and UI. Each says why it matters and where it is already
designed.

| # | Item | Priority it serves | Why it matters | Where designed |
|---|---|---|---|---|
| 1 | **Device authentication:** mTLS at the load balancer, and the API rejects a body `cart_id` that differs from the certificate CN | Correctness | Today any client can write telemetry as any cart. | `architecture.md` |
| 2 | **Overload and reconnection behaviour:** separate admission for live and backlog batches; backoff capped after a 503 with Retry-After; 100-record drain batches; a server statement timeout below the client timeout | Durability, correctness of live status | Measured: during a 360,000-record burst, live carts timed out for minutes, 110,350 committed records were resent, and in one configuration 71 carts had nothing stored for the rest of the run. (Retry-After **plus** jitter is now implemented in the gateway and load client; the burst was not re-measured with it.) | `loadtest.md` |
| 3 | **Daily partitioning, plus a nightly Parquet archive** with row-count and checksum verification before `DROP` | Durability, cost | Without it, PostgreSQL grows by 7.5 GB a day at 2,000 carts, with no retention. | `database.md`, `architecture.md` |
| 4 | **Delivery record finaliser:** after a 24 h grace period, write the record once to S3 with Object Lock | Correctness (1-year obligation) | Verdicts are computed on request today; nothing is frozen or immutable. | `architecture.md` |
| 5 | **Operator authentication and customer scoping** (OIDC roles), plus **separate database roles** | Correctness, security | The API and dashboard have no authentication, and the app uses one database role. | `architecture.md`, `api.md` |
| 6 | **Power-loss test on real gateway hardware**, plus **uploading on a separate thread** in firmware | Durability | Only SIGKILL was tested (A39). A slow upload can delay the next sample in the single-loop simulator. | `outbox.md` |
| 7 | **TLS session resumption on the gateway,** and measuring the handshake on a real SIM | Cost | It is the largest unknown in egress and SIM data: 50 MB versus about 310 MB per cart per month. | `interface_note.md`, A48 |
| 8 | **Production metrics** (CloudWatch embedded metric format) and the alarms listed | Observability | In-process counters reset on restart and are per worker. | `architecture.md` |
| 9 | **Terraform for the AWS design,** and an automated restore drill | Reproducibility | The production design exists only on paper. | `architecture.md` |
| 10 | **Re-flag stored events** when an out-of-order event arrives before them; detect historical stuck sensors | Correctness of flags | Quality flags are computed once, at insert time. | `database.md`, `api.md` |
| 11 | **Store `payload_hash` as 32 raw bytes,** and a bulk insert path (orjson, `INSERT … SELECT unnest`) | Cost, performance | Saves about 10 % per row; Stage 9 showed parsing per request dominates CPU. | `database.md`, `loadtest.md` |
| 12 | **Per-stream high-water mark for the event registry:** replace registry rows older than a few weeks by "seq ≤ N already stored" per stream. Needs contiguous-sequence tracking (N may only advance over seqs that are all registered), handling of gaps left by evicted or dead-lettered events, compaction that is safe against concurrent ingest (row lock or advisory lock per stream, so no identity is claimed while its row is being retired), and a decision for historical conflicts: below N a replay can be acknowledged as already stored, but a changed payload can no longer be detected, because the hash is gone. | Cost | The 400-day registry is about 1.5 TB and 57 % of the 2,000-cart bill (₹54.50 per cart). This would cut it to a few weeks of rows. | `database.md`, `costs.md` |
| 13 | **Frontend tests** and a production static build served by the API | UI | Views were checked by rendering against the live API, not by automated tests. | `dashboard.md` |

## With one additional week

The order follows the table above. The estimates are mine and haven't been validated.

| Day | Work | Done when |
|---|---|---|
| 1 | **Device identity (#1):** read the client certificate subject that the ALB forwards, reject a `cart_id` mismatch with 403, and make it switchable for local development. Add separate PostgreSQL roles for ingest, reads and the archiver (#5, database part). | Unit and e2e tests: a spoofed `cart_id` is rejected, and a correct one is stored. |
| 2 | **Overload behaviour (#2):** jitter on top of Retry-After (gateway and load client), the two admission pools, the backoff cap, smaller drain batches and the statement timeout. **Rerun scenario R** three times, and A. | R: live p95 below 2 s throughout the burst, no cart without data, duplicates near zero. A unchanged. |
| 3 | **Partitioning and archive (#3):** a migration to daily partitions (primary key includes `device_ts`) and the archive job writing Parquet to local disk, or to MinIO as an S3 stand-in. | Tests: a duplicate after archive is still detected inside the hot window; archive rows match PostgreSQL before `DROP`. |
| 4 | **Delivery record finaliser (#4):** a grace period and write-once output; OIDC role check middleware for the API (#5). | Late data within 24 h changes the verdict; late data after it is logged, not applied. |
| 5 | **Metrics (#8):** embedded-metric-format output and an alarm list. Rerun the full benchmark set and update the report. | Benchmarks re-reconciled; docs updated. |

After the week: Terraform (#9) and real-hardware power-loss and SIM measurements (#6, #7).
Those need AWS spending approval and gateway hardware.
