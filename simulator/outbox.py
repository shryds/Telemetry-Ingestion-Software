# S = 7402
"""Durable device outbox on SQLite.

Every sample is committed to disk before any upload is attempted, and an event leaves the outbox
only when the server has given it a final acknowledgement. Payload bytes are written once and
resent verbatim, so a retry is byte-identical to the original send.
"""
import json
import logging
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

# 24 h at one sample per 10 s: 4.8x the 1,800-record (D = 5 h) minimum. See docs/outbox.md.
log = logging.getLogger(__name__)
DEFAULT_CAPACITY = 8_640
ACKED = frozenset({"stored", "duplicate"})
DEAD = frozenset({"conflict", "invalid"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY,
    payload BLOB NOT NULL,
    created_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dead_letter (
    seq INTEGER PRIMARY KEY,
    payload BLOB NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    at REAL NOT NULL
);
"""


class Outbox:
    def __init__(self, path: str | Path, capacity: int = DEFAULT_CAPACITY):
        self.path = Path(path)
        self.capacity = capacity
        # isolation_level=None: no implicit transactions; every write goes through _tx().
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        # FULL fsyncs the WAL on every commit, so a sample survives power loss once append()
        # returns. NORMAL would be faster but can lose the last commits on power failure.
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=5000")
        # Bound the WAL: checkpoint every 256 pages (~1 MB) and truncate it back to 1 MB, so the
        # outbox's flash footprint is records + at most ~1 MB, instead of the default ~4 MB.
        self.db.execute("PRAGMA wal_autocheckpoint=256")
        self.db.execute("PRAGMA journal_size_limit=1048576")
        self.db.executescript(_SCHEMA)
        with self._tx():
            if self.get_meta("stream_id") is None:
                for key, value in (("stream_id", str(uuid.uuid4())), ("next_seq", "1"), ("boot", "0"),
                                   ("source_next", "0"), ("evicted", "0")):
                    self._set(key, value)
            self.boot = int(self.get_meta("boot")) + 1
            self._set("boot", str(self.boot))
        self.stream_id = self.get_meta("stream_id")

    @contextmanager
    def _tx(self):
        # IMMEDIATE takes the write lock up front, so read-then-write sequences (next_seq) are atomic.
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                        "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))

    def set_meta(self, key: str, value: str) -> None:
        with self._tx():
            self._set(key, value)

    def append(self, event: dict, source_next: int | None = None) -> int:
        """Assign the next seq and store the event durably. Returns the seq.

        `source_next` (the source position to resume from) advances in the same transaction, so
        after a crash the replay resumes exactly after the last stored sample: nothing skipped,
        nothing recorded twice.
        """
        with self._tx():
            seq = int(self.get_meta("next_seq"))
            payload = json.dumps({**event, "seq": seq, "boot": self.boot}, separators=(",", ":")).encode()
            self.db.execute("INSERT INTO outbox (seq, payload, created_at) VALUES (?, ?, ?)",
                            (seq, payload, time.time()))
            self._set("next_seq", str(seq + 1))
            if source_next is not None:
                self._set("source_next", str(source_next))
            overflow = self.depth() - self.capacity
            if overflow > 0:
                # Buffer full: drop the oldest. Losing old data is bad, but refusing new samples
                # would lose the current cabin temperature, which matters more operationally.
                last = self.db.execute("SELECT max(seq) FROM (SELECT seq FROM outbox ORDER BY seq LIMIT ?)",
                                       (overflow,)).fetchone()[0]
                self.db.execute("DELETE FROM outbox WHERE seq <= ?", (last,))
                self._set("evicted", str(int(self.get_meta("evicted")) + overflow))
                self._set("evicted_through_seq", str(last))
                log.warning("outbox full: %d unacknowledged event(s) dropped, through seq %d", overflow, last)
        return seq

    def pending(self, limit: int) -> list[tuple[int, bytes]]:
        return self.db.execute("SELECT seq, payload FROM outbox ORDER BY seq LIMIT ?", (limit,)).fetchall()

    def apply_ack(self, sent_seqs: list[int], results: list[dict]) -> dict[str, int]:
        """Apply per-event results. Events without a final result stay for retry."""
        by_index = {r["index"]: r for r in results}
        counts = {"stored": 0, "duplicate": 0, "dead": 0, "retry": 0}
        with self._tx():
            for index, seq in enumerate(sent_seqs):
                r = by_index.get(index)
                status = r["status"] if r and r.get("seq") == seq else None
                if status in ACKED:
                    self.db.execute("DELETE FROM outbox WHERE seq = ?", (seq,))
                    counts[status] += 1
                elif status in DEAD:
                    self.db.execute(
                        "INSERT OR REPLACE INTO dead_letter (seq, payload, status, detail, at) "
                        "SELECT seq, payload, ?, ?, ? FROM outbox WHERE seq = ?",
                        (status, r.get("detail"), time.time(), seq))
                    self.db.execute("DELETE FROM outbox WHERE seq = ?", (seq,))
                    counts["dead"] += 1
                else:
                    self.db.execute("UPDATE outbox SET attempts = attempts + 1 WHERE seq = ?", (seq,))
                    counts["retry"] += 1
        return counts

    def mark_attempt(self, seqs: list[int]) -> None:
        with self._tx():
            self.db.executemany("UPDATE outbox SET attempts = attempts + 1 WHERE seq = ?", [(s,) for s in seqs])

    def depth(self) -> int:
        return self.db.execute("SELECT count(*) FROM outbox").fetchone()[0]

    def stats(self) -> dict:
        depth, oldest, payload_bytes = self.db.execute(
            "SELECT count(*), min(created_at), coalesce(sum(length(payload)), 0) FROM outbox").fetchone()
        files = {p.name: p.stat().st_size for p in self.path.parent.glob(self.path.name + "*")}
        return {
            "stream_id": self.stream_id, "boot": self.boot, "depth": depth,
            "oldest_pending_age_s": round(time.time() - oldest, 1) if oldest else None,
            "next_seq": int(self.get_meta("next_seq")), "source_next": int(self.get_meta("source_next")),
            "dead_letter": self.db.execute("SELECT count(*) FROM dead_letter").fetchone()[0],
            "evicted": int(self.get_meta("evicted")),
            "evicted_through_seq": int(self.get_meta("evicted_through_seq") or 0),
            "capacity": self.capacity,
            "capacity_warning": depth >= 0.8 * self.capacity or int(self.get_meta("evicted")) > 0,
            "payload_bytes": payload_bytes,
            "file_bytes": files, "total_file_bytes": sum(files.values()),
        }

    def close(self) -> None:
        self.db.close()
