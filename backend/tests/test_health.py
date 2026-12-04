# S = 7402
import json
import logging
import sys
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health_is_independent_of_database():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_ready_reports_database_connectivity():
    r = client.get("/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ready"}


def test_request_id_is_echoed_or_generated():
    assert client.get("/health", headers={"X-Request-ID": "abc123"}).headers["X-Request-ID"] == "abc123"
    assert len(client.get("/health").headers["X-Request-ID"]) == 16


def test_ingest_logs_one_json_line_with_request_id(db, capsys):
    logging.getLogger("app").handlers[0].setStream(sys.stdout)  # the handler bound stdout before capture began
    stream = str(uuid4())
    ev = {"schema_version": 1, "seq": 1, "boot": 1, "ts": 1_764_900_000_000, "cabin_temp_c": 5.0,
          "door_open": False, "compressor_on": False, "soc_pct": 90.0}
    client.post("/v1/telemetry", json={"cart_id": "log-cart", "stream_id": stream, "events": [ev, ev]},
                headers={"X-Request-ID": "req-42"})
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.startswith("{")]
    entry = next(l for l in lines if l["msg"] == "ingest committed")
    assert entry["request_id"] == "req-42" and entry["cart_id"] == "log-cart"
    assert entry["counts"] == {"duplicate": 1, "stored": 1} and entry["events"] == 2


def test_committed_openapi_spec_matches_the_code():
    from tools.export_openapi import OUT
    assert json.loads(OUT.read_text()) == json.loads(json.dumps(app.openapi())), "run: python -m tools.export_openapi"
