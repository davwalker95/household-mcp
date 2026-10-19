"""Garmin Connect session: token-based login, polite throttling, TTL cache, readable errors.

garminconnect is synchronous, so every call goes through GarminSession.call() from a worker thread.
"""
import logging
import threading
import time
from typing import Any, Callable

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

import config

log = logging.getLogger("garmin")

MIN_INTERVAL = 1.0           # seconds between Garmin requests
CACHE_TTL = 15 * 60          # recent data
CACHE_TTL_PAST = 6 * 3600    # requests that only touch days before today
RATE_LIMIT_COOLDOWN = 15 * 60
LOGIN_COOLDOWN = 30 * 60     # don't hammer SSO with a bad password / blocked login

RELOGIN_HINT = (
    "Run `uv run python scripts/garmin_login.py` on your computer (it handles MFA), then copy "
    "data/garmin/garmin_tokens.json to the server (see README, 'Garmin tokens')."
)


class GarminError(Exception):
    """Message is safe to show the user as-is."""


class _NeedsMFA(Exception):
    pass


def _no_prompt() -> str:
    raise _NeedsMFA()


class GarminSession:
    def __init__(self, factory: Callable[..., Garmin] = Garmin):
        self._factory = factory
        self._api: Garmin | None = None
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._blocked_until = 0.0
        self._blocked_reason = ""
        self._cache: dict[tuple, tuple[float, Any]] = {}

    # ---------- auth ----------
    def _login(self) -> Garmin:
        token_dir = config.GARMIN_TOKEN_DIR
        token_dir.mkdir(parents=True, exist_ok=True)
        api = self._factory(config.GARMIN_EMAIL or None, config.GARMIN_PASSWORD or None, prompt_mfa=_no_prompt)
        try:
            api.login(str(token_dir))
        except _NeedsMFA:
            self._block(LOGIN_COOLDOWN, "Garmin wants an MFA code, which the server can't prompt for. " + RELOGIN_HINT)
        except GarminConnectTooManyRequestsError:
            self._block(RATE_LIMIT_COOLDOWN, "Garmin rate-limited the login. Waiting 15 minutes before retrying.")
        except GarminConnectAuthenticationError as e:
            msg = str(e).split("\n")[0]
            if "required" in msg.lower() or "garth-format" in msg.lower():
                raise GarminError("No saved Garmin tokens and no GARMIN_EMAIL/GARMIN_PASSWORD set. " + RELOGIN_HINT)
            self._block(LOGIN_COOLDOWN, f"Garmin login failed ({msg}). Check GARMIN_EMAIL/GARMIN_PASSWORD, or " + RELOGIN_HINT)
        except GarminConnectConnectionError as e:
            raise GarminError(f"Couldn't reach Garmin to log in: {e}")
        log.info("garmin session ready")
        return api

    def _block(self, seconds: float, reason: str):
        self._blocked_until = time.time() + seconds
        self._blocked_reason = reason
        raise GarminError(reason)

    def auth_status(self) -> dict:
        token_file = config.GARMIN_TOKEN_DIR / "garmin_tokens.json"
        return {
            "logged_in": self._api is not None,
            "token_file_present": token_file.exists(),
            "password_fallback_configured": bool(config.GARMIN_EMAIL and config.GARMIN_PASSWORD),
            "blocked": self._blocked_reason if time.time() < self._blocked_until else None,
        }

    # ---------- calls ----------
    def call(self, method: str, *args, past_only: bool = False) -> Any:
        """Call Garmin(...).<method>(*args) with caching, throttling and error translation."""
        key = (method, args)
        hit = self._cache.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
            if time.time() < self._blocked_until:
                mins = int((self._blocked_until - time.time()) / 60) + 1
                raise GarminError(f"{self._blocked_reason} (retry in ~{mins} min)")
            if self._api is None:
                self._api = self._login()
            wait = MIN_INTERVAL - (time.time() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            try:
                result = getattr(self._api, method)(*args)
            except GarminConnectTooManyRequestsError:
                self._block(RATE_LIMIT_COOLDOWN, "Garmin rate-limited requests (HTTP 429). Pausing Garmin calls for 15 minutes.")
            except GarminConnectAuthenticationError as e:
                self._api = None  # refresh token gone/revoked: next call logs in again
                raise GarminError(f"Garmin session expired and couldn't refresh ({e}). Try again; if it persists, " + RELOGIN_HINT)
            except GarminConnectConnectionError as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (400, 404, 410):
                    raise GarminError(
                        f"Garmin endpoint for {method} returned HTTP {status}. Garmin may have changed this API; "
                        "try `uv add garminconnect --upgrade` and redeploy."
                    )
                if status in (401, 403):
                    self._api = None
                    raise GarminError(f"Garmin rejected the session (HTTP {status}). Try again; if it persists, " + RELOGIN_HINT)
                raise GarminError(f"Garmin request failed ({method}): {e}")
            finally:
                self._last_call = time.time()
        self._cache[key] = (time.time() + (CACHE_TTL_PAST if past_only else CACHE_TTL), result)
        if len(self._cache) > 500:
            now = time.time()
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        return result
