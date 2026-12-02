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
