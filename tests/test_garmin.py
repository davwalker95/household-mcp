import datetime as dt
import json

import pytest
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

import config
from modules import garmin
from modules.garmin import client as gc
from modules.garmin import shape
from modules.garmin.client import GarminError, GarminSession


@pytest.fixture(autouse=True)
def tmp_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GARMIN_TOKEN_DIR", tmp_path / "garmin")
    monkeypatch.setattr(config, "GARMIN_EMAIL", "")
    monkeypatch.setattr(config, "GARMIN_PASSWORD", "")
    monkeypatch.setattr(gc, "MIN_INTERVAL", 0)


class FakeGarmin:
    def __init__(self, email=None, password=None, prompt_mfa=None, login_exc=None, **kw):
        self.prompt_mfa, self.login_exc, self.calls = prompt_mfa, login_exc, []

    def login(self, tokenstore):
        if self.login_exc == "mfa":
            self.prompt_mfa()
        elif self.login_exc:
            raise self.login_exc

    def get_user_summary(self, d):
        self.calls.append(d)
        return {"totalSteps": 1000}


def factory(**kw):
    made = []

    def f(*a, **k):
        g = FakeGarmin(*a, **k, **kw)
        made.append(g)
        return g
    f.made = made
    return f


def test_call_caches_and_logs_in_once():
    f = factory()
    s = GarminSession(f)
    assert s.call("get_user_summary", "2026-10-18") == {"totalSteps": 1000}
    s.call("get_user_summary", "2026-10-18")
    assert len(f.made) == 1 and f.made[0].calls == ["2026-10-18"]


def test_mfa_needed_on_server_gives_relogin_hint_and_cooldown():
    s = GarminSession(factory(login_exc="mfa"))
    with pytest.raises(GarminError, match="garmin_login.py"):
        s.call("get_user_summary", "2026-10-18")
    with pytest.raises(GarminError, match="retry in"):
        s.call("get_user_summary", "2026-10-18")


def test_missing_credentials_message():
    s = GarminSession(factory(login_exc=GarminConnectAuthenticationError("Username and password are required")))
    with pytest.raises(GarminError, match="No saved Garmin tokens"):
        s.call("get_user_summary", "2026-10-18")


def test_429_pauses_calls():
    f = factory()
    s = GarminSession(f)
    s.call("get_user_summary", "2026-10-01")
    f.made[0].get_user_summary = lambda d: (_ for _ in ()).throw(GarminConnectTooManyRequestsError("429"))
    with pytest.raises(GarminError, match="429"):
        s.call("get_user_summary", "2026-10-02")
    with pytest.raises(GarminError, match="retry in"):
        s.call("get_user_summary", "2026-10-03")


def test_endpoint_change_message_and_session_reset_on_auth_error():
    f = factory()
    s = GarminSession(f)
    s.call("get_user_summary", "2026-10-01")

    def gone(d):
        e = GarminConnectConnectionError("nope")
        e.response = type("R", (), {"status_code": 404})()
        raise e
    f.made[0].get_user_summary = gone
    with pytest.raises(GarminError, match="changed this API"):
        s.call("get_user_summary", "2026-10-02")
    f.made[0].get_user_summary = lambda d: (_ for _ in ()).throw(GarminConnectAuthenticationError("expired"))
    with pytest.raises(GarminError, match="expired"):
        s.call("get_user_summary", "2026-10-03")
    assert s._api is None


def test_activity_row_units():
    row = shape.activity_row({
        "activityId": 1, "startTimeLocal": "2026-10-18 07:05:00", "activityType": {"typeKey": "running"},
        "duration": 1800.4, "distance": 5000, "averageHR": 151.6, "maxHR": 170, "calories": 400.2,
        "aerobicTrainingEffect": 3.14, "averageSpeed": 2.778, "totalReps": None})
    assert row["distance_mi"] == 3.11 and row["duration_min"] == 30 and row["avg_hr"] == 152
    assert row["pace_min_mi"] == "9:39" and row["aerobic_te"] == 3.1 and "reps" not in row


def test_strength_sets_drop_rest_and_convert_weight():
    sets = shape.exercise_sets({"exerciseSets": [
        {"setType": "ACTIVE", "repetitionCount": 8, "weight": 61234.9, "duration": 40,
         "exercises": [{"category": "BENCH_PRESS", "name": "BARBELL_BENCH_PRESS"}]},
        {"setType": "REST", "duration": 90}]})
    assert sets == [{"exercise": "barbell bench press", "reps": 8, "weight_lb": 135.0, "sec": 40}]


def test_body_comp_converts_grams():
    rows = shape.body_comp({"dateWeightList": [
        {"calendarDate": "2026-10-02", "weight": 81646.6, "bodyFat": 18.234, "muscleMass": 36287.4},
        {"calendarDate": "2026-10-01", "weight": 82100}]})
    assert [r["date"] for r in rows] == ["2026-10-01", "2026-10-02"]
    assert rows[1] == {"date": "2026-10-02", "weight_lb": 180.0, "body_fat_pct": 18.2, "muscle_mass_lb": 80.0}


def test_weekly_overview_groups_by_monday():
    today = dt.date(2026, 10, 14)  # Wednesday
    weeks = [dt.date(2026, 10, 5), dt.date(2026, 10, 12)]
    acts = [
        {"startTimeLocal": "2026-10-06 18:00:00", "activityType": {"typeKey": "strength_training"}, "duration": 3600, "activityTrainingLoad": 50},
        {"startTimeLocal": "2026-10-11 09:00:00", "activityType": {"typeKey": "tennis_v2"}, "duration": 5400},
        {"startTimeLocal": "2026-10-13 06:00:00", "activityType": {"typeKey": "indoor_cycling"}, "duration": 1800, "activityTrainingLoad": 70},
    ]
    out = shape.weekly_overview(
        weeks, today, acts,
        sleep=[{"date": "2026-10-06", "hours": 7.0, "score": 80}, {"date": "2026-10-13", "hours": 6.0, "score": 70}],
        hrv=[{"date": "2026-10-06", "night_avg_ms": 50}, {"date": "2026-10-13", "night_avg_ms": 44}],
        rhr=[{"calendarDate": "2026-10-06", "value": 55}, {"calendarDate": "2026-10-13", "value": 57}],
        weights=[{"date": "2026-10-06", "weight_lb": 181.0}, {"date": "2026-10-13", "weight_lb": 180.0}],
        steps=[{"calendarDate": "2026-10-06", "totalSteps": 9000}, {"calendarDate": "2026-10-15", "totalSteps": 0}])
    w1, w2 = out["weeks"]
    assert w1["workouts"] == 2 and w1["by_type"] == {"tennis": "1x 90m", "strength": "1x 60m"} and w1["load"] == 50
    assert w2["partial_days"] == 3 and w2["train_hr"] == 0.5 and "steps_avg" not in w2  # future day ignored
    assert out["trend_complete_weeks"] == {}  # only one complete week
    assert w1["rhr"] == 55.0 and w2["hrv_ms"] == 44


def test_hrv_and_training_status_shapes():
    nights = shape.hrv_nights({"hrvSummaries": [{"calendarDate": "2026-10-18", "lastNightAvg": 48, "weeklyAvg": 51,
                                                 "status": "BALANCED", "baseline": {"balancedLow": 45, "balancedUpper": 60}}]})
    assert nights == [{"date": "2026-10-18", "night_avg_ms": 48, "weekly_avg_ms": 51, "status": "BALANCED", "baseline_ms": "45-60"}]
    ts = shape.training_status(
        {"mostRecentVO2Max": {"generic": {"vo2MaxPreciseValue": 47.26, "calendarDate": "2026-10-17"}},
         "mostRecentTrainingStatus": {"latestTrainingStatusData": {"123": {
             "trainingStatusFeedbackPhrase": "PRODUCTIVE_1",
             "acuteTrainingLoadDTO": {"dailyTrainingLoadAcute": 512.4, "dailyAcuteChronicWorkloadRatio": 1.12}}}}},
        [{"score": 64, "level": "MODERATE", "recoveryTime": 600}])
    assert ts["vo2max"] == 47.3 and ts["status"] == "productive" and ts["acute_load"] == 512
    assert ts["readiness"] == {"score": 64, "level": "MODERATE", "recovery_hours": 10.0}


async def test_tool_wrapper_turns_errors_into_messages(monkeypatch):
    def boom(d):
        raise GarminError("Garmin rate-limited requests (HTTP 429).")
    monkeypatch.setattr(garmin, "daily_summary", boom)
    assert (await garmin._run(garmin.daily_summary)(None)).startswith("Garmin: Garmin rate-limited")
    assert (await garmin._run(lambda: {"a": 1})()) == json.dumps({"a": 1}, separators=(",", ":"))
    with pytest.raises(ValueError):
        garmin._range("2026-01-01", "2026-10-01", 7)


def test_unlogged_strength_sets_and_cycling_speed():
    detail = shape.activity_detail(
        {"activityId": 9, "activityTypeDTO": {"typeKey": "strength_training"}, "summaryDTO": {"duration": 3820}},
        None, [], {"exerciseSets": [{"setType": "ACTIVE", "duration": 3820, "repetitionCount": None,
                                     "exercises": [{"category": "UNKNOWN", "name": None}]}]})
    assert detail["sets"].startswith("no sets logged")
    row = shape.activity_row({"activityType": {"typeKey": "indoor_cycling"}, "averageSpeed": 5.587, "totalReps": 0})
    assert row["avg_mph"] == 12.5 and "reps" not in row and "sets" not in row
    assert shape.phrase("AEROBIC_HIGH_SHORTAGE") == "aerobic high shortage" and shape.phrase("RECOVERY_1") == "recovery"
