# S = 7402
"""Uploads the outbox to POST /v1/telemetry.

Scheduling runs on the simulation clock (seconds passed in by the caller), so an accelerated run
applies the same backoff and pacing rules as a real-time one, just faster.
"""
import gzip
import json
import logging
import random

import httpx

from .outbox import Outbox

log = logging.getLogger(__name__)


class Link:
    """Simulated cellular connectivity. When down, no request leaves the gateway."""

    def __init__(self, up: bool = True):
        self.up = up


class Uploader:
    def __init__(self, outbox: Outbox, cart_id: str, url: str, *, link: Link | None = None,
                 client: httpx.Client | None = None, batch_size: int = 500, upload_interval_s: float = 60,
                 drain_interval_s: float = 5, base_backoff_s: float = 2, max_backoff_s: float = 300,
                 drop_ack_prob: float = 0.0, rng: random.Random | None = None,
                 timeout_s: float = 10):
        self.outbox, self.cart_id, self.url = outbox, cart_id, url.rstrip("/") + "/v1/telemetry"
        self.link = link or Link()
        self.client = client or httpx.Client(timeout=timeout_s)
        self.batch_size, self.max_batch = batch_size, batch_size
        self.upload_interval_s, self.drain_interval_s = upload_interval_s, drain_interval_s
        self.base_backoff_s, self.max_backoff_s = base_backoff_s, max_backoff_s
        self.drop_ack_prob = drop_ack_prob
        self.rng = rng or random.Random()
        self.next_attempt_at = 0.0
        self.failures = 0
        self.last_outcome = None
        self.last_acked_body: bytes | None = None
        self.counters = dict.fromkeys(
            ("requests", "ok", "failed", "acks_dropped", "stored", "duplicate", "dead", "retry"), 0)

    def backoff(self) -> float:
        # Full jitter: uniform over [0, cap]. When a cell tower comes back, carts that went down
        # together retry at spread-out times instead of in synchronised waves.
        cap = min(self.max_backoff_s, self.base_backoff_s * 2 ** self.failures)
        return self.rng.uniform(0, cap)

    def _body(self, batch: list[tuple[int, bytes]], now_ms: int | None) -> bytes:
        # Stored payload bytes are spliced in unchanged, so every retry is byte-identical.
        head = {"cart_id": self.cart_id, "stream_id": self.outbox.stream_id}
        if now_ms is not None:
            head["sent_at"] = now_ms
        prefix = json.dumps(head, separators=(",", ":"))[:-1].encode()
        return gzip.compress(prefix + b',"events":[' + b",".join(p for _, p in batch) + b"]}", mtime=0)

    def _fail(self, now: float, reason: str, min_delay: float = 0.0) -> str:
        self.failures += 1
        self.counters["failed"] += 1
        # Jitter is added on top of the server's Retry-After: with max(), every cart shed at the
        # same moment returned at exactly Retry-After seconds, together.
        delay = min_delay + self.backoff()
        self.next_attempt_at = now + delay
        log.info("upload failed (%s); retry in %.1fs", reason, delay)
        return reason

    def replay_last(self) -> dict[str, int]:
        """Resend the last acknowledged request byte for byte, as a device would after a lost ack.

        Demonstration only: the outbox is not touched, the server's answers are just counted.
        """
        if self.last_acked_body is None:
            return {}
        r = self.client.post(self.url, content=self.last_acked_body,
                             headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
        r.raise_for_status()
        counts: dict[str, int] = {}
        for result in r.json()["results"]:
            counts[result["status"]] = counts.get(result["status"], 0) + 1
        return counts

    def maybe_upload(self, now: float, device_now_ms: int | None = None) -> str:
        """Send at most one batch if it is due. Returns what happened, for logs and tests."""
        self.last_outcome = self._maybe_upload(now, device_now_ms)
        return self.last_outcome

    def _maybe_upload(self, now: float, device_now_ms: int | None) -> str:
        if now < self.next_attempt_at:
            return "waiting"
        batch = self.outbox.pending(self.batch_size)
        if not batch:
            self.next_attempt_at = now + self.upload_interval_s
            return "empty"
        if not self.link.up:
            return self._fail(now, "link_down")

        seqs = [seq for seq, _ in batch]
        self.counters["requests"] += 1
        try:
            r = self.client.post(self.url, content=self._body(batch, device_now_ms),
                                 headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
        except httpx.HTTPError as exc:
            # Includes timeouts after the server may already have committed: the events stay
            # in the outbox and the resend is answered "duplicate".
            return self._fail(now, f"network:{type(exc).__name__}")

        if r.status_code == 413 and self.batch_size > 1:
            self.batch_size = max(1, self.batch_size // 2)
            self.next_attempt_at = now
            return "split"
        if r.status_code != 200:
            retry_after = float(r.headers.get("Retry-After", 0) or 0)
            return self._fail(now, f"http_{r.status_code}", min_delay=retry_after)
        if self.rng.random() < self.drop_ack_prob:
            # Simulated lost response: the server committed, the gateway never saw the ack.
            self.counters["acks_dropped"] += 1
            return self._fail(now, "ack_lost")

        self.last_acked_body = r.request.content
        counts = self.outbox.apply_ack(seqs, r.json()["results"])
        for k, v in counts.items():
            self.counters[k] += v
        self.counters["ok"] += 1
        self.failures = 0
        self.batch_size = self.max_batch
        more = self.outbox.depth() > 0
        self.next_attempt_at = now + (self.drain_interval_s if more else self.upload_interval_s)
        return "sent"
