"""Spotify "everything,everywhere" mix: register(mcp) adds the spotify_* tools and two routes.

- /spotify/callback: the Spotify sign-in redirect (remote mode; stdio mode catches it on 127.0.0.1).
- /jobs/spotify-refresh: the scheduled trigger. POST starts a refresh if one is due, GET reports progress.
  Both need "Authorization: Bearer $SPOTIFY_JOB_SECRET"; with no secret configured the route is off (404).
"""
import asyncio
import hmac
import logging
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

import config
from storage import db
from . import picker, refresh
from .auth import SpotifyAuth, SpotifyAuthError
from .client import SpotifyClient

log = logging.getLogger("spotify")

TZ = ZoneInfo("America/Denver")
MIN_SECRET_LEN = 32
_local_listener: HTTPServer | None = None


def today():
    return datetime.now(TZ).date()


class Job:
    """At most one refresh at a time; the trigger polls its state."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.task: asyncio.Task | None = None
        self.started: str | None = None
        self.result: dict | None = None

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def state(self) -> dict:
        """Only what the trigger needs. The repo is public, so its Actions logs are too: no playlist id,
        song names or Spotify error text ever leave through this route (see the full result in chat)."""
        r = self.result or {}
        return {"running": self.running, "started": self.started,
                "refreshed": r.get("refreshed") if self.result else None,
                "songs": r.get("songs"), "reason": r.get("reason"),
                "failed": bool(r.get("error")) if self.result else None}


def register(mcp) -> None:
    auth = SpotifyAuth()
    client = SpotifyClient(auth)
    job = Job()

    async def run(force: bool, dry_run: bool = False) -> dict:
        async with job.lock:
            return await refresh.run_refresh(client, today(), force=force, dry_run=dry_run)

    def start_background(force: bool) -> None:
        async def go():
            try:
                job.result = await run(force)
            except Exception as e:  # never let the task die silently
                log.exception("spotify refresh crashed")
                job.result = {"refreshed": False, "error": f"{type(e).__name__}: {e}"}
        job.started = datetime.now(TZ).isoformat(timespec="seconds")
        job.result = None
        job.task = asyncio.create_task(go())

    # ---------- sign-in ----------
    async def _finish(code: str, state: str) -> tuple[bool, str]:
        try:
            await auth.complete_login(code, state)
            return True, "Signed in to Spotify. You can close this tab."
        except SpotifyAuthError as e:
            return False, "Spotify sign-in failed. Start again with spotify_auth_status." if str(e) == "invalid_grant" else str(e)

    @mcp.custom_route("/spotify/callback", methods=["GET"])
    async def spotify_callback(request: Request) -> HTMLResponse:
        q = request.query_params
        if q.get("error"):
            return HTMLResponse("Spotify sign-in was cancelled.", status_code=400)
        if not auth.login_in_progress or not q.get("code") or not q.get("state"):
            return HTMLResponse("No Spotify sign-in in progress.", status_code=400)
        ok, msg = await _finish(q["code"], q["state"])
        return HTMLResponse(msg, status_code=200 if ok else 400)

    def start_local_listener(loop: asyncio.AbstractEventLoop) -> None:
        """stdio mode: catch the loopback redirect while a sign-in is in progress."""
        global _local_listener
        u = urlparse(config.SPOTIFY_REDIRECT_URI)
        if _local_listener is not None or u.hostname != "127.0.0.1":
            return

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                q = parse_qs(urlparse(self.path).query)
                if urlparse(self.path).path != u.path or not auth.login_in_progress or "code" not in q:
                    self.send_response(400); self.end_headers(); self.wfile.write(b"No Spotify sign-in in progress."); return
                fut = asyncio.run_coroutine_threadsafe(_finish(q["code"][0], q.get("state", [""])[0]), loop)
                ok, msg = fut.result(30)
                self.send_response(200 if ok else 400); self.end_headers(); self.wfile.write(msg.encode())

            def log_message(self, *a):  # keep codes out of logs
                pass

        _local_listener = HTTPServer(("127.0.0.1", u.port or 8765), H)
        threading.Thread(target=_local_listener.serve_forever, daemon=True).start()

    # ---------- scheduled trigger ----------
    def authorized(request: Request) -> bool:
        secret = config.SPOTIFY_JOB_SECRET
        got = request.headers.get("authorization", "")
        return len(secret) >= MIN_SECRET_LEN and hmac.compare_digest(got.encode(), f"Bearer {secret}".encode())

    @mcp.custom_route("/jobs/spotify-refresh", methods=["GET", "POST"])
    async def spotify_job(request: Request) -> JSONResponse:
        if len(config.SPOTIFY_JOB_SECRET) < MIN_SECRET_LEN:
            return JSONResponse({"error": "not found"}, status_code=404)
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if request.method == "GET":
            return JSONResponse(job.state())
        if job.running:
            return JSONResponse({"started": False, "reason": "already running", **job.state()}, status_code=202)
        force = request.query_params.get("force") == "1"
        if not force and not refresh.is_due(today()):
            return JSONResponse({"started": False, "reason": "not due"})
        start_background(force)
        return JSONResponse({"started": True, **job.state()}, status_code=202)

    # ---------- tools ----------
    @mcp.tool()
    async def spotify_auth_status() -> dict:
        """Whether this server is signed in to the user's Spotify (needed to refresh the
        "everything,everywhere" playlist). If not, returns a sign-in link to open in a browser."""
        if not auth.configured:
            return {"signed_in": False, "error": "SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET are not set on the server."}
        if await auth.access_token():
            return {"signed_in": True, "sign_in_expires_in_days": auth.reauth_due_in_days(),
                    "note": "Spotify sign-ins last 180 days; sign in again before then."}
        start_local_listener(asyncio.get_running_loop())
        return {"signed_in": False, "login_url": auth.begin_login(),
                "instructions": "Open this link, sign in to Spotify and approve. It is valid for 10 minutes. "
                                f"The app must list {config.SPOTIFY_REDIRECT_URI} under Redirect URIs."}

    @mcp.tool()
    async def spotify_mix_status() -> dict:
        """Status of the "everything,everywhere" playlist: last and next refresh, volume number, song pool
        size per decade, recent runs, and whether a refresh is running now."""
        pool = picker.load_pool()
        with db.connect() as c:
            runs = [dict(r) for r in c.execute("SELECT ts, ok, summary FROM spotify_runs ORDER BY id DESC LIMIT 3")]
        pid = config.SPOTIFY_PLAYLIST_ID or db.get_setting(refresh.PLAYLIST_ID_SETTING)
        return {
            "playlist_name": config.SPOTIFY_PLAYLIST_NAME,
            "playlist_url": f"https://open.spotify.com/playlist/{pid}" if pid else None,
            "last_refresh": str(refresh.last_refresh()), "next_due": str(refresh.next_due(today())),
            "sign_in_expires_in_days": auth.reauth_due_in_days(),
            "last_run_failed": bool(runs) and not runs[0]["ok"],
            "volume": db.get_setting(refresh.VOLUME_SETTING),
            "pool_songs_by_decade": {f"{d}s": len(v) for d, v in pool.items()},
            "no_repeat_days": picker.NO_REPEAT_DAYS,
            "running_now": job.running, "recent_runs": runs,
        }

    @mcp.tool()
    async def spotify_mix_refresh(dry_run: bool = True, force: bool = False) -> dict:
        """Refresh "everything,everywhere" (200 songs: 25 per decade 1950s–2020s, every genre, max 2 per
        artist per decade, no repeats within ~6 months, shuffled).

        dry_run=True (default) picks and matches the songs and returns a preview without changing the
        playlist. dry_run=False replaces the playlist's songs; it only runs if a refresh is due (every
        2 weeks) unless force=True. Show the user the result. Takes up to a few minutes on a first run."""
        if job.running:
            return {"refreshed": False, "reason": "A scheduled refresh is running now; try again shortly."}
        return await run(force=force, dry_run=dry_run)
