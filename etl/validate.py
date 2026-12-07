"""
Validation checks, schema v3 (docs/schema_contract.md, "For John").

Two kinds of check:

- GRADED: computes an ACTUAL number and compares it with an EXPECTED number
  (a constant, or another query). PASS when they match, FAIL when they don't,
  ERROR when the query itself fails. Any FAIL or ERROR fails the validate step.
- INFO: reports a count (and up to 10 examples) without grading it. Used for
  problems that are in the source data on purpose: they are loaded as-is and
  reported, never deleted, and their counts change with the dataset.

Every result is stored in etl.validation_result (status PASS / FAIL / ERROR /
INFO), so the history of every run is kept. Latest run: etl.v_last_validation.

Check 7 (reconciliation) compares the warehouse's dw.v_strategy_performance with
the backtest's own results.csv: trade count exact, money within 0.01, ratios
within 0.0001.

Checks 8 and 9 run only in an incremental run (run_etl.py --incremental, J6):
the market rows after the load = the rows before + the staged bars after the
watermark, and no (instrument, date) pair is in FactMarketData twice.

Run on its own (after a load):   python etl/validate.py
run_etl.py runs it as step 7.
"""
import sys

from db import StepLog, connect, ensure_etl_schema, new_run_id

STG = "staging.stg_market_ohlcv"
GRADED, INFO = "graded", "info"


def _examples(select_label, from_where, order_by):
    """'A, B, C ... (and 12 more)' for up to 10 rows matching from_where."""
    return f"""
        SELECT string_agg(label, ', ' ORDER BY ord)
               || CASE WHEN MAX(total) > 10 THEN ' ... (and ' || (MAX(total) - 10) || ' more)' ELSE '' END
        FROM (SELECT {select_label} AS label, ROW_NUMBER() OVER (ORDER BY {order_by}) AS ord,
                     COUNT(*) OVER () AS total
              {from_where}) x
        WHERE ord <= 10"""


_NULL_RETURN_COUNTS = """
    FROM (SELECT i.Symbol, COUNT(*) FILTER (WHERE f.DailyReturn IS NULL) AS nulls
          FROM dw.DimInstrument i
          JOIN dw.FactMarketData f ON f.InstrumentKey = i.InstrumentKey
          GROUP BY i.Symbol) n
    WHERE nulls <> 1"""

# Check 7, reconciliation: does the warehouse reproduce the backtest's own summary?
# dw.v_strategy_performance is computed by the warehouse from FactTrades;
# staging.stg_bt_results is the backtest's results.csv, loaded untouched. Every
# (strategy, metric) pair that disagrees beyond its tolerance is one mismatch, and
# a strategy missing from either side is one mismatch too.
TOL_MONEY = 0.01        # total_pnl, in dollars
TOL_RATIO = 0.0001      # win_rate, total_return, max_drawdown, sharpe (fractions)

_RECON_MISMATCHES = f"""
    WITH v AS (SELECT StrategyName AS s, NumTrades::numeric AS nt, WinRate::numeric AS wr,
                      TotalPnL::numeric AS pnl, TotalReturn::numeric AS tr,
                      MaxDrawdown::numeric AS dd, Sharpe::numeric AS sh
               FROM dw.v_strategy_performance),
         r AS (SELECT strategy_name AS s, num_trades::numeric AS nt, win_rate::numeric AS wr,
                      total_pnl::numeric AS pnl, total_return::numeric AS tr,
                      max_drawdown::numeric AS dd, sharpe::numeric AS sh
               FROM staging.stg_bt_results),
         pairs AS (
            SELECT v.s, m.metric, m.view_val, m.csv_val, m.tol
            FROM v JOIN r ON r.s = v.s
            CROSS JOIN LATERAL (VALUES
                ('num_trades',   v.nt,  r.nt,  0::numeric),
                ('total_pnl',    v.pnl, r.pnl, {TOL_MONEY}),
                ('win_rate',     v.wr,  r.wr,  {TOL_RATIO}),
                ('total_return', v.tr,  r.tr,  {TOL_RATIO}),
                ('max_drawdown', v.dd,  r.dd,  {TOL_RATIO}),
                ('sharpe',       v.sh,  r.sh,  {TOL_RATIO})) AS m(metric, view_val, csv_val, tol))
    SELECT s, metric, view_val, csv_val FROM pairs
    WHERE (view_val IS NULL) <> (csv_val IS NULL) OR ABS(view_val - csv_val) > tol
    UNION ALL
    SELECT COALESCE(v.s, r.s),
           CASE WHEN v.s IS NULL THEN 'missing from the view' ELSE 'missing from results.csv' END,
           NULL, NULL
    FROM v FULL JOIN r ON r.s = v.s
    WHERE v.s IS NULL OR r.s IS NULL"""

CHECKS = [
    # ---- graded -------------------------------------------------------------
    {"id": "1", "kind": GRADED, "name": "Staging market rows = FactMarketData rows",
     "expected": f"SELECT COUNT(*) FROM {STG}",
     "actual": "SELECT COUNT(*) FROM dw.FactMarketData"},

    {"id": "2", "kind": GRADED, "name": "Staged trades = FactTrades rows",
     "expected": "SELECT COUNT(*) FROM staging.stg_bt_trades",
     "actual": "SELECT COUNT(*) FROM dw.FactTrades"},

    {"id": "3", "kind": GRADED, "name": "Trades whose entry or exit price differs from that day's Close",
     "expected": 0,
     "actual": """
        SELECT COUNT(*) FROM dw.FactTrades t
        LEFT JOIN dw.FactMarketData me ON me.InstrumentKey = t.InstrumentKey AND me.DateKey = t.EntryDateKey
        LEFT JOIN dw.FactMarketData mx ON mx.InstrumentKey = t.InstrumentKey AND mx.DateKey = t.ExitDateKey
        WHERE me.Close IS DISTINCT FROM t.EntryPrice OR mx.Close IS DISTINCT FROM t.ExitPrice""",
     "context": "SELECT COUNT(*) || ' trades checked' FROM dw.FactTrades"},

    {"id": "4", "kind": GRADED, "name": "Trades entered or exited on a non-trading day",
     "expected": 0,
     "actual": """
        SELECT COUNT(*) FROM dw.FactTrades t
        JOIN dw.DimDate de ON de.DateKey = t.EntryDateKey
        JOIN dw.DimDate dx ON dx.DateKey = t.ExitDateKey
        WHERE NOT de.IsTradingDay OR NOT dx.IsTradingDay""",
     "context": "SELECT COUNT(*) || ' trades checked' FROM dw.FactTrades"},

    # DailyReturn = AdjClose / previous bar's AdjClose - 1, so only each
    # instrument's first bar has no previous bar. Any other count means the
    # LAG was partitioned or ordered wrongly, or a bar has no AdjClose.
    {"id": "5", "kind": GRADED, "name": "Instruments without exactly one NULL DailyReturn",
     "expected": 0,
     "actual": f"SELECT COUNT(*) {_NULL_RETURN_COUNTS}",
     "details": _examples("Symbol || ' (' || nulls || ' NULLs)'", _NULL_RETURN_COUNTS, "Symbol"),
     "context": "SELECT COUNT(*) || ' instruments checked' FROM dw.DimInstrument"},

    {"id": "6", "kind": GRADED, "name": "Duplicate (ticker, date) pairs in staging",
     "expected": 0,
     "actual": f"SELECT COUNT(*) FROM (SELECT 1 FROM {STG} "
               f"GROUP BY ticker, trade_date HAVING COUNT(*) > 1) d"},

    {"id": "7", "kind": GRADED,
     "name": "Reconciliation: v_strategy_performance vs results.csv (mismatches)",
     "expected": 0,
     "actual": f"SELECT COUNT(*) FROM ({_RECON_MISMATCHES}) mm",
     "details": _examples(
         "s || ' ' || metric || CASE WHEN metric LIKE 'missing%' THEN '' ELSE "
         "': view ' || COALESCE(ROUND(view_val, 6)::text, 'NULL') "
         "|| ' vs csv ' || COALESCE(ROUND(csv_val, 6)::text, 'NULL') END",
         f"FROM ({_RECON_MISMATCHES}) mm", "s, metric"),
     "context": "SELECT COUNT(*) || ' strategies x 6 metrics compared (trades exact, "
                f"money within {TOL_MONEY}, ratios within {TOL_RATIO})' "
                "FROM dw.v_strategy_performance v JOIN staging.stg_bt_results r "
                "ON r.strategy_name = v.StrategyName"},

    # ---- info: reported, not graded -----------------------------------------
    {"id": "I1", "kind": INFO, "name": "Source rows with high < low (loaded as-is)",
     "actual": f"SELECT COUNT(*) FROM {STG} WHERE high_price < low_price",
     "details": _examples("ticker || ' ' || trade_date",
                          f"FROM {STG} WHERE high_price < low_price", "ticker, trade_date")},

    {"id": "I2", "kind": INFO, "name": "Source rows with a null open, high or low (loaded as-is)",
     "actual": f"SELECT COUNT(*) FROM {STG} "
               f"WHERE open_price IS NULL OR high_price IS NULL OR low_price IS NULL",
     "details": f"SELECT 'open ' || COUNT(*) FILTER (WHERE open_price IS NULL) "
                f"|| ', high ' || COUNT(*) FILTER (WHERE high_price IS NULL) "
                f"|| ', low ' || COUNT(*) FILTER (WHERE low_price IS NULL) FROM {STG}"},

    {"id": "I3", "kind": INFO, "name": "Instruments with Sector = 'Unknown' (no company row)",
     "actual": "SELECT COUNT(*) FROM dw.DimInstrument WHERE Sector = 'Unknown'",
     "details": _examples("Symbol", "FROM dw.DimInstrument WHERE Sector = 'Unknown'", "Symbol")},
]


def incremental_checks(run_id):
    """Checks 8 and 9, for an incremental run. They read the run's row in
    etl.load_watermark (rows and watermark before the load), which run_etl.py
    writes when the run starts."""
    run_id = int(run_id)                 # only ever an integer in the SQL below
    wm = f"(SELECT * FROM etl.load_watermark WHERE run_id = {run_id})"
    # New bars after the watermark. Only EQUITY bars count as new: the ^GSPC
    # benchmark is reloaded in full every run, so its rows after the equity
    # watermark already exist in FactMarketData and ON CONFLICT skips them.
    # Counting them here would overstate how many rows the load should add.
    new_bars = (f"(SELECT COUNT(*) FROM {STG} s, {wm} w "
                "WHERE to_char(s.trade_date, 'YYYYMMDD')::int > w.watermark_before "
                "AND s.ticker <> '^GSPC')")
    return [
        {"id": "8", "kind": GRADED,
         "name": "Incremental: FactMarketData rows = rows before + new staged bars",
         "expected": f"SELECT w.rows_before + {new_bars} FROM {wm} w",
         "actual": "SELECT COUNT(*) FROM dw.FactMarketData",
         "context": f"SELECT 'watermark ' || w.watermark_before || ' -> ' "
                    f"|| (SELECT MAX(DateKey) FROM dw.FactMarketData) || ': ' "
                    f"|| to_char(w.rows_before, 'FM999,999,999') || ' rows before + ' "
                    f"|| to_char({new_bars}, 'FM999,999,999') || ' new' FROM {wm} w"},

        {"id": "9", "kind": GRADED,
         "name": "Incremental: duplicate (instrument, date) rows in FactMarketData",
         "expected": 0,
         "actual": "SELECT COUNT(*) FROM (SELECT 1 FROM dw.FactMarketData "
                   "GROUP BY InstrumentKey, DateKey HAVING COUNT(*) > 1) d"},
    ]


def _value(cur, sql_or_number):
    if sql_or_number is None or isinstance(sql_or_number, (int, float)):
        return sql_or_number
    cur.execute(sql_or_number)
    return cur.fetchone()[0]


def _run_one(cur, chk):
    """Returns (expected, actual, status, details) for one check."""
    actual = _value(cur, chk["actual"])
    if chk["kind"] == INFO:
        details = _value(cur, chk.get("details")) if actual else None
        return None, actual, "INFO", details
    expected = _value(cur, chk["expected"])
    status = "PASS" if actual == expected else "FAIL"
    details = None
    if chk.get("details") and actual:
        details = _value(cur, chk["details"])
    elif chk.get("context"):
        details = _value(cur, chk["context"])
    return expected, actual, status, details


def run_checks(conn, run_id, extra_checks=()):
    """Run every check, store the results, and return them as a list of dicts."""
    results = []
    with conn.cursor() as cur:
        for chk in [*CHECKS, *extra_checks]:
            cur.execute("SAVEPOINT chk")      # one failing query must not stop the others
            try:
                expected, actual, status, details = _run_one(cur, chk)
                cur.execute("RELEASE SAVEPOINT chk")
            except Exception as e:
                cur.execute("ROLLBACK TO SAVEPOINT chk")
                expected = actual = None
                status, details = "ERROR", str(e).strip().splitlines()[0]
            cur.execute(
                "INSERT INTO etl.validation_result "
                "(run_id, check_id, check_name, expected, actual, status, details) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (run_id, chk["id"], chk["name"], expected, actual, status, details))
            results.append({"id": chk["id"], "kind": chk["kind"], "name": chk["name"],
                            "expected": expected, "actual": actual,
                            "status": status, "details": details})
    conn.commit()
    return results


def print_results(results):
    for r in results:
        act = "-" if r["actual"] is None else f"{r['actual']:,}"
        if r["status"] == "INFO":
            print(f"  [INFO ] {r['id']:>2}  {r['name']}  (count {act})")
        else:
            exp = "-" if r["expected"] is None else f"{r['expected']:,}"
            print(f"  [{r['status']:5}] {r['id']:>2}  {r['name']}  (expected {exp}, actual {act})")
        if r["details"] and r["status"] != "PASS":
            print(f"           {r['details']}")


def summary(results):
    graded = [r for r in results if r["kind"] == GRADED]
    bad = [r["id"] for r in graded if r["status"] != "PASS"]
    n_info = sum(1 for r in results if r["kind"] == INFO)
    message = (f"{len(graded) - len(bad)} of {len(graded)} graded checks passed; {n_info} info"
               + (f"; not passed: {', '.join(bad)}" if bad else ""))
    return bad, message


def run(conn, run_id, step_no, incremental=False):
    """Run the checks as one logged step. Returns True if every graded check passed.
    incremental=True adds checks 8 and 9 (see incremental_checks)."""
    log = StepLog(conn, run_id, step_no, "validate")
    try:
        results = run_checks(conn, run_id, incremental_checks(run_id) if incremental else ())
    except Exception as e:
        log.failed(str(e))
        raise
    bad, message = summary(results)
    if bad:
        log.finish("FAILED", message=message)
    else:
        log.success(message=message)
    print_results(results)
    print(f"  {message}")
    return not bad


def main():
    conn = connect()
    try:
        ensure_etl_schema(conn)
        ok = run(conn, new_run_id(conn), step_no=1)
    finally:
        conn.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
