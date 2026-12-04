# S = 7402
"""Load the supplied dataset into the running API, then add SYNTHETIC deliveries for the demo.

    docker compose up -d && .venv/bin/python -m simulator.load_dataset

Each of the 40 dataset carts is replayed by its own gateway process through the real outbox and
POST /v1/telemetry, accelerated. Outboxes live in .demo/outboxes/, so rerunning resumes instead of
creating duplicate streams. The dataset has no deliveries: every delivery created here is
synthetic=true with reference SYN-*, and must not be presented as real delivery data.
"""
import argparse
import json
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".demo"
CARTS = range(1, 41)
DELIVERY_STARTS_H = (0.5, 3.5, 6.5, 9.5)   # hours after the replay's first sample
DELIVERY_LENGTH = timedelta(minutes=90)


def base_ms() -> int:
    # Fixed on first run so reruns and the outboxes agree; the 12.6 h replay ends ~25 min ago.
    path = STATE / "base_ms"
    if not path.exists():
        STATE.mkdir(parents=True, exist_ok=True)
        path.write_text(str(int(time.time() * 1000) - 13 * 3600 * 1000))
    return int(path.read_text())


def replay(n: int, url: str, base: int) -> dict:
    (STATE / "outboxes").mkdir(parents=True, exist_ok=True)
    out = subprocess.run(
        [sys.executable, "-m", "simulator.gateway", "--cart-id", f"cart-{n:03d}",
         "--db", str(STATE / "outboxes" / f"cart-{n:03d}.sqlite"), "--url", url, "--dataset-cart", str(n),
         "--base-ms", str(base), "--upload-interval-s", "3000", "--until-drained"],
        cwd=ROOT, capture_output=True, text=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--workers", type=int, default=8)
    args = p.parse_args()

    httpx.get(f"{args.url}/ready", timeout=5).raise_for_status()
    base = base_ms()
    started = time.monotonic()
    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(lambda n: replay(n, args.url, base), CARTS))
    produced = sum(r["produced"] for r in results)
    pending = sum(r["outbox"]["depth"] for r in results)
    print(f"replayed {len(results)} carts, {produced} new samples, {pending} pending, "
          f"{time.monotonic() - started:.0f} s")

    t0 = datetime.fromtimestamp(base / 1000, tz=timezone.utc)
    created = existing = 0
    with httpx.Client(base_url=args.url, timeout=30) as api:
        for n in CARTS:
            for k, h in enumerate(DELIVERY_STARTS_H, 1):
                start = t0 + timedelta(hours=h)
                r = api.post("/v1/deliveries", json={
                    "cart_id": f"cart-{n:03d}", "reference": f"SYN-{n:03d}-{k}", "synthetic": True,
                    "started_at": start.isoformat(), "ended_at": (start + DELIVERY_LENGTH).isoformat()})
                if r.status_code == 409:
                    existing += 1
                else:
                    r.raise_for_status()
                    created += 1
        verdicts = Counter()
        notable = []
        page = api.get("/v1/deliveries", params={"synthetic": True, "limit": 500}).json()["items"]
        for d in page:
            rec = api.get(f"/v1/deliveries/{d['id']}/temperature-record").json()
            verdicts[rec["verdict"]] += 1
            if rec["verdict"] != "readings_in_range":
                notable.append(f"{d['reference']}: {rec['verdict']} ({'; '.join(rec['reasons'])})")
    print(f"synthetic deliveries: {created} created, {existing} already present; verdicts {dict(verdicts)}")
    for line in sorted(notable):
        print("  " + line)


if __name__ == "__main__":
    main()
