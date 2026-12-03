// S = 7402
import { useCallback, useEffect, useRef, useState } from "react";

async function request(path, options = {}) {
  const r = await fetch(path, {
    ...options,
    headers: options.body ? { "Content-Type": "application/json" } : undefined,
  });
  const body = r.status === 204 ? null : await r.json().catch(() => null);
  if (!r.ok) {
    const detail = body?.detail;
    throw new Error(typeof detail === "string" ? detail : `${r.status} ${r.statusText}`);
  }
  return body;
}

export const api = (path) => request(`/api${path}`);
export const sim = (path, method = "GET", body) =>
  request(`/sim${path}`, { method, body: body === undefined ? undefined : JSON.stringify(body) });

export function qs(params) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== "" && v != null) p.set(k, v);
  const s = p.toString();
  return s ? `?${s}` : "";
}

// Loads `fn()` and reloads every `refreshMs`. Keeps the last good data visible while refreshing,
// so a slow poll does not blank the page.
export function usePoll(fn, deps, refreshMs = 0) {
  const [state, setState] = useState({ data: null, error: null, loading: true });
  const fnRef = useRef(fn);
  fnRef.current = fn;
  const load = useCallback(() => {
    let live = true;
    fnRef.current()
      .then((data) => live && setState({ data, error: null, loading: false }))
      .catch((error) => live && setState((s) => ({ ...s, error, loading: false })));
    return () => (live = false);
  }, deps); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    setState((s) => ({ ...s, loading: true }));
    let cancel = load();
    if (!refreshMs) return cancel;
    const t = setInterval(() => (cancel = load()), refreshMs);
    return () => {
      clearInterval(t);
      cancel();
    };
  }, [load, refreshMs]);
  return { ...state, reload: load };
}
