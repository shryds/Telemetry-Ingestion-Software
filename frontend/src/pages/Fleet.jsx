// S = 7402
import { useState } from "react";
import { api, qs, usePoll } from "../api";
import { Badge, Status, Tile, ago, fmtNum, link } from "../ui";

const PAGE = 20;
const REFRESH_MS = 10000;

export default function Fleet() {
  const overview = usePoll(() => api("/v1/fleet/overview"), [], REFRESH_MS);
  const recent = usePoll(() => api("/v1/carts?sort=last_received_at&order=desc&limit=6"), [], REFRESH_MS);
  const [f, setF] = useState({ q: "", status: "", temp_status: "", battery: "", sort: "cart_id", order: "asc" });
  const [offset, setOffset] = useState(0);
  const params = { ...f, limit: PAGE, offset };
  const carts = usePoll(() => api(`/v1/carts${qs(params)}`), [JSON.stringify(params)], REFRESH_MS);
  const set = (k) => (e) => {
    setOffset(0);
    setF({ ...f, [k]: e.target.value });
  };
  const sortBy = (col) => {
    setOffset(0);
    setF({ ...f, sort: col, order: f.sort === col && f.order === "asc" ? "desc" : "asc" });
  };
  const o = overview.data;

  return (
    <>
      <h1>Fleet</h1>
      <Status loading={overview.loading && !o} error={overview.error}>
        {o && (
          <section className="tiles">
            <Tile label="Carts" value={o.total_carts} />
            <Tile label="Online" value={o.connectivity.online}
              sub={`${o.connectivity.delayed} delayed · ${o.connectivity.offline} offline`} />
            <Tile label="Out of range — credible" value={o.temperature.out_of_range_credible}
              sub={`${o.temperature.out_of_range_suspect} suspect sensor`} />
            <Tile label="Stuck sensors" value={o.sensor_stuck} />
            <Tile label="Battery low / critical" value={`${o.battery.low} / ${o.battery.critical}`} />
            <Tile label="Events received" value={o.events_received_last_5_min.toLocaleString()}
              sub={`last 5 min · ${o.events_received_last_hour.toLocaleString()} last hour`} />
          </section>
        )}
      </Status>

      <h2>Recently received</h2>
      <Status loading={recent.loading && !recent.data} error={recent.error} empty={recent.data?.items.length === 0 && "No carts yet."}>
        <div className="recent">
          {recent.data?.items.map((c) => (
            <a key={c.cart_id} href={link(`/carts/${c.cart_id}`)} className="recent-card">
              <strong>{c.cart_id}</strong>
              <span>{fmtNum(c.cabin_temp_c, 1, " °C")}</span>
              <span className="muted">{ago(c.connectivity.seconds_since_contact)}</span>
            </a>
          ))}
        </div>
      </Status>

      <h2>All carts</h2>
      <div className="filters">
        <input placeholder="Search cart ID" value={f.q} onChange={set("q")} aria-label="Search cart ID" />
        <select value={f.status} onChange={set("status")} aria-label="Connectivity">
          <option value="">Any connectivity</option>
          <option value="online">Online</option><option value="delayed">Delayed</option><option value="offline">Offline</option>
        </select>
        <select value={f.temp_status} onChange={set("temp_status")} aria-label="Temperature">
          <option value="">Any temperature</option>
          <option value="in_range">In range</option><option value="out_of_range">Out of range</option><option value="unknown">Unknown</option>
        </select>
        <select value={f.battery} onChange={set("battery")} aria-label="Battery">
          <option value="">Any battery</option>
          <option value="ok">OK</option><option value="low">Low</option><option value="critical">Critical</option>
        </select>
      </div>
      <Status loading={carts.loading && !carts.data} error={carts.error}
        empty={carts.data?.total === 0 && "No carts match these filters."}>
        {carts.data && (
          <>
            <table>
              <thead>
                <tr>
                  <Th col="cart_id" f={f} onSort={sortBy}>Cart</Th>
                  <th>Connectivity</th>
                  <Th col="last_received_at" f={f} onSort={sortBy}>Last contact</Th>
                  <Th col="cabin_temp_c" f={f} onSort={sortBy} num>Cabin °C</Th>
                  <th>Temperature</th>
                  <Th col="soc_pct" f={f} onSort={sortBy} num>Battery %</Th>
                  <th>Door</th><th>Compressor</th><th>Flags</th>
                </tr>
              </thead>
              <tbody>
                {carts.data.items.map((c) => (
                  <tr key={c.cart_id}>
                    <td><a href={link(`/carts/${c.cart_id}`)}>{c.cart_id}</a></td>
                    <td><Badge value={c.connectivity.status} /></td>
                    <td>{ago(c.connectivity.seconds_since_contact)}</td>
                    <td className="num">{fmtNum(c.cabin_temp_c, 2)}</td>
                    <td><Badge value={c.temp_status} /></td>
                    <td className="num">{fmtNum(c.battery.soc_pct, 1)} {c.battery.level !== "ok" && <Badge value={c.battery.level} />}</td>
                    <td>{c.door_open == null ? "—" : c.door_open ? "open" : "closed"}</td>
                    <td>{c.compressor_on == null ? "—" : c.compressor_on ? "on" : "off"}</td>
                    <td className="muted">{c.latest_flags.join(", ")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <div className="pager">
              <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Previous</button>
              <span>{offset + 1}–{Math.min(offset + PAGE, carts.data.total)} of {carts.data.total}</span>
              <button disabled={offset + PAGE >= carts.data.total} onClick={() => setOffset(offset + PAGE)}>Next</button>
            </div>
          </>
        )}
      </Status>
    </>
  );
}

function Th({ col, f, onSort, num, children }) {
  const active = f.sort === col;
  return (
    <th className={num ? "num" : ""} aria-sort={active ? (f.order === "asc" ? "ascending" : "descending") : "none"}>
      <button className="sort" onClick={() => onSort(col)}>
        {children} {active ? (f.order === "asc" ? "↑" : "↓") : ""}
      </button>
    </th>
  );
}
