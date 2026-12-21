"""Run one DIBBS collection pass. See README.md for scheduling."""
import argparse
from datetime import date
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError

from archive_db import initialize, plan, save, export_csv
from awards import calendar, scan
from webforms import Session, UnexpectedPage


def collect(db, since, recent):
    session = Session()
    days = calendar(session)
    todo = plan(db, days, since, recent)
    logging.info("Index spans %s through %s. Checking %d dates.", min(days), max(days), len(todo))
    if since and since < min(days):
        logging.warning("Requested start predates visible calendar. Earlier dates are unavailable.")
    for day, final in todo:
        def report(number):
            if number == 1 or number % 10 == 0:
                logging.info("%s page %d", day, number)

        for attempt in range(2):
            try:
                rows, pages = scan(session, days[day], report)
                break
            except (HTTPError, URLError, TimeoutError, UnexpectedPage) as exc:
                if attempt or (isinstance(exc, HTTPError) and exc.code < 500):
                    raise
                logging.warning("%s failed (%s). Retrying from page one in 30 seconds.", day, exc)
                time.sleep(30)
                session = Session()
                days = calendar(session)
        new = save(db, day, rows, pages, final)
        logging.info("%s completed %d pages, %d rows, %d newly observed", day, pages, len(rows), new)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accept-dod-notice", action="store_true",
                        help="Confirm authorization and consent to the DIBBS DoD notice for this run")
    parser.add_argument("--since", type=date.fromisoformat, help="Include available dates from YYYY-MM-DD")
    parser.add_argument("--recent", type=int, default=3, help="Recheck this many newest post dates")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parent / "data")
    parser.add_argument("--export-only", action="store_true", help="Rebuild CSV without network access")
    args = parser.parse_args()
    if not args.export_only and not args.accept_dod_notice:
        parser.error("Read https://www.dibbs.bsm.dla.mil/ and use --accept-dod-notice only if authorized and consenting.")
    if args.recent < 1:
        parser.error("--recent must be positive")
    args.output.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), RotatingFileHandler(
                            args.output / "watch.log", maxBytes=2_000_000, backupCount=3, encoding="utf8")])
    db = sqlite3.connect(args.output / "awards.sqlite3")
    # A separate SQLite write lock is released automatically even after a crash.
    lock = sqlite3.connect(args.output / "run.lock", timeout=0)
    try:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            logging.error("Cannot acquire run lock. Another scan may be running.")
            return 1
        initialize(db)
        try:
            if not args.export_only:
                collect(db, args.since.isoformat() if args.since else None, args.recent)
        finally:
            export_csv(db, args.output / "awards.csv")
        logging.info("Exported %s", args.output / "awards.csv")
        return 0
    except Exception:
        logging.exception("Run failed")
        return 1
    finally:
        db.close()
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
