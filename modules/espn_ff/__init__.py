"""ESPN Fantasy Football module: register(mcp) adds the espn_* tools (read-only)."""
import asyncio
import datetime
import json
import logging
from functools import lru_cache

from espn_api.football import League

import config
from . import injuries

log = logging.getLogger("espn_ff")

PRIVATE_HINT = (
    "This looks like a private league. Set the ESPN_S2 and SWID secrets on the server "
    "(from your ESPN login cookies) and restart."
)


INJURY_NOTE = (
    "ESPN designation, body part, expected return date and latest news. No source publishes a true "
    "play probability: weigh the designation, practice participation (check the official NFL injury "
    "report) and news recency, and say it is a judgment call. Cross-check outside sources."
)


def current_year() -> int:
    now = datetime.datetime.now()
    return now.year if now.month >= 7 else now.year - 1


@lru_cache(maxsize=32)
def _league(league_id: int, year: int) -> League:
    return League(league_id=league_id, year=year, espn_s2=config.ESPN_S2 or None, swid=config.ESPN_SWID or None)


def _get_team(league: League, team_id: int):
    for team in league.teams:
        if team.team_id == team_id:
            return team
    raise ValueError(f"No team_id {team_id}. Valid ids: {sorted(t.team_id for t in league.teams)}")


def _run(fn):
    """Run a blocking espn-api call off the event loop; turn failures into readable messages."""
    async def wrapper(*args, **kwargs) -> str:
        try:
            result = await asyncio.to_thread(fn, *args, **kwargs)
            return json.dumps(result, default=str)
        except ValueError as e:
            return str(e)
        except Exception as e:
            log.exception("espn call failed")
            if "401" in str(e) or "Private" in str(e):
                return PRIVATE_HINT
            return f"ESPN error: {e}"
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


def league_info(league_id: int, year: int) -> dict:
    lg = _league(league_id, year)
    return {
        "name": lg.settings.name,
        "year": lg.year,
        "current_week": lg.current_week,
        "nfl_week": lg.nfl_week,
        "team_count": len(lg.teams),
        "teams": [{"team_id": t.team_id, "team_name": t.team_name, "owners": t.owners} for t in lg.teams],
        "scoring_type": lg.settings.scoring_type,
    }


def team_roster(league_id: int, team_id: int, year: int) -> dict:
    team = _get_team(_league(league_id, year), team_id)
    return {
        "team_name": team.team_name,
        "owners": team.owners,
        "wins": team.wins,
        "losses": team.losses,
        "roster": [
            {
                "name": p.name,
                "position": p.position,
                "proTeam": p.proTeam,
                "points": p.total_points,
                "projected_points": p.projected_total_points,
                "injured": p.injured,
                "injuryStatus": p.injuryStatus,
                "stats": p.stats,
            }
            for p in team.roster
        ],
    }


def team_info(league_id: int, team_id: int, year: int) -> dict:
    team = _get_team(_league(league_id, year), team_id)
    return {
        "team_name": team.team_name,
        "owners": team.owners,
        "wins": team.wins,
        "losses": team.losses,
        "ties": team.ties,
        "points_for": team.points_for,
        "points_against": team.points_against,
        "acquisitions": team.acquisitions,
        "drops": team.drops,
        "trades": team.trades,
        "playoff_pct": team.playoff_pct,
        "final_standing": team.final_standing,
        "outcomes": team.outcomes,
    }


def player_stats(league_id: int, player_name: str, year: int) -> dict:
    needle = player_name.lower()
    for team in _league(league_id, year).teams:
        for p in team.roster:
            if needle in p.name.lower():
                return {
                    "name": p.name,
                    "position": p.position,
                    "team": p.proTeam,
                    "fantasy_team": team.team_name,
                    "points": p.total_points,
                    "projected_points": p.projected_total_points,
                    "stats": p.stats,
                    "injured": p.injured,
                    "injuryStatus": p.injuryStatus,
                }
    raise ValueError(f"Player '{player_name}' is not on any roster in league {league_id}")


def league_standings(league_id: int, year: int) -> list:
    teams = sorted(_league(league_id, year).teams, key=lambda t: (t.wins, t.points_for), reverse=True)
    return [
        {
            "rank": i + 1,
            "team_id": t.team_id,
            "team_name": t.team_name,
            "owners": t.owners,
            "wins": t.wins,
            "losses": t.losses,
            "points_for": t.points_for,
            "points_against": t.points_against,
        }
        for i, t in enumerate(teams)
    ]


def matchup_info(league_id: int, week: int | None, year: int) -> list:
    lg = _league(league_id, year)
    week = week or lg.current_week
    if not 1 <= week <= 18:
        raise ValueError("Invalid week number. Must be between 1 and 18")
    out = []
    for m in lg.box_scores(week):
        away = m.away_team.team_name if m.away_team else "BYE"
        away_score = m.away_score if m.away_team else 0
        out.append({
            "home_team": m.home_team.team_name,
            "home_score": m.home_score,
            "away_team": away,
            "away_score": away_score,
            "winner": "HOME" if m.home_score > away_score else "AWAY" if away_score > m.home_score else "TIE",
        })
    return out


def _week(lg: League, week: int | None) -> int:
    week = week or lg.current_week
    if not 1 <= week <= 18:
        raise ValueError("Invalid week number. Must be between 1 and 18")
    return week


def lineup(league_id: int, team_id: int, week: int | None, year: int) -> dict:
    lg = _league(league_id, year)
    team = _get_team(lg, team_id)
    week = _week(lg, week)
    for m in lg.box_scores(week):
        for side in ("home", "away"):
            t = getattr(m, f"{side}_team")
            if t and t.team_id == team_id:
                other = "away" if side == "home" else "home"
                opp = getattr(m, f"{other}_team")
                players = [
                    {
                        "slot": bp.slot_position,
                        "name": bp.name,
                        "position": bp.position,
                        "proTeam": bp.proTeam,
                        "opponent": bp.pro_opponent,
                        "points": bp.points,
                        "projected_points": bp.projected_points,
                        "injuryStatus": bp.injuryStatus,
                        "on_bye": bp.on_bye_week,
                    }
                    for bp in getattr(m, f"{side}_lineup")
                ]
                return {
                    "team_name": team.team_name,
                    "week": week,
                    "score": getattr(m, f"{side}_score"),
                    "opponent": opp.team_name if opp else "BYE",
                    "opponent_score": getattr(m, f"{other}_score") if opp else 0,
                    "lineup": players,
                }
    raise ValueError(f"Team {team_id} has no matchup in week {week}")


def free_agents(league_id: int, position: str | None, size: int, week: int | None, year: int) -> list:
    lg = _league(league_id, year)
    week = _week(lg, week)
    size = max(1, min(size, 50))
    out = []
    for p in lg.free_agents(week=week, size=size, position=position or None):
        wk = (p.stats or {}).get(week, {})
        out.append({
            "name": p.name,
            "position": p.position,
            "proTeam": p.proTeam,
            "percent_owned": p.percent_owned,
            "percent_started": p.percent_started,
            "season_points": p.total_points,
            "season_projected": p.projected_total_points,
            "week_points": wk.get("points"),
            "week_projected": wk.get("projected_points"),
            "injuryStatus": p.injuryStatus,
        })
    return out


def _roster_names(league_id: int, team_id: int, week: int | None, year: int) -> list:
    return [(p["name"], p["slot"], p["position"]) for p in lineup(league_id, team_id, week, year)["lineup"]]


async def injury_report(league_id: int, team_id: int, week: int | None, year: int) -> str:
    try:
        roster = await asyncio.to_thread(_roster_names, league_id, team_id, week, year)
        by_name = await injuries.load()
    except ValueError as e:
        return str(e)
    except Exception as e:
        log.exception("injury report failed")
        return PRIVATE_HINT if "401" in str(e) or "Private" in str(e) else f"Injury lookup error: {e}"
    rows = [{"slot": slot, "position": pos, **injuries.lookup(by_name, name)}
            for name, slot, pos in roster if pos != "D/ST"]
    return json.dumps({"note": INJURY_NOTE, "players": rows}, default=str)


def register(mcp) -> None:
    year0 = current_year()

    @mcp.tool()
    async def espn_league_info(league_id: int, year: int = year0) -> str:
        """Basic info for an ESPN fantasy football league (name, week, teams with team_ids, scoring).

        Args:
            league_id: ESPN league ID
            year: Season year (defaults to the current season)
        """
        return await _run(league_info)(league_id, year)

    @mcp.tool()
    async def espn_team_roster(league_id: int, team_id: int, year: int = year0) -> str:
        """A team's current roster with points, projections and injury status.

        Args:
            league_id: ESPN league ID
            team_id: Team ID within the league (from espn_league_info)
            year: Season year (defaults to the current season)
        """
        return await _run(team_roster)(league_id, team_id, year)

    @mcp.tool()
    async def espn_team_info(league_id: int, team_id: int, year: int = year0) -> str:
        """A team's record, points, acquisitions/drops/trades and playoff odds.

        Args:
            league_id: ESPN league ID
            team_id: Team ID within the league
            year: Season year (defaults to the current season)
        """
        return await _run(team_info)(league_id, team_id, year)

    @mcp.tool()
    async def espn_player_stats(league_id: int, player_name: str, year: int = year0) -> str:
        """Stats for a rostered player, found by (partial) name.

        Args:
            league_id: ESPN league ID
            player_name: Full or partial player name
            year: Season year (defaults to the current season)
        """
        return await _run(player_stats)(league_id, player_name, year)

    @mcp.tool()
    async def espn_league_standings(league_id: int, year: int = year0) -> str:
        """Standings sorted by wins, then points for.

        Args:
            league_id: ESPN league ID
            year: Season year (defaults to the current season)
        """
        return await _run(league_standings)(league_id, year)

    @mcp.tool()
    async def espn_matchups(league_id: int, week: int | None = None, year: int = year0) -> str:
        """Matchups and scores for a week.

        Args:
            league_id: ESPN league ID
            week: Week number (defaults to the current week)
            year: Season year (defaults to the current season)
        """
        return await _run(matchup_info)(league_id, week, year)

    @mcp.tool()
    async def espn_lineup(league_id: int, team_id: int, week: int | None = None, year: int = year0) -> str:
        """A team's lineup for a week: starters and bench with slot, opponent, projection and injury status.
        Use for start/sit decisions. Slots 'BE' and 'IR' are bench and injured reserve.

        Args:
            league_id: ESPN league ID
            team_id: Team ID within the league (from espn_league_info)
            week: Week number (defaults to the current week)
            year: Season year (defaults to the current season)
        """
        return await _run(lineup)(league_id, team_id, week, year)

    @mcp.tool()
    async def espn_free_agents(league_id: int, position: str | None = None, size: int = 15,
                               week: int | None = None, year: int = year0) -> str:
        """Top available free agents, ranked by ESPN, with ownership and projections. Use for waiver pickups.

        Args:
            league_id: ESPN league ID
            position: QB, RB, WR, TE, D/ST or K (omit for all positions)
            size: How many players to return (max 50)
            week: Week for projections (defaults to the current week)
            year: Season year (defaults to the current season)
        """
        return await _run(free_agents)(league_id, position, size, week, year)

    @mcp.tool()
    async def espn_injury_report(league_id: int, team_id: int, week: int | None = None, year: int = year0) -> str:
        """Injury check for every player on a team's roster: ESPN designation, body part, expected return date
        and latest news with its date. Call this BEFORE any start/sit, waiver or lineup recommendation.
        There is no official play probability; do not invent percentages.

        Args:
            league_id: ESPN league ID
            team_id: Team ID within the league
            week: Week number (defaults to the current week)
            year: Season year (defaults to the current season)
        """
        return await injury_report(league_id, team_id, week, year)

    @mcp.tool()
    async def espn_player_injury(player_names: list[str]) -> str:
        """Injury status and latest news for specific players by name (e.g. free agents you are considering).

        Args:
            player_names: Full player names
        """
        try:
            by_name = await injuries.load()
        except Exception as e:
            return f"Injury lookup error: {e}"
        return json.dumps({"note": INJURY_NOTE, "players": [injuries.lookup(by_name, n) for n in player_names]},
                          default=str)
