"""The grocery run end to end: real tools, a fake King Soopers client and a small in-memory Skylight."""
import json
import re

import httpx
import pytest
import respx

import config
from modules import grocery_sync, kroger, skylight
from modules.grocery_sync import HEADING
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
        self.add(10, "Milk")
        self.add(10, "Old bread", status="completed")
        self.add(11, "Buy diapers")
        self.add(11, "Call the plumber")

    def add(self, list_id, label, section=None, status="pending"):
        self.next_id += 1
        self.items[str(self.next_id)] = {"list": str(list_id), "label": label, "section": section, "status": status}

    def groceries(self):
        return {i["label"]: (i["section"], i["status"]) for i in self.items.values() if i["list"] == "10"}

    def handle(self, request):
        if self.down:
            return httpx.Response(503)
        path = request.url.path.removeprefix("/api/frames/7/")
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
    for module in (kroger, skylight, grocery_sync):
        module.register(m)

    async def call(name, **args):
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
