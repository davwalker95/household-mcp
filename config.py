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
