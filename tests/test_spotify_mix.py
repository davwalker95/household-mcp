import json
import random
from collections import Counter
from datetime import date, timedelta

import httpx
import pytest
import respx

import config
from modules.spotify_mix import picker, refresh
from modules.spotify_mix.auth import TOKEN_URL, SpotifyAuth
from modules.spotify_mix.client import API, NeedsLogin, QuotaExceeded, SpotifyClient, norm
from storage import db

TODAY = date(2027, 1, 3)
GENRES = ["rock", "soul", "country", "pop", "hiphop", "folk"]


@pytest.fixture(autouse=True)
def tmp_data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(config, "SPOTIFY_PLAYLIST_ID", "")
    monkeypatch.setattr(config, "TOKEN_ENCRYPTION_KEY", "")
    monkeypatch.setattr(config, "SPOTIFY_MIX_FIRST_REFRESH", "")


def fake_pool(per_decade=60, artists=20):
    pool = {}
    for d in picker.DECADES:
        pool[d] = [picker.Song(d + i % 10, GENRES[(i // 3) % len(GENRES)], picker.SOURCES[i % 3],
                               f"Artist {d} {i % artists}", f"Song {d} {i}") for i in range(per_decade)]
    return pool


def signed_in(auth: SpotifyAuth, expires_in=3600):
    auth._save({"access_token": "AT", "refresh_token": "RT", "expires_in": expires_in})


# ---------------- pool + picker ----------------

def test_shipped_pool_parses_and_is_big_enough():
    pool = picker.load_pool()
    for d in picker.DECADES:
        songs = pool[d]
        assert len(songs) >= 150, f"{d}s pool too small ({len(songs)})"
        assert {s.source for s in songs} == set(picker.SOURCES), f"{d}s missing a source"
        assert len({s.genre for s in songs}) >= 6, f"{d}s needs more genre variety"
        assert all(s.decade == d for s in songs)


def test_parse_line_rejects_bad_source():
    with pytest.raises(ValueError):
        picker.parse_line("1970 | rock | radio | The Kinks | Lola")
    assert picker.parse_line("# comment") is None


def test_norm():
    assert norm("Hey Jude - Remastered 2015") == norm("Hey Jude")
    assert norm("Simon & Garfunkel") == norm("Simon and Garfunkel")
    assert norm("Beyoncé") == "beyonce"
    assert norm("The Beatles") == "beatles"


async def test_pick_decade_rules():
    songs = fake_pool()[1970]
    got = await picker.pick_decade(songs, {}, TODAY, random.Random(1))
    assert len(got) == 25 and len(set(got)) == 25
    assert max(Counter(s.artist_key for s in got).values()) <= 2
    src = Counter(s.source for s in got)
    assert src == {"hit": 12, "genre": 6, "acclaim": 7}
    g = Counter(s.genre for s in got)
    assert max(g.values()) - min(g.values()) <= 1  # genres spread evenly when the pool allows


async def test_no_repeats_within_six_months_then_fallback():
    songs = fake_pool(per_decade=40)[1980]
    recent = {s.key: TODAY - timedelta(days=14) for s in songs[:30]}
    got = await picker.pick_decade(songs, recent, TODAY, random.Random(2))
    fresh = [s for s in got if s.key not in recent]
    assert len(fresh) == 10  # every fresh song used before any recent one
    assert len(got) == 25    # then the least-recently-used fill the rest
    old = {s.key: TODAY - timedelta(days=200) for s in songs}
    got = await picker.pick_decade(songs, old, TODAY, random.Random(3))
    assert len(got) == 25    # 200 days ago is outside the window: all fresh again


async def test_rejected_songs_are_skipped():
    songs = fake_pool()[1990]
    bad = {s.key for s in songs[:20]}

    async def accept(s):
        return s.key not in bad
    got = await picker.pick_decade(songs, {}, TODAY, random.Random(4), accept)
    assert len(got) == 25 and not any(s.key in bad for s in got)


# ---------------- auth ----------------

@respx.mock
async def test_refresh_rotation_keeps_new_token_and_sign_in_date():
    auth = SpotifyAuth()
    signed_in(auth, expires_in=0)
    first = auth.load()["authorized_at"]
    route = respx.post(TOKEN_URL).mock(return_value=httpx.Response(
        200, json={"access_token": "AT2", "refresh_token": "RT2", "expires_in": 3600}))
    assert await auth.access_token() == "AT2"
    assert "refresh_token=RT" in route.calls[0].request.content.decode()
    tok = auth.load()
    assert tok["refresh_token"] == "RT2" and tok["authorized_at"] == first


@respx.mock
async def test_refresh_without_new_token_keeps_old():
    auth = SpotifyAuth()
    signed_in(auth, expires_in=0)
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "AT2", "expires_in": 3600}))
    await auth.access_token()
    assert auth.load()["refresh_token"] == "RT"


@respx.mock
async def test_invalid_grant_forgets_tokens():
    auth = SpotifyAuth()
    signed_in(auth, expires_in=0)
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    assert await auth.access_token() is None
    assert auth.load() is None


def test_login_url_scopes_and_state():
    url = SpotifyAuth().begin_login()
    assert url.startswith("https://accounts.spotify.com/authorize?")
    assert "scope=playlist-read-private+playlist-modify-private" in url and "state=" in url


# ---------------- client ----------------

@respx.mock
async def test_quota_exceeded_stops_immediately():
    auth = SpotifyAuth()
    signed_in(auth)
    route = respx.get(f"{API}/me").mock(return_value=httpx.Response(
        429, headers={"Retry-After": "5"}, json={"error": {"status": 429, "message": "x", "reason": "QUOTA_EXCEEDED"}}))
    with pytest.raises(QuotaExceeded):
        await SpotifyClient(auth).me()
    assert route.call_count == 1


async def test_not_signed_in():
    with pytest.raises(NeedsLogin):
        await SpotifyClient(SpotifyAuth()).me()


@respx.mock
async def test_search_prefers_playable_original():
    auth = SpotifyAuth()
    signed_in(auth)

    def trk(uri, name, artist, year, playable=True):
        return {"uri": uri, "name": name, "is_playable": playable, "artists": [{"name": artist}],
                "album": {"release_date": f"{year}-01-01"}}
    respx.get(f"{API}/search").mock(return_value=httpx.Response(200, json={"tracks": {"items": [
        trk("spotify:track:comp", "Respect - Remastered", "Aretha Franklin", 2003),
        trk("spotify:track:gone", "Respect", "Aretha Franklin", 1967, playable=False),
        trk("spotify:track:orig", "Respect", "Aretha Franklin", 1968),
        trk("spotify:track:cover", "Respect", "Someone Else", 1967),
    ]}}))
    t = await SpotifyClient(auth).search_track("Respect", "Aretha Franklin", 1967)
    assert t["uri"] == "spotify:track:orig"


# ---------------- full refresh against a fake Spotify ----------------

class FakeSpotify:
    def __init__(self, unmatched=frozenset()):
        self.items: list[str] = ["spotify:track:old"]
        self.details = {}
        self.unmatched = unmatched
        self.searches = 0

    def install(self, router):
        router.get(f"{API}/me").mock(return_value=httpx.Response(200, json={"id": "me"}))
        router.get(f"{API}/me/playlists").mock(return_value=httpx.Response(200, json={
            "items": [{"id": "PL", "name": "everything,everywhere", "owner": {"id": "me"}}], "next": None}))
        router.get(f"{API}/playlists/PL").mock(return_value=httpx.Response(200, json={"id": "PL", "owner": {"id": "me"}}))
        router.get(f"{API}/search").mock(side_effect=self.search)
        router.get(f"{API}/playlists/PL/items").mock(side_effect=self.get_items)
        router.put(f"{API}/playlists/PL/items").mock(side_effect=self.put_items)
        router.post(f"{API}/playlists/PL/items").mock(side_effect=self.post_items)
        router.put(f"{API}/playlists/PL").mock(side_effect=self.put_details)

    def search(self, request):
        self.searches += 1
        q = request.url.params["q"]
        title = q.split('track:"')[1].split('"')[0] if 'track:"' in q else None
        artist = q.split('artist:"')[1].split('"')[0] if 'artist:"' in q else None
        if not title or title in self.unmatched:
            return httpx.Response(200, json={"tracks": {"items": []}})
        uri = "spotify:track:" + title.replace(" ", "_")
        return httpx.Response(200, json={"tracks": {"items": [{"uri": uri, "name": title, "is_playable": True,
                                         "artists": [{"name": artist}], "album": {"release_date": "1970"}}]}})

    def get_items(self, request):
        off, lim = int(request.url.params["offset"]), int(request.url.params["limit"])
        page = self.items[off:off + lim]
        return httpx.Response(200, json={"items": [{"item": {"uri": u}} for u in page],
                                         "next": "x" if off + lim < len(self.items) else None})

    def put_items(self, request):
        uris = json.loads(request.content)["uris"]
        assert len(uris) <= 100
        self.items = list(uris)
        return httpx.Response(200, json={"snapshot_id": "s"})

    def post_items(self, request):
        uris = json.loads(request.content)["uris"]
        assert len(uris) <= 100
        self.items += uris
        return httpx.Response(201, json={"snapshot_id": "s"})

    def put_details(self, request):
        self.details = json.loads(request.content)
        return httpx.Response(200)


@pytest.fixture
def pool(monkeypatch):
    p = fake_pool()
    monkeypatch.setattr(picker, "load_pool", lambda *a: p)
    return p


async def test_full_refresh_writes_200_and_records_history(pool):
    auth = SpotifyAuth()
    signed_in(auth)
    fake = FakeSpotify()
    with respx.mock as router:
        fake.install(router)
        res = await refresh.run_refresh(SpotifyClient(auth), TODAY, rng=random.Random(5))
    assert res["refreshed"] is True, res
    assert len(fake.items) == 200 and len(set(fake.items)) == 200
    assert fake.details["public"] is False and fake.details["name"] == "everything,everywhere"
    assert "Vol. 1" in fake.details["description"]
    assert refresh.last_refresh() == TODAY
    assert len(refresh.load_history()) == 200

    # Not due a week later; due two weeks later, with no repeats and cached matches reused.
    assert (await refresh.run_refresh(SpotifyClient(auth), TODAY + timedelta(days=7)))["reason"] == "not due"
    first = set(fake.items)
    with respx.mock as router:
        fake.install(router)
        res2 = await refresh.run_refresh(SpotifyClient(auth), TODAY + timedelta(days=14), rng=random.Random(6))
    assert res2["refreshed"] and res2["volume"] == 2 and res2["repeats_within_6_months"] == 0
    assert not first & set(fake.items)


async def test_dry_run_changes_nothing(pool):
    auth = SpotifyAuth()
    signed_in(auth)
    fake = FakeSpotify()
    with respx.mock as router:
        fake.install(router)
        res = await refresh.run_refresh(SpotifyClient(auth), TODAY, dry_run=True)
    assert res["dry_run"] and len(res["preview"]) == 200
    assert fake.items == ["spotify:track:old"] and refresh.last_refresh() is None
    assert refresh.load_history() == {}


async def test_too_few_matches_leaves_playlist_alone(pool):
    auth = SpotifyAuth()
    signed_in(auth)
    fake = FakeSpotify(unmatched={s.title for s in pool[1950][:50]})  # 1950s mostly unavailable
    with respx.mock as router:
        fake.install(router)
        res = await refresh.run_refresh(SpotifyClient(auth), TODAY, rng=random.Random(7))
    assert res["refreshed"] is False and "left unchanged" in res["error"]
    assert fake.items == ["spotify:track:old"]


async def test_refuses_someone_elses_playlist(pool, monkeypatch):
    monkeypatch.setattr(config, "SPOTIFY_PLAYLIST_ID", "THEIRS")
    auth = SpotifyAuth()
    signed_in(auth)
    fake = FakeSpotify()
    with respx.mock as router:
        fake.install(router)
        router.get(f"{API}/playlists/THEIRS").mock(return_value=httpx.Response(200, json={"id": "THEIRS", "owner": {"id": "other"}}))
        res = await refresh.run_refresh(SpotifyClient(auth), TODAY, rng=random.Random(8))
    assert res["refreshed"] is False and "another account" in res["error"]


# ---------------- trigger endpoint ----------------

async def test_job_endpoint_auth(monkeypatch, tmp_path):
    import server
    monkeypatch.setattr(config, "PUBLIC_URL", "https://mcp.example.test")
    monkeypatch.setattr(config, "OWNER_PASSWORD", "correct horse battery")
    monkeypatch.setattr(config, "SPOTIFY_JOB_SECRET", "")
    app = server.build(remote=True).streamable_http_app(host="mcp.example.test")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://mcp.example.test") as c:
        assert (await c.post("/jobs/spotify-refresh")).status_code == 404  # off without a secret
        monkeypatch.setattr(config, "SPOTIFY_JOB_SECRET", "s" * 40)
        assert (await c.post("/jobs/spotify-refresh")).status_code == 401
        assert (await c.get("/jobs/spotify-refresh", headers={"Authorization": "Bearer wrong"})).status_code == 401
        db.set_setting(refresh.LAST_REFRESH_SETTING, date.today().isoformat())
        r = await c.post("/jobs/spotify-refresh", headers={"Authorization": "Bearer " + "s" * 40})
        assert r.status_code == 200 and r.json()["reason"] == "not due"
        assert set(r.json()) == {"started", "reason"}  # nothing about the playlist leaves this route
        r = await c.get("/jobs/spotify-refresh", headers={"Authorization": "Bearer " + "s" * 40})
        assert set(r.json()) == {"running", "started", "refreshed", "songs", "reason", "failed"}
        assert r.json()["running"] is False


def test_first_refresh_date_and_every_14_days(monkeypatch):
    monkeypatch.setattr(config, "SPOTIFY_MIX_FIRST_REFRESH", "2027-01-06")
    assert not refresh.is_due(date(2027, 1, 5))
    assert refresh.next_due(date(2026, 12, 23)) == date(2027, 1, 6)
    assert refresh.is_due(date(2027, 1, 6))
    db.set_setting(refresh.LAST_REFRESH_SETTING, "2027-01-06")
    assert not refresh.is_due(date(2027, 1, 19))
    assert refresh.is_due(date(2027, 1, 20))
    assert refresh.next_due(date(2027, 1, 10)) == date(2027, 1, 20)


async def test_job_state_never_carries_details():
    from modules.spotify_mix import Job
    j = Job()
    j.result = {"refreshed": False, "error": "Spotify: not found (/playlists/SECRETID)",
                "playlist_id": "SECRETID", "preview": ["a song"]}
    assert "SECRETID" not in json.dumps(j.state()) and j.state()["failed"] is True
