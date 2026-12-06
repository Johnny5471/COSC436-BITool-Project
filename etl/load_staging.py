"""
Load a daily-price CSV into staging.stg_market_ohlcv.

    python etl/load_staging.py data/sp500_stocks.csv
    python etl/load_staging.py data/all_stocks_5yr.csv

Both Kaggle files we use are handled by this same code:

  * data/sp500_stocks.csv    (andrewmvd/sp-500-stocks, CC0) - the source we are
    moving to. Header: Date, Symbol, Adj Close, Close, High, Low, Open, Volume.
    2010-01-04 to 2024-11-27.
  * data/all_stocks_5yr.csv  (camnugent/sandp500, CC0) - the old source, kept
    until the warehouse rebuild is finished. Header: date, open, high, low,
    close, volume, Name. 2013-02-08 to 2018-02-07.

Columns are found by name, never by position, and case and punctuation are
ignored: "Adj Close", "adj_close" and "ADJ-CLOSE" are all the same column. That
matters because the two files put their columns in a different order and call
the ticker column "Name" in one and "Symbol" in the other.

Every source row ends up in exactly one of three places:

  * loaded - it has a ticker, a date and a close price;
  * skipped as blank - every price field is empty. This is how the newer file
    lays out its calendar: one row per company per trading day, so a company
    that had not listed yet has an empty row (103,994 of the 1,887,256 rows).
    These are counted and reported, NOT rejected: they are not errors and
    putting them in the reject table would bury the real problems;
  * rejected - a real problem (no ticker, bad date, non-numeric value,
    duplicate ticker/date, ...). Each one goes to etl.etl_reject with a reason,
    and the run is recorded in etl.etl_run_log, so nothing is dropped silently.

Known source quirks that are deliberately NOT rejected (they are loaded as they
are and reported by the checks in etl/validate.py): a blank open, high or low on
a handful of rows, and the rare row where high < low.

If the source has no adjusted close (the old file), adj_close is filled from
close so that downstream scripts only ever read one column for returns. The
load message in etl.etl_run_log says which of the two happened.

Database settings come from the environment / .env (see etl/db.py).
run_etl.py calls run() from this file.
"""
import io
import json
import re
import sys
from pathlib import Path

import pandas as pd

from db import StepLog, connect, ensure_etl_schema, new_run_id

CREATE_TABLE = """
CREATE SCHEMA IF NOT EXISTS staging;
CREATE TABLE IF NOT EXISTS staging.stg_market_ohlcv (
    ticker       VARCHAR(32)   NOT NULL,
    trade_date   DATE          NOT NULL,
    open_price   NUMERIC(18,6),
    high_price   NUMERIC(18,6),
    low_price    NUMERIC(18,6),
    close_price  NUMERIC(18,6) NOT NULL,
    adj_close    NUMERIC(18,6),
    volume       BIGINT,
    PRIMARY KEY (ticker, trade_date)
);
-- Warehouses built before adj_close existed get the column added, so re-running
-- the load never needs a manual ALTER.
ALTER TABLE staging.stg_market_ohlcv ADD COLUMN IF NOT EXISTS adj_close NUMERIC(18,6);
"""

COLUMNS = ["ticker", "trade_date", "open_price", "high_price",
           "low_price", "close_price", "adj_close", "volume"]
NUMERIC = ["open_price", "high_price", "low_price", "close_price", "adj_close", "volume"]
# A row with none of these filled in is the file's blank calendar entry.
PRICE_FIELDS = ["open_price", "high_price", "low_price", "close_price", "adj_close", "volume"]
# Without these a row cannot become a fact row at all.
REQUIRED = ["ticker", "trade_date", "close_price"]

# Target column -> accepted source names, already normalised by _norm().
# The order matters: the first alias found in the file wins.
ALIASES = {
    "ticker":      ("symbol", "name", "ticker", "instrument"),
    "trade_date":  ("date", "tradedate", "tradingdate"),
    "open_price":  ("open", "openprice"),
    "high_price":  ("high", "highprice"),
    "low_price":   ("low", "lowprice"),
    "close_price": ("close", "closeprice", "closingprice"),
    "adj_close":   ("adjclose", "adjustedclose", "adjprice"),
    "volume":      ("volume", "vol", "tradedvolume"),
}


def _norm(name):
    """'Adj Close' / 'adj_close' / ' ADJ-CLOSE ' -> 'adjclose'."""
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _map_columns(columns):
    """Source column name -> target column, matching by alias and ignoring case."""
    lookup = {}
    for target, aliases in ALIASES.items():
        for alias in aliases:
            match = next((c for c in columns if _norm(c) == alias), None)
            if match is not None:
                lookup[match] = target
                break
    return lookup


BENCHMARK_TICKER = "^GSPC"
BENCHMARK_ALIASES = ("sp500", "gspc", "sandp500", "sp500index", "index", "close")


def _benchmark_frame(path):
    """sp500_index.csv as staging rows for ^GSPC (task N6).

    The file has just Date and S&P500: index points, not OHLCV bars. The value
    is stored as Close (and as AdjClose, since an index has no dividends or
    splits to adjust for); the other price fields stay NULL, because an index
    has no open, high, low or volume of its own.
    """
    raw = pd.read_csv(path, dtype=str, keep_default_na=False)
    lookup = {}
    for c in raw.columns:
        if _norm(c) in ("date", "tradedate"):
            lookup[c] = "trade_date"
        elif _norm(c) in BENCHMARK_ALIASES:
            lookup[c] = "close_price"
    if list(lookup.values()) != ["trade_date", "close_price"] and set(lookup.values()) != {"trade_date", "close_price"}:
        raise ValueError(f"{path}: expected a date column and an index-value column "
                         f"(S&P500 / close). Columns found: {', '.join(str(c) for c in raw.columns)}")
    df = raw.rename(columns=lookup)
    df = df[["trade_date", "close_price"]].copy()
    df["ticker"] = BENCHMARK_TICKER
    for c in ["open_price", "high_price", "low_price", "volume"]:
        df[c] = ""
    df["adj_close"] = df["close_price"]
    df.insert(0, "source_line", raw.index + 2)
    return df[COLUMNS]


def append_benchmark(conn, run_id, csv_path):
    """Insert ^GSPC into staging.stg_market_ohlcv and its row into
    staging.stg_company (AssetClass/Sector 'Index').

    Called after the price load, in the same transaction, so staging stays the
    single source of truth and check 1 (staging rows = FactMarketData rows)
    keeps working with the benchmark included.
    """
    if csv_path is None:
        return 0
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"benchmark file not found: {path}")
    frame = _benchmark_frame(path)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM staging.stg_market_ohlcv WHERE ticker = %s", (BENCHMARK_TICKER,))
        loaded = _copy(cur, frame, "staging.stg_market_ohlcv", COLUMNS)
    return loaded

def extract(path):
    raw = pd.read_csv(path, dtype=str, keep_default_na=False)
    lookup = _map_columns(raw.columns)
    renamed = raw.rename(columns=lookup)
    renamed = renamed.loc[:, ~renamed.columns.duplicated()]     # first match wins

    missing = [c for c in REQUIRED if c not in renamed.columns]
    if missing:
        found = ", ".join(str(c) for c in raw.columns)
        raise ValueError(
            f"{path} is missing required column(s): {missing}. "
            f"Columns found: {found}. A column is matched by name, "
            f"e.g. 'Adj Close' or 'adj_close' both mean adj_close; "
            f"see ALIASES in {Path(__file__).name}.")

    has_adj_close = "adj_close" in renamed.columns
    for c in COLUMNS:                       # optional columns absent -> empty text
        if c not in renamed.columns:
            renamed[c] = ""

    frame = renamed[COLUMNS].copy()
    frame.insert(0, "source_line", raw.index + 2)      # line 1 is the header
    # Carried through to transform() and then to the run log message.
    frame.attrs["has_adj_close"] = has_adj_close
    frame.attrs["ignored_columns"] = [str(c) for c in raw.columns if c not in lookup]
    return frame


# 2. Transform: convert types; split into rows to load, blank rows, and rejects.
def transform(raw):
    """Returns (clean rows, rejected rows, info dict)."""
    df = raw.copy()
    info = {"blank_skipped": 0,
            "adj_from_source": raw.attrs.get("has_adj_close", False),
            "adj_filled": 0,
            "ignored": raw.attrs.get("ignored_columns", [])}

    df["ticker"] = df["ticker"].str.strip()
    blank = {c: df[c].str.strip() == "" for c in COLUMNS}

    df["trade_date"] = pd.to_datetime(df["trade_date"], format="%Y-%m-%d", errors="coerce").dt.date
    for c in NUMERIC:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    # The file's blank calendar rows: a ticker and a valid date, but not one
    # single price. Counted, never rejected.
    padding = blank["ticker"].eq(False) & df["trade_date"].notna()
    for c in PRICE_FIELDS:
        padding &= blank[c]
    info["blank_skipped"] = int(padding.sum())

    # No adjusted close in the row (the whole old file, and a few rows in any
    # file): fall back to close, so returns can still be computed downstream.
    # Reported in the load message.
    fill_adj = blank["adj_close"] & df["close_price"].notna()
    df.loc[fill_adj, "adj_close"] = df.loc[fill_adj, "close_price"]
    info["adj_filled"] = int(fill_adj.sum())

    # The first problem found is the reason recorded for a row.
    reason = pd.Series("", index=df.index, dtype="object")
    rules = [(blank["ticker"], "missing ticker"),
             (blank["trade_date"], "missing trade_date"),
             (df["trade_date"].isna(), "invalid trade_date"),
             (blank["close_price"], "missing close_price")]
    rules += [(~blank[c] & df[c].isna(), f"non-numeric {c}") for c in NUMERIC]
    for mask, text in rules:
        reason = reason.mask(mask & ~padding & (reason == ""), text)

    ok = (reason == "") & ~padding
    dup = df[ok].duplicated(subset=["ticker", "trade_date"], keep="first")
    reason[dup[dup].index] = "duplicate ticker/trade_date"
    ok = (reason == "") & ~padding

    clean = df[ok].copy()
    clean["volume"] = clean["volume"].round().astype("Int64")
    rejects = raw.loc[~ok & ~padding].copy()
    rejects["reason"] = reason[~ok & ~padding]
    return clean, rejects, info


def _copy(cur, df, table, columns):
    buf = io.StringIO()
    df[columns].to_csv(buf, index=False, header=False)
    buf.seek(0)
    cur.copy_expert(f"COPY {table} ({', '.join(columns)}) FROM STDIN WITH (FORMAT csv)", buf)
    return cur.rowcount


# 3. Load: replace the staging rows and record the rejects. Runs in the caller's
#    transaction; the caller commits.
def load(conn, clean, rejects, run_id, source):
    with conn.cursor() as cur:
        cur.execute(CREATE_TABLE)
        cur.execute("TRUNCATE staging.stg_market_ohlcv")
        loaded = _copy(cur, clean, "staging.stg_market_ohlcv", COLUMNS)
        if len(rejects):
            rj = pd.DataFrame({
                "run_id": run_id,
                "source": source,
                "source_line": rejects["source_line"],
                "raw_row": [json.dumps(r) for r in rejects[COLUMNS].to_dict("records")],
                "reason": rejects["reason"]})
            _copy(cur, rj, "etl.etl_reject", list(rj.columns))
    return loaded


def load_message(source_name, info):
    """One line describing what the file turned into, for etl.etl_run_log."""
    parts = [f"{source_name} -> staging.stg_market_ohlcv"]
    if info["blank_skipped"]:
        parts.append(f"{info['blank_skipped']:,} blank rows skipped (company not listed yet)")
    if not info["adj_from_source"]:
        parts.append("adj_close copied from close (source has none)")
    elif info["adj_filled"]:
        parts.append(f"adj_close from source; {info['adj_filled']:,} rows copied from close")
    else:
        parts.append("adj_close from source")
    if info["ignored"]:
        parts.append("ignored columns: " + ", ".join(info["ignored"]))
    return "; ".join(parts)


def run(conn, csv_path, run_id, step_no=1, benchmark_csv=None):
    """Extract, transform and load one CSV, logged as one step. Returns the counts.

    benchmark_csv (optional) is sp500_index.csv: its rows are appended as ^GSPC
    in the same step, so the benchmark is part of the single staging source.
    """
    log = StepLog(conn, run_id, step_no, "load_staging")
    rows_read = loaded = rejected = None
    try:
        raw = extract(csv_path)
        rows_read = len(raw)
        clean, rejects, info = transform(raw)
        rejected = len(rejects)
        loaded = load(conn, clean, rejects, run_id, Path(csv_path).name)
        benchmark_loaded = 0
        if benchmark_csv is not None:
            benchmark_loaded = append_benchmark(conn, run_id, benchmark_csv)
            loaded += benchmark_loaded
            rows_read += benchmark_loaded
        conn.commit()
    except Exception as e:
        log.failed(str(e), rows_read, None, rejected)
        raise
    message = load_message(Path(csv_path).name, info)
    if benchmark_loaded:
        message += f"; benchmark {BENCHMARK_TICKER}: {benchmark_loaded:,} index rows (AssetClass Index)"
    log.success(rows_read, loaded, rejected, message)
    return rows_read, loaded, rejected


def main():
    import argparse
    p = argparse.ArgumentParser(description="Load a daily-price CSV into staging.stg_market_ohlcv.")
    p.add_argument("csv", type=Path, help="e.g. data/sp500_stocks.csv")
    p.add_argument("--benchmark", type=Path, default=None,
                   help="S&P 500 index CSV, e.g. data/sp500_index.csv, appended as ^GSPC")
    args = p.parse_args()
    conn = connect()
    try:
        ensure_etl_schema(conn)
        run_id = new_run_id(conn)
        rows_read, loaded, rejected = run(conn, args.csv, run_id, benchmark_csv=args.benchmark)
        with conn.cursor() as cur:
            cur.execute("SELECT message FROM etl.etl_run_log "
                        "WHERE run_id = %s ORDER BY log_id DESC LIMIT 1", (run_id,))
            message = cur.fetchone()[0]
    finally:
        conn.close()
    print(f"Read {rows_read:,} rows, loaded {loaded:,}, rejected {rejected:,}.")
    print(f"  {message}")
    if rejected:
        print(f"Skipped rows and reasons: SELECT * FROM etl.etl_reject WHERE run_id = {run_id};")


if __name__ == "__main__":
    main()
