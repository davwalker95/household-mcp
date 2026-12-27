import datetime as dt
import json
import time
from urllib.parse import parse_qs

import httpx
import pytest
import respx

import config
from modules import skylight
from modules.skylight import auth as sa
from modules.skylight import shape
from modules.skylight.auth import BASE_URL, REDIRECT_URI, SkylightAuth, SkylightError
from modules.skylight.client import SkylightClient

PASSWORD = "test-pass-word"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "TOKEN_ENCRYPTION_KEY", "")
    monkeypatch.setattr(config, "SKYLIGHT_EMAIL", "owner@example.invalid")
    monkeypatch.setattr(config, "SKYLIGHT_PASSWORD", PASSWORD)
    monkeypatch.setattr(config, "SKYLIGHT_FRAME_ID", "")
    monkeypatch.setattr(config, "SKYLIGHT_TZ", "America/Denver")
    monkeypatch.setattr(skylight, "client", SkylightClient())
    monkeypatch.setattr(skylight, "today", lambda: dt.date(2026, 12, 25))


@pytest.fixture
def api():
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as m:
        yield m


def mock_login(api, access="access-1", refresh="refresh-1", form_url="/auth/session/new"):
    seen = {}

    def authorize(request):
        seen["state"] = request.url.params["state"]
        return httpx.Response(302, headers={"location": form_url})

    api.get("/oauth/authorize").mock(side_effect=authorize)
    api.get("/auth/session/new").respond(
        200, text='<input type="hidden" value="csrf-1" name="authenticity_token" autocomplete="off">')
    api.post("/auth/session").respond(302, headers={"location": "/resume"})
    api.get("/resume").mock(side_effect=lambda r: httpx.Response(
        302, headers={"location": f"{REDIRECT_URI}?code=code-1&state={seen['state']}"}))
    api.post("/oauth/token").respond(200, json={"access_token": access, "refresh_token": refresh, "expires_in": 86400})


def saved(auth, access="old", refresh="refresh-0", expires_in=3600):
    auth._save({"access_token": access, "refresh_token": refresh, "expires_in": expires_in}, "device-1")


def item(id, rels=None, **attrs):
    return {"id": id, "attributes": attrs,
            "relationships": {k: {"data": v} for k, v in (rels or {}).items()}}


CATS = [item("1", label="Sam", linked_to_profile=True), item("2", label="Birthdays", linked_to_profile=False)]


# ---------- sign-in ----------
async def test_login_stores_encrypted_token_and_is_reused(api):
    mock_login(api)
    auth = SkylightAuth()
    assert await auth.token() == "access-1"
    assert await SkylightAuth().token() == "access-1"  # from disk
    assert api.post("/auth/session").call_count == 1
    sent = parse_qs(api.post("/auth/session").calls[0].request.content.decode())
    assert sent["authenticity_token"] == ["csrf-1"] and sent["password"] == [PASSWORD]
    raw = auth._token_file.read_bytes()
    assert b"access-1" not in raw and b"refresh-1" not in raw


async def test_login_refuses_to_leave_skylight(api):
    mock_login(api, form_url="https://evil.example/login")
    with pytest.raises(SkylightError, match="unexpected"):
        await SkylightAuth().token()
    assert not api.post("/auth/session").called


async def test_bad_password_pauses_retries_and_never_leaks(api):
    mock_login(api)
    api.post("/auth/session").respond(422, text=f"bad {PASSWORD}")
    auth = SkylightAuth()
    for expected in ("Check SKYLIGHT_EMAIL", "paused"):
        with pytest.raises(SkylightError, match=expected) as e:
            await auth.token()
        assert PASSWORD not in str(e.value) and "owner@" not in str(e.value)
    assert api.post("/auth/session").call_count == 1


def mock_code_step(api, right="123456"):
    """Skylight wants an emailed code after the password."""
    page = '<input type="hidden" name="authenticity_token" value="csrf-2">'
    api.post("/auth/session").respond(302, headers={"location": "/auth/mfa_challenge/start"})
    api.get("/auth/mfa_challenge/start").respond(302, headers={"location": "/auth/mfa_challenge/new"})
    api.get("/auth/mfa_challenge/new").respond(200, text=page)
    api.post("/auth/mfa_challenge").mock(side_effect=lambda r: httpx.Response(302, headers={
        "location": "/resume" if parse_qs(r.content.decode())["code"] == [right] else "/auth/mfa_challenge/new"}))


async def test_emailed_code_is_asked_for_and_can_be_retyped(api):
    mock_login(api)
    mock_code_step(api)
    auth, typed = SkylightAuth(), iter(["000000", " 123 456 "])
    auth.ask_code = lambda message: next(typed)
    assert await auth.token() == "access-1"
    assert parse_qs(api.post("/auth/mfa_challenge").calls[1].request.content.decode())["authenticity_token"] == ["csrf-2"]
    assert api.get("/auth/mfa_challenge/start").call_count == 1  # one email, not one per try


async def test_wrong_codes_stop_after_three_tries(api):
    mock_login(api)
    mock_code_step(api)
    auth = SkylightAuth()
    auth.ask_code = lambda message: "000000"
    with pytest.raises(SkylightError, match="verification code"):
        await auth.token()
    assert api.post("/auth/mfa_challenge").call_count == 3


async def test_server_never_triggers_a_code_email(api):
    mock_login(api)
    mock_code_step(api)
    with pytest.raises(SkylightError, match="skylight_check.py"):
        await SkylightAuth().token()
    assert not api.get("/auth/mfa_challenge/start").called


async def test_password_rejected_by_redirect_back_to_the_form(api):
    mock_login(api)
    api.post("/auth/session").respond(302, headers={"location": "/auth/session/new"})
    with pytest.raises(SkylightError, match="Check SKYLIGHT_EMAIL"):
        await SkylightAuth().token()


async def test_missing_credentials_message(monkeypatch):
    monkeypatch.setattr(config, "SKYLIGHT_PASSWORD", "")
    with pytest.raises(SkylightError, match="SKYLIGHT_PASSWORD"):
        await SkylightAuth().token()


async def test_refresh_saves_the_rotated_token(api):
    auth = SkylightAuth()
    saved(auth, expires_in=1)
    api.post("/oauth/token").respond(200, json={"access_token": "new", "refresh_token": "rotated", "expires_in": 86400})
    assert await auth.token() == "new"
    sent = parse_qs(api.post("/oauth/token").calls[0].request.content.decode())
    assert sent["refresh_token"] == ["refresh-0"]
    assert sent["skylight_api_client_device_fingerprint"] == ["device-1"]
    assert auth.load()["refresh_token"] == "rotated"


async def test_dead_refresh_token_falls_back_to_password(api):
    auth = SkylightAuth()
    saved(auth, expires_in=1)
    mock_login(api)
    api.post("/oauth/token").mock(side_effect=[
        httpx.Response(401), httpx.Response(200, json={"access_token": "again", "expires_in": 60})])
    assert await auth.token() == "again"


async def test_outage_during_refresh_keeps_the_token(api):
    auth = SkylightAuth()
    saved(auth, expires_in=1)
    api.post("/oauth/token").respond(503)
    with pytest.raises(SkylightError, match="503"):
        await auth.token()
    assert auth.load()["refresh_token"] == "refresh-0"
    assert not api.post("/auth/session").called


# ---------- client ----------
async def test_401_refreshes_once_then_succeeds(api):
    saved(skylight.client.auth)
    api.post("/oauth/token").respond(200, json={"access_token": "new", "refresh_token": "r", "expires_in": 60})
    api.get("/api/x").mock(side_effect=[httpx.Response(401), httpx.Response(200, json={"data": []})])
    assert await skylight.client.get("/api/x") == {"data": []}
    assert api.get("/api/x").calls[1].request.headers["authorization"] == "Bearer new"


async def test_old_api_version_has_a_clear_message(api):
    saved(skylight.client.auth)
    api.get("/api/x").respond(426, text="This version of Skylight is no longer supported")
    with pytest.raises(SkylightError, match="API_VERSION"):
        await skylight.client.get("/api/x")


async def test_several_frames_asks_for_an_id(api, monkeypatch):
    saved(skylight.client.auth)
    api.get("/api/frames/calendar").respond(json={"data": [item("7", name="Kitchen"), item("8", name="Office")]})
    with pytest.raises(SkylightError, match="Kitchen = 7, Office = 8"):
        await skylight.client.frame_id()
    monkeypatch.setattr(config, "SKYLIGHT_FRAME_ID", "8")
    assert await skylight.client.frame_id() == "8"


# ---------- tools ----------
@pytest.fixture
def frame(api, monkeypatch):
    saved(skylight.client.auth)
    monkeypatch.setattr(config, "SKYLIGHT_FRAME_ID", "7")
    api.get("/api/frames/7/categories").respond(json={"data": CATS})
    return api


async def test_events_are_local_sorted_and_end_date_is_inclusive(frame):
    route = frame.get("/api/frames/7/calendar_events").respond(json={"data": [
        item("e2", {"category": {"id": "1"}}, summary="Dinner", starts_at="2026-12-26T01:00:00.000Z",
             ends_at="2026-12-26T02:00:00.000Z", all_day=False, source="google"),
        item("e1", summary="Holiday", starts_at="2026-12-25T00:00:00.000Z", ends_at="2026-12-25T00:00:00.000Z",
             all_day=True, source="skylight"),
    ]})
    out = await skylight.events("2026-12-25", "2026-12-25")
    assert route.calls[0].request.url.params["date_max"] == "2026-12-26"
    assert [e["title"] for e in out["events"]] == ["Holiday", "Dinner"]
    assert out["events"][0]["start"] == "2026-12-25"  # not shifted to the 24th
    assert out["events"][1]["start"] == "2026-12-25 18:00" and out["events"][1]["who"] == ["Sam"]


async def test_chores_trim_the_extra_day_and_flag_late(frame):
    frame.get("/api/frames/7/chores").respond(json={"data": [
        item("c3", summary="Tomorrow", start="2026-12-26", status="pending"),
        item("c2", {"category": {"id": "1"}}, summary="Dishes", start="2026-12-25", status="complete"),
        item("c1", summary="Trash", start="2026-12-20", status="pending"),
        item("c4", summary="Windows", start=None, status="pending", up_for_grabs=True),
    ]})
    rows = (await skylight.chores(None, None, True))["chores"]
    assert [r["chore"] for r in rows] == ["Trash", "Dishes", "Windows"]
    assert rows[0]["late"] and rows[1]["done"] and rows[1]["who"] == ["Sam"] and rows[2]["up_for_grabs"]


async def test_list_items_default_named_and_unknown(frame):
    frame.get("/api/frames/7/lists").respond(json={"data": [
        item("10", label="Groceries", kind="shopping", default_grocery_list=True),
        item("11", label="House to-do", kind="to_do")]})
    frame.get("/api/frames/7/lists/10/list_items").respond(json={"data": [
        item("b", label="Eggs", status="pending", position=2), item("a", label="Milk", status="completed", position=1)]})
    frame.get("/api/frames/7/lists/11/list_items").respond(json={"data": []})
    assert [i["item"] for i in (await skylight.list_items(None, False))["items"]] == ["Eggs"]
    assert [i["item"] for i in (await skylight.list_items("groceries", True))["items"]] == ["Milk", "Eggs"]
    assert (await skylight.list_items("house", False))["list_id"] == "11"
    with pytest.raises(ValueError, match="Groceries"):
        await skylight.list_items("camping", False)


async def test_run_turns_problems_into_messages():
    async def boom(exc):
        raise exc
    assert "Bad date" in await skylight._run(skylight.events("tomorrow", None))
    assert "Range too long" in await skylight._run(skylight.events("2026-01-01", "2026-12-31"))
    assert "unexpected shape" in await skylight._run(boom(KeyError("data")))
    assert json.loads(await skylight._run(_ok())) == {"a": 1}


async def _ok():
    return {"a": 1}


def test_family_splits_people_from_labels():
    assert shape.family(CATS) == {"people": [{"id": "1", "name": "Sam"}], "labels": [{"id": "2", "name": "Birthdays"}]}


# ---------- changes ----------
@pytest.fixture
def home(frame):
    """A calendar with one list, one repeating chore and nothing on the calendar."""
    frame.get("/api/frames/7/lists").respond(json={"data": [
        item("10", label="Groceries", default_grocery_list=True)]})
    frame.get("/api/frames/7/lists/10/list_items").respond(json={"data": [
        item("5", label="Milk", status="pending"), item("6", label="Eggs", status="completed")]})
    frame.get("/api/frames/7/calendar_events").respond(json={"data": []})
    frame.get("/api/frames/7/chores").respond(json={"data": [
        item("90", {"category": {"id": "1"}}, summary="Dishes", start="2026-12-25", status="pending", recurring=True),
        item("91-2026-12-25-0600", {"category": {"id": "1"}}, summary="Teeth", start="2026-12-25", start_time="06:00",
             status="pending", recurring=True, routine=True),
        item("92", {"category": {"id": "1"}}, summary="Fix gate", start="2026-12-25", status="pending"),
        item("93", summary="Windows", start=None, status="pending", up_for_grabs=True)]})
    return frame


def sent(route, n=0):
    return json.loads(route.calls[n].request.content)


async def test_preview_sends_nothing_and_confirm_works_once(home):
    route = home.post("/api/frames/7/lists/10/list_items").respond(201, json={})
    p = await skylight.add_list_items(["Bread", "milk"], None, None)
    assert not route.called
    assert p["will_do"] == ["Add to Groceries: Bread", "Add to Groceries: milk"]
    assert p["warnings"] == ["milk is already on this list"]
    assert (await skylight.confirm(p["change_id"]))["ok"]
    assert [sent(route, i)["label"] for i in range(2)] == ["Bread", "milk"]
    with pytest.raises(ValueError, match="already applied"):
        await skylight.confirm(p["change_id"])
    assert route.call_count == 2


async def test_failure_part_way_reports_what_happened_and_is_not_retried(home):
    route = home.post("/api/frames/7/lists/10/list_items").mock(side_effect=[
        httpx.Response(201, json={}), httpx.ReadTimeout("slow")])
    out = await skylight.confirm((await skylight.add_list_items(["A", "B", "C"], None, None))["change_id"])
    assert out["ok"] is False and out["done"] == ["Add to Groceries: A"] and out["failed"].endswith("B")
    assert out["not_tried"] == ["Add to Groceries: C"] and "may or may not" in out["problem"]
    assert route.call_count == 2


async def test_check_off_only_matches_unchecked_items(home):
    route = home.put("/api/frames/7/lists/10/list_items/5").respond(200, json={})
    await skylight.confirm((await skylight.check_list_items(["milk"], None, True))["change_id"])
    assert sent(route) == {"status": "completed"}
    with pytest.raises(ValueError, match="no unchecked"):
        await skylight.check_list_items(["eggs"], None, True)


async def test_timed_event_is_sent_with_its_offset_and_no_invites(home):
    route = home.post("/api/frames/7/calendar_events").respond(201, json={})
    p = await skylight.add_event("Dentist", "2026-12-29T15:00", None, ["sam"], None, None, None, None, None)
    assert "Tue Dec 29 2026 15:00 to Tue Dec 29 2026 16:00" in p["will_do"][0]
    await skylight.confirm(p["change_id"])
    body = sent(route)
    assert body["starts_at"] == "2026-12-29T15:00:00-07:00" and body["ends_at"] == "2026-12-29T16:00:00-07:00"
    assert body["category_ids"] == ["1"] and body["invited_emails"] == [] and body["all_day"] is False


async def test_event_checks(home):
    async def add(start, end=None, who=None, repeat=None, days=None):
        return await skylight.add_event("X", start, end, who, None, None, repeat, days, None)
    p = await add("2026-12-24")
    assert "(all day)" in p["will_do"][0] and set(p["warnings"]) == {"This date is in the past", "Not assigned to anyone"}
    for kw, msg in [(dict(start="2027-01-02T10:00", end="2027-01-02T09:00"), "ends before"),
                    (dict(start="2027-03-14T02:30"), "doesn't exist"),
                    (dict(start="next week"), "Bad start"),
                    (dict(start="2026-12-29T10:00", who=["Alex"]), "not on this Skylight"),
                    (dict(start="2026-12-29T10:00", repeat="weekly", days=["TH"]), "Tuesday")]:
        with pytest.raises(ValueError, match=msg):
            await add(**kw)


async def test_duplicate_event_warning(home):
    home.get("/api/frames/7/calendar_events").respond(json={"data": [
        item("e", summary="dentist", starts_at="2026-12-29T22:00:00Z", ends_at="2026-12-29T23:00:00Z", all_day=False)]})
    p = await skylight.add_event("Dentist", "2026-12-29T15:00", None, ["Sam"], None, None, None, None, None)
    assert p["warnings"] == ["dentist is already on the calendar at 2026-12-29 15:00"]


async def test_add_chore_and_routine_bodies(home):
    route = home.post("/api/frames/7/chores/create_multiple").respond(201, json={})

    async def add(**kw):
        args = dict(chore="Trash", who=["Sam"], start_date="2026-12-31", time_of_day=None, repeat=None,
                    repeat_days=None, repeat_until=None, points=None, notes=None, up_for_grabs=False)
        return await skylight.confirm((await skylight.add_chore(**{**args, **kw}))["change_id"])
    await add(repeat="weekly", repeat_days=["TH"], repeat_until="2027-06-30")
    await add(time_of_day="morning")
    b = sent(route)
    assert b["recurrence_set"] == ["RRULE:FREQ=WEEKLY;BYDAY=TH;UNTIL=20270630"] and b["category_ids"] == ["1"]
    r = sent(route, 1)
    assert r["routine"] and r["start_time"] is None and r["recurrence_set"] == ["RRULE:FREQ=DAILY;BYHOUR=6"]
    with pytest.raises(ValueError, match="who the chore is for"):
        await add(who=None)


async def test_mark_chore_formats(home):
    async def body(id, *args):
        route = home.put(f"/api/frames/7/chores/{id}/completions").respond(200, json={})
        await skylight.confirm((await skylight.mark_chore(*args))["change_id"])
        return sent(route)
    assert await body("90", "dishes", None, True, None) == {"status": "complete", "instance_date": "2026-12-25"}
    assert await body("91", "91-2026-12-25-0600", None, True, None) == {
        "status": "complete", "instance_date": "2026-12-25", "instance_time": "06:00"}
    assert await body("92", "Fix gate", None, True, None) == {"status": "complete"}
    assert await body("93", "Windows", None, True, "Sam") == {"status": "complete", "category_id": "1"}
    with pytest.raises(ValueError, match="who did it"):
        await skylight.mark_chore("Windows", None, True, None)


async def test_write_allowlist_and_validation_message(home):
    for method, path in [("DELETE", "categories/1"), ("DELETE", "calendar_events"), ("DELETE", "chores/1/x"), ("PUT", "calendar_events/1"), ("POST", "users"),
                         ("POST", "lists/1/list_items/../../x"), ("DELETE", "lists/10")]:
        with pytest.raises(SkylightError, match="isn't allowed"):
            await skylight.client.write(method, path, {})
    home.post("/api/frames/7/calendar_events").respond(422, json={"errors": ["Summary is bad"]})
    with pytest.raises(SkylightError, match="Summary is bad"):
        await skylight.client.write("POST", "calendar_events", {})


async def deleted(home, path, preview):
    """Confirm a delete preview; returns the query string that was sent."""
    route = home.delete(f"/api/frames/7/{path}").respond(200, json={})
    assert not route.called and preview["will_do"][0].startswith("DELETE") and skylight.NO_UNDO in preview["warnings"]
    assert (await skylight.confirm(preview["change_id"]))["ok"]
    assert route.call_count == 1
    return dict(route.calls[0].request.url.params)


async def test_delete_list_items(home):
    p = await skylight.delete_list_items(["eggs"], None)
    assert p["will_do"] == ["DELETE from Groceries: Eggs (checked off)"]
    assert await deleted(home, "lists/10/list_items/6", p) == {}
    with pytest.raises(ValueError, match="matches nothing"):
        await skylight.delete_list_items(["egg"], None)


async def test_delete_event_scopes_and_synced_events(home):
    def ev(id, title, **kw):
        return item(id, summary=title, starts_at="2026-12-29T22:00:00Z", ends_at="2026-12-29T23:00:00Z",
                    all_day=False, **{"source": "skylight", **kw})
    home.get("/api/frames/7/calendar_events").respond(json={"data": [
        ev("50", "Once"), ev("60-1798581600", "Weekly", recurring=True), ev("70", "Bare", recurring=True),
        ev("80", "Work", source="caldav"), ev("81", "Mystery", source=None)]})

    async def preview(title, scope=None):
        return await skylight.delete_event(title, "2026-12-29", scope)
    assert await deleted(home, "calendar_events/50", await preview("once")) == {}
    assert await deleted(home, "calendar_events/60-1798581600", await preview("Weekly", "one")) == {"apply_to": "one"}
    p = await preview("Weekly", "all")
    assert "WHOLE series" in p["will_do"][0]
    assert await deleted(home, "calendar_events/60", p) == {}
    for title, scope, msg in [("Weekly", None, "Ask the user"), ("Weekly", "everything", "Ask the user"),
                              ("Once", "all", "doesn't repeat"), ("Bare", "one", "which date"),
                              ("Work", None, "synced calendar"), ("Mystery", None, "synced calendar"),
                              ("Nope", None, "matches no event")]:
        with pytest.raises(ValueError, match=msg):
            await preview(title, scope)


async def test_delete_chore_scopes(home):
    assert await deleted(home, "chores/92", await skylight.delete_chore("Fix gate", None, None)) == {}
    assert await deleted(home, "chores/93", await skylight.delete_chore("Windows", None, None)) == {}
    assert await deleted(home, "chores/90-2026-12-25", await skylight.delete_chore("Dishes", None, "future")) == {
        "apply_to": "future"}
    assert await deleted(home, "chores/90", await skylight.delete_chore("Dishes", None, "all")) == {"apply_to": "all"}
    assert await deleted(home, "chores/91", await skylight.delete_chore("Teeth", None, "all")) == {"apply_to": "all"}
    with pytest.raises(ValueError, match="Ask the user"):
        await skylight.delete_chore("Dishes", None, None)
    with pytest.raises(ValueError, match="routine step"):
        await skylight.delete_chore("Teeth", None, "one")


async def test_expired_preview(monkeypatch):
    monkeypatch.setattr(skylight.changes, "CHANGE_TTL", -1)
    with pytest.raises(ValueError, match="expired"):
        await skylight.confirm(skylight.pending.add([]))


async def test_tools_are_registered():
    from server import build
    names = {t.name for t in await build().list_tools() if t.name.startswith("skylight_")}
    assert names == {"skylight_status", "skylight_family", "skylight_events", "skylight_chores", "skylight_lists",
                     "skylight_list_items", "skylight_add_list_items", "skylight_check_list_items",
                     "skylight_add_event", "skylight_add_chore", "skylight_mark_chore", "skylight_confirm",
                     "skylight_delete_list_items", "skylight_delete_event", "skylight_delete_chore",
                     "skylight_recipes", "skylight_meals", "skylight_delete_meal", "skylight_delete_recipe"}
