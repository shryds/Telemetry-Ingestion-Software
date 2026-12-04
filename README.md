S = 7402

# Refrigerated Delivery Cart — Telemetry Ingestion and Fleet API

Ary's Garage software engineering assignment. Cart gateways buffer telemetry in a durable
local outbox and upload versioned batches to a FastAPI service backed by PostgreSQL; a fleet
API and React dashboard sit on top.

Status: **Stages 1–11 complete** (foundation, dataset analysis, telemetry protocol, idempotent
ingestion, durable device outbox and simulator, fleet API, dashboard, end-to-end reliability tests,
load testing, production architecture and cost model, submission package). The AWS production
design is documented, not deployed. What was verified, and how: [`docs/submission_checklist.md`](docs/submission_checklist.md).

## Reproduce the results from the dataset

One command, from the repository root (needs Docker with Compose v2, Python 3.13 and curl):

```bash
bash scripts/reproduce.sh               # ~5 min, everything except the load test
LOADTEST=1 bash scripts/reproduce.sh    # also the 2,000-cart load test (~14 min more)
```

It works from `dataset/telemetry_7402.csv` and reruns, in order:
1. the seed check (B = 201, D = 5);
2. the dataset analysis, which verifies the CSV's SHA-256 and reports whether its output matches the submitted one;
3. PostgreSQL and the API (`docker compose`);
4. the backend, simulator and end-to-end test suites;
5. the dataset replay through the API, with delivery verdicts;
6. the wire-size measurement against B;
7. the cost model and the independent check calculation;
8. with `LOADTEST=1`, the reconciled 2,000-cart load test.

Each step is also documented on its own below.

| Document | Contents |
|---|---|
| [`report/report.md`](report/report.md) | Final report (built to PDF, ≤ 12 pages + appendices) |
| [`docs/interface_note.md`](docs/interface_note.md) | One-page numbers for electronics and business |
| [`docs/check_calculation.md`](docs/check_calculation.md) | Independent hand calculation vs code and measurements |
| [`docs/cut_list.md`](docs/cut_list.md) | Prioritised cut list and the one-extra-week plan |
| [`docs/assumptions.md`](docs/assumptions.md) | Assumptions log with reasons |

## Personalised parameters

| Parameter | Formula | Value |
|---|---|---|
| S | given | 7402 |
| B (wire bytes/record) | 180 + (S mod 121) | 201 |
| D (offline hours) | 2 + (S mod 7) | 5 |
| Offline records | D × 3600 / 10 | 1,800 |
| Raw offline buffer | records × B | 361,800 bytes |

Verify: `python3 scripts/check_seed.py`

## Prerequisites

- Docker Desktop (Compose v2)
- Python 3.13 (3.14 is avoided until all pinned wheels support it)
- Node.js 20+

## Local startup

```bash
cp .env.example .env
docker compose up -d --build          # Postgres on host port 5433, API on 8000
curl localhost:8000/health            # liveness
curl localhost:8000/ready             # readiness (checks the database)
```

Postgres is exposed on **5433**, not 5432, to avoid clashing with a locally installed server.
The API container runs `alembic upgrade head` before starting.

Frontend (dev server proxies `/api/*` to the backend):

```bash
cd frontend && npm install && npm run dev   # http://localhost:5173
```

## Tests

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r backend/requirements-dev.txt
docker compose up -d db
cd backend && ../.venv/bin/pytest -q
cd .. && .venv/bin/pytest -q simulator/tests
```

End-to-end reliability suite (real API and gateway processes, SIGKILLs, database outage, commit
failure; ~60 s, database `cartdb_e2e`). Scenarios and guarantees: [`docs/reliability.md`](docs/reliability.md).

```bash
.venv/bin/pytest -q e2e
```

Tests use a separate database, `cartdb_test`, on the Compose Postgres instance. It is created and
migrated automatically and truncated between tests, so development data is never touched.

## Dataset analysis

```bash
.venv/bin/pip install -r analysis/requirements.txt
.venv/bin/python analysis/analyse_dataset.py    # ~30 s; writes analysis/output/
```

The script checks the raw file's SHA-256 before running. Output is deterministic, so rerunning
it gives byte-identical `summary.json` and `cart_summary.csv`. Findings are in
[`docs/dataset_findings.md`](docs/dataset_findings.md).

## Telemetry protocol

Specification, ack semantics and examples: [`docs/protocol.md`](docs/protocol.md).
Measure wire size against B = 201 bytes:

```bash
cd backend && ../.venv/bin/python -m tools.wire_size   # writes docs/measurements/wire_size.json
```

## Ingestion

```bash
curl -X POST localhost:8000/v1/telemetry -H 'Content-Type: application/json' -d '{
  "cart_id": "cart-demo", "stream_id": "6f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e",
  "events": [{"schema_version": 1, "seq": 1, "boot": 1, "ts": 1764936000000,
              "cabin_temp_c": 4.9, "door_open": false, "compressor_on": true, "soc_pct": 97.5}]}'
```

Send it twice: the second response says `duplicate`. Design and guarantees:
[`docs/database.md`](docs/database.md).

## Device simulator and offline recovery

```bash
.venv/bin/pip install -r simulator/requirements.txt
docker compose up -d
.venv/bin/python -m simulator.outage_demo        # accelerated 5 h outage, SIGKILL, recovery, reconciliation
.venv/bin/python -m simulator.gateway --cart-id cart-036 --db /tmp/cart-036.sqlite --dataset-cart 36 --until-drained
```

The demo writes `docs/measurements/outage_demo.json`. Design, buffer sizing and measured disk
use: [`docs/outbox.md`](docs/outbox.md).

## Fleet API

```bash
.venv/bin/python -m simulator.load_dataset      # replay all 40 dataset carts + 160 SYNTHETIC deliveries (~1 min, rerun-safe)
curl -s localhost:8000/v1/fleet/overview
open http://localhost:8000/docs                 # interactive OpenAPI
```

Endpoint guide, status rules and verdicts: [`docs/api.md`](docs/api.md). Spec:
[`docs/openapi.json`](docs/openapi.json) (regenerate: `cd backend && ../.venv/bin/python -m tools.export_openapi`).

## Dashboard

```bash
.venv/bin/uvicorn simulator.control:app --port 8100   # optional: live gateways for the Engineering view
cd frontend && npm install && npm run dev             # http://localhost:5173
```

Fleet, cart and engineering views; details and verified demo results in
[`docs/dashboard.md`](docs/dashboard.md).

## Load testing

```bash
.venv/bin/pip install -r loadtest/requirements.txt
.venv/bin/python -m loadtest.run --scenario A --carts 2000 --ramp-s 120 --steady-s 600   # 2,000 carts, ~14 min incl. 2 min drain
.venv/bin/python -m loadtest.report                                                      # table + plots
```

Every run is reconciled against PostgreSQL. Results, all configurations tried, bottlenecks and
limitations: [`docs/loadtest.md`](docs/loadtest.md); raw outputs in `loadtest/results/`.

## Production architecture and costs

Designed for AWS Mumbai (`ap-south-1`), with backups and archive copies in Hyderabad
(`ap-south-2`); **not deployed**.

| Fleet | Monthly AWS cost | Per cart per month |
|---|---:|---:|
| 100 carts | ₹15,278 | ₹152.78 |
| 2,000 carts | ₹1,08,990 | **₹54.50** (target ₹60; ₹64.30 with GST) |

Prices come from the official AWS Price List API, retrieved 2026-12-04, at USD/INR 92.97:

```bash
.venv/bin/pip install -r costs/requirements.txt
.venv/bin/python -m costs.fetch_prices && .venv/bin/python -m costs.cost_model
```

Design, DR and data residency: [`docs/architecture.md`](docs/architecture.md). Cost drivers,
sensitivity and exclusions: [`docs/costs.md`](docs/costs.md). Line items and every price with its
SKU: [`costs/results.md`](costs/results.md).

## Final report and submission package

```bash
.venv/bin/pip install -r report/requirements.txt
.venv/bin/python scripts/check_calculation.py       # hand calculation vs code and measurements
.venv/bin/python -m report.build                   # report/build/7402_report.pdf (needs Google Chrome)
.venv/bin/python scripts/package_submission.py     # submission/ (run after committing)
```

The report build fails if the main body exceeds 12 pages. Its AI-usage appendix (Appendix F)
reads the local `docs/ai_usage.md`, which is not committed: the log reaches the submission only
inside the PDF. The packaging script refuses a dirty working tree, refuses a report older than the
AI usage log, checks that the archive contains the dataset, OpenAPI spec, tests, results, cost
model and scripts, and that every submitted file name starts with `7402` and source files carry
`S = 7402`.

**Submission contents** (`submission/`):

| File | Contents |
|---|---|
| `7402_report.pdf` | Final report (interface note §11, cut list §12); appendices: load-test comparison, full check calculation, cost line items, assumptions log, test evidence, AI usage log |
| `7402_source.zip` | `git archive` of the final commit under `7402_source/`: all source, tests, docs, `docs/openapi.json`, load-test raw results, cost model and results, analysis outputs, scripts and `dataset/telemetry_7402.csv` |
| `7402_README.md` | This file |

**Reproducing from the archive:** unzip, `cd 7402_source`, then run `bash scripts/reproduce.sh`. The archive holds only committed files: the dataset CSV is included (the other
eight per-seed CSVs are not, and are not needed); `.env` is created from `.env.example`;
`.venv/`, `node_modules/` and `report/build/` are recreated by the commands above.
Everything rebuilds from the archive except the PDF: `report.build` stops with a message because
the AI usage log is not in the archive. The submitted `7402_report.pdf` is the built copy.

## Repository layout

```
backend/     FastAPI app, Alembic migrations, pytest suite
frontend/    React + Vite dashboard
simulator/   cart gateway simulator with SQLite outbox   (Stage 5)
loadtest/    Locust scenarios and raw results            (Stage 9)
costs/       AWS price fetch, archive-size measurement, cost model (Stage 10)
report/      final report source and PDF build             (Stage 11)
analysis/    dataset analysis scripts and outputs        (Stage 2)
docs/        assumptions log, design notes (AI usage log: local only, Appendix F of the PDF)
scripts/     reproduce.sh, seed check, check calculation, submission packaging
dataset/     supplied telemetry; only telemetry_7402.csv is tracked
```

## Dataset

`dataset/` contains nine per-seed CSV files. Only `telemetry_7402.csv` (matching S) is used and
committed. It is never modified. SHA-256:
`bf64246b701176d479d22447c41f85f18ac29a26f5af670f8e7500b99e351ce1`

## Submission naming (7402 prefix)

The assignment requires every submitted filename to begin with `7402`. Python module names
cannot start with a digit, and tools expect fixed names (`package.json`, `Dockerfile`,
`docker-compose.yml`, `alembic.ini`). Development therefore uses conventional names, and
`scripts/package_submission.py` produces `submission/`. In it, every file name starts with
`7402` (`7402_report.pdf`, `7402_README.md`, `7402_source.zip`, …), and the source tree keeps its
conventional names inside `7402_source.zip`, under a `7402_source/` folder.

**Exceptions to the prefix rule** (all inside `7402_source.zip`, needed to run the code):
- Python packages and modules (`backend/app/`, `simulator/`, `loadtest/`, `costs/`, `report/`,
  `scripts/`): a module name cannot start with a digit;
- `Dockerfile`, `docker-compose.yml`, `alembic.ini`, `alembic/versions/*`, `package.json`,
  `package-lock.json`, `vite.config.js`, `requirements*.txt`, `.env.example`, `.gitignore`:
  names the tools look up;
- `dataset/telemetry_7402.csv`, docs, tests and results keep their repository paths, which the
  code and the README links refer to.

`S = 7402` appears at the top of every source and document file whose format allows a comment.
The script checks this on every committed file. Exempt: JSON (including `package.json` and the
lockfile), CSV, images, empty files and the `requirements*.txt` files.
