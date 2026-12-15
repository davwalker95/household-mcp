"""Daily-run outputs for formula watch: local report files, history, Google Sheet, Windows toast.

Only the daily script (scripts/formula_watch.py, on your own PC) uses this; the MCP server never writes anywhere.
"""
import datetime as dt
import html
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import httpx

import config
from .checker import AVAILABLE, LABEL, MANUAL_LINKS, center_short, distance_note, scope_text

log = logging.getLogger("formula_watch")

OUT_DIR = config.DATA_DIR / "formula_watch"


def miles_text(r: dict) -> str:
    return f"{r['miles']:.1f}" if r.get("miles") is not None else ""


def price_text(r: dict) -> str:
    return f"${r['price']:.2f}" if r.get("price") else ""


def load_previous() -> dict[str, str]:
    hist = OUT_DIR / "history.jsonl"
    if not hist.exists():
        return {}
    lines = hist.read_text(encoding="utf-8").strip().splitlines()
    if not lines:
        return {}
    return {r["location_id"]: r["status"] for r in json.loads(lines[-1])["results"]}


def newly_available(results: list[dict], previous: dict[str, str]) -> list[dict]:
    if not previous:
        return []
    return [r for r in results if r["status"] in AVAILABLE and previous.get(r["location_id"]) not in AVAILABLE]


def save(results: list[dict], md: str, page: str, when: dt.datetime) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "latest.md").write_text(md, encoding="utf-8")
    report = OUT_DIR / "latest.html"
    report.write_text(page, encoding="utf-8")
    with (OUT_DIR / "history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"checked_at": when.isoformat(timespec="seconds"), "results": results}) + "\n")
    return report


def _safe_url(u: str) -> str:
    return u if u.startswith("https://") else ""


def render(results: list[dict], previous: dict[str, str], when: dt.datetime, headline: str) -> tuple[str, str]:
    """Markdown and HTML versions of the report. Retailer text is escaped; only https links are kept."""
    newly = newly_available(results, previous)
    shown = [r for r in results if r["status"] != "not_listed"]
    not_listed = [r["name"] for r in results if r["status"] == "not_listed"]
    stamp = when.strftime("%a %b %d, %Y %I:%M %p")

    md = [f"# {headline}", "", f"Checked {stamp} | {len(results)} places ({scope_text()})", ""]
    if newly:
        md += ["**Back in stock since last check:** " + ", ".join(r["name"] for r in newly), ""]
    md += ["| Status | Store | Miles | Address | Price | Aisle |", "|---|---|---|---|---|---|"]
    md += [f"| {LABEL[r['status']]} | {r['name']} | {miles_text(r)} | {r['address']} | {price_text(r)} | "
           f"{r.get('aisle') or ''} |" for r in shown]
    if not_listed:
        md += ["", f"Not carried at: {', '.join(not_listed)}"]
    md += ["", "Store stock comes from each retailer's own system and can lag the shelf; call before driving over.",
           distance_note(), "", "Also check by hand (no public stock API):"]
    md += [f"- [{n}]({u})" for n, u in MANUAL_LINKS]

    def name_cell(r: dict) -> str:
        name, url = html.escape(r.get("name") or ""), _safe_url(r.get("url") or "")
        return f"<a href='{html.escape(url)}'>{name}</a>" if url else name

    rows = []
    for r in shown:
        cls = "ok" if r["status"] in AVAILABLE else ("bad" if r["status"] == "out" else "muted")
        new = " <b>(new!)</b>" if r in newly else ""
        rows.append(
            f"<tr class='{cls}'><td>{LABEL[r['status']]}{new}</td><td>{name_cell(r)}</td><td>{miles_text(r)}</td>"
            f"<td>{html.escape(r.get('address') or '')}</td><td>{html.escape(r.get('phone') or '')}</td>"
            f"<td>{price_text(r)}</td><td>{html.escape(r.get('aisle') or '')}</td></tr>"
        )
    links = "".join(f"<li><a href='{html.escape(u)}'>{html.escape(n)}</a></li>" for n, u in MANUAL_LINKS)
    back = ("<p class='new'><b>Back in stock since last check:</b> "
            + html.escape(", ".join(r["name"] for r in newly)) + "</p>") if newly else ""
    carried_note = ("<p class='sub'>Not carried at: " + html.escape(", ".join(not_listed)) + "</p>") if not_listed else ""
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(headline)}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{{font-family:system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;color:#222}}
h1{{font-size:1.4rem}} .sub{{color:#666}} table{{border-collapse:collapse;width:100%;margin:1rem 0}}
td,th{{border-bottom:1px solid #ddd;padding:.45rem;text-align:left;font-size:.92rem}}
tr.ok td{{background:#e6f6ea;font-weight:600}} tr.bad td:first-child{{color:#a33}} tr.muted td{{color:#888}}
.new{{background:#fff4c2;padding:.6rem;border-radius:6px}}
</style></head><body>
<h1>{html.escape(headline)}</h1>
<p class="sub">Checked {stamp} &middot; {len(results)} places ({html.escape(scope_text())})</p>
{back}
<table><tr><th>Status</th><th>Store</th><th>Miles</th><th>Address</th><th>Phone</th><th>Price</th><th>Aisle</th></tr>
{''.join(rows)}</table>
{carried_note}
<p class="sub">Store stock comes from each retailer's own system and can lag the shelf. Call before driving over.
{html.escape(distance_note())}</p>
<p>Also check by hand (no public stock API):</p><ul>{links}</ul>
</body></html>"""
    return "\n".join(md), page


def sheet_cell(v):
    """Keep retailer text from ever being read as a spreadsheet formula (=, +, -, @ start a formula)."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def sheet_payload(results: list[dict], headline: str, when: dt.datetime, secret: str) -> dict:
    shown = [r for r in results if r["status"] != "not_listed"]
    avail = [r for r in shown if r["status"] in AVAILABLE]
    rows = [
        [LABEL[r["status"]], r.get("name") or "", r["miles"] if r.get("miles") is not None else "",
         r.get("retailer") or "", r.get("address") or "", r.get("phone") or "", price_text(r),
         r.get("aisle") or "", _safe_url(r.get("url") or "")]
        for r in shown
    ]
    return {
        "secret": secret,
        "checked_at": when.astimezone().isoformat(timespec="seconds"),
        "checked_label": when.strftime("%a %b %d, %Y %I:%M %p"),
        "headline": sheet_cell(headline),
        "note": "Store stock can lag the shelf; call before driving over. " + distance_note()
                + " Walmart: check by hand.",
        "scope": sheet_cell(scope_text()),
        "headers": ["Status", "Store", f"Miles from {center_short()}", "Retailer", "Address", "Phone", "Price",
                    "Aisle", "Link"],
        "rows": [[sheet_cell(v) for v in row] for row in rows],
        "in_stock_count": len(avail),
        "in_stock_at": sheet_cell(", ".join(r["name"] for r in avail)),
        "out_count": sum(r["status"] == "out" for r in shown),
        "error_count": sum(r["status"] == "error" for r in shown),
    }


def update_sheet(results: list[dict], headline: str, when: dt.datetime) -> None:
    """Send the results to the Google Sheet web app (scripts/formula_watch_sheet.gs)."""
    url, secret = config.SHEET_WEBHOOK_URL, config.SHEET_SECRET
    if not (url and secret):
        print("Sheet skipped: set SHEET_WEBHOOK_URL and SHEET_SECRET in .env")
        return
    if not url.startswith("https://script.google.com/"):
        print("Sheet skipped: SHEET_WEBHOOK_URL must be a https://script.google.com/... web app URL", file=sys.stderr)
        return
    try:
        # Apps Script answers with a redirect to the result; follow it to read {"ok": true}
        r = httpx.post(url, json=sheet_payload(results, headline, when, secret), timeout=60, follow_redirects=True)
        r.raise_for_status()
        body = r.json()
    except ValueError:  # Apps Script answers with an HTML error page when the script itself crashed
        print("Sheet update failed: the Apps Script errored. Paste in the latest scripts/formula_watch_sheet.gs "
              "and deploy a new version (Deploy > Manage deployments > edit > New version).", file=sys.stderr)
        return
    except httpx.HTTPError as e:
        # never print the exception itself: it contains the web app URL
        code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        print(f"Sheet update failed ({code}).", file=sys.stderr)
        return
    if body.get("ok"):
        print("Google Sheet updated.")
    else:
        print(f"Sheet update refused: {body.get('error')}", file=sys.stderr)


def notify(title: str, body: str, report: Path) -> None:
    """Windows toast via PowerShell. Text goes in through environment variables, never into the command."""
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$x = $t.GetElementsByTagName('text');"
        "$x.Item(0).AppendChild($t.CreateTextNode($env:FW_TITLE)) > $null;"
        "$x.Item(1).AppendChild($t.CreateTextNode($env:FW_BODY)) > $null;"
        "$n = [Windows.UI.Notifications.ToastNotification]::new($t);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Formula Watch').Show($n)"
    )
    env = {**os.environ, "FW_TITLE": title[:120], "FW_BODY": f"{body[:200]}\nReport: {report}"}
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        log.warning("toast failed")
