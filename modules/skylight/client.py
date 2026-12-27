"""Skylight API client: get() reads, and write() can only send the few changes listed in WRITES."""
import re

import httpx

import config
from .auth import BASE_URL, SkylightAuth, SkylightError

API_VERSION = "2026-05-01"  # Skylight rejects old versions ("This version of Skylight is no longer supported")


# Everything this server may change: add events, chores and list items; mark chores and list items done or not done;
# save a recipe; put a meal on the plan; delete one event, chore, list item, recipe or meal at a time. Whole lists, people, photos and devices are out of reach.
WRITES = [("POST", r"calendar_events"), ("POST", r"chores/create_multiple"), ("PUT", r"chores/\d+/completions"),
          ("POST", r"lists/\d+/list_items"), ("PUT", r"lists/\d+/list_items/\d+"),
          ("DELETE", r"calendar_events/\d+(-\d+)?"), ("DELETE", r"chores/\d+(-\d{4}-\d\d-\d\d)?"),
          ("DELETE", r"lists/\d+/list_items/\d+"),
          ("POST", r"meals/recipes"), ("POST", r"meals/sittings"), ("DELETE", r"meals/recipes/\d+"),
          ("DELETE", r"meals/sittings/\d+/instances/\d{4}-\d\d-\d\d")]


def _reason(r: httpx.Response) -> str:
    """Skylight's own validation message, shortened (such as "category_id must be blank")."""
    try:
        body = r.json()
        found = body.get("errors") or body.get("message")
    except (ValueError, AttributeError):
        return ""
    return str(found)[:200] if found else ""


class SkylightClient:
    def __init__(self, auth: SkylightAuth | None = None):
        self.auth = auth or SkylightAuth()
        self._frame_id: str | None = None

    async def get(self, path: str, params: dict | None = None):
        return self._json(await self._request("GET", path, params=params))

    async def write(self, method: str, path: str, body: dict | None = None, params: dict | None = None) -> str | None:
        """Send one allowed change under the calendar. Never retried, so nothing can be added twice.
        Returns the id of what was created or changed, when Skylight gives one."""
        if not any(method == m and re.fullmatch(p, path) for m, p in WRITES):
            raise SkylightError("That change isn't allowed by this server.")
        r = await self._request(method, f"/api/frames/{await self.frame_id()}/{path}", json=body, params=params)
        try:
            return str(r.json()["data"]["id"])
        except (ValueError, KeyError, TypeError):  # deletes answer with nothing, some adds with a list
            return None

    async def _request(self, method: str, path: str, **kw) -> httpx.Response:
        maybe = "" if method == "GET" else " The change may or may not have gone through: check before trying again."
        token = await self.auth.token()
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as http:
            for attempt in (1, 2):
                try:
                    r = await http.request(method, path, **kw, headers={
                        "Authorization": f"Bearer {token}", "Accept": "application/json",
                        "User-Agent": "SkylightMobile (web)", "Skylight-Api-Version": API_VERSION})
                except httpx.HTTPError as e:
                    raise SkylightError(f"Couldn't reach Skylight ({type(e).__name__}).{maybe}") from None
                if r.status_code != 401 or attempt == 2:
                    break
                token = await self.auth.token(rejected=token)
        if r.status_code >= 400:
            if "no longer supported" in r.text:
                raise SkylightError("Skylight no longer accepts this API version; API_VERSION in "
                                    "modules/skylight/client.py needs updating.")
            hint = {401: "it rejected the session", 403: "not allowed, or this feature needs Skylight Plus",
                    404: "not found", 429: "too many requests; wait a few minutes"}.get(r.status_code, "try again later")
            if r.status_code in (400, 422):
                hint = _reason(r) or "it didn't accept the request"
            raise SkylightError(f"Skylight request failed (HTTP {r.status_code}: {hint})."
                                + (maybe if r.status_code >= 500 else ""))
        return r

    @staticmethod
    def _json(r: httpx.Response):
        try:
            return r.json()
        except ValueError:
            raise SkylightError("Skylight returned something that isn't JSON; its API may have changed.") from None

    async def frames(self) -> list[dict]:
        body = await self.get("/api/frames/calendar")
        return [{"id": str(f["id"]), "name": f["attributes"].get("household_name") or f["attributes"].get("name")}
                for f in body["data"]]

    async def frame_id(self) -> str:
        """The calendar to read: SKYLIGHT_FRAME_ID, or the account's only one."""
        if config.SKYLIGHT_FRAME_ID:
            if not re.fullmatch(r"\d+", config.SKYLIGHT_FRAME_ID):
                raise SkylightError("SKYLIGHT_FRAME_ID must be a number.")
            return config.SKYLIGHT_FRAME_ID
        if not self._frame_id:
            found = await self.frames()
            if not found:
                raise SkylightError("No Skylight calendar on this account. Finish setting it up in the Skylight app.")
            if len(found) > 1:
                names = ", ".join(f"{f['name']} = {f['id']}" for f in found)
                raise SkylightError(f"This account has several Skylights; set SKYLIGHT_FRAME_ID to one of: {names}")
            self._frame_id = found[0]["id"]
        return self._frame_id

    async def frame_get(self, path: str, params: dict | None = None):
        return await self.get(f"/api/frames/{await self.frame_id()}/{path}", params)
