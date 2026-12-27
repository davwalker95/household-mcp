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
td.rvc{width:28px;text-align:center}input.rv{width:17px;height:17px;cursor:pointer}
tr.done td:not(.rvc){opacity:.4}tr.done td{background:#f3f7f1}body.hide-done tr.done{display:none}
details.sec>summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:8px;margin:30px 0 8px}
details.sec>summary::-webkit-details-marker{display:none}
details.sec>summary::before{content:"\\25B8";font-size:15px;color:#33506e;transition:transform .15s}
details.sec[open]>summary::before{transform:rotate(90deg)}
details.sec>summary h2{margin:0}details.sec>summary:hover h2{color:#33506e}
.bar button{font:inherit;font-size:13px;padding:3px 10px;border:1px solid #cfcfca;border-radius:6px;background:#fff;
cursor:pointer}.bar button:hover{background:#eef1f5}
a.ub{display:inline-block;padding:2px 9px;border:1px solid #c9b3b0;border-radius:6px;color:#8a2a1f;
text-decoration:none;font-size:12.5px}a.ub:hover{background:#fbeeec}label.ux{font-size:12px;color:#555;cursor:pointer}
tr:has(input.ux:checked) a.ub{opacity:.45}
caption{caption-side:top;text-align:right;color:#4a6b3d;font-size:12.5px;padding:0 4px 4px}
.bar{position:sticky;top:0;z-index:2;background:#f6f6f4;border-bottom:1px solid #e2e2de;padding:8px 0;margin:0 0 6px;
display:flex;gap:18px;align-items:center;font-size:14px}.bar label{cursor:pointer}
"""

# Reviewed boxes: saved in this browser's localStorage (on this PC only), keyed by a stable id for each row.
_JS = """
const P='comcast-audit:';
function upd(){document.querySelectorAll('table.rvt').forEach(t=>{const a=t.querySelectorAll('input.rv');
const n=[...a].filter(c=>c.checked).length;t.querySelector('caption').textContent=n+' of '+a.length+' reviewed';});
const a=document.querySelectorAll('input.rv'),n=[...a].filter(c=>c.checked).length;
document.getElementById('tot').textContent=n+' of '+a.length+' rows reviewed';}
document.querySelectorAll('input.rv').forEach(cb=>{const k=P+cb.dataset.k;cb.checked=localStorage.getItem(k)==='1';
cb.closest('tr').classList.toggle('done',cb.checked);cb.addEventListener('change',()=>{
if(cb.checked)localStorage.setItem(k,'1');else localStorage.removeItem(k);
cb.closest('tr').classList.toggle('done',cb.checked);upd();});});
document.getElementById('hide').addEventListener('change',e=>{document.body.classList.toggle('hide-done',e.target.checked);
localStorage.setItem(P+'hide',e.target.checked?'1':'');});
if(localStorage.getItem(P+'hide')==='1'){document.getElementById('hide').checked=true;document.body.classList.add('hide-done');}
document.querySelectorAll('input.ux').forEach(cb=>{const k=P+cb.dataset.k;cb.checked=localStorage.getItem(k)==='1';
cb.addEventListener('change',()=>{if(cb.checked)localStorage.setItem(k,'1');else localStorage.removeItem(k);});});
document.querySelectorAll('details.sec').forEach(d=>{const k=P+'open:'+d.id,v=localStorage.getItem(k);
if(v!==null)d.open=v==='1';d.addEventListener('toggle',()=>localStorage.setItem(k,d.open?'1':'0'));});
const all=o=>document.querySelectorAll('input.ux').forEach(cb=>{const k=P+cb.dataset.k;cb.checked=localStorage.getItem(k)==='1';
cb.addEventListener('change',()=>{if(cb.checked)localStorage.setItem(k,'1');else localStorage.removeItem(k);});});
document.querySelectorAll('details.sec').forEach(d=>{d.open=o;});
document.getElementById('openall').addEventListener('click',()=>all(true));
document.getElementById('closeall').addEventListener('click',()=>all(false));
upd();
"""


def _e(s) -> str:
    return html.escape(str(s or ""))


def _sev(s) -> str:
    return f'<span class="sev {s}">{s}</span>'


def _table(head, rows, keys=None) -> str:
    """keys: one stable id per row; adds a Reviewed checkbox column."""
    if keys is None:
        th = "".join(f"<th>{h}</th>" for h in head)
        body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
        return f"<table><tr>{th}</tr>{body}</table>"
    th = '<th title="Reviewed">&#10003;</th>' + "".join(f"<th>{h}</th>" for h in head)
    body = "".join(f'<tr><td class="rvc"><input type="checkbox" class="rv" data-k="{_e(k)}" '
                   f'aria-label="Reviewed"></td>' + "".join(f"<td>{c}</td>" for c in r) + "</tr>"
                   for k, r in zip(keys, rows))
    return f'<table class="rvt"><caption></caption><tr>{th}</tr>{body}</table>'


def _safe_url(u: str) -> str:
    """Only http(s)/mailto links from email headers make it into an href."""
    u = (u or "").strip()
    return u if re.match(r"(?i)^(https?://|mailto:)[^\s\"'<>]+$", u) else ""


def _site(domain: str) -> str:
    d = _e(domain)
    if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", domain or "", re.I):
        return d
    return f'<a href="https://{d}" target="_blank" rel="noopener noreferrer">{d}</a>'


def _unsub(m: dict) -> str:
    url, mailto = _safe_url(m.get("url", "")), _safe_url(m.get("mailto", ""))
    if url:
        tag = ' <span class="muted">one-click</span>' if m.get("one_click") else ""
        link = (f'<a class="ub" href="{_e(url)}" target="_blank" rel="noopener noreferrer" '
                f'referrerpolicy="no-referrer">Unsubscribe</a>{tag}')
    elif mailto:
        link = f'<a class="ub" href="{_e(mailto)}">Email</a>'
    else:
        return '<span class="muted">No link: use the footer of their email</span>'
    return (link + f'<br><label class="ux"><input type="checkbox" class="ux" data-k="unsub:{_e(m["domain"])}"> '
            f'Done</label>')


def flag_id(f) -> str:
    return "flag:" + "|".join(str(x) for x in f["key"])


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
    flags_html = _table(head, flag_rows(top), [flag_id(f) for f in top]) if top else "<p>No high or medium flags.</p>"
    if low:
        flags_html += (f"<details><summary>{len(low)} low flags (minor)</summary>"
                       f"{_table(head, flag_rows(low), [flag_id(f) for f in low])}</details>")

    acc_rows = [[_sev(a["priority"]), _e(a["name"]) + f'<br><span class="muted">{_e(a["domain"])}</span>',
                 _e(a["category"]), _e(a["why"]), a["messages"], _e(a["last_seen"]),
                 "<br>".join(_e(s) for s in a["examples"])] for a in accounts]
    list_rows = [[_e(m["name"]), _site(m["domain"]), m["recent"], _e(m["last_seen"]), _unsub(m)] for m in lists]
    ppl_rows = [[_e(p["name"]), _e(p["address"]), p["sent_to"], p["received"], _e(p["last"])] for p in people]
    acc_keys = ["acc:" + a["domain"] for a in accounts]
    list_keys = ["list:" + m["domain"] for m in lists]
    ppl_keys = ["ppl:" + p["address"] for p in people]
    sent_keys = [f"sent:{r.get('uid')}" for r in sent]
    sent_rows = [[_e(r["date"][:16].replace("T", " ")), _e(", ".join(r["to"][:4]) + (" ..." if len(r["to"]) > 4
                  else "")), _e(r["subject"])] for r in sent]

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Comcast mailbox audit</title>
<style>{_CSS}</style></head><body><main>
<h1>Comcast mailbox audit</h1>
<p class="sub">{_e(me)} &middot; read-only scan of {summary['folders']} folders, {now:%b %d, %Y %I:%M %p}.
Headers only (sender, subject, date, authentication), nothing in the mailbox was changed.</p>
<div class="bar"><span id="tot"></span><label><input type="checkbox" id="hide"> Hide reviewed rows</label>
<button type="button" id="openall">Expand all</button><button type="button" id="closeall">Collapse all</button>
<span class="muted">Ticks are saved in this browser on this PC only.</span></div>
<div class="cards">{cards}</div>

<details class="sec" id="sec1" open><summary><h2>1. Possible fraud or account takeover</h2></summary>
<p class="muted">A flag means "look at this", not "you were hacked". <b>Verified</b> alerts came from the real
company, so the event happened; ask yourself whether it was you. Alerts that fail authentication are phishing:
don't click their links. {summary['unauthenticated']} messages had no authentication result (often very old mail).</p>
{flags_html}

</details>

<details class="sec" id="sec2" open><summary><h2>2. Check by hand (the scan can't see these)</h2></summary>
<ul>
<li>In Xfinity email settings: <b>forwarding</b>, <b>filters/rules</b>, auto-reply, and the
<b>signature</b>. A forwarding address or filter you didn't make means someone was in the account.</li>
<li>Your Xfinity account's recovery email and phone, at xfinity.com &gt; Account &gt; Settings.</li>
<li>Change the Comcast email password to a new one you don't use anywhere else, especially if anything above is
marked high.</li>
<li>For every <b>high</b> security flag you don't recognize: go to that company's site directly (not through the
email), change the password and turn on 2-step verification.</li>
</ul>

</details>

<details class="sec" id="sec3"><summary><h2>3. Accounts to move to Gmail ({len(accounts)})</h2></summary>
<p class="muted">Companies that sent real mail here. Change your email address on each one, starting with
<b>high</b>: if this address still receives their password resets after Comcast is closed, you could be locked out.
Only senders with real account mail (receipts, statements, password emails; not marketing), or that you've
emailed yourself. Forgeries and spam are left out.</p>
{_table(["", "Company", "Type", "Why", "Msgs", "Last", "Recent subjects"], acc_rows, acc_keys) if acc_rows else "<p>None.</p>"}

</details>

<details class="sec" id="sec4"><summary><h2>4. Mailing lists you might want ({len(lists)})</h2></summary>
<p class="muted">Bulk senders with 3+ authenticated messages in the last two years and no sign of an account.
Re-subscribe with Gmail to the ones you read. <b>Unsubscribe</b> opens the sender's own unsubscribe page in a new
tab (taken from their email's unsubscribe header); confirm there, then tick <b>Done</b>. <b>Email</b> means the
sender only accepts an unsubscribe email: it opens your mail app. Use the ✓ box once you've decided on a list.</p>
{_table(["Sender", "Website", "Msgs (2 yrs)", "Last", "Unsubscribe"], list_rows, list_keys) if list_rows
 else "<p>None.</p>"}

</details>

<details class="sec" id="sec5"><summary><h2>5. People to tell ({len(people)})</h2></summary>
<p class="muted">People you've emailed from this account, plus personal addresses that wrote to you more than once.</p>
{_table(["Name", "Address", "You sent", "They sent", "Last"], ppl_rows, ppl_keys) if ppl_rows else "<p>None.</p>"}

</details>

<details class="sec" id="sec6"><summary><h2>6. Recent mail sent from this account</h2></summary>
<p class="muted">Skim for anything you didn't write.</p>
{_table(["Date (UTC)", "To", "Subject"], sent_rows, sent_keys) if sent_rows else "<p>The Sent folder is empty.</p>"}
</details>
</main><script>{_JS}</script></body></html>"""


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
    """cols: [(header, key or callable, width)]. Adds Reviewed (TRUE/FALSE, column A), Status and Notes columns."""
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    ws = wb.create_sheet(title)
    heads = (([("Reviewed", None, 11), ("Status", None, 16)] if status else []) + cols
             + ([("Notes", None, 40)] if status else []))
    ws.append([h for h, _, _ in heads])
    for i, (_, _, w) in enumerate(heads, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for r in rows:
        vals = []
        for h, key, _ in heads:
            if h == "Reviewed":
                vals.append(False)
            elif h == "Status":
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
        last = ws.max_row
        dv = DataValidation(type="list", formula1=_STATUS, allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(f"B2:B{last}")
        rv = DataValidation(type="list", formula1='"TRUE,FALSE"', allow_blank=True)
        ws.add_data_validation(rv)
        rv.add(f"A2:A{last}")
        ws.conditional_formatting.add(
            f"A2:{get_column_letter(len(heads))}{last}",
            FormulaRule(formula=["$A2=TRUE"], font=Font(color="9A9A9A"),
                        fill=PatternFill("solid", fgColor="EEF4EA"), stopIfTrue=True))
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
        ("Reviewed boxes: select column A on a tab, then Insert > Checkbox (Excel 365; in Google Sheets, "
         "Insert > Checkbox). The TRUE/FALSE values turn into click boxes, and checked rows grey out. In older "
         "Excel, pick TRUE from the cell's dropdown.", False),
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
    ws = _sheet(wb, "Mailing lists", [("Sender", "name", 30), ("Domain", "domain", 26),
                                      ("Msgs (2 yrs)", "recent", 12), ("Last seen", "last_seen", 12),
                                      ("Unsubscribe link", lambda m: _safe_url(m.get("url") or m.get("mailto") or ""),
                                       60)], list(lists))
    link_col = ws.max_column - 1  # the column before Notes
    for row in ws.iter_rows(min_row=2, min_col=link_col, max_col=link_col):
        for c in row:
            if c.value:
                c.hyperlink = c.value
                c.style = "Hyperlink"
    path = out_dir / "comcast_audit.xlsx"
    out_dir.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path
