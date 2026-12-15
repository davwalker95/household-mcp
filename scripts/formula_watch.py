"""Daily Kendamil Goat infant formula stock check (run by Windows Task Scheduler on your PC).

Checks King Soopers, Target and Kendamil.com around FORMULA_WATCH_* in .env (see modules/formula_watch), then
writes data/formula_watch/latest.html + history.jsonl and updates the Google Sheet if SHEET_* is set.

    uv run python scripts/formula_watch.py            # check now
    uv run python scripts/formula_watch.py --notify   # also pop a Windows notification
"""
import argparse
import asyncio
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from modules.formula_watch import checker, report  # noqa: E402
from modules.kroger.auth import KrogerAuth  # noqa: E402
from modules.kroger.client import KrogerClient  # noqa: E402


async def run(do_notify: bool) -> int:
    if not (config.KROGER_CLIENT_ID and config.KROGER_CLIENT_SECRET):
        print("KROGER_CLIENT_ID / KROGER_CLIENT_SECRET missing from .env", file=sys.stderr)
        return 2
    results = await checker.run_check(KrogerClient(KrogerAuth()))
    previous = report.load_previous()
    now = dt.datetime.now()
    headline = checker.headline(results)
    md, page = report.render(results, previous, now, headline)
    path = report.save(results, md, page, now)

    print(md)
    print(f"\nReport: {path}")
    report.update_sheet(results, headline, now)
    if do_notify:
        avail = [r["name"] for r in results if r["status"] in checker.AVAILABLE]
        report.notify(headline, ", ".join(avail) if avail else "Nothing nearby today.", path)
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--notify", action="store_true", help="show a Windows notification with the result")
    sys.exit(asyncio.run(run(ap.parse_args().notify)))
