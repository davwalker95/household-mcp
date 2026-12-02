"""Thin Kroger public API client (locations, products, cart)."""
import logging

import httpx

import config
from .auth import IPV4_ONLY, KrogerAuth

log = logging.getLogger("kroger.client")

MAX_TERM_WORDS = 8


class KrogerError(Exception):
    pass


class NeedsLogin(KrogerError):
    pass


def _summarize(p: dict) -> dict:
    """Flatten a Kroger product into the fields Claude (and the safety rails) care about."""
    items = p.get("items") or [{}]
    it = items[0]
    price = it.get("price") or {}
    stock = (it.get("inventory") or {}).get("stockLevel")
    aisles = p.get("aisleLocations") or []
    regular, promo = price.get("regular"), price.get("promo") or None
    effective = promo if promo is not None else regular
    by_weight = it.get("soldBy") == "WEIGHT"
    return {
        "product_id": p.get("productId"),
        "upc": p.get("upc"),
        "name": p.get("description"),
        "brand": p.get("brand"),
        "size": it.get("size"),
        "price": regular,
        "promo_price": promo,
        "effective_price": effective,  # what you actually pay per unit (per lb when sold_by_weight)
        "sold_by_weight": by_weight,
        "price_unit": "per lb" if by_weight else "each",
        "stock": stock or "UNKNOWN",  # HIGH / LOW / TEMPORARILY_OUT_OF_STOCK
        "in_stock": stock != "TEMPORARILY_OUT_OF_STOCK",
        "aisle": aisles[0].get("description") if aisles else None,
    }


class KrogerClient:
    def __init__(self, auth: KrogerAuth, http: httpx.AsyncClient | None = None):
        self.auth = auth
        self._http = http or httpx.AsyncClient(timeout=20, base_url=config.KROGER_API_BASE, transport=IPV4_ONLY())

    async def _get(self, path: str, params: dict) -> dict:
        token = await self.auth.app_token()
        r = await self._http.get(path, params=params, headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 401:  # stale cached app token
            self.auth._app_token = None
            token = await self.auth.app_token()
            r = await self._http.get(path, params=params, headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            log.error("GET %s -> %s %s", path, r.status_code, r.text[:200])
            raise KrogerError(f"Kroger API error {r.status_code} on {path}")
        return r.json()

    async def find_stores(self, zip_code: str, limit: int = 10) -> list[dict]:
        data = await self._get(
            "/locations", {"filter.zipCode.near": zip_code, "filter.limit": limit}
        )
        out = []
        for s in data.get("data", []):
            a = s.get("address") or {}
            out.append(
                {
                    "location_id": s.get("locationId"),
                    "name": s.get("name"),
                    "chain": s.get("chain"),
                    "address": f"{a.get('addressLine1', '')}, {a.get('city', '')}, {a.get('state', '')} {a.get('zipCode', '')}",
                }
            )
        return out

    async def search_products(self, term: str, location_id: str, limit: int = 8) -> list[dict]:
        term = " ".join(term.split()[:MAX_TERM_WORDS])  # Kroger 400s on more than 8 words (PRODUCT-2019)
        data = await self._get(
            "/products",
            {"filter.term": term, "filter.locationId": location_id, "filter.limit": limit},
        )
        return [_summarize(p) for p in data.get("data", [])]

    async def get_product(self, product_id: str, location_id: str) -> dict | None:
        try:
            data = await self._get(f"/products/{product_id}", {"filter.locationId": location_id})
        except KrogerError:
            return None
        d = data.get("data")
        return _summarize(d) if d else None

    async def add_to_cart(self, items: list[dict]) -> None:
        """items: [{'upc': str, 'quantity': int}]. Raises NeedsLogin if no user token."""
        token = await self.auth.user_token()
        if not token:
            raise NeedsLogin("Kroger login required")
        body = {
            "items": [
                {"upc": i["upc"], "quantity": int(i["quantity"]), "modality": "PICKUP"} for i in items
            ]
        }
        r = await self._http.put("/cart/add", json=body, headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 401:
            raise NeedsLogin("Kroger login expired")
        if r.status_code not in (200, 204):
            log.error("cart/add -> %s %s", r.status_code, r.text[:200])
            raise KrogerError(f"Kroger cart error {r.status_code}: {r.text[:200]}")
