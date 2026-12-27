"""Skylight Calendar module: register(mcp) adds the skylight_* tools (unofficial API).

Reads happen straight away. Changes are previewed first and sent only by skylight_confirm; see changes.py."""
import datetime as dt
import json
import logging
import re
from zoneinfo import ZoneInfo

import config
from . import changes, shape
from .auth import SkylightError
from .changes import Request
from .client import SkylightClient

log = logging.getLogger("skylight")

MAX_RANGE_DAYS = 92
client = SkylightClient()
pending = changes.Pending()


def _tz() -> ZoneInfo:
    return ZoneInfo(config.SKYLIGHT_TZ)


def today() -> dt.date:
    return dt.datetime.now(_tz()).date()


def _date(s: str | None, default: dt.date) -> dt.date:
    if not s:
        return default
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise ValueError(f"Bad date {s!r}; use YYYY-MM-DD")


def _range(start: str | None, end: str | None, default_days: int) -> tuple[dt.date, dt.date]:
    s = _date(start, today())
    e = _date(end, s + dt.timedelta(days=default_days - 1))
    if s > e:
        raise ValueError("start_date is after end_date")
    if (e - s).days + 1 > MAX_RANGE_DAYS:
        raise ValueError(f"Range too long; max {MAX_RANGE_DAYS} days")
    return s, e


def connected() -> bool:
    """Whether Skylight has been set up here (doesn't check that the session still works)."""
    return client.auth.password_configured or client.auth.load() is not None


async def _run(coro) -> str:
    """Await a tool body; turn failures into readable messages."""
    try:
        return json.dumps(await coro, separators=(",", ":"), ensure_ascii=False)
    except (SkylightError, ValueError) as e:
        return f"Skylight: {e}"
    except (KeyError, TypeError, AttributeError, IndexError) as e:
        log.exception("skylight shape error")
        return (f"Skylight returned data in an unexpected shape ({type(e).__name__}). Its unofficial API may have "
                "changed; modules/skylight needs a look.")


# ---------- tool bodies ----------
async def status() -> dict:
    out = {"password_configured": client.auth.password_configured, "timezone": config.SKYLIGHT_TZ}
    try:
        out["calendars"] = await client.frames()
        out["using"] = await client.frame_id()
        out["ok"] = True
    except SkylightError as e:
        out.update(ok=False, problem=str(e))
    return out


async def _categories() -> list[dict]:
    return (await client.frame_get("categories"))["data"]


async def family() -> dict:
    return shape.family(await _categories())


async def events(start_date: str | None, end_date: str | None) -> dict:
    s, e = _range(start_date, end_date, 7)
    names = shape.names_by_id(await _categories())
    body = await client.frame_get("calendar_events", {
        "date_min": s.isoformat(), "date_max": (e + dt.timedelta(days=1)).isoformat(),  # date_max is exclusive
        "timezone": config.SKYLIGHT_TZ, "include": "categories"})
    rows = sorted((shape.event(i, names, _tz()) for i in body["data"]), key=lambda r: r.get("start") or "")
    return {"from": s.isoformat(), "to": e.isoformat(), "timezone": config.SKYLIGHT_TZ, "count": len(rows),
            "events": rows}


async def chores(start_date: str | None, end_date: str | None, include_late: bool) -> dict:
    s, e = _range(start_date, end_date, 1)
    names = shape.names_by_id(await _categories())
    # Whether `before` includes its own day isn't documented, so ask for one extra day and trim it here.
    body = await client.frame_get("chores", {
        "after": s.isoformat(), "before": (e + dt.timedelta(days=1)).isoformat(),
        "include_late": str(include_late).lower(), "include_up_for_grabs": "true"})
    rows = [shape.chore(i, names, today().isoformat()) for i in body["data"]]
    rows = [r for r in rows if not r.get("date") or r["date"] <= e.isoformat()]
    rows.sort(key=lambda r: (r.get("date") or "9999", r.get("time") or "", r.get("chore") or ""))
    return {"from": s.isoformat(), "to": e.isoformat(), "count": len(rows), "chores": rows}


async def lists() -> dict:
    return {"lists": [shape.list_row(i) for i in (await client.frame_get("lists"))["data"]]}


async def _find_list(list_name: str | None) -> dict:
    found = (await lists())["lists"]
    if list_name:
        want = list_name.strip().lower()
        match = [x for x in found if x["id"] == want or (x.get("name") or "").lower() == want] or \
                [x for x in found if want in (x.get("name") or "").lower()]
    else:
        match = [x for x in found if x.get("default_grocery_list")]
    if len(match) != 1:
        problem = "matches several lists" if match else "doesn't match a list"
        raise ValueError(f"{list_name or 'The default grocery list'!r} {problem}. Lists: "
                         + (", ".join(f"{x.get('name')} ({x['id']})" for x in found) or "none"))
    return match[0]


async def _items(list_id: str) -> list[dict]:
    return shape.list_items((await client.frame_get(f"lists/{list_id}/list_items"))["data"], True)


async def list_items(list_name: str | None, include_checked: bool) -> dict:
    found = await _find_list(list_name)
    items = [i for i in await _items(found["id"]) if include_checked or not i.get("checked")]
    return {"list": found.get("name"), "list_id": found["id"], "count": len(items), "items": items}


async def _meal_categories() -> dict[str, str]:
    """Breakfast, Lunch, Dinner, Snack by id."""
    return shape.names_by_id((await client.frame_get("meals/categories"))["data"])


async def _recipes(categories: dict[str, str]) -> list[dict]:
    body = await client.frame_get("meals/recipes", {"include": "meal_category"})
    return [shape.recipe(i, categories) for i in body["data"]]


async def recipes(name: str | None) -> dict:
    rows = await _recipes(await _meal_categories())
    if not name:
        return {"count": len(rows), "recipes": [{k: r[k] for k in ("id", "title", "meal") if k in r} for r in rows]}
    want = name.strip().lower()
    hits = [r for r in rows if r["id"] == want] or [r for r in rows if want in (r.get("title") or "").lower()]
    if not hits:
        raise ValueError(f"No saved recipe matches {name!r}")
    return {"count": len(hits), "recipes": hits[:5]}


async def _meals(first: dt.date, last: dt.date, categories: dict[str, str]) -> list[dict]:
    body = await client.frame_get("meals/sittings", {
        "date_min": first.isoformat(), "date_max": (last + dt.timedelta(days=1)).isoformat(),  # exclusive
        "include": "meal_category,meal_recipe"})
    return shape.meals(body, categories, first.isoformat(), last.isoformat())


async def meals(start_date: str | None, end_date: str | None) -> dict:
    s, e = _range(start_date, end_date, 7)
    rows = await _meals(s, e, await _meal_categories())
    return {"from": s.isoformat(), "to": e.isoformat(), "count": len(rows), "meals": rows}


# ---------- changes: preview, then confirm ----------
def _preview(requests: list[Request], warnings: list[str] | None = None, details: dict | None = None,
             on_done=None) -> dict:
    out = {"status": "PREVIEW ONLY: nothing has changed yet", "will_do": [r.label for r in requests]}
    if details:
        out["details"] = shape.compact(details)
    if warnings:
        out["warnings"] = warnings
    out["change_id"] = pending.add(requests, on_done)
    out["next_step"] = ("Show the user every line and warning. Only after they say yes, call skylight_confirm with "
                        "this change_id. If they want something different, preview again.")
    return out


async def confirm(change_id: str) -> dict:
    requests, on_done = pending.take(change_id)
    done = []
    for r in requests:
        try:
            body = r.body
            if r.uses:
                field, earlier = r.uses
                if not earlier.created:
                    raise SkylightError("Skylight didn't say which recipe it just saved. Preview this again to finish.")
                body = {**(body or {}), field: earlier.created}
            r.created = await client.write(r.method, r.path, body, r.params)
        except SkylightError as e:
            return {"ok": False, "done": done, "failed": r.label, "problem": str(e),
                    "not_tried": [x.label for x in requests[len(done) + 1:]]}
        done.append(r.label)
    if on_done:
        on_done()
    return {"ok": True, "done": done}


async def add_list_items(items: list[str], list_name: str | None, section: str | None) -> dict:
    names = [changes.text(i, "item", 200, required=True) for i in items]
    if not 1 <= len(names) <= changes.MAX_ITEMS:
        raise ValueError(f"Give 1 to {changes.MAX_ITEMS} items")
    section = changes.text(section, "section", 100)
    found = await _find_list(list_name)
    there = {(i.get("item") or "").lower() for i in await _items(found["id"]) if not i.get("checked")}
    warnings = [f"{n} is already on this list" for n in names if n.lower() in there]
    if len({n.lower() for n in names}) < len(names):
        warnings.append("The same item is listed more than once")
    return _preview([Request("POST", f"lists/{found['id']}/list_items", {"label": n, "section": section},
                             f"Add to {found.get('name')}: {n}") for n in names], warnings)


async def check_list_items(items: list[str], list_name: str | None, checked: bool) -> dict:
    if not 1 <= len(items) <= changes.MAX_ITEMS:
        raise ValueError(f"Give 1 to {changes.MAX_ITEMS} items")
    found = await _find_list(list_name)
    rows = [i for i in await _items(found["id"]) if bool(i.get("checked")) != checked]
    picked = []
    for want in (i.strip().lower() for i in items):
        hits = [r for r in rows if r["id"] == want] or [r for r in rows if (r.get("item") or "").lower() == want]
        if len(hits) != 1:
            state = "unchecked" if checked else "checked"
            raise ValueError(f"{want!r} {'matches several' if hits else 'matches no'} {state} items on "
                             f"{found.get('name')}; use an id from skylight_list_items")
        if hits[0] not in picked:
            picked.append(hits[0])
    return _preview([Request("PUT", f"lists/{found['id']}/list_items/{r['id']}",
                             {"status": "completed" if checked else "pending"},
                             f"{'Check off' if checked else 'Uncheck'} on {found.get('name')}: {r['item']}")
                     for r in picked])


async def add_event(title: str, start: str, end: str | None, who: list[str] | None, location: str | None,
                    notes: str | None, repeat: str | None, repeat_days: list[str] | None,
                    repeat_until: str | None) -> dict:
    people = changes.pick_people(who, await _categories())
    body = changes.event_body(title, start, end, people, location, notes, repeat, repeat_days, repeat_until, _tz())
    day = body["starts_at"][:10]
    warnings = [f"{e['title']} is already on the calendar at {e['start']}" for e in (await events(day, day))["events"]
                if (e.get("title") or "").lower() == body["summary"].lower()]
    if day < today().isoformat():
        warnings.append("This date is in the past")
    if not people:
        warnings.append("Not assigned to anyone")
    fmt = "%a %b %d %Y" if body["all_day"] else "%a %b %d %Y %H:%M"
    first, last = (dt.datetime.fromisoformat(body[k]).strftime(fmt) for k in ("starts_at", "ends_at"))
    when = f"{first} (all day)" if body["all_day"] and first == last else f"{first} to {last}"
    return _preview([Request("POST", "calendar_events", body, f"Add event: {body['summary']}, {when}")], warnings, {
        "who": [p["name"] for p in people], "location": body["location"], "notes": body["description"],
        "repeats": (body["rrule"] or [None])[0], "timezone": body["timezone"]})


async def add_chore(chore: str, who: list[str] | None, start_date: str | None, time_of_day: str | None,
                    repeat: str | None, repeat_days: list[str] | None, repeat_until: str | None, points: int | None,
                    notes: str | None, up_for_grabs: bool) -> dict:
    people = changes.pick_people(who, await _categories())
    start = _date(start_date, today())
    body = changes.chore_body(chore, people, start, time_of_day, repeat, repeat_days, repeat_until, points, notes,
                              up_for_grabs)
    day = start.isoformat()
    names = {p["name"] for p in people}
    warnings = [f"{r['chore']} is already there for {', '.join(r.get('who', [])) or 'anyone'} on {day}"
                for r in (await chores(day, day, False))["chores"]
                if (r.get("chore") or "").lower() == body["summary"].lower()
                and (up_for_grabs or names & set(r.get("who", [])))]
    if start < today():
        warnings.append("This date is in the past")
    return _preview([Request("POST", "chores/create_multiple", body,
                             f"Add chore: {body['summary']}, starting {start:%a %b %d %Y}")], warnings, {
        "who": [p["name"] for p in people] or ["up for grabs"], "time": time_of_day, "routine": body["routine"],
        "repeats": (body["recurrence_set"] or [None])[0], "points": points, "notes": body["description"]})


async def _find_chore(chore: str, date: str | None) -> tuple[dict, str]:
    want = chore.strip().lower()
    stamped = re.match(r"\d+-(\d{4}-\d\d-\d\d)", want)  # ids of repeating chores carry their own date
    day = _date(stamped.group(1) if stamped else date, today()).isoformat()
    rows = [r for r in (await chores(day, day, False))["chores"] if r.get("date") in (None, day)]
    hits = [r for r in rows if r["id"] == want] or [r for r in rows if (r.get("chore") or "").lower() == want]
    if len(hits) != 1:
        raise ValueError(f"{chore!r} {'matches several chores' if hits else 'matches no chore'} on {day}; use an id "
                         "and date from skylight_chores")
    return hits[0], day


async def mark_chore(chore: str, date: str | None, done: bool, who: str | None) -> dict:
    row, day = await _find_chore(chore, date)
    if bool(row.get("done")) == done:
        raise ValueError(f"{row['chore']} on {day} is already {'done' if done else 'not done'}")
    person = changes.pick_people([who], await _categories())[0] if who else None
    return _preview([changes.completion(row, done, person)])


NO_UNDO = "Deleting can't be undone"


async def delete_list_items(items: list[str], list_name: str | None) -> dict:
    if not 1 <= len(items) <= changes.MAX_ITEMS:
        raise ValueError(f"Give 1 to {changes.MAX_ITEMS} items")
    found = await _find_list(list_name)
    rows = await _items(found["id"])
    picked = []
    for want in (i.strip().lower() for i in items):
        hits = [r for r in rows if r["id"] == want] or [r for r in rows if (r.get("item") or "").lower() == want]
        if len(hits) != 1:
            raise ValueError(f"{want!r} {'matches several items' if hits else 'matches nothing'} on "
                             f"{found.get('name')}; use an id from skylight_list_items (include_checked=true)")
        if hits[0] not in picked:
            picked.append(hits[0])
    return _preview([Request("DELETE", f"lists/{found['id']}/list_items/{r['id']}", None,
                             f"DELETE from {found.get('name')}: {r['item']}{' (checked off)' if r.get('checked') else ''}")
                     for r in picked], [NO_UNDO])


async def delete_event(event: str, date: str, scope: str | None) -> dict:
    day = _date(date, today()).isoformat()
    want = event.strip().lower()
    rows = (await events(day, day))["events"]
    hits = [r for r in rows if r["id"] == want] or [r for r in rows if (r.get("title") or "").lower() == want]
    if len(hits) != 1:
        raise ValueError(f"{event!r} {'matches several events' if hits else 'matches no event'} on {day}; use an id "
                         "and date from skylight_events")
    return _preview([changes.delete_event(hits[0], scope)], [NO_UNDO])


async def delete_chore(chore: str, date: str | None, scope: str | None) -> dict:
    row, _ = await _find_chore(chore, date)
    return _preview([changes.delete_chore(row, scope)], [NO_UNDO])


async def delete_meal(meal: str, date: str, scope: str | None) -> dict:
    day = _date(date, today())
    want = meal.strip().lower()
    rows = await _meals(day, day, await _meal_categories())
    hits = [r for r in rows if r["id"] == want] or [r for r in rows if r["title"].lower() == want]
    if len(hits) != 1:
        raise ValueError(f"{meal!r} {'matches several meals' if hits else 'matches no planned meal'} on {day}; use an "
                         "id and date from skylight_meals")
    return _preview([changes.delete_meal(hits[0], scope)], [NO_UNDO])


async def delete_recipe(recipe: str) -> dict:
    want = recipe.strip().lower()
    rows = await _recipes(await _meal_categories())
    hits = [r for r in rows if r["id"] == want] or [r for r in rows if (r.get("title") or "").lower() == want]
    if len(hits) != 1:
        raise ValueError(f"{recipe!r} {'matches several recipes' if hits else 'matches no recipe'}; use an id from "
                         "skylight_recipes")
    return _preview([Request("DELETE", f"meals/recipes/{hits[0]['id']}", None, f"DELETE recipe: {hits[0]['title']}")],
                    [NO_UNDO, "Meals already planned with it may lose their recipe"])


def register(mcp) -> None:
    @mcp.tool()
    async def skylight_status() -> str:
        """Whether the server can sign in to Skylight, and which calendar it reads. Use when another
        skylight_* tool fails."""
        return await _run(status())

    @mcp.tool()
    async def skylight_family() -> str:
        """People on the Skylight calendar, plus its other labels (such as Birthdays)."""
        return await _run(family())

    @mcp.tool()
    async def skylight_events(start_date: str | None = None, end_date: str | None = None) -> str:
        """Family calendar events on the Skylight, including ones synced from Google and other calendars
        (see source). Times are local.

        Args:
            start_date: YYYY-MM-DD (defaults to today)
            end_date: YYYY-MM-DD, inclusive (defaults to 7 days in total; max 92)
        """
        return await _run(events(start_date, end_date))

    @mcp.tool()
    async def skylight_chores(start_date: str | None = None, end_date: str | None = None,
                              include_late: bool = False) -> str:
        """Chores and routines on the Skylight: who, when, done or not, and reward points.

        Args:
            start_date: YYYY-MM-DD (defaults to today)
            end_date: YYYY-MM-DD, inclusive (defaults to start_date; max 92 days)
            include_late: Also return unfinished chores from earlier days (can go back months)
        """
        return await _run(chores(start_date, end_date, include_late))

    @mcp.tool()
    async def skylight_lists() -> str:
        """All Skylight lists (shopping, to-do, other) and which one is the default grocery list."""
        return await _run(lists())

    @mcp.tool()
    async def skylight_list_items(list_name: str | None = None, include_checked: bool = False) -> str:
        """Items on one Skylight list. With no list_name, reads the default grocery list.

        Args:
            list_name: List name (or part of it) or id from skylight_lists
            include_checked: Also return items already checked off
        """
        return await _run(list_items(list_name, include_checked))

    @mcp.tool()
    async def skylight_recipes(name: str | None = None) -> str:
        """Recipes saved on the Skylight. Without a name, lists them all; with one, gives the ingredients and steps.

        Args:
            name: Part of a recipe's title, or its id
        """
        return await _run(recipes(name))

    @mcp.tool()
    async def skylight_meals(start_date: str | None = None, end_date: str | None = None) -> str:
        """The meal plan on the Skylight, with ingredients where the recipe has them. To add to it, use
        grocery_plan_meal.

        Args:
            start_date: YYYY-MM-DD (defaults to today)
            end_date: YYYY-MM-DD, inclusive (defaults to 7 days in total; max 92)
        """
        return await _run(meals(start_date, end_date))

    @mcp.tool()
    async def skylight_delete_meal(meal: str, date: str, scope: str | None = None) -> str:
        """Preview taking one meal off the meal plan. The recipe itself stays. Deletes nothing until skylight_confirm.

        Args:
            meal: Exact title, or id from skylight_meals
            date: YYYY-MM-DD
            scope: Repeating meals only, and ask the user: one, future or all
        """
        return await _run(delete_meal(meal, date, scope))

    @mcp.tool()
    async def skylight_delete_recipe(recipe: str) -> str:
        """Preview permanently deleting one saved recipe. Deletes nothing until skylight_confirm.

        Args:
            recipe: Exact title, or id from skylight_recipes
        """
        return await _run(delete_recipe(recipe))

    @mcp.tool()
    async def skylight_add_list_items(items: list[str], list_name: str | None = None,
                                      section: str | None = None) -> str:
        """Preview adding items to a Skylight list. Changes nothing until skylight_confirm.

        Args:
            items: Item names, one per entry
            list_name: List name or id (defaults to the default grocery list)
            section: Optional group within the list, such as Produce
        """
        return await _run(add_list_items(items, list_name, section))

    @mcp.tool()
    async def skylight_check_list_items(items: list[str], list_name: str | None = None, checked: bool = True) -> str:
        """Preview checking items off a Skylight list (or unchecking them). Changes nothing until skylight_confirm.

        Args:
            items: Exact item names, or ids from skylight_list_items
            list_name: List name or id (defaults to the default grocery list)
            checked: False to uncheck
        """
        return await _run(check_list_items(items, list_name, checked))

    @mcp.tool()
    async def skylight_add_event(title: str, start: str, end: str | None = None, who: list[str] | None = None,
                                 location: str | None = None, notes: str | None = None, repeat: str | None = None,
                                 repeat_days: list[str] | None = None, repeat_until: str | None = None) -> str:
        """Preview adding an event to the Skylight calendar. Changes nothing until skylight_confirm.
        Events can't be edited from here, so check the date and time with the user.

        Args:
            title: Event name
            start: YYYY-MM-DDTHH:MM in local time, or YYYY-MM-DD for an all-day event
            end: Same format as start (defaults to one hour later, or the same day)
            who: Family member names or labels from skylight_family
            location: Optional place
            notes: Optional details
            repeat: daily, weekly or monthly
            repeat_days: With weekly: any of MO TU WE TH FR SA SU; must include the start day
            repeat_until: Last date, YYYY-MM-DD
        """
        return await _run(add_event(title, start, end, who, location, notes, repeat, repeat_days, repeat_until))

    @mcp.tool()
    async def skylight_add_chore(chore: str, who: list[str] | None = None, start_date: str | None = None,
                                 time_of_day: str | None = None, repeat: str | None = None,
                                 repeat_days: list[str] | None = None, repeat_until: str | None = None,
                                 points: int | None = None, notes: str | None = None,
                                 up_for_grabs: bool = False) -> str:
        """Preview adding a chore or routine step. Changes nothing until skylight_confirm.

        Args:
            chore: What to do
            who: Family member names from skylight_family (required unless up_for_grabs)
            start_date: First day, YYYY-MM-DD (defaults to today)
            time_of_day: HH:MM (24-hour), or morning/afternoon/evening to make it a routine step
            repeat: daily, weekly or monthly (routine steps default to daily)
            repeat_days: With weekly: any of MO TU WE TH FR SA SU; must include the start day
            repeat_until: Last date, YYYY-MM-DD
            points: Reward stars (0-1000; rewards need Skylight Plus)
            notes: Optional details
            up_for_grabs: Anyone can do it, instead of assigning it
        """
        return await _run(add_chore(chore, who, start_date, time_of_day, repeat, repeat_days, repeat_until, points,
                                    notes, up_for_grabs))

    @mcp.tool()
    async def skylight_mark_chore(chore: str, date: str | None = None, done: bool = True,
                                  who: str | None = None) -> str:
        """Preview marking one chore done (or not done). Changes nothing until skylight_confirm.

        Args:
            chore: Exact chore name, or its id from skylight_chores
            date: The chore's date, YYYY-MM-DD (defaults to today)
            done: False to undo
            who: Only for up-for-grabs chores: who did it
        """
        return await _run(mark_chore(chore, date, done, who))

    @mcp.tool()
    async def skylight_delete_list_items(items: list[str], list_name: str | None = None) -> str:
        """Preview permanently deleting items from a Skylight list. Deletes nothing until skylight_confirm.
        If the user only means they're finished with an item, use skylight_check_list_items instead.

        Args:
            items: Exact item names, or ids from skylight_list_items
            list_name: List name or id (defaults to the default grocery list)
        """
        return await _run(delete_list_items(items, list_name))

    @mcp.tool()
    async def skylight_delete_event(event: str, date: str, scope: str | None = None) -> str:
        """Preview permanently deleting one event made on the Skylight. Deletes nothing until skylight_confirm.
        Events synced from another calendar can't be deleted here.

        Args:
            event: Exact title, or id from skylight_events
            date: The event's date, YYYY-MM-DD
            scope: Repeating events only, and ask the user: one (only this date), future (this date and later) or
                all (the whole series)
        """
        return await _run(delete_event(event, date, scope))

    @mcp.tool()
    async def skylight_delete_chore(chore: str, date: str | None = None, scope: str | None = None) -> str:
        """Preview permanently deleting one chore or routine step. Deletes nothing until skylight_confirm.
        If the user only means it's finished, use skylight_mark_chore instead.

        Args:
            chore: Exact chore name, or its id from skylight_chores
            date: The chore's date, YYYY-MM-DD (defaults to today)
            scope: Repeating chores only, and ask the user: one (only this date), future (this date and later) or
                all (the whole series; the only choice for routine steps)
        """
        return await _run(delete_chore(chore, date, scope))

    @mcp.tool()
    async def skylight_confirm(change_id: str) -> str:
        """Apply one previewed change to the family's Skylight. Call only after the user has seen that preview and
        said yes. Works once per preview. If it reports a problem, read the calendar before trying again.

        Args:
            change_id: From the preview the user approved
        """
        return await _run(confirm(change_id))
