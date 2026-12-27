"""HTML report + CSV files for the mailbox audit. Everything stays in DATA_DIR/mail_audit (git-ignored)."""
import csv
import datetime as dt
import html
import re
from pathlib import Path

from .analyze import HIGH, LOW, MEDIUM

_CSS = """
body{font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;margin:0;background:#f6f6f4;color:#1f1f1f}
main{max-width:1150px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:34px 0 8px}
.sub{color:#666;margin:0 0 18px}
.cards{display:flex;gap:12px;flex-wrap:wrap}
.card{background:#fff;border:1px solid #e2e2de;border-radius:10px;padding:12px 16px;min-width:150px}
.card b{display:block;font-size:24px}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e2e2de;border-radius:10px;
overflow:hidden;font-size:13.5px}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #eee;vertical-align:top}
th{background:#fafaf8;font-weight:600}
.sev{font-weight:600;border-radius:4px;padding:1px 6px;font-size:12px;white-space:nowrap}
.high{background:#fde3e1;color:#9b1c13}.medium{background:#fdf0d5;color:#7a5200}.low{background:#e9eef5;color:#33506e}
.muted{color:#777}ul{margin:6px 0 0 18px;padding:0}li{margin:3px 0}
details{margin-top:8px}summary{cursor:pointer;color:#33506e}
"""


def _e(s) -> str:
    return html.escape(str(s or ""))


def _sev(s) -> str:
    return f'<span class="sev {s}">{s}</span>'


def _table(head, rows) -> str:
    th = "".join(f"<th>{h}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{th}</tr>{body}</table>"


def render(summary, flags, accounts, people, sent, me: str, now: dt.datetime, lists=()) -> str:
    fc = summary["flags"]
    cards = "".join(f'<div class="card"><b>{v}</b>{k}</div>' for k, v in [
        ("messages read", summary["messages"]), ("high flags", fc.get(HIGH, 0)), ("medium flags", fc.get(MEDIUM, 0)),
        ("low flags", fc.get(LOW, 0)), ("accounts to update", summary["accounts"]),
        ("people to tell", summary["people"]), ("mailing lists", len(lists))])

    def flag_rows(fs):
        return [[_sev(f["severity"]), _e(f["kind"]), _e(f["date"][:10]), _e(f["folder"]),
                 _e(f["from_name"]) + (f'<br><span class="muted">{_e(f["from"])}</span>' if f["from"] else ""),
                 _e(f["subject"]), _e(f["reason"])] for f in fs]
    head = ["", "Kind", "Date", "Folder", "From", "Subject", "Why it's flagged"]
    top = [f for f in flags if f["severity"] != LOW]
    low = [f for f in flags if f["severity"] == LOW]
    flags_html = _table(head, flag_rows(top)) if top else "<p>No high or medium flags.</p>"
    if low:
        flags_html += (f"<details><summary>{len(low)} low flags (minor)</summary>"
                       f"{_table(head, flag_rows(low))}</details>")

    acc_rows = [[_sev(a["priority"]), _e(a["name"]) + f'<br><span class="muted">{_e(a["domain"])}</span>',
                 _e(a["category"]), _e(a["why"]), a["messages"], _e(a["last_seen"]),
                 "<br>".join(_e(s) for s in a["examples"])] for a in accounts]
    list_rows = [[_e(m["name"]), _e(m["domain"]), m["recent"], _e(m["last_seen"])] for m in lists]
    ppl_rows = [[_e(p["name"]), _e(p["address"]), p["sent_to"], p["received"], _e(p["last"])] for p in people]
    sent_rows = [[_e(r["date"][:16].replace("T", " ")), _e(", ".join(r["to"][:4]) + (" ..." if len(r["to"]) > 4
                  else "")), _e(r["subject"])] for r in sent]

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Comcast mailbox audit</title>
<style>{_CSS}</style></head><body><main>
<h1>Comcast mailbox audit</h1>
<p class="sub">{_e(me)} &middot; read-only scan of {summary['folders']} folders, {now:%b %d, %Y %I:%M %p}.
Headers only (sender, subject, date, authentication), nothing in the mailbox was changed.</p>
<div class="cards">{cards}</div>

<h2>1. Possible fraud or account takeover</h2>
<p class="muted">A flag means "look at this", not "you were hacked". <b>Verified</b> alerts came from the real
company, so the event happened; ask yourself whether it was you. Alerts that fail authentication are phishing:
don't click their links. {summary['unauthenticated']} messages had no authentication result (often very old mail).</p>
{flags_html}

<h2>2. Check by hand (the scan can't see these)</h2>
<ul>
<li>In Xfinity email settings: <b>forwarding</b>, <b>filters/rules</b>, auto-reply, and the
<b>signature</b>. A forwarding address or filter you didn't make means someone was in the account.</li>
<li>Your Xfinity account's recovery email and phone, at xfinity.com &gt; Account &gt; Settings.</li>
<li>Change the Comcast email password to a new one you don't use anywhere else, especially if anything above is
marked high.</li>
<li>For every <b>high</b> security flag you don't recognize: go to that company's site directly (not through the
email), change the password and turn on 2-step verification.</li>
</ul>

<h2>3. Accounts to move to Gmail ({len(accounts)})</h2>
<p class="muted">Companies that sent real mail here. Change your email address on each one, starting with
<b>high</b>: if this address still receives their password resets after Comcast is closed, you could be locked out.
Only senders with real account mail (receipts, statements, password emails; not marketing), or that you've
emailed yourself. Forgeries and spam are left out.</p>
{_table(["", "Company", "Type", "Why", "Msgs", "Last", "Recent subjects"], acc_rows) if acc_rows else "<p>None.</p>"}

<h2>4. Mailing lists you might want ({len(lists)})</h2>
<p class="muted">Bulk senders with 3+ authenticated messages in the last two years and no sign of an account.
Re-subscribe with Gmail to the ones you read; let the rest go.</p>
{_table(["Sender", "Domain", "Msgs (2 yrs)", "Last"], list_rows) if list_rows else "<p>None.</p>"}

<h2>5. People to tell ({len(people)})</h2>
<p class="muted">People you've emailed from this account, plus personal addresses that wrote to you more than once.</p>
{_table(["Name", "Address", "You sent", "They sent", "Last"], ppl_rows) if ppl_rows else "<p>None.</p>"}

<h2>6. Recent mail sent from this account</h2>
<p class="muted">Skim for anything you didn't write.</p>
{_table(["Date (UTC)", "To", "Subject"], sent_rows) if sent_rows else "<p>The Sent folder is empty.</p>"}
</main></body></html>"""


def _cell(v) -> str:
    """CSV cell safe to open in Excel: subjects come from strangers, so neutralize formula prefixes."""
    s = "; ".join(v) if isinstance(v, list) else str(v if v is not None else "")
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _write_csv(path: Path, rows: list[dict], fields: list[str]):
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(fields)
        for r in rows:
            w.writerow([_cell(r.get(f)) for f in fields])


def save(out_dir: Path, page: str, flags, accounts, people, lists=()) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "report.html"
    path.write_text(page, encoding="utf-8")
    _write_csv(out_dir / "flags.csv", flags,
               ["severity", "kind", "date", "folder", "from_name", "from", "subject", "verified", "reason"])
    _write_csv(out_dir / "accounts.csv", accounts,
               ["priority", "name", "domain", "category", "why", "messages", "first_seen", "last_seen", "verified",
                "examples"])
    _write_csv(out_dir / "people.csv", people, ["name", "address", "sent_to", "received", "last"])
    _write_csv(out_dir / "mailing_lists.csv", list(lists), ["name", "domain", "recent", "messages", "last_seen"])
    return path


# ---- spreadsheet (upload to Google Drive -> opens as a Google Sheet) ----------------------------------------

# Control characters Excel can't store (mangled subjects carry them); removed from cells.
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FILLS = {HIGH: "FDE3E1", MEDIUM: "FDF0D5", LOW: "E9EEF5"}
_STATUS = '"To do,Done,Not mine - acted on,Skip"'


def _sheet(wb, title, cols, rows, sev_col=None, status=True):
    """cols: [(header, key or callable, width)]. Adds Status + Notes columns for tracking progress."""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    ws = wb.create_sheet(title)
    heads = ([("Status", None, 16)] if status else []) + cols + ([("Notes", None, 40)] if status else [])
    ws.append([h for h, _, _ in heads])
    for i, (_, _, w) in enumerate(heads, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for r in rows:
        vals = []
        for h, key, _ in heads:
            if h == "Status":
                vals.append("To do")
            elif key is None:
                vals.append("")
            else:
                v = key(r) if callable(key) else r.get(key, "")
                v = "; ".join(v) if isinstance(v, list) else v
                vals.append(_ILLEGAL.sub("", v) if isinstance(v, str) else v)
        ws.append(vals)
        for c in ws[ws.max_row]:
            if isinstance(c.value, str):
                c.data_type = "s"  # never a formula: subjects come from strangers
            c.alignment = Alignment(vertical="top", wrap_text=True)
        if sev_col and r.get(sev_col) in _FILLS:
            fill = PatternFill("solid", fgColor=_FILLS[r[sev_col]])
            for c in ws[ws.max_row]:
                c.fill = fill
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    if status and ws.max_row > 1:
        dv = DataValidation(type="list", formula1=_STATUS, allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(f"A2:A{ws.max_row}")
    return ws


def save_workbook(out_dir: Path, summary, flags, accounts, people, me: str, now: dt.datetime, lists=()) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    info = wb.active
    info.title = "Read me"
    fc = summary["flags"]
    lines = [
        ("Comcast mailbox audit", True), (f"{me} - scanned {now:%b %d, %Y}, {summary['messages']} messages", False),
        ("", False),
        (f"Flags: {fc.get(HIGH, 0)} high, {fc.get(MEDIUM, 0)} medium, {fc.get(LOW, 0)} low. A flag means 'look at "
         "this', not 'you were hacked'. Verified = really from that company, so ask whether it was you.", False),
        (f"Accounts to update: {len(accounts)}. Change your email to Gmail on each, high priority first. "
         "Set Status as you go.", False),
        (f"People to tell: {len(people)}. Mailing lists: {len(lists)} (re-subscribe with Gmail to the ones you "
         "read).", False), ("", False),
        ("Check by hand: Xfinity forwarding, filters, auto-reply and recovery email/phone; then change the Comcast "
         "password.", False),
        ("This sheet holds your mail's senders and subjects. Keep it private.", False),
    ]
    for text, bold in lines:
        info.append([text])
        info.cell(info.max_row, 1).font = Font(bold=bold, size=14 if bold else 11)
    info.column_dimensions["A"].width = 120

    _sheet(wb, "Flags", [("Severity", "severity", 10), ("Kind", "kind", 18), ("Date", lambda f: f["date"][:10], 12),
                         ("Folder", "folder", 12), ("From name", "from_name", 22), ("From", "from", 30),
                         ("Subject", "subject", 50), ("Verified", "verified", 10), ("Why flagged", "reason", 60)],
           flags, sev_col="severity")
    _sheet(wb, "Accounts to update", [("Priority", "priority", 10), ("Company", "name", 26), ("Domain", "domain", 22),
                                      ("Type", "category", 18), ("Why", "why", 40), ("Messages", "messages", 10),
                                      ("Last seen", "last_seen", 12), ("Recent subjects", "examples", 60)],
           accounts, sev_col="priority")
    _sheet(wb, "People", [("Name", "name", 24), ("Address", "address", 32), ("You sent", "sent_to", 10),
                          ("They sent", "received", 10), ("Last", "last", 12)], people)
    _sheet(wb, "Mailing lists", [("Sender", "name", 30), ("Domain", "domain", 26), ("Msgs (2 yrs)", "recent", 12),
                                 ("Last seen", "last_seen", 12)], list(lists))
    path = out_dir / "comcast_audit.xlsx"
    out_dir.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path
