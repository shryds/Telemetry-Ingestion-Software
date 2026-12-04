S = 7402

# Production architecture and India data residency

**Status: designed, not deployed.** Nothing here has been run on AWS. The local Docker Compose
stack is the implementation, and this document describes how it would run in production. Costs
are in [`costs.md`](costs.md).

## Summary

- **Region:**
  - **Primary:** Mumbai (`ap-south-1`), across two Availability Zones.
  - **Disaster recovery:** Hyderabad (`ap-south-2`), holding backups and archive copies only, with
    no servers running.
  - Both regions are in India.
- **Shape:** the same modular monolith as locally: one container image for the ingest API,
  fleet API and dashboard, and one PostgreSQL database. Also:
  - a nightly job, using the same image, that archives telemetry to S3;
  - no Kafka, Kubernetes, Redis or queues. Stage 9 measured the required 200 records/s at under
    half a core.
- **Cost:** ₹54.50 per cart per month at 2,000 carts, ₹153 at the 100-cart pilot (ex-GST), most of the increase from the 400-day deduplication registry. The
  ₹60 target is met with margin; see [`costs.md`](costs.md).

## Diagram

```
                        ┌──────────────────────── ap-south-1 (Mumbai) ───────────────────────────┐
 2,000 carts            │  public subnets (AZ a, AZ b)            private subnets (AZ a, AZ b)    │
 LTE gateway ── TLS ───►│  ALB :8443  mTLS verify ──┐                                             │
 (device cert,          │   trust store: device CA  │   ┌─────────────────────┐                   │
  SQLite outbox)        │                           ├──►│ ECS Fargate (ARM)    │── TLS ──► RDS PostgreSQL 16
                        │  ALB :443  OIDC login ────┘   │ api x2 (1 per AZ)    │          Multi-AZ, KMS
 Operators, customers ─►│   (client's identity       │   │ gunicorn + shedding │          PITR 7 days
 (browser)              │    provider)                │   └─────────┬───────────┘             │
                        │                                            │ nightly (EventBridge)    │ daily snapshot copy
                        │                             ┌──────────────▼───────────┐               │
                        │                             │ archive task (Fargate)   │               │
                        │                             └──────────────┬───────────┘               │
                        │   S3 archive: telemetry Parquet, delivery bundles (SSE-KMS) ── replicate ──┐
                        │   S3 records: delivery records, Object Lock 1 year (SSE-KMS)          │  │ │
                        │   CloudWatch Logs + metrics + alarms; CloudTrail → S3                 │  │ │
                        └───────────────────────────────────────────────────────────────────────┘  │ │
                        ┌──────────────────────── ap-south-2 (Hyderabad) ───────────────────────┐  │ │
                        │   AWS Backup vault: RDS snapshots (own KMS key)   ◄────────────────────┼──┘ │
                        │   S3 archive replica, Glacier Instant Retrieval   ◄────────────────────┼────┘
                        └───────────────────────────────────────────────────────────────────────┘
```

## Components

| Concern | Design | Why this choice |
|---|---|---|
| **Secure device connectivity** | Each gateway holds a per-cart X.509 certificate, CN = `cart_id`. The key is generated on the gateway (in a secure element where the hardware has one) and signed at provisioning by our device CA. The ALB device listener (:8443) runs **mTLS in verify mode** against a trust store containing that CA, with a CRL for stolen or retired carts. The API compares the certificate CN, forwarded by the ALB in `X-Amzn-Mtls-Clientcert-Subject`, with `cart_id` in the body and rejects a mismatch with 403. | Authenticates devices before any request reaches Python. The trust store costs ₹360 a month. **AWS IoT Core** was priced and rejected: its messaging alone is $114 a month at 2,000 carts against $29 for ALB, and it would replace the HTTP protocol that Stages 3–8 tested. The CN check is **not implemented** (the cut list in Stage 11); today `cart_id` is trusted from the body. |
| **Ingestion compute** | ECS Fargate on ARM (Graviton). The API service runs 2 tasks, one per AZ: 0.25 vCPU / 0.5 GB for the pilot, 1 vCPU / 2 GB at 2,000 carts. Auto-scaling on CPU and ALB request count goes up to 6 tasks. gunicorn workers per task = max(1, 2 × vCPU), with the Stage 9 admission limit of 4 in-flight ingest requests per worker. | No servers to patch. At 2,000 carts the steady load is 33 requests/s; Stage 9 measured that load at about 0.4 of a laptop core, so 2 vCPU is comfortable. The extra tasks are for reconnection bursts. Shedding with 503 + Retry-After covers the minutes before auto-scaling reacts; gateways buffer up to 5 h. |
| **Operational database** | RDS PostgreSQL 16, **Multi-AZ** (synchronous standby): db.t4g.small for the pilot, db.t4g.large at 2,000 carts, with gp3 storage. `telemetry` is partitioned daily by `device_ts`, with **14 days hot** (docs/database.md). No public access; private subnets only. | `200 OK` is sent only after COMMIT, so an acknowledged record must survive an AZ failure; that requires the synchronous standby. Burstable t4g: Stage 9 measured PostgreSQL at under 0.1 core for 200 records/s, and db.t4g.large's sustained baseline is 0.6 vCPU. **Alarm on CPU credit balance;** the step-up is m7g.large, +₹5 per cart. |
| **Historical object storage** | A nightly task exports each day's partition, once it leaves the 14-day window, to **zstd Parquet** in S3 (`telemetry/date=YYYY-MM-DD/`, sorted by cart and time). It verifies row count and checksum against PostgreSQL, writes a manifest, then `DETACH` and `DROP` the partition. Lifecycle: S3 Standard for 30 days, then Glacier Instant Retrieval, expiring at 365 days. | Measured at 12.8 bytes per record for v2 and 8.3 for the real dataset (`costs/archive_size.py`); the model plans with 50. A year of the 2,000-cart fleet is about 315 GB, ₹195 a month. Glacier IR keeps millisecond reads for audits. |
| **Delivery temperature records (1 year)** | When a delivery closes, the API computes its verdict (Stage 6). After a **24 h grace period** it writes the record (delivery, readings, quality flags, verdict) as gzipped JSON to a records bucket with **S3 Object Lock in compliance mode for 1 year** and versioning. The nightly job also writes a daily bundle of the day's records into the archive bucket. | A 5 h outage means readings can arrive after the delivery ends; the grace period stops a final record being written from incomplete data. Before then the API shows the verdict as provisional. With compliance mode, nobody, including the account root, can alter or delete a record before its retention ends. |
| **Backups** | RDS automated backups with 7 days of point-in-time recovery. **AWS Backup** takes a daily snapshot, copies it to a Hyderabad vault (Vault Lock, 7 copies kept) and re-encrypts it with a Hyderabad KMS key. | PITR covers operator error, such as a bad migration or a mistaken `DELETE`. The Hyderabad copy covers loss of the Mumbai region. |
| **Disaster recovery** | See the table below. Infrastructure as code (Terraform, not written) rebuilds the stack in Hyderabad. | Pilot light without servers: running a standby region would cost roughly the database line again. |
| **Monitoring and logs** | JSON logs (Stage 8) go to CloudWatch Logs in Mumbai with 30-day retention. Metrics are emitted with CloudWatch embedded metric format: stored, duplicate, conflict and rejected events per minute; `shed_503`; ingest lag; carts offline; credible excursions; archive job success and rows verified. Alarms go to SNS (email/on-call): ALB 5xx, target p95, shed rate, RDS CPU credits, free storage, archive job missing, backup job failed. | Logs and metrics stay in the region. No third-party log or APM SaaS, because that would export data outside India. |
| **Data transfer** | Inbound is free. Outbound is acks, TLS handshakes and dashboard traffic, about 434 GB a month at 2,000 carts if every upload opens a new TLS connection. The S3 gateway endpoint (free) keeps task-to-S3 traffic off the internet. | Internet egress is the second-largest cost. TLS session resumption or a longer keep-alive on the gateway saves about ₹1.6 per cart. |
| **API access** | ALB listener :443 has an ACM certificate and an **`authenticate-oidc`** action against the client's identity provider. The API verifies the ALB-signed `x-amzn-oidc-data` token and maps groups to roles: operator (fleet), customer (their own deliveries only), engineer (engineering view). The dashboard's static build is served by the same container. | No CloudFront: it caches at edge locations outside India. With roughly tens of operators, the ALB in Mumbai is fast enough. Roles and customer scoping are **not implemented**; the prototype has no authentication. |
| **Encryption in transit** | Devices and browsers use TLS 1.2/1.3 only (ALB TLS 1.3 security policy). Tasks connect to RDS with `rds.force_ssl=1` and `sslmode=verify-full`. S3, KMS and Logs use HTTPS, and bucket policies deny `aws:SecureTransport = false`. ALB to tasks is HTTP inside the VPC, allowed only from the ALB's security group. | ALB-to-task TLS can be enabled at no AWS cost if the client's policy requires every hop encrypted; ALB does not validate target certificates, so it adds little. |
| **Encryption at rest** | Customer-managed KMS keys in Mumbai: one each for RDS (storage, snapshots, PITR), S3 (SSE-KMS with Bucket Keys) and CloudWatch Logs. A separate key in Hyderabad covers backup copies and the replica bucket. Key policies allow only the named roles. | Separate keys limit what one key policy mistake can expose. Disabling a key is a way to make data unreadable. |
| **Access controls** | See *Access control* below. | |

## Disaster recovery

| Failure | What happens | RPO (data lost) | RTO (time to recover) |
|---|---|---|---|
| **One task crashes** | ALB health checks route around it, and ECS replaces it. Requests in flight get no ack and the gateways retry; idempotency absorbs the duplicates (Stage 8). | 0 | Seconds |
| **One AZ fails** | RDS fails over to the synchronous standby, and the tasks in the other AZ keep serving. During failover, ingest returns 503 and gateways keep buffering. | **0**: nothing is acked before COMMIT on both AZs | 1–2 min of database failover (AWS's figure; not tested here) |
| **Operator error** (bad migration, deleted rows) | Restore from point-in-time recovery to a new instance, then copy back. | Minutes before the error | About 1 h |
| **Mumbai region lost** | Rebuild from Terraform in Hyderabad. Restore the latest snapshot copy. Archive and delivery bundles are already there. Move DNS. Gateways keep buffering up to their 5 h capacity and then drop the oldest records. | **Up to 24 h** of hot data: telemetry and delivery records since the last snapshot copy | Hours: rebuild plus restore of about 105 GB |
| **Records bucket tampering or ransomware** | Object Lock (compliance) and Vault Lock stop deletion or overwrite, even with admin credentials. | 0 for locked objects | Not applicable |

The 24 h regional RPO is a deliberate cost trade-off. RDS cross-region automated backups
(continuous WAL shipping to Hyderabad) would cut it to minutes. It isn't modelled because
availability for this region pair hasn't been verified; the extra cost would be roughly the WAL
transfer, in the same range as the current ₹2,199 snapshot transfer line. **The client should
decide** whether losing up to a day of telemetry in a whole-region outage is acceptable.

**Restore drills:** quarterly. Restore the Hyderabad snapshot into a scratch instance, run the
reconciliation queries (row counts, gaps by stream), record the time taken, and delete it.

## Access control

- **Accounts:** an AWS Organization with separate `prod`, `staging` and `security` (log archive)
  accounts. Production data never enters staging; staging uses the simulator.
- **People:** IAM Identity Center with MFA, and no IAM users or long-lived keys.
  - `ReadOnlyOps` (consoles and metrics; no S3 object reads, no RDS data).
  - `DataAudit` (S3 archive reads in India only, for customer audits).
  - `Admin`: break-glass. Every use pages the team through a CloudTrail-based alarm.
- **Workloads:**
  - The API task role may only:
    - `PutObject` on `records/` (no delete; Object Lock forbids it anyway);
    - read the secret holding database credentials;
    - use its KMS key.
  - The archive task role may write `telemetry/`, but cannot read `records/`.
- **Database:**
  - Separate PostgreSQL roles: `ingest` (INSERT on telemetry, conflicts, cart_state),
    `reader` (SELECT for fleet and dashboard queries), `archiver` (SELECT, DETACH and DROP of
    old partitions) and `migrator`.
  - The application never connects as the RDS master user. **Not implemented:** the prototype
    uses one role.
- **Devices:** a device certificate proves the cart identity only. Revocation is through the CRL
  in the ALB trust store. The CA's private key is held offline in India; AWS Private CA in Mumbai
  is the managed alternative, at extra cost and not priced here.
- **Audit:**
  - An organization CloudTrail goes to a bucket in the security account (Mumbai, Object Lock).
  - S3 data events are logged for the records bucket.
  - `pgaudit` logs administrative sessions on RDS.

## India data residency

The requirement: **data must be stored in India.** Choosing Mumbai is not enough on its own,
because logs, backups, replicas, CDNs, managed services and people can each move data out. Each
data category, where it lives and how residency is enforced:

| Data | Primary | Copies | Notes |
|---|---|---|---|
| Hot telemetry, fleet state, deliveries (RDS) | Mumbai, 2 AZs | PITR backups in Mumbai; daily snapshot copy in **Hyderabad** | Snapshots re-encrypted with a Hyderabad key |
| Archived telemetry (Parquet) | S3 Mumbai | S3 replication to **Hyderabad** only | |
| Delivery temperature records | S3 Mumbai, Object Lock | Daily bundle replicated to **Hyderabad** | |
| Application logs | CloudWatch Logs Mumbai | None | Log lines carry IDs, statuses and counts, **not readings or GPS** (Stage 8 log design) |
| ALB access logs | S3 Mumbai | None | Contain client IPs, i.e. the SIM's carrier IP |
| Metrics, alarms | CloudWatch Mumbai | None | Aggregates only; alarm emails contain names and values, never telemetry rows |
| CloudTrail | S3 Mumbai (security account) | None | Global services such as IAM and Route 53 record their *API events* outside India; these are metadata, not customer data |
| Gateway outbox | On the cart, in India | — | Up to 5 h of unacknowledged records |
| Device CA key | Offline, India | — | |
| Container images | ECR Mumbai | — | No data |
| DNS | Route 53 (global service) | — | Hostnames only |

**Enforcement, beyond choosing the region:**

1. **Service control policy:** denies every action where `aws:RequestedRegion` is outside
   `ap-south-1` and `ap-south-2`. Only global services are exempt: IAM, STS, Organizations,
   Route 53, Support and billing. Nobody can create a bucket, database, snapshot copy or log group
   elsewhere, including by mistake in the console.
2. **CloudFront and Global Accelerator are explicitly denied** by that policy. Both carry
   traffic or caches outside India.
3. **Replication cannot be pointed elsewhere:** the policy also denies
   `s3:PutReplicationConfiguration`, `rds:CopyDBSnapshot` and AWS Backup copy actions to every
   role except the Terraform deployment role. Terraform changes are reviewed. A replication
   target in another account outside India would also need that account's bucket to exist, which
   the policy prevents inside the organization.
4. **No third-party data processors:** no SaaS log shippers, APM or error trackers that send
   payloads abroad. Alerts use SNS email, containing alarm names only.
5. **People:**
   - Production data is not copied to laptops; analysis runs in the region (Athena or a task over
     the archive).
   - Support cases to AWS never attach telemetry.
   - **Access from engineers outside India:** whether this counts as a transfer is a policy
     question for the client's legal team. India's DPDP Act 2023 restricts transfers only to
     countries the government notifies. GPS tracks tied to a driver can be personal data. This
     design keeps the data in India regardless.
6. **Verification:**
   - AWS Config across all regions: a rule flags any resource outside the two Indian regions.
   - A monthly check of the S3 bucket and RDS snapshot inventory per region.
   - IAM Access Analyzer for external sharing.
   - S3 Block Public Access at the account level.

## What this design does not include

- **AWS WAF** in front of the device listener: mTLS already rejects unauthenticated clients. At
  87.6 million requests a month, WAF's per-request charge would be noticeable. It is worth adding
  on the browser listener.
- **GuardDuty, Security Hub, an AWS Support plan, staging environments and engineering time.**
  See *Excluded costs* in [`costs.md`](costs.md).
- **Built code:**
  - partitioning and the archive job;
  - Object Lock records and the grace-period finaliser;
  - the mTLS CN check;
  - OIDC roles and customer scoping;
  - per-role database users;
  - EMF metrics.

  All are designed here and listed in the Stage 11 cut list.
