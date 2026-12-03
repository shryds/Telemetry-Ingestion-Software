# S = 7402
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
