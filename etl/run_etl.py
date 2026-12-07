"""
Run the whole warehouse load in 8 logged steps. Every step writes a row to
etl.etl_run_log (rows read / loaded / rejected, status, message):

  1. schema_dw          sql/01_schema.sql            drops and recreates schema dw
  2. load_staging       etl/load_staging.py          price CSV -> staging.stg_market_ohlcv
  3. load_companies     etl/load_companies.py        company CSV -> staging.stg_company
  4. staging_backtest   sql/02_staging_backtest.sql  recreates staging.stg_bt_*
  5. copy_backtest      strategies.csv, trades.csv, results.csv -> staging.stg_bt_*
  6. load_dw            sql/03_load_dw.sql           staging -> dw (dimensions, facts, views)
  7. validate           etl/validate.py              checks stored in etl.validation_result
  8. tune               sql/04_indexes_aggregates.sql indexes and the mv_monthly_pnl aggregate

Incremental mode (J6), `--incremental`: loads only the market data after the
watermark (MAX(DateKey) in dw.FactMarketData) into the existing warehouse. Steps
2-5, 7 and 8 are the same; two steps change:

  1. watermark          reads the watermark; fails if there is no full load yet
  6. load_incremental   sql/05_incremental.sql       new days, new tickers, the bars
                        after the watermark; trades reloaded in full; views refreshed

Validation adds checks 8 and 9 (rows after = rows before + new bars; no
duplicates). Every run, full or incremental, gets a row in etl.load_watermark
with its mode and the watermark and row count before and after.

Usage (from the repo root, with Docker running):
    python etl/run_etl.py
    python etl/run_etl.py --csv data/sp500_stocks.csv --companies data/sp500_companies.csv
    python etl/run_etl.py --backtest-dir data/backtest
    python etl/run_etl.py --incremental

Defaults: data/sp500_stocks.csv, data/sp500_companies.csv (skipped if the file is
not there: every ticker then gets sector 'Unknown'), and data/backtest/. Generate
the backtest CSVs first with `python etl/make_sample_backtest.py`.

The run stops at the first failed step, which is logged as FAILED with the error;
a validation check that does not pass also stops the run before tuning.
Exit code: 0 if all 8 steps succeeded, 1 otherwise.
Results:  SELECT * FROM etl.v_last_run;   SELECT * FROM etl.v_last_validation;
"""
import argparse
import csv
import io
import sys
from pathlib import Path

import load_staging
import validate
from db import ROOT, SQL_DIR, StepLog, connect, ensure_etl_schema, new_run_id, run_sql_file

TOTAL_STEPS = 8

BACKTEST_FILES = [  # (file, staging table, columns allowed by the contract)
    ("strategies.csv", "staging.stg_bt_strategies",
     ["strategy_name", "strategy_type", "description", "parameters", "trader_name", "trader_type",
      "initial_capital"]),
    ("trades.csv", "staging.stg_bt_trades",
     ["strategy_name", "symbol", "side", "entry_date", "exit_date",
      "quantity", "entry_price", "exit_price"]),
    ("results.csv", "staging.stg_bt_results",
     ["strategy_name", "start_date", "end_date", "num_trades", "win_rate",
      "total_pnl", "total_return", "max_drawdown", "sharpe"]),
]

# Used only until etl/load_companies.py (Dan, N3) is in the repo: an empty table
# with the schema v3 column names, so 03_load_dw.sql's LEFT JOIN still works and
# every ticker becomes 'Unknown'.
EMPTY_STG_COMPANY = """
CREATE SCHEMA IF NOT EXISTS staging;
CREATE TABLE IF NOT EXISTS staging.stg_company (
    symbol        VARCHAR(32) PRIMARY KEY,
    company_name  VARCHAR(256),
    sector        VARCHAR(256),
    industry      VARCHAR(256),
    exchange      VARCHAR(128),
    headquarters  VARCHAR(256),
    asset_class   VARCHAR(64)
);
TRUNCATE staging.stg_company;
"""


class StepFailed(Exception):
    pass


def announce(step_no, name):
    print(f"{step_no}/{TOTAL_STEPS} {name} ...")


def sql_step(conn, run_id, step_no, name, sql_file, before=None):
    """Run one .sql file as a logged step. Returns the rows of its last SELECT, if any.

    psql-only lines (\\set, \\timing, ...) are stripped first, see db.read_sql_file.
    """
    announce(step_no, name)
    log = StepLog(conn, run_id, step_no, name)
    try:
        with conn.cursor() as cur:
            if before:
                cur.execute(before)
            run_sql_file(cur, sql_file)
            rows = cur.fetchall() if cur.description else []
        conn.commit()
    except Exception as e:
        log.failed(f"{sql_file.name}: {e}".strip())
        raise StepFailed(f"{sql_file.name} failed: {e}".strip()) from e
    log.success(message=sql_file.name)
    return rows


def load_staging_step(conn, run_id, step_no, csv_path, benchmark_csv=None):
    announce(step_no, "load_staging")
    try:
        read, loaded, rejected = load_staging.run(conn, csv_path, run_id, step_no=step_no,
                                                 benchmark_csv=benchmark_csv)
    except Exception as e:                                   # the step logged itself as FAILED
        raise StepFailed(f"load_staging failed: {e}") from e
    print(f"    read {read:,}, loaded {loaded:,}, rejected {rejected:,}")


def load_companies_step(conn, run_id, step_no, csv_path, explicit, benchmark=False):
    """Step 3. Uses etl/load_companies.py when it exists; until then (or when no
    company file is given) leaves an empty staging.stg_company."""
    announce(step_no, "load_companies")
    try:
        import load_companies
    except ModuleNotFoundError:
        load_companies = None

    if load_companies is not None:
        try:
            read, loaded, rejected = load_companies.run(conn, csv_path, run_id, step_no=step_no,
                                                       benchmark=benchmark)
        except Exception as e:                               # the step logged itself as FAILED
            raise StepFailed(f"load_companies failed: {e}") from e
        print(f"    read {read:,}, loaded {loaded:,}, rejected {rejected:,}")
        return

    # Fallback: no loader yet. An explicitly requested file that cannot be loaded
    # is an error; otherwise carry on with an empty table.
    log = StepLog(conn, run_id, step_no, "load_companies")
    if explicit:
        msg = "etl/load_companies.py is not in the repo yet, so --companies cannot be loaded"
        log.failed(msg)
        raise StepFailed(f"load_companies failed: {msg}")
    try:
        with conn.cursor() as cur:
            cur.execute(EMPTY_STG_COMPANY)
        conn.commit()
    except Exception as e:
        log.failed(str(e).strip())
        raise StepFailed(f"load_companies failed: {e}".strip()) from e
    note = ("no company loader yet: empty staging.stg_company, every ticker gets sector 'Unknown'"
            if csv_path is None else
            f"no company loader yet: {csv_path.name} not loaded, every ticker gets sector 'Unknown'")
    log.success(0, 0, 0, note)
    print(f"    {note}")


def copy_backtest(conn, run_id, step_no, backtest_dir):
    """Step 5. COPY the three backtest CSVs into the staging tables created by 02."""
    announce(step_no, "copy_backtest")
    log = StepLog(conn, run_id, step_no, "copy_backtest")
    total_read = total_loaded = 0
    parts = []
    try:
        for file_name, table, allowed in BACKTEST_FILES:
            path = backtest_dir / file_name
            if not path.exists():
                raise FileNotFoundError(f"missing {path} (run etl/make_sample_backtest.py first)")
            text = path.read_text(encoding="utf-8-sig")          # tolerate an Excel BOM
            rows = list(csv.reader(io.StringIO(text)))
            header = [h.strip() for h in rows[0]] if rows else []
            unknown = [h for h in header if h not in allowed]
            if not header or unknown:
                raise ValueError(f"{file_name}: unexpected columns {unknown or '(empty file)'}; "
                                 f"the contract allows {allowed}")
            n_read = sum(1 for r in rows[1:] if any(v.strip() for v in r))
            with conn.cursor() as cur:
                cur.copy_expert(f"COPY {table} ({', '.join(header)}) "
                                "FROM STDIN WITH (FORMAT csv, HEADER true)", io.StringIO(text))
                n_loaded = cur.rowcount
            total_read += n_read
            total_loaded += n_loaded
            parts.append(f"{file_name}={n_loaded:,}")
        conn.commit()
    except Exception as e:
        log.failed(str(e).strip(), total_read, None, None)
        raise StepFailed(f"copy_backtest failed: {e}".strip()) from e
    log.success(total_read, total_loaded, total_read - total_loaded, ", ".join(parts))
    print("    " + ", ".join(parts))


def validate_step(conn, run_id, step_no, incremental=False):
    """Step 7. validate.run logs the step itself and prints every check."""
    announce(step_no, "validate")
    try:
        ok = validate.run(conn, run_id, step_no=step_no, incremental=incremental)
    except Exception as e:
        raise StepFailed(f"validate failed: {e}") from e
    if not ok:
        raise StepFailed("validation did not pass (see the checks above); tuning skipped")


def market_state(conn):
    """(watermark DateKey, FactMarketData rows), or (None, 0) if dw is empty or absent.

    The watermark is the last EQUITY bar. The ^GSPC benchmark is reloaded in
    full on every run, so its max date is always the file's last day; including
    it would make the watermark look current even when the stock file gained
    days (the cut-file demo: stocks stop 2024-11-20, ^GSPC reaches 2024-11-27).
    """
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('dw.factmarketdata') IS NOT NULL")
        if not cur.fetchone()[0]:
            conn.commit()
            return None, 0
        cur.execute("SELECT MAX(m.DateKey) FILTER (WHERE i.AssetClass <> 'Index'), COUNT(*) "
                    "FROM dw.FactMarketData m JOIN dw.DimInstrument i USING (InstrumentKey)")
        watermark, rows = cur.fetchone()
    conn.commit()
    return watermark, rows


def record_watermark_start(conn, run_id, mode, watermark, rows):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO etl.load_watermark (run_id, mode, watermark_before, rows_before) "
                    "VALUES (%s, %s, %s, %s)", (run_id, mode, watermark, rows))
    conn.commit()


def record_watermark_end(conn, run_id, new_rows):
    watermark, rows = market_state(conn)
    with conn.cursor() as cur:
        cur.execute("UPDATE etl.load_watermark SET watermark_after = %s, rows_after = %s, "
                    "new_rows = %s, recorded_at = now() WHERE run_id = %s",
                    (watermark, rows, new_rows, run_id))
    conn.commit()
    return watermark, rows


def watermark_step(conn, run_id, step_no, watermark, rows):
    """Step 1 of an incremental run: there must be a warehouse to add to."""
    announce(step_no, "watermark")
    log = StepLog(conn, run_id, step_no, "watermark")
    if watermark is None:
        msg = ("the warehouse is empty, so there is nothing to add to: "
               "run a full load first (python etl/run_etl.py)")
        log.failed(msg)
        raise StepFailed(msg)
    msg = f"watermark {watermark}: {rows:,} FactMarketData rows already loaded"
    log.success(message=msg)
    print(f"    {msg}")


def load_incremental_step(conn, run_id, step_no):
    """Step 6 of an incremental run: sql/05_incremental.sql, logged with the number
    of new market rows (read = staged bars after the watermark)."""
    announce(step_no, "load_incremental")
    sql_file = SQL_DIR / "05_incremental.sql"
    log = StepLog(conn, run_id, step_no, "load_incremental")
    try:
        with conn.cursor() as cur:
            cur.execute("SET search_path TO dw, public")
            run_sql_file(cur, sql_file)
            stats = dict(cur.fetchall())
        conn.commit()
    except Exception as e:
        log.failed(f"{sql_file.name}: {e}".strip())
        raise StepFailed(f"{sql_file.name} failed: {e}".strip()) from e
    read, new = stats["staged_bars_after_watermark"], stats["new_market_rows"]
    msg = (f"watermark {stats['watermark_before']} -> {stats['watermark_after']}: "
           f"{new:,} new market rows ({stats['new_trading_days']} trading days, "
           f"{stats['new_instruments']} new tickers); trades reloaded: {stats['FactTrades']:,}")
    log.success(read, new, read - new, msg)
    print(f"    {msg}")
    print(f"    FactMarketData {stats['rows_before']:,} -> {stats['rows_after']:,}; "
          f"mv_daily_positions {stats['mv_daily_positions']:,}")
    return new


def default_if_exists(path):
    return path if path.exists() else None


def main():
    p = argparse.ArgumentParser(description="Run the ETL into the trading warehouse (8 logged steps).")
    p.add_argument("--csv", type=Path, default=ROOT / "data" / "sp500_stocks.csv",
                   help="market data CSV (default: data/sp500_stocks.csv)")
    p.add_argument("--companies", type=Path, default=None,
                   help="company CSV for sector/industry, e.g. data/sp500_companies.csv "
                        "(default: that file if it exists; otherwise every ticker is 'Unknown')")
    p.add_argument("--benchmark", type=Path, default=None,
                   help="S&P 500 index CSV, e.g. data/sp500_index.csv, loaded as ^GSPC "
                        "(default: that file if it exists; otherwise no benchmark)")
    p.add_argument("--backtest-dir", type=Path, default=ROOT / "data" / "backtest",
                   help="folder with strategies.csv, trades.csv, results.csv (default: data/backtest)")
    p.add_argument("--incremental", action="store_true",
                   help="add only the market data after the watermark to the existing "
                        "warehouse (sql/05_incremental.sql) instead of rebuilding it")
    args = p.parse_args()
    mode = "incremental" if args.incremental else "full"
    companies = args.companies or default_if_exists(ROOT / "data" / "sp500_companies.csv")
    benchmark = args.benchmark or default_if_exists(ROOT / "data" / "sp500_index.csv")

    conn = connect()
    ensure_etl_schema(conn)
    run_id = new_run_id(conn)
    print(f"ETL run {run_id} ({mode} load)")
    watermark, rows_before = market_state(conn)
    record_watermark_start(conn, run_id, mode, watermark, rows_before)
    ok = False
    try:
        if args.incremental:
            watermark_step(conn, run_id, 1, watermark, rows_before)
        else:
            sql_step(conn, run_id, 1, "schema_dw", SQL_DIR / "01_schema.sql")
        load_staging_step(conn, run_id, 2, args.csv, benchmark_csv=benchmark)
        load_companies_step(conn, run_id, 3, companies, explicit=args.companies is not None,
                            benchmark=benchmark is not None)
        sql_step(conn, run_id, 4, "staging_backtest", SQL_DIR / "02_staging_backtest.sql")
        copy_backtest(conn, run_id, 5, args.backtest_dir)
        if args.incremental:
            new_rows = load_incremental_step(conn, run_id, 6)
        else:
            # 03 refers to dw tables without the "dw." prefix, so set the path first.
            counts = sql_step(conn, run_id, 6, "load_dw", SQL_DIR / "03_load_dw.sql",
                              before="SET search_path TO dw, public")
            for table, n in counts:
                print(f"    {table:<22} {n:>12,}")
            new_rows = dict(counts).get("FactMarketData")
        record_watermark_end(conn, run_id, new_rows)
        validate_step(conn, run_id, 7, incremental=args.incremental)
        sql_step(conn, run_id, 8, "tune", SQL_DIR / "04_indexes_aggregates.sql")
        ok = True
    except StepFailed as e:
        print(f"\nSTOPPED: {e}")
    finally:
        conn.close()

    print(f"\nRun {run_id} ({mode}) {'PASSED: all 8 steps succeeded' if ok else 'DID NOT PASS'}. "
          "Details: SELECT * FROM etl.v_last_run;  SELECT * FROM etl.v_last_validation;")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
