"""The grocery run, with recipes and the meal plan, end to end: real tools, a fake King Soopers client and a small in-memory Skylight."""
import datetime as dt
import json
import re

import httpx
import pytest
import respx

import config
from modules import grocery_sync, kroger, recipes, skylight
from modules.grocery_sync import HEADING
from modules.recipes import sources, store
from modules.skylight.auth import BASE_URL
from modules.skylight.client import SkylightClient
from storage import db
from tests.test_kroger_rails import EGGS, THIGHS, FakeClient, prod

MILK = prod("m1", "Kroger 2% Milk", 3.49)
DIAPERS = prod("d1", "Huggies Diapers", 24.99)


class FakeSkylight:
    """Two lists: 10 (groceries) and 11 (to-do)."""

    def __init__(self):
        self.items, self.next_id, self.writes, self.down = {}, 100, 0, False
        self.recipes, self.sittings, self.no_meals, self.fail_sittings = {}, {}, False, False
        self.add(10, "Milk")
        self.add(10, "Old bread", status="completed")
        self.add(11, "Buy diapers")
        self.add(11, "Call the plumber")

    def add(self, list_id, label, section=None, status="pending"):
        self.next_id += 1
        self.items[str(self.next_id)] = {"list": str(list_id), "label": label, "section": section, "status": status}

    def groceries(self):
        return {i["label"]: (i["section"], i["status"]) for i in self.items.values() if i["list"] == "10"}

    def recipe(self, title, description=None):
        self.next_id += 1
        self.recipes[str(self.next_id)] = {"summary": title, "description": description}
        return str(self.next_id)

    def plan(self, recipe_id, *days, category="3"):
        self.next_id += 1
        self.sittings[str(self.next_id)] = {"recipe": recipe_id, "category": category, "days": list(days)}

    def planned(self):
        return sorted((d, self.recipes[m["recipe"]]["summary"], m["category"])
                      for m in self.sittings.values() for d in m["days"])

    def meals(self, request, path):
        if self.no_meals:
            return httpx.Response(403)
        rel = lambda kind, i: {kind: {"data": {"id": i, "type": kind}}}
        recipes = [{"id": k, "type": "meal_recipe", "attributes": v, "relationships": rel("meal_category", "3")}
                   for k, v in self.recipes.items()]
        if request.method == "GET":
            if path == "categories":
                return httpx.Response(200, json={"data": [{"id": str(n), "attributes": {"label": x}} for n, x in
                                                          enumerate(("Breakfast", "Lunch", "Dinner", "Snack"), 1)]})
            if path == "recipes":
                return httpx.Response(200, json={"data": recipes})
            lo, hi = request.url.params["date_min"], request.url.params["date_max"]
            return httpx.Response(200, json={"included": recipes, "data": [
                {"id": k, "attributes": {"summary": None, "instances": [d for d in m["days"] if lo <= d < hi]},
                 "relationships": {**rel("meal_category", m["category"]), **rel("meal_recipe", m["recipe"])}}
                for k, m in self.sittings.items()]})
        self.writes += 1
        if request.method == "DELETE":
            kind, item_id = path.split("/")[:2]
            del {"recipes": self.recipes, "sittings": self.sittings}[kind][item_id]
            return httpx.Response(204)
        body = json.loads(request.content)
        if path == "recipes":
            return httpx.Response(200, json={"data": {"id": self.recipe(body["summary"], body["description"])}})
        if self.fail_sittings:
            return httpx.Response(503)
        assert body["add_to_grocery_list"] is False
        self.plan(body["meal_recipe_id"], body["date"], category=body["meal_category_id"])
        return httpx.Response(200, json={"data": [{"id": "1"}]})

    def handle(self, request):
        if self.down:
            return httpx.Response(503)
        path = request.url.path.removeprefix("/api/frames/7/")
        if path.startswith("meals/"):
            return self.meals(request, path.removeprefix("meals/"))
        if path == "lists":
            return httpx.Response(200, json={"data": [
                {"id": "10", "attributes": {"label": "Groceries", "kind": "shopping", "default_grocery_list": True}},
                {"id": "11", "attributes": {"label": "To do", "kind": "to_do"}}]})
        list_id, item_id = re.fullmatch(r"lists/(\d+)/list_items(?:/(\d+))?", path).groups()
        if request.method == "GET":
            return httpx.Response(200, json={"data": [
                {"id": k, "attributes": v} for k, v in self.items.items() if v["list"] == list_id]})
        self.writes += 1
        body = json.loads(request.content)
        if request.method == "POST":
            self.add(list_id, body["label"], body["section"])
        else:
            self.items[item_id].update(body)
        return httpx.Response(200, json={})


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "TOKEN_ENCRYPTION_KEY", "")
    monkeypatch.setattr(config, "SKYLIGHT_FRAME_ID", "7")
    monkeypatch.setattr(skylight, "client", SkylightClient())
    skylight.client.auth._save({"access_token": "t", "refresh_token": "r", "expires_in": 3600}, "device")
    monkeypatch.setattr(kroger, "KrogerClient", FakeClient)
    monkeypatch.delenv("KROGER_RULES", raising=False)
    monkeypatch.delenv("KROGER_BLOCKLIST", raising=False)
    FakeClient.catalog = {p["upc"]: p for p in (EGGS, THIGHS, MILK, DIAPERS)}
    FakeClient.carts, FakeClient.fail = [], None
    db.set_setting("home_location_id", "70100001")
    fake = FakeSkylight()
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as api:
        api.route().mock(side_effect=fake.handle)
        yield fake


@pytest.fixture
def tools(home):
    from mcp.server.mcpserver import MCPServer
    m = MCPServer("t")
    for module in (kroger, skylight, grocery_sync, recipes):
        module.register(m)

    async def call(name, /, **args):
        text = (await m.call_tool(name, args)).content[0].text
        try:
            return json.loads(text)
        except ValueError:
            return text
    return call


async def fill_cart(tools, *lines):
    b = await tools("kroger_stage_list", lines=[{"quantity": 1, **ln} for ln in lines])
    out = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                      approved_total=b["est_total"])
    assert out["committed"], out
    return out


async def test_start_reads_every_list_and_changes_nothing(tools, home):
    out = await tools("grocery_start")
    assert [i["item"] for i in out["on_grocery_list"]] == ["Milk"]  # not the checked-off bread
    assert [i["item"] for i in out["on_to_do_lists"]] == ["Buy diapers", "Call the plumber"]
    assert out["ordered_last_time"] == [] and out["carts_not_on_skylight"] == [] and home.writes == 0


async def test_whole_run(tools, home):
    start = await tools("grocery_start")
    milk, diapers = start["on_grocery_list"][0], start["on_to_do_lists"][0]
    done = await fill_cart(tools, {"item": "2% milk", "upc": "m1", "skylight_item": milk["skylight_item"]},
                           {"item": "eggs", "upc": "e1"},
                           {"item": "diapers", "upc": "d1", "skylight_item": diapers["skylight_item"]})
    assert "good to go" in done["next_step"] and home.writes == 0  # filling the cart alone doesn't touch Skylight

    p = await tools("grocery_good_to_go")
    assert p["will_do"] == ["Move there: Milk", "Add there: Eggs", "Add there: Diapers"] and home.writes == 0
    assert (await tools("skylight_confirm", change_id=p["change_id"]))["ok"]
    assert {k: v for k, v in home.groceries().items() if k != "Old bread"} == {
        "Milk": (HEADING, "pending"), "Eggs": (HEADING, "pending"), "Diapers": (HEADING, "pending")}

    nxt = await tools("grocery_start")
    assert nxt["ordered_last_time"] == ["Milk", "Eggs", "Diapers"] and nxt["on_grocery_list"] == []
    assert nxt["carts_not_on_skylight"] == []
    assert [i["item"] for i in nxt["on_to_do_lists"]] == ["Call the plumber"]  # diapers aren't offered twice

    r = await tools("grocery_received", missing=["egg"])
    assert r["will_do"] == ["Check off: Milk", "Back to needed: Eggs", "Check off: Diapers",
                            "Check off the to-do: Buy diapers"]
    assert (await tools("skylight_confirm", change_id=r["change_id"]))["ok"]
    last = await tools("grocery_start")
    assert [i["item"] for i in last["on_grocery_list"]] == ["Eggs"] and last["ordered_last_time"] == []
    assert [i["item"] for i in last["on_to_do_lists"]] == ["Call the plumber"]


async def test_leaving_early_is_asked_about_next_time(tools, home):
    basket = (await fill_cart(tools, {"item": "milk", "upc": "m1"}))["basket_id"]
    await tools("grocery_good_to_go")  # previewed, never confirmed
    waiting = (await tools("grocery_start"))["carts_not_on_skylight"]
    assert [(c["basket_id"], c["items"]) for c in waiting] == [(basket, ["milk"])] and home.writes == 0
    await tools("grocery_dismiss_cart", basket_id=basket)
    assert (await tools("grocery_start"))["carts_not_on_skylight"] == [] and home.writes == 0
    assert "No filled cart" in await tools("grocery_good_to_go")


async def test_unlinked_items_match_by_name_and_two_carts_are_combined(tools, home):
    await fill_cart(tools, {"item": "MILK", "upc": "m1"})
    await fill_cart(tools, {"item": "chicken thighs", "upc": "c1"})
    p = await tools("grocery_good_to_go")
    assert p["will_do"] == ["Move there: Milk", "Add there: Chicken thighs"]


async def test_partial_failure_can_be_finished_without_duplicates(tools, home, monkeypatch):
    await fill_cart(tools, {"item": "eggs", "upc": "e1"}, {"item": "chicken thighs", "upc": "c1"})
    p = await tools("grocery_good_to_go")
    real = skylight.client.write
    calls = []

    async def flaky(*a):
        calls.append(a)
        if len(calls) == 2:
            raise skylight.SkylightError("down")
        await real(*a)
    monkeypatch.setattr(skylight.client, "write", flaky)
    assert (await tools("skylight_confirm", change_id=p["change_id"]))["ok"] is False
    again = await tools("grocery_good_to_go")
    assert again["will_do"] == ["Add there: Chicken thighs"]


async def test_skylight_outage_never_blocks_groceries(tools, home):
    home.down = True
    out = await tools("grocery_start")
    assert "carry on" in out["skylight_problem"] and "on_grocery_list" not in out
    await fill_cart(tools, {"item": "eggs", "upc": "e1"})
    assert "503" in await tools("grocery_good_to_go")
    home.down = False
    assert (await tools("grocery_good_to_go"))["will_do"] == ["Add there: Eggs"]


async def test_received_rejects_items_that_were_not_ordered(tools, home):
    home.add(10, "Rice", section=HEADING)
    assert "Not under" in await tools("grocery_received", missing=["pasta"])


async def test_no_prompt_when_skylight_is_not_set_up(tools, home, monkeypatch):
    monkeypatch.setattr(config, "SKYLIGHT_EMAIL", "")
    skylight.client.auth._token_file.unlink()
    assert "next_step" not in await fill_cart(tools, {"item": "eggs", "upc": "e1"})


# ---------- recipes and the meal plan ----------
def day(n):
    return (skylight.today() + dt.timedelta(days=n)).isoformat()


async def test_recipe_run_from_pick_to_next_time(tools, home):
    start = await tools("grocery_start")
    assert "planned_meals" in start and any("what day" in x for x in start["next_steps"])
    out = await tools("grocery_plan_meal", title="Chicken Thighs", days=[day(2)],
                      ingredients=["2 lb chicken thighs", "1 onion"], steps=["Season", "Roast 35 minutes"])
    assert out["remembered"] == "Chicken Thighs" and home.writes == 0
    await fill_cart(tools, {"item": "chicken thighs", "upc": "c1"})
    p = await tools("grocery_good_to_go")
    assert [x.split(" on ")[0] for x in p["will_do"]] == ["Add there: Chicken thighs", "Save recipe: Chicken Thighs",
                                                          "Plan dinner"]
    assert home.writes == 0
    assert (await tools("skylight_confirm", change_id=p["change_id"]))["ok"]
    assert home.planned() == [(day(2), "Chicken Thighs", "3")]
    assert next(iter(home.recipes.values()))["description"] == (
        "Ingredients:\n- 2 lb chicken thighs\n- 1 onion\n\nInstructions:\n1. Season\n2. Roast 35 minutes\n")

    nxt = await tools("grocery_start")
    assert nxt["planned_meals"] == [{"date": day(2), "meal": "Dinner", "title": "Chicken Thighs",
                                     "ingredients": ["2 lb chicken thighs", "1 onion"], "already_shopped_for": True}]
    assert nxt["saved_recipes"] == ["Chicken Thighs"] and nxt["recipes_not_on_skylight"] == []


async def test_saved_recipe_is_reused_and_meals_planned_by_hand_are_offered(tools, home):
    rid = home.recipe("Taco Night", "Ingredients:\n- 1 lb beef\n")
    home.plan(rid, day(1))
    home.plan(rid, day(20))  # beyond the week a grocery chat looks at
    meals = (await tools("grocery_start"))["planned_meals"]
    assert [(m["date"], m["ingredients"], "already_shopped_for" in m) for m in meals] == [(day(1), ["1 lb beef"], False)]
    await tools("grocery_plan_meal", title="taco night", days=[day(1), day(3)], meal="lunch")
    p = await tools("grocery_good_to_go")  # no cart needed; day 1 is already planned
    assert len(p["will_do"]) == 1 and p["will_do"][0].startswith("Plan lunch")
    await tools("skylight_confirm", change_id=p["change_id"])
    assert len(home.recipes) == 1 and (day(3), "Taco Night", "2") in home.planned()


async def test_name_only_recipe_and_two_days(tools, home):
    await tools("grocery_plan_meal", title="Lemon Orzo", days=[day(4), day(2), day(2)])
    p = await tools("grocery_good_to_go")
    assert p["will_do"][0] == "Save recipe: Lemon Orzo (name only)" and len(p["will_do"]) == 3
    await tools("skylight_confirm", change_id=p["change_id"])
    assert [d for d, _, _ in home.planned()] == [day(2), day(4)] and len(home.recipes) == 1
    assert next(iter(home.recipes.values()))["description"] is None


async def test_changing_and_dropping_a_pick(tools, home):
    await tools("grocery_plan_meal", title="Chili", days=[day(1)])
    assert (await tools("grocery_plan_meal", title="chili", days=[day(3)]))["replaced_earlier_plan"]
    waiting = (await tools("grocery_start"))["recipes_not_on_skylight"]
    assert [w["days"] for w in waiting] == [[day(3)]]
    await tools("grocery_unplan_meal", title="Chili")
    assert (await tools("grocery_start"))["recipes_not_on_skylight"] == []
    assert "isn't waiting" in await tools("grocery_unplan_meal", title="Chili") and home.writes == 0


async def test_failure_after_saving_the_recipe_can_be_finished(tools, home):
    await tools("grocery_plan_meal", title="Chili", days=[day(1)])
    home.fail_sittings = True
    p = await tools("grocery_good_to_go")
    assert (await tools("skylight_confirm", change_id=p["change_id"]))["done"] == ["Save recipe: Chili (name only)"]
    home.fail_sittings = False
    p = await tools("grocery_good_to_go")
    assert len(p["will_do"]) == 1  # the recipe isn't saved twice
    assert (await tools("skylight_confirm", change_id=p["change_id"]))["ok"]
    assert home.planned() == [(day(1), "Chili", "3")] and len(home.recipes) == 1


async def test_groceries_still_work_without_the_meal_plan(tools, home):
    home.no_meals = True
    start = await tools("grocery_start")
    assert [i["item"] for i in start["on_grocery_list"]] == ["Milk"] and "Plus" in start["meal_plan_problem"]
    await tools("grocery_plan_meal", title="Chili", days=[day(1)])
    assert "Plus" in await tools("grocery_good_to_go")
    await fill_cart(tools, {"item": "eggs", "upc": "e1"})
    p = await tools("grocery_good_to_go")
    assert p["will_do"] == ["Add there: Eggs"] and "Plus" in p["warnings"][0]
    await tools("skylight_confirm", change_id=p["change_id"])
    assert len((await tools("grocery_start"))["recipes_not_on_skylight"]) == 1  # still remembered


@pytest.mark.parametrize("args, problem", [
    ({"days": []}, "which day"), ({"days": ["Tuesday"]}, "Bad date"), ({"days": [""]}, "Bad date"),
    ({"days": ["2020-01-01"]}, "past"), ({"days": ["2199-01-01"]}, "too far"),
    ({"days": [None], "meal": "Brunch"}, "meal must be")])
async def test_bad_plans_are_refused(tools, args, problem):
    args = {**args, "days": [day(1) if d is None else d for d in args["days"]]}
    assert problem in await tools("grocery_plan_meal", title="Chili", **args)


async def test_reading_and_deleting_recipes_and_meals(tools, home):
    rid = home.recipe("Taco Night", "INGREDIENTS\n* 1 lb beef\n\nInstructions:\n1) Brown it\n")
    home.recipe("Notes only", "Grandma's, ask her")
    home.plan(rid, day(1))
    assert [r["title"] for r in (await tools("skylight_recipes"))["recipes"]] == ["Taco Night", "Notes only"]
    full = (await tools("skylight_recipes", name="taco"))["recipes"][0]
    assert full["ingredients"] == ["1 lb beef"] and full["steps"] == ["Brown it"]
    assert (await tools("skylight_recipes", name="notes"))["recipes"][0]["text"] == "Grandma's, ask her"
    p = await tools("skylight_delete_meal", meal="taco night", date=day(1))
    assert home.writes == 0 and p["warnings"]
    await tools("skylight_confirm", change_id=p["change_id"])
    assert home.sittings == {} and len(home.recipes) == 2
    p = await tools("skylight_delete_recipe", recipe="Taco Night")
    await tools("skylight_confirm", change_id=p["change_id"])
    assert [r["summary"] for r in home.recipes.values()] == ["Notes only"]


# ---------- picks from the weekly suggestions ----------
async def test_mealdb_suggestion_is_saved_in_full_and_rests(tools, home):
    long_step = "Stir well. " * 150
    with respx.mock(base_url=sources.MEALDB_BASE) as api:
        api.get("/lookup.php").respond(json={"meals": [{
            "idMeal": "52", "strMeal": "Pork Stew", "strIngredient1": "Pork", "strMeasure1": "1 lb",
            "strInstructions": "Brown it.\r\n" + long_step}]})
        out = await tools("grocery_plan_meal", title="stew", days=[day(1)], recipe_id="themealdb:52")
    assert out["remembered"] == "Pork Stew" and "saved_as" not in out
    assert store.resting() == set()  # not a pick until it's on Skylight
    p = await tools("grocery_good_to_go")
    await tools("skylight_confirm", change_id=p["change_id"])
    text = next(iter(home.recipes.values()))["description"]
    assert text.startswith("Ingredients:\n- 1 lb Pork\n\nInstructions:\n1. Brown it.\n2. Stir well.")
    assert text.count("Stir well.") == 150 and store.resting() == {"themealdb:52"}
    assert [c["choice"] for c in store.choices()] == ["picked"]


async def test_spoonacular_suggestion_is_name_only_even_if_details_are_passed(tools, home):
    store.save_list("2026-W01", "k", [{"id": "spoonacular:7", "title": "Lemon Chicken"}])
    out = await tools("grocery_plan_meal", title="x", days=[day(1)], recipe_id="spoonacular:7",
                      ingredients=["SECRET-INGREDIENT"], steps=["SECRET-STEP"])
    assert out["remembered"] == "Lemon Chicken" and "name only" in out["saved_as"]
    waiting = (await tools("grocery_start"))["recipes_not_on_skylight"]
    assert waiting[0]["recipe_id"] == "spoonacular:7"
    p = await tools("grocery_good_to_go")
    await tools("skylight_confirm", change_id=p["change_id"])
    assert next(iter(home.recipes.values())) == {"summary": "Lemon Chicken", "description": None}
    with db.connect() as c:
        assert "SECRET" not in "\n".join(c.iterdump())


async def test_bad_or_unavailable_suggestions(tools, home):
    for bad in ("other:3", "themealdb:1,2"):
        assert "Unknown recipe_id" in await tools("grocery_plan_meal", title="x", days=[day(1)], recipe_id=bad)
    with respx.mock(base_url=sources.MEALDB_BASE) as api:
        api.get("/lookup.php").respond(500)
        assert "try again" in await tools("grocery_plan_meal", title="x", days=[day(1)], recipe_id="themealdb:9")
    assert (await tools("grocery_start"))["recipes_not_on_skylight"] == []


async def test_staples_are_offered_at_the_start(tools, home):
    await tools("recipes_update_staples", save=[{"item": "eggs"}])
    out = await tools("grocery_start")
    assert out["weekly_staples"] == ["eggs"] and any("weekly_staples" in x for x in out["next_steps"])


def test_planned_meals_from_the_first_release_gain_the_new_column(tmp_path):
    import sqlite3
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE planned_meals (id INTEGER PRIMARY KEY, ts TEXT, title TEXT, meal TEXT, days TEXT, "
                "description TEXT, status TEXT)")
    old.execute("INSERT INTO planned_meals(title, status) VALUES ('Chili', 'waiting')")
    old.commit()
    old.close()
    with db.connect(tmp_path / "old.db") as c:
        assert dict(c.execute("SELECT title, recipe_id FROM planned_meals").fetchone()) == {
            "title": "Chili", "recipe_id": None}
