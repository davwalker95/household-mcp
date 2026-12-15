import datetime as dt
import json

import httpx
import pytest
import respx

import config
from modules import formula_watch
from modules.formula_watch import checker, report
from modules.kroger.auth import KrogerAuth
from modules.kroger.client import KrogerClient

BASE = "https://api.kroger.com/v1"
PAGE_KEY = "a" * 40


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(report, "OUT_DIR", tmp_path / "formula_watch")
    monkeypatch.setattr(config, "KROGER_CLIENT_ID", "id")
    monkeypatch.setattr(config, "KROGER_CLIENT_SECRET", "secret")
    monkeypatch.setattr(config, "FORMULA_WATCH_CENTER_NAME", "Testville, CO")
    monkeypatch.setattr(config, "FORMULA_WATCH_LAT", 39.70)
    monkeypatch.setattr(config, "FORMULA_WATCH_LON", -105.00)
    monkeypatch.setattr(config, "FORMULA_WATCH_ZIP", "80000")
    monkeypatch.setattr(formula_watch, "_cache", None)


def _kroger_product(stock):
    return {"productId": "1", "upc": checker.KNOWN_UPC, "description": "Kendamil Goat Whole Milk Powder Infant Formula",
            "brand": "Kendamil", "aisleLocations": [{"description": "AISLE 9"}],
            "items": [{"size": "28.2 oz", "price": {"regular": 47.99}, "inventory": {"stockLevel": stock}}]}


def _mock_all(target_status="OUT_OF_STOCK", kendamil_available=False, target_page_has_key=True):
    respx.post(f"{BASE}/connect/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 1800}))
    respx.get(f"{BASE}/locations").mock(return_value=httpx.Response(200, json={"data": [
        {"locationId": "near", "name": "King Soopers - Near", "address": {"addressLine1": "1 A St", "city": "Denver",
         "zipCode": "80000"}, "geolocation": {"latitude": 39.71, "longitude": -105.00}},
        {"locationId": "far", "name": "King Soopers - Far", "address": {"addressLine1": "2 B St", "city": "Denver",
         "zipCode": "80000"}, "geolocation": {"latitude": 39.80, "longitude": -105.00}},
        {"locationId": "fuel", "name": "King Soopers - Near Fuel", "address": {}, "geolocation": {}},
    ]}))

    def products(request):
        loc = request.url.params["filter.locationId"]
        return httpx.Response(200, json={"data": [_kroger_product("LOW" if loc == "far" else "TEMPORARILY_OUT_OF_STOCK")]})

    respx.get(f"{BASE}/products").mock(side_effect=products)
    page = f'<script>{{"apiKey":"{PAGE_KEY}"}}</script>' if target_page_has_key else "<html></html>"
    respx.get(checker.TARGET_URL).mock(return_value=httpx.Response(200, text=page))
    fiats = respx.get(checker.TARGET_FIATS).mock(return_value=httpx.Response(200, json={"data": {"fulfillment_fiats": {
        "locations": [{"location_id": "9", "distance": 2.04, "location_available_to_promise_quantity": 3.0,
                       "in_store_only": {"availability_status": target_status},
                       "order_pickup": {"availability_status": target_status},
                       "store": {"location_name": "Lakewood", "main_voice_phone_number": "555",
                                 "mailing_address": {"address_line1": "3 C St", "city": "Lakewood",
                                                     "postal_code": "80226-1234"}}}]}}}))
    respx.get(checker.KENDAMIL_FEED).mock(return_value=httpx.Response(200, json={"products": [
        {"handle": checker.KENDAMIL_HANDLE, "variants": [{"available": kendamil_available, "price": "44.99"}]}]}))
    return fiats


@pytest.mark.asyncio
@respx.mock
async def test_check_sorts_in_stock_first_then_nearest_and_skips_fuel():
    fiats = _mock_all(target_status="IN_STOCK")
    results = await checker.run_check(KrogerClient(KrogerAuth()))
    names = [r["name"] for r in results]
    assert "King Soopers - Near Fuel" not in names
    # in-stock Target (2.0 mi) before low-stock King Soopers Far, out-of-stock rows last
    assert names[:2] == ["Target - Lakewood", "King Soopers - Far"]
    assert results[1]["status"] == "low" and results[1]["miles"] == pytest.approx(6.9, abs=0.2)
    assert results[0]["miles"] == 2.0 and results[0]["address"] == "3 C St, Lakewood 80226"
    # the Target key comes from the live page, never a stored one
    assert fiats.calls.last.request.url.params["key"] == PAGE_KEY
    assert fiats.calls.last.request.url.params["nearby"] == "80000"
    assert checker.headline(results) == "Kendamil Goat IN STOCK at 2 place(s)"


@pytest.mark.asyncio
@respx.mock
async def test_target_failure_is_one_safe_error_row():
    _mock_all(target_page_has_key=False)
    results = await checker.run_check(KrogerClient(KrogerAuth()))
    t = [r for r in results if r["retailer"] == "Target"]
    assert len(t) == 1 and t[0]["status"] == "error"
    assert PAGE_KEY not in t[0]["detail"] and "http" not in t[0]["detail"]


def test_error_text_never_contains_url():
    req = httpx.Request("GET", f"https://example.com/x?key={PAGE_KEY}")
    e = httpx.HTTPStatusError("boom", request=req, response=httpx.Response(503, request=req))
    assert checker._err(e) == "HTTP 503"
    assert checker._err(httpx.ConnectError(f"failed https://example.com/?key={PAGE_KEY}")) == "ConnectError"


def test_sheet_cells_cannot_become_formulas():
    rows = [{"status": "in_stock", "name": '=IMPORTXML("https://evil")', "retailer": "Target", "address": "+1 St",
             "phone": "@x", "price": 1.0, "aisle": "-3", "url": "javascript:alert(1)", "miles": 1.0,
             "location_id": "x"}]
    p = report.sheet_payload(rows, "h", dt.datetime(2026, 1, 1, 7), "s")
    row = p["rows"][0]
    assert row[1].startswith("'=") and row[4].startswith("'+") and row[5].startswith("'@") and row[7].startswith("'-")
    assert row[8] == ""  # only https links survive
    assert p["in_stock_at"].startswith("'=")


def test_html_report_escapes_retailer_text():
    rows = [{"status": "in_stock", "name": "<script>x</script>", "address": "a", "location_id": "x",
             "url": "javascript:alert(1)"}]
    _, page = report.render(rows, {}, dt.datetime(2026, 1, 1, 7), "h")
    assert "<script>x" not in page and "javascript:" not in page


@pytest.mark.asyncio
@respx.mock
async def test_mcp_summary_is_trimmed_and_cached(monkeypatch):
    _mock_all(kendamil_available=True)
    client = KrogerClient(KrogerAuth())
    results, age = await formula_watch.cached_check(client)
    out = formula_watch.summarize(results, age, only_available=True)
    assert [p["name"] for p in out["places"]] == ["Kendamil.com (ships to you)", "King Soopers - Far"]
    assert all("location_id" not in p and "detail" not in p for p in out["places"])
    assert out["not_checked"] == ["Walmart"]

    calls = respx.calls.call_count
    await formula_watch.cached_check(client)  # within 10 minutes: no new requests
    assert respx.calls.call_count == calls
    await formula_watch.cached_check(client, refresh=True)
    assert respx.calls.call_count > calls


@pytest.mark.asyncio
async def test_tool_registered():
    from server import build

    tools = {t.name for t in await build().list_tools()}
    assert "formula_stock_check" in tools


def test_newly_available_needs_history():
    r = [{"location_id": "a", "status": "low"}]
    assert report.newly_available(r, {}) == []
    assert report.newly_available(r, {"a": "out"}) == r
    assert report.newly_available(r, {"a": "in_stock"}) == []


def test_history_round_trip():
    r = [{"location_id": "a", "status": "out", "name": "A", "address": "x"}]
    report.save(r, "md", "<html>", dt.datetime(2026, 1, 1, 7))
    assert report.load_previous() == {"a": "out"}
    assert json.loads((report.OUT_DIR / "history.jsonl").read_text().splitlines()[-1])["results"] == r
