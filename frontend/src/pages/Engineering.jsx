// S = 7402
import { useState } from "react";
import { api, sim, usePoll } from "../api";
import { Status, Tile, ago, fmtNum, fmtTime, link } from "../ui";

// Everything under /sim talks to the simulator control service (simulator/control.py), which is
// a demo harness and not part of the production API.
export default function Engineering() {
  const metrics = usePoll(() => api("/v1/ingest/metrics"), [], 3000);
  const gateways = usePoll(() => sim("/gateways"), [], 1000);
  const [message, setMessage] = useState(null);

  const act = (label, fn) => async () => {
    try {
      const r = await fn();
      setMessage({ ok: true, text: `${label}: ${r ? JSON.stringify(r) : "done"}` });
    } catch (e) {
      setMessage({ ok: false, text: `${label} failed: ${e.message}` });
    }
    gateways.reload();
  };

  return (
    <>
      <h1>Engineering</h1>
      <h2>Ingestion (this API process)</h2>
      <Status loading={metrics.loading && !metrics.data} error={metrics.error}>
        {metrics.data && <Metrics m={metrics.data} />}
      </Status>

      <h2>Simulated gateways</h2>
      <p className="muted">
        Live gateways run in the simulator control service (<code>simulator/control.py</code>, port 8100). Link and
        ack-loss toggles act on the simulated network; restart power-cycles the gateway on its existing outbox.
      </p>
      <StartForm onStart={(spec) => act(`start ${spec.cart_id}`, () => sim("/gateways", "POST", spec))()} />
      {message && <p className={`state ${message.ok ? "" : "error"}`} role="status">{message.text}</p>}
      <Status loading={gateways.loading && !gateways.data}
        error={gateways.error && new Error(`simulator control service unreachable (${gateways.error.message}). Start it with: .venv/bin/uvicorn simulator.control:app --port 8100`)}
        empty={gateways.data?.length === 0 && "No live gateways. Start one above."}>
        <div className="gateways">
          {gateways.data?.map((g) => <Gateway key={g.cart_id} g={g} act={act} />)}
        </div>
      </Status>
    </>
  );
}

function Metrics({ m }) {
  const ev = m.events_by_status;
  const perMin = m.stored_per_minute.at(-1)?.events ?? 0;
  return (
    <section className="tiles">
      <Tile label="Requests" value={m.requests.toLocaleString()}
        sub={Object.entries(m.responses_by_status).map(([k, v]) => `${k}: ${v}`).join(" · ") || "none yet"} />
      <Tile label="Events stored" value={(ev.stored ?? 0).toLocaleString()} />
      <Tile label="Duplicates acknowledged" value={(ev.duplicate ?? 0).toLocaleString()} sub="retries absorbed by idempotency" />
      <Tile label="Conflicts / invalid" value={`${ev.conflict ?? 0} / ${ev.invalid ?? 0}`} sub={`${m.conflicts_recorded} conflicts in audit table`} />
      <Tile label="Latency p50 / p95 / p99" value={`${fmtNum(m.latency_ms.p50, 1)} / ${fmtNum(m.latency_ms.p95, 1)} / ${fmtNum(m.latency_ms.p99, 1)} ms`}
        sub={`last ${m.latency_ms.window} requests`} />
      <Tile label="Stored this minute" value={perMin.toLocaleString()} sub={`since ${fmtTime(m.since)} (process start)`} />
    </section>
  );
}

function StartForm({ onStart }) {
  const [spec, setSpec] = useState({ cart_id: "live-001", backfill_min: 30, fault_step_after_min: "" });
  const submit = (e) => {
    e.preventDefault();
    onStart({ ...spec, backfill_min: Number(spec.backfill_min),
      fault_step_after_min: spec.fault_step_after_min === "" ? null : Number(spec.fault_step_after_min) });
  };
  return (
    <form className="filters" onSubmit={submit}>
      <label>Cart ID <input value={spec.cart_id} onChange={(e) => setSpec({ ...spec, cart_id: e.target.value })} /></label>
      <label>Backfill (min) <input type="number" min="0" value={spec.backfill_min} onChange={(e) => setSpec({ ...spec, backfill_min: e.target.value })} /></label>
      <label>Sensor step fault after (min) <input type="number" min="0" placeholder="none" value={spec.fault_step_after_min}
        onChange={(e) => setSpec({ ...spec, fault_step_after_min: e.target.value })} /></label>
      <button type="submit">Start gateway</button>
    </form>
  );
}

function Gateway({ g, act }) {
  const id = encodeURIComponent(g.cart_id);
  if (!g.outbox) return <div className="gateway"><strong>{g.cart_id}</strong> starting…</div>;
  const o = g.outbox, u = g.uploader;
  const total = o.next_seq - 1;
  const uploaded = total - o.depth;
  return (
    <div className="gateway">
      <div className="gateway-head">
        <a href={link(`/carts/${g.cart_id}`)}><strong>{g.cart_id}</strong></a>
        <span className={`badge ${g.running ? (g.link_up ? "good" : "critical") : "neutral"}`}>
          {g.running ? (g.link_up ? "● link up" : "○ link down") : "– stopped"}
        </span>
        <span className="muted">boot {o.boot} · stream {o.stream_id.slice(0, 8)}</span>
      </div>
      <div className="progress" role="progressbar" aria-valuemin={0} aria-valuemax={total} aria-valuenow={uploaded}
        aria-label="Samples acknowledged">
        <div style={{ width: `${total ? (100 * uploaded) / total : 0}%` }} />
      </div>
      <div className="muted">{uploaded.toLocaleString()} of {total.toLocaleString()} samples acknowledged</div>
      <dl className="times">
        <dt>Buffered (outbox depth)</dt><dd>{o.depth.toLocaleString()}</dd>
        <dt>Oldest pending</dt><dd>{o.oldest_pending_age_s == null ? "—" : ago(o.oldest_pending_age_s).replace(" ago", "")}</dd>
        <dt>Outbox on disk</dt><dd>{fmtNum(o.total_file_bytes / 1024, 0, " KiB")}</dd>
        <dt>Last upload</dt><dd>{g.last_outcome ?? "—"}{g.backoff_failures > 0 && ` · ${g.backoff_failures} failures, next try in ${g.next_attempt_in_s} s`}</dd>
        <dt>Requests ok / failed (this run)</dt><dd>{u.ok} / {u.failed}</dd>
        <dt>Stored / duplicate acks (this run)</dt><dd>{u.stored.toLocaleString()} / {u.duplicate.toLocaleString()}</dd>
        <dt>Acks dropped (simulated)</dt><dd>{u.acks_dropped}</dd>
        <dt>Dead-lettered / evicted</dt><dd>{o.dead_letter} / {o.evicted}</dd>
      </dl>
      <div className="actions">
        <button onClick={act(g.link_up ? "link down" : "link up", () => sim(`/gateways/${id}/link`, "PUT", { up: !g.link_up }))}>
          {g.link_up ? "Drop link" : "Restore link"}
        </button>
        <button onClick={act("ack loss", () => sim(`/gateways/${id}/ack-loss`, "PUT", { probability: g.drop_ack_prob > 0 ? 0 : 0.5 }))}>
          {g.drop_ack_prob > 0 ? "Stop losing acks" : "Lose 50 % of acks"}
        </button>
        <button onClick={act("upload now", () => sim(`/gateways/${id}/upload-now`, "POST"))}>Upload now</button>
        <button onClick={act("replay last batch", () => sim(`/gateways/${id}/replay-last`, "POST"))}>Replay last acked batch</button>
        <button onClick={act("restart", () => sim(`/gateways/${id}/restart`, "POST"))}>Restart gateway</button>
        <button onClick={act("stop", () => sim(`/gateways/${id}`, "DELETE"))}>Stop</button>
      </div>
    </div>
  );
}
