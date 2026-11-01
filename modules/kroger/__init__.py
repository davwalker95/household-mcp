"""Kroger / King Soopers module: register(mcp) adds the kroger_* tools."""
import asyncio
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse

import config
from storage import db
from . import preferences as prefs
from .auth import KrogerAuth, KrogerAuthError
from .client import KrogerClient, KrogerError, NeedsLogin

log = logging.getLogger("kroger")

CART_NOTE = "Items were added to your King Soopers cart, not ordered. Check out in the King Soopers app."
_local_listener: HTTPServer | None = None


def register(mcp) -> None:
    auth = KrogerAuth()
    client = KrogerClient(auth)

    def home_store(location_id: str | None) -> str:
        loc = location_id or db.get_setting("home_location_id")
        if not loc:
            raise KrogerError("No store set. Use kroger_find_stores then kroger_set_home_store first.")
        return loc

    # ---------- login plumbing ----------
    async def _finish(code: str, state: str) -> tuple[bool, str]:
        try:
            await auth.complete_login(code, state)
            return True, "Logged in to King Soopers. You can close this tab."
        except (KrogerAuthError, KeyError) as e:
            return False, str(e)

    @mcp.custom_route("/callback", methods=["GET"])
    async def callback(request: Request) -> HTMLResponse:
        q = request.query_params
        if not auth.login_in_progress or not q.get("code") or not q.get("state"):
            return HTMLResponse("No login in progress.", status_code=400)
        ok, msg = await _finish(q["code"], q["state"])
        return HTMLResponse(msg, status_code=200 if ok else 400)

    def start_local_listener(loop: asyncio.AbstractEventLoop) -> None:
        """stdio mode: catch the redirect on localhost while a login is in progress."""
        global _local_listener
        if _local_listener is not None:
            return
        u = urlparse(config.KROGER_REDIRECT_URI)
        if u.hostname not in ("localhost", "127.0.0.1"):
            return

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                q = parse_qs(urlparse(self.path).query)
                if urlparse(self.path).path != u.path or not auth.login_in_progress:
                    self.send_response(400); self.end_headers(); self.wfile.write(b"No login in progress."); return
                fut = asyncio.run_coroutine_threadsafe(
                    _finish(q.get("code", [""])[0], q.get("state", [""])[0]), loop
                )
                ok, msg = fut.result(30)
                self.send_response(200 if ok else 400); self.end_headers(); self.wfile.write(msg.encode())

            def log_message(self, *a):  # keep codes/state out of logs
                pass

        _local_listener = HTTPServer(("127.0.0.1", u.port or 8000), H)
        threading.Thread(target=_local_listener.serve_forever, daemon=True).start()

    # ---------- tools ----------
    @mcp.tool()
    async def kroger_find_stores(zip_code: str, limit: int = 5) -> dict:
        """Find King Soopers / Kroger-family stores near a zip code. Returns name, address and
        location_id for each. Use once to pick the user's store, then call kroger_set_home_store."""
        return {"stores": await client.find_stores(zip_code, limit)}

    @mcp.tool()
    async def kroger_set_home_store(location_id: str) -> dict:
        """Save the user's default store (a location_id from kroger_find_stores) so other tools
        don't need it passed every time. Prices and stock depend on this store."""
        db.set_setting("home_location_id", location_id)
        return {"home_location_id": location_id}

    @mcp.tool()
    async def kroger_search_products(term: str, location_id: str | None = None, limit: int = 8) -> dict:
        """Search products at the user's store. Returns candidates with product_id, upc, name, brand,
        size, price, promo_price, stock and aisle. Any candidate matching a saved preference for this
        term is flagged matches_preference. Mention out-of-stock or pricey items to the user."""
        loc = home_store(location_id)
        results = await client.search_products(term, loc, limit)
        pref = prefs.get(term)
        for r in results:
            r["matches_preference"] = bool(pref and pref["upc"] == r["upc"])
        return {"location_id": loc, "results": results, "saved_preference": pref}

    @mcp.tool()
    async def kroger_get_product(product_id: str, location_id: str | None = None) -> dict:
        """Full details (price, promo, stock, aisle) for one product at the user's store."""
        p = await client.get_product(product_id, home_store(location_id))
        return p or {"error": "Product not found at this store"}

    async def _lookup(upc: str) -> dict:
        try:
            return await client.get_product(upc, home_store(None)) or {}
        except KrogerError:
            return {}

    @mcp.tool()
    async def kroger_add_to_cart(items: list[dict]) -> dict:
        """Add products to the King Soopers cart. items: [{"upc": "...", "quantity": 1, "item": "chicken
        thighs"}]; `item` is the generic name the user asked for (used to learn preferences; optional).
        Returns per-item results. Adds to the cart only - nothing is ordered and the cart can't be read back."""
        for i in items:
            if not i.get("upc") or int(i.get("quantity", 0)) < 1:
                return {"error": "Each item needs a upc and quantity >= 1"}
        try:
            await client.add_to_cart(items)
        except NeedsLogin:
            return {"error": "Not logged in to King Soopers", "action": "Call kroger_auth_status for the login link"}
        except KrogerError as e:
            return {"error": str(e)}
        results = []
        for i in items:
            info = await _lookup(i["upc"])
            name = info.get("name")
            learned = prefs.record_add(
                i.get("item") or name or i["upc"], i["upc"], name, int(i["quantity"]),
                info.get("price"), info.get("product_id"), info.get("size"),
            )
            results.append({"upc": i["upc"], "name": name, "quantity": i["quantity"], "price": info.get("price"),
                            "added": True, **({"learned_preference": True} if learned else {})})
        return {"results": results, "note": CART_NOTE}

    @mcp.tool()
    async def kroger_add_list(lines: list[dict]) -> dict:
        """Convenience for a whole grocery list. lines: [{"item": "chicken thighs", "quantity": 2}].
        Items with a saved preference that is in stock are added straight away. Everything else comes
        back under needs_pick with candidates - choose one and call kroger_add_to_cart (passing `item`).
        Never guesses on ambiguous items."""
        loc = home_store(None)
        to_add, needs_pick, meta = [], [], {}
        for line in lines:
            text, qty = line["item"], int(line.get("quantity", 1))
            try:
                pref = prefs.get(text)
                if pref:
                    p = await client.get_product(pref["product_id"], loc)
                    if p and p["in_stock"]:
                        to_add.append({"upc": pref["upc"], "quantity": qty, "item": text})
                        meta[pref["upc"]] = p
                        continue
                    reason = "preferred product is out of stock" if p else "preferred product not found at this store"
                else:
                    reason = "no saved preference"
                cands = await client.search_products(text, loc, 5)
            except KrogerError as e:  # one bad line must not sink the whole list
                log.error("add_list line %r failed: %s", text, e)
                needs_pick.append({"item": text, "quantity": qty, "reason": f"lookup failed: {e}",
                                   "preferred": None, "candidates": []})
                continue
            needs_pick.append({"item": text, "quantity": qty, "reason": reason,
                               "preferred": pref["product_name"] if pref else None, "candidates": cands})
        added = []
        if to_add:
            try:
                await client.add_to_cart(to_add)
            except NeedsLogin:
                return {"error": "Not logged in to King Soopers", "action": "Call kroger_auth_status for the login link",
                        "needs_pick": needs_pick}
            except KrogerError as e:
                return {"error": str(e), "needs_pick": needs_pick}
            for a in to_add:
                p = meta[a["upc"]]
                prefs.record_add(a["item"], a["upc"], p["name"], a["quantity"], p["price"], p["product_id"], p["size"])
                added.append({"item": a["item"], "name": p["name"], "quantity": a["quantity"],
                              "price": p["price"], "promo_price": p["promo_price"], "stock": p["stock"]})
        return {"added": added, "needs_pick": needs_pick, "note": CART_NOTE}

    @mcp.tool()
    async def kroger_save_preference(item_name: str, product_id: str) -> dict:
        """Remember that a generic item (e.g. "chicken thighs") means this exact product. Explicit
        preferences always win over learned ones."""
        p = await client.get_product(product_id, home_store(None))
        if not p:
            return {"error": "Product not found at your store"}
        return prefs.save(item_name, p["product_id"], p["upc"], p["name"], p["size"])

    @mcp.tool()
    async def kroger_list_preferences(item_name: str | None = None) -> dict:
        """List saved (explicit or learned) product preferences, optionally for one item."""
        return {"preferences": prefs.list_all(item_name)}

    @mcp.tool()
    async def kroger_forget_preference(item_name: str) -> dict:
        """Remove a saved preference."""
        return {"forgotten": prefs.forget(item_name)}

    @mcp.tool()
    async def kroger_recent_adds(days: int = 14) -> dict:
        """Items added to the cart through this server recently (the Kroger API can't read the cart)."""
        return {"adds": prefs.recent(days)}

    @mcp.tool()
    async def kroger_auth_status() -> dict:
        """Whether the King Soopers login (needed for cart adds) is valid. If not, returns a login URL
        for the user to open in a browser and approve; call this again afterwards to confirm."""
        if await auth.user_token():
            return {"logged_in": True}
        start_local_listener(asyncio.get_running_loop())
        return {"logged_in": False, "login_url": auth.begin_login(),
                "instructions": "Open this URL, sign in to King Soopers and approve. The link is valid 10 minutes."}
