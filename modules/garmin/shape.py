"""Turn raw Garmin payloads into compact, imperial-unit dicts. Pure functions (no I/O) so they're testable."""
import datetime as dt
import re
from collections import defaultdict
from statistics import mean
from typing import Any, Iterable

G_PER_LB = 453.59237
M_PER_MI = 1609.344
FT_PER_M = 3.28084

# Garmin typeKey -> short label (anything else passes through)
TYPE_LABELS = {
    "strength_training": "strength",
    "indoor_cycling": "cycling_indoor",
    "virtual_ride": "cycling_virtual",
    "road_biking": "cycling",
    "cycling": "cycling",
    "tennis": "tennis",
    "tennis_v2": "tennis",
    "running": "running",
    "treadmill_running": "running_treadmill",
    "walking": "walking",
    "hiking": "hiking",
    "yoga": "yoga",
    "hiit": "hiit",
}
PACE_TYPES = ("running", "walking", "hiking")


def r(x: Any, nd: int = 0):
    if x is None:
        return None
    try:
        v = round(float(x), nd)
    except (TypeError, ValueError):
        return None
    return int(v) if nd == 0 else v


def lb(grams):
    return r(grams / G_PER_LB, 1) if grams is not None else None


def mi(meters):
    return r(meters / M_PER_MI, 2) if meters else None


def mins(seconds):
    return r(seconds / 60, 0) if seconds is not None else None


def hrs(seconds):
    return r(seconds / 3600, 2) if seconds is not None else None


def avg(vals: Iterable, nd: int = 0):
    vals = [v for v in vals if v is not None]
    return r(mean(vals), nd) if vals else None


def compact(d: dict) -> dict:
    """Drop None/empty values so output stays tight."""
    return {k: v for k, v in d.items() if v is not None and v != [] and v != {}}


def type_label(type_key: str | None) -> str:
    return TYPE_LABELS.get(type_key or "", type_key or "other")


def mph(meters_per_sec):
    return r(meters_per_sec * 3600 / M_PER_MI, 1) if meters_per_sec else None


def phrase(p):
    """RECOVERY_1 -> 'recovery', AEROBIC_HIGH_SHORTAGE -> 'aerobic high shortage'."""
    if not p:
        return None
    return re.sub(r"_\d+$", "", p).replace("_", " ").lower()


def pace_min_per_mi(meters_per_sec):
    if not meters_per_sec:
        return None
    secs = M_PER_MI / meters_per_sec
    return f"{int(secs // 60)}:{int(secs % 60):02d}"


# ---------- activities ----------
def activity_row(a: dict) -> dict:
    t = type_label((a.get("activityType") or {}).get("typeKey"))
    row = {
        "id": a.get("activityId"),
        "date": (a.get("startTimeLocal") or "")[:16],
        "type": t,
        "name": a.get("activityName"),
        "duration_min": mins(a.get("duration")),
        "distance_mi": mi(a.get("distance")),
        "avg_hr": r(a.get("averageHR")),
        "max_hr": r(a.get("maxHR")),
        "calories": r(a.get("calories")),
        "aerobic_te": r(a.get("aerobicTrainingEffect"), 1),
        "anaerobic_te": r(a.get("anaerobicTrainingEffect"), 1),
        "te_label": a.get("trainingEffectLabel"),
        "load": r(a.get("activityTrainingLoad")),
        "reps": a.get("totalReps") or None,
    }
    if row["reps"]:
        row["sets"] = a.get("activeSets") or a.get("totalSets")
    if t.startswith(PACE_TYPES):
        row["pace_min_mi"] = pace_min_per_mi(a.get("averageSpeed"))
    elif t.startswith("cycling"):
        row["avg_mph"] = mph(a.get("averageSpeed"))
    return compact(row)


def hr_zones(zones: list | None) -> list:
    out = []
    for z in zones or []:
        secs = z.get("secsInZone")
        if secs is None:
            continue
        out.append({"zone": z.get("zoneNumber"), "from_bpm": r(z.get("zoneLowBoundary")), "min": r(secs / 60, 1)})
    return out


def laps(splits: dict | None, cycling: bool = False) -> list:
    out = []
    for i, lap in enumerate((splits or {}).get("lapDTOs") or [], 1):
        out.append(compact({
            "lap": i,
            "min": r((lap.get("duration") or 0) / 60, 1),
            "mi": mi(lap.get("distance")),
            "avg_hr": r(lap.get("averageHR")),
            "max_hr": r(lap.get("maxHR")),
            "pace_min_mi": pace_min_per_mi(lap.get("averageSpeed")) if lap.get("distance") and not cycling else None,
            "mph": mph(lap.get("averageSpeed")) if cycling else None,
        }))
    return out


def exercise_sets(payload: dict | None) -> list:
    """Strength sets: exercise, reps, weight (lb). Rest sets are dropped."""
    out = []
    for s in (payload or {}).get("exerciseSets") or []:
        if s.get("setType") != "ACTIVE":
            continue
        ex = (s.get("exercises") or [{}])[0]
        name = ex.get("name") or ex.get("category") or "UNKNOWN"
        if name == "UNKNOWN" and not s.get("repetitionCount"):
            continue  # whole-workout placeholder when no sets were logged on the watch
        out.append(compact({
            "exercise": name.replace("_", " ").lower(),
            "reps": s.get("repetitionCount"),
            "weight_lb": lb(s.get("weight")) if s.get("weight") else None,
            "sec": r(s.get("duration")),
        }))
    return out


def activity_detail(summary: dict, splits: dict | None, zones: list | None, sets: dict | None) -> dict:
    s = summary.get("summaryDTO") or {}
    t = type_label((summary.get("activityTypeDTO") or {}).get("typeKey"))
    out = {
        "id": summary.get("activityId"),
        "name": summary.get("activityName"),
        "type": t,
        "date": (s.get("startTimeLocal") or "")[:16].replace("T", " "),
        "duration_min": mins(s.get("duration")),
        "moving_min": mins(s.get("movingDuration")),
        "distance_mi": mi(s.get("distance")),
        "avg_hr": r(s.get("averageHR")),
        "max_hr": r(s.get("maxHR")),
        "calories": r(s.get("calories")),
        "aerobic_te": r(s.get("trainingEffect"), 1),
        "anaerobic_te": r(s.get("anaerobicTrainingEffect"), 1),
        "te_label": s.get("trainingEffectLabel"),
        "load": r(s.get("activityTrainingLoad")),
        "elev_gain_ft": r((s.get("elevationGain") or 0) * FT_PER_M) or None,
        "intensity_min": compact({"moderate": s.get("moderateIntensityMinutes") or None,
                                  "vigorous": s.get("vigorousIntensityMinutes") or None}),
        "body_battery_change": s.get("differenceBodyBattery"),
        "avg_power_w": r(s.get("averagePower")),
        "hr_zones": hr_zones(zones),
    }
    if sets is not None:
        out["sets"] = exercise_sets(sets) or "no sets logged on the watch for this workout"
    else:
        if t.startswith("cycling"):
            out["avg_mph"] = mph(s.get("averageSpeed"))
        lap_rows = laps(splits, cycling=t.startswith("cycling"))
        if len(lap_rows) > 1:
            out["laps"] = lap_rows
    return compact(out)


# ---------- daily ----------
def daily_summary(u: dict) -> dict:
    return compact({
        "date": u.get("calendarDate"),
        "steps": u.get("totalSteps"),
        "step_goal": u.get("dailyStepGoal"),
        "distance_mi": mi(u.get("totalDistanceMeters")),
        "floors": r(u.get("floorsAscended")),
        "resting_hr": u.get("restingHeartRate"),
        "resting_hr_7d_avg": u.get("lastSevenDaysAvgRestingHeartRate"),
        "stress_avg": u.get("averageStressLevel"),
        "stress_max": u.get("maxStressLevel"),
        "body_battery": compact({
            "high": u.get("bodyBatteryHighestValue"),
            "low": u.get("bodyBatteryLowestValue"),
            "now": u.get("bodyBatteryMostRecentValue"),
            "charged": u.get("bodyBatteryChargedValue"),
            "drained": u.get("bodyBatteryDrainedValue"),
        }),
        "intensity_min": compact({
            "moderate": u.get("moderateIntensityMinutes"),
            "vigorous": u.get("vigorousIntensityMinutes"),
            "weighted": (u.get("moderateIntensityMinutes") or 0) + 2 * (u.get("vigorousIntensityMinutes") or 0),
            "weekly_goal": u.get("intensityMinutesGoal"),
        }),
        "calories": compact({"total": r(u.get("totalKilocalories")), "active": r(u.get("activeKilocalories"))}),
    })


def sleep_night(d: dict) -> dict:
    """One night from get_sleep_data()['dailySleepDTO'] (+ top-level extras)."""
    s = d.get("dailySleepDTO") or {}
    scores = s.get("sleepScores") or {}
    overall = scores.get("overall") or {}
    return compact({
        "date": s.get("calendarDate"),
        "hours": hrs(s.get("sleepTimeSeconds")),
        "deep_min": mins(s.get("deepSleepSeconds")),
        "light_min": mins(s.get("lightSleepSeconds")),
        "rem_min": mins(s.get("remSleepSeconds")),
        "awake_min": mins(s.get("awakeSleepSeconds")),
        "score": overall.get("value"),
        "quality": overall.get("qualifierKey"),
        "bed": _clock(s.get("sleepStartTimestampLocal")),
        "wake": _clock(s.get("sleepEndTimestampLocal")),
        "avg_hrv_ms": r(d.get("avgOvernightHrv")),
        "resting_hr": d.get("restingHeartRate"),
        "avg_resp": r(s.get("averageRespirationValue"), 1),
    })


def _clock(ms):
    if not ms:
        return None
    # *TimestampLocal is local wall-clock time encoded as if it were UTC
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%H:%M")


def hrv_nights(payload: dict | None) -> list:
    out = []
    for h in (payload or {}).get("hrvSummaries") or []:
        b = h.get("baseline") or {}
        out.append(compact({
            "date": h.get("calendarDate"),
            "night_avg_ms": h.get("lastNightAvg"),
            "night_high_5min_ms": h.get("lastNight5MinHigh"),
            "weekly_avg_ms": h.get("weeklyAvg"),
            "status": h.get("status"),
            "baseline_ms": f"{b['balancedLow']}-{b['balancedUpper']}" if b.get("balancedLow") else None,
        }))
    return out


def _first_device_value(m: dict | None) -> dict:
    """Garmin keys some training data by deviceId; take the primary (or only) device."""
    m = m or {}
    for v in m.values():
        if isinstance(v, dict) and v.get("primaryTrainingDevice", True):
            return v
    return next(iter(m.values()), {}) if m else {}


def training_status(ts: dict | None, readiness: list | None) -> dict:
    ts = ts or {}
    vo2 = ((ts.get("mostRecentVO2Max") or {}).get("generic")) or {}
    status = _first_device_value((ts.get("mostRecentTrainingStatus") or {}).get("latestTrainingStatusData"))
    acute = status.get("acuteTrainingLoadDTO") or {}
    bal = _first_device_value((ts.get("mostRecentTrainingLoadBalance") or {}).get("metricsTrainingLoadBalanceDTOMap"))
    rd = max(readiness, key=lambda x: x.get("timestamp") or "") if readiness else {}

    def band(val, lo, hi):
        return compact({"load": r(val), "target": f"{r(lo)}-{r(hi)}" if lo is not None and hi is not None else None})

    return compact({
        "status": phrase(status.get("trainingStatusFeedbackPhrase")),
        "vo2max": r(vo2.get("vo2MaxPreciseValue"), 1) or vo2.get("vo2MaxValue"),
        "vo2max_date": vo2.get("calendarDate"),
        "acute_load": r(acute.get("dailyTrainingLoadAcute")),
        "chronic_load": r(acute.get("dailyTrainingLoadChronic")),
        "acwr": r(acute.get("dailyAcuteChronicWorkloadRatio"), 1),
        "acwr_status": acute.get("acwrStatus"),
        "acute_target": f"{r(acute['minTrainingLoadChronic'])}-{r(acute['maxTrainingLoadChronic'])}"
        if acute.get("minTrainingLoadChronic") is not None else None,
        "load_focus_4wk": compact({
            "anaerobic": band(bal.get("monthlyLoadAnaerobic"), bal.get("monthlyLoadAnaerobicTargetMin"), bal.get("monthlyLoadAnaerobicTargetMax")),
            "high_aerobic": band(bal.get("monthlyLoadAerobicHigh"), bal.get("monthlyLoadAerobicHighTargetMin"), bal.get("monthlyLoadAerobicHighTargetMax")),
            "low_aerobic": band(bal.get("monthlyLoadAerobicLow"), bal.get("monthlyLoadAerobicLowTargetMin"), bal.get("monthlyLoadAerobicLowTargetMax")),
            "feedback": phrase(bal.get("trainingBalanceFeedbackPhrase")),
        }),
        "readiness": compact({
            "score": rd.get("score"),
            "level": rd.get("level"),
            "recovery_hours": r(rd["recoveryTime"] / 60, 1) if rd.get("recoveryTime") is not None else None,
            "feedback": phrase(rd.get("feedbackShort")),
        }),
    })


def body_comp(payload: dict | None) -> list:
    rows = []
    for w in (payload or {}).get("dateWeightList") or []:
        rows.append(compact({
            "date": w.get("calendarDate"),
            "weight_lb": lb(w.get("weight")),
            "body_fat_pct": r(w.get("bodyFat"), 1),
            "muscle_mass_lb": lb(w.get("muscleMass")),
            "bone_mass_lb": lb(w.get("boneMass")),
            "body_water_pct": r(w.get("bodyWater"), 1),
            "bmi": r(w.get("bmi"), 1),
        }))
    rows.sort(key=lambda x: x.get("date") or "")
    return rows


# ---------- weekly ----------
def week_start(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())  # Monday


def weekly_overview(weeks: list[dt.date], today: dt.date, activities: list, sleep: list, hrv: list,
                    rhr: list, weights: list, steps: list, intensity: list | None = None) -> dict:
    """weeks: Monday dates oldest->newest. Inputs are the already-shaped/raw daily lists described below.

    activities: raw activity dicts; sleep: [{date, hours, score}]; hrv: hrv_nights(); rhr: [{calendarDate, value}];
    weights: body_comp(); steps: [{calendarDate, totalSteps}].
    """
    def wk(date_str):
        try:
            return week_start(dt.date.fromisoformat(date_str[:10]))
        except (TypeError, ValueError):
            return None

    by = defaultdict(lambda: defaultdict(list))
    for a in activities:
        by[wk(a.get("startTimeLocal"))]["act"].append(a)
    for s in sleep:
        by[wk(s.get("date"))]["sleep"].append(s)
    for h in hrv:
        by[wk(h.get("date"))]["hrv"].append(h.get("night_avg_ms"))
    for x in rhr:
        by[wk(x.get("calendarDate"))]["rhr"].append(x.get("value"))
    for w in weights:
        by[wk(w.get("date"))]["wt"].append(w.get("weight_lb"))
    for s in steps:
        if s.get("totalSteps") is not None and s.get("calendarDate", "") < today.isoformat():  # today is incomplete
            by[wk(s.get("calendarDate"))]["steps"].append(s.get("totalSteps"))

    im = {}
    for x in intensity or []:
        k = wk(x.get("calendarDate"))
        if k:
            im[k] = (x.get("moderateValue") or 0) + 2 * (x.get("vigorousValue") or 0)

    rows = []
    for w in weeks:
        b = by.get(w, {})
        training = defaultdict(lambda: {"n": 0, "min": 0.0, "load": 0.0})
        for a in b.get("act", []):
            t = training[type_label((a.get("activityType") or {}).get("typeKey"))]
            t["n"] += 1
            t["min"] += (a.get("duration") or 0) / 60
            t["load"] += a.get("activityTrainingLoad") or 0
        total_min = sum(t["min"] for t in training.values())
        sleeps = b.get("sleep", [])
        days = min(7, (today - w).days + 1)
        rows.append(compact({
            "week": w.isoformat(),
            "partial_days": days if days < 7 else None,
            "workouts": sum(t["n"] for t in training.values()),
            "train_hr": r(total_min / 60, 1),
            "load": r(sum(t["load"] for t in training.values())) or None,
            "by_type": {k: f"{v['n']}x {r(v['min'])}m" for k, v in sorted(training.items(), key=lambda kv: -kv[1]["min"])},
            "sleep_h": avg((s.get("hours") for s in sleeps), 1),
            "sleep_score": avg(s.get("score") for s in sleeps),
            "hrv_ms": avg(b.get("hrv", [])),
            "rhr": avg(b.get("rhr", []), 1),
            "weight_lb": avg(b.get("wt", []), 1),
            "steps_avg": avg(b.get("steps", [])),
            "intensity_min": im.get(w),
        }))

    def trend(key):
        vals = [(row["week"], row[key]) for row in rows if row.get(key) is not None and not row.get("partial_days")]
        if len(vals) < 2:
            return None
        return r(vals[-1][1] - vals[0][1], 1)

    return {
        "weeks": rows,
        "trend_complete_weeks": compact({
            "rhr": trend("rhr"), "hrv_ms": trend("hrv_ms"), "weight_lb": trend("weight_lb"),
            "sleep_h": trend("sleep_h"), "steps_avg": trend("steps_avg"),
        }),
        "units": ("train_hr=hours, load=Garmin training load, sleep_h=avg nightly hours, rhr=bpm, "
                  "by_type=count x minutes, intensity_min=moderate+2x vigorous (goal 150/wk)"),
    }


def sleep_stat_row(row: dict) -> dict:
    """One night from get_sleep_daily() (sleep-service/stats range endpoint)."""
    v = row.get("values") or {}
    return compact({
        "date": row.get("calendarDate"),
        "hours": hrs(v.get("totalSleepTimeInSeconds")),
        "deep_min": mins(v.get("deepTime")),
        "light_min": mins(v.get("lightTime")),
        "rem_min": mins(v.get("remTime")),
        "awake_min": mins(v.get("awakeTime")),
        "score": v.get("sleepScore") if v.get("sleepScore") is not None else v.get("sleepScoreValue"),
        "quality": v.get("sleepScoreQuality"),
        "avg_hrv_ms": r(v.get("avgOvernightHrv")),
        "resting_hr": v.get("restingHeartRate"),
        "hrv_status": v.get("hrvStatus"),
        "body_battery_gain": v.get("bodyBatteryChange"),
        "spo2_pct": r(v.get("spO2")),
        "resp_brpm": r(v.get("respiration"), 1),
        "need_h": r(v["sleepNeed"] / 60, 1) if v.get("sleepNeed") else None,
        "bed": _clock_iso(v.get("localSleepStartTimeInMillis") or v.get("sleepStartTimeLocal")),
        "wake": _clock_iso(v.get("localSleepEndTimeInMillis") or v.get("sleepEndTimeLocal")),
    })


def _clock_iso(x):
    if isinstance(x, (int, float)):
        return _clock(x)
    if isinstance(x, str) and len(x) >= 16:
        return x[11:16]
    return None
