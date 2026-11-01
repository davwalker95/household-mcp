import httpx
import pytest
import respx

import config
from modules.kroger import preferences as prefs
from modules.kroger.auth import KrogerAuth, KrogerAuthError
from modules.kroger.client import KrogerClient, NeedsLogin
from storage import db

BASE = "https://api.kroger.com/v1"


@pytest.fixture(autouse=True)
def tmp_data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "KROGER_CLIENT_ID", "id")
    monkeypatch.setattr(config, "KROGER_CLIENT_SECRET", "secret")


def test_normalise():
    assert prefs.normalise("Chicken Thigh") == prefs.normalise("chicken thighs")
    assert prefs.normalise("Tomatoes") == "tomato"
    assert prefs.normalise("Berries") == "berry"
    assert prefs.normalise("Asparagus") == "asparagus"


def test_learning_after_two_adds():
    assert prefs.record_add("chicken thighs", "111", "Thighs", 1, 5.0) is None
    assert prefs.get("chicken thigh") is None
    assert prefs.record_add("Chicken Thigh", "111", "Thighs", 1, 5.0) == "learned"
    assert prefs.get("chicken thighs")["source"] == "learned"


def test_explicit_wins():
    prefs.save("milk", "9", "9", "Store milk", None)
    for _ in range(3):
        prefs.record_add("milk", "8", "Other milk", 1, 3.0)
    assert prefs.get("milk")["upc"] == "9"


@pytest.mark.asyncio
@respx.mock
async def test_search_and_token_cache():
    tok = respx.post(f"{BASE}/connect/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "a", "expires_in": 1800}))
    respx.get(f"{BASE}/products").mock(return_value=httpx.Response(200, json={"data": [{
        "productId": "1", "upc": "0001", "description": "Thighs", "brand": "X",
        "items": [{"size": "2 lb", "price": {"regular": 6.99, "promo": 0}, "inventory": {"stockLevel": "LOW"}}],
        "aisleLocations": [{"description": "Meat"}]}]}))
    c = KrogerClient(KrogerAuth())
    for _ in range(2):
        r = await c.search_products("thighs", "123")
    assert r[0]["price"] == 6.99 and r[0]["promo_price"] is None and r[0]["aisle"] == "Meat"
    assert tok.call_count == 1


@pytest.mark.asyncio
async def test_cart_needs_login_and_state_validation():
    a = KrogerAuth()
    with pytest.raises(NeedsLogin):
        await KrogerClient(a).add_to_cart([{"upc": "1", "quantity": 1}])
    with pytest.raises(KrogerAuthError):
        await a.complete_login("code", "forged-state")
    assert "state=" in a.begin_login()


@pytest.mark.asyncio
@respx.mock
async def test_login_roundtrip_encrypts_tokens():
    respx.post(f"{BASE}/connect/oauth2/token").mock(return_value=httpx.Response(
        200, json={"access_token": "ACCESS", "refresh_token": "REFRESH", "expires_in": 1800}))
    a = KrogerAuth()
    state = a.begin_login().split("state=")[1].split("&")[0]
    await a.complete_login("code", state)
    assert b"ACCESS" not in a._token_file.read_bytes()
    assert await a.user_token() == "ACCESS"


@pytest.mark.asyncio
@respx.mock
async def test_long_search_terms_are_trimmed_to_8_words():
    respx.post(f"{BASE}/connect/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "a", "expires_in": 1800}))
    route = respx.get(f"{BASE}/products").mock(return_value=httpx.Response(200, json={"data": []}))
    await KrogerClient(KrogerAuth()).search_products("one two three four five six seven eight nine ten", "123")
    assert route.calls.last.request.url.params["filter.term"] == "one two three four five six seven eight"
