"""Turn cached header records into fraud/takeover flags and an accounts-to-update list.

Headers only: subjects, senders and the receiving server's SPF/DKIM/DMARC verdicts. A flag is a reason to look,
not proof; a real alert from a real company (authenticated) means the event really happened, while an alert that
fails authentication is most likely phishing.
"""
import datetime as dt
import re
from collections import Counter, defaultdict

HIGH, MEDIUM, LOW = "high", "medium", "low"
SEV_ORDER = {HIGH: 0, MEDIUM: 1, LOW: 2}
RECENT_DAYS = 730  # alerts older than this are history, not an active problem

FREEMAIL = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "rocketmail.com", "hotmail.com", "outlook.com",
            "live.com", "msn.com", "aol.com", "icloud.com", "me.com", "mac.com", "comcast.net", "protonmail.com",
            "proton.me", "att.net", "sbcglobal.net", "bellsouth.net", "verizon.net", "cox.net", "charter.net",
            "earthlink.net", "mail.com", "gmx.com", "zoho.com", "q.com", "centurylink.net", "frontier.com"}
COMCAST_DOMAINS = {"comcast.net", "comcast.com", "xfinity.com"}
_TWO_LEVEL = {"co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp", "com.br",
              "com.mx", "co.in", "co.za", "com.cn", "com.sg"}

# A security event on some account: someone (you or not) reset a password, signed in, changed recovery info...
SECURITY_RX = re.compile(
    r"password|passcode|sign[- ]?in|log[- ]?in|new device|unrecognized|unusual|suspicious|security (alert|code|"
    r"notice|notification|info)|verification code|verify (your|it'?s) (identity|you|email)|one[- ]time|\b2-?step|"
    r"two[- ]?(factor|step)|\b2fa\b|\bmfa\b|recovery (email|phone|info)|(email|e-mail) (address )?(was |has been )?"
    r"(changed|updated)|account (locked|suspended|disabled|compromised|recovery|access)|access code|confirm your "
    r"(email|identity|account)|authenticat|\blocked\b|suspend|forwarding|settings (were|have been|was) "
    r"(changed|updated)", re.I)
# The subset that changes who controls an account: the strongest takeover evidence when you didn't do it.
CHANGE_RX = re.compile(
    r"password (was |has been )?(reset|changed|updated)|reset your password|password reset|(email|e-mail|phone|"
    r"recovery)[^.]{0,30}(changed|updated|added|removed)|(2-?step|two[- ]?(factor|step)|2fa|mfa)[^.]{0,30}"
    r"(off|disabled|removed|turned)|new (payee|recipient|device|sign[- ]?in|login)|forwarding", re.I)
# Money moving or being spent. This account isn't used for payments, so real ones deserve a look.
MONEY_RX = re.compile(
    r"receipt|payment (received|sent|confirm|failed|declined|scheduled|due|processed|is due|posted)|you (sent|paid|"
    r"received) |order (confirm|#|no\.?|number|shipped|has shipped|placed)|your (order|purchase)|invoice|wire|"
    r"transfer|zelle|venmo|paypal|cash ?app|direct deposit|withdraw|refund|\bcharged?\b|transaction|purchase "
    r"(alert|confirm|approved)|gift ?card|bitcoin|\bbtc\b|crypto|coinbase|payee|card (added|ending|activated|"
    r"declined)|bank account (added|linked|verified)|\bbilling\b|subscription (renew|confirm)|auto-?pay", re.I)
# Signs a sender has (or wants you to make) an account there.
ACCOUNT_RX = re.compile(
    r"welcome|verify your (email|account)|confirm your (email|account|registration)|your account|password|"
    r"statement|sign[- ]?in|log[- ]?in|order|receipt|membership|renew|subscription|appointment|bill|policy|"
    r"claim|payment|reservation|booking|profile", re.I)

_BRANDS = {  # display-name words -> the brand's own registrable domain names (label before .com/.net/...)
    "paypal": ["paypal", "joinhoney"], "amazon": ["amazon"], "apple|icloud": ["apple", "icloud"],
    "xfinity|comcast": ["xfinity", "comcast"], "microsoft|outlook": ["microsoft", "outlook", "office", "live"],
    "netflix": ["netflix"], "chase": ["chase", "jpmorgan", "jpmorganchase"], "wells ?fargo": ["wellsfargo", "wf"],
    "bank ?of ?america": ["bankofamerica", "bofa"], "venmo": ["venmo"], "coinbase": ["coinbase"],
    "usps": ["usps"], "fedex": ["fedex"], "ups": ["ups"], "irs": ["irs"], "geek ?squad": ["bestbuy", "geeksquad"],
    "norton": ["norton", "gen"], "mcafee": ["mcafee"], "docusign": ["docusign", "docusign"],
    "walmart": ["walmart"], "costco": ["costco"], "zelle": ["zellepay", "zelle"], "cash ?app": ["cash", "square"],
    "capital ?one": ["capitalone"], "citi": ["citi", "citibank"],
    "american ?express|amex": ["americanexpress", "aexp", "amex"], "google": ["google"],
    "facebook|meta": ["facebook", "meta", "facebookmail", "instagram"],
}
_BRAND_RX = {re.compile(rf"\b({k})\b", re.I): v for k, v in _BRANDS.items()}

_CATEGORIES = [  # (category, priority, regex over org domain + sender names)
    ("Bank / money", HIGH, r"bank|chase|wellsfargo|capitalone|citi|amex|americanexpress|discover|paypal|venmo|"
                           r"zelle|schwab|fidelity|vanguard|etrade|robinhood|coinbase|credit|loan|mortgage|"
                           r"usaa|navyfed|ally|sofi|synchrony|experian|equifax|transunion|creditkarma|cash\.app|"
                           r"square|stripe|intuit|turbotax|hrblock"),
    ("Government", HIGH, r"\.gov$|\.mil$|ssa\b|irs\b|dmv|state\.\w\w\.us"),
    ("Insurance", HIGH, r"insur|geico|progressive|statefarm|allstate|libertymutual|farmers|usaa|aetna|cigna|"
                        r"anthem|humana|unitedhealth|uhc|bcbs|bluecross|kaiser"),
    ("Health", HIGH, r"health|medical|clinic|hospital|pharm|cvs|walgreens|mychart|dental|vision|lab ?corp|"
                     r"questdiagnostics|patient"),
    ("Utilities / phone", HIGH, r"xcel|energy|electric|water|utility|verizon|t-?mobile|att\.|sprint|comcast|"
                                r"xfinity|spectrum|centurylink|lumen"),
    ("Work / school", MEDIUM, r"\.edu$|payroll|adp\b|workday|paychex|gusto|indeed|linkedin"),
    ("Shopping", MEDIUM, r"amazon|ebay|target|walmart|bestbuy|costco|etsy|kroger|kingsoopers|homedepot|lowes|"
                         r"apple|shop|store"),
    ("Social / apps", MEDIUM, r"facebook|instagram|twitter|x\.com|reddit|nextdoor|pinterest|tiktok|snapchat|"
                              r"google|microsoft|dropbox|netflix|spotify|hulu|disney|youtube|zoom"),
    ("Travel", MEDIUM, r"airline|united\.com|delta|southwest|aa\.com|frontier|expedia|booking|airbnb|hotel|"
                       r"marriott|hilton|uber|lyft"),
]
_CATEGORIES = [(c, p, re.compile(rx, re.I)) for c, p, rx in _CATEGORIES]


def org_domain(domain: str) -> str:
    parts = [p for p in (domain or "").lower().strip(".").split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def verified(rec: dict) -> str:
    """'yes' (DMARC pass or DKIM pass for the sender's own domain), 'no' (checked, failed), 'unknown' (no result)."""
    auth = rec.get("auth") or {}
    if not auth.get("has_auth"):
        return "unknown"
    if auth.get("dmarc") == "pass":
        return "yes"
    org = org_domain(rec.get("from_domain", ""))
    if any(r == "pass" and d and org_domain(d) == org for r, d in auth.get("dkim", [])):
        return "yes"
    return "no"


def _parse_date(s: str):
    try:
        d = dt.datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def _recent(rec, now) -> bool:
    d = _parse_date(rec.get("date", ""))
    return bool(d and (now - d).days <= RECENT_DAYS)


def _spoof_reason(rec: dict, me: str) -> str:
    """Why this looks forged or impersonating, or '' if it doesn't."""
    v = verified(rec)
    auth = rec.get("auth") or {}
    org = org_domain(rec["from_domain"])
    if me and rec["from_addr"] == me and rec["role"] not in ("sent", "drafts"):
        if v != "yes":
            return ("Claims to be from your own address but didn't pass authentication. This is the classic "
                    "'I hacked your account' extortion scam: it doesn't mean anyone has your password.")
    if auth.get("dmarc") == "fail":
        return f"Failed DMARC: the sender domain {rec['from_domain']} did not send this."
    for rx, okay in _BRAND_RX.items():
        if rx.search(rec["from_name"] or "") and org.split(".")[0] not in okay:
            return f"Name says '{rx.search(rec['from_name']).group(1)}' but it came from {rec['from_domain']}."
    rt = rec.get("reply_to") or ""
    rt_dom = rt.rsplit("@", 1)[-1] if "@" in rt else ""
    if (rt_dom and org_domain(rt_dom) != org and rt_dom in FREEMAIL and rec["from_domain"] not in FREEMAIL
            and v != "yes"):
        return f"Replies go to a personal mailbox ({rt}), not to {rec['from_domain']}."
    if auth.get("spf") in ("fail", "softfail") and v == "no":
        return f"Failed SPF and has no valid DKIM signature for {rec['from_domain']}."
    return ""


def _flag(rec, severity, kind, reason):
    return {"severity": severity, "kind": kind, "reason": reason, "date": rec.get("date", ""),
            "folder": rec.get("folder", ""), "from": rec.get("from_addr", ""), "from_name": rec.get("from_name", ""),
            "subject": rec.get("subject", ""), "verified": verified(rec), "key": (rec.get("folder"), rec.get("uid"))}


def find_flags(records: list[dict], me: str, now: dt.datetime | None = None) -> list[dict]:
    now = now or dt.datetime.now(dt.timezone.utc)
    me = (me or "").lower()
    flags, self_spoofs = [], []
    sent_per_day = Counter()
    for rec in records:
        role, subj = rec["role"], rec.get("subject", "")
        if role == "drafts":
            continue
        if role == "sent":
            d = (rec.get("date") or "")[:10]
            sent_per_day[d] += 1
            if len(rec.get("to", [])) >= 10:
                flags.append(_flag(rec, MEDIUM, "Sent mail",
                                   f"Sent from your account to {len(rec['to'])} people at once. Spam blasts to your "
                                   f"contacts are a common sign of a hijacked mailbox. Did you send this?"))
            elif MONEY_RX.search(subj) or re.search(r"urgent|gift ?card|help|stuck|wire|favor", subj, re.I):
                flags.append(_flag(rec, LOW, "Sent mail", "Sent from your account and mentions money or a request. "
                                                         "Did you send this?"))
            continue

        if not _recent(rec, now):
            continue  # older than two years: history, not an active problem
        v = verified(rec)
        spoof = _spoof_reason(rec, me)
        is_sec = bool(SECURITY_RX.search(subj))
        is_money = bool(MONEY_RX.search(subj))

        if spoof:
            if me and rec["from_addr"] == me:
                self_spoofs.append(rec)
            elif is_sec or is_money:  # forged mail about logins or money is the phishing worth knowing about
                flags.append(_flag(rec, MEDIUM, "Phishing / spoofed", spoof + " It's about a login or money, the "
                                   "usual bait. Don't click its links or reply."))
            continue
        if role == "junk" or v == "no" or rec.get("list_unsubscribe"):
            continue  # spam, unauthenticated, or bulk/marketing mail: not a real alert or transaction

        org = org_domain(rec["from_domain"])
        if is_sec:
            change = bool(CHANGE_RX.search(subj))
            if org in COMCAST_DOMAINS:
                sev, why = HIGH, ("Xfinity/Comcast account security email. If you didn't make this change, someone "
                                  "may be in this mailbox.")
            elif role == "trash":
                sev, why = HIGH, ("Security alert found in Trash. Attackers delete these so you don't see them. "
                                  "Did you delete it?")
            elif change:
                sev, why = HIGH, ("An account tied to this address had its password, email, 2-step or payee "
                                  "settings changed. Was it you?")
            else:
                sev, why = MEDIUM, "Sign-in or verification alert. Was it you?"
            if v == "unknown":
                sev = MEDIUM if sev == HIGH else LOW
                why += " (No authentication result on this message, so it could also be phishing.)"
            flags.append(_flag(rec, sev, "Account security", why))
            continue
        if is_money and v == "yes" and org not in COMCAST_DOMAINS:  # Comcast mail here is your own bill
            flags.append(_flag(rec, MEDIUM, "Money", "A real, authenticated payment or order email sent to an "
                               "address you don't use for payments. Confirm it was you."))
    if self_spoofs:
        last = max(self_spoofs, key=lambda r: r.get("date", ""))
        f = _flag(last, LOW, "Phishing / spoofed",
                  f"{len(self_spoofs)} forged messages 'from' your own address in the last two years. This is the "
                  "'I hacked your account' extortion scam; it doesn't mean anyone has your password. Delete them.")
        f["subject"] = f"(latest of {len(self_spoofs)}) " + last.get("subject", "")
        flags.append(f)
    for day, n in sent_per_day.items():
        if day and n >= 25:
            flags.append({"severity": HIGH, "kind": "Sent mail", "reason": f"{n} messages sent from your account on "
                          f"one day. Bursts like this usually mean a hijacked mailbox sending spam.",
                          "date": day, "folder": "Sent", "from": me, "from_name": "", "subject": "",
                          "verified": "", "key": ("sent-burst", day)})
    flags = _group_by_sender(flags)
    flags.sort(key=lambda f: (SEV_ORDER[f["severity"]], _neg_date(f["date"])))
    return flags


def _group_by_sender(flags: list[dict]) -> list[dict]:
    """One row per company for money and routine sign-in alerts (a store's 40 receipts are one thing to check).
    High flags stay one row each: every one of those is worth a look on its own."""
    keep, groups = [], defaultdict(list)
    for f in flags:
        if f["severity"] != HIGH and f["kind"] in ("Money", "Account security") and f["from"]:
            groups[(f["kind"], f["severity"], org_domain(f["from"].rsplit("@", 1)[-1]))].append(f)
        else:
            keep.append(f)
    for (_kind, _sev, org), fs in groups.items():
        fs.sort(key=lambda f: f["date"], reverse=True)
        top = dict(fs[0])
        if len(fs) > 1:
            first = fs[-1]["date"][:10]
            top["subject"] = f"(latest of {len(fs)}) {top['subject']}"
            top["reason"] = f"{len(fs)} emails from {org} since {first}. " + top["reason"]
        top["count"] = len(fs)
        top["key"] = (_kind, _sev, org)  # stable across rescans, unlike the latest message's uid
        keep.append(top)
    return keep


def _neg_date(s):
    d = _parse_date(s) if s and len(s) > 10 else _parse_date(s + "T00:00:00+00:00") if s else None
    return -(d.timestamp()) if d else 0


def _category(org: str, names: list[str]):
    hay = " ".join([org] + names)
    for cat, prio, rx in _CATEGORIES:
        if rx.search(hay):
            return cat, prio
    return "Other", LOW


def _is_transactional(rec) -> bool:
    """Mail a company sends because you have an account there (not marketing, not spam)."""
    return (verified(rec) != "no" and not rec.get("list_unsubscribe")
            and bool(ACCOUNT_RX.search(rec.get("subject", "")) or SECURITY_RX.search(rec.get("subject", ""))))


def build_accounts(records: list[dict], me: str, now: dt.datetime | None = None):
    """(accounts to update, people to tell, mailing lists).

    An account needs proof of a relationship: a non-marketing account email (welcome, statement, receipt, password,
    bill...) or a domain you've written to yourself. Busy bulk senders go to mailing lists; the rest is dropped.
    Forged or unauthenticated mail never counts.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    me = (me or "").lower()
    groups = defaultdict(list)
    wrote_to = set()
    people = defaultdict(lambda: {"received": 0, "sent_to": 0, "last": "", "name": ""})
    for rec in records:
        if rec["role"] in ("junk", "drafts"):
            continue
        if rec["role"] == "sent":
            for a in rec.get("to", []):
                if a == me or "@" not in a:
                    continue
                dom = a.rsplit("@", 1)[1]
                if dom in FREEMAIL:
                    p = people[a]
                    p["sent_to"] += 1
                    p["last"] = max(p["last"], rec.get("date", ""))
                else:
                    wrote_to.add(org_domain(dom))
            continue
        if not rec["from_addr"] or rec["from_addr"] == me or _spoof_reason(rec, me) or verified(rec) == "no":
            continue
        if rec["from_domain"] in FREEMAIL:
            if not rec.get("list_unsubscribe"):
                p = people[rec["from_addr"]]
                p["received"] += 1
                p["last"] = max(p["last"], rec.get("date", ""))
                p["name"] = p["name"] or rec.get("from_name", "")
            continue
        groups[org_domain(rec["from_domain"])].append(rec)

    accounts, lists = [], []
    for org, recs in groups.items():
        names = [r["from_name"] for r in recs if r["from_name"]]
        name = Counter(names).most_common(1)[0][0] if names else org
        dates = sorted(r["date"] for r in recs if r.get("date"))
        txn = [r for r in recs if _is_transactional(r)]
        if not txn and org not in wrote_to:
            recent = sum(1 for r in recs if verified(r) == "yes" and _recent(r, now))
            if recent >= 3:
                lists.append({"name": name, "domain": org, "recent": recent, "messages": len(recs),
                              "last_seen": dates[-1][:10] if dates else ""})
            continue
        cat, prio = _category(org, names)
        security = sum(1 for r in txn if SECURITY_RX.search(r.get("subject", "")))
        if security:
            prio, why = HIGH, "Sends password or sign-in mail here: this address can reset your login"
        elif prio == HIGH:
            why = f"{cat}: losing access here is costly"
        elif org in wrote_to:
            prio, why = MEDIUM, "You've emailed them from this address"
        else:
            prio, why = MEDIUM, "Account emails (receipts, statements, welcome...)"
        if dates and not _recent({"date": dates[-1]}, now) and prio != HIGH:
            prio, why = LOW, why + "; nothing in two years"
        subjects = []
        for r in sorted(txn or recs, key=lambda r: r.get("date", ""), reverse=True):
            if r["subject"] and r["subject"] not in subjects:
                subjects.append(r["subject"])
            if len(subjects) == 3:
                break
        accounts.append({
            "priority": prio, "why": why, "category": cat, "domain": org, "name": name,
            "messages": len(recs), "first_seen": dates[0][:10] if dates else "",
            "last_seen": dates[-1][:10] if dates else "",
            "verified": "yes" if any(verified(r) == "yes" for r in recs) else "unknown", "examples": subjects,
        })
    accounts.sort(key=lambda a: (SEV_ORDER[a["priority"]], -int(a["last_seen"][:4] or 0),
                                 -a["messages"]))
    lists.sort(key=lambda m: -m["recent"])

    ppl = [{"address": a, "name": p["name"], "received": p["received"], "sent_to": p["sent_to"],
            "last": p["last"][:10]} for a, p in people.items() if p["sent_to"] or p["received"] >= 2]
    ppl.sort(key=lambda p: (-p["sent_to"], -p["received"]))
    return accounts, ppl, lists


def summarize(records, flags, accounts, people, lists=()) -> dict:
    roles = Counter(r["role"] for r in records)
    return {"messages": len(records), "folders": len({r["folder"] for r in records}), "by_role": dict(roles),
            "flags": Counter(f["severity"] for f in flags), "accounts": len(accounts),
            "accounts_high": sum(1 for a in accounts if a["priority"] == HIGH), "people": len(people), "lists": len(lists),
            "unauthenticated": sum(1 for r in records if verified(r) == "unknown")}


def newest_list_messages(records: list[dict], lists: list[dict]) -> dict[str, tuple[str, int]]:
    """{list domain: (folder, uid)} of each mailing list's newest authenticated message with an unsubscribe header."""
    want = {m["domain"] for m in lists}
    best = {}
    for r in records:
        if not r.get("list_unsubscribe") or r["role"] in ("sent", "drafts", "junk") or verified(r) != "yes":
            continue
        org = org_domain(r["from_domain"])
        if org in want and (org not in best or r.get("date", "") > best[org].get("date", "")):
            best[org] = r
    return {d: (r["folder"], r["uid"]) for d, r in best.items()}
