# S = 7402
"""One Locust user = one cart.

Each cart samples a schema v2 record every 10 s of wall time and uploads what is pending on its
own schedule, as the gateway does:
  UPLOAD_INTERVAL_S=60  production design: ~6 records per request (default)
  UPLOAD_INTERVAL_S=10  unbatched: one record per request
Carts start at a random phase, so uploads are spread instead of synchronised. Records that were
not acknowledged stay pending and are resent, so retries produce real duplicates.

BURST_CARTS carts start with BURST_BACKLOG records already buffered (a reconnecting cart after an
outage) and drain them in 500-record batches every 5 s, starting at a random moment within the
first minute (backoff jitter), then continue normally.

After SAMPLING_ENDS_AT (epoch s) carts stop sampling but keep uploading, so the drain phase that
run.py adds lets pending records reach the server before reconciliation.

Configured by run.py through environment variables; counters are written to $OUT_DIR/counters.json
and per-cart state to $OUT_DIR/carts.json.
"""
import gzip
import itertools
import json
import os
import random
import time
import uuid
from collections import Counter
from pathlib import Path

import gevent
from locust import HttpUser, constant, events, task

RUN = os.environ.get("RUN_ID", "dev")
SAMPLE_S = 10
UPLOAD_S = float(os.environ.get("UPLOAD_INTERVAL_S", 60))
BURST_CARTS = int(os.environ.get("BURST_CARTS", 0))
BURST_BACKLOG = int(os.environ.get("BURST_BACKLOG", 1800))
SAMPLING_ENDS_AT = float(os.environ.get("SAMPLING_ENDS_AT", "inf"))
BATCH, DRAIN_S = 500, 5
HEADERS = {"Content-Type": "application/json", "Content-Encoding": "gzip"}

_ids = itertools.count(1)
_carts: list["Cart"] = []
totals: Counter = Counter()


class Cart(HttpUser):
    wait_time = constant(0)

    def on_start(self):
        self.n = next(_ids)
        _carts.append(self)
        self.cart_id = f"{RUN}-{self.n:04d}"
        self.stream_id = str(uuid.uuid4())
        self.rng = random.Random(self.n)
        self.seq, self.pending, self.failures, self.acked_through = 0, [], 0, 0
        self.rejected = Counter()
        self.temp = 4.0 + self.rng.random() * 2
        now = time.time()
        self.burst = self.n <= BURST_CARTS
        if self.burst:
            self.next_sample = now - BURST_BACKLOG * SAMPLE_S
            self._sample_until(now)
            self.next_upload = now + self.rng.uniform(0, 60)
        else:
            self.next_sample = now + self.rng.uniform(0, SAMPLE_S)
            self.next_upload = now + self.rng.uniform(0, UPLOAD_S)

    def _sample_until(self, now: float):
        while self.next_sample <= min(now, SAMPLING_ENDS_AT):
            self.seq += 1
            on = self.seq % 6 < 2
            self.temp = min(7.5, max(2.5, self.temp + (-0.04 if on else 0.02) + self.rng.gauss(0, 0.01)))
            self.pending.append({
                "schema_version": 2, "seq": self.seq, "boot": 1, "ts": int(self.next_sample * 1000),
                "cabin_temp_c": round(self.temp, 2), "door_open": False, "compressor_on": on,
                "soc_pct": round(max(0.0, 95 - self.seq * 0.002), 2),
                "probe_temp_c": round(self.temp - 0.3, 2), "ambient_temp_c": 31.5,
                "battery_v": 51.2, "battery_a": -6.5 if on else -1.2,
                "lat": 12.97 + self.n * 1e-4, "lon": 77.59, "rssi_dbm": -85, "fault_codes": []})
            self.next_sample += SAMPLE_S
            totals["generated"] += 1

    @task
    def upload(self):
        delay = self.next_upload - time.time()
        if delay > 0:
            gevent.sleep(delay)
        now = time.time()
        self._sample_until(now)
        batch = self.pending[:BATCH]
        if not batch:
            self.next_upload += UPLOAD_S
            return
        draining = len(self.pending) > BATCH
        body = gzip.compress(json.dumps({"cart_id": self.cart_id, "stream_id": self.stream_id, "events": batch},
                                        separators=(",", ":")).encode())
        totals["records_sent"] += len(batch)
        totals["requests"] += 1
        name = "/v1/telemetry backlog" if self.burst and len(batch) == BATCH else "/v1/telemetry"
        with self.client.post("/v1/telemetry", data=body, headers=HEADERS, name=name, timeout=30,
                              catch_response=True) as r:
            if r.status_code == 200:
                statuses = Counter(x["status"] for x in r.json()["results"])
                totals.update(statuses)
                acked = statuses["stored"] + statuses["duplicate"]
                totals["acknowledged"] += acked
                if acked != len(batch):
                    self.rejected.update({k: v for k, v in statuses.items() if k not in ("stored", "duplicate")})
                    r.failure(f"unexpected statuses {dict(statuses)}")
                self.acked_through = batch[-1]["seq"]
                del self.pending[:len(batch)]
                self.failures = 0
                r.success()
            else:
                totals["failed_requests"] += 1
                self.failures += 1
                r.failure(f"HTTP {r.status_code}")
        if r.status_code != 200:
            # Same rule as the gateway: Retry-After plus full-jitter backoff, capped at 300 s.
            retry_after = float(r.headers.get("Retry-After", 0) or 0)
            if r.status_code == 503:
                totals["shed_or_unavailable_503"] += 1
            self.next_upload = time.time() + retry_after + self.rng.uniform(0, min(300, 2 * 2 ** self.failures))
        elif draining:
            self.next_upload = time.time() + DRAIN_S
        else:
            self.next_upload = max(self.next_upload + UPLOAD_S, time.time())


@events.quitting.add_listener
def _write_counters(environment, **_):
    out = Path(os.environ.get("OUT_DIR", "."))
    totals["carts_started"] = len(_carts)
    totals["pending_at_stop"] = sum(len(c.pending) for c in _carts)
    (out / "counters.json").write_text(json.dumps(dict(totals), indent=2) + "\n")
    (out / "carts.json").write_text(json.dumps(
        [{"cart_id": c.cart_id, "generated": c.seq, "acked_through": c.acked_through, "pending": len(c.pending),
          "rejected": dict(c.rejected)} for c in _carts]) + "\n")
