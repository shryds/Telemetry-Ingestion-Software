# S = 7402
"""Run one load-test scenario against the running API, then reconcile against PostgreSQL.

    docker compose up -d
    .venv/bin/python -m loadtest.run --scenario A --carts 2000

Writes loadtest/results/<run_id>/: Locust CSV + HTML, resource samples, counters and summary.json.
Each run uses its own cart-ID prefix (the run ID), so reconciliation counts only its own rows.
"""
import argparse
import json
import os
import platform
import resource
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil
import psycopg

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "loadtest" / "results"


def database_url() -> str:
    for line in (ROOT / ".env").read_text().splitlines():
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().replace("postgresql+psycopg://", "postgresql://")
    raise SystemExit("DATABASE_URL not found in .env")


class ResourceSampler(threading.Thread):
    """docker stats for the API and DB containers plus the Locust process, every ~5 s."""

    def __init__(self, out: Path, locust_pid: int):
        super().__init__(daemon=True)
        self.out, self.stop, self.locust = out, threading.Event(), psutil.Process(locust_pid)
        self.rows: list[dict] = []

    def run(self):
        self.locust.cpu_percent()
        while not self.stop.is_set():
            t = time.time()
            stats = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                                   capture_output=True, text=True).stdout.splitlines()
            row = {"t": round(t, 1)}
            for line in stats:
                s = json.loads(line)
                name = s["Name"].split("-")[-2] if s["Name"].count("-") >= 2 else s["Name"]
                row[f"{name}_cpu_pct"] = float(s["CPUPerc"].rstrip("%"))
                row[f"{name}_mem"] = s["MemUsage"].split(" / ")[0]
            try:
                row["locust_cpu_pct"] = self.locust.cpu_percent()
                row["locust_rss_mb"] = round(self.locust.memory_info().rss / 2**20, 1)
            except psutil.NoSuchProcess:
                break
            self.rows.append(row)
            self.stop.wait(max(0.0, 5 - (time.time() - t)))
        self.out.write_text("\n".join(json.dumps(r) for r in self.rows) + "\n")


def pg_counters(conn) -> dict:
    db = conn.execute("SELECT xact_commit, xact_rollback, tup_inserted, deadlocks, blks_read, blks_hit "
                      "FROM pg_stat_database WHERE datname = current_database()").fetchone()
    size = conn.execute("SELECT pg_total_relation_size('telemetry'), pg_database_size(current_database()), "
                        "coalesce(pg_total_relation_size(to_regclass('event_registry')), 0)").fetchone()
    return {"xact_commit": db[0], "xact_rollback": db[1], "tup_inserted": db[2], "deadlocks": db[3],
            "blks_read": db[4], "blks_hit": db[5], "telemetry_bytes": size[0], "database_bytes": size[1],
            "registry_bytes": size[2]}


def reconcile(conn, like: str, carts: list[dict]) -> dict:
    """Per-identity accounting. A cart generated seqs 1..generated; seqs 1..acked_through were
    acknowledged; the rest were still pending in the cart when the test stopped."""
    db = {c: (n, lo, hi, acked) for c, n, lo, hi, acked in conn.execute("""
        SELECT t.cart_id, count(*), min(seq), max(seq), count(*) FILTER (WHERE seq <= x.acked_through)
        FROM telemetry t JOIN (SELECT * FROM jsonb_to_recordset(%s::jsonb) AS x(cart_id text, acked_through bigint)) x
             USING (cart_id)
        WHERE t.cart_id LIKE %s GROUP BY t.cart_id""",
        (json.dumps([{"cart_id": c["cart_id"], "acked_through": c["acked_through"]} for c in carts]), like)).fetchall()}
    r = dict.fromkeys(("generated", "persisted", "acknowledged", "acknowledged_not_persisted", "pending_in_carts",
                       "pending_already_persisted", "pending_not_persisted", "rejected", "outside_generated_range",
                       "unaccounted", "carts_with_zero_rows"), 0)
    for c in carts:
        n, lo, hi, acked = db.get(c["cart_id"], (0, None, None, 0))
        rejected = sum(c["rejected"].values())
        r["generated"] += c["generated"]
        r["persisted"] += n
        r["acknowledged"] += c["acked_through"] - rejected
        r["acknowledged_not_persisted"] += c["acked_through"] - rejected - acked
        r["pending_in_carts"] += c["pending"]
        r["pending_already_persisted"] += n - acked
        r["pending_not_persisted"] += c["pending"] - (n - acked)
        r["rejected"] += rejected
        r["outside_generated_range"] += int(n and (lo < 1 or hi > c["generated"]))
        r["carts_with_zero_rows"] += n == 0
    r["unaccounted"] = r["generated"] - r["persisted"] - r["pending_not_persisted"] - r["rejected"]
    r["complete"] = r["unaccounted"] == 0 and r["acknowledged_not_persisted"] == 0 and r["outside_generated_range"] == 0
    return r


def summarise_locust(prefix: Path) -> dict:
    import csv
    rows = {r["Name"]: r for r in csv.DictReader(open(f"{prefix}_stats.csv"))}
    out = {}
    for name, r in rows.items():
        out[name] = {k: r[v] for k, v in (
            ("requests", "Request Count"), ("failures", "Failure Count"), ("rps", "Requests/s"),
            ("p50_ms", "50%"), ("p95_ms", "95%"), ("p99_ms", "99%"), ("max_ms", "Max Response Time"),
            ("avg_ms", "Average Response Time"))}
        out[name] = {k: (float(v) if v not in ("N/A", "") else None) for k, v in out[name].items()}
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scenario", required=True, help="label, also the cart-ID prefix stem")
    p.add_argument("--carts", type=int, required=True)
    p.add_argument("--ramp-s", type=int, default=120)
    p.add_argument("--steady-s", type=int, default=600)
    p.add_argument("--upload-interval-s", type=float, default=60)
    p.add_argument("--burst-carts", type=int, default=0)
    p.add_argument("--burst-backlog", type=int, default=1800)
    p.add_argument("--drain-s", type=int, default=120, help="upload-only phase after sampling stops")
    p.add_argument("--host", default="http://localhost:8000")
    args = p.parse_args()

    run_id = f"{args.scenario}{datetime.now(timezone.utc):%m%d%H%M}"
    out = RESULTS / run_id
    out.mkdir(parents=True, exist_ok=True)
    # One socket per cart: the default macOS limit of 256 open files is far too low.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 65536), hard))

    conn = psycopg.connect(database_url(), autocommit=True)
    before = pg_counters(conn)
    started = datetime.now(timezone.utc)
    env = os.environ | {"RUN_ID": run_id, "OUT_DIR": str(out), "UPLOAD_INTERVAL_S": str(args.upload_interval_s),
                        "BURST_CARTS": str(args.burst_carts), "BURST_BACKLOG": str(args.burst_backlog),
                        "SAMPLING_ENDS_AT": str(started.timestamp() + args.ramp_s + args.steady_s)}
    cmd = [sys.executable, "-m", "locust", "-f", str(ROOT / "loadtest" / "locustfile.py"), "--headless",
           "--host", args.host, "-u", str(args.carts), "-r", f"{args.carts / args.ramp_s:.3f}",
           "-t", f"{args.ramp_s + args.steady_s + args.drain_s}s", "--reset-stats", "--stop-timeout", "0",
           "--csv", str(out / "locust"), "--csv-full-history", "--html", str(out / "locust.html"),
           "--loglevel", "WARNING"]
    with open(out / "locust.log", "w") as log:
        proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
        sampler = ResourceSampler(out / "resources.jsonl", proc.pid)
        sampler.start()
        proc.wait()
    sampler.stop.set()
    sampler.join()
    time.sleep(2)
    after = pg_counters(conn)
    ended = datetime.now(timezone.utc)

    counters = json.loads((out / "counters.json").read_text())
    like = f"{run_id}-%"
    rows, identities, carts = conn.execute(
        "SELECT count(*), count(DISTINCT (cart_id, stream_id, seq)), count(DISTINCT cart_id) "
        "FROM telemetry WHERE cart_id LIKE %s", (like,)).fetchone()
    gaps = conn.execute("""SELECT count(*) FROM (SELECT cart_id, stream_id, max(seq) - min(seq) + 1 - count(*) AS missing
                           FROM telemetry WHERE cart_id LIKE %s GROUP BY 1, 2) g WHERE missing <> 0""", (like,)).fetchone()[0]
    # Achieved record throughput from PostgreSQL receipt times, steady phase only (after the ramp,
    # and excluding the last 60 s, when Locust stops carts mid-schedule).
    steady_from = started.timestamp() + args.ramp_s + 60
    steady_to = started.timestamp() + args.ramp_s + args.steady_s - 60
    per_second = conn.execute("""
        SELECT floor(extract(epoch FROM received_at)) AS s, count(*) FROM telemetry
        WHERE cart_id LIKE %s AND received_at >= to_timestamp(%s) AND received_at < to_timestamp(%s)
        GROUP BY 1 ORDER BY 1""", (like, steady_from, steady_to)).fetchall()
    window = steady_to - steady_from
    steady_records = sum(n for _, n in per_second)
    flags = dict(conn.execute("SELECT f, count(*) FROM telemetry, unnest(flags) f WHERE cart_id LIKE %s GROUP BY 1",
                              (like,)).fetchall())
    (out / "db_records_per_second.json").write_text(json.dumps([[int(s), n] for s, n in per_second]) + "\n")

    res = sampler.rows
    def peak_avg(key):
        vals = [r[key] for r in res if key in r]
        return {"avg": round(sum(vals) / len(vals), 1), "max": max(vals)} if vals else None

    summary = {
        "S": 7402, "run_id": run_id, "scenario": args.scenario, "started_at": started.isoformat(), "ended_at": ended.isoformat(),
        "revision": subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                                   text=True).stdout.strip(),
        "config": {"carts": args.carts, "ramp_s": args.ramp_s, "steady_s": args.steady_s, "drain_s": args.drain_s,
                   "sample_interval_s": 10, "upload_interval_s": args.upload_interval_s,
                   "burst_carts": args.burst_carts, "burst_backlog_records": args.burst_backlog if args.burst_carts else 0,
                   "schema_version": 2, "host": args.host},
        "machine": {"cpu": subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip(),
                    "cores": psutil.cpu_count(), "ram_gb": round(psutil.virtual_memory().total / 2**30, 1),
                    "os": f"macOS {platform.mac_ver()[0]}", "python": platform.python_version(),
                    "note": "Locust, Docker Desktop VM (API + PostgreSQL) on the same machine"},
        "expected_records_per_s": args.carts / 10,
        "achieved_records_per_s_steady": round(steady_records / window, 1) if window > 0 else None,
        "steady_window_s": window,
        "locust": summarise_locust(out / "locust"),
        "client_counters": counters,
        "reconciliation": reconcile(conn, like, json.loads((out / "carts.json").read_text())),
        "postgres": {"rows": rows, "distinct_identities": identities, "carts": carts, "streams_with_gaps": gaps,
                     "flags": flags, "delta": {k: after[k] - before[k] for k in after}},
        "resources": {k: peak_avg(k) for k in ("api_cpu_pct", "db_cpu_pct", "locust_cpu_pct", "locust_rss_mb")},
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    agg = summary["locust"].get("Aggregated", {})
    print(json.dumps({"run_id": run_id, "expected_rps": summary["expected_records_per_s"],
                      "achieved_rps": summary["achieved_records_per_s_steady"], "http": agg,
                      "acknowledged": counters.get("acknowledged"), "rows": rows, "gaps": gaps,
                      "pending_at_stop": counters.get("pending_at_stop"), "reconciliation": summary["reconciliation"],
                      "registry_bytes_delta": summary["postgres"]["delta"]["registry_bytes"],
                      "resources": summary["resources"]}, indent=1))


if __name__ == "__main__":
    main()
