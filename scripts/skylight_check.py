"""Sign in to Skylight and check that every read-only call works. Prints counts only, no names or details.

Run: uv run python scripts/skylight_check.py
If there's no working saved session and no login in .env, it asks for your email and password, uses them for this one
sign-in and keeps only the encrypted session. If Skylight emails you a verification code, type it when asked.
"""
import asyncio
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from modules import skylight  # noqa: E402
from modules.skylight.auth import SkylightError  # noqa: E402


def ask_for_login() -> bool:
    """Held in memory for this run only; never written anywhere."""
    print("Skylight sign-in. Your password isn't shown or saved.")
    try:
        config.SKYLIGHT_EMAIL = input("Email: ").strip()
        config.SKYLIGHT_PASSWORD = getpass.getpass("Password: ")
    except EOFError:  # not run from a terminal
        print()
    return skylight.client.auth.password_configured


def ask_code(message: str) -> str:
    try:
        return input(message)
    except EOFError:
        raise SkylightError("No code was typed.") from None


async def main() -> int:
    if sys.stdin.isatty():
        skylight.client.auth.ask_code = ask_code
    st = await skylight.status()
    # No login in .env, and no saved session or it has ended.
    if not st["ok"] and not st["password_configured"] and sys.stdin.isatty() and ask_for_login():
        st = await skylight.status()
    if not st["ok"]:
        print(f"FAILED  sign-in: {st['problem']}")
        return 1
    print(f"ok      signed in ({len(st['calendars'])} calendar(s))")
    failed = 0
    for name, call, count in [
        ("family", skylight.family, lambda r: len(r["people"])),
        ("events", lambda: skylight.events(None, None), lambda r: r["count"]),
        ("chores", lambda: skylight.chores(None, None, False), lambda r: r["count"]),
        ("lists", skylight.lists, lambda r: len(r["lists"])),
        ("grocery list", lambda: skylight.list_items(None, True), lambda r: r["count"]),
    ]:
        try:
            print(f"ok      {name}: {count(await call())}")
        except (SkylightError, ValueError) as e:
            failed += 1
            print(f"FAILED  {name}: {e}")
        except (KeyError, TypeError, AttributeError) as e:
            failed += 1
            print(f"FAILED  {name}: unexpected response shape ({type(e).__name__})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
