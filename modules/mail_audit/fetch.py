"""Read-only IMAP header download with a per-folder cache.

Only headers are fetched (BODY.PEEK, so nothing is marked read) and every folder is opened with EXAMINE
(select(readonly=True)), so the mailbox is never changed.
"""
import base64
import datetime as dt
import imaplib
import json
import re
from collections import defaultdict
from email import policy
from email.parser import BytesHeaderParser
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

HEADER_FIELDS = ("FROM TO CC REPLY-TO RETURN-PATH SUBJECT DATE MESSAGE-ID AUTHENTICATION-RESULTS "
                 "LIST-UNSUBSCRIBE")
CHUNK = 500
SAVE_EVERY = 10  # chunks between cache writes (a 100k-message folder makes a big file)
# A big mailbox answers UID SEARCH ALL with one multi-megabyte line; imaplib's default cap is 1 MB.
imaplib._MAXLINE = 100_000_000
CACHE_VERSION = 1

_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\) (?P<delim>"(?:[^"\\]|\\.)*"|NIL) (?P<name>.*)$')
_ROLE_FLAGS = {"\\sent": "sent", "\\trash": "trash", "\\junk": "junk", "\\drafts": "drafts", "\\archive": "archive"}
_ROLE_NAMES = [("sent", re.compile(r"^(sent|sent items|sent mail|sent messages)$", re.I)),
               ("trash", re.compile(r"^(trash|deleted|deleted items|deleted messages|bin)$", re.I)),
               ("junk", re.compile(r"^(spam|junk|junk e-?mail|bulk|bulk mail)$", re.I)),
               ("drafts", re.compile(r"^drafts?$", re.I))]


# ---- folder list --------------------------------------------------------------------------------------------

def _mutf7_decode(s: str) -> str:
    """IMAP modified UTF-7 folder name -> readable text (display only; the raw name is used to open it)."""
    def dec(m):
        b = m.group(1)
        if not b:
            return "&"
        b = b.replace(",", "/") + "=" * (-len(b) % 4)
        try:
            return base64.b64decode(b).decode("utf-16-be")
        except Exception:
            return m.group(0)
    return re.sub(r"&([A-Za-z0-9+,]*)-", dec, s)


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] == '"':
        s = re.sub(r'\\(.)', r'\1', s[1:-1])
    return s


def folder_role(name: str, flags: str) -> str:
    low = flags.lower()
    for flag, role in _ROLE_FLAGS.items():
        if flag in low:
            return role
    leaf = re.split(r"[/.]", name)[-1]
    if name.upper() == "INBOX":
        return "inbox"
    for role, rx in _ROLE_NAMES:
        if rx.match(leaf):
            return role
    return "other"


def parse_list(data: list) -> list[dict]:
    """imaplib LIST response -> [{raw, name, role}], skipping folders that can't be opened."""
    out = []
    for item in data:
        if item is None:
            continue
        if isinstance(item, tuple):  # name sent as a literal: (b'(...) "/" {12}', b'Folder name')
            line = item[0].decode("utf-8", "replace")
            raw = item[1].decode("utf-8", "replace")
            m = _LIST_RE.match(re.sub(r"\{\d+\}$", "x", line))
        else:
            line = item.decode("utf-8", "replace")
            m = _LIST_RE.match(line)
            raw = _unquote(m.group("name")) if m else ""
        if not m or "\\noselect" in m.group("flags").lower() or "\\nonexistent" in m.group("flags").lower():
            continue
        out.append({"raw": raw, "name": _mutf7_decode(raw), "role": folder_role(raw, m.group("flags"))})
    return out


def _quote(raw: str) -> str:
    return '"' + raw.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ---- header parsing -----------------------------------------------------------------------------------------

def _addr_list(value) -> list[tuple[str, str]]:
    if not value:
        return []
    try:
        return [(n.strip(), a.strip().lower()) for n, a in getaddresses([str(value)]) if a and "@" in a]
    except Exception:
        return []


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].strip(">. ").lower() if "@" in addr else ""


def parse_auth_results(value: str) -> dict:
    """Topmost Authentication-Results header (added by Comcast's own server) -> spf/dkim/dmarc verdicts."""
    v = value or ""
    spf = re.search(r"\bspf=(\w+)", v, re.I)
    dmarc = re.search(r"\bdmarc=(\w+)", v, re.I)
    dkim = [(r.lower(), d.lower().lstrip("@").split("@")[-1])
            for r, d in re.findall(r"\bdkim=(\w+)[^;]*?header\.[di]=([\w.@-]+)", v, re.I)]
    if not dkim and re.search(r"\bdkim=(\w+)", v, re.I):
        dkim = [(re.search(r"\bdkim=(\w+)", v, re.I).group(1).lower(), "")]
    return {"spf": spf.group(1).lower() if spf else "", "dmarc": dmarc.group(1).lower() if dmarc else "",
            "dkim": dkim, "has_auth": bool(v.strip())}


def _safe_get(msg, name):
    try:
        return msg.get(name)
    except Exception:
        return None


def record_from_headers(hdr: bytes, *, folder: str, role: str, uid: int, size: int = 0,
                        internaldate: str = "") -> dict:
    msg = BytesHeaderParser(policy=policy.default).parsebytes(hdr)
    frm = _addr_list(_safe_get(msg, "from"))
    from_name, from_addr = frm[0] if frm else ("", "")
    reply = _addr_list(_safe_get(msg, "reply-to"))
    rpath = _addr_list(_safe_get(msg, "return-path"))
    to = [a for _, a in _addr_list(_safe_get(msg, "to")) + _addr_list(_safe_get(msg, "cc"))]
    try:
        auth_all = msg.get_all("authentication-results") or []
    except Exception:
        auth_all = []
    date = ""
    raw_date = _safe_get(msg, "date")
    if raw_date:
        try:
            d = parsedate_to_datetime(str(raw_date))
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            date = d.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
        except Exception:
            date = ""
    subject = _safe_get(msg, "subject")
    return {
        "folder": folder, "role": role, "uid": uid, "size": size,
        "date": date or internaldate,
        "from_name": from_name, "from_addr": from_addr, "from_domain": _domain(from_addr),
        "reply_to": reply[0][1] if reply else "", "return_path": rpath[0][1] if rpath else "",
        "to": to, "subject": " ".join(str(subject or "").split()),
        "message_id": str(_safe_get(msg, "message-id") or "").strip(),
        "list_unsubscribe": bool(_safe_get(msg, "list-unsubscribe")),
        "auth": parse_auth_results(str(auth_all[0]) if auth_all else ""),
    }


# ---- download ----------------------------------------------------------------------------------------------

def _internaldate(meta: bytes) -> str:
    t = imaplib.Internaldate2tuple(meta)
    if not t:
        return ""
    return dt.datetime(*t[:6]).astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _parse_fetch(resp: list) -> list[tuple[int, int, str, bytes]]:
    """imaplib UID FETCH response -> [(uid, size, internaldate, header_bytes)]."""
    out, i = [], 0
    while i < len(resp):
        item = resp[i]
        if isinstance(item, tuple):
            meta, hdr = item[0], item[1]
            tail = resp[i + 1] if i + 1 < len(resp) and isinstance(resp[i + 1], bytes) else b""
            both = meta + b" " + tail  # some servers put UID after the literal
            uid = re.search(rb"UID (\d+)", both)
            size = re.search(rb"RFC822\.SIZE (\d+)", both)
            if uid:
                out.append((int(uid.group(1)), int(size.group(1)) if size else 0, _internaldate(both), hdr))
        i += 1
    return out


def _cache_path(cache_dir: Path, raw: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_") or "folder"
    return cache_dir / f"{safe}.json"


def download(imap, cache_dir: Path, *, refresh: bool = False, log=print) -> list[dict]:
    """Fetch headers for every folder (only new UIDs unless refresh) and return all records."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    typ, data = imap.list()
    if typ != "OK":
        raise RuntimeError(f"LIST failed: {data}")
    records = []
    for f in parse_list(data):
        typ, _ = imap.select(_quote(f["raw"]), readonly=True)
        if typ != "OK":
            log(f"  skip {f['name']}: can't open")
            continue
        uidvalidity = (imap.response("UIDVALIDITY")[1] or [b""])[0]
        uidvalidity = uidvalidity.decode() if isinstance(uidvalidity, bytes) else str(uidvalidity or "")
        path = _cache_path(cache_dir, f["raw"])
        cached = {}
        if path.exists() and not refresh:
            blob = json.loads(path.read_text(encoding="utf-8"))
            if blob.get("uidvalidity") == uidvalidity and blob.get("version") == CACHE_VERSION:
                cached = {int(k): v for k, v in blob["messages"].items()}
        typ, data = imap.uid("SEARCH", None, "ALL")
        uids = [int(u) for u in (data[0] or b"").split()] if typ == "OK" else []
        new = [u for u in uids if u not in cached]
        log(f"  {f['name']} ({f['role']}): {len(uids)} messages, {len(new)} new")
        def save():
            path.write_text(json.dumps({"version": CACHE_VERSION, "uidvalidity": uidvalidity, "folder": f["name"],
                                        "messages": cached}), encoding="utf-8")
        for n, start in enumerate(range(0, len(new), CHUNK), 1):
            chunk = ",".join(str(u) for u in new[start:start + CHUNK])
            typ, resp = imap.uid("FETCH", chunk,
                                 f"(UID RFC822.SIZE INTERNALDATE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
            if typ != "OK":
                log(f"    fetch failed for a batch in {f['name']}; it will be retried next run")
                continue
            for uid, size, idate, hdr in _parse_fetch(resp):
                cached[uid] = record_from_headers(hdr, folder=f["name"], role=f["role"], uid=uid, size=size,
                                                  internaldate=idate)
            if n % SAVE_EVERY == 0:
                save()
                log(f"    {min(start + CHUNK, len(new))}/{len(new)} downloaded")
        save()
        live = set(uids)
        records.extend(r for u, r in cached.items() if u in live)
    return records


def load_cache(cache_dir: Path) -> list[dict]:
    """All cached records, for re-running the analysis without connecting."""
    out = []
    for p in sorted(cache_dir.glob("*.json")):
        out.extend(json.loads(p.read_text(encoding="utf-8"))["messages"].values())
    return out


def connect(host: str, user: str, password: str, port: int = 993):
    imap = imaplib.IMAP4_SSL(host, port, timeout=60)
    imap.login(user, password)
    return imap


# ---- unsubscribe links for mailing lists ---------------------------------------------------------------------

def parse_list_unsubscribe(value: str, post: str = "") -> dict:
    """List-Unsubscribe (+ List-Unsubscribe-Post) -> {url, mailto, one_click}. Only https/http and mailto targets
    are kept, so nothing else (javascript:, data:, file:) ever reaches the report."""
    items = re.findall(r"<\s*([^<>\s]+)\s*>", value or "")
    https = next((u for u in items if u.lower().startswith("https://")), "")
    http = next((u for u in items if u.lower().startswith("http://")), "")
    mailto = next((u for u in items if u.lower().startswith("mailto:")), "")
    return {"url": https or http, "mailto": mailto,
            "one_click": bool(https) and bool(re.search(r"List-Unsubscribe=One-Click", post or "", re.I))}


def fetch_unsubscribe(imap, wanted: dict[str, tuple[str, int]], path: Path, log=print) -> dict:
    """wanted: {list domain: (folder name, uid of its newest list message)}. Fetches just the two unsubscribe
    headers of those messages (read-only, BODY.PEEK) and caches {domain: {uid, url, mailto, one_click}}."""
    links = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    todo = {d: fu for d, fu in wanted.items() if links.get(d, {}).get("uid") != fu[1]}
    if not todo:
        return links
    typ, data = imap.list()
    raw_by_name = {f["name"]: f["raw"] for f in parse_list(data)} if typ == "OK" else {}
    by_folder = defaultdict(dict)
    for dom, (folder, uid) in todo.items():
        by_folder[folder][uid] = dom
    log(f"  fetching unsubscribe links for {len(todo)} mailing lists")
    for folder, uid_dom in by_folder.items():
        raw = raw_by_name.get(folder)
        if not raw or imap.select(_quote(raw), readonly=True)[0] != "OK":
            continue
        uids = sorted(uid_dom)
        for start in range(0, len(uids), CHUNK):
            chunk = ",".join(str(u) for u in uids[start:start + CHUNK])
            typ, resp = imap.uid("FETCH", chunk,
                                 "(UID BODY.PEEK[HEADER.FIELDS (LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST)])")
            if typ != "OK":
                continue
            for uid, _size, _idate, hdr in _parse_fetch(resp):
                if uid not in uid_dom:
                    continue
                msg = BytesHeaderParser(policy=policy.default).parsebytes(hdr)
                info = parse_list_unsubscribe(str(_safe_get(msg, "list-unsubscribe") or ""),
                                              str(_safe_get(msg, "list-unsubscribe-post") or ""))
                links[uid_dom[uid]] = {"uid": uid, **info}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(links, indent=1), encoding="utf-8")
    return links
