#!/usr/bin/env python3
"""
Demo prep for the incremental load (J6): copy the price file without its last
N trading days.

    python etl/make_cut_file.py                    # data/sp500_stocks.csv -> data/sp500_stocks_cut5.csv
    python etl/make_cut_file.py --days 10
    python etl/make_cut_file.py --csv data/all_stocks_5yr.csv

A full load of the cut file, then `run_etl.py --incremental` with the whole file,
loads exactly those N days (README, "Incremental load"). The file is streamed, so
the ~200 MB price file is never held in memory. Rows are copied unchanged.
"""
import argparse
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATE_COLUMNS = ("date", "trade_date")          # matched case-insensitively


def date_index(header):
    lowered = [h.strip().lower() for h in header]
    for name in DATE_COLUMNS:
        if name in lowered:
            return lowered.index(name)
    sys.exit(f"no date column in {header} (looked for {', '.join(DATE_COLUMNS)})")


def main():
    p = argparse.ArgumentParser(description="Copy the price file without its last N trading days.")
    p.add_argument("--csv", type=Path, default=ROOT / "data" / "sp500_stocks.csv",
                   help="price file (default: data/sp500_stocks.csv)")
    p.add_argument("--days", type=int, default=5, help="trading days to cut (default 5)")
    p.add_argument("--out", type=Path, help="output file (default: <name>_cut<N>.csv next to it)")
    args = p.parse_args()
    if args.days < 1:
        sys.exit("--days must be at least 1")
    out = args.out or args.csv.with_name(f"{args.csv.stem}_cut{args.days}.csv")

    # Pass 1: the distinct dates. Dates are ISO (YYYY-MM-DD), so they sort as text.
    with open(args.csv, newline="", encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        col = date_index(header)
        dates = sorted({row[col].strip() for row in reader if len(row) > col and row[col].strip()})
    if len(dates) <= args.days:
        sys.exit(f"{args.csv.name} has only {len(dates)} dates; cannot cut {args.days}")
    cut_dates = dates[-args.days:]
    last_kept = dates[-args.days - 1]

    # Pass 2: copy every row dated on or before the last kept date.
    kept = dropped = 0
    with open(args.csv, newline="", encoding="utf-8-sig") as src, \
         open(out, "w", newline="", encoding="utf-8") as dst:
        reader, writer = csv.reader(src), csv.writer(dst)
        writer.writerow(next(reader))
        for row in reader:
            if len(row) > col and row[col].strip() > last_kept:
                dropped += 1
            else:
                writer.writerow(row)
                kept += 1

    print(f"Wrote {out}: {kept:,} rows up to {last_kept}.")
    print(f"Cut {dropped:,} rows on {args.days} trading days: {cut_dates[0]} .. {cut_dates[-1]}.")


if __name__ == "__main__":
    main()
