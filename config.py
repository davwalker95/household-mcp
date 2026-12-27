"""Environment-driven configuration."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)

KROGER_CLIENT_ID = os.environ.get("KROGER_CLIENT_ID", "")
KROGER_CLIENT_SECRET = os.environ.get("KROGER_CLIENT_SECRET", "")
KROGER_REDIRECT_URI = os.environ.get("KROGER_REDIRECT_URI", "http://localhost:8000/callback")
KROGER_ZIP = os.environ.get("KROGER_ZIP", "")
KROGER_API_BASE = os.environ.get("KROGER_API_BASE", "https://api.kroger.com/v1")

# Formula watch: center point to search around (defaults are downtown Denver; set your own in .env)
FORMULA_WATCH_CENTER_NAME = os.environ.get("FORMULA_WATCH_CENTER_NAME") or "Downtown Denver, CO"
FORMULA_WATCH_LAT = float(os.environ.get("FORMULA_WATCH_LAT") or "39.7392")
FORMULA_WATCH_LON = float(os.environ.get("FORMULA_WATCH_LON") or "-104.9903")
FORMULA_WATCH_ZIP = os.environ.get("FORMULA_WATCH_ZIP") or "80202"
# Daily script only (never needed on the server): Google Sheet web app + shared secret
SHEET_WEBHOOK_URL = os.environ.get("SHEET_WEBHOOK_URL", "").strip()
SHEET_SECRET = os.environ.get("SHEET_SECRET", "").strip()

# Comcast mailbox audit (scripts/comcast_mail_audit.py, PC only; never set these as Fly secrets)
COMCAST_EMAIL = os.environ.get("COMCAST_EMAIL", "").strip()
COMCAST_PASSWORD = os.environ.get("COMCAST_PASSWORD", "")
COMCAST_IMAP_HOST = os.environ.get("COMCAST_IMAP_HOST", "").strip() or "imap.comcast.net"

ESPN_S2 = os.environ.get("ESPN_S2", "")
ESPN_SWID = os.environ.get("SWID", "")

TOKEN_ENCRYPTION_KEY = os.environ.get("TOKEN_ENCRYPTION_KEY", "")

MCP_TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))

DB_PATH = DATA_DIR / "household.db"

# Remote (http) mode: public base URL and owner login for the OAuth endpoint auth
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
OWNER_PASSWORD = os.environ.get("OWNER_PASSWORD", "")
OAUTH_ALLOWED_REDIRECTS = {
    u.strip() for u in os.environ.get("OAUTH_ALLOWED_REDIRECTS", "https://claude.ai/api/mcp/auth_callback").split(",") if u.strip()
}

# Garmin Connect (unofficial API). Tokens live in DATA_DIR/garmin; the password is only a fallback
# for when the saved refresh token is gone or revoked.
GARMIN_EMAIL = os.environ.get("GARMIN_EMAIL", "")
GARMIN_PASSWORD = os.environ.get("GARMIN_PASSWORD", "")
GARMIN_TOKEN_DIR = DATA_DIR / "garmin"
GARMIN_TZ = os.environ.get("GARMIN_TZ", "America/Denver")

# Spotify "everything,everywhere" mix. Personal-tier app from https://developer.spotify.com/dashboard
# (owner needs Premium). The redirect URI must be registered on the app exactly: HTTPS, or a loopback
# address with a port such as http://127.0.0.1:8765/spotify/callback (never "localhost").
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
SPOTIFY_REDIRECT_URI = os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8765/spotify/callback")
SPOTIFY_MARKET = os.environ.get("SPOTIFY_MARKET", "US")
SPOTIFY_PLAYLIST_ID = os.environ.get("SPOTIFY_PLAYLIST_ID", "").strip()
SPOTIFY_PLAYLIST_NAME = os.environ.get("SPOTIFY_PLAYLIST_NAME", "everything,everywhere")
# Optional YYYY-MM-DD: the scheduled trigger won't refresh before this date (a manual force still can).
SPOTIFY_MIX_FIRST_REFRESH = os.environ.get("SPOTIFY_MIX_FIRST_REFRESH", "").strip()
# Shared secret for the scheduled trigger (POST /jobs/spotify-refresh). Unset = the endpoint is off.
SPOTIFY_JOB_SECRET = os.environ.get("SPOTIFY_JOB_SECRET", "").strip()

# Skylight Calendar (unofficial API). The password is only used to sign in; after that an encrypted,
# auto-refreshing token in DATA_DIR is used. SKYLIGHT_FRAME_ID is only needed if the account has several Skylights.
SKYLIGHT_EMAIL = os.environ.get("SKYLIGHT_EMAIL", "").strip()
SKYLIGHT_PASSWORD = os.environ.get("SKYLIGHT_PASSWORD", "")
SKYLIGHT_FRAME_ID = os.environ.get("SKYLIGHT_FRAME_ID", "").strip()
SKYLIGHT_TZ = os.environ.get("SKYLIGHT_TZ") or "America/Denver"
