"""Full OAuth flow against the remote app: 401 -> discovery -> DCR -> login -> token -> MCP call."""
import base64
import contextlib
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

import config
import server

CB = "https://claude.ai/api/mcp/auth_callback"
BASE = "https://mcp.example.test"


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "test-app")  # behave as on Fly: trust Fly-Client-IP
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "PUBLIC_URL", BASE)
    monkeypatch.setattr(config, "OWNER_PASSWORD", "correct horse battery")
    return server.build(remote=True).streamable_http_app(host="mcp.example.test")


@contextlib.asynccontextmanager
async def client(app):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
            yield c


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


async def test_unauthenticated_is_rejected(app):
    async with client(app) as c:
        r = await c.post("/mcp", json=INIT, headers=HDR)
        assert r.status_code == 401
        assert "resource_metadata" in r.headers["www-authenticate"]
        assert (await c.get("/health")).text == "ok"
        assert (await c.post("/mcp", json=INIT, headers={**HDR, "Authorization": "Bearer nope"})).status_code == 401


async def test_foreign_redirect_rejected(app):
    async with client(app) as c:
        r = await c.post("/register", json={"redirect_uris": ["https://evil.test/cb"], "client_name": "x"})
        assert r.status_code == 400


async def test_full_flow(app):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    async with client(app) as c:
        meta = (await c.get("/.well-known/oauth-authorization-server")).json()
        assert meta["registration_endpoint"].endswith("/register")
        reg = (await c.post("/register", json={
            "redirect_uris": [CB], "client_name": "Claude", "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})).json()
        r = await c.get("/authorize", params={
            "response_type": "code", "client_id": reg["client_id"], "redirect_uri": CB, "state": "s1",
            "code_challenge": challenge, "code_challenge_method": "S256", "scope": "household"})
        assert r.status_code == 302
        login = urlparse(r.headers["location"])
        assert login.path == "/login"
        rid = parse_qs(login.query)["rid"][0]

        bad = await c.post("/login", data={"rid": rid, "password": "wrong"})
        assert bad.status_code == 401
        ok = await c.post("/login", data={"rid": rid, "password": "correct horse battery"})
        assert ok.status_code == 302
        q = parse_qs(urlparse(ok.headers["location"]).query)
        assert q["state"] == ["s1"]
        reuse = await c.post("/login", data={"rid": rid, "password": "correct horse battery"})
        assert reuse.status_code == 400  # login link is single use

        tok = await c.post("/token", data={
            "grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": CB,
            "client_id": reg["client_id"], "code_verifier": verifier})
        assert tok.status_code == 200, tok.text
        t = tok.json()
        r = await c.post("/mcp", json=INIT, headers={**HDR, "Authorization": f"Bearer {t['access_token']}"})
        assert r.status_code == 200

        again = await c.post("/token", data={
            "grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": CB,
            "client_id": reg["client_id"], "code_verifier": verifier})
        assert again.status_code == 400  # code is single use

        ref = await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                           "client_id": reg["client_id"]})
        assert ref.status_code == 200
        old = await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                           "client_id": reg["client_id"]})
        assert old.status_code == 400  # rotated


async def _new_rid(c) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 48).digest()).rstrip(b"=").decode()
    reg = (await c.post("/register", json={
        "redirect_uris": [CB], "client_name": "Claude", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})).json()
    r = await c.get("/authorize", params={
        "response_type": "code", "client_id": reg["client_id"], "redirect_uri": CB, "state": "s",
        "code_challenge": challenge, "code_challenge_method": "S256", "scope": "household"})
    return parse_qs(urlparse(r.headers["location"]).query)["rid"][0]


async def test_attacker_lockout_does_not_lock_out_the_owner(app):
    async with client(app) as c:
        rid = await _new_rid(c)
        attacker, owner = {"Fly-Client-IP": "203.0.113.9"}, {"Fly-Client-IP": "198.51.100.7"}
        for _ in range(5):
            r = await c.post("/login", data={"rid": rid, "password": "guess"}, headers=attacker)
            assert r.status_code == 401
        blocked = await c.post("/login", data={"rid": rid, "password": "correct horse battery"}, headers=attacker)
        assert blocked.status_code == 429  # attacker is locked out, even with the right password
        ok = await c.post("/login", data={"rid": rid, "password": "correct horse battery"}, headers=owner)
        assert ok.status_code == 302  # the owner, from another address, still gets in


async def test_global_ceiling_slows_distributed_guessing(app):
    async with client(app) as c:
        rid = await _new_rid(c)
        for i in range(30):
            r = await c.post("/login", data={"rid": rid, "password": "guess"}, headers={"Fly-Client-IP": f"10.0.0.{i}"})
            assert r.status_code == 401
        r = await c.post("/login", data={"rid": rid, "password": "guess"}, headers={"Fly-Client-IP": "10.0.1.1"})
        assert r.status_code == 429


async def test_forwarded_for_is_ignored_only_fly_client_ip_counts(app):
    """On Fly, Fly-Client-IP is overwritten by the proxy with the real caller (verified live), while
    X-Forwarded-For keeps whatever the client sent. Rotating fake X-Forwarded-For values must not help."""
    async with client(app) as c:
        rid = await _new_rid(c)
        for i in range(5):
            r = await c.post("/login", data={"rid": rid, "password": "guess"},
                             headers={"X-Forwarded-For": f"1.1.1.{i}", "Fly-Client-IP": "203.0.113.9"})
            assert r.status_code == 401
        r = await c.post("/login", data={"rid": rid, "password": "guess"},
                         headers={"X-Forwarded-For": "8.8.8.8", "Fly-Client-IP": "203.0.113.9"})
        assert r.status_code == 429


async def test_off_fly_forged_client_ip_header_is_ignored(app, monkeypatch):
    """Not on Fly: nothing rewrites Fly-Client-IP, so it must not be trusted (only the socket peer counts)."""
    monkeypatch.delenv("FLY_APP_NAME")
    async with client(app) as c:
        rid = await _new_rid(c)
        for i in range(5):
            r = await c.post("/login", data={"rid": rid, "password": "guess"}, headers={"Fly-Client-IP": f"5.5.5.{i}"})
            assert r.status_code == 401
        r = await c.post("/login", data={"rid": rid, "password": "guess"}, headers={"Fly-Client-IP": "5.5.5.99"})
        assert r.status_code == 429  # all five counted against the same real peer despite forged headers


async def _register(c):
    return await c.post("/register", json={
        "redirect_uris": [CB], "client_name": "Claude", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})


async def test_registration_rate_limit(app):
    async with client(app) as c:
        for _ in range(20):
            assert (await _register(c)).status_code == 201
        assert (await _register(c)).status_code == 400


async def test_client_table_is_capped_by_pruning_unused_clients(app, monkeypatch):
    import auth_provider
    from storage import db
    monkeypatch.setattr(auth_provider, "MAX_CLIENTS", 3)
    async with client(app) as c:
        ids = [(await _register(c)).json()["client_id"] for _ in range(6)]
    with db.connect() as conn:
        left = [r[0] for r in conn.execute("SELECT client_id FROM oauth_clients ORDER BY rowid")]
    assert len(left) == 3 and left == ids[-3:]  # oldest unused ones pruned, newest kept


async def test_outstanding_login_links_are_capped(app, monkeypatch):
    import auth_provider
    monkeypatch.setattr(auth_provider, "MAX_PENDING", 2)
    async with client(app) as c:
        await _new_rid(c)
        await _new_rid(c)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 48).digest()).rstrip(b"=").decode()
        reg = (await _register(c)).json()
        r = await c.get("/authorize", params={
            "response_type": "code", "client_id": reg["client_id"], "redirect_uri": CB, "state": "s",
            "code_challenge": challenge, "code_challenge_method": "S256", "scope": "household"})
        assert "/login" not in r.headers.get("location", "")
        assert "temporarily_unavailable" in (r.headers.get("location", "") + r.text)


async def test_clients_with_live_tokens_are_never_pruned(app, monkeypatch):
    import time as _t
    import auth_provider
    from storage import db
    monkeypatch.setattr(auth_provider, "MAX_CLIENTS", 2)
    async with client(app) as c:
        ids = [(await _register(c)).json()["client_id"] for _ in range(2)]
        with db.connect() as conn:  # both clients are in active use
            for i, cid in enumerate(ids):
                conn.execute("INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?)",
                             (f"h{i}", "access", cid, "[]", None, _t.time() + 3600))
        assert (await _register(c)).status_code == 400  # refused rather than evicting a live connection
