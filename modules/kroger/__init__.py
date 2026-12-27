"""Kroger / King Soopers module: register(mcp) adds the kroger_* tools."""
import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse

import config
from storage import db
from . import ledger, staging
from . import preferences as prefs
from . import rules as rules_mod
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

    # ---------- stage -> review -> commit (the only way items reach the cart) ----------
    @mcp.tool()
    async def kroger_stage_list(lines: list[dict]) -> dict:
        """Step 1 of adding groceries. Builds a DRAFT basket; nothing touches the King Soopers cart yet.
        lines: [{"item": "chicken thighs", "quantity": 2, "unit": "lb" (optional, for by-weight items),
        "upc": "..." (optional, a candidate you already picked), "skylight_item": "..." (optional, from
        grocery_start)}]. Lines with a saved preference are resolved
        automatically; others come back as needs_pick with candidates. Returns every line with units,
        estimated weight and cost (by-weight items such as produce and deli are priced per lb and weighed
        by the store), warnings, the estimated basket total, a basket_id and a fingerprint. You MUST show the
        user all lines, totals and warnings and get explicit approval before kroger_commit_basket."""
        loc, rules = home_store(None), rules_mod.load()
        if not lines:
            return {"error": "No lines given."}
        if len(lines) > rules["max_lines"]:
            return {"error": f"Too many lines ({len(lines)}); stage at most {rules['max_lines']} at a time."}
        last, dup = staging._history(rules)
        resolved = await asyncio.gather(
            *[staging.resolve(client, loc, spec, i, rules, last, dup) for i, spec in enumerate(lines)])
        return staging.save(staging.new_basket_id(), loc, list(resolved), rules, False)

    @mcp.tool()
    async def kroger_get_basket(basket_id: str) -> dict:
        """Current state of a staged or committed basket (lines, estimates, warnings, fingerprint)."""
        b, lines = staging.load(basket_id)
        if not b:
            return {"error": "Unknown basket_id."}
        return staging.view(basket_id, b["location_id"], lines, rules_mod.load(), bool(b["basket_ack"]),
                            b["status"], b["fingerprint"], b["est_total"])

    @mcp.tool()
    async def kroger_update_basket(basket_id: str, changes: list[dict] | None = None, add: list[dict] | None = None,
                                   acknowledge_basket: bool = False) -> dict:
        """Edit a staged basket. changes: [{"line": 0, "quantity": 2, "unit": "lb", "upc": "<candidate upc>",
        "remove": true, "acknowledge": true}] (all keys except line optional). Changing quantity, unit or product
        re-checks the line and clears its acknowledgements. Use "acknowledge" ONLY after the user has seen that
        line's warning and said it is OK (it never overrides unavailable lines: remove or replace those).
        add: new line specs like kroger_stage_list. acknowledge_basket confirms a high basket total.
        Returns the updated basket with a NEW fingerprint."""
        b, lines = staging.load(basket_id)
        if not b:
            return {"error": "Unknown basket_id."}
        rules = rules_mod.load()
        if b["status"] != "staged":
            return {"error": f"Basket is {b['status']}; only staged baskets can be edited. Stage a new one."}
        if staging.expired(b, rules):
            return {"error": "Basket expired (prices go stale). Stage a new one."}
        loc = b["location_id"]
        last, dup = staging._history(rules)
        by_idx, errors, acks = {ln["idx"]: ln for ln in lines}, [], []
        for ch in changes or []:
            ln = by_idx.get(ch.get("line"))
            if not ln or ln.get("removed"):
                errors.append(f"No such line: {ch.get('line')}")
                continue
            if ch.get("remove"):
                ln["removed"] = True
                continue
            touched = False
            try:
                if "quantity" in ch:
                    ln["requested_qty"], touched = float(ch["quantity"]), True
            except (TypeError, ValueError):
                errors.append(f"Line {ln['idx']}: bad quantity")
                continue
            if "unit" in ch:
                ln["requested_unit"], touched = ch["unit"], True
            if ch.get("upc"):
                p = await client.get_product(str(ch["upc"]), loc)
                if not p:
                    errors.append(f"Line {ln['idx']}: UPC {ch['upc']} not found at your store")
                    continue
                pref = prefs.get(ln["item"])
                ln.update(product=staging._slim(p), source="upc", candidates=[],
                          locked=bool(pref and pref["upc"] == str(ch["upc"])))
                touched = True
            if touched:
                ln["acked"] = []
                if ln.get("product"):
                    staging.evaluate(ln, rules, last, dup)
            if ch.get("acknowledge"):
                acks.append(ln["idx"])
        staging._apply_basket_dups(lines)
        for idx in acks:
            ln = by_idx[idx]
            if ln.get("product") and not ln.get("removed"):
                ln["acked"] = sorted({f["code"] for f in ln["flags"] if f["severity"] == "block"})
        for spec in add or []:
            idx = max([ln["idx"] for ln in lines], default=-1) + 1
            ln = await staging.resolve(client, loc, spec, idx, rules, last, dup)
            lines.append(ln)
            by_idx[idx] = ln
        if len(staging.active(lines)) > rules["max_lines"]:
            return {"error": f"Too many lines; at most {rules['max_lines']}."}
        out = staging.save(basket_id, loc, lines, rules, bool(b["basket_ack"]) or acknowledge_basket)
        if errors:
            out["update_errors"] = errors
        return out

    @mcp.tool()
    async def kroger_commit_basket(basket_id: str, fingerprint: str, approved_total: float) -> dict:
        """Step 2: add an approved basket to the King Soopers cart. Call ONLY after the user has seen the full
        basket and explicitly approved it. fingerprint must be the latest from kroger_stage_list /
        kroger_update_basket / kroger_get_basket, and approved_total the estimated total the user was shown.
        Re-checks live prices and stock first; if anything got worse it returns the basket for a new review
        instead of adding. Safe to retry: a committed basket is never added twice. Adds to the cart only (not an
        order); the user checks out in the King Soopers app."""
        b, lines = staging.load(basket_id)
        if not b:
            return {"error": "Unknown basket_id."}
        if b["status"] == "committed":
            return {**json.loads(b["result"] or "{}"), "already_committed": True,
                    "note": "This basket was already added; nothing was added again."}
        if b["status"] == "committing":
            return {"error": "A previous commit of this basket may or may not have completed. Do NOT retry blindly: "
                             "ask the user to look at their King Soopers cart, then stage a new basket for anything missing."}
        if b["status"] != "staged":
            return {"error": f"Basket is {b['status']}."}
        rules, loc = rules_mod.load(), b["location_id"]
        if staging.expired(b, rules):
            return {"error": "Basket expired (prices go stale). Stage a new one."}
        if fingerprint != b["fingerprint"]:
            return {"error": "The basket changed since it was reviewed. Call kroger_get_basket and show the user again."}
        if abs(float(approved_total) - b["est_total"]) > 0.01:
            return {"error": f"approved_total {approved_total} does not match the basket's estimated total "
                             f"{b['est_total']}. Show the user the real total and get approval for it."}
        v = staging.view(basket_id, loc, lines, rules, bool(b["basket_ack"]), "staged", b["fingerprint"], b["est_total"])
        if not v["ready_to_commit"]:
            return {"error": "Basket is not ready to commit: some lines need a pick, acknowledgement or removal.",
                    "basket": v}
        try:
            changed = await staging.revalidate(client, loc, lines, rules)
        except KrogerError as e:
            return {"error": f"Could not re-check live prices ({e}). Nothing was added; try again."}
        if changed:
            fresh = staging.save(basket_id, loc, lines, rules, bool(b["basket_ack"]))
            if not fresh["ready_to_commit"] or fresh["est_total"] > b["est_total"] + 0.01:
                return {"error": "Prices or stock changed since you reviewed this basket. Nothing was added. "
                                 "Show the user the updated basket and get approval again.", "basket": fresh}
        if not staging.set_status(basket_id, "committing", expect="staged"):
            return {"error": "Basket is already being committed."}
        items = [{"upc": ln["product"]["upc"], "quantity": ln["units"]} for ln in staging.active(lines)]
        try:
            await client.add_to_cart(items)
        except NeedsLogin:
            staging.set_status(basket_id, "staged")
            return {"error": "Not logged in to King Soopers", "action": "Call kroger_auth_status for the login link"}
        except KrogerError as e:
            staging.set_status(basket_id, "staged")
            return {"error": f"Kroger rejected the cart add ({e}). Nothing was added."}
        except Exception as e:  # network blip mid-request: the add may have gone through
            log.exception("commit outcome unknown")
            return {"error": f"Outcome unknown ({type(e).__name__}). The items may be in the cart; ask the user "
                             "to check before staging again."}
        learned = staging.record_committed(basket_id, lines)
        total = staging.basket_total(lines)
        result = {
            "committed": True, "basket_id": basket_id, "estimated_total": total,
            "items_added": [{"item": ln["item"], "product": ln["product"]["name"], "units": ln["units"],
                             "est_weight_lb": ln.get("est_weight_lb"), "est_line_total": ln["est_line_total"]}
                            for ln in staging.active(lines)],
            "learned_preferences": learned,
            "cart_ledger_expected_total": ledger.current()["expected_total_before_tax_and_coupons"],
            "note": CART_NOTE + " At checkout, compare the cart total to cart_ledger_expected_total (it is an "
                    "estimate before tax and coupons). After checking out, run kroger_reconcile_receipt.",
        }
        from modules import skylight  # here because skylight imports this package
        if skylight.connected():
            result["next_step"] = ("Tell the user it's in the cart and ask if they want anything else. If not, call "
                                   "grocery_good_to_go and ask \"Are you good to go?\"")
        staging.set_status(basket_id, "committed", result=result)
        return result

    @mcp.tool()
    async def kroger_cart_ledger() -> dict:
        """What this server has added to the cart since the last checkout, with an estimated total (before tax
        and coupons). The King Soopers API can't read the cart, so this is only a record of our adds: items the
        user added or removed in the app are not reflected. Use it to sanity-check the cart before checkout."""
        out = ledger.current()
        out["note"] = "Only reflects items added through this server."
        return out

    @mcp.tool()
    async def kroger_cart_cleared() -> dict:
        """Mark the ledger as checked out/cleared (use when the user emptied or checked out the cart without a
        receipt to reconcile). Resets duplicate warnings and the expected total."""
        return {"cleared_items": ledger.mark_cleared()}

    @mcp.tool()
    async def kroger_reconcile_receipt(receipt: list[dict], mark_cleared: bool = True) -> dict:
        """After checkout, compare the real order with what we added. receipt: [{"name": "<product name as on
        the receipt>", "quantity": 2, "paid": 16.28, "weight_lb": 6.54 (only for by-weight items)}]. Returns
        matched lines (estimate vs paid), items added but missing from the receipt (user removed them or the
        store skipped them), receipt items we never added (user added them in the app), and totals. Also
        teaches the server how heavy one unit of each by-weight item really is. Marks the ledger cleared."""
        return ledger.reconcile(receipt, mark=mark_cleared)

    @mcp.tool()
    async def kroger_get_rules() -> dict:
        """The cart safety limits currently in force (quantity, dollar and price-change thresholds, duplicate
        window, never-add list). Read-only: the owner changes them in the server configuration."""
        return rules_mod.load()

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
