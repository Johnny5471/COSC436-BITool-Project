#!/usr/bin/env python3
"""
Wait until the warehouse accepts connections, then exit. Used by setup.sh and
setup_windows.bat right after `docker compose up -d`.

    python etl/wait_for_db.py               # wait up to 120 seconds
    python etl/wait_for_db.py --timeout 300

It connects the same way the ETL does (etl/db.py: host port from .env, over
TCP), so when it succeeds, run_etl.py will be able to connect too. That matters
on the very first start: while Postgres initialises a new volume it runs a
temporary server that answers on its socket but not on the port, and a
`pg_isready` inside the container can report ready too early.

Exit code: 0 when the database answers SELECT 1, 1 after the timeout.
"""
import argparse
import sys
import time

import psycopg2

from db import db_settings


def main():
    p = argparse.ArgumentParser(description="Wait for the warehouse to accept connections.")
    p.add_argument("--timeout", type=int, default=120, help="seconds to wait (default 120)")
    args = p.parse_args()

    s = db_settings()
    deadline = time.monotonic() + args.timeout
    print(f"Waiting for Postgres at {s['host']}:{s['port']} (database {s['dbname']})", end="", flush=True)
    last_error = None
    while time.monotonic() < deadline:
        try:
            with psycopg2.connect(connect_timeout=3, **s) as conn, conn.cursor() as cur:
                cur.execute("SELECT 1")
            conn.close()
            print(" ready.")
            return 0
        except psycopg2.OperationalError as e:
            last_error = e
            print(".", end="", flush=True)
            time.sleep(2)

    print(f"\nPostgres did not accept connections within {args.timeout} s.")
    print("Check 'docker compose ps' (dw-postgres should be healthy) and 'docker compose logs warehouse'.")
    if last_error is not None:
        print(f"Last error: {str(last_error).strip()}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
