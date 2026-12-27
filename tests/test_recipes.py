import json

import httpx
import pytest
import respx

import config
from modules import recipes
from modules.kroger import preferences as prefs
from modules.recipes import groceries, sources, store
from storage import db

KEY = "spoon-test-value"


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "SPOONACULAR_API_KEY", KEY)
    monkeypatch.setattr(sources, "SPOON_MIN_GAP", 0)


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        return lambda fn: self.tools.setdefault(fn.__name__, fn)


@pytest.fixture
def tools():
    mcp = FakeMCP()
    recipes.register(mcp)
    return mcp.tools


def spoon(n):
    return {"id": n, "title": f"Chicken {n}", "image": "https://img/x.jpg", "sourceUrl": f"https://site/{n}",
            "sourceName": "Some Site", "readyInMinutes": 30, "preparationMinutes": -1, "servings": 4,
            "aggregateLikes": 9, "nutrition": {"nutrients": [{"name": "Protein", "amount": 38.4}]},
            "extendedIngredients": [{"nameClean": "chicken thighs", "original": "1.5 lbs chicken thighs, trimmed",
                                     "measures": {"us": {"amount": 1.5, "unitShort": "lb"}}}],
            "analyzedInstructions": [{"steps": [{"step": "SECRET-STEP sear."}, {"step": "Bake."}]}]}


def meal(n):
    return {"idMeal": str(n), "strMeal": f"Meal {n}", "strSource": "javascript:alert(1)", "strIngredient1": "Pork",
            "strMeasure1": "1 lb", "strIngredient2": "", "strMeasure2": " ",
            "strInstructions": "step 1\r\nFry it.\r\n\r\nWatch after ad (0.04):\r\n3 Budget Egg Ideas"}


def mock_sources(spoon_total=100):
    def search(request):
        start = int(request.url.params["offset"])
        return httpx.Response(200, json={"results": [spoon(n) for n in range(start, min(start + 40, spoon_total))]})

    def bulk(request):
        return httpx.Response(200, json=[spoon(int(i)) for i in request.url.params["ids"].split(",")])

    return {
        "search": respx.get(f"{sources.SPOON_BASE}/complexSearch").mock(side_effect=search),
        "bulk": respx.get(f"{sources.SPOON_BASE}/informationBulk").mock(side_effect=bulk),
        "filter": respx.get(f"{sources.MEALDB_BASE}/filter.php").mock(
            return_value=httpx.Response(200, json={"meals": [{"idMeal": str(n)} for n in range(500, 540)]})),
        "lookup": respx.get(f"{sources.MEALDB_BASE}/lookup.php").mock(
            side_effect=lambda r: httpx.Response(200, json={"meals": [meal(r.url.params["i"])]})),
    }


def ids(out):
    return [c["id"] for c in out["candidates"]]


@respx.mock
async def test_weekly_list_is_kept_and_refresh_brings_new_recipes(tools):
    m = mock_sources()
    first = await tools["recipes_get_weekly"]()
    assert len(first["candidates"]) == 22 and not first["from_saved_list"]
    req = m["search"].calls[0].request
    assert req.url.params["maxReadyTime"] == "40" and req.url.params["minProtein"] == "25"
    assert req.headers["x-api-key"] == KEY and KEY not in str(req.url)
    lookups = m["lookup"].call_count

    again = await tools["recipes_get_weekly"]()
    assert again["from_saved_list"] and again["candidates"] == first["candidates"]
    assert m["search"].call_count == 1 and m["bulk"].call_count == 1 and m["lookup"].call_count == lookups

    fresh = await tools["recipes_get_weekly"](refresh=True)
    assert not set(ids(fresh)) & set(ids(first))
    assert ids(await tools["recipes_get_weekly"]()) == ids(fresh)


@respx.mock
async def test_candidate_fields(tools):
    mock_sources()
    out = await tools["recipes_get_weekly"]()
    s = out["candidates"][0]
    assert s["total_minutes"] == 30 and s["servings"] == 4 and s["protein_g_per_serving"] == 38
    assert "prep_minutes" not in s  # -1 means unknown
    assert s["ingredients"] == ["1.5 lb chicken thighs"] and s["step_count"] == 2
    t = next(c for c in out["candidates"] if c["id"].startswith("themealdb"))
    assert t["steps_preview"] == "Fry it." and "total_minutes" not in t
    assert t["source_url"].startswith("https://www.themealdb.com/")  # unsafe link replaced


@respx.mock
async def test_only_spoonacular_id_title_image_are_stored(tools):
    mock_sources()
    out = await tools["recipes_get_weekly"]()
    await tools["recipes_get_details"](recipe_ids=ids(out)[:3])
    await tools["recipes_record_choice"](choice="picked", recipe_id=ids(out)[0])
    with db.connect() as c:
        dump = "\n".join(c.iterdump())
    assert "Chicken 0" in dump
    for forbidden in ("SECRET-STEP", "https://site/", "Some Site", "chicken thighs"):
        assert forbidden not in dump
    with pytest.raises(ValueError):
        store.cache_recipe("spoonacular:1", {})


@respx.mock
async def test_source_failure_is_reported_and_not_saved(tools):
    m = mock_sources()
    m["search"].mock(return_value=httpx.Response(402))
    out = await tools["recipes_get_weekly"]()
    assert "quota" in out["source_problems"]["spoonacular"] and len(out["candidates"]) == 6
    assert KEY not in json.dumps(out)
    m = mock_sources()
    assert len((await tools["recipes_get_weekly"]())["candidates"]) == 22


@respx.mock
async def test_missing_key_still_works(tools, monkeypatch):
    mock_sources()
    monkeypatch.setattr(config, "SPOONACULAR_API_KEY", "")
    out = await tools["recipes_get_weekly"]()
    assert "not set" in out["source_problems"]["spoonacular"] and out["candidates"]


@respx.mock
async def test_mealdb_no_results_and_excluded_ingredients(tools):
    m = mock_sources()
    out = await tools["recipes_get_weekly"](exclude_ingredients="pork")
    assert not any(i.startswith("themealdb") for i in ids(out))
    m["filter"].mock(return_value=httpx.Response(200, json={"meals": None}))
    out = await tools["recipes_get_weekly"](include_ingredients="Nonsense")
    assert len(out["candidates"]) == 16 and "source_problems" not in out


@respx.mock
async def test_details_rejects_odd_ids(tools):
    m = mock_sources()
    out = await tools["recipes_get_details"](recipe_ids=["spoonacular:1", "spoonacular:1,2", "other:3"])
    assert [r["id"] for r in out["recipes"]] == ["spoonacular:1"] and len(out["not_found"]) == 2
    assert m["bulk"].calls[0].request.url.params["ids"] == "1"


async def test_choices(tools):
    rec = tools["recipes_record_choice"]
    assert "error" in await rec(choice="loved", title="X")
    assert "error" in await rec(choice="picked", recipe_id="spoonacular:999")
    await rec(choice="skipped", recipe_id="spoonacular:7", title="Seven", note="too spicy")
    await rec(choice="picked", title="Grandma's chili")
    assert store.resting() == {"spoonacular:7"}
    assert [c["title"] for c in store.choices()] == ["Grandma's chili", "Seven"]
    with db.connect() as c:
        c.execute("UPDATE recipe_choices SET ts='2020-01-01T00:00:00Z'")
    assert store.resting() == set()


@pytest.mark.parametrize("name,kind", [
    ("chicken broth Less Sodium Chicken Broth", "pantry"), ("minced garlic Jar", "pantry"),
    ("ground coriander", "pantry"), ("ground turkey 85/15 Fresh", "fresh meat"), ("black beans", "pantry"),
    ("green beans", "produce"), ("snack peppers Mini Sweet Peppers", "produce"), ("fresh parsley", "delicate produce"),
    ("eggs Cage Free", "eggs"), ("sour cream", "dairy"), ("sweet potatoes", "hardy produce"),
    ("rotisserie chicken", "deli"), ("gadget", "unknown"), ("sports drink", "pantry"),
    ("popsicles", "frozen"), ("oven roasted turkey", "deli"), ("oat milk Original Oatmilk", "dairy"), ("rolled oats", "pantry"),
])
def test_shelf_life(name, kind):
    assert groceries.shelf_life(name)[1] == kind


def _add(item, upc, days_ago, cleared=1):
    prefs.record_add(item, upc, item, 1, 2.0)
    with db.connect() as c:
        c.execute("UPDATE add_history SET ts=strftime('%Y-%m-%dT%H:%M:%SZ','now',?), cleared=? "
                  "WHERE id=(SELECT MAX(id) FROM add_history)", (f"-{days_ago} days", cleared))


def test_grocery_context():
    for d in (20, 13):
        _add("eggs", "1", d)
        _add("gadget", "9", d)
    _add("fresh parsley", "2", 20)
    _add("ground coriander", "3", 20)
    _add("couscous", "4", 1, cleared=0)
    out = groceries.context()
    names = {k: {r["item"] for r in out[k]} for k in
             ("already_in_cart", "bought_likely_on_hand", "bought_probably_used_up", "bought_unsure")}
    assert names == {"already_in_cart": {"couscous"}, "bought_likely_on_hand": {"eggs", "ground coriander"},
                     "bought_probably_used_up": {"fresh parsley"}, "bought_unsure": {"gadget"}}
    assert "cart_ledger_warning" not in out
    assert {s["item"] for s in out["suggested_staples"]} == {"eggs", "gadget"}


def test_same_item_with_changing_products_counts_once():
    _add("oat milk", "1", 20)
    _add("Oat Milk", "2", 10)
    _add("original oatmilk", "2", 3)
    out = groceries.context()
    assert out["suggested_staples"] == [{"item": "original oatmilk", "bought_on_days": 3, "of_order_days": 3}]
    assert len(out["bought_likely_on_hand"]) == 1


def test_old_uncleared_ledger_is_flagged_not_counted_as_in_cart():
    _add("chicken thighs", "1", 9, cleared=0)
    out = groceries.context()
    assert not out["already_in_cart"] and "9 days ago" in out["cart_ledger_warning"]
    assert out["bought_probably_used_up"][0]["item"] == "chicken thighs"


async def test_staples(tools):
    upd = tools["recipes_update_staples"]
    out = await upd(save=[{"item": "Eggs"}, {"item": "grapes", "quantity": 2, "unit": "lb"}, {"item": "", "quantity": 1},
                          {"item": "milk", "quantity": 0}])
    assert [s["item"] for s in out["weekly_staples"]] == ["Eggs", "grapes"] and len(out["errors"]) == 2
    out = await upd(save=[{"item": "egg", "quantity": 2}], remove=["grape"])
    assert out["weekly_staples"] == [{"item": "egg", "quantity": 2.0}]
    assert "suggested_staples" not in await tools["recipes_grocery_context"]()


@respx.mock
async def test_without_a_key_spoonacular_is_left_out_quietly(monkeypatch):
    m = mock_sources()
    monkeypatch.setattr(config, "SPOONACULAR_API_KEY", "")
    mcp = FakeMCP()
    recipes.register(mcp)
    out = await mcp.tools["recipes_get_weekly"]()
    assert len(out["candidates"]) == 6 and "source_problems" not in out and m["search"].call_count == 0
    assert "max_minutes and min_protein_g" in out["filters_not_applied"]
    assert (await mcp.tools["recipes_get_weekly"]())["from_saved_list"]
