# S = 7402
"""Simulator control service for the engineering view (port 8100). Not part of the production API.

    .venv/bin/uvicorn simulator.control:app --port 8100

Runs live gateways in threads. Each gateway owns its SQLite outbox and is the only thread that
touches it; HTTP handlers flip flags or queue commands and read a snapshot the gateway refreshes
every tick. Samples are produced on wall-clock time: a gateway started with backfill begins in
the past and catches up as fast as it can, so no device timestamp is ever in the future.
"""
import os
import queue
from contextlib import asynccontextmanager
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .outbox import Outbox
from .sources import SyntheticSource
from .uplink import Link, Uploader

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.environ.get("SIM_STATE_DIR", ROOT / ".demo" / "live"))
TICK_S = 0.5


class GatewaySpec(BaseModel):
    cart_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    backfill_min: float = Field(30, ge=0, le=24 * 60, description="start this many minutes in the past")
    seed: int = 7402
    fault_step_after_min: float | None = Field(None, ge=0, description="inject a +35 °C sensor step for 5 min")
    api_url: str = "http://localhost:8000"


class Gateway:
    def __init__(self, spec: GatewaySpec):
        self.spec, self.link = spec, Link()
        self.drop_ack_prob = 0.0
        self.commands: queue.Queue[tuple[str, Future]] = queue.Queue()
        self.snapshot: dict = {"cart_id": spec.cart_id, "running": False}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"gw-{self.spec.cart_id}", daemon=True)
        self._thread.start()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def call(self, name: str, timeout: float = 15):
        fut: Future = Future()
        self.commands.put((name, fut))
        return fut.result(timeout)

    def _run(self):
        STATE.mkdir(parents=True, exist_ok=True)
        outbox = Outbox(STATE / f"{self.spec.cart_id}.sqlite")
        if outbox.get_meta("source_base_ms") is None:
            outbox.set_meta("source_base_ms", str(int((time.time() - self.spec.backfill_min * 60) * 1000)))
        base_ms = int(outbox.get_meta("source_base_ms"))
        faults = {}
        if self.spec.fault_step_after_min is not None:
            pos = int((self.spec.backfill_min + self.spec.fault_step_after_min) * 6)
            faults["step"] = (pos, 30, 35.0)
        samples = SyntheticSource(self.spec.seed, base_ms, **faults).samples(int(outbox.get_meta("source_next")))
        up = Uploader(outbox, self.spec.cart_id, self.spec.api_url, link=self.link, timeout_s=5)
        pending_sample = next(samples)
        try:
            while not self._stop.is_set():
                now_ms = int(time.time() * 1000)
                # Catch up on every sample whose time has come (backfill), then wait for the next.
                while pending_sample[1]["ts"] <= now_ms:
                    pos, event = pending_sample
                    outbox.append(event, source_next=pos + 1)
                    pending_sample = next(samples)
                up.drop_ack_prob = self.drop_ack_prob
                up.maybe_upload(time.monotonic(), device_now_ms=now_ms)
                self._commands(up)
                self.snapshot = {"cart_id": self.spec.cart_id, "running": True, "link_up": self.link.up,
                                 "drop_ack_prob": self.drop_ack_prob, "last_outcome": up.last_outcome,
                                 "next_attempt_in_s": round(max(0.0, up.next_attempt_at - time.monotonic()), 1),
                                 "backoff_failures": up.failures, "uploader": dict(up.counters),
                                 "outbox": outbox.stats(), "updated_at": time.time()}
                self._stop.wait(TICK_S)
        finally:
            outbox.close()
            self.snapshot = self.snapshot | {"running": False}

    def _commands(self, up: Uploader):
        while not self.commands.empty():
            name, fut = self.commands.get_nowait()
            try:
                if name == "replay":
                    fut.set_result(up.replay_last())
                elif name == "upload_now":
                    up.drop_ack_prob = self.drop_ack_prob
                    up.next_attempt_at = 0
                    fut.set_result(up.maybe_upload(time.monotonic(), int(time.time() * 1000)))
            except Exception as exc:  # reported to the caller, the gateway keeps running
                fut.set_exception(exc)


gateways: dict[str, Gateway] = {}
lock = threading.Lock()


@asynccontextmanager
async def lifespan(_app):
    yield
    for g in gateways.values():
        g.stop()


app = FastAPI(title="Cart simulator control (S = 7402)", version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"], allow_methods=["*"], allow_headers=["*"])


def _gw(cart_id: str) -> Gateway:
    gw = gateways.get(cart_id)
    if gw is None:
        raise HTTPException(404, f"no simulated gateway {cart_id}")
    return gw


class LinkState(BaseModel):
    up: bool


class AckLoss(BaseModel):
    probability: float = Field(ge=0, le=1)


@app.get("/sim/gateways")
def list_gateways():
    return [g.snapshot for g in gateways.values()]


@app.post("/sim/gateways", status_code=201)
def start_gateway(spec: GatewaySpec):
    with lock:
        if spec.cart_id in gateways and gateways[spec.cart_id].alive:
            raise HTTPException(409, f"{spec.cart_id} is already running")
        gw = gateways[spec.cart_id] = Gateway(spec)
        gw.start()
    return {"cart_id": spec.cart_id}


@app.put("/sim/gateways/{cart_id}/link")
def set_link(cart_id: str, body: LinkState):
    _gw(cart_id).link.up = body.up
    return {"link_up": body.up}


@app.put("/sim/gateways/{cart_id}/ack-loss")
def set_ack_loss(cart_id: str, body: AckLoss):
    _gw(cart_id).drop_ack_prob = body.probability
    return {"drop_ack_prob": body.probability}


@app.post("/sim/gateways/{cart_id}/upload-now")
def upload_now(cart_id: str):
    return {"outcome": _gw(cart_id).call("upload_now")}


@app.post("/sim/gateways/{cart_id}/replay-last")
def replay_last(cart_id: str):
    """Resend the last acknowledged batch byte for byte; the server should answer all duplicates."""
    counts = _gw(cart_id).call("replay")
    if not counts:
        raise HTTPException(409, "nothing acknowledged yet")
    return {"server_statuses": counts}


@app.post("/sim/gateways/{cart_id}/restart")
def restart(cart_id: str):
    """Stop the gateway and start it again on the same outbox, like a power cycle (boot + 1)."""
    gw = _gw(cart_id)
    gw.stop()
    gw.start()
    return {"cart_id": cart_id}


@app.delete("/sim/gateways/{cart_id}", status_code=204)
def stop_gateway(cart_id: str):
    _gw(cart_id).stop()
    gateways.pop(cart_id, None)
