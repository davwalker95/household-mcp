import datetime as dt

from modules.mail_audit import analyze, fetch, report

ME = "me@comcast.net"
NOW = dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc)
PASS = "mx.comcast.net; spf=pass smtp.mailfrom={d}; dkim=pass header.d={d}; dmarc=pass header.from={d}"
FAIL = "mx.comcast.net; spf=fail smtp.mailfrom={d}; dkim=none; dmarc=fail header.from={d}"


def hdr(frm, subject, *, date="Mon, 07 Dec 2026 10:00:00 -0700", auth=None, to=ME, extra=""):
    d = frm.split("@")[-1].strip(">")
    a = f"Authentication-Results: {(auth or PASS).format(d=d)}\r\n" if auth != "" else ""
    return (f"From: {frm}\r\nTo: {to}\r\nSubject: {subject}\r\nDate: {date}\r\n{a}{extra}\r\n").encode()


def rec(frm, subject, folder="INBOX", role="inbox", uid=[0], **kw):
    uid[0] += 1
    return fetch.record_from_headers(hdr(frm, subject, **kw), folder=folder, role=role, uid=uid[0])


# ---- parsing -----------------------------------------------------------------------------------------------

def test_parse_list_roles_and_literals():
    data = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "Sent Items"',
            b'(\\Noselect) "/" "[Gmail]"', b'(\\HasNoChildren) "/" Trash', b'(\\HasNoChildren) "/" "Spam"',
            (b'(\\HasNoChildren) "/" {11}', b'Old & Stuff'), b'(\\HasNoChildren) "/" "Bills &AOk-t&AOk-"']
    got = {f["name"]: f["role"] for f in fetch.parse_list(data)}
    assert got == {"INBOX": "inbox", "Sent Items": "sent", "Trash": "trash", "Spam": "junk", "Old & Stuff": "other",
                   "Bills été": "other"}


def test_record_from_headers_reads_auth_and_addresses():
    r = rec('"PayPal" <service@paypal.com>', "=?utf-8?q?Receipt_for_your_payment?=",
            extra="Reply-To: help@paypal.com\r\nList-Unsubscribe: <mailto:x@paypal.com>\r\n")
    assert r["from_addr"] == "service@paypal.com" and r["from_name"] == "PayPal"
    assert r["subject"] == "Receipt for your payment"
    assert r["date"].startswith("2026-12-07T17:00")
    assert r["auth"]["dmarc"] == "pass" and r["auth"]["dkim"] == [("pass", "paypal.com")]
    assert r["list_unsubscribe"] and analyze.verified(r) == "yes"


def test_garbage_headers_do_not_crash():
    r = fetch.record_from_headers(b"From: <<<\r\nDate: not a date\r\nSubject: \xff\xfe\r\n\r\n", folder="INBOX",
                                  role="inbox", uid=1)
    assert r["from_addr"] == "" and r["date"] == ""


def test_parse_fetch_handles_uid_after_literal():
    resp = [(b'1 (RFC822.SIZE 900 INTERNALDATE "07-Dec-2026 10:00:00 -0700" BODY[HEADER.FIELDS (FROM)] {20}',
             b"From: a@b.com\r\n\r\n"), b" UID 42)"]
    [(uid, size, idate, h)] = fetch._parse_fetch(resp)
    assert (uid, size) == (42, 900) and idate.startswith("2026-12-07T17:00") and h.startswith(b"From")


# ---- flags -------------------------------------------------------------------------------------------------

def kinds(flags):
    return {(f["kind"], f["severity"], f["subject"]) for f in flags}


def test_real_password_change_is_high_and_old_one_is_dropped():
    recs = [rec("no-reply@accounts.google.com", "Your password was changed"),
            rec("no-reply@accounts.google.com", "Your password was changed", date="Mon, 07 Dec 2020 10:00:00 -0700")]
    sev = sorted(f["severity"] for f in analyze.find_flags(recs, ME, NOW))
    assert sev == ["high"]


def test_phishing_brand_mismatch_and_dmarc_fail():
    recs = [rec('"PayPal Support" <alert@secure-pp-login.ru>', "Unusual sign-in activity"),
            rec("billing@netflix.com", "Payment declined", auth=FAIL)]
    flags = analyze.find_flags(recs, ME, NOW)
    assert all(f["kind"] == "Phishing / spoofed" and f["severity"] == "medium" for f in flags) and len(flags) == 2
    assert "secure-pp-login.ru" in flags[0]["reason"] or "secure-pp-login.ru" in flags[1]["reason"]


def test_self_sent_extortion_scams_collapse_to_one_line():
    recs = [rec(ME, "I have access to your device", auth=FAIL) for _ in range(5)]
    [f] = analyze.find_flags(recs, ME, NOW)
    assert f["kind"] == "Phishing / spoofed" and "extortion" in f["reason"] and "5 forged" in f["reason"]


def test_marketing_and_unauthenticated_alerts_are_not_flagged():
    recs = [rec("deals@norton.com", "Security alert: renew now", extra="List-Unsubscribe: <x>\r\n"),
            rec("x@random-shop.biz", "Weekly deals", auth="mx.comcast.net; spf=fail; dkim=fail"),
            rec("billing@shop.com", "Your receipt", extra="List-Unsubscribe: <x>\r\n")]
    assert analyze.find_flags(recs, ME, NOW) == []


def test_money_flags_skip_marketing_and_own_xfinity_bill():
    recs = [rec("auto-confirm@amazon.com", "Your Amazon.com order #112-555 has shipped"),
            rec("deals@target.com", "Your order of savings awaits", extra="List-Unsubscribe: <x>\r\n"),
            rec("online.communications@alerts.comcast.net", "Your bill is ready - payment due"),
            rec("venmo@venmo.com", "You paid Alex $400.00")]
    got = {(f["kind"], f["subject"]) for f in analyze.find_flags(recs, ME, NOW)}
    assert got == {("Money", "Your Amazon.com order #112-555 has shipped"), ("Money", "You paid Alex $400.00")}


def test_security_alert_in_trash_and_xfinity_settings_change():
    recs = [rec("alerts@chase.com", "New sign-in to your account", folder="Trash", role="trash"),
            rec("online.communications@alerts.comcast.net", "Your email forwarding settings were updated")]
    flags = analyze.find_flags(recs, ME, NOW)
    assert [f["severity"] for f in flags] == ["high", "high"]
    assert any("Trash" in f["reason"] for f in flags) and any("Xfinity" in f["reason"] for f in flags)


def test_junk_is_quiet_unless_it_is_bait():
    recs = [rec("x@spam.biz", "Hot singles", folder="Spam", role="junk", auth=FAIL),
            rec('"Apple" <id@apple-verify.co>', "Your Apple ID was locked", folder="Spam", role="junk")]
    [f] = analyze.find_flags(recs, ME, NOW)
    assert f["severity"] == "medium" and "apple-verify.co" in f["reason"]


def test_sent_mail_blast_and_burst():
    many = [f"p{i}@gmail.com" for i in range(12)]
    recs = [rec(ME, "Check this out", folder="Sent", role="sent", to=", ".join(many))]
    recs += [rec(ME, "hi", folder="Sent", role="sent", to="a@gmail.com") for _ in range(25)]
    flags = analyze.find_flags(recs, ME, NOW)
    assert ("Sent mail", "medium", "Check this out") in kinds(flags)
    assert any(f["severity"] == "high" and "26 messages" in f["reason"] for f in flags)


# ---- accounts ----------------------------------------------------------------------------------------------

def test_accounts_rank_and_exclude_forgeries():
    recs = [rec('"Chase" <no.reply@alerts.chase.com>', "Your statement is ready"),
            rec("news@shop.example.com", "Big sale", extra="List-Unsubscribe: <x>\r\n"),
            rec("hello@spotify.com", "Welcome to Spotify"),
            rec("no-reply@accounts.google.com", "Security alert"),
            rec('"Chase" <x@chase-secure.top>', "Verify your account", auth=FAIL),
            rec("friend@gmail.com", "lunch?"), rec("friend@gmail.com", "re: lunch"),
            rec("once@yahoo.com", "hi"),
            rec(ME, "dinner", folder="Sent", role="sent", to="mom@aol.com"),
            rec(ME, "question", folder="Sent", role="sent", to="agent@myrealtor.com"),
            rec("agent@myrealtor.com", "re: question")]
    recs += [rec("news@daily.example.org", f"Issue {i}", extra="List-Unsubscribe: <x>\r\n") for i in range(3)]
    accounts, people, lists = analyze.build_accounts(recs, ME, NOW)
    by = {a["domain"]: a for a in accounts}
    assert "chase-secure.top" not in by
    assert by["chase.com"]["priority"] == "high" and by["chase.com"]["category"] == "Bank / money"
    assert by["google.com"]["priority"] == "high" and "reset" in by["google.com"]["why"]
    assert by["spotify.com"]["priority"] == "medium"
    assert "example.com" not in by and by["myrealtor.com"]["why"].startswith("You've emailed")
    assert [m["domain"] for m in lists] == ["example.org"] and lists[0]["recent"] == 3
    assert [a["domain"] for a in accounts][:2] in (["chase.com", "google.com"], ["google.com", "chase.com"])
    assert {p["address"] for p in people} == {"friend@gmail.com", "mom@aol.com"}


def test_org_domain():
    assert analyze.org_domain("alerts.chase.com") == "chase.com"
    assert analyze.org_domain("mail.bbc.co.uk") == "bbc.co.uk"


# ---- download + report -------------------------------------------------------------------------------------

class FakeImap:
    def __init__(self, folders):
        self.folders, self.cur, self.fetches = folders, None, []

    def list(self):
        return "OK", [f'(\\HasNoChildren) "/" "{n}"'.encode() for n in self.folders]

    def select(self, name, readonly=False):
        assert readonly, "audit must never open a folder read-write"
        self.cur = name.strip('"')
        return "OK", [b"1"]

    def response(self, code):
        return code, [b"777"]

    def uid(self, cmd, *args):
        msgs = self.folders[self.cur]
        if cmd == "SEARCH":
            return "OK", [" ".join(str(u) for u in msgs).encode()]
        assert "PEEK" in args[1], "must not mark messages read"
        uids = [int(u) for u in args[0].split(",")]
        self.fetches.append(uids)
        return "OK", [(f"{u} (UID {u} RFC822.SIZE 10 BODY[HEADER.FIELDS] {{1}}".encode(), msgs[u]) for u in uids] + [
            b")"]


def test_download_caches_and_only_fetches_new(tmp_path):
    imap = FakeImap({"INBOX": {1: hdr("a@x.com", "one"), 2: hdr("b@y.com", "two")},
                     "Sent": {5: hdr(ME, "hi", to="c@gmail.com")}})
    recs = fetch.download(imap, tmp_path, log=lambda *_: None)
    assert len(recs) == 3 and {r["role"] for r in recs} == {"inbox", "sent"}
    imap.folders["INBOX"][3] = hdr("c@z.com", "three")
    imap.fetches.clear()
    recs = fetch.download(imap, tmp_path, log=lambda *_: None)
    assert imap.fetches == [[3]] and len(recs) == 4
    assert len(fetch.load_cache(tmp_path)) == 4


def test_report_escapes_and_csv_is_excel_safe(tmp_path):
    recs = [rec('"<script>x</script>" <a@evil.ru>', "=HYPERLINK(\"http://evil\") Your PayPal login",
                auth=FAIL)]
    flags = analyze.find_flags(recs, ME, NOW)
    accounts, people, lists = analyze.build_accounts(recs, ME, NOW)
    page = report.render(analyze.summarize(recs, flags, accounts, people, lists), flags, accounts, people, [], ME,
                         NOW, lists)
    assert "<script>x" not in page and "&lt;script&gt;" in page
    assert page.count('class="rv"') == len(flags) + len(accounts) + len(people) + len(lists)
    assert "localStorage" in page and "Hide reviewed rows" in page
    assert page.count('<details class="sec"') == 6 and "Collapse all" in page
    report.save(tmp_path, page, flags, accounts, people)
    assert "'=HYPERLINK" in (tmp_path / "flags.csv").read_text(encoding="utf-8-sig")


def test_workbook_tabs_status_and_no_formulas(tmp_path):
    from openpyxl import load_workbook
    recs = [rec('"PayPal" <a@evil.ru>', '=HYPERLINK("http://evil","x") PayPal login', auth=FAIL),
            rec("no.reply@alerts.chase.com", "Your statement is ready"),
            rec(ME, "dinner", folder="Sent", role="sent", to="mom@aol.com")]
    flags = analyze.find_flags(recs, ME, NOW)
    accounts, people, lists = analyze.build_accounts(recs, ME, NOW)
    path = report.save_workbook(tmp_path, analyze.summarize(recs, flags, accounts, people), flags, accounts, people,
                                ME, NOW, lists)
    wb = load_workbook(path)
    assert wb.sheetnames == ["Read me", "Flags", "Accounts to update", "People", "Mailing lists"]
    fl = wb["Flags"]
    assert [c.value for c in fl[1]][:3] == ["Reviewed", "Status", "Severity"]
    assert fl["A2"].value is False and fl["B2"].value == "To do"
    assert fl.conditional_formatting  # checked rows grey out
    subj = [c for c in fl[2] if isinstance(c.value, str) and "HYPERLINK" in c.value][0]
    assert subj.data_type == "s"
    assert wb["Accounts to update"]["E2"].value == "chase.com"
    assert wb["People"]["D2"].value == "mom@aol.com"
    assert fl.data_validations.dataValidation[0].sqref is not None


def test_money_receipts_group_into_one_row_per_company():
    recs = [rec("auto-confirm@amazon.com", f"Your Amazon.com order #{i} has shipped") for i in range(4)]
    recs.append(rec("no-reply@accounts.google.com", "Your password was changed"))
    flags = analyze.find_flags(recs, ME, NOW)
    money = [f for f in flags if f["kind"] == "Money"]
    assert len(money) == 1 and money[0]["count"] == 4 and money[0]["subject"].startswith("(latest of 4)")
    assert [f["severity"] for f in flags if f["kind"] == "Account security"] == ["high"]


def test_grouped_flag_ids_survive_new_mail():
    recs = [rec("auto-confirm@amazon.com", f"Your Amazon.com order #{i} has shipped") for i in range(2)]
    first = report.flag_id(analyze.find_flags(recs, ME, NOW)[0])
    recs.append(rec("auto-confirm@amazon.com", "Your Amazon.com order #9 has shipped"))
    assert report.flag_id(analyze.find_flags(recs, ME, NOW)[0]) == first


# ---- unsubscribe links -------------------------------------------------------------------------------------

def test_parse_list_unsubscribe_keeps_only_safe_targets():
    got = fetch.parse_list_unsubscribe("<mailto:u@list.example.com?subject=unsub>, <https://example.com/u?t=1>",
                                       "List-Unsubscribe=One-Click")
    assert got == {"url": "https://example.com/u?t=1", "mailto": "mailto:u@list.example.com?subject=unsub",
                   "one_click": True}
    assert fetch.parse_list_unsubscribe("<javascript:alert(1)>, <data:text/html,x>") == \
        {"url": "", "mailto": "", "one_click": False}
    assert report._safe_url('https://x.com/"><script>') == ""


def test_unsubscribe_links_fetched_for_newest_list_message(tmp_path):
    unsub = "List-Unsubscribe: <https://news.example.org/u/{n}>\r\nList-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n"
    old = hdr("news@daily.example.org", "Issue 1", date="Mon, 07 Dec 2026 10:00:00 -0700", extra=unsub.format(n=1))
    new = hdr("news@daily.example.org", "Issue 2", date="Tue, 08 Dec 2026 10:00:00 -0700", extra=unsub.format(n=2))
    third = hdr("news@daily.example.org", "Issue 0", date="Sun, 06 Dec 2026 10:00:00 -0700", extra=unsub.format(n=0))
    imap = FakeImap({"INBOX": {1: old, 2: new, 3: third}})
    recs = fetch.download(imap, tmp_path / "cache", log=lambda *_: None)
    _, _, lists = analyze.build_accounts(recs, ME, NOW)
    wanted = analyze.newest_list_messages(recs, lists)
    assert wanted == {"example.org": ("INBOX", 2)}
    imap.fetches.clear()
    links = fetch.fetch_unsubscribe(imap, wanted, tmp_path / "unsub.json", log=lambda *_: None)
    assert links["example.org"] == {"uid": 2, "url": "https://news.example.org/u/2", "mailto": "", "one_click": True}
    imap.fetches.clear()
    fetch.fetch_unsubscribe(imap, wanted, tmp_path / "unsub.json", log=lambda *_: None)
    assert imap.fetches == []  # cached

    lists[0].update(links["example.org"])
    page = report.render(analyze.summarize(recs, [], [], [], lists), [], [], [], [], ME, NOW, lists)
    assert 'href="https://news.example.org/u/2"' in page and 'rel="noopener noreferrer"' in page
    assert 'data-k="unsub:example.org"' in page and 'href="https://example.org"' in page
