"""Kroger OAuth2: client-credentials (app token) and authorization-code (user token)."""
import base64
import json
import logging
import secrets
import time
from urllib.parse import urlencode

import httpx
from cryptography.fernet import Fernet, InvalidToken

import config

log = logging.getLogger("kroger.auth")

USER_SCOPES = "product.compact cart.basic:write"
APP_SCOPES = "product.compact"
STATE_TTL = 600  # seconds a login may remain in progress


def IPV4_ONLY() -> httpx.AsyncHTTPTransport:
    """Kroger's firewall 403s Fly's IPv6 egress range, so only ever connect over IPv4."""
    return httpx.AsyncHTTPTransport(local_address="0.0.0.0")


class KrogerAuthError(Exception):
    pass


def _basic() -> str:
    raw = f"{config.KROGER_CLIENT_ID}:{config.KROGER_CLIENT_SECRET}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def _fernet() -> Fernet:
    if config.TOKEN_ENCRYPTION_KEY:
        return Fernet(config.TOKEN_ENCRYPTION_KEY.encode())
    key_file = config.DATA_DIR / ".token.key"
    if not key_file.exists():
        key_file.write_bytes(Fernet.generate_key())
    return Fernet(key_file.read_bytes())


class KrogerAuth:
    def __init__(self, http: httpx.AsyncClient | None = None):
        self._http = http or httpx.AsyncClient(timeout=20, transport=IPV4_ONLY())
        self._app_token: tuple[str, float] | None = None
        self._pending: dict[str, float] = {}  # state -> expiry
        self._token_file = config.DATA_DIR / "kroger_user_token.enc"

    @property
    def token_url(self) -> str:
        return f"{config.KROGER_API_BASE}/connect/oauth2/token"

    async def _token_request(self, data: dict) -> dict:
        r = await self._http.post(
            self.token_url,
            data=data,
            headers={"Authorization": _basic(), "Content-Type": "application/x-www-form-urlencoded"},
        )
        if r.status_code != 200:
            # never log the request (contains secrets); status + error body only
            log.error("token request failed: %s %s", r.status_code, r.text[:200])
            raise KrogerAuthError(f"Kroger token request failed ({r.status_code})")
        return r.json()

    # ---- app token (client credentials) ----
    async def app_token(self) -> str:
        if self._app_token and self._app_token[1] > time.time() + 30:
            return self._app_token[0]
        body = await self._token_request({"grant_type": "client_credentials", "scope": APP_SCOPES})
        self._app_token = (body["access_token"], time.time() + int(body.get("expires_in", 1800)))
        return self._app_token[0]

    # ---- user token (authorization code) ----
    def _load_user(self) -> dict | None:
        if not self._token_file.exists():
            return None
        try:
            return json.loads(_fernet().decrypt(self._token_file.read_bytes()))
        except (InvalidToken, ValueError):
            log.error("could not decrypt stored user token; ignoring it")
            return None

    def _save_user(self, body: dict, previous: dict | None = None) -> None:
        tok = {
            "access_token": body["access_token"],
            # refresh responses may omit a new refresh token; keep the old one
            "refresh_token": body.get("refresh_token") or (previous or {}).get("refresh_token"),
            "expires_at": time.time() + int(body.get("expires_in", 1800)),
        }
        self._token_file.write_bytes(_fernet().encrypt(json.dumps(tok).encode()))

    def begin_login(self) -> str:
        now = time.time()
        self._pending = {s: e for s, e in self._pending.items() if e > now}
        state = secrets.token_urlsafe(24)
        self._pending[state] = now + STATE_TTL
        q = urlencode(
            {
                "client_id": config.KROGER_CLIENT_ID,
                "redirect_uri": config.KROGER_REDIRECT_URI,
                "response_type": "code",
                "scope": USER_SCOPES,
                "state": state,
            }
        )
        return f"{config.KROGER_API_BASE}/connect/oauth2/authorize?{q}"

    @property
    def login_in_progress(self) -> bool:
        now = time.time()
        return any(e > now for e in self._pending.values())

    async def complete_login(self, code: str, state: str) -> None:
        expiry = self._pending.pop(state, None)  # single use
        if expiry is None or expiry < time.time():
            raise KrogerAuthError("Unknown or expired login state; start again with kroger_auth_status")
        body = await self._token_request(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": config.KROGER_REDIRECT_URI}
        )
        self._save_user(body)

    async def user_token(self) -> str | None:
        """Valid user access token, refreshing if needed. None if login is required."""
        tok = self._load_user()
        if not tok:
            return None
        if tok["expires_at"] > time.time() + 60:
            return tok["access_token"]
        if not tok.get("refresh_token"):
            return None
        try:
            body = await self._token_request(
                {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}
            )
        except KrogerAuthError:
            return None
        self._save_user(body, tok)
        return body["access_token"]
