"""Links the King Soopers flow to the family's Skylight: register(mcp) adds the grocery_* tools.

A grocery run goes:
  grocery_start        read what Skylight says is needed, and anything left over from last time
  grocery_plan_meal    for each recipe picked: remember it and its day (here, not on Skylight yet)
  kroger_* tools       stage -> review -> commit, unchanged
  grocery_good_to_go   once the cart is filled, preview listing it on Skylight under HEADING, with the
                       picked recipes and their days
  skylight_confirm     do it, after the user says they're good to go
  grocery_received     next time: check off what arrived, put back what didn't

Bought items stay unchecked under HEADING so everyone at home can see what's coming. Skylight never blocks the cart:
if it's down, groceries work as before.
"""
import datetime as dt
import json
import textwrap

from modules import recipes, skylight
from modules.kroger import ledger, staging
from modules.kroger.preferences import normalise
from modules.recipes import groceries, sources, store
from modules.skylight import changes, shape
from modules.skylight.auth import SkylightError
from modules.skylight.changes import Request
from storage import db

HEADING = "Ordered from King Soopers"
ASK_DAYS = 7  # how long a filled cart that was never listed keeps being asked about
PLAN_DAYS = 7  # how far ahead a grocery chat looks at the meal plan
MEALS = ("Breakfast", "Lunch", "Dinner", "Snack")


# ---------- what's been listed (this server's own record) ----------
def _unlisted() -> list[tuple[str, str, list[dict]]]:
    """Recently filled carts that were never put on Skylight or dismissed: (basket id, date, lines)."""
    with db.connect() as c:
        rows = c.execute(
            "SELECT id, created FROM baskets WHERE status='committed' "
            "AND created >= strftime('%Y-%m-%dT%H:%M:%SZ','now',?) "
            "AND id NOT IN (SELECT basket_id FROM skylight_orders) ORDER BY created", (f"-{ASK_DAYS} days",)).fetchall()
    return [(r["id"], r["created"][:10], staging.active(staging.load(r["id"])[1])) for r in rows]


def _record(basket_ids: list[str], status: str, todo: list[dict] | None = None) -> None:
    with db.connect() as c:
        for n, basket_id in enumerate(basket_ids):
            c.execute("INSERT OR REPLACE INTO skylight_orders(basket_id, status, todo) VALUES (?,?,?)",
                      (basket_id, status, json.dumps(todo or []) if n == 0 else "[]"))


def _open_todo() -> list[dict]:
    """To-do items that were bought and are waiting to be checked off."""
    with db.connect() as c:
        rows = c.execute("SELECT todo FROM skylight_orders WHERE status='listed'").fetchall()
    return [t for r in rows for t in json.loads(r["todo"])]


def _close_orders() -> None:
    with db.connect() as c:
        c.execute("UPDATE skylight_orders SET status='received' WHERE status='listed'")


# ---------- recipes the user picked ----------
def _picked(status: str) -> list[dict]:
    """Picked recipes that still have a day to come; past days are left out."""
    now = skylight.today().isoformat()
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM planned_meals WHERE status=? ORDER BY id", (status,))]
    for r in rows:
        r["days"] = [d for d in json.loads(r["days"]) if d >= now]
    return [r for r in rows if r["days"]]


def _forget_waiting(title: str) -> int:
    with db.connect() as c:
        ids = [r["id"] for r in c.execute("SELECT id, title FROM planned_meals WHERE status='waiting'")
               if normalise(r["title"]) == normalise(title)]
        c.executemany("DELETE FROM planned_meals WHERE id=?", [(i,) for i in ids])
    return len(ids)


def _mark_listed(picked: list[dict]) -> None:
    """Also records each pick, so the weekly suggestions don't bring it back too soon."""
    for p in picked:
        with db.connect() as c:
            changed = c.execute("UPDATE planned_meals SET status='listed' WHERE id=? AND status='waiting'",
                                (p["id"],)).rowcount
        if changed:
            store.record_choice(p["recipe_id"], p["title"], "picked", None)


async def _suggested(recipe_id: str, title: str) -> tuple[str, list[str] | None, list[str] | None]:
    """(title, ingredients, steps) for a recipe from recipes_get_weekly, holding to what its source lets us keep."""
    if recipe_id.startswith("spoonacular:"):  # its terms allow storing only the name, whatever we were given
        return store.known_title(recipe_id) or title, None, None
    try:
        found = await recipes.lookup(recipe_id)
    except sources.SourceError as e:
        raise ValueError(f"Couldn't get that recipe ({e}); try again") from None
    if not found:
        raise ValueError(f"Unknown recipe_id {recipe_id!r}; use one from recipes_get_weekly, or leave it out")
    return (found["title"], [f"{i['quantity']} {i['name']}".strip()[:200] for i in found["ingredients"]],
            [part for step in found["steps"] for part in textwrap.wrap(step, 1000)])


def plan_meal(title: str, days: list[str], meal: str, ingredients: list[str] | None, steps: list[str] | None,
              recipe_id: str | None = None) -> dict:
    title = " ".join(changes.text(title, "title", 200, required=True).split())
    dates = sorted({skylight._date(d.strip() or "?", skylight.today()) for d in days})
    if not dates:
        raise ValueError("Ask the user which day they plan to make it")
    if dates[0] < skylight.today():
        raise ValueError(f"{dates[0]} is in the past")
    if dates[-1] > skylight.today() + dt.timedelta(days=skylight.MAX_RANGE_DAYS - 1):
        raise ValueError(f"{dates[-1]} is too far ahead; max {skylight.MAX_RANGE_DAYS} days")
    meal = meal.strip().capitalize()
    if meal not in MEALS:
        raise ValueError(f"meal must be one of: {', '.join(MEALS)}")
    description = changes.recipe_text(ingredients, steps)
    replaced = _forget_waiting(title)
    with db.connect() as c:
        c.execute("INSERT INTO planned_meals(title, meal, days, description, recipe_id) VALUES (?,?,?,?,?)",
                  (title, meal, json.dumps([d.isoformat() for d in dates]), description, recipe_id))
    return {"remembered": title, "meal": meal, "days": [f"{d:%a %b %d}" for d in dates],
            **({"replaced_earlier_plan": True} if replaced else {}),
            **({} if description else {"saved_as": "name only, unless a recipe with this name is already on Skylight"}),
            "next_step": "Not on Skylight yet; grocery_good_to_go adds it. Find out which ingredients they already have, "
                         "and stage only what's missing."}


def unplan_meal(title: str) -> dict:
    if not _forget_waiting(title):
        raise ValueError(f"{title!r} isn't waiting to go on Skylight. If it's already there, use skylight_delete_meal")
    return {"forgotten": title, "note": "Skylight and the cart weren't changed."}


async def _meal_changes(picked: list[dict]) -> list[Request]:
    """Save each picked recipe that isn't on Skylight, then plan it. Skips whatever is already there."""
    categories = await skylight._meal_categories()
    by_name = {(v or "").lower(): k for k, v in categories.items()}
    saved: dict[str, str | Request] = {}
    for r in await skylight._recipes(categories):
        saved.setdefault(normalise(r.get("title") or ""), r["id"])
    days = [dt.date.fromisoformat(d) for p in picked for d in p["days"]]
    planned = {(m["date"], normalise(m["title"])) for m in await skylight._meals(min(days), max(days), categories)}
    out = []
    for p in picked:
        name, category = normalise(p["title"]), by_name.get(p["meal"].lower())
        if not category:
            raise ValueError(f"This Skylight has no {p['meal']} meal type")
        if name not in saved:
            saved[name] = changes.save_recipe(p["title"], p["description"], category)
            out.append(saved[name])
        for d in p["days"]:
            if (d, name) not in planned:
                planned.add((d, name))
                out.append(changes.plan_meal(p["title"], dt.date.fromisoformat(d), p["meal"], category, saved[name]))
    return out


async def _meal_plan() -> dict:
    """The coming week's meals, and the names of saved recipes to choose from."""
    categories = await skylight._meal_categories()
    now = skylight.today()
    shopped = {(d, normalise(p["title"])) for p in _picked("listed") for d in p["days"]}
    rows = await skylight._meals(now, now + dt.timedelta(days=PLAN_DAYS - 1), categories)
    return {"planned_meals": [
        shape.compact({"date": m["date"], "meal": m.get("meal"), "title": m["title"], "ingredients": m.get("ingredients"),
                       "already_shopped_for": (m["date"], normalise(m["title"])) in shopped}) for m in rows],
        "saved_recipes": [r.get("title") for r in await skylight._recipes(categories)][:100]}


# ---------- reading Skylight ----------
async def _grocery_list() -> tuple[dict, list[dict], list[dict]]:
    """The default grocery list: (list, still needed, already ordered). Checked-off items are left out."""
    found = await skylight._find_list(None)
    rows = [r for r in await skylight._items(found["id"]) if not r.get("checked")]
    ordered = [r for r in rows if r.get("section") == HEADING]
    return found, [r for r in rows if r.get("section") != HEADING], ordered


def _row(list_id: str, r: dict) -> dict:
    return {"item": r["item"], "skylight_item": f"{list_id}/{r['id']}"}


async def start() -> dict:
    out: dict = {}
    todo = {t["ref"] for t in _open_todo()}
    try:
        found, needed, ordered = await _grocery_list()
        out["on_grocery_list"] = [_row(found["id"], r) for r in needed]
        out["ordered_last_time"] = [r["item"] for r in ordered]
        out["on_to_do_lists"] = [
            row for lst in (await skylight.lists())["lists"] if lst.get("kind") == "to_do"
            for row in (_row(lst["id"], r) for r in await skylight._items(lst["id"]) if not r.get("checked"))
            if row["skylight_item"] not in todo]
    except (SkylightError, ValueError) as e:
        out["skylight_problem"] = f"{e} Tell the user, then carry on with the groceries without it."
    else:
        try:
            out.update(await _meal_plan())
        except (SkylightError, ValueError) as e:  # meals need Skylight Plus; the list doesn't
            out["meal_plan_problem"] = str(e)
    out["recipes_not_on_skylight"] = [{"title": p["title"], "meal": p["meal"], "days": p["days"],
                                       **({"recipe_id": p["recipe_id"]} if p["recipe_id"] else {})}
                                      for p in _picked("waiting")]
    out["weekly_staples"] = [i["item"] for i in groceries.staples()]
    out["carts_not_on_skylight"] = [{"basket_id": b, "date": day, "items": [ln["item"] for ln in lines]}
                                    for b, day, lines in _unlisted()]
    out["already_in_cart"] = [i["item_text"] for i in ledger.current()["items"]]
    steps = []
    if out["carts_not_on_skylight"]:
        steps.append("Ask about carts_not_on_skylight first: if they went ahead, call grocery_good_to_go; if not, "
                     "grocery_dismiss_cart.")
    if out["recipes_not_on_skylight"]:
        steps.append("recipes_not_on_skylight were picked before but never finished: ask if they still want them. "
                     "grocery_good_to_go adds them; grocery_unplan_meal drops one.")
    if out.get("ordered_last_time"):
        steps.append("Ask whether everything in ordered_last_time arrived, then call grocery_received. Until then "
                     "don't buy those again.")
    steps.append("Offer what's on_grocery_list. From on_to_do_lists mention only things to buy, and ask before including "
                 "them. Skip what's already_in_cart unless they want more. Ask if they want anything else. When staging "
                 "one of these, pass its skylight_item on that line of kroger_stage_list.")
    if out.get("planned_meals"):
        steps.append("For planned_meals, ask which ingredients they still need, except already_shopped_for ones: those "
                     "were bought in an earlier run.")
    if out["weekly_staples"]:
        steps.append("Ask which weekly_staples they want this time.")
    steps.append("Ask if they want any recipes this week: from saved_recipes, their own, or new ideas from "
                 "recipes_get_weekly (read recipes_grocery_context first for what's probably at home). For EACH one they "
                 "pick, ask what day they plan to make it, then call grocery_plan_meal.")
    out["next_steps"] = steps
    return out


# ---------- after the cart is filled ----------
async def good_to_go() -> dict:
    carts, picked = _unlisted(), _picked("waiting")
    if not carts and not picked:
        raise ValueError("No filled cart or picked recipe is waiting to go on Skylight")
    meal_changes, warnings = [], []
    if picked:
        try:
            meal_changes = await _meal_changes(picked)
        except (SkylightError, ValueError) as e:
            if not carts:
                raise
            warnings.append(f"The recipes can't be added right now ({e}) They'll be offered again next time.")
            picked = []
    found, needed, ordered = await _grocery_list()
    by_ref = {f"{found['id']}/{r['id']}": r for r in needed}
    listed = {normalise(r["item"]) for r in ordered}
    ordered_refs = {f"{found['id']}/{r['id']}" for r in ordered}
    moves, adds, todo = [], [], []
    path = f"lists/{found['id']}/list_items"
    for ln in (ln for _, _, lines in carts for ln in lines):
        name, ref = normalise(ln["item"]), ln.get("skylight_item") or ""
        if ref and ref not in ordered_refs and not ref.startswith(f"{found['id']}/"):
            todo.append({"ref": ref, "item": ln["item"]})  # a to-do item: checked off once it arrives
        row = by_ref.pop(ref, None)
        # The same thing can be on the list more than once, or be bought without a link: move every match.
        same = [k for k, r in by_ref.items() if normalise(r["item"]) == name]
        rows = ([row] if row else []) + [by_ref.pop(k) for k in same]
        for r in rows:
            moves.append(Request("PUT", f"{path}/{r['id']}", {"section": HEADING}, f"Move there: {r['item']}"))
        if not rows and ref not in ordered_refs and name not in listed:
            label = (ln["item"][:1].upper() + ln["item"][1:])[:200]
            adds.append(Request("POST", path, {"label": label, "section": HEADING}, f"Add there: {label}"))
        listed.add(name)

    def done() -> None:
        _record([b for b, _, _ in carts], "listed", todo)
        _mark_listed(picked)
    if not moves and not adds and not meal_changes:
        done()
        return {"status": "Already on Skylight; nothing to add", **({"warnings": warnings} if warnings else {})}
    # Groceries first, so a problem with a recipe can't stop them.
    out = skylight._preview(moves + adds + meal_changes, warnings, {
        "heading": f"{HEADING} (on {found.get('name')}, left unchecked)" if moves or adds else None}, on_done=done)
    out["next_step"] = ("Ask the user \"Are you good to go?\", saying in a sentence that these will show on Skylight as "
                        "ordered, and which recipes go on which days. If yes, call skylight_confirm with this change_id. If they want to change the cart "
                        "first, do that and call this again. Remind them to check out in the King Soopers app.")
    return out


def dismiss_cart(basket_id: str) -> dict:
    if basket_id not in {b for b, _, _ in _unlisted()}:
        raise ValueError("No such cart is waiting; use a basket_id from grocery_start")
    _record([basket_id], "dismissed")
    return {"dismissed": basket_id, "note": "Skylight wasn't changed, and this cart won't be asked about again."}


# ---------- next time ----------
async def received(missing: list[str] | None) -> dict:
    found, _, ordered = await _grocery_list()
    todo = _open_todo()
    gone = {normalise(m) for m in missing or []}
    unknown = gone - {normalise(r["item"]) for r in ordered}
    if unknown:
        raise ValueError(f"Not under {HEADING}: {', '.join(sorted(unknown))}. "
                         f"Choose from: {', '.join(r['item'] for r in ordered) or 'nothing'}")
    path = f"lists/{found['id']}/list_items"
    changes = []
    for r in ordered:
        if normalise(r["item"]) in gone:
            changes.append(Request("PUT", f"{path}/{r['id']}", {"section": None}, f"Back to needed: {r['item']}"))
        else:
            changes.append(Request("PUT", f"{path}/{r['id']}", {"status": "completed"}, f"Check off: {r['item']}"))
    unchecked: dict[str, dict[str, str]] = {}
    for t in todo:
        list_id, item_id = t["ref"].split("/")
        if list_id not in unchecked:
            unchecked[list_id] = {r["id"]: r["item"] for r in await skylight._items(list_id) if not r.get("checked")}
        if item_id in unchecked[list_id] and normalise(t["item"]) not in gone:
            changes.append(Request("PUT", f"lists/{list_id}/list_items/{item_id}", {"status": "completed"},
                                   f"Check off the to-do: {unchecked[list_id][item_id]}"))
    if not changes:
        _close_orders()
        return {"status": "Nothing is waiting to be checked off"}
    out = skylight._preview(changes, on_done=_close_orders)
    out["next_step"] = ("If the user already told you what arrived, call skylight_confirm with this change_id now; "
                        "otherwise show them this and ask first. If the King Soopers ledger still shows that order, "
                        "offer kroger_reconcile_receipt, or call kroger_cart_cleared if they have no receipt.")
    return out


def register(mcp) -> None:
    @mcp.tool()
    async def grocery_start() -> str:
        """Call this FIRST in every grocery, cart or meal-shopping chat, without being asked. Reads the family's
        Skylight for what's needed (grocery list, this week's meal plan and to-do lists), what was ordered last time and hasn't been checked
        off, carts that never got listed, and what's already in the cart. Changes nothing."""
        return await skylight._run(start())

    @mcp.tool()
    async def grocery_plan_meal(title: str, days: list[str], meal: str = "Dinner", ingredients: list[str] | None = None,
                                steps: list[str] | None = None, recipe_id: str | None = None) -> str:
        """Call for EACH recipe the user picks, after asking what day they plan to make it. Remembers it here;
        grocery_good_to_go puts it on Skylight. Calling again with the same title replaces the earlier days.

        Args:
            title: The recipe's name. For one already saved on Skylight, use its exact title
            days: When they'll make it, YYYY-MM-DD, as the user said; never guess
            meal: Breakfast, Lunch, Dinner or Snack
            ingredients: With amounts, one per entry. LEAVE OUT ingredients and steps for recipes from Spoonacular or
                any other source that doesn't allow copying: only the name is saved
            steps: One per entry, in your own words, without numbering
            recipe_id: For a recipe from recipes_get_weekly, its id. The server then fills in whatever its source
                allows, so leave out ingredients and steps
        """
        async def run() -> dict:
            if recipe_id:
                name, parts, method = await _suggested(recipe_id.strip(), title)
                return plan_meal(name, days, meal, parts, method, recipe_id.strip())
            return plan_meal(title, days, meal, ingredients, steps)
        return await skylight._run(run())

    @mcp.tool()
    async def grocery_unplan_meal(title: str) -> str:
        """Forget a picked recipe that isn't on Skylight yet, because the user changed their mind.

        Args:
            title: As given to grocery_plan_meal
        """
        async def run() -> dict:
            return unplan_meal(title)
        return await skylight._run(run())

    @mcp.tool()
    async def grocery_good_to_go() -> str:
        """Call right after kroger_commit_basket succeeds, once the user has nothing more to add (or with no cart, if
        they picked recipes and need nothing). Previews showing the cart's items on Skylight as ordered, saving the
        picked recipes and putting them on the meal plan; nothing changes until the user says they're good to go and you call
        skylight_confirm. Covers every recently filled cart that isn't on Skylight yet."""
        return await skylight._run(good_to_go())

    @mcp.tool()
    async def grocery_dismiss_cart(basket_id: str) -> str:
        """Stop asking about a filled cart the user abandoned or doesn't want on Skylight. Doesn't change Skylight or
        the King Soopers cart.

        Args:
            basket_id: From carts_not_on_skylight in grocery_start
        """
        async def run() -> dict:
            return dismiss_cart(basket_id)
        return await skylight._run(run())

    @mcp.tool()
    async def grocery_received(missing: list[str] | None = None) -> str:
        """After asking whether last time's order arrived: previews checking those items off Skylight, and putting
        anything missing back on the list as needed. Nothing changes until skylight_confirm.

        Args:
            missing: Items from ordered_last_time that didn't arrive (leave out if everything did)
        """
        return await skylight._run(received(missing))
