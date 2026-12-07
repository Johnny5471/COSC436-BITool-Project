#!/usr/bin/env bash
# One-command setup on macOS/Linux: from a fresh clone to a loaded, validated
# warehouse with Metabase running.
#
# Usage: ./setup.sh
#
# Order (J4):
#   1. .env           copy .env.example to .env if there is none yet
#   2. venv           Python environment + requirements
#   3. compose up     Postgres + Metabase containers
#   4. wait           until Postgres accepts connections (etl/wait_for_db.py)
#   5. fetch data     Kaggle files into data/ (skipped if already there)
#   6. backtest       data/backtest/*.csv for every ticker, no trade limit
#   7. run_etl.py     the 8 logged steps: schema, staging, companies, backtest
#                     staging + copy, load dw, validate, tune
#
# The backtest must exist before run_etl.py: step 5 of the ETL copies its CSVs
# into staging, and step 6 (03_load_dw.sql) loads them into the warehouse.
# Safe to re-run: the ETL drops and rebuilds schema dw every time.

set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

log() { printf '\n=== %s ===\n' "$*"; }
die() { printf '\nSETUP FAILED: %s\n' "$*" >&2; exit 1; }
trap 'die "the step above did not finish (line $LINENO). Fix it and run ./setup.sh again."' ERR

# 1. Configuration
log "1/7 Configuration"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example"
else
  echo ".env already exists, keeping it"
fi

# 2. Python environment
log "2/7 Python environment"
PY=python3
command -v "$PY" >/dev/null 2>&1 || PY=python
command -v "$PY" >/dev/null 2>&1 || die "Python 3 is not installed (tried python3 and python)."
if [ ! -d .venv ]; then
  "$PY" -m venv .venv
fi
if [ -f .venv/bin/activate ]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
else
  # shellcheck disable=SC1091
  source .venv/Scripts/activate          # Git Bash on Windows
fi
python -m pip install -q -r requirements.txt

# 3. Containers
log "3/7 Starting the containers (Postgres + Metabase)"
docker info >/dev/null 2>&1 || die "Docker is not running. Start Docker Desktop and run ./setup.sh again."
docker compose up -d

# 4. Wait for Postgres
log "4/7 Waiting for Postgres"
python etl/wait_for_db.py --timeout 180

# 5. Data
log "5/7 Fetching the dataset"
python etl/fetch_dataset.py

# 6. Backtest
log "6/7 Running the backtest (all tickers, no trade limit)"
python etl/make_sample_backtest.py --all-tickers --max-trades 0

# 7. ETL
log "7/7 Running the ETL (8 logged steps)"
python etl/run_etl.py

trap - ERR
echo ""
echo "Done. Warehouse loaded and validated."
echo "  Run log:     SELECT * FROM etl.v_last_run;"
echo "  Validation:  SELECT * FROM etl.v_last_validation;"
echo "  Metabase:    http://localhost:3000"
