#!/usr/bin/env bash
# S = 7402
# Reproduce the report's results from dataset/telemetry_7402.csv. Run from the repository root:
#   bash scripts/reproduce.sh               # ~5 min: everything except the load test
#   LOADTEST=1 bash scripts/reproduce.sh    # + the 2,000-carts load test (~14 min more)
# Needs Docker (Compose v2), Python 3.13 and curl. Uses host ports 5433 and 8000.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
step() { printf '\n== %s\n' "$*"; }

step "1. Seed parameters (S = 7402 -> B, D, offline buffer)"
python3 scripts/check_seed.py

step "2. Python environment"
[ -x "$PY" ] || python3.13 -m venv .venv
reqs=(-r backend/requirements-dev.txt -r simulator/requirements.txt -r analysis/requirements.txt -r costs/requirements.txt)
[ "${LOADTEST:-0}" = 1 ] && reqs+=(-r loadtest/requirements.txt)
$PY -m pip install -q "${reqs[@]}"

step "3. Dataset analysis (checks the CSV's SHA-256; writes analysis/output/)"
before=$(shasum -a 256 analysis/output/summary.json analysis/output/cart_summary.csv 2>/dev/null || true)
$PY analysis/analyse_dataset.py >/dev/null
after=$(shasum -a 256 analysis/output/summary.json analysis/output/cart_summary.csv)
[ -n "$before" ] && { [ "$before" = "$after" ] && echo "analysis output identical to the submitted one" || echo "analysis output DIFFERS from the submitted one"; }

step "4. Database and API (docker compose)"
[ -f .env ] || cp .env.example .env
docker compose up -d --build
for _ in $(seq 60); do curl -fs localhost:8000/ready >/dev/null && break; sleep 2; done
curl -fs localhost:8000/ready && echo

step "5. Tests: backend, simulator, end-to-end reliability"
(cd backend && ../.venv/bin/pytest -q -p no:cacheprovider)
$PY -m pytest -q -p no:cacheprovider simulator/tests
$PY -m pytest -q -p no:cacheprovider e2e

step "6. Replay the dataset through the API; delivery verdicts"
$PY -m simulator.load_dataset

step "7. Protocol wire size against B = 201"
(cd backend && ../.venv/bin/python -m tools.wire_size >/dev/null) && echo "docs/measurements/wire_size.json written"

step "8. Cost model (prices in costs/prices.json) and independent check calculation"
$PY -m costs.cost_model | grep "^| \*\*Per cart\*\*"   # 100 carts, then 2,000 carts
$PY scripts/check_calculation.py | tail -4

if [ "${LOADTEST:-0}" = 1 ]; then
  step "9. Load test: 2,000 carts, reconciled per event identity"
  $PY -m loadtest.run --scenario A --carts 2000 --ramp-s 120 --steady-s 600
fi
step "Done"
