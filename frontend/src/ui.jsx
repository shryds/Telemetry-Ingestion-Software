// S = 7402
export const fmtTime = (iso) => (iso ? new Date(iso).toLocaleString() : "—");
export const fmtClock = (ms) =>
  new Date(ms).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
export const fmtNum = (v, digits = 1, unit = "") => (v == null ? "—" : `${v.toFixed(digits)}${unit}`);
// v1/v2 report the compressor as on/off; v3 reports the raw 2-bit CAN state, whose meanings are unspecified.
export const fmtCompressor = (c) =>
  c.compressor_on != null ? (c.compressor_on ? "on" : "off") : c.compressor_state != null ? `state ${c.compressor_state}` : "—";
export const fmtDoor = (v) => (v == null ? "—" : v ? "open" : "closed");

export function ago(seconds) {
  if (seconds == null) return "—";
  if (seconds < 90) return `${Math.round(seconds)} s ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  return `${(seconds / 3600).toFixed(1)} h ago`;
}

// Status colour never carries meaning alone: every badge has an icon and a label.
const TONES = {
  online: ["good", "●"], in_range: ["good", "●"], readings_in_range: ["good", "●"], ok: ["good", "●"], credible: ["critical", "▲"],
  delayed: ["warning", "◐"], low: ["warning", "▼"], suspect: ["serious", "?"], quality_suspect: ["serious", "?"], insufficient_data: ["warning", "◐"],
  offline: ["critical", "○"], out_of_range: ["critical", "▲"], critical: ["critical", "▼"], excursion: ["critical", "▲"],
  stuck: ["serious", "="], unknown: ["neutral", "–"], no_data: ["neutral", "–"],
};

export function Badge({ value, label }) {
  const [tone, icon] = TONES[value] ?? ["neutral", "•"];
  return (
    <span className={`badge ${tone}`}>
      <span aria-hidden="true">{icon}</span> {label ?? String(value).replaceAll("_", " ")}
    </span>
  );
}

export function Status({ loading, error, empty, children }) {
  if (error) return <p className="state error" role="alert">Could not load: {error.message}</p>;
  if (loading) return <p className="state">Loading…</p>;
  if (empty) return <p className="state">{empty}</p>;
  return children;
}

export function Tile({ label, value, sub }) {
  return (
    <div className="tile">
      <div className="tile-label">{label}</div>
      <div className="tile-value">{value}</div>
      {sub && <div className="tile-sub">{sub}</div>}
    </div>
  );
}

export const link = (path) => `#${path}`;
