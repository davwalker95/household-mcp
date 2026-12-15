"""Stock check for Kendamil Goat infant formula around a center point. No logins, read-only.

Sources:
  - King Soopers / Kroger-family stores: official Kroger API (app credentials only)
  - Target stores: the public availability service target.com's own product page calls
  - Kendamil.com: the store's public Shopify product feed
Walmart and Amazon are not checked: they block automated requests, and we don't get around that.
"""
import asyncio
import logging
import math
import re

import httpx

import config
from modules.kroger.client import KrogerClient

log = logging.getLogger("formula_watch")

RADIUS_MILES = 15
MAX_STORES = 40

SEARCH_TERM = "kendamil goat infant formula"
KNOWN_UPC = "0085004523802"  # Kendamil Goat Whole Milk Powder Infant Formula 28.2 oz

TARGET_TCIN = "88379079"  # Kendamil Goat Infant Powder Formula 28.2oz
TARGET_URL = f"https://www.target.com/p/-/A-{TARGET_TCIN}"
TARGET_FIATS = "https://redsky.target.com/redsky_aggregations/v1/web/fiats_v1"
KENDAMIL_FEED = "https://us.kendamil.com/products.json?limit=250"
KENDAMIL_HANDLE = "goat-first-infant-milk"
KENDAMIL_URL = f"https://us.kendamil.com/products/{KENDAMIL_HANDLE}"

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# Sellers we can't check automatically; shown as links to check by hand.
MANUAL_LINKS = [("Walmart", "https://www.walmart.com/search?q=kendamil+goat+infant+formula")]

AVAILABLE = ("in_stock", "low")
LABEL = {
    "in_stock": "IN STOCK",
    "low": "LOW STOCK (in stock, few left)",
    "out": "Out of stock",
    "not_listed": "Not carried",
    "unknown": "Unknown",
    "error": "Check failed",
}


def center_short() -> str:
    return config.FORMULA_WATCH_CENTER_NAME.split(",")[0]


def scope_text() -> str:
    return f"King Soopers + Target within {RADIUS_MILES} mi of {config.FORMULA_WATCH_CENTER_NAME}, plus Kendamil.com"


def distance_note() -> str:
    return (f"Miles are straight-line from {center_short()} (Target's are from ZIP {config.FORMULA_WATCH_ZIP}), "
            "not driving distance.")


def miles_from_center(lat: float | None, lon: float | None) -> float | None:
    """Straight-line (as the crow flies) miles from the center point."""
    if lat is None or lon is None:
        return None
    p1, p2 = math.radians(config.FORMULA_WATCH_LAT), math.radians(lat)
    dp, dl = p2 - p1, math.radians(lon - config.FORMULA_WATCH_LON)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(3958.8 * 2 * math.asin(math.sqrt(a)), 1)


def by_status_then_distance(r: dict) -> tuple:
    order = {"in_stock": 0, "low": 1, "out": 2, "unknown": 3, "error": 4, "not_listed": 5}
    miles = r.get("miles")
    return (order.get(r["status"], 9), miles if miles is not None else 999)


def _err(e: Exception) -> str:
    """Short, safe error text: never the raw exception, which can carry request URLs and keys."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    return type(e).__name__


def is_target_product(p: dict) -> bool:
    name = (p.get("name") or "").lower()
    if p.get("upc") == KNOWN_UPC:
        return True
    return "kendamil" in name and "goat" in name and "infant" in name and "toddler" not in name


async def nearby_stores(client: KrogerClient) -> list[dict]:
    data = await client._get(
        "/locations",
        {
            "filter.latLong.near": f"{config.FORMULA_WATCH_LAT},{config.FORMULA_WATCH_LON}",
            "filter.radiusInMiles": RADIUS_MILES,
            "filter.limit": MAX_STORES,
        },
    )
    stores = []
    for s in data.get("data", []):
        a = s.get("address") or {}
        geo = s.get("geolocation") or {}
        stores.append({
            "retailer": "King Soopers",
            "location_id": s.get("locationId"),
            "name": s.get("name"),
            "address": f"{a.get('addressLine1', '')}, {a.get('city', '')} {a.get('zipCode', '')}".strip(", "),
            "phone": s.get("phone"),
            "miles": miles_from_center(geo.get("latitude"), geo.get("longitude")),
        })
    # fuel centers are listed as separate locations next to the grocery store; skip them
    return [s for s in stores if s["location_id"] and "fuel" not in (s["name"] or "").lower()]


async def check_store(client: KrogerClient, store: dict, sem: asyncio.Semaphore) -> dict:
    async with sem:
        for attempt in range(3):  # Kroger returns the odd 503; retry before giving up
            try:
                results = await client.search_products(SEARCH_TERM, store["location_id"], limit=10)
                break
            except Exception as e:  # one store failing must not sink the whole run
                if attempt == 2:
                    return {**store, "status": "error", "detail": _err(e)}
                await asyncio.sleep(2 * (attempt + 1))
    hits = [p for p in results if is_target_product(p)]
    if not hits:
        return {**store, "status": "not_listed", "detail": "not carried / not listed at this store"}
    p = hits[0]
    stock = p["stock"]
    return {
        **store,
        "status": {"HIGH": "in_stock", "LOW": "low", "TEMPORARILY_OUT_OF_STOCK": "out"}.get(stock, "unknown"),
        "detail": stock,
        "price": p["effective_price"],
        "aisle": p["aisle"],
        "url": f"https://www.kingsoopers.com/p/-/{p['upc'] or KNOWN_UPC}",
    }


async def check_target(http: httpx.AsyncClient) -> list[dict]:
    """Per-store Target availability (in store / pickup) for every Target within RADIUS_MILES."""
    failed = {"retailer": "Target", "location_id": "target", "name": "Target (all nearby)", "address": "",
              "status": "error", "url": TARGET_URL}
    try:
        # The availability service needs the public web key that target.com puts in its own product pages.
        # Read it from the live page each run rather than storing one.
        page = await http.get(TARGET_URL)
        found = re.findall(r'apiKey\\?":\\?"([0-9a-f]{40})', page.text)
        if not found:
            return [{**failed, "detail": "couldn't read target.com page"}]
        r = await http.get(TARGET_FIATS, params={
            "key": found[0], "tcin": TARGET_TCIN, "nearby": config.FORMULA_WATCH_ZIP, "radius": RADIUS_MILES,
            "limit": 20, "include_only_available_stores": "false", "requested_quantity": 1,
        })
        r.raise_for_status()
        locations = r.json()["data"]["fulfillment_fiats"]["locations"]
    except Exception as e:
        return [{**failed, "detail": _err(e)}]
    rank = {"IN_STOCK": 2, "LIMITED_STOCK": 1}
    out = []
    for loc in locations:
        st = loc.get("store") or {}
        a = st.get("mailing_address") or {}
        in_store = (loc.get("in_store_only") or {}).get("availability_status", "")
        pickup = (loc.get("order_pickup") or {}).get("availability_status", "")
        score = max(rank.get(in_store, 0), rank.get(pickup, 0))
        qty = int(loc.get("location_available_to_promise_quantity") or 0)
        out.append({
            "retailer": "Target",
            "location_id": f"target-{loc.get('location_id')}",
            "name": f"Target - {st.get('location_name', loc.get('location_id'))}",
            "address": f"{a.get('address_line1', '')}, {a.get('city', '')} {(a.get('postal_code') or '')[:5]}",
            "phone": st.get("main_voice_phone_number"),
            "miles": round(float(loc["distance"]), 1) if loc.get("distance") is not None else None,  # from the ZIP
            "status": "in_stock" if score == 2 else "low" if score == 1 else "out",
            "detail": f"in store {in_store or '?'}, pickup {pickup or '?'}, qty {qty}",
            "url": TARGET_URL,
        })
    return out


async def check_kendamil(http: httpx.AsyncClient) -> dict:
    row = {"retailer": "Kendamil", "location_id": "kendamil-online", "name": "Kendamil.com (ships to you)",
           "address": "online", "url": KENDAMIL_URL}
    try:
        r = await http.get(KENDAMIL_FEED)
        r.raise_for_status()
        product = next((p for p in r.json()["products"] if p["handle"] == KENDAMIL_HANDLE), None)
    except Exception as e:
        return {**row, "status": "error", "detail": _err(e)}
    if not product:
        return {**row, "status": "not_listed", "detail": "product no longer listed"}
    variants = product.get("variants") or []
    available = any(v.get("available") for v in variants)
    price = float(variants[0]["price"]) if variants and variants[0].get("price") else None
    return {**row, "status": "in_stock" if available else "out", "detail": "available" if available else "sold out",
            "price": price}


async def run_check(client: KrogerClient) -> list[dict]:
    """Check every source once. Returns one row per place, sorted in-stock first, then nearest first."""
    try:
        stores = await nearby_stores(client)
    except Exception as e:
        log.warning("kroger store lookup failed: %s", _err(e))
        stores, kroger = [], [{"retailer": "King Soopers", "location_id": "kroger", "name": "King Soopers (all nearby)",
                               "address": "", "status": "error", "detail": _err(e)}]
    else:
        sem = asyncio.Semaphore(4)
        kroger = list(await asyncio.gather(*(check_store(client, s, sem) for s in stores)))
    async with httpx.AsyncClient(headers=BROWSER_HEADERS, timeout=25, follow_redirects=True) as http:
        target, kendamil = await asyncio.gather(check_target(http), check_kendamil(http))
    return sorted([*kroger, *target, kendamil], key=by_status_then_distance)


def headline(results: list[dict]) -> str:
    avail = [r for r in results if r["status"] in AVAILABLE]
    if avail:
        return f"Kendamil Goat IN STOCK at {len(avail)} place(s)"
    carried = [r for r in results if r["status"] not in ("not_listed", "error")]
    return f"Kendamil Goat out of stock at all {len(carried)} places checked"
