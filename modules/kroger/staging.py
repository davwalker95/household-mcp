"""Stage -> review -> commit: the safety rails between Claude's choices and the real King Soopers cart.

Nothing here talks to the cart until commit(). Staging resolves each requested line to a product, estimates
what it will really cost (including by-weight items), and attaches flags. Flags have a severity:
  info         shown to the user, no action needed
  block        the user must explicitly OK it (acknowledge) before the basket can be committed
  unavailable  cannot be committed as is (out of stock, not found, blocklisted, bad quantity): fix or remove
The server cannot prove a human said yes, so commit() also requires the exact fingerprint and the total the
user was shown; Claude has to put the real numbers in front of the user to be able to call it.
"""
import asyncio
import hashlib
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone

from storage import db
from . import preferences as prefs
from . import rules as rules_mod
from .client import KrogerClient, KrogerError, NeedsLogin

log = logging.getLogger("kroger.staging")

# Observed lb-per-unit from real receipts (Nov 30 2026); refined automatically by reconcile().
SEED_WEIGHTS = {"0000000004022": 2.18, "0027555900000": 1.57, "0000000004011": 1.03, "0000000004093": 0.90}
LB_WORDS = {"lb", "lbs", "pound", "pounds"}
STOPWORDS = {"a", "an", "the", "of", "and", "for", "with", "pack", "pk", "ct", "count", "oz", "lb", "lb", "fl", "each"}
_sem = asyncio.Semaphore(4)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _flag(code: str, severity: str, message: str) -> dict:
    return {"code": code, "severity": severity, "message": message}


# ---------- estimates ----------
def lb_per_unit(upc: str, rules: dict) -> float:
    with db.connect() as c:
        row = c.execute("SELECT lb_per_unit FROM unit_weights WHERE upc=?", (upc,)).fetchone()
    if row:
        return row["lb_per_unit"]
    return SEED_WEIGHTS.get(upc, rules["default_lb_per_unit"])


def learn_weight(upc: str, lb: float) -> None:
    with db.connect() as c:
        row = c.execute("SELECT lb_per_unit, samples FROM unit_weights WHERE upc=?", (upc,)).fetchone()
        if row:
            n = row["samples"]
            c.execute("UPDATE unit_weights SET lb_per_unit=?, samples=? WHERE upc=?",
                      ((row["lb_per_unit"] * n + lb) / (n + 1), n + 1, upc))
        else:
            seed = SEED_WEIGHTS.get(upc)
            val, n = ((seed + lb) / 2, 2) if seed else (lb, 1)
            c.execute("INSERT INTO unit_weights VALUES (?,?,?)", (upc, val, n))


def match_score(request: str, product: dict) -> float:
    """Share of the requested words that appear in the product's name/brand (substring, so
    'dragon fruit' matches 'Dragonfruit')."""
    words = [w for w in prefs.normalise(request).split() if w not in STOPWORDS and not w.isdigit()]
    if not words:
        return 1.0
    hay = prefs.normalise(f"{product.get('name') or ''} {product.get('brand') or ''}").replace(" ", "")
    return sum(1 for w in words if w in hay) / len(words)


def _history(rules: dict) -> tuple[dict, dict]:
    cutoff = _iso(_now() - timedelta(days=rules["duplicate_days"]))
    with db.connect() as c:
        last = {r["upc"]: r["price"] for r in
                c.execute("SELECT upc, price FROM add_history WHERE price IS NOT NULL ORDER BY id")}
        dup = {r["upc"]: r["ts"] for r in
               c.execute("SELECT upc, ts FROM add_history WHERE cleared=0 AND ts >= ? ORDER BY id", (cutoff,))}
    return last, dup


# ---------- line evaluation ----------
def _money(x: float) -> str:
    return f"${x:,.2f}"


def evaluate(line: dict, rules: dict, last: dict, dup: dict) -> dict:
    """(Re)compute units, estimates and flags for a line that has a product. Pure; mutates and returns line."""
    p = line["product"]
    flags: list[dict] = []
    line.update(units=None, est_weight_lb=None, unit_price=None, est_line_total=None)
    qty, unit = line["requested_qty"], (line.get("requested_unit") or "").lower()
    price = p.get("effective_price")

    if price is None:
        flags.append(_flag("no_price", "unavailable", "No price available for this product at your store."))
    if qty is None or qty <= 0:
        flags.append(_flag("bad_quantity", "unavailable", "Quantity must be a positive number."))

    if not any(f["severity"] == "unavailable" for f in flags):
        if p["sold_by_weight"]:
            lbu = lb_per_unit(p["upc"], rules)
            if unit in LB_WORDS:
                units = max(1, round(qty / lbu))
                flags.append(_flag("weight_estimate", "info",
                                   f"Sold by weight at {_money(price)}/lb. You asked for {qty:g} lb; that is "
                                   f"{units} unit(s), which the store will weigh at roughly {units * lbu:.1f} lb."))
            elif qty != int(qty):
                units = None
                flags.append(_flag("bad_quantity", "unavailable", "Quantity of units must be a whole number."))
            else:
                units = int(qty)
                flags.append(_flag("weight_unit", "block",
                                   f"Sold by weight ({_money(price)}/lb). {units} unit(s) will weigh about "
                                   f"{units * lbu:.1f} lb and cost about {_money(units * lbu * price)}, not {units} lb. "
                                   f"Confirm, or restate the amount in pounds."))
            if units:
                line["units"] = units
                line["est_weight_lb"] = round(units * lbu, 2)
                line["est_line_total"] = round(units * lbu * price, 2)
        else:
            if unit in LB_WORDS:
                flags.append(_flag("unit_mismatch", "block",
                                   "Asked for a weight, but this product is sold per package. "
                                   f"Treating {qty:g} as the number of packages."))
            if qty != int(qty):
                flags.append(_flag("bad_quantity", "unavailable", "Quantity of packages must be a whole number."))
            else:
                line["units"] = int(qty)
                line["est_line_total"] = round(int(qty) * price, 2)
        line["unit_price"] = price

    if p.get("promo_price") is not None and p.get("price") is not None:
        flags.append(_flag("on_sale", "info", f"On sale: {_money(p['promo_price'])} (regular {_money(p['price'])})."))
    if not p.get("in_stock", True):
        flags.append(_flag("out_of_stock", "unavailable", "Out of stock at your store."))
    elif p.get("stock") == "LOW":
        flags.append(_flag("low_stock", "info", "Low stock; the store may substitute or skip it."))

    text = f"{line['item']} {p.get('name') or ''}".lower()
    hit = next((t for t in rules["blocklist"] if t in text), None)
    if hit:
        flags.append(_flag("blocked_item", "unavailable", f"'{hit}' is on the owner's never-add list."))

    if line.get("units") and not any(f["severity"] == "unavailable" for f in flags):
        if line["units"] > rules["max_qty_per_line"]:
            flags.append(_flag("high_quantity", "block",
                               f"{line['units']} units is above the usual limit of {rules['max_qty_per_line']}."))
        if line["est_line_total"] > rules["max_line_total"]:
            flags.append(_flag("high_line_total", "block",
                               f"This line is about {_money(line['est_line_total'])}, above the "
                               f"{_money(rules['max_line_total'])} limit."))
        if price >= rules["high_unit_price"] and not p["sold_by_weight"]:
            flags.append(_flag("high_unit_price", "block", f"Expensive item at {_money(price)} each."))
        prev = last.get(p["upc"])
        if (prev and price > prev * (1 + rules["price_spike_pct"] / 100)
                and price - prev >= rules["price_spike_min_dollars"]):
            flags.append(_flag("price_spike", "block",
                               f"Price is {_money(price)}, was {_money(prev)} last time "
                               f"(+{(price / prev - 1) * 100:.0f}%)."))
        if p["upc"] in dup:
            flags.append(_flag("duplicate", "block",
                               f"Already added on {dup[p['upc']][:10]} and not marked checked out; it may "
                               "already be in your cart."))
        if not line.get("locked") and match_score(line["item"], p) < rules["low_match_threshold"]:
            flags.append(_flag("low_match", "block",
                               f"'{p.get('name')}' does not look much like '{line['item']}'."))
    line["flags"] = flags
    return line


def _apply_basket_dups(lines: list[dict]) -> None:
    seen: dict[str, int] = {}
    for ln in lines:
        ln["flags"] = [f for f in ln.get("flags", []) if f["code"] != "duplicate_in_basket"]
        if ln.get("removed") or not ln.get("product"):
            continue
        upc = ln["product"]["upc"]
        if upc in seen:
            ln["flags"].append(_flag("duplicate_in_basket", "block", f"Same product as line {seen[upc]}."))
        else:
            seen[upc] = ln["idx"]


def line_status(line: dict) -> str:
    if line.get("removed"):
        return "removed"
    if not line.get("product"):
        return "needs_pick"
    flags = line.get("flags", [])
    if any(f["severity"] == "unavailable" for f in flags):
        return "unavailable"
    if any(f["severity"] == "block" and f["code"] not in line.get("acked", []) for f in flags):
        return "needs_ack"
    return "ready"


def _slim(p: dict) -> dict:
    keys = ("upc", "product_id", "name", "brand", "size", "price", "promo_price", "effective_price",
            "sold_by_weight", "stock", "in_stock")
    return {k: p.get(k) for k in keys}


# ---------- resolving requested lines ----------
async def _get_product(client: KrogerClient, upc: str, loc: str) -> dict | None:
    async with _sem:
        return await client.get_product(upc, loc)


async def _search(client: KrogerClient, term: str, loc: str) -> list[dict]:
    async with _sem:
        return await client.search_products(term, loc, 5)


async def resolve(client: KrogerClient, loc: str, spec: dict, idx: int, rules: dict, last: dict, dup: dict) -> dict:
    item = str(spec.get("item") or "").strip()
    try:
        qty = float(spec.get("quantity", 1))
    except (TypeError, ValueError):
        qty = None
    line = {"idx": idx, "item": item, "requested_qty": qty, "requested_unit": spec.get("unit"),
            "product": None, "locked": False, "acked": [], "flags": [], "source": None, "candidates": []}
    if re.fullmatch(r"\d+/\d+", str(spec.get("skylight_item") or "")):
        line["skylight_item"] = spec["skylight_item"]  # where it came from; used by grocery_sync, never by the cart
    if not item:
        line["flags"] = [_flag("bad_item", "unavailable", "Missing item text.")]
        line["product"] = None
        line["note"] = "Missing item text."
        return line
    try:
        pref = prefs.get(item)
        product = None
        if spec.get("upc"):
            product = await _get_product(client, str(spec["upc"]), loc)
            line["source"] = "upc"
            line["locked"] = bool(pref and pref["upc"] == str(spec["upc"]))
            if not product:
                line["note"] = f"UPC {spec['upc']} not found at your store."
        elif pref:
            product = await _get_product(client, pref["product_id"], loc)
            line["source"], line["locked"] = "preference", True
            if not product:
                line["note"] = "Your saved product was not found at this store; pick a replacement."
        if not product and not spec.get("upc"):
            line["candidates"] = [_slim(c) for c in await _search(client, item, loc)]
            if pref and line["candidates"]:
                line["note"] = line.get("note") or "No saved preference."
            line["source"] = line["source"] or "search"
    except KrogerError as e:
        log.error("staging line %r failed: %s", item, e)
        line["note"] = f"Lookup failed: {e}"
        return line
    if product:
        line["product"] = _slim(product)
        evaluate(line, rules, last, dup)
    return line


# ---------- persistence + views ----------
def _fingerprint(loc: str, lines: list[dict], basket_ack: bool) -> str:
    core = [[ln["idx"], ln["product"]["upc"] if ln.get("product") else None, ln.get("units"),
             ln.get("est_line_total"), sorted(ln.get("acked", []))]
            for ln in lines if not ln.get("removed")]
    return hashlib.sha256(json.dumps([loc, core, bool(basket_ack)]).encode()).hexdigest()[:16]


def active(lines: list[dict]) -> list[dict]:
    return [ln for ln in lines if not ln.get("removed")]


def basket_total(lines: list[dict]) -> float:
    return round(sum(ln.get("est_line_total") or 0 for ln in active(lines) if ln.get("product")), 2)


def _basket_flags(lines: list[dict], rules: dict) -> list[dict]:
    total = basket_total(lines)
    out = []
    if total > rules["max_basket_total"]:
        out.append(_flag("high_basket_total", "block",
                         f"Estimated basket total {_money(total)} is above the {_money(rules['max_basket_total'])} limit."))
    return out


def save(basket_id: str, loc: str, lines: list[dict], rules: dict, basket_ack: bool, status: str = "staged") -> dict:
    _apply_basket_dups(lines)
    total = basket_total(lines)
    fp = _fingerprint(loc, lines, basket_ack)
    with db.connect() as c:
        c.execute("INSERT INTO baskets(id, location_id, status, fingerprint, est_total, basket_ack) VALUES (?,?,?,?,?,?) "
                  "ON CONFLICT(id) DO UPDATE SET fingerprint=excluded.fingerprint, est_total=excluded.est_total, "
                  "basket_ack=excluded.basket_ack",
                  (basket_id, loc, status, fp, total, int(basket_ack)))
        c.execute("DELETE FROM basket_lines WHERE basket_id=?", (basket_id,))
        c.executemany("INSERT INTO basket_lines VALUES (?,?,?)",
                      [(basket_id, ln["idx"], json.dumps(ln)) for ln in lines])
    return view(basket_id, loc, lines, rules, basket_ack, status, fp, total)


def load(basket_id: str):
    with db.connect() as c:
        b = c.execute("SELECT * FROM baskets WHERE id=?", (basket_id,)).fetchone()
        if not b:
            return None, None
        rows = c.execute("SELECT data FROM basket_lines WHERE basket_id=? ORDER BY idx", (basket_id,)).fetchall()
    return dict(b), [json.loads(r["data"]) for r in rows]


def view(basket_id, loc, lines, rules, basket_ack, status, fp, total) -> dict:
    out_lines, blocking = [], []
    for ln in lines:
        st = line_status(ln)
        if st == "removed":
            continue
        p = ln.get("product")
        row = {"line": ln["idx"], "item": ln["item"], "status": st}
        if p:
            row.update(product=f"{p['name']} ({p['size']})", brand=p["brand"], units=ln.get("units"),
                       unit_price=ln.get("unit_price"), price_unit="per lb" if p["sold_by_weight"] else "each",
                       est_weight_lb=ln.get("est_weight_lb"), est_line_total=ln.get("est_line_total"),
                       upc=p["upc"])
            must = [f"{f['code']}: {f['message']}" for f in ln["flags"]
                    if f["severity"] in ("block", "unavailable") and f["code"] not in ln.get("acked", [])]
            notes = [f"{f['code']}: {f['message']}" for f in ln["flags"]
                     if f["severity"] == "info" or f["code"] in ln.get("acked", [])]
            if must:
                row["needs_attention"] = must
            if notes:
                row["notes"] = notes
        else:
            row["reason"] = ln.get("note") or "No saved preference; pick one of the candidates."
            row["candidates"] = ln.get("candidates", [])
        if st in ("needs_pick", "needs_ack", "unavailable"):
            blocking.append(ln["idx"])
        out_lines.append(row)
    bflags = _basket_flags(lines, rules)
    basket_blocked = bool(bflags) and not basket_ack
    ready = (status == "staged" and not blocking and not basket_blocked and bool(out_lines))
    res = {"basket_id": basket_id, "status": status, "fingerprint": fp, "est_total": total,
           "line_count": len(out_lines), "lines": out_lines,
           "lines_needing_attention": blocking, "ready_to_commit": ready}
    unpriced = [r["line"] for r in out_lines if r["status"] == "needs_pick"]
    if unpriced:
        res["est_total_note"] = f"est_total does not include lines still needing a pick: {unpriced}"
    if bflags:
        res["basket_flags"] = [f"{f['code']}: {f['message']}" for f in bflags] + (
            ["(acknowledged)"] if basket_ack else [])
    res["next_step"] = (
        "Show the user EVERY line with its estimated total and all warnings, plus the estimated basket total, "
        "and ask them to approve. Fix lines with kroger_update_basket (pick a candidate by upc, change quantity, "
        "restate weight in pounds, remove, or acknowledge a warning only after the user says it is OK). "
        "Only after the user explicitly approves, call kroger_commit_basket with this basket_id, the latest "
        f"fingerprint and approved_total={total}.")
    return res


# ---------- commit ----------
async def revalidate(client: KrogerClient, loc: str, lines: list[dict], rules: dict) -> bool:
    """Refresh every active line from the live store. Returns True if anything material changed."""
    last, dup = _history(rules)
    changed = False

    async def one(ln):
        nonlocal changed
        p = await _get_product(client, ln["product"]["upc"], loc)
        if not p:
            ln["flags"] = [f for f in ln["flags"] if f["code"] != "not_found"] + [
                _flag("not_found", "unavailable", "No longer found at your store.")]
            changed = True
            return
        old_total, old_stock = ln.get("est_line_total"), ln["product"].get("in_stock")
        ln["product"] = _slim(p)
        prev_acked = list(ln.get("acked", []))
        evaluate(ln, rules, last, dup)
        if ln.get("est_line_total") != old_total or ln["product"]["in_stock"] != old_stock:
            changed = True
            # a materially higher price invalidates earlier acknowledgements
            if (old_total and ln.get("est_line_total")
                    and ln["est_line_total"] > old_total * (1 + rules["price_drift_pct"] / 100)):
                ln["acked"] = []
            else:
                ln["acked"] = [c for c in prev_acked if any(f["code"] == c for f in ln["flags"])]
        else:
            ln["acked"] = [c for c in prev_acked if any(f["code"] == c for f in ln["flags"])]

    await asyncio.gather(*[one(ln) for ln in active(lines) if ln.get("product")])
    return changed


def new_basket_id() -> str:
    return secrets.token_hex(4)


def expired(basket: dict, rules: dict) -> bool:
    created = datetime.strptime(basket["created"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return _now() - created > timedelta(hours=rules["basket_expiry_hours"])


def set_status(basket_id: str, status: str, expect: str | None = None, result: dict | None = None) -> bool:
    with db.connect() as c:
        sql, args = "UPDATE baskets SET status=?, result=COALESCE(?, result) WHERE id=?", [
            status, json.dumps(result) if result else None, basket_id]
        if expect:
            sql += " AND status=?"
            args.append(expect)
        return c.execute(sql, args).rowcount == 1


def record_committed(basket_id: str, lines: list[dict]) -> list[str]:
    """Write ledger rows + learn preferences. Returns item names that became learned preferences."""
    learned = []
    for ln in active(lines):
        p = ln["product"]
        if prefs.record_add(ln["item"], p["upc"], p["name"], ln["units"], ln["unit_price"], p["product_id"],
                            p["size"], basket_id=basket_id, est_line_total=ln["est_line_total"]):
            learned.append(ln["item"])
    return learned
