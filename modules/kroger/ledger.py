"""Cart ledger: what this server added since the last checkout, with an expected total.

The Kroger API can't read the cart, so this is the only record we have. It can drift if items are removed
or added inside the King Soopers app, which is exactly what reconcile() finds out after checkout.
"""
import re

from storage import db
from . import preferences as prefs
from . import staging


def _name_tokens(s: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).split() if w not in staging.STOPWORDS}


def current() -> dict:
    with db.connect() as c:
        rows = c.execute("SELECT id, ts, item_text, upc, product_name, quantity, price, est_line_total, basket_id "
                         "FROM add_history WHERE cleared=0 ORDER BY id").fetchall()
    items = [dict(r) for r in rows]
    total = round(sum((r["est_line_total"] if r["est_line_total"] is not None else (r["quantity"] * (r["price"] or 0)))
                      for r in items), 2)
    return {"items": items, "item_count": len(items), "expected_total_before_tax_and_coupons": total}


def mark_cleared() -> int:
    with db.connect() as c:
        return c.execute("UPDATE add_history SET cleared=1 WHERE cleared=0").rowcount


def reconcile(receipt: list[dict], mark: bool = True) -> dict:
    """receipt: [{"name": str, "quantity": number, "paid": number, "weight_lb": optional number}].
    Compares to the ledger, learns by-weight sizes, and (by default) marks the ledger as checked out."""
    cur = current()["items"]
    free = list(cur)
    matched, extra = [], []
    for r in receipt:
        want = _name_tokens(r.get("name", ""))
        best, best_s = None, 0.0
        for row in free:
            have = _name_tokens(row["product_name"])
            s = len(want & have) / max(len(want | have), 1)
            if s > best_s:
                best, best_s = row, s
        if best is not None and best_s >= 0.6:
            free.remove(best)
            est = best["est_line_total"] if best["est_line_total"] is not None else best["quantity"] * (best["price"] or 0)
            paid = float(r.get("paid") or 0)
            entry = {"item": best["item_text"], "receipt_name": r.get("name"), "added_units": best["quantity"],
                     "estimated": round(est, 2), "paid": round(paid, 2), "difference": round(paid - est, 2)}
            if r.get("weight_lb"):
                lb = float(r["weight_lb"])
                entry["received_lb"] = lb
                if best["quantity"]:
                    staging.learn_weight(best["upc"], lb / best["quantity"])
                    entry["learned_lb_per_unit"] = round(lb / best["quantity"], 2)
            matched.append(entry)
        else:
            extra.append({"receipt_name": r.get("name"), "quantity": r.get("quantity"), "paid": r.get("paid")})
    missing = [{"item": row["item_text"], "product": row["product_name"], "added_units": row["quantity"],
                "estimated": row["est_line_total"]} for row in free]
    est_total = sum(m["estimated"] for m in matched) + sum(m["estimated"] or 0 for m in missing)
    paid_total = sum(float(r.get("paid") or 0) for r in receipt)
    cleared = mark_cleared() if mark else 0
    return {"matched": matched,
            "added_but_not_on_receipt": missing,
            "on_receipt_but_not_added": extra,
            "ledger_estimate": round(est_total, 2), "receipt_item_total": round(paid_total, 2),
            "difference": round(paid_total - est_total, 2), "ledger_cleared": cleared}
