"""Turn Skylight's JSON:API responses into small rows. Pure functions, no network."""
import datetime as dt
import re
from zoneinfo import ZoneInfo

MAX_TEXT = 300


def compact(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", [], {}, False)}


def _rel_ids(item: dict, *names: str) -> list[str]:
    out = []
    for name in names:
        data = ((item.get("relationships") or {}).get(name) or {}).get("data")
        for ref in data if isinstance(data, list) else [data] if data else []:
            if str(ref["id"]) not in out:
                out.append(str(ref["id"]))
    return out


def names_by_id(categories: list[dict]) -> dict[str, str]:
    return {str(c["id"]): c["attributes"].get("label") for c in categories}


def family(categories: list[dict]) -> dict:
    """People are categories linked to a profile; the rest are plain calendar labels such as Birthdays."""
    people, labels = [], []
    for c in categories:
        a = c["attributes"]
        row = {"id": str(c["id"]), "name": a.get("label")}
        (people if a.get("linked_to_profile") else labels).append(row)
    return {"people": people, "labels": labels}


def local(ts: str | None, tz: ZoneInfo) -> str | None:
    if not ts:
        return None
    t = dt.datetime.fromisoformat(ts)
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)  # Skylight treats bare times as UTC
    return t.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def event(item: dict, names: dict[str, str], tz: ZoneInfo) -> dict:
    a = item["attributes"]
    all_day = bool(a.get("all_day"))

    def when(ts: str | None) -> str | None:
        # All-day events come as UTC midnight; converting them would move them to the day before.
        return (ts[:10] if ts else None) if all_day else local(ts, tz)

    return compact({
        "id": str(item["id"]), "title": a.get("summary"),
        "start": when(a.get("starts_at")), "end": when(a.get("ends_at")), "all_day": all_day,
        "who": [names.get(i) or i for i in _rel_ids(item, "categories", "category")],
        "location": a.get("location"), "notes": (a.get("description") or "")[:MAX_TEXT],
        "repeats": bool(a.get("recurring")), "source": a.get("source"),
    })


def chore(item: dict, names: dict[str, str], today: str) -> dict:
    a = item["attributes"]
    done = a.get("status") == "complete"
    return compact({
        "id": str(item["id"]), "chore": a.get("summary"), "date": a.get("start"), "time": a.get("start_time"),
        "who": [names.get(i) or i for i in _rel_ids(item, "category")],
        "done": done, "late": not done and bool(a.get("start")) and a["start"] < today,
        "up_for_grabs": bool(a.get("up_for_grabs")), "routine": bool(a.get("routine")),
        "repeats": bool(a.get("recurring")), "points": a.get("reward_points"),
        "notes": (a.get("description") or "")[:MAX_TEXT],
    })


def recipe_parts(description: str | None) -> tuple[list[str], list[str]]:
    """(ingredients, steps) from a recipe's text. Both are empty when it isn't laid out the way the app does it."""
    found: dict[str, list[str]] = {"ingredients": [], "instructions": []}
    part = None
    for line in (description or "").splitlines():
        heading = re.fullmatch(r"\W*(ingredients|instructions)\W*", line, re.I)
        if heading:
            part = heading.group(1).lower()
        elif part == "ingredients":
            if bullet := re.match(r"\s*[-*•]\s+(.+)", line):
                found[part].append(bullet.group(1).strip())
        elif part and line.strip():
            found[part].append(re.sub(r"^\s*(\d+[.)]|[-*•])\s+", "", line).strip())
    return found["ingredients"], found["instructions"]


def recipe(item: dict, categories: dict[str, str]) -> dict:
    a = item["attributes"]
    ingredients, steps = recipe_parts(a.get("description"))
    return compact({"id": str(item["id"]), "title": a.get("summary"),
                    "meal": next((categories.get(i) for i in _rel_ids(item, "meal_category")), None),
                    "ingredients": ingredients, "steps": steps,
                    "text": "" if ingredients or steps else (a.get("description") or "")[:2000]})


def meals(body: dict, categories: dict[str, str], first: str, last: str) -> list[dict]:
    """One row per date. A planned meal can cover several dates, and takes missing details from its recipe."""
    known = {str(i["id"]): i["attributes"] for i in body.get("included") or [] if i.get("type") == "meal_recipe"}
    rows = []
    for item in body["data"]:
        a = item["attributes"]
        recipe_id = next(iter(_rel_ids(item, "meal_recipe")), None)
        from_recipe = known.get(recipe_id, {})
        ingredients = recipe_parts(a.get("description"))[0] or recipe_parts(from_recipe.get("description"))[0]
        for day in a.get("instances") or []:
            if first <= day <= last:
                rows.append(compact({
                    "id": str(item["id"]), "date": day,
                    "meal": next((categories.get(i) for i in _rel_ids(item, "meal_category")), None),
                    "title": a.get("summary") or from_recipe.get("summary") or "(no title)", "recipe_id": recipe_id,
                    "ingredients": ingredients, "note": (a.get("note") or "")[:MAX_TEXT],
                    "repeats": bool(a.get("recurring"))}))
    return sorted(rows, key=lambda r: r["date"])


def list_row(item: dict) -> dict:
    a = item["attributes"]
    return compact({"id": str(item["id"]), "name": a.get("label"), "kind": a.get("kind"),
                    "default_grocery_list": bool(a.get("default_grocery_list")),
                    "items_including_checked": len(_rel_ids(item, "list_items"))})


def list_items(items: list[dict], include_checked: bool) -> list[dict]:
    rows = []
    for i in sorted(items, key=lambda i: i["attributes"].get("position") or 0):
        a = i["attributes"]
        checked = a.get("status") == "completed"
        if include_checked or not checked:
            rows.append(compact({"id": str(i["id"]), "item": a.get("label"), "section": a.get("section"),
                                 "checked": checked}))
    return rows
