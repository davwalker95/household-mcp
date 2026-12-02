"""Endpoint auth for the remote server: a single-owner OAuth 2.1 authorization server.

Claude (claude.ai / mobile) discovers this via the MCP metadata endpoints, registers itself with
Dynamic Client Registration, then sends the owner to /login where they enter OWNER_PASSWORD.
Only Claude's callback URL may be registered as a redirect. Tokens are stored hashed in SQLite.
"""
import hashlib
import hmac
import os
import html
import json
import logging
import secrets
import time

from mcp.server.auth.provider import (
    AuthorizeError,
    AccessToken, AuthorizationCode, AuthorizationParams, RefreshToken, TokenError, construct_redirect_uri,
    RegistrationError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

import config
from storage import db

log = logging.getLogger("oauth")

SCOPE = "household"
CODE_TTL = 300
PENDING_TTL = 600
ACCESS_TTL = 3600
REFRESH_TTL = 90 * 86400
# Failed owner-password attempts within LOCKOUT seconds before logins are refused. Counted per client IP so a
# stranger can only lock out themselves, with a higher global ceiling to slow down distributed guessing.
MAX_FAILS_PER_IP, MAX_FAILS_GLOBAL, LOCKOUT = 5, 30, 900
# Abuse limits for the public OAuth endpoints (registration and authorize need no password, so cap them).
MAX_CLIENTS = 50              # registered clients kept; oldest ones without live tokens are pruned first
MAX_REGISTRATIONS_PER_HOUR = 20
MAX_PENDING = 50              # login links that may be outstanding at once

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (client_id TEXT PRIMARY KEY, info TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_pending (rid TEXT PRIMARY KEY, client_id TEXT, params TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS oauth_codes (code_hash TEXT PRIMARY KEY, data TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY, kind TEXT, client_id TEXT, scopes TEXT, resource TEXT, expires REAL);
"""


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _conn():
    c = db.connect()
    return c


def _init(conn) -> None:
    conn.executescript(SCHEMA)


class OwnerOAuthProvider:
    def __init__(self, owner_password: str, allowed_redirects: set[str]):
        if len(owner_password) < 12:
            raise ValueError("OWNER_PASSWORD must be at least 12 characters")
        self._pw = owner_password.encode()
        self._allowed = allowed_redirects
        self._fails: dict[str, list[float]] = {}
        self._registrations: list[float] = []
        with db.connect() as c:
            _init(c)

    # ---- clients (DCR) ----
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with db.connect() as c:
            _init(c)
            row = c.execute("SELECT info FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row["info"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if str(uri) not in self._allowed:
                log.warning("rejected client registration with redirect %s", uri)
                raise RegistrationError(error="invalid_redirect_uri", error_description="Redirect URI not allowed")
        now = time.time()
        self._registrations = [t for t in self._registrations if t > now - 3600]
        if len(self._registrations) >= MAX_REGISTRATIONS_PER_HOUR:
            log.warning("client registration refused: hourly limit reached")
            raise RegistrationError(error="invalid_client_metadata",
                                    error_description="Too many registrations; try again later")
        full = False
        with db.connect() as c:
            _init(c)
            count = c.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0]
            if count >= MAX_CLIENTS:
                # prune the oldest clients that hold no live tokens (Claude re-registers on each new connection)
                c.execute(
                    "DELETE FROM oauth_clients WHERE client_id IN (SELECT client_id FROM oauth_clients "
                    "WHERE client_id NOT IN (SELECT client_id FROM oauth_tokens WHERE expires > ?) "
                    "ORDER BY rowid LIMIT ?)", (now, count - MAX_CLIENTS + 1))
                full = c.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0] >= MAX_CLIENTS
            if not full:
                c.execute("INSERT OR REPLACE INTO oauth_clients VALUES (?,?)",
                          (client_info.client_id, client_info.model_dump_json()))
        if full:  # raised outside the `with`: the SDK's error types are frozen and can't pass through it
            log.warning("client registration refused: client table full")
            raise RegistrationError(error="invalid_client_metadata", error_description="Too many registered clients")
        self._registrations.append(now)

    # ---- authorization (owner login) ----
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        rid = secrets.token_urlsafe(24)
        with db.connect() as c:
            _init(c)
            c.execute("DELETE FROM oauth_pending WHERE expires < ?", (time.time(),))
            full = c.execute("SELECT COUNT(*) FROM oauth_pending").fetchone()[0] >= MAX_PENDING
            if not full:
                c.execute("INSERT INTO oauth_pending VALUES (?,?,?,?)",
                          (rid, client.client_id, params.model_dump_json(), time.time() + PENDING_TTL))
        if full:
            log.warning("authorize refused: too many outstanding login links")
            raise AuthorizeError(error="temporarily_unavailable",
                                 error_description="Too many pending logins; try again in a few minutes")
        return f"{config.PUBLIC_URL}/login?rid={rid}"

    def _pending(self, rid: str, consume: bool = False):
        with db.connect() as c:
            _init(c)
            row = c.execute("SELECT * FROM oauth_pending WHERE rid=? AND expires>?", (rid, time.time())).fetchone()
            if row and consume:
                c.execute("DELETE FROM oauth_pending WHERE rid=?", (rid,))
        return row

    @staticmethod
    def _client_ip(request: Request) -> str:
        """The caller's real IP. On Fly (FLY_APP_NAME is set), Fly's proxy OVERWRITES Fly-Client-IP with the
        address it accepted the connection from, so a forged value never reaches us (verified on the live
        server). X-Forwarded-For is NOT used: Fly keeps client-supplied entries and appends its own edge address.
        Anywhere else, only the socket peer is trusted."""
        if os.environ.get("FLY_APP_NAME") and request.headers.get("fly-client-ip"):
            return request.headers["fly-client-ip"]
        return request.client.host if request.client else "unknown"

    def _locked(self, ip: str) -> bool:
        cutoff = time.time() - LOCKOUT
        self._fails = {k: kept for k, v in self._fails.items() if (kept := [t for t in v if t > cutoff])}
        total = sum(len(v) for v in self._fails.values())
        return len(self._fails.get(ip, [])) >= MAX_FAILS_PER_IP or total >= MAX_FAILS_GLOBAL

    async def login_get(self, request: Request) -> HTMLResponse:
        rid = request.query_params.get("rid", "")
        if not self._pending(rid):
            return HTMLResponse("Login link expired. Start again from Claude.", status_code=400)
        return HTMLResponse(_FORM.format(rid=html.escape(rid), msg=""))

    async def login_post(self, request: Request):
        form = await request.form()
        rid, pw = str(form.get("rid", "")), str(form.get("password", ""))
        if not self._pending(rid):
            return HTMLResponse("Login link expired. Start again from Claude.", status_code=400)
        ip = self._client_ip(request)
        if self._locked(ip):
            return HTMLResponse("Too many attempts. Try again in 15 minutes.", status_code=429)
        if not hmac.compare_digest(pw.encode(), self._pw):
            self._fails.setdefault(ip, []).append(time.time())
            log.warning("failed owner login from %s", ip)
            return HTMLResponse(_FORM.format(rid=html.escape(rid), msg="Wrong password."), status_code=401)
        row = self._pending(rid, consume=True)
        params = AuthorizationParams.model_validate_json(row["params"])
        code = secrets.token_urlsafe(32)
        data = AuthorizationCode(
            code=code, scopes=params.scopes or [SCOPE], expires_at=time.time() + CODE_TTL,
            client_id=row["client_id"], code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject="owner",
        )
        with db.connect() as c:
            c.execute("INSERT INTO oauth_codes VALUES (?,?,?)", (_h(code), data.model_dump_json(), data.expires_at))
        log.info("owner login ok; issued authorization code")
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)

    # ---- token endpoint ----
    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        with db.connect() as c:
            row = c.execute("SELECT data FROM oauth_codes WHERE code_hash=?", (_h(authorization_code),)).fetchone()
        if not row:
            return None
        code = AuthorizationCode.model_validate_json(row["data"])
        return code if code.client_id == client.client_id and code.expires_at > time.time() else None

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        with db.connect() as c:
            _init(c)
            c.execute("DELETE FROM oauth_tokens WHERE expires < ?", (now,))
            for tok, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
                c.execute("INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?)",
                          (_h(tok), kind, client_id, json.dumps(scopes), resource, now + ttl))
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=refresh)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        with db.connect() as c:  # single use
            gone = c.execute("DELETE FROM oauth_codes WHERE code_hash=?", (_h(authorization_code.code),)).rowcount
        if not gone:
            raise TokenError(error="invalid_grant", error_description="Code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        with db.connect() as c:
            row = c.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind='refresh'",
                            (_h(refresh_token),)).fetchone()
        if not row or row["client_id"] != client.client_id or row["expires"] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=json.loads(row["scopes"]),
                            expires_at=int(row["expires"]), resource=row["resource"])

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        with db.connect() as c:  # rotate: old refresh token dies
            gone = c.execute("DELETE FROM oauth_tokens WHERE token_hash=?", (_h(refresh_token.token),)).rowcount
        if not gone:
            raise TokenError(error="invalid_grant", error_description="Refresh token already used")
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    # ---- resource server ----
    async def load_access_token(self, token: str) -> AccessToken | None:
        with db.connect() as c:
            row = c.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind='access'", (_h(token),)).fetchone()
        if not row or row["expires"] < time.time():
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=json.loads(row["scopes"]),
                           expires_at=int(row["expires"]), resource=row["resource"], subject="owner")

    async def revoke_token(self, token) -> None:
        with db.connect() as c:
            c.execute("DELETE FROM oauth_tokens WHERE token_hash=?", (_h(token.token),))


_FORM = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>household-mcp login</title>
<body style="font-family:system-ui;max-width:22rem;margin:4rem auto;padding:0 1rem">
<h2>Connect Claude to household-mcp</h2><p style="color:#b00">{msg}</p>
<form method=post><input type=hidden name=rid value="{rid}">
<input type=password name=password placeholder="Owner password" autofocus required
 style="width:100%;padding:.6rem;margin:.5rem 0"><button style="padding:.6rem 1rem">Approve</button></form></body>"""
