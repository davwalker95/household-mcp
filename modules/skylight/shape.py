"""Turn Skylight's JSON:API responses into small rows. Pure functions, no network."""
import datetime as dt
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
