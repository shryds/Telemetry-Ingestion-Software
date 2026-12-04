# S = 7402
"""Device-to-cloud reliability: real gateway processes, a real API process and PostgreSQL.

Every scenario ends by reconciling against PostgreSQL directly, never by trusting HTTP answers.
"""
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from e2e.conftest import ROOT, Api, run_gateway, start_gateway


def reconcile(sql, cart_id):
    """rows, distinct seqs, min seq, max seq per stream, newest first."""
    return sql("""SELECT stream_id, count(*), count(DISTINCT seq), min(seq), max(seq), array_agg(DISTINCT boot ORDER BY boot)
                  FROM telemetry WHERE cart_id = %s GROUP BY stream_id""", cart_id)


def assert_complete(sql, cart_id, expected):
    (stream, rows, distinct, lo, hi, boots), = reconcile(sql, cart_id)
    assert (rows, distinct, lo, hi) == (expected, expected, 1, expected), "every seq exactly once, no gaps"
    return boots


def outbox_depth(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT count(*) FROM outbox").fetchone()[0]
    finally:
        con.close()


def v1(seq, temp=4.5, ts=None):
    ts = ts or int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp() * 1000) + seq * 10_000
    return {"schema_version": 1, "seq": seq, "boot": 1, "ts": ts, "cabin_temp_c": temp,
            "door_open": False, "compressor_on": seq % 2 == 0, "soc_pct": 90.0}


# --- schema compatibility --------------------------------------------------------------------

def test_v1_dataset_and_v2_synthetic_gateways_coexist(api, sql, tmp_path):
    run_gateway(api.url, "e2e-v1", tmp_path / "v1.sqlite", "--dataset-cart", 36, "--max-samples", 300, "--until-drained")
    run_gateway(api.url, "e2e-v2", tmp_path / "v2.sqlite", "--source", "synthetic", "--max-samples", 300, "--until-drained")
    assert_complete(sql, "e2e-v1", 300)
    assert_complete(sql, "e2e-v2", 300)
    rows = dict(((c, v), n) for c, v, n in sql(
        "SELECT cart_id, schema_version, count(*) FROM telemetry GROUP BY 1, 2"))
    assert rows == {("e2e-v1", 1): 300, ("e2e-v2", 2): 300}
    # The dataset has no probe, battery voltage or radio fields: they stay NULL, never invented.
    assert sql("SELECT count(*) FROM telemetry WHERE cart_id = 'e2e-v1' AND "
               "num_nonnulls(probe_temp_c, ambient_temp_c, battery_v, battery_a, lat, lon, rssi_dbm) > 0") == [(0,)]
    assert sql("SELECT count(*) FROM telemetry WHERE cart_id = 'e2e-v2' AND battery_v IS NULL") == [(0,)]


# --- device side ----------------------------------------------------------------------------

def test_outage_sigkill_restart_then_backlog_upload(api, sql, tmp_path):
    db = tmp_path / "cart.sqlite"
    # Offline and accelerated; killed mid-run with SIGKILL, so nothing gets a clean shutdown.
    proc = start_gateway(api.url, "e2e-outage", db, "--offline", "--speed", 500, "--max-samples", 5000)
    time.sleep(3)
    proc.kill()
    proc.wait()
    buffered = outbox_depth(db)
    assert buffered > 50 and sql("SELECT count(*) FROM telemetry") == [(0,)]

    r = run_gateway(api.url, "e2e-outage", db, "--max-samples", 100, "--until-drained")
    assert r["outbox"]["depth"] == 0 and r["outbox"]["boot"] == 2
    boots = assert_complete(sql, "e2e-outage", buffered + 100)
    assert boots == [1, 2], "samples from before and after the crash, one stream, contiguous seqs"


# --- server side ----------------------------------------------------------------------------

def test_api_sigkill_during_upload_loses_nothing(api, sql, tmp_path):
    proc = start_gateway(api.url, "e2e-apikill", tmp_path / "c.sqlite", "--speed", 1000, "--max-samples", 1500,
                         "--upload-interval-s", 30, "--until-drained")
    time.sleep(2)
    api.kill()                      # in-flight requests die with the process; their acks never arrive
    time.sleep(3)
    api.start()
    out, _ = proc.communicate(timeout=120)
    r = json.loads(out.strip().splitlines()[-1])
    assert r["uploader"]["failed"] > 0, "the gateway saw the outage"
    assert r["outbox"]["depth"] == 0
    assert_complete(sql, "e2e-apikill", 1500)


def test_database_outage_is_503_and_recovers(api, sql, proxy, tmp_path):
    proxy.cut()
    r = httpx.post(f"{api.url}/v1/telemetry", json={"cart_id": "e2e-db", "stream_id": str(uuid4()), "events": [v1(1)]})
    assert r.status_code == 503 and r.headers["Retry-After"] == "5"
    assert httpx.get(f"{api.url}/ready").status_code == 503
    assert httpx.get(f"{api.url}/health").status_code == 200, "liveness must not fail on a DB outage"

    db = tmp_path / "c.sqlite"
    r = run_gateway(api.url, "e2e-db", db, "--max-samples", 120)
    assert r["uploader"]["ok"] == 0 and r["outbox"]["depth"] == 120, "503 is not an ack: events kept"
    assert sql("SELECT count(*) FROM telemetry") == [(0,)]

    proxy.restore()
    assert httpx.get(f"{api.url}/ready").status_code == 200
    run_gateway(api.url, "e2e-db", db, "--max-samples", 30, "--until-drained")
    assert_complete(sql, "e2e-db", 150)


def test_no_ack_when_commit_fails_after_rows_were_written(api, sql, tmp_path):
    # A deferred constraint trigger raises at COMMIT, i.e. after every INSERT in the request has
    # succeeded. This is the hardest case: the rows existed inside the transaction, but were never durable.
    sql("CREATE TABLE e2e_fault (active boolean NOT NULL)")
    sql("INSERT INTO e2e_fault VALUES (true)")
    sql("""CREATE FUNCTION e2e_fail() RETURNS trigger LANGUAGE plpgsql AS $$
           BEGIN IF (SELECT bool_or(active) FROM e2e_fault) THEN RAISE EXCEPTION 'e2e injected commit failure'; END IF;
           RETURN NULL; END $$""")
    sql("""CREATE CONSTRAINT TRIGGER e2e_commit_fault AFTER INSERT ON telemetry
           DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION e2e_fail()""")
    log_start = (ROOT / "e2e" / ".api.log").stat().st_size
    try:
        r = httpx.post(f"{api.url}/v1/telemetry", json={"cart_id": "e2e-commit", "stream_id": str(uuid4()),
                                                       "events": [v1(1), v1(2)]})
        assert r.status_code == 503 and "results" not in r.json()
        assert sql("SELECT count(*) FROM telemetry") == [(0,)]

        db = tmp_path / "c.sqlite"
        r = run_gateway(api.url, "e2e-commit", db, "--max-samples", 50)
        assert r["uploader"]["ok"] == 0 and r["outbox"]["depth"] == 50
        assert sql("SELECT count(*) FROM telemetry") == [(0,)]
        api_log = (ROOT / "e2e" / ".api.log").read_text()[log_start:]
        assert "e2e injected commit failure" in api_log, "the failure happened at COMMIT"

        sql("UPDATE e2e_fault SET active = false")
        r = run_gateway(api.url, "e2e-commit", db, "--max-samples", 0, "--until-drained")
        assert r["outbox"]["depth"] == 0
        assert_complete(sql, "e2e-commit", 50)
    finally:
        sql("DROP TRIGGER IF EXISTS e2e_commit_fault ON telemetry")
        sql("DROP FUNCTION IF EXISTS e2e_fail()")


# --- duplicates, retries, ordering ----------------------------------------------------------

def test_lost_acks_are_resent_and_deduplicated(api, sql, tmp_path):
    r = run_gateway(api.url, "e2e-acks", tmp_path / "c.sqlite", "--max-samples", 1000, "--batch-size", 100,
                    "--drop-ack-prob", 0.5, "--until-drained")
    assert r["uploader"]["acks_dropped"] > 0 and r["uploader"]["duplicate"] > 0
    # Each event is finally acknowledged exactly once: "stored", or "duplicate" if an earlier ack was lost.
    assert r["uploader"]["stored"] + r["uploader"]["duplicate"] == 1000
    assert_complete(sql, "e2e-acks", 1000)


def test_concurrent_http_retries_store_each_event_once(api, sql):
    body = {"cart_id": "e2e-conc", "stream_id": str(uuid4()), "events": [v1(i) for i in range(1, 201)]}
    barrier, results = threading.Barrier(8), []

    shed = []

    def send():
        with httpx.Client(timeout=30) as c:
            barrier.wait()
            # Past the per-process admission limit a request is shed with 503; retry like a gateway.
            while (r := c.post(f"{api.url}/v1/telemetry", json=body)).status_code == 503:
                shed.append(r.headers["Retry-After"])
                time.sleep(0.2)
            results.append(r.json()["results"])

    threads = [threading.Thread(target=send) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stored = {}
    for res in results:
        for x in res:
            assert x["status"] in ("stored", "duplicate")
            stored[x["seq"]] = stored.get(x["seq"], 0) + (x["status"] == "stored")
    assert len(results) == 8 and set(stored.values()) == {1}
    assert shed, "8 simultaneous requests exceed the limit of 4 in flight, so some were shed"
    assert_complete(sql, "e2e-conc", 200)


def test_duplicates_across_two_api_processes_claim_each_identity_once(api, sql):
    second = Api(api.env["DATABASE_URL"])
    second.start()
    try:
        body = {"cart_id": "e2e-procs", "stream_id": str(uuid4()), "events": [v1(i) for i in range(1, 301)]}
        barrier, results = threading.Barrier(8), []

        def send(url):
            with httpx.Client(timeout=30) as c:
                barrier.wait()
                while (r := c.post(f"{url}/v1/telemetry", json=body)).status_code == 503:
                    time.sleep(0.2)
                results.append(r.json()["results"])

        threads = [threading.Thread(target=send, args=(u,)) for u in [api.url, second.url] * 4]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        second.stop()
    stored = [x["seq"] for res in results for x in res if x["status"] == "stored"]
    assert len(results) == 8 and sorted(stored) == list(range(1, 301))
    assert_complete(sql, "e2e-procs", 300)
    assert sql("SELECT count(*) FROM event_registry WHERE cart_id = 'e2e-procs'") == [(300,)]


def test_out_of_order_batches_keep_newest_state(api, sql):
    stream = str(uuid4())
    post = lambda evs: httpx.post(f"{api.url}/v1/telemetry", json={"cart_id": "e2e-ooo", "stream_id": stream, "events": evs})
    assert post([v1(i, temp=6.0) for i in range(101, 201)]).status_code == 200
    assert post([v1(i, temp=3.0) for i in range(1, 101)]).status_code == 200
    assert sql("SELECT latest_seq, cabin_temp_c FROM carts WHERE cart_id = 'e2e-ooo'") == [(200, 6.0)]
    assert_complete(sql, "e2e-ooo", 200)


# --- fleet state and delivery records -------------------------------------------------------

def test_fleet_state_matches_stored_telemetry_after_chaos(api, sql, tmp_path):
    procs = [start_gateway(api.url, f"e2e-fleet-{n}", tmp_path / f"{n}.sqlite", "--dataset-cart", n,
                           "--speed", 800, "--max-samples", 800, "--batch-size", 150, "--upload-interval-s", 30,
                           "--drop-ack-prob", 0.3, "--until-drained") for n in (12, 30, 36)]
    time.sleep(1.5)
    api.kill()
    time.sleep(2)
    api.start()
    for p in procs:
        assert p.wait(120) == 0
    for n in (12, 30, 36):
        assert_complete(sql, f"e2e-fleet-{n}", 800)

    # carts.latest_* must describe the newest stored reading (by seq in the stream), whatever
    # order batches committed in.
    mismatched = sql("""
        SELECT c.cart_id FROM carts c
        JOIN LATERAL (SELECT * FROM telemetry t WHERE t.cart_id = c.cart_id AND t.stream_id = c.latest_stream_id
                      ORDER BY seq DESC LIMIT 1) t ON true
        WHERE c.latest_seq <> t.seq OR c.latest_device_ts <> t.device_ts
           OR c.cabin_temp_c IS DISTINCT FROM t.cabin_temp_c OR c.soc_pct <> t.soc_pct""")
    assert mismatched == []
    for n in (12, 30, 36):
        latest = httpx.get(f"{api.url}/v1/carts/e2e-fleet-{n}/latest").json()
        assert latest["seq"] == 800
    overview = httpx.get(f"{api.url}/v1/fleet/overview").json()
    assert overview["total_carts"] == 3 and overview["connectivity"]["online"] == 3


def test_delivery_record_retrieval(api, sql, tmp_path):
    run_gateway(api.url, "e2e-dlv", tmp_path / "c.sqlite", "--dataset-cart", 5, "--max-samples", 720, "--until-drained")
    (t100,), = sql("SELECT device_ts FROM telemetry WHERE cart_id = 'e2e-dlv' AND seq = 100")
    start, end = t100, t100 + timedelta(hours=1)
    d = httpx.post(f"{api.url}/v1/deliveries", json={"cart_id": "e2e-dlv", "reference": "SYN-E2E-1", "synthetic": True,
                                                     "started_at": start.isoformat(), "ended_at": end.isoformat()})
    assert d.status_code == 201
    rec = httpx.get(f"{api.url}/v1/deliveries/{d.json()['id']}/temperature-record",
                    params={"include_readings": True}).json()
    (in_window,), = sql("SELECT count(*) FROM telemetry WHERE cart_id = 'e2e-dlv' AND device_ts >= %s AND device_ts < %s",
                        start, end)
    assert rec["samples"] == len(rec["readings"]) == in_window
    assert rec["coverage"] >= 0.99 and rec["delivery"]["synthetic"] is True
    listed = httpx.get(f"{api.url}/v1/deliveries", params={"cart_id": "e2e-dlv"}).json()
    assert [x["reference"] for x in listed["items"]] == ["SYN-E2E-1"]
