"""Standing weekly staples, and a best guess at what is already at home, from the Kroger add history."""
import re
from datetime import datetime, timezone

from modules.kroger import preferences as prefs
from storage import db

LEDGER_STALE_DAYS = 5    # cart items older than this and never cleared were probably checked out
SUGGEST_MIN_SHARE = 0.5  # bought on at least this share of recent order days -> suggested staple

# (pattern, typical days it stays usable, kind). First match wins, so shelf-stable forms ("chicken broth",
# "minced garlic") come before the fresh food they mention.
SHELF_LIFE: list[tuple[str, int, str]] = [
    (r"pizza|ice cream|frozen|popsicle", 90, "frozen"),
    (r"green beans?\b", 7, "produce"),
    (r"(oat|almond|soy) ?milk", 14, "dairy"),
    (r"broth|stock|canned|dried|ground (coriander|turmeric|cumin|cinnamon|ginger)|black pepper|seasoning|spice"
     r"|oregano|bay lea|paste|\boil\b|vinegar|mustard|mayo|sugar|flour|starch|baking|\brice\b|couscous|pasta"
     r"|noodle|\boats?\b|oatmeal|salsa|\bbeans?\b|minced garlic|coconut milk|soda|\bwater\b|sports drink|vitamin"
     r"|formula", 180, "pantry"),
    (r"deli|lunch meat|oven roasted|rotisserie", 5, "deli"),
    (r"salad kit|spinach|romaine|lettuce|cilantro|parsley|thyme|basil|avocado|berr(y|ies)\b|mushroom|pico"
     r"|fresh cut", 7, "delicate produce"),
    (r"muffin|bread|\bbuns?\b|bagel|tortilla", 10, "bread"),
    (r"yogurt|cheese|milk|cream|crema|butter|tortellini|cotija|parmesan", 21, "dairy"),
    (r"chicken|turkey|beef|pork|salmon|shrimp|fish|sausage|steak", 3, "fresh meat"),
    (r"\beggs?\b", 28, "eggs"),
    (r"onion|potato|garlic|carrot|apple|cabbage|lemon|\blimes?\b|celery", 21, "hardy produce"),
    (r"pepper|broccoli|tomato|banana|grape|corn|jalapeno|radish|zucchini|cucumber", 8, "produce"),
]


def shelf_life(name: str) -> tuple[int | None, str]:
    text = name.lower().replace("-", " ")
    for pattern, days, kind in SHELF_LIFE:
        if re.search(pattern, text):
            return days, kind
    return None, "unknown"


def staples() -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT item, quantity, unit, note FROM weekly_staples ORDER BY item").fetchall()
    return [{k: v for k, v in dict(r).items() if v is not None} for r in rows]


def update_staples(save: list[dict], remove: list[str]) -> list[str]:
    """Returns a list of problems (empty when everything was applied)."""
    errors = []
    with db.connect() as c:
        for name in remove:
            if not c.execute("DELETE FROM weekly_staples WHERE item_name=?", (prefs.normalise(str(name)),)).rowcount:
                errors.append(f"Not on the list: {name}")
        for s in save:
            item = str(s.get("item") or "").strip()
            try:
                qty = float(s.get("quantity", 1))
            except (TypeError, ValueError):
                qty = 0
            if not prefs.normalise(item) or not 0 < qty < 100:
                errors.append(f"Not saved, needs an item name and a sensible quantity: {s}")
                continue
            c.execute("INSERT OR REPLACE INTO weekly_staples(item_name,item,quantity,unit,note) VALUES(?,?,?,?,?)",
                      (prefs.normalise(item), item, qty, s.get("unit"), s.get("note")))
    return errors


def context(days: int = 60) -> dict:
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT ts, item_text, upc, product_name, quantity, cleared FROM add_history "
            "WHERE ts >= strftime('%Y-%m-%dT%H:%M:%SZ','now',?) ORDER BY ts, id", (f"-{int(days)} days",))]
    now = datetime.now(timezone.utc)
    # One entry per thing bought: rows sharing a UPC or a name belong together (brands and sizes change week to week).
    bought: dict[str, dict] = {}
    key_of: dict[str, str] = {}
    order_days, stale = set(), None
    for r in rows:
        day = r["ts"][:10]
        age = (now - datetime.strptime(r["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).days
        order_days.add(day)
        upc, name = f"upc:{r['upc']}", f"name:{prefs.normalise(r['item_text'])}"
        key = key_of.get(upc) or key_of.get(name) or upc
        key_of[upc] = key_of[name] = key
        e = bought.setdefault(key, {"dates": set(), "in_cart": 0})
        e["dates"].add(day)
        e.update(item=r["item_text"], product=r["product_name"], age=age)
        if not r["cleared"]:
            if age > LEDGER_STALE_DAYS:
                stale = max(stale or 0, age)
            else:
                e["in_cart"] += r["quantity"]

    in_cart, likely, gone, unsure = [], [], [], []
    for e in bought.values():
        row = {"item": e["item"], "product": e["product"], "days_ago": e["age"]}
        life, kind = shelf_life(f"{e['item']} {e['product'] or ''}")
        if e["in_cart"]:
            in_cart.append({**row, "quantity": e["in_cart"]})
        elif life is None:
            unsure.append(row)
        else:
            (likely if e["age"] <= life else gone).append({**row, "kind": kind})
    out = {
        "weekly_staples": staples(),
        "already_in_cart": in_cart,
        "bought_likely_on_hand": likely,
        "bought_probably_used_up": gone,
        "bought_unsure": unsure,
        "note": "Guesses from items added through this server and typical shelf life. It can't see what was eaten or "
                "bought elsewhere, so ask before leaving out an ingredient a recipe depends on.",
    }
    if stale is not None:
        out["cart_ledger_warning"] = (
            f"Items added up to {stale} days ago were never marked checked out. They are treated here as bought, not "
            "as in the cart. Ask whether that order was placed, then offer kroger_reconcile_receipt or "
            "kroger_cart_cleared.")
    if not out["weekly_staples"]:
        need = max(2, len(order_days) * SUGGEST_MIN_SHARE)
        out["suggested_staples"] = [
            {"item": e["item"], "bought_on_days": len(e["dates"]), "of_order_days": len(order_days)}
            for e in bought.values() if len(e["dates"]) >= need]
        out["staples_note"] = ("No weekly list is saved yet. Offer these as a draft, let the user correct it, and "
                               "save only what they approve with recipes_update_staples.")
    return out
