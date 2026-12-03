S = 7402

# Fleet dashboard

React + Vite + Recharts, in `frontend/`. Every number comes from the backend: no client-side
fabrication or placeholder data.

```bash
docker compose up -d                                         # API on :8000
.venv/bin/python -m simulator.load_dataset                   # optional: 40 dataset carts + synthetic deliveries
.venv/bin/uvicorn simulator.control:app --port 8100          # optional: live gateways for the Engineering view
cd frontend && npm install && npm run dev                    # http://localhost:5173
```

Vite proxies `/api/*` to the API (prefix stripped) and `/sim/*` to the simulator control service.

## Views

| View | Route | Shows |
|---|---|---|
| Fleet | `#/` | KPI tiles (`/v1/fleet/overview`), recently received carts, fleet table with search, connectivity / temperature / battery filters, sortable columns and pagination (`/v1/carts`). Refreshes every 10 s. |
| Cart | `#/carts/{id}?range=1h\|6h\|24h` | Status tiles, device vs server timestamps and data lag, current-excursion alert, temperature chart with 2/8 °C lines and shaded excursions, SOC, compressor duty and door-open charts, excursion table, latest raw reading, deliveries with on-demand temperature record. |
| Engineering | `#/engineering` | Ingestion metrics (`/v1/ingest/metrics`) and live simulated gateways: link toggle, ack loss, upload now, replay last acknowledged batch, restart, stop; outbox depth, oldest pending age, on-disk size, acknowledged progress, per-run counters. |

Screenshots taken from this build against the replayed dataset: [`screenshots/`](screenshots/).

## Decisions

- **Chart window ends at the cart's latest reading (device time), not now.** An offline cart
  still shows its last hours; a cart whose clock is wrong does not show an empty chart.
- **Charts use `/telemetry/series`** with ~300 buckets per window (60 s buckets for 6 h,
  290 s for 24 h): the browser never downloads 8,640 raw rows to draw a line. Raw rows are
  available through the API's history endpoint.
- **One measure per chart, one axis each.** Temperature, SOC, compressor duty and door
  openings have different units; overlaying them on two y-axes invites false correlations.
- **Status never relies on colour alone.** Badges carry an icon and a text label; the excursion
  shading is explained in the chart caption and repeated in the table below it.
- **Suspect vs credible is shown everywhere an excursion appears.** Cart 30's 3-hour 40 °C
  plateau is labelled "suspect" with the reason, so an operator does not quarantine goods
  because a sensor failed.
- **Live gateways run in a separate control service, not the API.** Fault injection (dropping
  links, losing acks, replaying requests) must not be reachable on a production endpoint.
- **Hash routing, no router library.** Three views; one less dependency.
- **Polling, not WebSockets.** 10–15 s refresh for the fleet and cart views, 1 s for the
  engineering view. At 2,000 carts and a handful of operators this is cheap; push is a
  later optimisation (Stage 10 discusses it).

## What the controls demonstrate (verified against the running API)

| Action | Observed |
|---|---|
| Drop link for 25 s | Outbox depth grew 0 → 3, uploads reported `link_down` with backoff |
| Restore link + upload now | Backlog sent, depth back to 0 |
| Lose 100 % of acks, upload, then restore | `ack_lost`; the resend was answered `duplicate` × 4; no extra rows |
| Replay last acknowledged batch | Server answered `duplicate` for every event |
| Restart gateway | `boot` incremented, `seq` continued; Postgres rows = distinct seqs (299/299 and 149/149) |
| Restart the control service itself | Gateways resumed from their SQLite outboxes with `boot + 1` |

## Limitations

- Ingestion metrics are per API process and reset on restart; durable per-minute counts come
  from PostgreSQL. Production metrics belong in CloudWatch/Prometheus (Stage 9/10).
- No authentication (Stage 10), no frontend unit tests: views were verified by rendering them in
  headless Chrome against the live API and checking the figures against API responses.
- The bundle is 588 kB minified (168 kB gzipped), mostly Recharts; code-splitting is not worth it for an
  internal dashboard.
