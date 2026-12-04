# S = 7402
import gzip
import json
import random

import httpx
import pytest

from simulator.gateway import DEFAULT_DATASET
from simulator.outbox import Outbox
from simulator.sources import DatasetSource, SyntheticSource
from simulator.uplink import Link, Uploader


def ev(i):
    return {"schema_version": 1, "ts": 1_764_900_000_000 + i * 10_000, "cabin_temp_c": 5.0,
            "door_open": False, "compressor_on": False, "soc_pct": 99.0}


@pytest.fixture
def path(tmp_path):
    return tmp_path / "outbox.sqlite"


# --- outbox ---------------------------------------------------------------------------------

def test_identity_and_pending_events_survive_reopen(path):
    ob = Outbox(path)
    stream = ob.stream_id
    for i in range(5):
        ob.append(ev(i), source_next=i + 1)
    ob.close()

    ob = Outbox(path)
    assert ob.stream_id == stream
    assert ob.boot == 2
    assert ob.depth() == 5
    assert ob.append(ev(5)) == 6, "seq continues after restart"
    assert json.loads(ob.pending(10)[-1][1])["boot"] == 2
    assert ob.stats()["source_next"] == 5


def test_payload_bytes_are_stable(path):
    ob = Outbox(path)
    ob.append(ev(0))
    first = ob.pending(1)[0][1]
    ob.close()
    assert Outbox(path).pending(1)[0][1] == first


def test_ack_handling_final_dead_and_retry(path):
    ob = Outbox(path)
    seqs = [ob.append(ev(i)) for i in range(5)]
    results = [{"index": 0, "seq": 1, "status": "stored"},
               {"index": 1, "seq": 2, "status": "duplicate"},
               {"index": 2, "seq": 3, "status": "invalid", "detail": "bad"},
               {"index": 3, "seq": 4, "status": "unsupported_version"}]
    # index 4 missing from the response: must be kept.
    counts = ob.apply_ack(seqs, results)
    assert counts == {"stored": 1, "duplicate": 1, "dead": 1, "retry": 2}
    assert [s for s, _ in ob.pending(10)] == [4, 5]
    assert ob.stats()["dead_letter"] == 1


def test_ack_with_mismatched_seq_is_not_trusted(path):
    ob = Outbox(path)
    seqs = [ob.append(ev(i)) for i in range(2)]
    ob.apply_ack(seqs, [{"index": 0, "seq": 99, "status": "stored"}])
    assert ob.depth() == 2


def test_capacity_evicts_oldest_and_counts_it(path, caplog):
    ob = Outbox(path, capacity=10)
    for i in range(8):
        ob.append(ev(i))
    assert ob.stats()["capacity_warning"] is True and ob.stats()["evicted"] == 0, "warns at 80 % full"
    for i in range(8, 12):
        ob.append(ev(i))
    assert [s for s, _ in ob.pending(20)] == list(range(3, 13))
    st = ob.stats()
    assert (st["evicted"], st["evicted_through_seq"], st["capacity_warning"]) == (2, 2, True)
    assert "dropped" in caplog.text


def test_failed_append_leaves_no_partial_state(path, monkeypatch):
    ob = Outbox(path)
    ob.append(ev(0), source_next=1)
    with pytest.raises(TypeError):
        ob.append({"not_serialisable": object()}, source_next=2)
    s = ob.stats()
    assert (s["depth"], s["next_seq"], s["source_next"]) == (1, 2, 1)


# --- sources --------------------------------------------------------------------------------

def test_dataset_source_replays_v1_without_retransmitted_rows():
    src = DatasetSource(DEFAULT_DATASET, 36, base_ms=0)
    assert len(src) == 4320, "every dataset cart has 4,320 unique samples"
    assert src.skipped_duplicates > 0
    e = src.event(0)
    assert set(e) == {"schema_version", "ts", "cabin_temp_c", "door_open", "compressor_on", "soc_pct"}
    assert e["schema_version"] == 1
    ts = [src.event(i)["ts"] for i in range(len(src))]
    assert max(b - a for a, b in zip(ts, ts[1:])) == 2_230_000, "cart 36 clock jump preserved"


def test_synthetic_source_is_deterministic_and_resumable():
    a = list(SyntheticSource(1, 0, limit=50).samples())
    b = list(SyntheticSource(1, 0, limit=50).samples(30))
    assert a[30:] == b


def test_synthetic_faults():
    s = dict(SyntheticSource(1, 0, limit=200, step=(100, 5, 35.0), stuck_at=150, clock_jump=(120, 2230)).samples())
    assert s[100]["cabin_temp_c"] - s[99]["cabin_temp_c"] > 30
    assert s[105]["cabin_temp_c"] - s[104]["cabin_temp_c"] < -30
    assert s[120]["ts"] - s[119]["ts"] == 2_240_000
    assert len({s[i]["cabin_temp_c"] for i in range(150, 200)}) == 1


# --- uploader -------------------------------------------------------------------------------

class FakeServer:
    """Minimal stand-in for POST /v1/telemetry with per-event idempotency."""

    def __init__(self):
        self.stored, self.responses = {}, []

    def handler(self, request):
        if self.responses:
            code = self.responses.pop(0)
            if isinstance(code, Exception):
                raise code
            return httpx.Response(code, headers={"Retry-After": "7"} if code == 503 else {})
        body = json.loads(gzip.decompress(request.content))
        results = []
        for i, e in enumerate(body["events"]):
            key = (body["stream_id"], e["seq"])
            status = "duplicate" if key in self.stored else "stored"
            self.stored[key] = e
            results.append({"index": i, "seq": e["seq"], "status": status})
        return httpx.Response(200, json={"results": results})


def uploader(ob, server, **kw):
    client = httpx.Client(transport=httpx.MockTransport(server.handler))
    return Uploader(ob, "cart-x", "http://test", client=client, rng=random.Random(0), **kw)


def test_lost_ack_is_resent_and_deduplicated(path):
    ob, server = Outbox(path), FakeServer()
    for i in range(10):
        ob.append(ev(i))
    up = uploader(ob, server, drop_ack_prob=1.0)
    assert up.maybe_upload(0) == "ack_lost"
    assert ob.depth() == 10 and len(server.stored) == 10
    up.drop_ack_prob = 0
    assert up.maybe_upload(up.next_attempt_at) == "sent"
    assert ob.depth() == 0
    assert up.counters["duplicate"] == 10 and up.counters["stored"] == 0


def test_link_down_backs_off_with_growing_jittered_delay(path):
    ob, server = Outbox(path), FakeServer()
    ob.append(ev(0))
    up = uploader(ob, server, link=Link(up=False), base_backoff_s=2, max_backoff_s=300)
    delays, now = [], 0.0
    for _ in range(12):
        assert up.maybe_upload(now) == "link_down"
        delays.append(up.next_attempt_at - now)
        now = up.next_attempt_at
    caps = [min(300, 2 * 2 ** n) for n in range(1, 13)]
    assert all(0 <= d <= c for d, c in zip(delays, caps))
    assert max(delays) > 60, "backoff grows"
    assert server.stored == {}


def test_backlog_drains_in_paced_batches(path):
    ob, server = Outbox(path), FakeServer()
    for i in range(1200):
        ob.append(ev(i))
    up = uploader(ob, server, batch_size=500, drain_interval_s=5)
    now, sent_at = 0.0, []
    while ob.depth():
        if up.maybe_upload(now) == "sent":
            sent_at.append(now)
        now += 1
    assert len(sent_at) == 3
    assert [b - a for a, b in zip(sent_at, sent_at[1:])] == [5, 5]


def test_503_honours_retry_after_and_413_splits_batch(path):
    ob, server = Outbox(path), FakeServer()
    for i in range(8):
        ob.append(ev(i))
    server.responses = [503, 413]
    up = uploader(ob, server, batch_size=8)
    assert up.maybe_upload(0) == "http_503"
    assert up.next_attempt_at >= 7
    assert up.maybe_upload(up.next_attempt_at) == "split"
    assert up.batch_size == 4
    assert up.maybe_upload(up.next_attempt_at) == "sent"
    assert ob.depth() == 4


def test_timeout_keeps_events(path):
    ob, server = Outbox(path), FakeServer()
    ob.append(ev(0))
    server.responses = [httpx.ReadTimeout("timed out")]
    up = uploader(ob, server)
    assert up.maybe_upload(0).startswith("network:")
    assert ob.depth() == 1


def test_replay_of_last_acked_batch_is_all_duplicates(path):
    ob, server = Outbox(path), FakeServer()
    for i in range(4):
        ob.append(ev(i))
    up = uploader(ob, server)
    assert up.replay_last() == {}
    assert up.maybe_upload(0) == "sent" and up.last_outcome == "sent"
    assert up.replay_last() == {"duplicate": 4}
    assert ob.depth() == 0 and len(server.stored) == 4


def test_synthetic_v3_events_validate_and_v2_output_is_unchanged():
    v2 = [e for _, e in SyntheticSource(1, 0, limit=500).samples()]
    v3 = [e for _, e in SyntheticSource(1, 0, limit=500, schema_version=3).samples()]
    assert v2[:3] == [e for _, e in SyntheticSource(1, 0, limit=3).samples()]
    for a, b in zip(v2, v3):
        assert b["schema_version"] == 3 and "compressor_on" not in b and "cabin_temp_c" not in b
        assert 0 <= b["battery_v"] <= 25.5 and 0 <= b["soc_pct"] <= 127.5 and b["soc_pct"] * 2 == int(b["soc_pct"] * 2)
        assert b["compressor_state"] in (0, 1) and b["fan_state"] in (0, 1)
        assert (b["ts"], b["cabin_temp_1_c"], b["door_open"]) == (a["ts"], a["cabin_temp_c"], a["door_open"])
        assert b["compressor_state"] == int(a["compressor_on"])


def test_carts_shed_together_retry_at_spread_times_after_retry_after(tmp_path):
    first_retry = []
    for n in range(50):
        ob, server = Outbox(tmp_path / f"o{n}.db"), FakeServer()
        ob.append(ev(0))
        server.responses = [503]
        up = Uploader(ob, f"cart-{n}", "http://test", client=httpx.Client(transport=httpx.MockTransport(server.handler)),
                      rng=random.Random(n))
        assert up.maybe_upload(0) == "http_503"
        first_retry.append(up.next_attempt_at)
    assert min(first_retry) >= 7, "Retry-After (7 s) is a minimum"
    assert max(first_retry) <= 7 + 4, "first retry is bounded by Retry-After + 2 s x 2^1"
    assert sum(t == 7 for t in first_retry) == 0, "max(Retry-After, jitter) sent all 50 back at exactly 7 s"
    assert len({round(t, 2) for t in first_retry}) >= 40
    assert max(first_retry) - min(first_retry) > 2


def test_repeated_503s_keep_events_bound_the_delay_then_drain(path):
    ob, server = Outbox(path), FakeServer()
    for i in range(1200):
        ob.append(ev(i))
    server.responses = [503] * 15
    up = uploader(ob, server, batch_size=500, drain_interval_s=5, max_backoff_s=300)
    now = 0.0
    for _ in range(15):
        assert up.maybe_upload(now) == "http_503"
        assert 7 <= up.next_attempt_at - now <= 7 + 300
        assert ob.depth() == 1200
        now = up.next_attempt_at
    while ob.depth():
        up.maybe_upload(now)
        now += 5
    assert len(server.stored) == 1200 and up.failures == 0
