# S = 7402
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from simulator import control
from simulator.tests.test_simulator import FakeServer


@pytest.fixture
def sim(tmp_path, monkeypatch):
    server = FakeServer()
    real = control.Uploader
    monkeypatch.setattr(control, "STATE", tmp_path)
    monkeypatch.setattr(control, "Uploader", lambda *a, **kw: real(
        *a, **kw | {"client": httpx.Client(transport=httpx.MockTransport(server.handler))}))
    with TestClient(control.app) as c:
        yield c, server
    for g in list(control.gateways.values()):
        g.stop()
    control.gateways.clear()


def wait_for(c, cond, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = c.get("/sim/gateways").json()
        if snap and cond(snap[0]):
            return snap[0]
        time.sleep(0.1)
    raise AssertionError(f"condition not met: {snap}")


def test_backfill_upload_link_outage_replay_and_restart(sim):
    c, server = sim
    assert c.post("/sim/gateways", json={"cart_id": "live-1", "backfill_min": 10}).status_code == 201
    assert c.post("/sim/gateways", json={"cart_id": "live-1"}).status_code == 409

    s = wait_for(c, lambda s: s.get("uploader", {}).get("stored", 0) >= 60 and s["outbox"]["depth"] == 0)
    assert len(server.stored) >= 60, "10 min of backfill at 10 s per sample, never in the future"
    assert max(e["ts"] for e in server.stored.values()) <= time.time() * 1000

    assert c.post("/sim/gateways/live-1/replay-last").json()["server_statuses"] == {"duplicate": s["uploader"]["stored"]}

    c.put("/sim/gateways/live-1/link", json={"up": False})
    stored = len(server.stored)
    assert c.post("/sim/gateways/live-1/upload-now").json()["outcome"] in ("link_down", "empty")
    assert len(server.stored) == stored

    boot = s["outbox"]["boot"]
    c.post("/sim/gateways/live-1/restart")
    s = wait_for(c, lambda s: s.get("running") and s["outbox"]["boot"] == boot + 1)
    assert s["link_up"] is False, "link state belongs to the simulated network, not the device"


def test_unknown_gateway_is_404(sim):
    c, _ = sim
    assert c.put("/sim/gateways/nope/link", json={"up": True}).status_code == 404
