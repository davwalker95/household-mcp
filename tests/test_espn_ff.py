import json
from types import SimpleNamespace as NS

import pytest

from modules import espn_ff


def _team(tid, name, wins, pf):
    player = NS(name="Josh Allen", position="QB", proTeam="BUF", total_points=10, projected_total_points=20,
                injured=False, injuryStatus="ACTIVE", stats={})
    return NS(team_id=tid, team_name=name, owners=["x"], wins=wins, losses=0, points_for=pf, points_against=0,
              roster=[player])


@pytest.fixture(autouse=True)
def fake_league(monkeypatch):
    lg = NS(teams=[_team(2, "A", 1, 100), _team(5, "B", 1, 120)], current_week=1)
    monkeypatch.setattr(espn_ff, "_league", lambda league_id, year: lg)


async def test_standings_sorted_and_keyed_by_team_id():
    out = json.loads(await espn_ff._run(espn_ff.league_standings)(1, 2026))
    assert [t["team_id"] for t in out] == [5, 2]


async def test_team_lookup_uses_team_id_not_index():
    out = json.loads(await espn_ff._run(espn_ff.team_roster)(1, 5, 2026))
    assert out["team_name"] == "B"


async def test_bad_team_id_is_readable():
    assert "Valid ids" in await espn_ff._run(espn_ff.team_roster)(1, 3, 2026)


async def test_player_lookup():
    out = json.loads(await espn_ff._run(espn_ff.player_stats)(1, "allen", 2026))
    assert out["name"] == "Josh Allen"


async def test_lineup_finds_team_on_either_side(monkeypatch):
    bp = NS(slot_position="QB", name="Josh Allen", position="QB", proTeam="BUF", pro_opponent="MIA", points=0,
            projected_points=20, injuryStatus="ACTIVE", on_bye_week=False)
    lg = espn_ff._league(1, 2026)
    lg.box_scores = lambda week: [NS(home_team=lg.teams[0], away_team=lg.teams[1], home_score=1, away_score=2,
                                     home_lineup=[], away_lineup=[bp])]
    out = json.loads(await espn_ff._run(espn_ff.lineup)(1, 5, None, 2026))
    assert out["opponent"] == "A" and out["lineup"][0]["name"] == "Josh Allen"


async def test_free_agents_clamps_size_and_reads_week_stats():
    p = NS(name="X", position="WR", proTeam="DEN", percent_owned=5, percent_started=1, total_points=3,
           projected_total_points=9, injuryStatus="ACTIVE", stats={1: {"points": 0, "projected_points": 7.5}})
    calls = {}
    lg = espn_ff._league(1, 2026)
    lg.free_agents = lambda **kw: calls.update(kw) or [p]
    out = json.loads(await espn_ff._run(espn_ff.free_agents)(1, "WR", 999, 1, 2026))
    assert calls["size"] == 50 and out[0]["week_projected"] == 7.5


from modules.espn_ff import injuries as inj


def test_name_normalisation_matches_suffixes_and_punctuation():
    assert inj.norm("Marvin Harrison Jr.") == inj.norm("marvin harrison") == "marvin harrison"
    assert inj.norm("Kyle Pitts Sr.") == "kyle pitts"


def test_parse_and_lookup():
    feed = {"injuries": [{"displayName": "Arizona Cardinals", "injuries": [{
        "athlete": {"displayName": "Jeremiyah Love"}, "status": "Questionable",
        "shortComment": "ankle", "date": "2026-10-05T22:03Z",
        "details": {"type": "Ankle", "returnDate": "2026-10-11"}}]}]}
    m = inj.parse(feed)
    hit = inj.lookup(m, "Jeremiyah Love")
    assert hit["status"] == "Questionable" and hit["body_part"] == "Ankle" and hit["return_date"] == "2026-10-11"
    assert inj.lookup(m, "Nobody Here")["status"] == "No injury report"


async def test_injury_report_tool(monkeypatch):
    async def fake_load(force=False):
        return {"josh allen": {"name": "Josh Allen", "status": "Questionable", "body_part": "Elbow",
                               "return_date": None, "news": "n", "news_date": "d", "team": "BUF"}}
    monkeypatch.setattr(inj, "load", fake_load)
    monkeypatch.setattr(espn_ff, "_roster_names", lambda *a: [("Josh Allen", "QB", "QB"), ("Steelers D/ST", "D/ST", "D/ST")])
    out = json.loads(await espn_ff.injury_report(1, 2, None, 2026))
    assert [p["status"] for p in out["players"]] == ["Questionable"] and "probab" in out["note"]
