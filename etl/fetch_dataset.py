#!/usr/bin/env python3
"""
Fetch the pinned source dataset (N1) and put it in data/.

    python etl/fetch_dataset.py            # download only if missing / wrong checksum
    python etl/fetch_dataset.py --force    # re-download regardless

Why a script instead of a Kaggle URL in the README: the Kaggle dataset is
republished by a bot, and the *latest* version is broken - in version 1023 only
172 of 503 tickers still have prices (no AAPL, GOOGL, JPM, XOM...). Version 999
is complete, so the version and the SHA-256 of each file are pinned here.
See docs/dataset.md for the measurements.

Requires `kagglehub` (pip install kagglehub). No Kaggle account or API token is
needed: the dataset is CC0 and public.
"""
import argparse
import hashlib
import shutil
import sys
from pathlib import Path

DATASET = "andrewmvd/sp-500-stocks"
VERSION = "999"
DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# file name -> (sha256, size in bytes) as measured on versions/999
FILES = {
    "sp500_stocks.csv": (
        "c8f8a0daf7fd376d62cfb35f0d4900b9a0d7e05c676e9245d5d0dfde25ca89fb", 201864190),
    "sp500_companies.csv": (
        "db7830590001870df435f014ca2754a1cfaa079a7092e87af2c5a9832e52d7c3", 805874),
    "sp500_index.csv": (
        "bc04a21a6921ab34aecb9fe97e887342ce94e07ee569f6db9f805ec8360caf8a", 47607),
}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check(path, want_hash, want_size):
    if not path.exists() or path.stat().st_size != want_size:
        return False
    return sha256(path) == want_hash


def download():
    try:
        import kagglehub
    except ImportError:
        sys.exit("kagglehub is not installed:  pip install kagglehub")
    # Explicit version: never follow "latest", see docs/dataset.md.
    return Path(kagglehub.dataset_download(f"{DATASET}/versions/{VERSION}"))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true", help="re-download even if the files check out")
    args = ap.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    todo = [n for n, (h, s) in FILES.items() if args.force or not check(DATA_DIR / n, h, s)]

    if not todo:
        print(f"All {len(FILES)} files present in {DATA_DIR} and checksums match (version {VERSION}).")
        return

    print(f"Fetching {DATASET} versions/{VERSION} (missing: {', '.join(todo)})")
    src_dir = download()

    for name in todo:
        src = src_dir / name
        if not src.exists():
            sys.exit(f"{name} not found in the downloaded dataset at {src_dir}")
        dst = DATA_DIR / name
        shutil.copy2(src, dst)
        want_hash, want_size = FILES[name]

        # A stale Kaggle cache or a different version must fail loudly, not silently.
        if not check(dst, want_hash, want_size):
            print(f"ERROR: {name} does not match the pinned checksum.\n"
                  f"  expected sha256 {want_hash}  ({want_size} bytes)\n"
                  f"  got      sha256 {sha256(dst)}  ({dst.stat().st_size} bytes)\n"
                  f"Kaggle may have re-published version {VERSION}; check docs/dataset.md.",
                  file=sys.stderr)
            sys.exit(1)
        print(f"  {name}  {want_size / 1e6:.1f} MB  sha256 OK")

    print("Done. Load with: python etl/load_staging.py data/sp500_stocks.csv")


if __name__ == "__main__":
    main()
