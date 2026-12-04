# S = 7402
"""Compare the hand-worked check calculation (docs/check_calculation.md) with values from the code
and from measurements in this repository.

    .venv/bin/python scripts/check_calculation.py

HAND holds the numbers worked by hand in the document, typed in rather than computed, so the
comparison is independent of the code. A difference over 20 % is reported, not hidden; the
document explains each one.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import check_seed  # noqa: E402  (scripts/ is on sys.path when run as a script)
from costs import cost_model  # noqa: E402


def load(rel):
    return json.loads((ROOT / rel).read_text())


wire = {(r["schema"], r["events"], r["gzip"]): r for r in load("docs/measurements/wire_size.json")["rows"]}
outage = load("docs/measurements/outage_demo.json")
runs = {r: load(f"loadtest/results/{r}/summary.json") for r in ("A12032210", "B12032222", "A4s12040550", "B4s12040603")}
costs = load("costs/results.json")
vol2000 = cost_model.volumes(2000)

# (label, hand value, value from code or measurement, source of the second value)
ROWS = [
    ("B, bytes per record", 201, check_seed.B, "scripts/check_seed.py"),
    ("D, hours", 5, check_seed.D, "scripts/check_seed.py"),
    ("Offline records", 1800, check_seed.RECORDS, "scripts/check_seed.py"),
    ("Raw offline buffer, bytes", 361_800, check_seed.RAW_BUFFER, "scripts/check_seed.py"),
    ("Outbox on disk for 1,800 records incl. WAL, bytes", 361_800,
     outage["after_kill"]["total_file_bytes_at_kill"] * 1800 / outage["after_kill"]["depth"], "measured, outage demo"),
    ("Outbox payload per record, bytes (excl. SQLite and WAL)", 201,
     outage["after_kill"]["payload_bytes"] / outage["after_kill"]["depth"], "measured, outage demo (v1 dataset cart)"),
    ("Wire bytes per record, 6 gzipped v2 records per request", 201,
     wire[("v2_synthetic", 6, True)]["per_record_total"], "measured, wire_size.json"),
    ("LTE data per cart per month at 60 s uploads, MB", 52.8,
     43_800 * wire[("v2_synthetic", 6, True)]["total_per_request"] / 1e6, "measured bytes/request x 43,800"),
    ("Records/s, 2,000 carts", 200, runs["A4s12040550"]["achieved_records_per_s_steady"], "load test A, PostgreSQL"),
    ("Records/s, 4,000 carts", 400, runs["B4s12040603"]["achieved_records_per_s_steady"], "load test B, PostgreSQL"),
    ("Requests/s, 2,000 carts", 33.3, runs["A12032210"]["locust"]["Aggregated"]["rps"], "load test A baseline, Locust"),
    ("Acked records, run A (2,000 carts, 120 s ramp, 600 s steady)", 126_000,
     runs["A12032210"]["client_counters"]["acknowledged"], "load test A baseline"),
    ("Acked records, run B (4,000 carts, 180 s ramp, 600 s steady)", 264_000,
     runs["B12032222"]["client_counters"]["acknowledged"], "load test B baseline"),
    ("PostgreSQL bytes per v2 row incl. indexes", 389,
     runs["B4s12040603"]["postgres"]["delta"]["telemetry_bytes"] / runs["B4s12040603"]["postgres"]["rows"], "measured, load test B"),
    ("PostgreSQL growth per day, 2,000 carts, GB", 6.7, vol2000["pg_gb_per_day"], "costs/cost_model.py"),
    ("Reconnection backlog drain, s (360,000 records at measured peak)", 117, 568,
     "measured, run R baseline: last backlog record (loadtest/results/comparison.md)"),
    ("Monthly AWS cost, 2,000 carts, USD", 490, costs["fleets"]["2000"]["total_usd"], "costs/cost_model.py"),
    ("Cost per cart per month, 2,000 carts, INR", 22.8, costs["fleets"]["2000"]["per_cart_inr"], "costs/cost_model.py"),
    ("Cost per cart per month, 100 carts, INR", 122.6, costs["fleets"]["100"]["per_cart_inr"], "costs/cost_model.py"),
]


def main():
    out = {"S": 7402, "rows": []}
    print("| Quantity | Hand | Code / measured | Difference | Within 20 % | Source |")
    print("|---|---:|---:|---:|:-:|---|")
    for label, hand, code, src in ROWS:
        diff = (code - hand) / hand
        ok = abs(diff) <= 0.20
        out["rows"].append({"quantity": label, "hand": hand, "code": round(code, 3), "diff": round(diff, 4), "within_20pct": ok, "source": src})
        print(f"| {label} | {hand:,.1f} | {code:,.1f} | {diff:+.1%} | {'yes' if ok else '**no**'} | {src} |")
    (ROOT / "docs/measurements/check_calculation.json").write_text(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    main()
