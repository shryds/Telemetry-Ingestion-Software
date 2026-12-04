# S = 7402
"""End-to-end harness: a real uvicorn API process, real gateway processes, PostgreSQL via a proxy.

Uses its own database (cartdb_e2e), so neither development data nor the unit-test database is
touched. Run from the repo root with Docker's PostgreSQL up:  .venv/bin/pytest e2e
"""
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from e2e.proxy import CuttableProxy  # noqa: E402

PY = sys.executable


def _dev_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        for line in (ROOT / ".env").read_text().splitlines():
            if line.startswith("DATABASE_URL="):
                url = line.split("=", 1)[1].strip()
    return url


DEV = _dev_url()                                             # postgresql+psycopg://u:p@host:port/cartdb
HOST_PORT = DEV.split("@", 1)[1].split("/", 1)[0]
HOST, PG_PORT = HOST_PORT.split(":")
E2E_DB = DEV.rsplit("/", 1)[1] + "_e2e"


def pg_url(host_port: str = HOST_PORT, db: str = E2E_DB, driver: bool = False) -> str:
    base = DEV.split("@", 1)[0]
    if not driver:
        base = base.replace("postgresql+psycopg://", "postgresql://")
    return f"{base}@{host_port}/{db}"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Api:
    """The API as a separate OS process, so a test can SIGKILL and restart it."""

    def __init__(self, db_url: str):
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.env = os.environ | {"DATABASE_URL": db_url, "LOG_LEVEL": "WARNING"}
        self.proc: subprocess.Popen | None = None
        self.log = open(ROOT / "e2e" / ".api.log", "a")

    def start(self):
        self.proc = subprocess.Popen(
            [PY, "-m", "uvicorn", "app.main:app", "--port", str(self.port), "--log-level", "warning"],
            cwd=ROOT / "backend", env=self.env, stdout=self.log, stderr=self.log)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                if httpx.get(f"{self.url}/health", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.1)
        raise RuntimeError("API did not start; see e2e/.api.log")

    def kill(self):
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait()

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(10)


@pytest.fixture(scope="session")
def database():
    with psycopg.connect(pg_url(db="postgres"), autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (E2E_DB,)).fetchone():
            conn.execute(f'CREATE DATABASE "{E2E_DB}"')
    subprocess.run([PY, "-m", "alembic", "upgrade", "head"], cwd=ROOT / "backend", check=True,
                   env=os.environ | {"DATABASE_URL": pg_url(driver=True)}, capture_output=True)
    return pg_url()


@pytest.fixture(scope="session")
def proxy():
    p = CuttableProxy(HOST, int(PG_PORT))
    yield p
    p.close()


@pytest.fixture(scope="session")
def api(database, proxy):
    a = Api(pg_url(f"127.0.0.1:{proxy.port}", driver=True))
    a.start()
    yield a
    a.stop()


@pytest.fixture
def sql(database, api, proxy):
    """Clean tables, a running API with the database reachable, and a query helper (direct, not via proxy)."""
    proxy.restore()
    if api.proc.poll() is not None:
        api.start()
    with psycopg.connect(database, autocommit=True) as conn:
        conn.execute("TRUNCATE telemetry, event_registry, carts, ingest_conflicts, deliveries RESTART IDENTITY")
        conn.execute("DROP TRIGGER IF EXISTS e2e_commit_fault ON telemetry")
        conn.execute("DROP FUNCTION IF EXISTS e2e_fail()")
        conn.execute("DROP TABLE IF EXISTS e2e_fault")

        def q(query, *params):
            cur = conn.execute(query, params)
            return cur.fetchall() if cur.description else None

        yield q


def gateway_args(api_url: str, cart_id: str, db: Path, *extra) -> list[str]:
    return [PY, "-m", "simulator.gateway", "--cart-id", cart_id, "--db", str(db), "--url", api_url, *map(str, extra)]


def run_gateway(*args, timeout=120) -> dict:
    out = subprocess.run(gateway_args(*args), cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def start_gateway(*args) -> subprocess.Popen:
    return subprocess.Popen(gateway_args(*args), cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
