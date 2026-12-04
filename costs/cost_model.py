# S = 7402
"""Monthly AWS cost of the production design (docs/architecture.md) for 100 and 2,000 carts.

    .venv/bin/python -m costs.fetch_prices    # refresh costs/prices.json (optional)
    .venv/bin/python -m costs.cost_model      # writes costs/results.md and costs/results.json

Every input is one of three kinds, labelled in INPUTS: a measurement from this repository, a price
from costs/prices.json (official AWS Price List API, Mumbai ap-south-1 unless noted), or a stated
assumption. Costs are for a steady-state month after the first year, when a full year of history
is retained. AWS free tiers are not applied. Prices exclude GST.
"""
import json
import math
from dataclasses import dataclass, replace
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
P = {k: v["usd"] for k, v in json.loads((HERE / "prices.json").read_text())["prices"].items()}

S = 7402
B = 180 + S % 121                       # 201 bytes per record on the wire (planning figure)
D_HOURS = 2 + S % 7                     # 5 h outage
SAMPLE_S = 10
BUFFER_RECORDS = D_HOURS * 3600 // SAMPLE_S
HOURS = 730                             # AWS's monthly hour convention
DAYS = 365 / 12

_wire = {(r["schema"], r["events"], r["gzip"]): r for r in json.loads((ROOT / "docs/measurements/wire_size.json").read_text())["rows"]}
_req = _wire[("v2_synthetic", 6, True)]
_archive = json.loads((ROOT / "docs/measurements/archive_size.json").read_text())
_outage = json.loads((ROOT / "docs/measurements/outage_demo.json").read_text())

INPUTS = {
    # measured
    "pg_bytes_per_row": (436, "measured: largest of the 2,000-cart steady runs (402–436 B); run A4w12040329, telemetry relation growth 54,845,440 B / 125,906 v2 rows, indexes included"),
    "request_bytes_total": (_req["total_per_request"], "measured: docs/measurements/wire_size.json, 6 gzipped v2 records per request, both directions"),
    "response_bytes": (_req["ack_wire"] + _req["response_headers"] + _req["tls_records_est"] // 2 + _req["tcpip_headers_est"] // 2,
                       "measured ack + headers, plus estimated TLS/TCP framing (wire_size.json)"),
    "log_bytes_per_request": (283 + 26, "measured 'ingest committed' JSON line (docs/reliability.md) + CloudWatch's 26 B per-event overhead"),
    "archive_measured_v2": (_archive["v2"]["parquet_zstd_bytes_per_record"], "measured: zstd Parquet, synthetic v2 records (costs/archive_size.py)"),
    "archive_measured_v1": (_archive["v1"]["parquet_zstd_bytes_per_record"], "measured: zstd Parquet, the real dataset (costs/archive_size.py)"),
    # assumptions
    "upload_interval_s": (60, "assumption A41: gateway uploads every 60 s (protocol design)"),
    "archive_bytes_per_record": (50, "assumption: ~4x the measured v2 figure, because field data is noisier than synthetic data"),
    "hot_days": (14, "assumption: days kept in PostgreSQL (docs/database.md)"),
    "registry_bytes_per_row": (219, "measured: event_registry after backfilling 3,181,405 identities, 695,468,032 B incl. primary-key index (docs/database.md)"),
    "registry_days": (400, "decision: identities kept 400 days, covering the 1-year archive (docs/database.md)"),
    "db_free_space_factor": (1.3, "assumption: provisioned storage = hot data x 1.3 for vacuum and growth"),
    "pitr_days": (7, "assumption: RDS automated backup retention"),
    "dr_snapshots": (7, "assumption: daily snapshots kept in Hyderabad"),
    "snapshot_change_factor": (1.2, "assumption: changed blocks per day = new rows x 1.2 (index churn, cart_state updates)"),
    "deliveries_per_cart_day": (8, "assumption: no client figure"),
    "delivery_record_bytes": (32 * 1024, "assumption: one gzipped JSON delivery record with its readings"),
    "new_connection_per_upload": (1.0, "assumption (worst case): LTE NAT drops idle TCP, so every upload opens a new TLS connection"),
    "handshake_bytes_out": (4000, "estimate: server TLS flight incl. certificate chain; not measured"),
    "alb_log_bytes_per_request": (60, "estimate: ~600 B access-log line, gzip ~10:1"),
    "alb_log_days": (90, "assumption"),
    "cw_log_days": (30, "assumption"),
    "cw_log_compression": (0.15, "estimate: CloudWatch bills stored logs compressed"),
    "custom_metrics": (20, "assumption"),
    "alarms": (15, "assumption"),
    "kms_keys": (4, "assumption: RDS, S3, logs in Mumbai; DR key in Hyderabad"),
    "secrets": (2, "assumption: database credentials, OIDC client secret"),
    "ecr_gb": (1, "assumption"),
    "archive_job_hours_per_day": (1 / 3, "estimate: nightly Parquet export, Fargate 1 vCPU / 2 GB; not measured"),
    "usd_inr": (92.97, "Frankfurter (ECB reference) USD/INR for 2026-12-03, retrieved 2026-12-04"),
    "gst": (0.18, "AWS India (AISPL) invoices add 18 % GST; recoverable as input credit by a GST-registered business"),
}
I = {k: v[0] for k, v in INPUTS.items()}


@dataclass(frozen=True)
class Fleet:
    carts: int
    tasks: int
    task_vcpu: float
    task_gb: float
    rds_hour_price: str
    dashboard_gb: float                 # assumption: operator dashboard + API egress per month
    label: str = ""


FLEETS = {
    100: Fleet(100, 2, 0.25, 0.5, "rds_pg_t4g_small_multi_az_hour", 5),
    2000: Fleet(2000, 2, 1.0, 2.0, "rds_pg_t4g_large_multi_az_hour", 50),
}


def volumes(carts: int, inp=I) -> dict:
    rec_s = carts / SAMPLE_S
    rec_day = rec_s * 86400
    req_s = carts / inp["upload_interval_s"]
    gb = 1e9
    return {
        "records_per_s": rec_s,
        "records_per_day": rec_day,
        "records_per_month": rec_day * DAYS,
        "records_per_year": rec_day * 365,
        "wire_gb_per_month_at_B": rec_day * DAYS * B / gb,
        "wire_gb_per_year_at_B": rec_day * 365 * B / gb,
        "requests_per_s": req_s,
        "requests_per_month": req_s * 86400 * DAYS,
        "offline_buffer_bytes_per_cart": BUFFER_RECORDS * B,
        "offline_buffer_bytes_fleet": BUFFER_RECORDS * B * carts,
        "pg_gb_per_day": rec_day * inp["pg_bytes_per_row"] / gb,
        "pg_hot_gb": rec_day * inp["hot_days"] * inp["pg_bytes_per_row"] / gb,
        "registry_gb": rec_day * inp["registry_days"] * inp["registry_bytes_per_row"] / gb,
        "registry_gb_per_day": rec_day * inp["registry_bytes_per_row"] / gb,
        "archive_gb_per_year": rec_day * 365 * inp["archive_bytes_per_record"] / gb,
        "deliveries_per_month": carts * inp["deliveries_per_cart_day"] * DAYS,
        "delivery_records_gb_per_year": carts * inp["deliveries_per_cart_day"] * 365 * inp["delivery_record_bytes"] / gb,
    }


def costs(f: Fleet, inp=I, p=P) -> dict[str, dict[str, float]]:
    v = volumes(f.carts, inp)
    gb, req_m, req_s = 1e9, v["requests_per_month"], v["requests_per_s"]
    new_conn_s = req_s * inp["new_connection_per_upload"]
    req_bytes = inp["request_bytes_total"] + inp["new_connection_per_upload"] * (inp["handshake_bytes_out"] + 1000)
    # ALB bills the largest of its LCU dimensions; mTLS halves active connections per LCU to 1,500.
    lcu = max(new_conn_s / 25, f.carts / 1500, req_s * 3600 * req_bytes / gb / 1, req_s * 2 / 1000)
    # Steady state: 14 days of telemetry plus 400 days of registry identities.
    db_gb = v["pg_hot_gb"] + v["registry_gb"]
    provisioned_gb = max(20, math.ceil(db_gb * inp["db_free_space_factor"] / 10) * 10)
    daily_change_gb = (v["pg_gb_per_day"] + v["registry_gb_per_day"]) * inp["snapshot_change_factor"]
    backup_gb = db_gb + inp["pitr_days"] * daily_change_gb
    archive_month_gb = v["archive_gb_per_year"] / 12
    logs_gb = req_m * inp["log_bytes_per_request"] / gb
    out_gb = req_m * (inp["response_bytes"] + inp["new_connection_per_upload"] * inp["handshake_bytes_out"]) / gb + f.dashboard_gb
    c = {
        "Ingress and edge": {
            "ALB hours": p["alb_hour"] * HOURS,
            f"ALB capacity units ({lcu:.2f} LCU)": lcu * p["alb_lcu_hour"] * HOURS,
            "ALB mTLS trust store": p["alb_trust_store_hour"] * HOURS,
            "Public IPv4 (ALB x2 AZ, tasks)": (2 + f.tasks) * p["public_ipv4_hour"] * HOURS,
            "Route 53 hosted zone (alias queries free)": p["route53_hosted_zone_month"],
        },
        "Compute": {
            f"Fargate ARM {f.tasks} x {f.task_vcpu} vCPU / {f.task_gb} GB": f.tasks * HOURS * (f.task_vcpu * p["fargate_arm_vcpu_hour"] + f.task_gb * p["fargate_arm_gb_hour"]),
            "Nightly archive job (Fargate)": DAYS * inp["archive_job_hours_per_day"] * (p["fargate_arm_vcpu_hour"] + 2 * p["fargate_arm_gb_hour"]),
            "ECR image storage": inp["ecr_gb"] * p["ecr_storage_gb_month"],
        },
        "Database": {
            f"RDS PostgreSQL {f.rds_hour_price.split('_')[2]}.{f.rds_hour_price.split('_')[3]} Multi-AZ": p[f.rds_hour_price] * HOURS,
            f"RDS gp3 storage Multi-AZ ({provisioned_gb} GB)": provisioned_gb * p["rds_gp3_multi_az_gb_month"],
            "RDS backup beyond free allocation": max(0, backup_gb - provisioned_gb) * p["rds_backup_gb_month"],
        },
        "Archive and delivery records (S3)": {
            "Telemetry Parquet: 1 month Standard + 11 months Glacier IR": archive_month_gb * p["s3_standard_gb_month"] + 11 * archive_month_gb * p["s3_glacier_ir_gb_month"],
            "Delivery records: S3 Standard, Object Lock 1 year": v["delivery_records_gb_per_year"] * p["s3_standard_gb_month"] + v["deliveries_per_month"] * p["s3_put_request"],
            "ALB access logs (90 days)": req_m * inp["alb_log_bytes_per_request"] / gb * inp["alb_log_days"] / DAYS * p["s3_standard_gb_month"],
        },
        "Disaster recovery (Hyderabad ap-south-2)": {
            "RDS snapshot copy transfer": daily_change_gb * DAYS * p["data_mumbai_to_hyderabad_gb"],
            "RDS snapshot storage": (db_gb + (inp["dr_snapshots"] - 1) * daily_change_gb) * p["rds_backup_hyderabad_gb_month"],
            "S3 replication of archive (transfer + Glacier IR)": archive_month_gb * p["data_mumbai_to_hyderabad_gb"] + v["archive_gb_per_year"] * p["s3_glacier_ir_hyderabad_gb_month"]
                                                               + 2 * DAYS * p["s3_glacier_ir_put_hyderabad_request"],
        },
        "Data transfer out": {
            f"Internet egress ({out_gb:,.0f} GB: acks, TLS handshakes, dashboard)": out_gb * p["data_out_internet_gb"],
        },
        "Monitoring and logs": {
            f"CloudWatch Logs ingestion ({logs_gb:,.1f} GB)": logs_gb * p["cw_logs_ingest_gb"],
            "CloudWatch Logs storage (30 days)": logs_gb * inp["cw_log_compression"] * inp["cw_log_days"] / DAYS * p["cw_logs_storage_gb_month"],
            "Custom metrics and alarms": inp["custom_metrics"] * p["cw_metric_month"] + inp["alarms"] * p["cw_alarm_month"],
        },
        "Security": {
            "KMS customer-managed keys": inp["kms_keys"] * p["kms_key_month"],
            "Secrets Manager": inp["secrets"] * p["secret_month"],
        },
    }
    return c


def total(c) -> float:
    return sum(sum(g.values()) for g in c.values())


def per_cart_inr(c, carts, inp=I, gst=False) -> float:
    return total(c) * inp["usd_inr"] * (1 + inp["gst"] * gst) / carts


def sensitivity(carts: int) -> list[tuple[str, float]]:
    f = FLEETS[carts]
    base = per_cart_inr(costs(f), carts)
    p_ri = P | {f.rds_hour_price: P[f.rds_hour_price.replace("_hour", "_ri_1yr_hour")]}
    rows = [
        ("Base case", base),
        ("+ 18 % GST", per_cart_inr(costs(f), carts, gst=True)),
        ("USD/INR 100 instead of 92.97", per_cart_inr(costs(f), carts, I | {"usd_inr": 100})),
        ("RDS reserved 1 year, no upfront", per_cart_inr(costs(f, p=p_ri), carts)),
        ("Connections reused (keep-alive or TLS resumption): 10 % new", per_cart_inr(costs(f, I | {"new_connection_per_upload": 0.1}), carts)),
        ("Log only failures + 1 % of successes", per_cart_inr(costs(f, I | {"log_bytes_per_request": I["log_bytes_per_request"] * 0.02}), carts)),
        ("Archive uncompressed (B = 201 B per record)", per_cart_inr(costs(f, I | {"archive_bytes_per_record": B}), carts)),
        ("Hot window 30 days instead of 14", per_cart_inr(costs(f, I | {"hot_days": 30}), carts)),
        ("Uploads every 10 s instead of 60 s (egress, LCU, logs; compute not rescaled)",
         per_cart_inr(costs(f, I | {"upload_interval_s": 10}), carts)),
    ]
    if carts == 2000:
        rows.append(("RDS m7g.large (non-burstable) instead of t4g.large",
                     per_cart_inr(costs(replace(f, rds_hour_price="rds_pg_m7g_large_multi_az_hour")), carts)))
        rows.append(("4 Fargate tasks instead of 2", per_cart_inr(costs(replace(f, tasks=4)), carts)))
        worst = replace(f, tasks=4, rds_hour_price="rds_pg_m7g_large_multi_az_hour")
        rows.append(("Pessimistic combined: m7g.large, 4 tasks, 30-day hot window, USD/INR 100, + GST",
                     per_cart_inr(costs(worst, I | {"hot_days": 30, "usd_inr": 100}), carts, I | {"usd_inr": 100}, gst=True)))
    return rows


def iot_core_alternative(carts: int) -> float:
    v = volumes(carts)
    return v["requests_per_month"] * (P["iot_core_message"] + P["iot_core_rule_triggered"]) + carts * DAYS * 1440 * P["iot_core_connection_minute"]


def inr(usd: float) -> str:
    return f"₹{usd * I['usd_inr']:,.0f}"


def main():
    out = [f"S = {S}", "", "Generated by `costs/cost_model.py` from `costs/prices.json`. Do not edit by hand.", ""]
    res = {"S": S, "B": B, "inputs": {k: {"value": v, "source": s} for k, (v, s) in INPUTS.items()}, "fleets": {}}

    out += ["## Volumes", "", "| | 100 carts | 2,000 carts |", "|---|---:|---:|"]
    vols = {n: volumes(n) for n in FLEETS}
    fmt = {
        "records_per_s": ("Records per second", "{:,.0f}"),
        "records_per_day": ("Records per day", "{:,.0f}"),
        "records_per_month": ("Records per month", "{:,.0f}"),
        "records_per_year": ("Records per year", "{:,.0f}"),
        "wire_gb_per_month_at_B": ("Telemetry per month at B = 201 B (GB)", "{:,.1f}"),
        "wire_gb_per_year_at_B": ("Telemetry per year at B = 201 B (GB)", "{:,.0f}"),
        "requests_per_s": ("Ingest requests per second (60 s batches)", "{:,.1f}"),
        "requests_per_month": ("Ingest requests per month", "{:,.0f}"),
        "offline_buffer_bytes_per_cart": ("Offline buffer per cart, raw (bytes)", "{:,.0f}"),
        "offline_buffer_bytes_fleet": ("Offline buffer, whole fleet, raw (MB)", None),
        "pg_gb_per_day": ("PostgreSQL growth per day (GB)", "{:,.2f}"),
        "pg_hot_gb": ("PostgreSQL hot data, 14 days (GB)", "{:,.1f}"),
        "archive_gb_per_year": ("Archive, 1 year of Parquet at 50 B per record (GB)", "{:,.1f}"),
        "deliveries_per_month": ("Delivery records per month", "{:,.0f}"),
        "delivery_records_gb_per_year": ("Delivery records retained, 1 year (GB)", "{:,.1f}"),
    }
    for k, (label, f) in fmt.items():
        cells = [f"{vols[n][k] / 1e6:,.1f}" if f is None else f.format(vols[n][k]) for n in FLEETS]
        out.append(f"| {label} | {cells[0]} | {cells[1]} |")
    out += ["", f"Measured on-device outbox: {_outage['after_kill']['depth']:,} records occupied "
            f"{_outage['after_kill']['total_file_bytes_at_kill']:,} bytes on disk including SQLite WAL "
            f"(docs/measurements/outage_demo.json), against the {BUFFER_RECORDS * B:,}-byte raw minimum.", ""]

    for n, f in FLEETS.items():
        c = costs(f)
        t = total(c)
        res["fleets"][n] = {"volumes": vols[n], "costs_usd": c, "total_usd": t,
                            "per_cart_inr": per_cart_inr(c, n), "per_cart_inr_with_gst": per_cart_inr(c, n, gst=True),
                            "sensitivity_per_cart_inr": dict(sensitivity(n))}
        out += [f"## {n:,} carts: monthly cost", "", "| Group | Item | USD | INR |", "|---|---|---:|---:|"]
        for g, items in c.items():
            for item, usd in items.items():
                out.append(f"| {g} | {item} | {usd:,.2f} | {inr(usd)} |")
        out += [f"| **Total** | | **{t:,.2f}** | **{inr(t)}** |",
                f"| **Per cart** | | **{t / n:,.3f}** | **₹{per_cart_inr(c, n):,.2f}** (₹{per_cart_inr(c, n, gst=True):,.2f} with GST) |", ""]
        groups = sorted(((g, sum(i.values())) for g, i in c.items()), key=lambda x: -x[1])
        out += ["| Group | Share |", "|---|---:|"] + [f"| {g} | {u / t:.0%} |" for g, u in groups] + [""]
        out += ["| Sensitivity | ₹ per cart per month |", "|---|---:|"] + [f"| {k} | {v:,.2f} |" for k, v in sensitivity(n)] + [""]
        res["fleets"][n]["iot_core_messaging_usd"] = iot_core_alternative(n)

    out += ["## Alternative: AWS IoT Core instead of ALB", "",
            "Messaging, rules and connection minutes only, before the compute that would still write to PostgreSQL:", "",
            "| Carts | IoT Core USD/month | ALB + trust store + LCU USD/month |", "|---:|---:|---:|"]
    for n, f in FLEETS.items():
        edge = sum(v for k, v in costs(f)["Ingress and edge"].items() if k.startswith("ALB"))
        out.append(f"| {n:,} | {iot_core_alternative(n):,.2f} | {edge:,.2f} |")
    out += ["", "## Inputs", "", "| Input | Value | Source |", "|---|---:|---|"]
    out += [f"| `{k}` | {v:g} | {s} |" if isinstance(v, (int, float)) else f"| `{k}` | {v} | {s} |" for k, (v, s) in INPUTS.items()]
    prices = json.loads((HERE / "prices.json").read_text())["prices"]
    out += ["", "## Prices (USD, on-demand, first tier)", "", "| Price | USD | Unit | SKU | Offer published | Retrieved |", "|---|---:|---|---|---|---|"]
    out += [f"| `{k}` | {v['usd']:g} | {v['unit']} | {v['sku']} | {v['offer_published'][:10]} | {v['retrieved'][:10]} |" for k, v in prices.items()]
    out += ["", "Source: `https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<service>/current/<region>/index.json`, "
            "region ap-south-1 (Mumbai) unless the name says Hyderabad (ap-south-2); full URLs in `costs/prices.json`.", ""]
    (HERE / "results.md").write_text("\n".join(out))
    (HERE / "results.json").write_text(json.dumps(res, indent=2) + "\n")
    print("\n".join(out[:120]))


if __name__ == "__main__":
    main()
