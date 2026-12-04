S = 7402

# Submission checklist

Every row below was checked on 2026-12-04 by running it, not by assumption. Where a check was
partial or failed, the row says so.

## Mandatory deliverables

| # | Deliverable | Status | Where | How it was verified |
|---|---|---|---|---|
| 1 | Protocol with schema versioning | ✅ | `docs/protocol.md` | Unit tests for v1/v2 coexistence and `unsupported_version`; e2e mixed-version scenario |
| 2 | Offline buffer surviving D = 5 h | ✅ | `docs/outbox.md` | Outage demo in the clean start: 1,906 records survived SIGKILL; integrity `ok`; 0 missing, 0 stored twice |
| 3 | Idempotent ingestion | ✅ | `docs/database.md`, `docs/reliability.md` | 127 backend tests, 10 e2e scenarios; rows = distinct identities in all 18 load runs |
| 4 | Fleet API and specification | ✅ | `docs/api.md`, `docs/openapi.json` | Clean-start dataset replay; delivery verdicts 153 `in_range` / 7 `unverifiable` / 0 `excursion` |
| 5 | Load test at 2,000 carts, executed | ✅ | `docs/loadtest.md`, `loadtest/results/` | 15 Stage 9 runs, plus 3 clean-start runs |
| 6 | Cost per cart in INR at 100 and 2,000 carts | ✅ | `docs/costs.md`, `costs/results.md` | Recomputed in the clean start: identical. A live refetch of prices gave the same ₹123.50 / ₹23.27. |
| 7 | Data-residency design | ✅ (designed, not deployed) | `docs/architecture.md` | Review only; nothing deployed |
| 8 | Assumptions log with reasons | ✅ | `docs/assumptions.md` | A1–A50 |
| 9 | One-page interface note | ✅ | `docs/interface_note.md` | Prints on 1 page |
| 10 | Prioritised cut list and one-week plan | ✅ | `docs/cut_list.md` | Review |
| 11 | Independent check calculation | ✅ | `docs/check_calculation.md` | `scripts/check_calculation.py`: 16/19 within 20 %; the 3 outside are explained |
| 12 | AI usage log | ✅ | `submission/7402_ai_usage.md`, report Appendix F | Kept local by the user's decision; copied into the package |
| 13 | Reproducible source and README | ✅, with caveats below | `README.md` | Clean-start check below |
| 14 | Final report ≤ 12 pages excluding appendices | ✅ | `submission/7402_report.pdf` | `report/build.py` counts pages and fails over 12; see the build output below |

## Packaging rules

| Rule | Status | How it was verified |
|---|---|---|
| Every submitted filename begins with 7402 | ✅ | `scripts/package_submission.py` checks every file in `submission/`. Files *inside* `7402_source.zip` keep conventional names, because Python modules and tools require them; this conflict is documented in the README. |
| `S = 7402` at the top of every file whose format permits | ✅ | The same script checks every committed text file. Exempt: JSON, CSV, images, empty files and `requirements*.txt` (the user's decision). |
| Independent check calculation with S = 7402 at the top | ✅ | `docs/check_calculation.md` §1 |
| No secrets committed | ✅ | `git grep` for keys and passwords; `.env` is ignored; only `.env.example` (local development credentials) is committed |

## Clean-start reproducibility check

**Setup:**
- A fresh copy of the tree, as committed, in a new directory with a new Compose project and an
  empty database volume.
- The API image was rebuilt with `--no-cache`, and a new Python 3.13 virtualenv was created.
- Same machine as Stage 9: Apple M1, 8 GB, macOS 27.2.

| README step | Command | Result |
|---|---|---|
| Local startup | `cp .env.example .env && docker compose up -d --build` | ✅ Migrations applied; `/health` ok, `/ready` ready. A no-cache rebuild took 25 s. |
| Seed check | `python3 scripts/check_seed.py` | ✅ B = 201, D = 5, 1,800 records, 361,800 bytes |
| Dataset analysis | `.venv/bin/python analysis/analyse_dataset.py` | ✅ `summary.json` and `cart_summary.csv` **byte-identical** to the committed copies |
| Backend tests | `cd backend && ../.venv/bin/pytest -q` | ✅ 127 passed |
| Simulator tests | `.venv/bin/pytest -q simulator/tests` | ✅ 17 passed |
| End-to-end tests | `.venv/bin/pytest -q e2e` | ✅ 10 passed (67 s) |
| Offline recovery demo | `.venv/bin/python -m simulator.outage_demo` | ✅ 2,626 generated = 2,626 rows, 0 missing, 0 stored twice. Counts differ by one record from the committed run because the demo uses accelerated wall-clock time and random ack loss; the guarantees are identical. |
| Fleet API | `.venv/bin/python -m simulator.load_dataset` | ✅ 40 dataset carts + 160 synthetic deliveries; verdicts as documented |
| Frontend | `cd frontend && npm ci && npm run build` | ✅ Built; chunk-size warning only |
| Cost model | `.venv/bin/python -m costs.cost_model` | ✅ Identical, except one line quoting the regenerated outage demo. Refetching prices live changed no figure. |
| Check calculation | `.venv/bin/python scripts/check_calculation.py` | ✅ 16/19 within 20 % |
| Report | `.venv/bin/python -m report.build` | ✅ Main body 9 pages + appendices |
| **2,000-cart benchmark** | `.venv/bin/python -m loadtest.run --scenario A --carts 2000 --ramp-s 120 --steady-s 600` | ✅ **200.0 records/s**, p50/p95/p99 18/74/160 ms, 8 sheds / 19,992 requests, 125,793 acked = rows, 0 gaps |
| **4,000-cart benchmark** | `.venv/bin/python -m loadtest.run --scenario B --carts 4000 --ramp-s 180 --steady-s 600` | ⚠️ **Throughput and integrity reproduced** (399.1 records/s, 264,375 acked = rows, 0 gaps). **Latency did not reproduce:** p95 16 s against 39 ms in Stage 9, and 11,424 of 48,858 requests shed. Cause and the retry-synchronisation flaw are in `docs/loadtest.md`, *Clean-start rerun*. |

**Not verified:**
- **Another machine or OS.** All runs were on one Mac.
- **Cold caches:** the pip and npm download caches and the base Docker images (`python:3.13-slim`,
  `postgres:16`) came from local caches and were not re-downloaded.
- **Chrome:** the report build needs Google Chrome (set the `CHROME` environment variable if it is
  elsewhere).
- **AWS:** no deployment; the production design is reviewed only.
- **Hardware:** no real gateway, LTE link or power cut.
- **Manual review:** I have not claimed that the user reviewed any of this; the AI usage log
  records what was AI-generated.
