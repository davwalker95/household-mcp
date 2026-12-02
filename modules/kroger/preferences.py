"""Preference memory: normalisation, learned/explicit preferences, add history."""
import re

from storage import db

PROMOTE_AFTER = 2  # adds of the same generic name + UPC before it becomes a learned preference
NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"


def _sing(w: str) -> str:
    if len(w) <= 3 or w.endswith(("ss", "us", "is")):
        return w
    if w.endswith("ies"):
        return w[:-3] + "y"
    if w.endswith(("ches", "shes", "sses", "xes", "oes")):
        return w[:-2]
    if w.endswith("s"):
        return w[:-1]
    return w


def normalise(text: str) -> str:
    words = re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split()
    return " ".join(_sing(w) for w in words)


def get(name: str) -> dict | None:
    with db.connect() as c:
        row = c.execute("SELECT * FROM preferences WHERE item_name=?", (normalise(name),)).fetchone()
    return dict(row) if row else None


def save(name: str, product_id: str, upc: str, product_name: str, size: str | None, source: str = "explicit") -> dict:
    n = normalise(name)
    with db.connect() as c:
        c.execute(
            "INSERT INTO preferences(item_name,product_id,upc,product_name,size,source) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(item_name) DO UPDATE SET product_id=excluded.product_id, upc=excluded.upc, "
            "product_name=excluded.product_name, size=excluded.size, source=excluded.source",
            (n, product_id, upc, product_name, size, source),
        )
    return {"item_name": n, "upc": upc, "product_name": product_name, "source": source}


def list_all(name: str | None = None) -> list[dict]:
    with db.connect() as c:
        if name:
            rows = c.execute("SELECT * FROM preferences WHERE item_name=?", (normalise(name),)).fetchall()
        else:
            rows = c.execute("SELECT * FROM preferences ORDER BY item_name").fetchall()
    return [dict(r) for r in rows]


def forget(name: str) -> bool:
    with db.connect() as c:
        return c.execute("DELETE FROM preferences WHERE item_name=?", (normalise(name),)).rowcount > 0


def record_add(item_text: str, upc: str, product_name: str | None, quantity: int,
               price: float | None, product_id: str | None = None, size: str | None = None,
               basket_id: str | None = None, est_line_total: float | None = None) -> str | None:
    """Log an add and bump/learn preferences. Returns 'learned' if this add created a learned preference."""
    n = normalise(item_text)
    result = None
    with db.connect() as c:
        c.execute(
            "INSERT INTO add_history(item_text,item_name,upc,product_name,quantity,price,basket_id,est_line_total,cleared) "
            "VALUES(?,?,?,?,?,?,?,?,0)",
            (item_text, n, upc, product_name, quantity, price, basket_id, est_line_total),
        )
        pref = c.execute("SELECT upc FROM preferences WHERE item_name=?", (n,)).fetchone()
        if pref and pref["upc"] == upc:
            c.execute(f"UPDATE preferences SET times_used=times_used+1, last_used={NOW} WHERE item_name=?", (n,))
        elif not pref:
            count = c.execute(
                "SELECT COUNT(*) FROM add_history WHERE item_name=? AND upc=?", (n, upc)
            ).fetchone()[0]
            if count >= PROMOTE_AFTER:
                c.execute(
                    "INSERT INTO preferences(item_name,product_id,upc,product_name,size,times_used,last_used,source) "
                    f"VALUES(?,?,?,?,?,?,{NOW},'learned')",
                    (n, product_id or upc, upc, product_name or upc, size, count),
                )
                result = "learned"
    return result


def recent(days: int = 14) -> list[dict]:
    with db.connect() as c:
        rows = c.execute(
            "SELECT ts,item_text,upc,product_name,quantity,price,est_line_total FROM add_history "
            "WHERE ts >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?) ORDER BY ts DESC", (f"-{int(days)} days",)
        ).fetchall()
    return [dict(r) for r in rows]
