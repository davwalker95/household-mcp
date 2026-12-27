"""Spotify OAuth (Authorization Code with a server-side secret) and encrypted token storage.

Personal-tier rules (developer.spotify.com/personal): access tokens last 1 hour; a refresh MAY return a new
refresh token, and when it does the old one stops working, so always store what comes back. Refresh tokens
expire 180 days after the user signs in (refreshing does not extend that), so the owner re-authorises twice
a year. invalid_grant means sign in again; invalid_client means the Client ID/secret is wrong.
"""
import base64
import json
import logging
import secrets
import time
from urllib.parse import urlencode

import httpx
from cryptography.fernet import InvalidToken

import config
from modules.kroger.auth import _fernet  # same at-rest key as the Kroger token

log = logging.getLogger("spotify.auth")

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
# Least privilege: read and rewrite the user's own private playlists. Nothing else.
SCOPES = "playlist-read-private playlist-modify-private"
STATE_TTL = 600
REFRESH_TOKEN_DAYS = 180


class SpotifyAuthError(Exception):
    pass


def _basic() -> str:
    raw = f"{config.SPOTIFY_CLIENT_ID}:{config.SPOTIFY_CLIENT_SECRET}".encode()
    return "Basic " + base64.b64encode(raw).decode()


class SpotifyAuth:
    def __init__(self, http: httpx.AsyncClient | None = None):
        self._http = http or httpx.AsyncClient(timeout=20)
        self._pending: dict[str, float] = {}

    @property
    def _token_file(self):
        return config.DATA_DIR / "spotify_user_token.enc"

    @property
    def configured(self) -> bool:
        return bool(config.SPOTIFY_CLIENT_ID and config.SPOTIFY_CLIENT_SECRET)

    async def _token_request(self, data: dict) -> dict:
        r = await self._http.post(TOKEN_URL, data=data, headers={
            "Authorization": _basic(), "Content-Type": "application/x-www-form-urlencoded"})
        if r.status_code == 200:
            return r.json()
        try:
            err = r.json().get("error", "")
        except ValueError:
            err = ""
        log.error("spotify token request failed: %s %s", r.status_code, err)  # never log the request
        if err == "invalid_client":
            raise SpotifyAuthError("Spotify rejected the Client ID or secret (invalid_client). Check "
                                   "SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET; signing in again won't help.")
        if err == "invalid_grant":
            raise SpotifyAuthError("invalid_grant")
        raise SpotifyAuthError(f"Spotify token request failed ({r.status_code}); try again later.")

    # ---- storage ----
    def load(self) -> dict | None:
        if not self._token_file.exists():
            return None
        try:
            return json.loads(_fernet().decrypt(self._token_file.read_bytes()))
        except (InvalidToken, ValueError):
            log.error("could not decrypt stored Spotify token; ignoring it")
            return None

    def _save(self, body: dict, previous: dict | None = None) -> None:
        prev = previous or {}
        tok = {
            "access_token": body["access_token"],
            # Rotation: keep a new refresh token if one came back, else the one we have.
            "refresh_token": body.get("refresh_token") or prev.get("refresh_token"),
            "expires_at": time.time() + int(body.get("expires_in", 3600)),
            # The 180-day clock starts at sign-in and is not reset by refreshes.
            "authorized_at": prev.get("authorized_at") or time.time(),
        }
        self._token_file.write_bytes(_fernet().encrypt(json.dumps(tok).encode()))

    def forget(self) -> None:
        self._token_file.unlink(missing_ok=True)

    # ---- login ----
    def begin_login(self) -> str:
        now = time.time()
        self._pending = {s: e for s, e in self._pending.items() if e > now}
        state = secrets.token_urlsafe(24)
        self._pending[state] = now + STATE_TTL
        return AUTHORIZE_URL + "?" + urlencode({
            "client_id": config.SPOTIFY_CLIENT_ID, "response_type": "code",
            "redirect_uri": config.SPOTIFY_REDIRECT_URI, "scope": SCOPES, "state": state})

    @property
    def login_in_progress(self) -> bool:
        return any(e > time.time() for e in self._pending.values())

    async def complete_login(self, code: str, state: str) -> None:
        expiry = self._pending.pop(state, None)  # single use
        if expiry is None or expiry < time.time():
            raise SpotifyAuthError("Unknown or expired login; start again with spotify_auth_status.")
        body = await self._token_request({"grant_type": "authorization_code", "code": code,
                                          "redirect_uri": config.SPOTIFY_REDIRECT_URI})
        self._save(body)  # fresh authorized_at

    def reauth_due_in_days(self) -> int | None:
        tok = self.load()
        if not tok:
            return None
        return int(tok["authorized_at"] + REFRESH_TOKEN_DAYS * 86400 - time.time()) // 86400

    async def access_token(self, force_refresh: bool = False) -> str | None:
        """A valid access token, refreshed when needed. None means the owner must sign in (again)."""
        tok = self.load()
        if not tok:
            return None
        if not force_refresh and tok["expires_at"] > time.time() + 60:
            return tok["access_token"]
        if not tok.get("refresh_token"):
            return None
        try:
            body = await self._token_request({"grant_type": "refresh_token",
                                              "refresh_token": tok["refresh_token"]})
        except SpotifyAuthError as e:
            if str(e) == "invalid_grant":  # expired (180 days), revoked or already rotated
                self.forget()
                return None
            raise  # invalid_client / 429 / 5xx: keep the tokens, report the problem
        self._save(body, tok)
        return body["access_token"]
