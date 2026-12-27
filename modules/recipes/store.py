"""What the recipes module remembers: weekly lists, picks/skips, and cached TheMealDB recipes.

recipe_lists and recipe_choices hold only id, title and image (Spoonacular allows nothing more); notes are the user's.
"""
import json
from datetime import datetime, timedelta, timezone

from storage import db

CHOICES = ("picked", "cooked", "skipped")
REST_DAYS = {"shown": 21, "picked": 42, "cooked": 42, "skipped": 84}  # how long before a recipe may come back
CACHE_DAYS = 90


def _ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def save_list(week: str, filters_key: str, recipes: list[dict]) -> None:
    with db.connect() as c:
        # a replaced list keeps its rows (position NULL) so its recipes still count as recently shown
        c.execute("UPDATE recipe_lists SET position=NULL WHERE week=? AND filters_key=?", (week, filters_key))
        c.executemany(
            "INSERT INTO recipe_lists(week,filters_key,recipe_id,title,image,position) VALUES(?,?,?,?,?,?)",
            [(week, filters_key, r["id"], r["title"], r.get("image"), n) for n, r in enumerate(recipes)])


def load_list(week: str, filters_key: str) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT recipe_id AS id, title FROM recipe_lists WHERE week=? AND filters_key=? "
                         "AND position IS NOT NULL ORDER BY position", (week, filters_key)).fetchall()
    return [dict(r) for r in rows]


def known_title(recipe_id: str) -> str | None:
    with db.connect() as c:
        row = c.execute("SELECT title FROM recipe_lists WHERE recipe_id=? ORDER BY rowid DESC LIMIT 1",
                        (recipe_id,)).fetchone()
    return row["title"] if row else None


def resting() -> set[str]:
    """Recipes shown, picked or skipped too recently to suggest again."""
    with db.connect() as c:
        out = {r["recipe_id"] for r in c.execute("SELECT recipe_id FROM recipe_lists WHERE ts >= ?",
                                                 (_ago(REST_DAYS["shown"]),))}
        for choice in CHOICES:
            out |= {r["recipe_id"] for r in c.execute(
                "SELECT recipe_id FROM recipe_choices WHERE choice=? AND ts >= ? AND recipe_id IS NOT NULL",
                (choice, _ago(REST_DAYS[choice])))}
    return out


def record_choice(recipe_id: str | None, title: str, choice: str, note: str | None) -> None:
    with db.connect() as c:
        c.execute("INSERT INTO recipe_choices(recipe_id,title,choice,note) VALUES(?,?,?,?)",
                  (recipe_id, title, choice, note))


def choices(limit: int = 40) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT substr(ts,1,10) AS date, recipe_id AS id, title, choice, note FROM recipe_choices "
                         "ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
    return [{k: v for k, v in dict(r).items() if v is not None} for r in rows]


def cached_recipe(recipe_id: str) -> dict | None:
    with db.connect() as c:
        row = c.execute("SELECT data FROM recipe_cache WHERE recipe_id=? AND ts >= ?",
                        (recipe_id, _ago(CACHE_DAYS))).fetchone()
    return json.loads(row["data"]) if row else None


def cache_recipe(recipe_id: str, data: dict) -> None:
    if not recipe_id.startswith("themealdb:"):
        raise ValueError("only TheMealDB recipes may be stored in full")
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO recipe_cache(recipe_id,data) VALUES(?,?)", (recipe_id, json.dumps(data)))
