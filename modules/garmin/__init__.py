"""Garmin Connect module: register(mcp) adds the garmin_* tools (read-only)."""
import asyncio
import datetime as dt
import json
import logging
from zoneinfo import ZoneInfo

import config
from . import shape
from .client import GarminError, GarminSession

log = logging.getLogger("garmin")

MAX_RANGE_DAYS = 92
session = GarminSession()


def today() -> dt.date:
    return dt.datetime.now(ZoneInfo(config.GARMIN_TZ)).date()


def _date(s: str | None, default: dt.date) -> dt.date:
    if not s:
        return default
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise ValueError(f"Bad date {s!r}; use YYYY-MM-DD")


def _range(start: str | None, end: str | None, default_days: int) -> tuple[dt.date, dt.date]:
    e = _date(end, today())
    s = _date(start, e - dt.timedelta(days=default_days - 1))
    if s > e:
        raise ValueError("start_date is after end_date")
    if (e - s).days + 1 > MAX_RANGE_DAYS:
        raise ValueError(f"Range too long; max {MAX_RANGE_DAYS} days")
    return s, e


def _call(method: str, *args):
    """Cached Garmin call; ranges that end before today are cached longer."""
    dates = [a for a in args if isinstance(a, str) and len(a) == 10 and a[4] == "-"]
    past = bool(dates) and max(dates) < today().isoformat()
    return session.call(method, *args, past_only=past)


def _optional(method: str, *args):
    """For secondary data: a failure here shouldn't sink the whole tool."""
    try:
        return _call(method, *args)
    except GarminError as e:
        log.warning("garmin %s failed: %s", method, e)
        return None


def _out(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str)


def _run(fn):
    """Run blocking garmin work off the event loop; turn failures into readable messages."""
    async def wrapper(*args, **kwargs) -> str:
        try:
            return _out(await asyncio.to_thread(fn, *args, **kwargs))
        except (GarminError, ValueError) as e:
            return f"Garmin: {e}"
        except (KeyError, TypeError, AttributeError, IndexError) as e:
            log.exception("garmin shape error")
            return (f"Garmin returned data in an unexpected shape ({type(e).__name__}: {e}). Garmin may have "
                    "changed this endpoint; try `uv add garminconnect --upgrade`.")
        except Exception as e:
            log.exception("garmin call failed")
            return f"Garmin error: {e}"
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


# ---------- tool bodies (sync; run in a thread) ----------
def recent_activities(days: int) -> dict:
    days = max(1, min(days, MAX_RANGE_DAYS))
    e = today()
    acts = _call("get_activities_by_date", (e - dt.timedelta(days=days - 1)).isoformat(), e.isoformat()) or []
    return {"days": days, "count": len(acts),
            "units": "duration_min, distance_mi, hr=bpm, te=training effect 0-5",
            "activities": [shape.activity_row(a) for a in acts]}


def activity_detail(activity_id: int) -> dict:
    aid = str(activity_id)
    summary = _call("get_activity", aid)
    type_key = (summary.get("activityTypeDTO") or {}).get("typeKey") or ""
    zones = _optional("get_activity_hr_in_timezones", aid)
    if "strength" in type_key:
        sets, splits = _optional("get_activity_exercise_sets", aid) or {}, None
    else:
        sets, splits = None, _optional("get_activity_splits", aid)
    return shape.activity_detail(summary, splits, zones, sets)


def daily_summary(date: str | None) -> dict:
    d = _date(date, today()).isoformat()
    return shape.daily_summary(_call("get_user_summary", d) or {})


def sleep(start_date: str | None, end_date: str | None) -> dict:
    s, e = _range(start_date, end_date, 7)
    rows = _call("get_sleep_daily", s.isoformat(), e.isoformat()) or []
    nights = [shape.sleep_stat_row(x) for x in rows]
    nights = [n for n in nights if n.get("hours")]
    return {"nights": nights, "avg_hours": shape.avg((n.get("hours") for n in nights), 1),
            "avg_score": shape.avg(n.get("score") for n in nights),
            "units": "hours, stage minutes, score 0-100, bed/wake local time"}


def hrv(start_date: str | None, end_date: str | None) -> dict:
    s, e = _range(start_date, end_date, 7)
    nights = shape.hrv_nights(_call("get_hrv_data_range", s.isoformat(), e.isoformat()))
    return {"nights": nights, "avg_ms": shape.avg(n.get("night_avg_ms") for n in nights),
            "units": "overnight HRV (RMSSD) in ms; status is Garmin's vs your baseline"}


def training_status() -> dict:
    d = today().isoformat()
    out = shape.training_status(_call("get_training_status", d), _optional("get_training_readiness", d))
    out["as_of"] = d
    return out


def body_composition(start_date: str | None, end_date: str | None) -> dict:
    s, e = _range(start_date, end_date, 30)
    raw = _call("get_body_composition", s.isoformat(), e.isoformat()) or {}
    rows = shape.body_comp(raw)
    w = [x["weight_lb"] for x in rows if x.get("weight_lb")]
    return shape.compact({
        "weigh_ins": rows,
        "change_lb": shape.r(w[-1] - w[0], 1) if len(w) > 1 else None,
        "sources": sorted({x.get("sourceType") for x in raw.get("dateWeightList") or [] if x.get("sourceType")}),
        "units": "lb, %. Scale body fat/muscle swing day to day with hydration; read multi-week trends, not single days",
    })


def weekly_overview(weeks: int) -> dict:
    weeks = max(1, min(weeks, 12))
    t = today()
    mondays = [shape.week_start(t) - dt.timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    s, e = mondays[0].isoformat(), t.isoformat()
    acts = _call("get_activities_by_date", s, e) or []
    sleep_rows = [shape.sleep_stat_row(x) for x in (_optional("get_sleep_daily", s, e) or [])]
    hrv_rows = shape.hrv_nights(_optional("get_hrv_data_range", s, e))
    rhr = _optional("get_rhr_daily", s, e) or []
    weights = shape.body_comp(_optional("get_body_composition", s, e))
    steps = _optional("get_daily_steps", s, e) or []
    intensity = _optional("get_weekly_intensity_minutes", s, e) or []
    return shape.weekly_overview(mondays, t, acts, sleep_rows, hrv_rows, rhr, weights, steps, intensity)


def register(mcp) -> None:
    @mcp.tool()
    async def garmin_weekly_overview(weeks: int = 4) -> str:
        """Main Garmin tool: compact weekly rollup (Mon-Sun weeks, current week partial) of training volume
        by activity type, training load, avg sleep, avg HRV, resting HR, weight and avg daily steps, plus
        first-to-last-week trends. Start here for fitness/health questions, then drill in with other garmin_* tools.

        Args:
            weeks: Number of weeks including the current one (1-12, default 4)
        """
        return await _run(weekly_overview)(weeks)

    @mcp.tool()
    async def garmin_recent_activities(days: int = 14) -> str:
        """Recent workouts (lifting, Peloton/indoor cycling, tennis, etc.): type, date, duration, distance,
        avg/max HR, calories, training effect, load. Use an activity id with garmin_activity_detail.

        Args:
            days: How many days back, including today (1-92, default 14)
        """
        return await _run(recent_activities)(days)

    @mcp.tool()
    async def garmin_activity_detail(activity_id: int) -> str:
        """One activity in depth: HR time in zones, plus strength sets (exercise, reps, weight) for lifting
        or laps/splits for cardio.

        Args:
            activity_id: id from garmin_recent_activities
        """
        return await _run(activity_detail)(activity_id)

    @mcp.tool()
    async def garmin_daily_summary(date: str | None = None) -> str:
        """One day's totals: steps, resting HR, stress, Body Battery, intensity minutes, calories.

        Args:
            date: YYYY-MM-DD (defaults to today, Mountain time)
        """
        return await _run(daily_summary)(date)

    @mcp.tool()
    async def garmin_sleep(start_date: str | None = None, end_date: str | None = None) -> str:
        """Nightly sleep: duration, deep/light/REM/awake minutes, sleep score, bed/wake time.

        Args:
            start_date: YYYY-MM-DD (defaults to 7 days before end_date)
            end_date: YYYY-MM-DD (defaults to today)
        """
        return await _run(sleep)(start_date, end_date)

    @mcp.tool()
    async def garmin_hrv(start_date: str | None = None, end_date: str | None = None) -> str:
        """Nightly HRV average, 7-day average, baseline range and Garmin HRV status.

        Args:
            start_date: YYYY-MM-DD (defaults to 7 days before end_date)
            end_date: YYYY-MM-DD (defaults to today)
        """
        return await _run(hrv)(start_date, end_date)

    @mcp.tool()
    async def garmin_training_status() -> str:
        """Current training status, acute/chronic load and ratio, 4-week load focus vs targets, VO2 max,
        training readiness and recovery time."""
        return await _run(training_status)()

    @mcp.tool()
    async def garmin_body_composition(start_date: str | None = None, end_date: str | None = None) -> str:
        """Weigh-ins (Withings scale via Garmin): weight, body fat %, muscle mass, bone mass, water %, BMI.

        Args:
            start_date: YYYY-MM-DD (defaults to 30 days before end_date)
            end_date: YYYY-MM-DD (defaults to today)
        """
        return await _run(body_composition)(start_date, end_date)

    @mcp.tool()
    async def garmin_auth_status() -> str:
        """Whether the server has a working Garmin session, saved tokens, and password fallback."""
        return _out(session.auth_status())
