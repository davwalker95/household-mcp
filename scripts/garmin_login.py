"""One-time interactive Garmin login: saves tokens to DATA_DIR/garmin (prompts for an MFA code if needed).

Run locally, then copy data/garmin/garmin_tokens.json to the Fly volume (see README).
"""
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from garminconnect import Garmin  # noqa: E402

import config  # noqa: E402

email = config.GARMIN_EMAIL or input("Garmin email: ")
password = config.GARMIN_PASSWORD or getpass.getpass("Garmin password: ")
config.GARMIN_TOKEN_DIR.mkdir(parents=True, exist_ok=True)

g = Garmin(email, password, prompt_mfa=lambda: input("Garmin MFA code (check email/phone): ").strip())
g.login(str(config.GARMIN_TOKEN_DIR))
g.client.dump(str(config.GARMIN_TOKEN_DIR))
print(f"Logged in as {g.get_full_name()}. Tokens saved to {config.GARMIN_TOKEN_DIR / 'garmin_tokens.json'}")
