#!/usr/bin/env python3
"""
Export the ETL evidence of a run for the report and the slides (J5).

    python etl/export_evidence.py              # the last run
    python etl/export_evidence.py --run 42     # a specific run

Writes, in docs/etl_evidence/:
  etl_evidence.md     run summary, the 8 steps, every validation check and the
                      rejects, as Markdown tables ready to paste
  run_log.csv         etl.etl_run_log rows of the run (etl.v_last_run)
  validation.csv      etl.validation_result rows of the run (etl.v_last_validation)
  rejects_by_reason.csv, rejects_sample.csv   only if the run rejected rows

Run it right after the final `python etl/run_etl.py` (or ./setup.sh).
"""
import argparse
import csv
import sys
from datetime import datetime
from pathlib import Path

from db import ROOT, connect

OUT_DIR = ROOT / "docs" / "etl_evidence"
SAMPLE_REJECTS = 20


def query(cur, sql, params=()):
    cur.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return cols, cur.fetchall()


def write_csv(path, cols, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        w.writerows(rows)


def fmt_int(v):
    return "" if v is None else f"{int(v):,}"


def fmt_num(v):
    if v is None:
        return ""
    return fmt_int(v) if float(v) == int(v) else f"{float(v):,.4f}"


def fmt_secs(start, end):
    if start is None or end is None:
        return ""
    s = (end - start).total_seconds()
    return f"{s:.1f} s" if s < 60 else f"{int(s // 60)} min {s % 60:.0f} s"


def cell(text, limit=None):
    text = "" if text is None else str(text).replace("|", "\\|").replace("\n", " ")
    if limit and len(text) > limit:
        text = text[:limit - 1] + "…"
    return text


def table(headers, rows, align=None):
    align = align or ["---"] * len(headers)
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(align) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def main():
    p = argparse.ArgumentParser(description="Export the ETL evidence of a run (J5).")
    p.add_argument("--run", type=int, help="run_id to export (default: the last run)")
    p.add_argument("--out", type=Path, default=OUT_DIR, help="output folder (default docs/etl_evidence)")
    args = p.parse_args()

    conn = connect()
    cur = conn.cursor()

    run_id = args.run
    if run_id is None:
        cur.execute("SELECT MAX(run_id) FROM etl.etl_run_log")
        run_id = cur.fetchone()[0]
        if run_id is None:
            sys.exit("No ETL run found. Run python etl/run_etl.py first.")

    log_cols, log = query(cur, """
        SELECT run_id, step_no, step, started_at, finished_at,
               rows_read, rows_loaded, rows_rejected, status, message
        FROM etl.etl_run_log WHERE run_id = %s ORDER BY step_no, log_id""", (run_id,))
    if not log:
        sys.exit(f"Run {run_id} has no rows in etl.etl_run_log.")

    val_cols, val = query(cur, """
        SELECT run_id, check_id, check_name, expected, actual, status, details, checked_at
        FROM etl.validation_result WHERE run_id = %s ORDER BY result_id""", (run_id,))

    rej_cols, rej = query(cur, """
        SELECT source, reason, COUNT(*) AS rows_rejected
        FROM etl.etl_reject WHERE run_id = %s
        GROUP BY source, reason ORDER BY COUNT(*) DESC, reason""", (run_id,))
    smp_cols, smp = query(cur, """
        SELECT source, source_line, reason, raw_row
        FROM etl.etl_reject WHERE run_id = %s
        ORDER BY source, source_line LIMIT %s""", (run_id, SAMPLE_REJECTS))

    # Warehouse size after the run, for the summary (skipped if dw is not there).
    sizes = []
    for label, sql in [("FactMarketData", "SELECT COUNT(*) FROM dw.FactMarketData"),
                       ("FactTrades", "SELECT COUNT(*) FROM dw.FactTrades"),
                       ("DimInstrument", "SELECT COUNT(*) FROM dw.DimInstrument"),
                       ("DimStrategy", "SELECT COUNT(*) FROM dw.DimStrategy"),
                       ("DimDate", "SELECT COUNT(*) FROM dw.DimDate")]:
        try:
            cur.execute(sql)
            sizes.append((label, cur.fetchone()[0]))
        except Exception:
            conn.rollback()
    conn.close()

    # ---- numbers for the summary
    started = min(r[3] for r in log)
    finished = max((r[4] for r in log if r[4] is not None), default=None)
    steps_ok = sum(1 for r in log if r[8] == "SUCCESS")
    run_ok = steps_ok == 8 and all(r[8] == "SUCCESS" for r in log)
    graded = [r for r in val if r[5] != "INFO"]
    graded_ok = sum(1 for r in graded if r[5] == "PASS")
    info = [r for r in val if r[5] == "INFO"]
    total_rejected = sum(r[2] for r in rej)

    # ---- files
    args.out.mkdir(parents=True, exist_ok=True)
    write_csv(args.out / "run_log.csv", log_cols, log)
    write_csv(args.out / "validation.csv", val_cols, val)
    for name in ("rejects_by_reason.csv", "rejects_sample.csv"):
        (args.out / name).unlink(missing_ok=True)
    if rej:
        write_csv(args.out / "rejects_by_reason.csv", rej_cols, rej)
        write_csv(args.out / "rejects_sample.csv", smp_cols, smp)

    md = [f"# ETL evidence: run {run_id}", ""]
    md.append(f"Exported {datetime.now():%Y-%m-%d %H:%M} by `etl/export_evidence.py` from the "
              "`etl` schema (`etl.v_last_run`, `etl.v_last_validation`, `etl.etl_reject`).")
    md += ["", "## Summary", ""]
    md.append(table(["", ""], [
        ["Run", str(run_id)],
        ["Result", "PASSED" if run_ok else "DID NOT PASS"],
        ["Started", f"{started:%Y-%m-%d %H:%M:%S}"],
        ["Total run time", fmt_secs(started, finished)],
        ["Steps succeeded", f"{steps_ok} of 8"],
        ["Graded checks passed", f"{graded_ok} of {len(graded)}"],
        ["INFO checks reported", str(len(info))],
        ["Rows rejected", fmt_int(total_rejected)],
    ] + [[f"{k} rows", fmt_int(v)] for k, v in sizes]))

    md += ["", "## Run log (8 steps)", ""]
    md.append(table(
        ["#", "Step", "Status", "Rows read", "Rows loaded", "Rows rejected", "Time", "Message"],
        [[str(r[1]), r[2], r[8], fmt_int(r[5]), fmt_int(r[6]), fmt_int(r[7]),
          fmt_secs(r[3], r[4]), cell(r[9], 120)] for r in log],
        ["--:", "---", "---", "--:", "--:", "--:", "--:", "---"]))

    md += ["", "## Validation", ""]
    md.append(table(
        ["Check", "Name", "Expected", "Actual", "Status"],
        [[r[1], cell(r[2]), fmt_num(r[3]), fmt_num(r[4]), r[5]] for r in val],
        ["---", "---", "--:", "--:", "---"]))
    with_details = [r for r in val if r[6]]
    if with_details:
        md += ["", "Details:", ""]
        md += [f"- **{r[1]}** ({r[5]}): {cell(r[6], 400)}" for r in with_details]
    md += ["", "Graded checks decide whether the run passes; INFO checks report known quirks "
           "of the source data that are loaded as they are."]

    md += ["", "## Rejected rows", ""]
    if rej:
        md.append(table(["Source", "Reason", "Rows"],
                        [[cell(r[0]), cell(r[1]), fmt_int(r[2])] for r in rej],
                        ["---", "---", "--:"]))
        md += ["", f"First {min(len(smp), SAMPLE_REJECTS)} rejected rows:", ""]
        md.append(table(["Source", "Line", "Reason", "Raw row"],
                        [[cell(r[0]), fmt_int(r[1]), cell(r[2]), cell(r[3], 160)] for r in smp],
                        ["---", "--:", "---", "---"]))
    else:
        md.append("None: every source row was loaded (blank padding rows are counted in the "
                  "load_staging message, not rejected).")

    (args.out / "etl_evidence.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print(f"Run {run_id}: {'PASSED' if run_ok else 'DID NOT PASS'}, {steps_ok}/8 steps, "
          f"{graded_ok}/{len(graded)} graded checks, {len(info)} info, {total_rejected:,} rejected")
    print(f"Wrote {args.out / 'etl_evidence.md'} and the CSVs next to it.")
    if not run_ok:
        print("Note: this run did not pass. For the presenters, export the final passing run.")


if __name__ == "__main__":
    main()
