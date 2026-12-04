// S = 7402
import { useState } from "react";
import {
  Area, AreaChart, CartesianGrid, Line, LineChart, ReferenceArea, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";
import { api, qs, usePoll } from "../api";
import { Badge, Status, Tile, ago, fmtClock, fmtCompressor, fmtDoor, fmtNum, fmtTime } from "../ui";

const VERDICT_LABELS = {
  excursion: "confirmed excursion", readings_in_range: "available readings in range (not proof for gaps)",
  insufficient_data: "insufficient evidence", quality_suspect: "suspected sensor or data problem", no_data: "no data",
};

const RANGES = { "1h": 3600, "6h": 6 * 3600, "24h": 86400 };
const REFRESH_MS = 15000;
const SPEC = { min: 2, max: 8 };

// Window ends at the cart's latest reading (device time), not "now": an offline cart still shows
// its last hours instead of an empty chart.
function windowFor(detail, rangeS) {
  const end = detail?.connectivity.latest_event_at;
  if (!end) return null;
  const to = new Date(new Date(end).getTime() + 1000);
  const from = new Date(to.getTime() - rangeS * 1000);
  // ~300 points per chart: enough to see a 10 s step without shipping every raw sample.
  const bucket = Math.max(10, Math.round(rangeS / 300 / 10) * 10);
  return { from: from.toISOString(), to: to.toISOString(), bucket };
}

export default function Cart({ cartId, initialRange }) {
  const [range, setRange] = useState(RANGES[initialRange] ? initialRange : "6h");
  const enc = encodeURIComponent(cartId);
  const detail = usePoll(() => api(`/v1/carts/${enc}`), [cartId], REFRESH_MS);
  const win = windowFor(detail.data, RANGES[range]);
  const series = usePoll(
    () => (win ? api(`/v1/carts/${enc}/telemetry/series${qs({ from: win.from, to: win.to, bucket_s: win.bucket })}`) : Promise.resolve([])),
    [cartId, win?.from, win?.bucket], REFRESH_MS);
  const excursions = usePoll(
    () => (win ? api(`/v1/carts/${enc}/excursions${qs({ from: win.from, to: win.to })}`) : Promise.resolve([])),
    [cartId, win?.from, win?.bucket], REFRESH_MS);
  const latest = usePoll(() => api(`/v1/carts/${enc}/latest`), [cartId], REFRESH_MS);
  const deliveries = usePoll(() => api(`/v1/deliveries${qs({ cart_id: cartId, limit: 20 })}`), [cartId]);

  const d = detail.data;
  if (detail.error?.message.includes("not found")) return <p className="state">Cart {cartId} not found. <a href="#/">Back to fleet</a></p>;

  const points = (series.data ?? []).map((b) => ({
    t: new Date(b.bucket_start).getTime(), avg: b.temp_avg_c, min: b.temp_min_c, max: b.temp_max_c,
    soc: b.soc_min_pct, duty: b.compressor_duty == null ? null : Math.round(b.compressor_duty * 100), door: b.door_open_samples, flagged: b.flagged_samples,
  }));

  return (
    <>
      <p><a href="#/">← Fleet</a></p>
      <h1>{cartId}</h1>
      <Status loading={detail.loading && !d} error={detail.error}>
        {d && (
          <>
            <section className="tiles">
              <Tile label="Cabin" value={fmtNum(d.cabin_temp_c, 2, " °C")}
                sub={<>{<Badge value={d.temp_status} />}{d.cabin_temp_2_c != null && ` sensor 2: ${fmtNum(d.cabin_temp_2_c, 2, " °C")}`}</>} />
              <Tile label="Connectivity" value={<Badge value={d.connectivity.status} />}
                sub={`last contact ${ago(d.connectivity.seconds_since_contact)}`} />
              <Tile label="Battery" value={fmtNum(d.battery.soc_pct, 1, " %")}
                sub={d.battery.drain_pct_per_h != null
                  ? `${fmtNum(d.battery.drain_pct_per_h, 2)} %/h · ${fmtNum(d.battery.hours_to_empty, 0)} h left`
                  : "drain unknown"} />
              <Tile label="Sensor" value={d.sensor.stuck ? <Badge value="stuck" label="stuck" /> : <Badge value="ok" label="responding" />}
                sub={`${d.sensor.identical_recent_samples} identical latest readings`} />
              <Tile label="Door / compressor"
                value={`${fmtDoor(d.door_open)} / ${fmtCompressor(d)}`}
                sub={d.fan_state != null ? `fan state ${d.fan_state}${d.fault_bits ? ` · fault bits 0x${d.fault_bits.toString(16).padStart(4, "0")}` : ""}` : null} />
            </section>
            <dl className="times">
              <dt>Latest reading (device clock)</dt><dd>{fmtTime(d.connectivity.latest_event_at)}</dd>
              <dt>Last received (server clock)</dt><dd>{fmtTime(d.connectivity.last_received_at)}</dd>
              <dt>Data lag</dt><dd>{d.connectivity.data_lag_s == null ? "—" : ago(d.connectivity.data_lag_s).replace(" ago", "")}</dd>
              <dt>Stream / seq</dt><dd className="mono">{d.latest_stream_id?.slice(0, 8)} / {d.latest_seq ?? "—"}</dd>
            </dl>
            {d.current_excursion && (
              <p className={`alert ${d.current_excursion.classification}`} role="status">
                <Badge value={d.current_excursion.classification} />{" "}
                {d.current_excursion.classification === "suspect"
                  ? "Out-of-range reading entered by an impossible temperature step: likely sensor fault, not a cold-chain breach."
                  : "Cabin is out of the 2–8 °C range."}{" "}
                Since {fmtTime(d.current_excursion.start)}, {d.current_excursion.samples} samples.
              </p>
            )}
          </>
        )}
      </Status>

      <div className="filters">
        {Object.keys(RANGES).map((r) => (
          <a key={r} href={`#/carts/${enc}?range=${r}`} className={`button ${r === range ? "active" : ""}`}
            onClick={() => setRange(r)}>{r}</a>
        ))}
        <span className="muted">ending at the latest reading · device time</span>
      </div>

      <Status loading={series.loading && !series.data} error={series.error} empty={series.data && points.length === 0 && "No telemetry in this window."}>
        <Chart title="Cabin temperature (°C), bucket average" note={`Shaded: excursions (red credible, orange suspect sensor). Dashed: ${SPEC.min}–${SPEC.max} °C spec.`}>
          <LineChart data={points} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
            <CartesianGrid stroke="var(--grid)" vertical={false} />
            <XAxis dataKey="t" type="number" domain={["dataMin", "dataMax"]} scale="time" tickFormatter={fmtClock} stroke="var(--ink-2)" />
            <YAxis stroke="var(--ink-2)" width={44} domain={["auto", "auto"]} tickFormatter={(v) => v.toFixed(1)} />
            {(excursions.data ?? []).map((e) => (
              <ReferenceArea key={e.start} x1={new Date(e.start).getTime()} x2={new Date(e.end).getTime()}
                fill={e.classification === "credible" ? "var(--critical)" : "var(--serious)"} fillOpacity={0.15} ifOverflow="hidden" />
            ))}
            <ReferenceLine y={SPEC.min} stroke="var(--ink-2)" strokeDasharray="4 4" label={{ value: `${SPEC.min} °C`, position: "insideBottomRight", fill: "var(--ink-2)", fontSize: 11 }} />
            <ReferenceLine y={SPEC.max} stroke="var(--ink-2)" strokeDasharray="4 4" label={{ value: `${SPEC.max} °C`, position: "insideTopLeft", fill: "var(--ink-2)", fontSize: 11 }} />
            <Tooltip content={<Tip rows={(p) => [["avg", fmtNum(p.avg, 2, " °C")], ["min–max", `${fmtNum(p.min, 2)} – ${fmtNum(p.max, 2)} °C`], ["flagged samples", p.flagged]]} />} />
            <Line dataKey="avg" stroke="var(--series-1)" strokeWidth={2} dot={false} isAnimationActive={false} connectNulls={false} />
          </LineChart>
        </Chart>
        <div className="grid-2">
          <Chart title="Battery state of charge (%), bucket minimum" height={180}>
            <LineChart data={points} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
              <CartesianGrid stroke="var(--grid)" vertical={false} />
              <XAxis dataKey="t" type="number" domain={["dataMin", "dataMax"]} scale="time" tickFormatter={fmtClock} stroke="var(--ink-2)" />
              <YAxis stroke="var(--ink-2)" width={44} domain={["auto", "auto"]} tickFormatter={(v) => v.toFixed(1)} />
              <Tooltip content={<Tip rows={(p) => [["SOC", fmtNum(p.soc, 2, " %")]]} />} />
              <Line dataKey="soc" stroke="var(--series-1)" strokeWidth={2} dot={false} isAnimationActive={false} />
            </LineChart>
          </Chart>
          <Chart title="Compressor duty (% of samples on)" height={180}>
            <AreaChart data={points} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
              <CartesianGrid stroke="var(--grid)" vertical={false} />
              <XAxis dataKey="t" type="number" domain={["dataMin", "dataMax"]} scale="time" tickFormatter={fmtClock} stroke="var(--ink-2)" />
              <YAxis stroke="var(--ink-2)" width={40} domain={[0, 100]} />
              <Tooltip content={<Tip rows={(p) => [["compressor on", `${p.duty} %`], ["door-open samples", p.door]]} />} />
              <Area dataKey="duty" type="stepAfter" stroke="var(--series-1)" strokeWidth={2} fill="var(--series-1)" fillOpacity={0.2} isAnimationActive={false} />
            </AreaChart>
          </Chart>
          <Chart title="Door-open samples per bucket" height={180}>
            <AreaChart data={points} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
              <CartesianGrid stroke="var(--grid)" vertical={false} />
              <XAxis dataKey="t" type="number" domain={["dataMin", "dataMax"]} scale="time" tickFormatter={fmtClock} stroke="var(--ink-2)" />
              <YAxis stroke="var(--ink-2)" width={40} allowDecimals={false} />
              <Tooltip content={<Tip rows={(p) => [["door-open samples", p.door]]} />} />
              <Area dataKey="door" type="stepAfter" stroke="var(--series-1)" strokeWidth={2} fill="var(--series-1)" fillOpacity={0.2} isAnimationActive={false} />
            </AreaChart>
          </Chart>
        </div>
      </Status>

      <h2>Excursions in this window</h2>
      <Status loading={excursions.loading && !excursions.data} error={excursions.error}
        empty={excursions.data?.length === 0 && "None: every reading in this window is within 2–8 °C."}>
        <table>
          <thead><tr><th>Classification</th><th>Direction</th><th>Start (device)</th><th>End (device)</th><th className="num">Samples</th><th className="num">Range °C</th></tr></thead>
          <tbody>
            {excursions.data?.map((e) => (
              <tr key={e.start}>
                <td><Badge value={e.classification} /></td><td>{e.kind}</td>
                <td>{fmtTime(e.start)}</td><td>{fmtTime(e.end)}</td>
                <td className="num">{e.samples}</td><td className="num">{fmtNum(e.min_c, 2)} – {fmtNum(e.max_c, 2)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Status>

      <h2>Latest reading</h2>
      <Status loading={latest.loading && !latest.data} error={latest.error}>
        {latest.data && (
          <dl className="times">
            {Object.entries(latest.data).filter(([, v]) => v != null && !(Array.isArray(v) && !v.length)).map(([k, v]) => (
              <FragmentRow key={k} k={k} v={Array.isArray(v) ? v.join(", ") : String(v)} />
            ))}
          </dl>
        )}
      </Status>

      <h2>Deliveries</h2>
      <Status loading={deliveries.loading && !deliveries.data} error={deliveries.error}
        empty={deliveries.data?.total === 0 && "No deliveries recorded for this cart."}>
        <Deliveries items={deliveries.data?.items ?? []} />
      </Status>
    </>
  );
}

function FragmentRow({ k, v }) {
  return <><dt>{k}</dt><dd className="mono">{v}</dd></>;
}

function Deliveries({ items }) {
  const [open, setOpen] = useState(null);
  const rec = usePoll(() => (open ? api(`/v1/deliveries/${open}/temperature-record`) : Promise.resolve(null)), [open]);
  return (
    <table>
      <thead><tr><th>Reference</th><th>Start</th><th>End</th><th>Source</th><th>Record</th></tr></thead>
      <tbody>
        {items.map((d) => (
          <tr key={d.id}>
            <td>{d.reference}</td><td>{fmtTime(d.started_at)}</td><td>{d.ended_at ? fmtTime(d.ended_at) : "open"}</td>
            <td>{d.synthetic ? <span className="badge neutral">synthetic demo</span> : "dispatch"}</td>
            <td>
              {open === d.id ? (
                <Status loading={rec.loading} error={rec.error}>
                  {rec.data && (
                    <span><Badge value={rec.data.verdict} label={VERDICT_LABELS[rec.data.verdict]} /> {fmtNum(rec.data.coverage * 100, 0)} % coverage
                      {rec.data.reasons.length > 0 && <span className="muted"> · {rec.data.reasons.join("; ")}</span>}</span>
                  )}
                </Status>
              ) : <button onClick={() => setOpen(d.id)}>Check</button>}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Chart({ title, note, height = 260, children }) {
  return (
    <figure className="chart">
      <figcaption>{title}{note && <span className="muted"> — {note}</span>}</figcaption>
      <ResponsiveContainer width="100%" height={height}>{children}</ResponsiveContainer>
    </figure>
  );
}

function Tip({ active, payload, rows }) {
  if (!active || !payload?.length) return null;
  const p = payload[0].payload;
  return (
    <div className="tip">
      <div className="muted">{new Date(p.t).toLocaleString()}</div>
      {rows(p).map(([k, v]) => <div key={k}>{k}: <strong>{v}</strong></div>)}
    </div>
  );
}
