"""Links the King Soopers flow to the family's Skylight: register(mcp) adds the grocery_* tools.

A grocery run goes:
  grocery_start        read what Skylight says is needed, and anything left over from last time
  kroger_* tools       stage -> review -> commit, unchanged
  grocery_good_to_go   once the cart is filled, preview listing it on Skylight under HEADING
  skylight_confirm     do it, after the user says they're good to go
  grocery_received     next time: check off what arrived, put back what didn't

Bought items stay unchecked under HEADING so everyone at home can see what's coming. Skylight never blocks the cart:
if it's down, groceries work as before.
"""
import json

from modules import skylight
from modules.kroger import ledger, staging
from modules.kroger.preferences import normalise
from modules.skylight.auth import SkylightError
from modules.skylight.changes import Request
from storage import db

HEADING = "Ordered from King Soopers"
ASK_DAYS = 7  # how long a filled cart that was never listed keeps being asked about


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
    out["carts_not_on_skylight"] = [{"basket_id": b, "date": day, "items": [ln["item"] for ln in lines]}
                                    for b, day, lines in _unlisted()]
    out["already_in_cart"] = [i["item_text"] for i in ledger.current()["items"]]
    steps = []
    if out["carts_not_on_skylight"]:
        steps.append("Ask about carts_not_on_skylight first: if they went ahead, call grocery_good_to_go; if not, "
                     "grocery_dismiss_cart.")
    if out.get("ordered_last_time"):
        steps.append("Ask whether everything in ordered_last_time arrived, then call grocery_received. Until then "
                     "don't buy those again.")
    steps.append("Offer what's on_grocery_list. From on_to_do_lists mention only things to buy, and ask before including "
                 "them. Skip what's already_in_cart unless they want more. Ask if they want anything else. When staging "
                 "one of these, pass its skylight_item on that line of kroger_stage_list.")
    out["next_steps"] = steps
    return out


# ---------- after the cart is filled ----------
async def good_to_go() -> dict:
    carts = _unlisted()
    if not carts:
        raise ValueError("No filled cart is waiting to be listed on Skylight")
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
    if not moves and not adds:
        done()
        return {"status": "Already on Skylight; nothing to add"}
    out = skylight._preview(moves + adds, details={"heading": f"{HEADING} (on {found.get('name')}, left unchecked)"},
                            on_done=done)
    out["next_step"] = ("Ask the user \"Are you good to go?\", saying in a sentence that these will show on Skylight as "
                        "ordered. If yes, call skylight_confirm with this change_id. If they want to change the cart "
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
        Skylight for what's needed (grocery list and to-do lists), what was ordered last time and hasn't been checked
        off, carts that never got listed, and what's already in the cart. Changes nothing."""
        return await skylight._run(start())

    @mcp.tool()
    async def grocery_good_to_go() -> str:
        """Call right after kroger_commit_basket succeeds, once the user has nothing more to add. Previews showing the
        cart's items on Skylight as ordered; nothing changes until the user says they're good to go and you call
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
