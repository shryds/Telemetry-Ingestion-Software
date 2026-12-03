# S = 7402
from fastapi import FastAPI, HTTPException
from sqlalchemy import text

from .db import engine

app = FastAPI(title="Cart telemetry platform", version="0.1.0")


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
