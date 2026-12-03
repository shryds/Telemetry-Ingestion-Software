S = 7402

# Assumptions log

| # | Stage | Assumption | Reason | Status |
|---|---|---|---|---|
| A1 | 0 | B = 201 bytes, not the 241 stated in the original working brief. | 180 + (7402 mod 121) = 180 + 21 = 201, computed by `scripts/check_seed.py`. The brief's 433,800-byte buffer only follows from B = 241. | Confirmed by user |
| A2 | 0 | The dataset is `dataset/telemetry_7402.csv`. | `dataset/` holds nine per-seed CSVs; the file named for S = 7402 is ours. The other eight are left untouched and untracked. | Confirmed by user |
| A3 | 0 | Only `telemetry_7402.csv` is committed to Git. | Keeps the repo reproducible without committing other candidates' data (~4.2 MB vs ~38 MB). | Confirmed by user |
| A4 | 1 | Python 3.13 rather than the system 3.14. | 3.14 is recent enough that some pinned binary wheels may be unavailable; 3.13 is installed via Homebrew. | Confirmed by user |
| A5 | 1 | Local Postgres 16 runs in Docker on host port 5433. | A host Postgres already listens on 5432; 16 is a current, supported major version and matches what RDS offers. | Open |
| A6 | 1 | Development uses conventional filenames; `7402_` prefixes are applied at packaging time. | Python modules and build tools cannot use digit-leading names. See README. | Open — pending assignment rules review |
| A7 | 1 | `/health` is liveness only; `/ready` checks the database. | Prevents an orchestrator restarting a healthy API process because the database is briefly unreachable. | Open |
