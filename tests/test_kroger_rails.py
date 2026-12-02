"""Cart safety rails: stage -> review -> commit, driven through the real MCP tools with a fake Kroger client."""
import json

import pytest
from mcp.server.mcpserver import MCPServer

import config
from modules import kroger
from modules.kroger import preferences as prefs
from modules.kroger.client import KrogerError, NeedsLogin
from storage import db


def prod(upc, name, price, promo=None, weight=False, stock="HIGH", brand="Kroger", size="each"):
    return {"product_id": upc, "upc": upc, "name": name, "brand": brand, "size": "1 lb" if weight else size,
            "price": price, "promo_price": promo, "effective_price": promo if promo is not None else price,
            "sold_by_weight": weight, "price_unit": "per lb" if weight else "each", "stock": stock,
            "in_stock": stock != "TEMPORARILY_OUT_OF_STOCK", "aisle": "X"}


class FakeClient:
    catalog: dict = {}
    carts: list = []
    fail: Exception | None = None

    def __init__(self, auth=None, http=None):
        pass

    async def get_product(self, pid, loc):
        return FakeClient.catalog.get(pid)

    async def search_products(self, term, loc, limit=8):
        words = term.lower().split()
        return [p for p in FakeClient.catalog.values() if any(w in p["name"].lower() for w in words)][:limit]

    async def add_to_cart(self, items):
        if FakeClient.fail:
            raise FakeClient.fail
        FakeClient.carts.append(items)


GRAPES = prod("0000000004022", "Fresh Seedless Green Grapes", 2.79, weight=True)
TURKEY = prod("0027555900000", "Boar's Head Ovengold Roasted Turkey Breast", 15.99, weight=True, brand="Boar's Head")
EGGS = prod("e1", "Kroger Cage Free Grade AA Large White Eggs", 2.65, size="18 ct")
THIGHS = prod("c1", "Heritage Farm Boneless Skinless Chicken Thighs", 3.99, weight=False, size="1 lb", brand="Heritage Farm")
COKE = prod("k1", "Coca-Cola Zero Sugar Soda Cans", 16.98, size="24 pk")


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(kroger, "KrogerClient", FakeClient)
    monkeypatch.delenv("KROGER_RULES", raising=False)
    monkeypatch.delenv("KROGER_BLOCKLIST", raising=False)
    FakeClient.catalog = {p["upc"]: p for p in (GRAPES, TURKEY, EGGS, THIGHS, COKE)}
    FakeClient.carts, FakeClient.fail = [], None
    db.set_setting("home_location_id", "70100001")
    m = MCPServer("t")
    kroger.register(m)

    async def call(name, **args):
        r = await m.call_tool(name, args)
        return json.loads(r.content[0].text)
    return call


def line(basket, i=0):
    return next(ln for ln in basket["lines"] if ln["line"] == i)


async def test_grapes_by_unit_is_flagged_with_real_cost(tools):
    """The Nov 30 mistake: 'quantity 3' of per-lb grapes became 6.5 lb / $16+, shown as 3 x $2.79."""
    b = await tools("kroger_stage_list", lines=[{"item": "green grapes", "quantity": 3, "upc": "0000000004022"}])
    ln = line(b)
    assert ln["status"] == "needs_ack" and not b["ready_to_commit"]
    assert any("weight_unit" in f for f in ln["needs_attention"])
    assert 6 < ln["est_weight_lb"] < 7
    assert 17 < ln["est_line_total"] < 19
    assert ln["price_unit"] == "per lb"


async def test_weight_in_pounds_is_converted_and_clear(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "green grapes", "quantity": 2, "unit": "lb", "upc": "0000000004022"}])
    ln = line(b)
    assert ln["units"] == 1 and ln["status"] == "ready" and b["ready_to_commit"]
    assert any("weight_estimate" in n for n in ln["notes"])


async def test_deli_turkey_cost_surprise_is_caught(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "deli turkey", "quantity": 2, "upc": "0027555900000"}])
    ln = line(b)
    assert 49 < ln["est_line_total"] < 51  # receipt: 3.14 lb, $50.21 (log said $31.98)
    codes = " ".join(ln["needs_attention"])
    assert "weight_unit" in codes and "high_line_total" in codes


async def test_unresolved_item_needs_a_pick_and_blocks_commit(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1}])
    ln = line(b)
    assert ln["status"] == "needs_pick" and ln["candidates"]
    r = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                    approved_total=b["est_total"])
    assert "not ready" in r["error"] and FakeClient.carts == []


async def test_saved_preference_resolves_and_is_locked(tools):
    prefs.save("chicken thighs", "c1", "c1", THIGHS["name"], "1 lb")
    b = await tools("kroger_stage_list", lines=[{"item": "chicken thighs", "quantity": 2}])
    assert line(b)["status"] == "ready" and b["ready_to_commit"]


async def test_wrong_product_for_request_is_flagged(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "oat milk", "quantity": 1, "upc": "e1"}])
    assert any("low_match" in f for f in line(b)["needs_attention"])


async def test_commit_requires_exact_fingerprint_and_total(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    assert b["ready_to_commit"]
    bad_fp = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint="nope", approved_total=b["est_total"])
    bad_total = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"], approved_total=1.0)
    assert "changed" in bad_fp["error"] and "does not match" in bad_total["error"]
    assert FakeClient.carts == []


async def test_full_flow_with_ack_and_idempotent_commit(tools):
    b = await tools("kroger_stage_list", lines=[
        {"item": "green grapes", "quantity": 3, "upc": "0000000004022"}, {"item": "eggs", "quantity": 1, "upc": "e1"}])
    assert not b["ready_to_commit"]
    b = await tools("kroger_update_basket", basket_id=b["basket_id"],
                    changes=[{"line": 0, "acknowledge": True}])
    assert b["ready_to_commit"]
    r = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                    approved_total=b["est_total"])
    assert r["committed"] and len(FakeClient.carts) == 1
    assert {"upc": "0000000004022", "quantity": 3} in FakeClient.carts[0]
    again = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                        approved_total=b["est_total"])
    assert again["already_committed"] and len(FakeClient.carts) == 1  # never added twice
    led = await tools("kroger_cart_ledger")
    assert led["item_count"] == 2 and led["expected_total_before_tax_and_coupons"] > 18


async def test_changing_a_line_clears_its_acknowledgement(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "green grapes", "quantity": 3, "upc": "0000000004022"}])
    b = await tools("kroger_update_basket", basket_id=b["basket_id"], changes=[{"line": 0, "acknowledge": True}])
    assert b["ready_to_commit"]
    b = await tools("kroger_update_basket", basket_id=b["basket_id"], changes=[{"line": 0, "quantity": 5}])
    assert not b["ready_to_commit"] and line(b)["status"] == "needs_ack"


async def test_duplicate_of_recent_add_is_flagged_until_cleared(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"], approved_total=b["est_total"])
    b2 = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    assert any("duplicate" in f for f in line(b2)["needs_attention"])
    await tools("kroger_cart_cleared")
    b3 = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    assert b3["ready_to_commit"]


async def test_same_product_twice_in_one_basket(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"},
                                                 {"item": "18 eggs", "quantity": 1, "upc": "e1"}])
    assert any("duplicate_in_basket" in f for f in line(b, 1)["needs_attention"])


async def test_price_spike_vs_last_time(tools):
    prefs.record_add("eggs", "e1", EGGS["name"], 1, 1.80)
    with db.connect() as c:
        c.execute("UPDATE add_history SET cleared=1")  # not a duplicate, just history
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    assert any("price_spike" in f for f in line(b)["needs_attention"])


async def test_high_quantity_and_high_basket_total(tools, monkeypatch):
    b = await tools("kroger_stage_list", lines=[{"item": "chicken thighs", "quantity": 9, "upc": "c1"}])
    assert any("high_quantity" in f for f in line(b)["needs_attention"])
    monkeypatch.setenv("KROGER_RULES", json.dumps({"max_basket_total": 20, "max_qty_per_line": 20, "max_line_total": 500}))
    b = await tools("kroger_stage_list", lines=[{"item": "chicken thighs", "quantity": 9, "upc": "c1"}])
    assert b["lines"][0]["status"] == "ready" and not b["ready_to_commit"] and b["basket_flags"]
    b = await tools("kroger_update_basket", basket_id=b["basket_id"], acknowledge_basket=True)
    assert b["ready_to_commit"]


async def test_out_of_stock_cannot_be_acknowledged_away(tools):
    FakeClient.catalog["e1"] = prod("e1", EGGS["name"], 2.65, stock="TEMPORARILY_OUT_OF_STOCK")
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    b = await tools("kroger_update_basket", basket_id=b["basket_id"], changes=[{"line": 0, "acknowledge": True}])
    assert line(b)["status"] == "unavailable" and not b["ready_to_commit"]
    b = await tools("kroger_update_basket", basket_id=b["basket_id"], changes=[{"line": 0, "remove": True}])
    assert b["line_count"] == 0


async def test_blocklist_is_enforced_and_not_overridable(tools, monkeypatch):
    monkeypatch.setenv("KROGER_BLOCKLIST", "coca-cola")
    b = await tools("kroger_stage_list", lines=[{"item": "soda", "quantity": 1, "upc": "k1"}])
    b = await tools("kroger_update_basket", basket_id=b["basket_id"], changes=[{"line": 0, "acknowledge": True}])
    assert line(b)["status"] == "unavailable"
    rules = await tools("kroger_get_rules")
    assert rules["blocklist"] == ["coca-cola"]


async def test_price_rise_between_review_and_commit_forces_re_review(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 2, "upc": "e1"}])
    FakeClient.catalog["e1"] = prod("e1", EGGS["name"], 3.40)  # +28% after the user looked
    r = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                    approved_total=b["est_total"])
    assert "changed" in r["error"] and FakeClient.carts == []
    assert r["basket"]["est_total"] == 6.8


async def test_item_out_of_stock_at_commit_is_not_added(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    FakeClient.catalog["e1"] = prod("e1", EGGS["name"], 2.65, stock="TEMPORARILY_OUT_OF_STOCK")
    r = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                    approved_total=b["est_total"])
    assert "error" in r and FakeClient.carts == []


async def test_cart_failures_leave_basket_committable_and_nothing_logged(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    for exc, text in ((NeedsLogin("x"), "Not logged in"), (KrogerError("boom"), "rejected")):
        FakeClient.fail = exc
        r = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                        approved_total=b["est_total"])
        assert text in r["error"]
    assert (await tools("kroger_cart_ledger"))["item_count"] == 0
    FakeClient.fail = None
    r = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                    approved_total=b["est_total"])
    assert r["committed"]


async def test_unknown_outcome_blocks_blind_retry(tools):
    b = await tools("kroger_stage_list", lines=[{"item": "eggs", "quantity": 1, "upc": "e1"}])
    FakeClient.fail = TimeoutError()
    r = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                    approved_total=b["est_total"])
    assert "unknown" in r["error"].lower()
    FakeClient.fail = None
    r2 = await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"],
                     approved_total=b["est_total"])
    assert "Do NOT retry" in r2["error"] and FakeClient.carts == []


async def test_reconcile_finds_removed_and_extra_items_and_learns_weights(tools):
    b = await tools("kroger_stage_list", lines=[
        {"item": "green grapes", "quantity": 3, "upc": "0000000004022"}, {"item": "eggs", "quantity": 1, "upc": "e1"},
        {"item": "chicken thighs", "quantity": 1, "upc": "c1"}])
    b = await tools("kroger_update_basket", basket_id=b["basket_id"], changes=[{"line": 0, "acknowledge": True}])
    await tools("kroger_commit_basket", basket_id=b["basket_id"], fingerprint=b["fingerprint"], approved_total=b["est_total"])
    r = await tools("kroger_reconcile_receipt", receipt=[
        {"name": "Fresh Seedless Green Grapes", "quantity": 6.54, "paid": 18.25, "weight_lb": 6.54},
        {"name": "Kroger Cage Free Grade AA Large White Eggs", "quantity": 1, "paid": 2.65},
        {"name": "Coca-Cola Zero Sugar Soda Cans", "quantity": 1, "paid": 16.98}])
    assert [m["item"] for m in r["matched"]] == ["green grapes", "eggs"]
    assert r["added_but_not_on_receipt"][0]["item"] == "chicken thighs"
    assert r["on_receipt_but_not_added"][0]["receipt_name"].startswith("Coca-Cola")
    assert r["matched"][0]["learned_lb_per_unit"] == 2.18
    assert (await tools("kroger_cart_ledger"))["item_count"] == 0  # cleared by reconcile


async def test_direct_add_tools_no_longer_exist(tools):
    m = MCPServer("t")
    kroger.register(m)
    names = {t.name for t in await m.list_tools()}
    assert "kroger_add_to_cart" not in names and "kroger_add_list" not in names
    assert {"kroger_stage_list", "kroger_commit_basket"} <= names
