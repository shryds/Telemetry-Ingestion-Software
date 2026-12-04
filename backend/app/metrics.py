# S = 7402
"""In-process ingestion counters.

Per process: with several API workers each keeps its own counters, and they reset on restart.
Durable figures (events stored per minute) come from PostgreSQL instead; see ingest_metrics().
"""
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone


class IngestMetrics:
    def __init__(self, window: int = 2000):
        self._lock = threading.Lock()
        self.started_at = datetime.now(timezone.utc)
        self.responses: Counter[int] = Counter()
        self.events: Counter[str] = Counter()
        self.shed = 0
        self._latency_ms: deque[float] = deque(maxlen=window)

    def record(self, status_code: int, started: float, statuses: list[str] = (), shed: bool = False) -> None:
        elapsed = (time.perf_counter() - started) * 1000
        with self._lock:
            self.responses[status_code] += 1
            self.shed += shed
            self.events.update(statuses)
            self._latency_ms.append(elapsed)

    def snapshot(self) -> dict:
        with self._lock:
            lat = sorted(self._latency_ms)
            responses, events, shed = dict(self.responses), dict(self.events), self.shed

        def pct(p):
            return round(lat[min(len(lat) - 1, int(p * len(lat)))], 2) if lat else None

        return {
            "since": self.started_at, "requests": sum(responses.values()),
            "responses_by_status": {str(k): v for k, v in sorted(responses.items())},
            "events_by_status": events, "shed_503": shed,
            "latency_ms": {"p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99), "max": lat[-1] if lat else None,
                           "window": len(lat)},
        }


ingest_metrics = IngestMetrics()
