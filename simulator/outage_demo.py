# S = 7402
"""Accelerated 5-hour outage demonstration against the running API and PostgreSQL.

    docker compose up -d && .venv/bin/python -m simulator.outage_demo

This compresses simulated time; it is not a real-duration endurance test. The gateway runs as
separate OS processes and the outage process is killed with SIGKILL, so durability is tested
against a real crash rather than a clean shutdown. All checks read PostgreSQL directly.
"""
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

from .gateway import DEFAULT_DATASET
from .sources import DatasetSource

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "measurements" / "outage_demo.json"
S = 7402
B = 180 + S % 121
D_HOURS = 2 + S % 7
MIN_RECORDS = D_HOURS * 3600 // 10
DATASET_CART = 30          # contains the step fault, which lands inside the outage window
ONLINE_BEFORE = 360        # 1 h of normal transmission
OUTAGE_TARGET = MIN_RECORDS + 100
ONLINE_AFTER = 360
DROP_ACK_PROB = 0.25


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        for line in (ROOT / ".env").read_text().splitlines():
            if line.startswith("DATABASE_URL="):
                url = line.split("=", 1)[1].strip()
    return url.replace("postgresql+psycopg://", "postgresql://")


def run_gateway(args: list[str]) -> dict:
    out = subprocess.run([sys.executable, "-m", "simulator.gateway", *args], cwd=ROOT,
                         capture_output=True, text=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def outbox_snapshot(db: Path) -> dict:
    files = {p.name: p.stat().st_size for p in db.parent.glob(db.name + "*")}
    con = sqlite3.connect(db)
    meta = dict(con.execute("SELECT key, value FROM meta"))
    snap = {
        "integrity": con.execute("PRAGMA integrity_check").fetchone()[0],
        "depth": con.execute("SELECT count(*) FROM outbox").fetchone()[0],
        "payload_bytes": con.execute("SELECT coalesce(sum(length(payload)), 0) FROM outbox").fetchone()[0],
        "seq_range": list(con.execute("SELECT min(seq), max(seq) FROM outbox").fetchone()),
        "meta": {k: meta[k] for k in ("stream_id", "boot", "next_seq", "source_next")},
        "files_at_kill": files, "total_file_bytes_at_kill": sum(files.values()),
    }
    con.close()
    # Size after a checkpoint, measured on a copy so the crashed files stay untouched for restart.
    copy = Path(tempfile.mkdtemp()) / db.name
    for p in db.parent.glob(db.name + "*"):
        shutil.copy(p, copy.parent / p.name)
    c = sqlite3.connect(copy)
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()
    snap["db_file_bytes_after_checkpoint"] = copy.stat().st_size
    shutil.rmtree(copy.parent)
    return snap


def v2_outbox_size(n: int) -> dict:
    """Outbox size for synthetic v2 records (ambient, battery V, GPS, RSSI), generated offline."""
    workdir = Path(tempfile.mkdtemp(prefix="outbox-v2-"))
    db = workdir / "outbox.sqlite"
    run_gateway(["--cart-id", "size-v2", "--db", str(db), "--source", "synthetic", "--offline", "--max-samples", str(n)])
    con = sqlite3.connect(db)
    payload = con.execute("SELECT sum(length(payload)) FROM outbox").fetchone()[0]
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    size = db.stat().st_size
    shutil.rmtree(workdir)
    return {"records": n, "payload_bytes_per_record": round(payload / n, 1), "db_bytes_per_record": round(size / n, 1)}


def depth(db: Path) -> int:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        n = con.execute("SELECT count(*) FROM outbox").fetchone()[0]
        con.close()
        return n
    except sqlite3.OperationalError:
        return 0


def step(n, text):
    print(f"[{n}] {text}", flush=True)


def main():
    httpx.get("http://localhost:8000/ready", timeout=5).raise_for_status()
    run_id = uuid.uuid4().hex[:8]
    cart_id = f"demo030-{run_id}"
    workdir = Path(tempfile.mkdtemp(prefix="outbox-"))
    db = workdir / "outbox.sqlite"
    base_ms = int(time.time() * 1000) - 13 * 3600 * 1000
    common = ["--cart-id", cart_id, "--db", str(db), "--dataset-cart", str(DATASET_CART), "--base-ms", str(base_ms)]
    report = {"S": S, "B": B, "D_hours": D_HOURS, "min_records": MIN_RECORDS, "min_raw_buffer_bytes": MIN_RECORDS * B,
              "run_id": run_id, "cart_id": cart_id, "dataset_cart": DATASET_CART, "accelerated": True,
              "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    step(1, f"normal transmission: {ONLINE_BEFORE} samples (1 h simulated), link up")
    report["phase1_online"] = run_gateway(common + ["--max-samples", str(ONLINE_BEFORE), "--until-drained"])
    assert report["phase1_online"]["outbox"]["depth"] == 0

    step(2, "connectivity lost; gateway keeps sampling into the outbox")
    proc = subprocess.Popen([sys.executable, "-m", "simulator.gateway", *common, "--offline",
                             "--speed", "2000", "--max-samples", str(OUTAGE_TARGET * 2)],
                            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while depth(db) < OUTAGE_TARGET:
        if proc.poll() is not None:
            raise SystemExit("gateway exited before the outage target was reached")
        time.sleep(0.05)

    step(3, f"buffer depth >= {OUTAGE_TARGET} (minimum {MIN_RECORDS})")
    step(4, f"SIGKILL gateway pid {proc.pid} mid-run")
    proc.send_signal(signal.SIGKILL)
    proc.wait()
    report["killed_with"] = "SIGKILL"

    step(5, "inspect outbox on disk after the crash")
    snap = outbox_snapshot(db)
    report["after_kill"] = snap
    next_seq, source_next = int(snap["meta"]["next_seq"]), int(snap["meta"]["source_next"])
    assert snap["integrity"] == "ok"
    assert snap["depth"] >= MIN_RECORDS
    assert snap["depth"] == next_seq - 1 - ONLINE_BEFORE, "every sample since the outage is pending"
    assert source_next == next_seq - 1, "replay position and seq advanced together"
    print(f"    pending={snap['depth']}  seq {snap['seq_range'][0]}..{snap['seq_range'][1]}  "
          f"on disk={snap['total_file_bytes_at_kill']:,} B  integrity={snap['integrity']}")

    step(6, f"network restored; gateway restarted, {ONLINE_AFTER} more samples, {DROP_ACK_PROB:.0%} of acks dropped")
    report["phase3_recovery"] = run_gateway(common + ["--max-samples", str(ONLINE_AFTER), "--until-drained",
                                                      "--drop-ack-prob", str(DROP_ACK_PROB)])
    final = report["phase3_recovery"]["outbox"]
    assert final["depth"] == 0
    generated = final["next_seq"] - 1

    step(7, "reconcile PostgreSQL against everything the gateway generated")
    source = DatasetSource(DEFAULT_DATASET, DATASET_CART, base_ms)
    with psycopg.connect(database_url()) as con:
        rows = con.execute(
            "SELECT seq, boot, device_ts, cabin_temp_c, door_open, compressor_on, soc_pct, flags "
            "FROM telemetry WHERE cart_id = %s ORDER BY seq", (cart_id,)).fetchall()
        streams = con.execute("SELECT count(DISTINCT stream_id) FROM telemetry WHERE cart_id = %s", (cart_id,)).fetchone()[0]
        latest_seq = con.execute("SELECT latest_seq FROM carts WHERE cart_id = %s", (cart_id,)).fetchone()[0]

    seqs = [r[0] for r in rows]
    mismatches = 0
    for seq, _, device_ts, temp, door, comp, soc, _ in rows:
        e = source.event(seq - 1)
        if (int(device_ts.timestamp() * 1000), temp, door, comp, soc) != (
                e["ts"], e["cabin_temp_c"], e["door_open"], e["compressor_on"], e["soc_pct"]):
            mismatches += 1
    flags = {}
    for r in rows:
        for f in r[7]:
            flags.setdefault(f, []).append(r[0])

    checks = {
        "generated": generated,
        "rows_in_postgres": len(rows),
        "distinct_seq": len(set(seqs)),
        "missing_seqs": sorted(set(range(1, generated + 1)) - set(seqs)),
        "duplicate_rows": len(rows) - len(set(seqs)),
        "value_mismatches_vs_source": mismatches,
        "streams": streams,
        "boots_seen": sorted({r[1] for r in rows}),
        "carts_latest_seq": latest_seq,
        "flags": {k: v for k, v in flags.items()},
        "duplicates_acknowledged_after_lost_acks": report["phase3_recovery"]["uploader"]["duplicate"],
        "acks_dropped": report["phase3_recovery"]["uploader"]["acks_dropped"],
    }
    report["reconciliation"] = checks
    assert checks["rows_in_postgres"] == generated and not checks["missing_seqs"]
    assert checks["duplicate_rows"] == 0 and mismatches == 0 and latest_seq == generated

    step(8, f"no duplicates: {len(rows)} rows, {len(set(seqs))} distinct seq "
            f"({checks['duplicates_acknowledged_after_lost_acks']} resends answered 'duplicate')")
    step(9, f"no loss: seq 1..{generated} all present and equal to the source samples")

    # The WAL is capped (outbox.py), so it is a fixed overhead, not a per-record cost.
    wal_cap, shm = 1_048_576, 32_768
    per_record = snap["db_file_bytes_after_checkpoint"] / snap["depth"]
    v2 = v2_outbox_size(MIN_RECORDS + 100)
    report["disk"] = {
        "pending_records": snap["depth"],
        "v1_payload_bytes_per_record": round(snap["payload_bytes"] / snap["depth"], 1),
        "v1_db_bytes_per_record_after_checkpoint": round(per_record, 1),
        "total_bytes_on_disk_at_kill": snap["total_file_bytes_at_kill"],
        "wal_cap_bytes": wal_cap,
        "min_raw_buffer_bytes": MIN_RECORDS * B,
        "v1_projected_bytes_for_min_records": round(per_record * MIN_RECORDS + wal_cap + shm),
        "v2_synthetic": v2,
        "v2_projected_bytes_for_min_records": round(v2["db_bytes_per_record"] * MIN_RECORDS + wal_cap + shm),
        "v2_projected_bytes_for_capacity_8640": round(v2["db_bytes_per_record"] * 8640 + wal_cap + shm),
    }
    report["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, indent=2, default=str) + "\n")
    shutil.rmtree(workdir)

    d = report["disk"]
    print(f"\ndisk at kill: {d['total_bytes_on_disk_at_kill']:,} B for {d['pending_records']} records "
          f"(db + WAL capped at {d['wal_cap_bytes']:,} B)")
    print(f"per record in db: v1 {d['v1_db_bytes_per_record_after_checkpoint']} B, "
          f"v2 {d['v2_synthetic']['db_bytes_per_record']} B; raw minimum {MIN_RECORDS} x {B} B = {MIN_RECORDS * B:,} B")
    print(f"projected for {MIN_RECORDS} records incl. WAL: v1 {d['v1_projected_bytes_for_min_records']:,} B, "
          f"v2 {d['v2_projected_bytes_for_min_records']:,} B; v2 at 8,640 capacity: {d['v2_projected_bytes_for_capacity_8640']:,} B")
    print(f"flags stored: { {k: len(v) for k, v in flags.items()} }")
    print(f"wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
