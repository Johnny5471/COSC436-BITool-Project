@echo off
REM Set up the whole project on Windows: containers, the `dw` schema, the staging
REM tables, the simulated backtest data, and finally the loaded warehouse.
REM
REM Usage: setup_windows.bat
REM
REM This script does not modify any existing ETL/SQL script. It just runs them in the
REM right order, with the right arguments.

setlocal enabledelayedexpansion

REM 1. Set up the Python environment (venv + dependencies)
echo.
echo === Setting up the Python environment ===
if not exist .venv (
    python -m venv .venv
)
call .venv\Scripts\activate
pip install -q -r requirements.txt

REM 2. Bring the containers up (postgres + metabase)
echo.
echo === Starting docker compose ===
docker compose up -d

REM 3. Fetch the raw datasets (not committed: CC0, ~230 MB). No Kaggle account needed.
echo.
echo === Fetching the datasets ===
python etl\fetch_dataset.py

REM 4. Create the `dw` schema (DimDate, DimInstrument, DimStrategy, Fact*)
echo.
echo === Creating the warehouse schema ===
docker compose exec warehouse psql -U dw_admin -d trading_dw -v ON_ERROR_STOP=1 -f /sql/01_schema.sql

REM 5. Load the real market data into staging, including the S&P 500 benchmark.
echo.
echo === Loading staging market data ===
python etl\load_staging.py data\sp500_stocks.csv --benchmark data\sp500_index.csv

REM 6. Load the company reference data (sector, industry, exchange, headquarters)
echo.
echo === Loading company reference data ===
python etl\load_companies.py data\sp500_companies.csv --benchmark

REM 7. Generate the simulated backtest data (full run: every ticker, no trade cap)
echo.
echo === Generating backtest data ===
python etl\make_sample_backtest.py --max-trades 0 --all-tickers

REM 8. Create the empty backtest staging tables
echo.
echo === Creating backtest staging tables ===
docker compose exec warehouse psql -U dw_admin -d trading_dw -v ON_ERROR_STOP=1 -f /sql/02_staging_backtest.sql

REM 9. Load the backtest CSVs into staging and then into `dw`
echo.
echo === Loading backtest data into the warehouse ===
docker compose exec warehouse psql -U dw_admin -d trading_dw -v ON_ERROR_STOP=1 -f /sql/03_load_dw.sql

REM 10. Validate everything
echo.
echo === Validating the load ===
python etl\run_etl.py

echo.
echo Done. The dashboard is at http://localhost:3000
