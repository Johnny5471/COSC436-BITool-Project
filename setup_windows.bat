@echo off
REM One-command setup on Windows: from a fresh clone to a loaded, validated
REM warehouse with Metabase running.
REM
REM Usage: setup_windows.bat   (from a terminal, or double-click it)
REM
REM Order (J4):
REM   1. .env           copy .env.example to .env if there is none yet
REM   2. venv           Python environment + requirements
REM   3. compose up     Postgres + Metabase containers
REM   4. wait           until Postgres accepts connections (etl\wait_for_db.py)
REM   5. fetch data     Kaggle files into data\ (skipped if already there)
REM   6. backtest       data\backtest\*.csv for every ticker, no trade limit
REM   7. run_etl.py     the 8 logged steps: schema, staging, companies, backtest
REM                     staging + copy, load dw, validate, tune
REM
REM The backtest must exist before run_etl.py: step 5 of the ETL copies its CSVs
REM into staging, and step 6 (03_load_dw.sql) loads them into the warehouse.
REM Every step is checked: the script stops at the first one that fails.
REM Safe to re-run: the ETL drops and rebuilds schema dw every time.

setlocal
cd /d "%~dp0"

REM 1. Configuration
echo.
echo === 1/7 Configuration ===
if not exist .env (
    copy .env.example .env >nul
    if errorlevel 1 goto :fail
    echo Created .env from .env.example
) else (
    echo .env already exists, keeping it
)

REM 2. Python environment
echo.
echo === 2/7 Python environment ===
where python >nul 2>&1
if errorlevel 1 (
    echo Python is not installed or not on PATH.
    goto :fail
)
if not exist .venv\Scripts\activate.bat (
    python -m venv .venv
    if errorlevel 1 goto :fail
)
call .venv\Scripts\activate.bat
if errorlevel 1 goto :fail
python -m pip install -q -r requirements.txt
if errorlevel 1 goto :fail

REM 3. Containers
echo.
echo === 3/7 Starting the containers (Postgres + Metabase) ===
docker info >nul 2>&1
if errorlevel 1 (
    echo Docker is not running. Start Docker Desktop and run setup_windows.bat again.
    goto :fail
)
docker compose up -d
if errorlevel 1 goto :fail

REM 4. Wait for Postgres
echo.
echo === 4/7 Waiting for Postgres ===
python etl\wait_for_db.py --timeout 180
if errorlevel 1 goto :fail

REM 5. Data
echo.
echo === 5/7 Fetching the dataset ===
python etl\fetch_dataset.py
if errorlevel 1 goto :fail

REM 6. Backtest
echo.
echo === 6/7 Running the backtest (all tickers, no trade limit) ===
python etl\make_sample_backtest.py --all-tickers --max-trades 0
if errorlevel 1 goto :fail

REM 7. ETL
echo.
echo === 7/7 Running the ETL (8 logged steps) ===
python etl\run_etl.py
if errorlevel 1 goto :fail

echo.
echo Done. Warehouse loaded and validated.
echo   Run log:     SELECT * FROM etl.v_last_run;
echo   Validation:  SELECT * FROM etl.v_last_validation;
echo   Metabase:    http://localhost:3000
echo.
pause
exit /b 0

:fail
echo.
echo SETUP FAILED: the step above did not finish. Fix it and run setup_windows.bat again.
echo.
pause
exit /b 1
