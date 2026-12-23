"""Spotify Web API client: only endpoints in the Personal-tier OpenAPI spec.

GET /search, GET /me, GET /me/playlists, POST /me/playlists, GET /playlists/{id},
GET|PUT|POST /playlists/{id}/items (not the deprecated /tracks), PUT /playlists/{id}.
"""
import asyncio
import logging
import re
import unicodedata

import httpx

import config
from .auth import SpotifyAuth

log = logging.getLogger("spotify.client")

API = "https://api.spotify.com/v1"
SEARCH_LIMIT = 10      # Personal-tier maximum
ITEMS_PER_WRITE = 100  # max URIs per add/replace request
MAX_RATE_RETRIES = 4
MAX_RETRY_WAIT = 60


class SpotifyError(Exception):
    pass


class NeedsLogin(SpotifyError):
    pass


class QuotaExceeded(SpotifyError):
    """429 with reason QUOTA_EXCEEDED: stop calling, don't retry automatically."""


FORBIDDEN_HELP = ("Spotify returned 403. Likely causes: the app owner's account isn't Premium, the signed-in "
                  "account isn't the owner or on the app's User Management list, or a scope is missing "
                  "(sign in again with spotify_auth_status).")


def norm(s: str) -> str:
    """Loose comparison form: no accents, case, punctuation, 'the', or '(Remastered 2011)'-style suffixes."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\s+-\s+.*$", "", s)            # "Song - 2011 Remaster"
    s = re.sub(r"[\(\[].*?[\)\]]", "", s)       # "(Remastered)", "[Live]"
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", "", s)
    s = re.sub(r"\bthe\b", "", s)
    return re.sub(r"\s+", " ", s).strip()


class SpotifyClient:
    def __init__(self, auth: SpotifyAuth, http: httpx.AsyncClient | None = None):
        self.auth = auth
        self._http = http or httpx.AsyncClient(timeout=30)

    async def _req(self, method: str, path: str, **kw) -> httpx.Response:
        token = await self.auth.access_token()
        if not token:
            raise NeedsLogin("Spotify login required: call spotify_auth_status for a sign-in link.")
        refreshed, rate_tries, server_tries = False, 0, 0
        while True:
            r = await self._http.request(method, API + path, headers={"Authorization": f"Bearer {token}"}, **kw)
            if r.status_code == 401 and not refreshed:  # refresh once, retry once
                refreshed = True
                token = await self.auth.access_token(force_refresh=True)
                if not token:
                    raise NeedsLogin("Spotify sign-in expired: call spotify_auth_status to sign in again.")
                continue
            if r.status_code == 429:
                reason = ""
                try:
                    reason = (r.json().get("error") or {}).get("reason", "")
                except ValueError:
                    pass
                if reason == "QUOTA_EXCEEDED":
                    raise QuotaExceeded("Spotify's request quota for this app is used up. Nothing more will be "
                                        f"tried; it resets later (Retry-After: {r.headers.get('Retry-After', '?')}s).")
                rate_tries += 1
                if rate_tries > MAX_RATE_RETRIES:
                    raise SpotifyError("Spotify kept rate-limiting requests; try again later.")
                wait = min(int(r.headers.get("Retry-After") or 1), MAX_RETRY_WAIT)
                await asyncio.sleep(wait)
                continue
            if r.status_code >= 500 and server_tries < 2:
                server_tries += 1
                await asyncio.sleep(2 * server_tries)
                continue
            if r.status_code == 403:
                raise SpotifyError(FORBIDDEN_HELP)
            if r.status_code == 404:
                raise SpotifyError(f"Spotify: not found ({path.split('?')[0]}).")
            if r.status_code >= 400:
                try:
                    msg = (r.json().get("error") or {}).get("message", "")
                except ValueError:
                    msg = ""
                raise SpotifyError(f"Spotify error {r.status_code}: {msg or r.reason_phrase}")
            return r

    # ---- reads ----
    async def me(self) -> dict:
        return (await self._req("GET", "/me")).json()

    async def get_playlist(self, playlist_id: str) -> dict:
        return (await self._req("GET", f"/playlists/{playlist_id}",
                                params={"fields": "id,name,owner(id),public,snapshot_id,uri,external_urls"})).json()

    async def playlist_uris(self, playlist_id: str) -> list[str]:
        uris, offset = [], 0
        while True:
            body = (await self._req("GET", f"/playlists/{playlist_id}/items", params={
                "limit": 100, "offset": offset, "fields": "items(item(uri)),next,total"})).json()
            uris += [(it.get("item") or {}).get("uri") for it in body.get("items", [])]
            if not body.get("next"):
                return [u for u in uris if u]
            offset += 100

    async def find_my_playlist(self, name: str, owner_id: str) -> dict | None:
        offset = 0
        while offset < 1000:
            body = (await self._req("GET", "/me/playlists", params={"limit": 50, "offset": offset})).json()
            for p in body.get("items", []):
                if p and p.get("name") == name and (p.get("owner") or {}).get("id") == owner_id:
                    return p
            if not body.get("next"):
                return None
            offset += 50
        return None

    async def search_track(self, title: str, artist: str, year: int) -> dict | None:
        """Best playable match for a pool song, or None. Prefers exact title + artist, then the release
        closest to the song's year (originals over later compilations)."""
        want_t, want_a = norm(title), norm(artist)
        queries = [f'track:"{title}" artist:"{artist}"', f"{title} {artist}"]
        for q in queries:
            body = (await self._req("GET", "/search", params={
                "q": q[:250], "type": "track", "market": config.SPOTIFY_MARKET, "limit": SEARCH_LIMIT})).json()
            best, best_score = None, None
            for t in (body.get("tracks") or {}).get("items", []) or []:
                if not t or t.get("is_playable") is False or t.get("is_local"):
                    continue
                names = [norm(a.get("name", "")) for a in t.get("artists", [])]
                if norm(t.get("name", "")) != want_t:
                    continue
                if not any(n == want_a or want_a in n or n in want_a for n in names if n):
                    continue
                rel = ((t.get("album") or {}).get("release_date") or "0")[:4]
                gap = abs(int(rel) - year) if rel.isdigit() and int(rel) > 0 else 50
                score = (gap, 0 if "live" not in t.get("name", "").lower() else 1)
                if best_score is None or score < best_score:
                    best, best_score = t, score
            if best:
                return best
        return None

    # ---- writes ----
    async def create_private_playlist(self, name: str, description: str) -> dict:
        return (await self._req("POST", "/me/playlists",
                                json={"name": name, "description": description, "public": False})).json()

    async def replace_items(self, playlist_id: str, uris: list[str]) -> None:
        """Overwrite the playlist with uris: PUT the first 100 (replaces), POST the rest in 100s."""
        first, rest = uris[:ITEMS_PER_WRITE], uris[ITEMS_PER_WRITE:]
        await self._req("PUT", f"/playlists/{playlist_id}/items", json={"uris": first})
        for i in range(0, len(rest), ITEMS_PER_WRITE):
            await self._req("POST", f"/playlists/{playlist_id}/items", json={"uris": rest[i:i + ITEMS_PER_WRITE]})

    async def set_details(self, playlist_id: str, name: str, description: str) -> None:
        await self._req("PUT", f"/playlists/{playlist_id}",
                        json={"name": name, "description": description, "public": False})
