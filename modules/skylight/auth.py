"""Skylight sign-in and encrypted token storage (unofficial API).

Skylight has no public API, so this replays its web app's own OAuth login (authorization code + PKCE) with the
owner's email and password, then keeps the session alive with the refresh token. Skylight may also email a 6-digit
code, which only the owner can type in, so signing in is done from a terminal with scripts/skylight_check.py.

Skylight replaces the refresh token on every refresh and the old one dies, so two copies of one sign-in break each
other: the PC and the server must each sign in separately. Never copy the token file between them.

Adapted from MIT-licensed projects; see THIRD_PARTY_NOTICES.md in this folder.
"""
import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Callable

import httpx
from cryptography.fernet import InvalidToken

import config
from modules.kroger.auth import _fernet  # same at-rest key as the Kroger token

log = logging.getLogger("skylight.auth")

BASE_URL = "https://app.ourskylight.com"
WEB_URL = "https://ourskylight.com"
CLIENT_ID = "skylight-mobile"
SCOPE = "everything"  # the only scope the web app uses; client.py limits what can be changed
REDIRECT_URI = f"{WEB_URL}/welcome"
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:149.0) Gecko/20100101 Firefox/149.0"
LOGIN_COOLDOWN = 15 * 60  # don't hammer the login (and risk a lockout) with a bad password

MFA_START, MFA_FORM, MFA_SUBMIT = "/auth/mfa_challenge/start", "/auth/mfa_challenge/new", "/auth/mfa_challenge"
MFA_TRIES = 3
CHECK_LOGIN = "Skylight didn't accept the sign-in. Check SKYLIGHT_EMAIL and SKYLIGHT_PASSWORD."

_CSRF_INPUT = re.compile(r"<input\b[^>]*\bname=[\"']authenticity_token[\"'][^>]*>", re.I)
_VALUE = re.compile(r"\bvalue=[\"']([^\"']+)[\"']", re.I)


class SkylightError(Exception):
    """Message is safe to show the user as-is: never contains credentials or tokens."""


class _SessionGone(Exception):
    """The refresh token was rejected; a password sign-in is needed."""


def _device(fingerprint: str) -> dict:
    return {
        "skylight_api_client_device_fingerprint": fingerprint,
        "skylight_api_client_device_platform": "web",
        "skylight_api_client_device_name": "unknown",
        "skylight_api_client_device_os_version": "unknown",
        "skylight_api_client_device_app_version": "unknown",
        "skylight_api_client_device_hardware": "Macintosh",
    }


def _same_site(location: str | None, step: str) -> str:
    """Resolve a login redirect, refusing to leave Skylight's API host over HTTPS."""
    url = httpx.URL(BASE_URL).join(location or "")
    if not location or url.scheme != "https" or url.host != httpx.URL(BASE_URL).host:
        raise SkylightError(f"Skylight login ({step}) redirected somewhere unexpected; stopped. "
                            "Skylight may have changed its login page.")
    return str(url)


def _csrf(r: httpx.Response, page: str) -> str:
    field = _CSRF_INPUT.search(r.text) if r.status_code == 200 else None
    value = _VALUE.search(field.group(0)) if field else None
    if not value:
        raise SkylightError(f"Couldn't read Skylight's {page} (HTTP {r.status_code}); Skylight may have changed it.")
    return value.group(1)


class SkylightAuth:
    def __init__(self):
        # Asks the owner for the emailed code. Only the terminal script sets it; the server can't ask.
        self.ask_code: Callable[[str], str] | None = None
        self._lock = asyncio.Lock()
        self._blocked_until = 0.0
        self._blocked_reason = ""

    @property
    def _token_file(self):
        return config.DATA_DIR / "skylight_user_token.enc"

    @property
    def password_configured(self) -> bool:
        return bool(config.SKYLIGHT_EMAIL and config.SKYLIGHT_PASSWORD)

    @property
    def blocked_reason(self) -> str | None:
        return self._blocked_reason if time.time() < self._blocked_until else None

    # ---- storage ----
    def load(self) -> dict | None:
        if not self._token_file.exists():
            return None
        try:
            return json.loads(_fernet().decrypt(self._token_file.read_bytes()))
        except (InvalidToken, ValueError):
            log.error("could not decrypt stored Skylight token; ignoring it")
            return None

    def _save(self, body: dict, fingerprint: str, previous: dict | None = None) -> dict:
        if not body.get("access_token"):
            raise SkylightError("Skylight's sign-in response had no access token; its login may have changed.")
        tok = {
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token") or (previous or {}).get("refresh_token"),
            "expires_at": time.time() + int(body.get("expires_in") or 3600),
            "fingerprint": fingerprint,
        }
        # Write then swap, so a crash can't leave a half-written file and lose the only valid refresh token.
        tmp = self._token_file.with_suffix(".tmp.enc")
        tmp.write_bytes(_fernet().encrypt(json.dumps(tok).encode()))
        tmp.replace(self._token_file)
        return tok

    # ---- tokens ----
    async def token(self, rejected: str | None = None) -> str:
        """A valid access token. Pass the token the API just rejected (401) to force a new one."""
        async with self._lock:
            tok = self.load()
            if tok and tok["access_token"] != rejected and tok["expires_at"] > time.time() + 60:
                return tok["access_token"]
            if tok and tok.get("refresh_token"):
                try:
                    return (await self._refresh(tok))["access_token"]
                except _SessionGone:
                    log.info("skylight refresh token rejected; signing in again")
            return (await self._login())["access_token"]

    async def _refresh(self, tok: dict) -> dict:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as http:
            r = await self._send(http, "POST", "/oauth/token", "token refresh", data={
                "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                "client_id": CLIENT_ID, **_device(tok["fingerprint"])})
        if r.status_code in (400, 401):
            raise _SessionGone()
        if r.status_code != 200:
            raise SkylightError(f"Skylight token refresh failed (HTTP {r.status_code}); try again later.")
        return self._save(self._json(r, "token refresh"), tok["fingerprint"], tok)

    def _block(self, reason: str):
        self._blocked_until = time.time() + LOGIN_COOLDOWN
        self._blocked_reason = reason
        raise SkylightError(reason)

    @staticmethod
    async def _send(http: httpx.AsyncClient, method: str, url: str, step: str, **kw) -> httpx.Response:
        try:
            return await http.request(method, url, **kw)
        except httpx.HTTPError as e:
            raise SkylightError(f"Couldn't reach Skylight ({step}: {type(e).__name__}).") from None

    @staticmethod
    def _json(r: httpx.Response, step: str) -> dict:
        try:
            body = r.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise SkylightError(f"Skylight {step} returned something unexpected; its login may have changed.")
        return body

    async def _login(self) -> dict:
        if self.blocked_reason:
            mins = int((self._blocked_until - time.time()) / 60) + 1
            raise SkylightError(f"{self._blocked_reason} (sign-in paused for ~{mins} min)")
        if not self.password_configured:
            raise SkylightError("Not signed in to Skylight. Run scripts/skylight_check.py in a terminal to sign in once, "
                                "or set SKYLIGHT_EMAIL and SKYLIGHT_PASSWORD.")
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        fingerprint = str(uuid.uuid4())
        page = {"Accept": "text/html,application/xhtml+xml", "User-Agent": BROWSER_UA, "Referer": f"{WEB_URL}/"}

        # A throwaway client, so the login cookies are dropped afterwards. Redirects are followed by hand and checked.
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=30, follow_redirects=False) as http:
            r = await self._send(http, "GET", "/oauth/authorize", "authorize", headers=page, params={
                "client_id": CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT_URI, "scope": SCOPE,
                "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "login"})
            if r.status_code != 302:
                raise SkylightError(f"Skylight login (authorize) failed (HTTP {r.status_code}).")

            r = await self._send(http, "GET", _same_site(r.headers.get("location"), "authorize"), "login form",
                                 headers=page)
            csrf = _csrf(r, "login page")
            r = await self._send(http, "POST", "/auth/session", "password", data={
                "authenticity_token": csrf, "email": config.SKYLIGHT_EMAIL,
                "password": config.SKYLIGHT_PASSWORD,
            }, headers={"Origin": BASE_URL, "Referer": f"{BASE_URL}/auth/session/new", "User-Agent": BROWSER_UA})
            if r.status_code == 429:
                self._block("Skylight is rate-limiting sign-ins.")
            if r.status_code >= 500:
                raise SkylightError(f"Skylight's login is having problems (HTTP {r.status_code}); try again later.")
            if r.status_code not in (301, 302, 303):
                self._block(CHECK_LOGIN)
            if httpx.URL(_same_site(r.headers.get("location"), "password")).path == MFA_START:
                r = await self._verify(http, page)

            # Follow Skylight's own redirects until it hands over the code for this sign-in.
            for _ in range(5):
                done = httpx.URL(r.headers.get("location", ""))
                code = done.params.get("code")
                if str(done.copy_with(query=None)) == REDIRECT_URI and code:
                    break
                r = await self._send(http, "GET", _same_site(str(done), "resume"), "resume", headers=page)
                if r.status_code not in (301, 302, 303):
                    self._block(CHECK_LOGIN)
            else:
                raise SkylightError("Skylight's sign-in kept redirecting; its login may have changed.")
            if not secrets.compare_digest(done.params.get("state", "").encode(), state.encode()):
                raise SkylightError("Skylight login state didn't match; stopped. Try again.")

            r = await self._send(http, "POST", "/oauth/token", "token exchange", data={
                "grant_type": "authorization_code", "client_id": CLIENT_ID, "scope": SCOPE,
                "redirect_uri": REDIRECT_URI, "code": code, "code_verifier": verifier, **_device(fingerprint),
            }, headers={"Accept": "application/json", "Origin": WEB_URL, "Referer": f"{WEB_URL}/",
                        "User-Agent": BROWSER_UA})
        if r.status_code != 200:
            raise SkylightError(f"Skylight login (token exchange) failed (HTTP {r.status_code}).")
        log.info("signed in to Skylight")
        return self._save(self._json(r, "token exchange"), fingerprint)

    async def _verify(self, http: httpx.AsyncClient, page: dict) -> httpx.Response:
        """Ask the owner for the code Skylight emails. Returns the redirect that continues the sign-in."""
        if not self.ask_code:  # stop before opening the page that sends the email
            self._block("Skylight wants the verification code it emails you. Run scripts/skylight_check.py in a "
                        "terminal and type it in.")
        await self._send(http, "GET", MFA_START, "send code", headers=page)
        message = "Skylight emailed you a 6-digit code. Code: "
        for _ in range(MFA_TRIES):
            csrf = _csrf(await self._send(http, "GET", MFA_FORM, "code page", headers=page), "code page")
            code = re.sub(r"\D", "", self.ask_code(message))
            r = await self._send(http, "POST", MFA_SUBMIT, "verify code",
                                 data={"authenticity_token": csrf, "code": code},
                                 headers={**page, "Origin": BASE_URL, "Referer": f"{BASE_URL}{MFA_FORM}"})
            if r.status_code == 429:
                self._block("Skylight is rate-limiting sign-ins.")
            if r.status_code >= 500:
                raise SkylightError(f"Skylight's login is having problems (HTTP {r.status_code}); try again later.")
            if r.status_code in (301, 302, 303):
                path = httpx.URL(_same_site(r.headers.get("location"), "verify code")).path
                if not path.startswith(MFA_SUBMIT):
                    return r
            message = "Skylight didn't accept that code. Try again: "
        self._block("Skylight didn't accept the verification code.")
