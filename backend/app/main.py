# S = 7402
from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import text

from . import deliveries, fleet, ingest, logs
from .config import settings
from .db import engine

logs.configure(settings.log_level)

app = FastAPI(
    title="Cart telemetry platform",
    version="0.1.0",
    description="S = 7402. Refrigerated delivery cart telemetry ingestion and fleet API. "
                "Guide: docs/api.md; protocol: docs/protocol.md.",
)
# A 500-event ack is ~21 KB of repetitive JSON; gzip cuts it ~8x (docs/measurements/wire_size.json).
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.middleware("http")(logs.request_id_middleware)
app.include_router(ingest.router)
app.include_router(fleet.router)
app.include_router(deliveries.router)


@app.get("/health")
def health():
    """Liveness: the process is up. Does not touch the database."""
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Readiness: the database accepts queries."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        raise HTTPException(status_code=503, detail="database unavailable")
    return {"status": "ready"}
