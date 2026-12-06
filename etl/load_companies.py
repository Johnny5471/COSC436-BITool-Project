"""
Load company reference data into staging.stg_company (task N3).

    python etl/load_companies.py data/sp500_companies.csv

This is what fills DimInstrument.CompanyName, Sector, Industry, Exchange and
Headquarters, which are NOT NULL in schema v3. Without this file the pipeline
still runs (an empty staging.stg_company is created) but every instrument shows
"Unknown" for those columns, and check I3 reports it.

Accepted inputs:

  * data/sp500_companies.csv  (andrewmvd/sp-500-stocks, CC0) - 503 rows.
    Exchange,Symbol,Shortname,Longname,Sector,Industry,Currentprice,Marketcap,
    Ebitda,Revenuegrowth,City,State,Country,Fulltimeemployees,
    Longbusinesssummary,Weight
  * DataHub constituents.csv - Symbol,Name,Sector (only the columns it has).

As in etl/load_staging.py, columns are matched by name (case/punctuation
insensitive), never by position, so either file works. Columns we do not need
are reported in the run-log message instead of silently vanishing.

Every source row lands in exactly one place:

  * loaded  - has a symbol and at least one attribute we store;
  * skipped - blank padding (no symbol): counted, not rejected;
  * rejected - a real problem (duplicate symbol): written to etl.etl_reject
    with a reason. Nothing is dropped silently.

Two deliberate decisions:

  * Exchange is translated from the vendor code to a readable name
    (NYQ -> NYSE, NMS -> NASDAQ, NGM -> NASDAQ Global Market, BTS -> Cboe BZX).
    The dashboard shows this column to a person, so "NYQ" is not good enough.
    An unrecognised code is kept as-is rather than guessed.
  * Tickers are normalised to the dash form (BRK.B -> BRK-B). The current
    Kaggle file already uses dashes, so this is a no-op for it, but the DataHub
    and older files do not.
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
CREATE TABLE IF NOT EXISTS staging.stg_company (
    symbol        VARCHAR(32) PRIMARY KEY,
    company_name  VARCHAR(256),
    sector        VARCHAR(256),
    industry      VARCHAR(256),
    exchange      VARCHAR(128),
    headquarters  VARCHAR(256),
    asset_class   VARCHAR(64)
);
ALTER TABLE staging.stg_company ADD COLUMN IF NOT EXISTS company_name VARCHAR(256);
ALTER TABLE staging.stg_company ADD COLUMN IF NOT EXISTS sector VARCHAR(256);
ALTER TABLE staging.stg_company ADD COLUMN IF NOT EXISTS industry VARCHAR(256);
ALTER TABLE staging.stg_company ADD COLUMN IF NOT EXISTS exchange VARCHAR(128);
ALTER TABLE staging.stg_company ADD COLUMN IF NOT EXISTS headquarters VARCHAR(256);
ALTER TABLE staging.stg_company ADD COLUMN IF NOT EXISTS asset_class VARCHAR(64);
"""

COLUMNS = ["symbol", "company_name", "sector", "industry", "exchange", "headquarters", "asset_class"]
TEXT_FIELDS = ["company_name", "sector", "industry", "exchange", "headquarters", "asset_class"]

# Target column -> accepted source names, already normalised by _norm().
# First alias found in the file wins.
ALIASES = {
    "symbol":       ("symbol", "ticker", "name", "stock"),
    "company_name": ("longname", "companyname", "company", "security", "shortname", "name"),
    "sector":       ("sector", "gicssector"),
    "industry":     ("industry", "subindustry", "gicssubindustry"),
    "exchange":     ("exchange", "stockexchange"),
    "city":         ("city", "hqcity"),
    "state":        ("state", "hqstate", "region"),
    "country":      ("country", "hqcountry"),
    "headquarters": ("headquarters", "hqlocation"),
}

# Yahoo Finance exchange codes -> what a reader expects to see.
EXCHANGE_NAMES = {
    "NYQ": "NYSE",
    "NMS": "NASDAQ",
    "NGM": "NASDAQ Global Market",
    "NCM": "NASDAQ Capital Market",
    "BTS": "Cboe BZX",
    "NYSE": "NYSE",
    "NASDAQ": "NASDAQ",
}

DEFAULT_ASSET_CLASS = "Equity"


def _norm(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _map_columns(columns):
    lookup = {}
    for target, aliases in ALIASES.items():
        for alias in aliases:
            match = next((c for c in columns if _norm(c) == alias), None)
            if match is not None:
                lookup[match] = target
                break
    return lookup


def normalise_symbol(value):
    """BRK.B -> BRK-B, with surrounding space removed."""
    return str(value).strip().replace(".", "-")


def build_headquarters(city, state, country):
    """'Cupertino, CA, United States'. Blank state is normal (20 companies) and
    must not leave a double comma or a stray separator."""
    parts = [p.strip() for p in (city, state, country) if str(p).strip()]
    return ", ".join(parts)


def translate_exchange(code):
    code = str(code).strip()
    if not code:
        return ""
    return EXCHANGE_NAMES.get(code.upper(), code)


# 1. Extract: read everything as text, resolve columns, keep the file's line numbers.
def extract(path):
    raw = pd.read_csv(path, dtype=str, keep_default_na=False)
    lookup = _map_columns(raw.columns)
    if "symbol" not in lookup.values():
        raise ValueError(f"{path} has no ticker column (looked for Symbol/Ticker/Name). "
                         f"Columns found: {', '.join(str(c) for c in raw.columns)}")
    renamed = raw.rename(columns=lookup)
    renamed = renamed.loc[:, ~renamed.columns.duplicated()]
    for c in list(COLUMNS) + ["city", "state", "country"]:
        if c not in renamed.columns:
            renamed[c] = ""
    frame = renamed.copy()
    frame.insert(0, "source_line", raw.index + 2)
    frame.attrs["ignored_columns"] = [str(c) for c in raw.columns if c not in lookup]
    return frame


# 2. Transform: normalise symbols, translate exchange codes, build headquarters.
def transform(raw):
    df = raw.copy()
    info = {"blank_skipped": 0, "ignored": raw.attrs.get("ignored_columns", []),
            "exchange_codes": {}}

    df["symbol"] = df["symbol"].map(normalise_symbol)
    blank_symbol = df["symbol"] == ""
    info["blank_skipped"] = int(blank_symbol.sum())
    df = df[~blank_symbol].copy()

    df["exchange"] = df["exchange"].map(translate_exchange)
    info["exchange_codes"] = df["exchange"].value_counts().to_dict()

    # A source may already carry a headquarters column; otherwise compose it.
    composed = df.apply(lambda r: build_headquarters(r["city"], r["state"], r["country"]), axis=1)
    df["headquarters"] = df["headquarters"].str.strip().where(
        df["headquarters"].str.strip() != "", composed)

    for c in TEXT_FIELDS:
        df[c] = df[c].astype(str).str.strip().replace({"": None, "nan": None})
    df["asset_class"] = df["asset_class"].fillna(DEFAULT_ASSET_CLASS)

    reason = pd.Series("", index=df.index, dtype="object")
    dup = df.duplicated(subset=["symbol"], keep="first")
    reason[dup[dup].index] = "duplicate symbol"
    # A row with a symbol but nothing we can store is not useful to the warehouse.
    empty = df[TEXT_FIELDS].isna().all(axis=1)
    reason = reason.mask(empty & (reason == ""), "no company attributes")

    ok = reason == ""
    clean = df[ok][["source_line"] + COLUMNS].copy()
    rejects = raw.loc[df[~ok].index].copy()
    rejects["reason"] = reason[~ok]
    return clean, rejects, info


def _copy(cur, df, table, columns):
    buf = io.StringIO()
    df[columns].to_csv(buf, index=False, header=False)
    buf.seek(0)
    cur.copy_expert(f"COPY {table} ({', '.join(columns)}) FROM STDIN WITH (FORMAT csv)", buf)
    return cur.rowcount


# 3. Load: replace the staging table in the caller's transaction.
def load(conn, clean, rejects, run_id, source):
    with conn.cursor() as cur:
        cur.execute(CREATE_TABLE)
        cur.execute("TRUNCATE staging.stg_company")
        loaded = _copy(cur, clean, "staging.stg_company", COLUMNS)
        if len(rejects):
            rj = pd.DataFrame({
                "run_id": run_id,
                "source": source,
                "source_line": rejects["source_line"],
                "raw_row": [json.dumps({k: v for k, v in r.items() if k != "source_line"}, default=str)
                            for r in rejects.to_dict("records")],
                "reason": rejects["reason"]})
            _copy(cur, rj, "etl.etl_reject", list(rj.columns))
    return loaded


def load_message(source_name, info):
    parts = [f"{source_name} -> staging.stg_company"]
    if info["blank_skipped"]:
        parts.append(f"{info['blank_skipped']:,} blank rows skipped")
    if info["exchange_codes"]:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(info["exchange_codes"].items(), key=lambda x: -x[1]))
        parts.append(f"exchanges: {summary}")
    if info["ignored"]:
        parts.append("ignored columns: " + ", ".join(info["ignored"]))
    return "; ".join(parts)


def ensure_benchmark_company(conn):
    """Insert ^GSPC into staging.stg_company as an Index (task N6).

    Called by load_companies AFTER the company file has been loaded, because
    that load truncates the table. Doing it here (rather than in load_staging)
    is what makes the benchmark's AssetClass 'Index' survive a full pipeline
    run regardless of step order.
    """
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO staging.stg_company
                (symbol, company_name, sector, industry, exchange, headquarters, asset_class)
            VALUES ('^GSPC', 'S&P 500 Index', 'Index', 'Index', 'Index', 'Index', 'Index')
            ON CONFLICT (symbol) DO UPDATE SET company_name = EXCLUDED.company_name,
                sector = 'Index', industry = 'Index', asset_class = 'Index'""")


def empty_table(conn, run_id, step_no, message, benchmark=False):
    """No company file: keep the pipeline working with an empty table, so every
    instrument falls back to 'Unknown' and check I3 reports the gap."""
    log = StepLog(conn, run_id, step_no, "load_companies")
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_TABLE)
            cur.execute("TRUNCATE staging.stg_company")
        if benchmark:
            ensure_benchmark_company(conn)
        conn.commit()
    except Exception as e:
        log.failed(str(e))
        raise
    log.success(0, 0, 0, message)
    return 0, 0, 0


def run(conn, csv_path, run_id, step_no=1, benchmark=False):
    """Extract, transform and load the company CSV as one logged step.

    benchmark=True also writes the ^GSPC row as AssetClass/Sector 'Index' after
    the company file is in place."""
    if csv_path is None:
        return empty_table(conn, run_id, step_no,
                           "no company file: empty staging.stg_company, every ticker gets sector 'Unknown'",
                           benchmark=benchmark)
    path = Path(csv_path)
    if not path.exists():
        return empty_table(conn, run_id, step_no,
                           f"{path.name} not found: empty staging.stg_company, every ticker gets sector 'Unknown'")

    log = StepLog(conn, run_id, step_no, "load_companies")
    rows_read = loaded = rejected = None
    try:
        raw = extract(path)
        rows_read = len(raw)
        clean, rejects, info = transform(raw)
        rejected = len(rejects)
        loaded = load(conn, clean, rejects, run_id, path.name)
        if benchmark:
            ensure_benchmark_company(conn)
            loaded += 1
        conn.commit()
    except Exception as e:
        log.failed(str(e), rows_read, None, rejected)
        raise
    log.success(rows_read, loaded, rejected, load_message(path.name, info))
    return rows_read, loaded, rejected


def main():
    import argparse
    p = argparse.ArgumentParser(description="Load company reference data into staging.stg_company.")
    p.add_argument("csv", nargs="?", default="data/sp500_companies.csv")
    p.add_argument("--benchmark", action="store_true",
                   help="also insert ^GSPC as an Index company row (task N6)")
    args = p.parse_args()
    conn = connect()
    try:
        ensure_etl_schema(conn)
        run_id = new_run_id(conn)
        rows_read, loaded, rejected = run(conn, args.csv, run_id, benchmark=args.benchmark)
    finally:
        conn.close()
    print(f"Read {rows_read:,} rows, loaded {loaded:,}, rejected {rejected:,}.")


if __name__ == "__main__":
    main()
