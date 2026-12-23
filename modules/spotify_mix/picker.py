"""The song pool and the random-but-fair picker. Pure Python: no network, no taste profile.

Pool files: modules/spotify_mix/pool/<decade>s.txt, one song per line:
    year | genre | source | artist | title
source is one of: hit (Billboard year-end Hot 100), genre (Billboard genre-chart hit), acclaim (critics'
lists / Grammy winners). Lines starting with # are comments.
"""
import random
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from .client import norm

POOL_DIR = Path(__file__).parent / "pool"
DECADES = [1950, 1960, 1970, 1980, 1990, 2000, 2010, 2020]
PER_DECADE = 25
MAX_PER_ARTIST = 2          # per decade
NO_REPEAT_DAYS = 182        # ~6 months
# Share of each decade's 25 songs by source (12 + 6 + 7). Unfilled slots fall back to any source.
SOURCE_SHARE = {"hit": 12, "genre": 6, "acclaim": 7}
SOURCES = tuple(SOURCE_SHARE)


@dataclass(frozen=True)
class Song:
    year: int
    genre: str
    source: str
    artist: str
    title: str

    @property
    def decade(self) -> int:
        return self.year // 10 * 10

    @property
    def key(self) -> str:
        return f"{norm(self.artist)}|{norm(self.title)}"

    @property
    def artist_key(self) -> str:
        # "Simon & Garfunkel" and "Simon and Garfunkel" count as one; first credited artist only
        return norm(self.artist.split(" feat")[0].split(",")[0])

    def label(self) -> str:
        return f"{self.artist} – {self.title} ({self.year})"


def parse_line(line: str) -> Song | None:
    line = line.rstrip("\n")
    if not line.strip() or line.lstrip().startswith("#"):
        return None
    parts = line.split("|")
    if len(parts) != 5:
        raise ValueError(f"expected 5 '|'-separated fields: {line!r}")
    year, genre, source, artist, title = (p.strip() for p in parts)
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r}: {line!r}")
    return Song(int(year), genre.lower(), source, artist, title)


def load_pool(pool_dir: Path = POOL_DIR) -> dict[int, list[Song]]:
    """Songs by decade, de-duplicated by artist+title (first entry wins)."""
    seen: set[str] = set()
    pool: dict[int, list[Song]] = {d: [] for d in DECADES}
    for f in sorted(pool_dir.glob("*.txt")):
        for line in f.read_text(encoding="utf-8").splitlines():
            s = parse_line(line)
            if s and s.decade in pool and s.key not in seen:
                seen.add(s.key)
                pool[s.decade].append(s)
    return pool


def candidate_order(songs: list[Song], last_picked: dict[str, date], today: date, rng: random.Random) -> list[Song]:
    """Songs not used in the last NO_REPEAT_DAYS, shuffled; then (only if needed) recently used ones,
    least recently used first, so a thin decade still fills instead of failing."""
    cutoff = today - timedelta(days=NO_REPEAT_DAYS)
    fresh = [s for s in songs if last_picked.get(s.key, date.min) < cutoff]
    fresh_set = set(fresh)
    stale = [s for s in songs if s not in fresh_set]
    rng.shuffle(fresh)
    rng.shuffle(stale)
    stale.sort(key=lambda s: last_picked[s.key])
    return fresh + stale


async def pick_decade(songs: list[Song], last_picked: dict[str, date], today: date, rng: random.Random,
                      accept=None, n: int = PER_DECADE) -> list[Song]:
    """Choose n songs for one decade.

    Each slot goes to the source furthest below its share (ties random), and within that source to the
    genre used least so far this decade (ties random), so no genre dominates. Max 2 per artist.
    await accept(song) is asked before a song is taken (the refresh uses it to check Spotify has a playable
    match); a rejected song is skipped for good.
    """
    order = candidate_order(songs, last_picked, today, rng)
    cutoff = today - timedelta(days=NO_REPEAT_DAYS)
    rank = {s: i for i, s in enumerate(order)}  # fresh-before-stale, random within each
    remaining = list(order)
    chosen: list[Song] = []
    per_source = {src: 0 for src in SOURCES}
    per_genre: dict[str, int] = {}
    per_artist: dict[str, int] = {}

    while len(chosen) < n and remaining:
        ok = [s for s in remaining if per_artist.get(s.artist_key, 0) < MAX_PER_ARTIST]
        if not ok:
            break
        # Fresh songs first: only dip into recently-used ones when no fresh song is left.
        ok = [s for s in ok if last_picked.get(s.key, date.min) < cutoff] or ok
        deficit = {src: SOURCE_SHARE[src] - per_source[src] for src in SOURCES}
        sources = sorted({s.source for s in ok}, key=lambda src: (-deficit[src], rng.random()))
        pool_src = [s for s in ok if s.source == sources[0]]
        genres = sorted({s.genre for s in pool_src}, key=lambda g: (per_genre.get(g, 0), rng.random()))
        song = min((s for s in pool_src if s.genre == genres[0]), key=rank.__getitem__)
        remaining.remove(song)
        if accept is not None and not await accept(song):
            continue
        chosen.append(song)
        per_source[song.source] += 1
        per_genre[song.genre] = per_genre.get(song.genre, 0) + 1
        per_artist[song.artist_key] = per_artist.get(song.artist_key, 0) + 1
    return chosen


def shuffle_all(picks: list[Song], rng: random.Random) -> list[Song]:
    """Plain shuffle of the whole playlist, so it plays as a random walk through every era."""
    out = list(picks)
    rng.shuffle(out)
    return out
