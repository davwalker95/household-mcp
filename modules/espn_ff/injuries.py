"""Injury lookups from ESPN's public NFL injury feed (designation, body part, return date, latest news)."""
import re
import time

import httpx

FEED = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries"
TTL = 600
_SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv)\b")
_cache: dict = {"at": 0.0, "by_name": {}}


def norm(name: str) -> str:
    return " ".join(_SUFFIX.sub("", re.sub(r"[^a-z ]", "", name.lower().replace(".", ""))).split())


def parse(feed: dict) -> dict:
    out = {}
    for team in feed.get("injuries", []):
        for i in team.get("injuries", []):
            d = i.get("details") or {}
            out[norm(i["athlete"]["displayName"])] = {
                "name": i["athlete"]["displayName"],
                "team": team.get("displayName"),
                "status": i.get("status"),
                "body_part": d.get("type"),
                "return_date": d.get("returnDate"),
                "news": None if i.get("status") == "Active" else i.get("shortComment"),
                "news_date": i.get("date"),
            }
    return out


async def load(force: bool = False) -> dict:
    if force or time.time() - _cache["at"] > TTL:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(FEED)
            r.raise_for_status()
        _cache.update(at=time.time(), by_name=parse(r.json()))
    return _cache["by_name"]


def lookup(by_name: dict, name: str) -> dict:
    hit = by_name.get(norm(name))
    if hit:
        return hit
    return {"name": name, "status": "No injury report", "body_part": None, "return_date": None, "news": None,
            "news_date": None}
