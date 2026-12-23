"""One refresh of "everything,everywhere": pick 200 songs, match them on Spotify, swap the playlist.

The playlist is only touched once every song is matched, so a failure part-way leaves the old mix intact.
"""
import json
import logging
import random
from datetime import date, datetime, timedelta, timezone

import config
from storage import db
from . import picker
from .client import QuotaExceeded, SpotifyClient, SpotifyError

log = logging.getLogger("spotify.refresh")

REFRESH_EVERY_DAYS = 14     # the trigger runs daily; the server refreshes once 14 days have passed
MATCH_RECHECK_DAYS = 30      # re-look-up a cached match after this long (availability changes)
MIN_SONGS = 190              # refuse to publish a mix shorter than this
TOTAL = picker.PER_DECADE * len(picker.DECADES)
PLAYLIST_ID_SETTING = "spotify_mix_playlist_id"
LAST_REFRESH_SETTING = "spotify_mix_last_refresh"
VOLUME_SETTING = "spotify_mix_volume"


def last_refresh() -> date | None:
    v = db.get_setting(LAST_REFRESH_SETTING)
    return date.fromisoformat(v) if v else None


def first_refresh() -> date | None:
    """SPOTIFY_MIX_FIRST_REFRESH (YYYY-MM-DD): no scheduled refresh before this date."""
    return date.fromisoformat(config.SPOTIFY_MIX_FIRST_REFRESH) if config.SPOTIFY_MIX_FIRST_REFRESH else None


def next_due(today: date) -> date:
    last, first = last_refresh(), first_refresh()
    due = last + timedelta(days=REFRESH_EVERY_DAYS) if last else (first or today)
    return max(today, due)


def is_due(today: date) -> bool:
    return next_due(today) <= today


def load_history() -> dict[str, date]:
    with db.connect() as c:
        rows = c.execute("SELECT song_key, MAX(picked_on) AS d FROM spotify_history GROUP BY song_key").fetchall()
    return {r["song_key"]: date.fromisoformat(r["d"]) for r in rows}


def _cached_match(key: str, today: date) -> tuple[bool, str | None]:
    """(hit, uri). hit=False means look it up again."""
    with db.connect() as c:
        row = c.execute("SELECT uri, checked FROM spotify_tracks WHERE song_key=?", (key,)).fetchone()
    if not row or (today - date.fromisoformat(row["checked"])).days > MATCH_RECHECK_DAYS:
        return False, None
    return True, row["uri"]


def _store_match(key: str, uri: str | None, name: str | None, today: date) -> None:
    with db.connect() as c:
        c.execute("INSERT INTO spotify_tracks(song_key, uri, match_name, checked) VALUES(?,?,?,?) "
                  "ON CONFLICT(song_key) DO UPDATE SET uri=excluded.uri, match_name=excluded.match_name, "
                  "checked=excluded.checked", (key, uri, name, today.isoformat()))


async def build_mix(client: SpotifyClient, today: date, rng: random.Random | None = None,
                    pool: dict[int, list[picker.Song]] | None = None) -> dict:
    """Pick and match the songs. Touches no playlist. Returns songs (in play order) and per-decade gaps."""
    rng = rng or random.Random()
    pool = pool or picker.load_pool()
    history = load_history()
    uris: dict[str, str] = {}
    stats = {"lookups": 0, "cache_hits": 0, "no_match": []}

    async def accept(song: picker.Song) -> bool:
        hit, uri = _cached_match(song.key, today)
        if hit:
            stats["cache_hits"] += 1
        else:
            stats["lookups"] += 1
            t = await client.search_track(song.title, song.artist, song.year)
            uri = t["uri"] if t else None
            _store_match(song.key, uri, t.get("name") if t else None, today)
        if not uri or uri in uris.values():
            if not uri:
                stats["no_match"].append(song.label())
            return False
        uris[song.key] = uri
        return True

    picks, short = [], {}
    for decade in picker.DECADES:
        got = await picker.pick_decade(pool[decade], history, today, rng, accept)
        picks += got
        if len(got) < picker.PER_DECADE:
            short[f"{decade}s"] = picker.PER_DECADE - len(got)
    ordered = picker.shuffle_all(picks, rng)
    return {"songs": ordered, "uris": [uris[s.key] for s in ordered], "short": short, "stats": stats,
            "repeats": sum(1 for s in ordered if s.key in history
                           and (today - history[s.key]).days < picker.NO_REPEAT_DAYS)}


async def ensure_playlist(client: SpotifyClient) -> str:
    """The id of the user's own "everything,everywhere": configured id, remembered id, found by name,
    or (first run only) a new private playlist."""
    me = (await client.me())["id"]
    for pid in (config.SPOTIFY_PLAYLIST_ID, db.get_setting(PLAYLIST_ID_SETTING)):
        if pid:
            p = await client.get_playlist(pid)
            if (p.get("owner") or {}).get("id") != me:
                raise SpotifyError("That playlist belongs to another account; refusing to edit it.")
            db.set_setting(PLAYLIST_ID_SETTING, pid)
            return pid
    found = await client.find_my_playlist(config.SPOTIFY_PLAYLIST_NAME, me)
    pid = found["id"] if found else (await client.create_private_playlist(
        config.SPOTIFY_PLAYLIST_NAME, "Popular songs from every decade and genre."))["id"]
    db.set_setting(PLAYLIST_ID_SETTING, pid)
    return pid


def description(today: date, volume: int) -> str:
    return (f"200 popular songs from every decade (1950s–2020s) and every genre: Billboard year-end hits, "
            f"genre-chart hits and critics' picks, shuffled. Vol. {volume} · refreshed "
            f"{today.strftime('%b')} {today.day}, {today.year}. Next refresh in 2 weeks.")


def _log_run(ok: bool, summary: dict) -> None:
    with db.connect() as c:
        c.execute("INSERT INTO spotify_runs(ok, summary) VALUES(?,?)", (int(ok), json.dumps(summary)))


async def run_refresh(client: SpotifyClient, today: date | None = None, force: bool = False,
                      dry_run: bool = False, rng: random.Random | None = None) -> dict:
    today = today or datetime.now(timezone.utc).astimezone().date()
    if not force and not dry_run and not is_due(today):
        return {"refreshed": False, "reason": "not due", "last_refresh": str(last_refresh()),
                "next_due": str(next_due(today))}
    try:
        mix = await build_mix(client, today, rng)
        result = {
            "songs": len(mix["uris"]), "short_by_decade": mix["short"], "repeats_within_6_months": mix["repeats"],
            "spotify_lookups": mix["stats"]["lookups"], "cached_matches": mix["stats"]["cache_hits"],
            "skipped_no_playable_match": mix["stats"]["no_match"][:30],
        }
        if dry_run:
            return {"refreshed": False, "dry_run": True, **result,
                    "preview": [s.label() for s in mix["songs"]]}
        if len(mix["uris"]) < MIN_SONGS:
            raise SpotifyError(f"Only {len(mix['uris'])} songs matched (need {MIN_SONGS}); the playlist was "
                               "left unchanged. The song pool needs more entries for the short decades.")
        pid = await ensure_playlist(client)
        await client.replace_items(pid, mix["uris"])
        landed = await client.playlist_uris(pid)
        if landed != mix["uris"]:
            raise SpotifyError(f"Spotify shows {len(landed)} songs after the update instead of "
                               f"{len(mix['uris'])}; run again to repair.")
        volume = int(db.get_setting(VOLUME_SETTING) or 0) + 1
        await client.set_details(pid, config.SPOTIFY_PLAYLIST_NAME, description(today, volume))
        with db.connect() as c:
            c.executemany("INSERT OR IGNORE INTO spotify_history(song_key, uri, picked_on) VALUES(?,?,?)",
                          [(s.key, u, today.isoformat()) for s, u in zip(mix["songs"], mix["uris"])])
        db.set_setting(VOLUME_SETTING, str(volume))
        db.set_setting(LAST_REFRESH_SETTING, today.isoformat())
        result.update({"refreshed": True, "playlist_id": pid, "volume": volume,
                       "playlist_url": f"https://open.spotify.com/playlist/{pid}",
                       "next_due": str(today + timedelta(days=REFRESH_EVERY_DAYS))})
        _log_run(True, result)
        return result
    except QuotaExceeded as e:
        _log_run(False, {"error": str(e)})
        return {"refreshed": False, "error": str(e)}
    except SpotifyError as e:
        _log_run(False, {"error": str(e)})
        return {"refreshed": False, "error": str(e)}
