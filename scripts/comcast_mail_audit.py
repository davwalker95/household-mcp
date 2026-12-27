"""Read-only audit of a Comcast/Xfinity mailbox before moving to Gmail (run on your PC, never on the server).

Reads the headers of every message in every folder over IMAP (nothing is changed), then writes
data/mail_audit/report.html, comcast_audit.xlsx (for Google Sheets) and flags.csv, accounts.csv and people.csv:
  - possible fraud / account takeover (payments, password and sign-in alerts, spoofed mail, odd Sent mail);
  - the companies and people that use this address, so you can switch them to Gmail.

Setup: in Xfinity email settings turn on "Third Party Access Security" (lets mail apps use IMAP), then put
COMCAST_EMAIL and COMCAST_PASSWORD in .env.

    uv run python scripts/comcast_mail_audit.py             # download new headers + report
    uv run python scripts/comcast_mail_audit.py --offline   # re-run the report from the local cache
    uv run python scripts/comcast_mail_audit.py --refresh   # re-download everything
"""
import argparse
import datetime as dt
import imaplib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from modules.mail_audit import analyze, fetch, report  # noqa: E402


def run(offline: bool, refresh: bool) -> int:
    out_dir = config.DATA_DIR / "mail_audit"
    cache_dir = out_dir / "cache"
    links_path = out_dir / "unsubscribe.json"
    me = config.COMCAST_EMAIL.lower()
    now = dt.datetime.now(dt.timezone.utc)
    if offline:
        records = fetch.load_cache(cache_dir)
        if not records:
            print("No cached mail yet. Run once without --offline.", file=sys.stderr)
            return 2
    else:
        if not (config.COMCAST_EMAIL and config.COMCAST_PASSWORD):
            print("COMCAST_EMAIL / COMCAST_PASSWORD missing from .env", file=sys.stderr)
            return 2
        print(f"Connecting to {config.COMCAST_IMAP_HOST} (read-only)...")
        try:
            imap = fetch.connect(config.COMCAST_IMAP_HOST, config.COMCAST_EMAIL, config.COMCAST_PASSWORD)
        except imaplib.IMAP4.error as e:
            print(f"Login refused: {e}\nCheck the password, and that Third Party Access Security is ON in "
                  "Xfinity email settings.", file=sys.stderr)
            return 1
        try:
            records = fetch.download(imap, cache_dir, refresh=refresh)
            _, _, lists = analyze.build_accounts(records, me, now)
            fetch.fetch_unsubscribe(imap, analyze.newest_list_messages(records, lists), links_path)
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    flags = analyze.find_flags(records, me, now)
    accounts, people, lists = analyze.build_accounts(records, me, now)
    links = json.loads(links_path.read_text(encoding="utf-8")) if links_path.exists() else {}
    for m in lists:
        m.update({k: links.get(m["domain"], {}).get(k, "") for k in ("url", "mailto", "one_click")})
    summary = analyze.summarize(records, flags, accounts, people, lists)
    sent = sorted((r for r in records if r["role"] == "sent"), key=lambda r: r.get("date", ""), reverse=True)[:50]
    page = report.render(summary, flags, accounts, people, sent, me, dt.datetime.now(), lists)
    path = report.save(out_dir, page, flags, accounts, people, lists)
    xlsx = report.save_workbook(out_dir, summary, flags, accounts, people, me, dt.datetime.now(), lists)

    fc = summary["flags"]
    print(f"\n{summary['messages']} messages in {summary['folders']} folders.")
    print(f"Flags: {fc.get('high', 0)} high, {fc.get('medium', 0)} medium, {fc.get('low', 0)} low.")
    print(f"Accounts to update: {summary['accounts']} ({summary['accounts_high']} high priority). "
          f"People to tell: {summary['people']}. Mailing lists: {summary['lists']}.")
    print(f"Report: {path}")
    print(f"Sheet:  {xlsx}  (drag into Google Drive, then open with Google Sheets)")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--offline", action="store_true", help="don't connect; rebuild the report from the cache")
    ap.add_argument("--refresh", action="store_true", help="ignore the cache and download every header again")
    a = ap.parse_args()
    sys.exit(run(a.offline, a.refresh))
