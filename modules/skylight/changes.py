"""Building Skylight changes and holding them until they're confirmed.

Nothing is sent when a change is proposed. It waits here under a one-time id, and only skylight_confirm sends it,
exactly as previewed. The server can't prove a person said yes; the split makes Claude show the change first.
Request formats come from the projects credited in THIRD_PARTY_NOTICES.md.
"""
import datetime as dt
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from zoneinfo import ZoneInfo

CHANGE_TTL = 30 * 60
MAX_PENDING = 50
MAX_ITEMS = 50
WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
ROUTINE_HOURS = {"morning": 6, "afternoon": 14, "evening": 20}  # the only hours Skylight accepts for routines


@dataclass
class Request:
    method: str
    path: str  # under /api/frames/<id>/
    body: dict | None
    label: str  # shown to the user
    params: dict | None = None
    uses: tuple[str, "Request"] | None = None  # (body field, earlier request): filled with the id that one created
    created: str | None = None


class Pending:
    def __init__(self):
        self._items: dict[str, tuple[float, list[Request], Callable[[], None] | None]] = {}

    def add(self, requests: list[Request], on_done: Callable[[], None] | None = None) -> str:
        """on_done runs once every request has gone through."""
        now = time.time()
        self._items = {k: v for k, v in self._items.items() if v[0] > now}
        while len(self._items) >= MAX_PENDING:
            self._items.pop(next(iter(self._items)))
        change_id = secrets.token_hex(4)
        self._items[change_id] = (now + CHANGE_TTL, requests, on_done)
        return change_id

    def take(self, change_id: str) -> tuple[list[Request], Callable[[], None] | None]:
        """Single use: removed before anything is sent, so the same change can't be applied twice."""
        expiry, requests, on_done = self._items.pop(change_id.strip(), (0, [], None))
        if expiry < time.time():
            raise ValueError("That change was already applied, has expired (30 minutes) or doesn't exist. "
                             "Check the calendar, then preview it again if it's still needed.")
        return requests, on_done


# ---------- field checks ----------
def text(value: str | None, field: str, limit: int, required: bool = False) -> str | None:
    value = (value or "").strip()
    if not value:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if len(value) > limit:
        raise ValueError(f"{field} is too long (max {limit} characters)")
    return value


def pick_people(who: list[str] | None, categories: list[dict]) -> list[dict]:
    """Match names (or ids) to family members and labels. Never guesses between two matches."""
    known = [{"id": str(c["id"]), "name": c["attributes"].get("label") or ""} for c in categories]
    out = []
    for w in who or []:
        want = w.strip().lower()
        hits = [k for k in known if want and (k["id"] == want or k["name"].lower() == want)] or \
               [k for k in known if want and k["name"].lower().startswith(want)]
        if len(hits) != 1:
            raise ValueError(f"{w!r} {'matches several people' if hits else 'is not on this Skylight'}. "
                             f"Choose from: {', '.join(k['name'] for k in known) or 'none'}")
        if hits[0] not in out:
            out.append(hits[0])
    return out


def local_time(value: str, tz: ZoneInfo, field: str) -> dt.datetime:
    try:
        t = dt.datetime.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"Bad {field} {value!r}; use YYYY-MM-DDTHH:MM (local time)")
    if t.tzinfo:
        return t.astimezone(tz)
    t = t.replace(tzinfo=tz)
    if t.astimezone(dt.timezone.utc).astimezone(tz).replace(tzinfo=None) != t.replace(tzinfo=None):
        raise ValueError(f"{field} {value!r} doesn't exist: the clocks skip over it that day")
    return t


def rrule(repeat: str | None, days: list[str] | None, until: str | None, start: dt.date | None,
          hour: int | None = None) -> str | None:
    if not repeat:
        if days or until:
            raise ValueError("repeat_days and repeat_until need repeat")
        return None
    freq = repeat.strip().lower()
    if freq not in ("daily", "weekly", "monthly"):
        raise ValueError("repeat must be daily, weekly or monthly")
    parts = [f"FREQ={freq.upper()}"]
    if days:
        codes = [d.strip().upper()[:2] for d in days]
        if freq != "weekly" or any(c not in WEEKDAYS for c in codes):
            raise ValueError("repeat_days only works with weekly, using MO TU WE TH FR SA SU")
        codes = sorted(set(codes), key=WEEKDAYS.index)
        if start and WEEKDAYS[start.weekday()] not in codes:
            raise ValueError(f"The start date {start} is a {start:%A}, which isn't one of repeat_days; "
                             "start on the first day it should happen")
        parts.append(f"BYDAY={','.join(codes)}")
    if hour is not None:
        parts.append(f"BYHOUR={hour}")
    if until:
        end = dt.date.fromisoformat(until) if re.fullmatch(r"\d{4}-\d\d-\d\d", until) else None
        if not end or (start and end < start):
            raise ValueError("repeat_until must be a YYYY-MM-DD date on or after the start")
        parts.append(f"UNTIL={end:%Y%m%d}")
    return "RRULE:" + ";".join(parts)


# ---------- request bodies ----------
def event_body(title: str, start: str, end: str | None, people: list[dict], location: str | None, notes: str | None,
               repeat: str | None, repeat_days: list[str] | None, repeat_until: str | None, tz: ZoneInfo) -> dict:
    """A date on its own makes an all-day event; a date and time makes a timed one."""
    all_day = bool(re.fullmatch(r"\d{4}-\d\d-\d\d", start.strip()))
    if all_day:
        s = dt.date.fromisoformat(start.strip())
        if end and not re.fullmatch(r"\d{4}-\d\d-\d\d", end.strip()):
            raise ValueError("An all-day event needs an end date without a time")
        e = dt.date.fromisoformat(end.strip()) if end else s
        first = s
    else:
        s = local_time(start, tz, "start")
        # Add the hour in UTC, so it stays an hour across a clock change.
        e = local_time(end, tz, "end") if end else \
            (s.astimezone(dt.timezone.utc) + dt.timedelta(hours=1)).astimezone(tz)
        first = s.date()
    if (e < s) if all_day else (e.timestamp() < s.timestamp()):
        raise ValueError("The event ends before it starts")
    rule = rrule(repeat, repeat_days, repeat_until, first)
    return {
        "summary": text(title, "title", 200, required=True), "kind": "standard",
        "category_ids": [p["id"] for p in people],
        "starts_at": s.isoformat(), "ends_at": e.isoformat(),  # timed: with the offset; Skylight reads bare times as UTC
        "all_day": all_day, "timezone": str(tz), "rrule": [rule] if rule else None,
        "location": text(location, "location", 200), "lat": None, "lng": None,
        "description": text(notes, "notes", 500), "emoji_icon": None,
        "invited_emails": [],  # always empty: a filled list makes Skylight email people
        "calendar_account_id": None, "calendar_id": None, "countdown_enabled": False,
    }


def chore_body(chore: str, people: list[dict], start: dt.date, time_of_day: str | None, repeat: str | None,
               repeat_days: list[str] | None, repeat_until: str | None, points: int | None, notes: str | None,
               up_for_grabs: bool) -> dict:
    if up_for_grabs and people:
        raise ValueError("An up-for-grabs chore can't also be assigned to someone")
    if not up_for_grabs and not people:
        raise ValueError("Say who the chore is for, or make it up for grabs")
    slot = (time_of_day or "").strip().lower()
    routine = slot in ROUTINE_HOURS
    if slot and not routine and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", slot):
        raise ValueError("time_of_day must be HH:MM (24-hour), or morning, afternoon or evening for a routine")
    if routine and up_for_grabs:
        raise ValueError("A routine needs a person; use HH:MM or no time for an up-for-grabs chore")
    if points is not None and not 0 <= points <= 1000:
        raise ValueError("points must be 0 to 1000")
    if routine and not repeat:
        repeat = "daily"  # Skylight requires routines to repeat
    rule = rrule(repeat, repeat_days, repeat_until, start, ROUTINE_HOURS.get(slot))
    return {
        "summary": text(chore, "chore", 200, required=True), "start": start.isoformat(),
        "start_time": slot if slot and not routine else None, "routine": routine, "up_for_grabs": up_for_grabs,
        "recurrence_set": [rule] if rule else None, "recurring_until": repeat_until if rule else None,
        "category_ids": [p["id"] for p in people], "reward_points": points, "emoji_icon": None,
        "description": text(notes, "notes", 500), "timer_seconds": None,
    }


def completion(row: dict, done: bool, person: dict | None) -> Request:
    """row is a shape.chore() row. Skylight wants the series number in the path and the date in the body."""
    body = {"status": "complete" if done else "pending"}
    if row.get("repeats"):
        body["instance_date"] = row["date"]
        if re.search(r"-\d{4}-\d\d-\d\d-\d{4}$", row["id"]) and row.get("time"):
            body["instance_time"] = row["time"]
    if row.get("up_for_grabs"):
        if done and not person:
            raise ValueError(f"{row['chore']!r} is up for grabs; say who did it")
        if person:
            body["category_id"] = person["id"]
    elif person:
        raise ValueError("who is only for up-for-grabs chores; this one is already assigned")
    who = (person or {}).get("name") or ", ".join(row.get("who", [])) or "anyone"
    return Request("PUT", f"chores/{row['id'].split('-')[0]}/completions", body,
                   f"Mark {'done' if done else 'not done'}: {row['chore']} ({who}, {row.get('date') or 'no date'})")


# ---------- recipes and meals ----------
def _lines(values: list[str] | None, field: str, limit: int) -> list[str]:
    values = values or []
    if len(values) > 100:
        raise ValueError(f"Too many {field} (max 100)")
    return [" ".join(text(v, field, limit, required=True).split()) for v in values]


def recipe_text(ingredients: list[str] | None, steps: list[str] | None) -> str | None:
    """The layout Skylight's own app uses, so it shows properly there. shape.recipe_parts() reads it back."""
    ingredients, steps = _lines(ingredients, "ingredients", 200), _lines(steps, "steps", 1000)
    parts = []
    if ingredients:
        parts.append("Ingredients:\n" + "".join(f"- {i}\n" for i in ingredients))
    if steps:
        parts.append("Instructions:\n" + "".join(f"{n}. {s}\n" for n, s in enumerate(steps, 1)))
    return "\n".join(parts) or None


def save_recipe(title: str, description: str | None, category_id: str) -> Request:
    note = "" if description else " (name only)"
    return Request("POST", "meals/recipes", {"meal_category_id": category_id, "summary": title,
                                             "description": description},
                   f"Save recipe: {title}{note}", {"include": "meal_category"})


def plan_meal(title: str, day: dt.date, meal: str, category_id: str, recipe: "str | Request") -> Request:
    """recipe: the id of a saved recipe, or the save_recipe() request that comes before this one."""
    # add_to_grocery_list stays off: only what's actually bought goes on the list, through grocery_sync.
    body = {"meal_category_id": category_id, "add_to_grocery_list": False, "date": day.isoformat()}
    req = Request("POST", "meals/sittings", body, f"Plan {meal.lower()} on {day:%a %b %d}: {title}",
                  {"date_min": day.isoformat(), "date_max": (day + dt.timedelta(days=1)).isoformat(),
                   "include": "meal_category,meal_recipe"})
    if isinstance(recipe, Request):
        req.uses = ("meal_recipe_id", recipe)
    else:
        body["meal_recipe_id"] = recipe
    return req


# ---------- deletes ----------
SCOPES = {"one": "only this date", "future": "this date and every later one", "all": "the WHOLE series, past and future"}


def _scope(row: dict, name: str, scope: str | None) -> str | None:
    """Repeating items need an explicit choice; there is no default to get wrong."""
    if not row.get("repeats"):
        if scope not in (None, "one"):
            raise ValueError(f"{name!r} doesn't repeat, so leave scope out")
        return None
    if scope not in SCOPES:
        raise ValueError(f"{name!r} repeats. Ask the user which to delete, then pass scope: "
                         + "; ".join(f"{k} = {v}" for k, v in SCOPES.items()))
    return scope


def delete_event(row: dict, scope: str | None) -> Request:
    """row is a shape.event() row."""
    name = row.get("title") or "(no title)"
    if row.get("source") != "skylight":
        raise ValueError(f"{name!r} comes from a synced calendar ({row.get('source') or 'unknown'}), so it has to be "
                         "deleted in that calendar's own app")
    scope = _scope(row, name, scope)
    event_id = row["id"]
    if scope == "all":
        event_id = event_id.split("-")[0]
    elif scope and "-" not in event_id:  # a bare series id would delete every date
        raise ValueError(f"Skylight didn't say which date of {name!r} this is; delete it in the Skylight app")
    return Request("DELETE", f"calendar_events/{event_id}", None,
                   f"DELETE event: {name}, {row.get('start')}" + (f" ({SCOPES[scope]})" if scope else ""),
                   {"apply_to": scope} if scope in ("one", "future") else None)


def delete_meal(row: dict, scope: str | None) -> Request:
    """row is one of shape.meals()."""
    scope = _scope(row, row["title"], scope)
    return Request("DELETE", f"meals/sittings/{row['id']}/instances/{row['date']}", None,
                   f"DELETE from the meal plan: {row['title']} ({row.get('meal') or 'meal'}, {row['date']})"
                   + (f" ({SCOPES[scope]})" if scope else ""), {"apply_to": scope} if scope else None)


def delete_chore(row: dict, scope: str | None) -> Request:
    """row is a shape.chore() row."""
    name = row["chore"]
    if row.get("routine") and scope in ("one", "future"):
        raise ValueError(f"{name!r} is a routine step; Skylight can only delete the whole routine step (scope all)")
    scope = _scope(row, name, scope)
    series = row["id"].split("-")[0]
    path = f"{series}-{row['date']}" if scope in ("one", "future") else series
    who = ", ".join(row.get("who", [])) or ("up for grabs" if row.get("up_for_grabs") else "anyone")
    return Request("DELETE", f"chores/{path}", None,
                   f"DELETE chore: {name} ({who}, {row.get('date') or 'no date'})"
                   + (f" ({SCOPES[scope]})" if scope else ""), {"apply_to": scope} if scope else None)
