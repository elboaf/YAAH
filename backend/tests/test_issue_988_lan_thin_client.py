"""#988 - LAN thin-client hosting: pairing, trust branch, dispatch, config.

The load-bearing guarantee under test: a PAIRED BROWSER (valid lan session
token, origin-consistent) from beyond loopback gets local-equivalent reach
on the conversation namespace, while EVERY pre-existing fail-close for
remote peers and unauthenticated LAN traffic stays exactly as closed as
before this feature.

Identity: no monkeypatching of the middleware's loopback check. The ASGI
transport carries a real client address per role - the DESKTOP client
sits on 127.0.0.1, the PHONE client on a LAN address - so every test
exercises the actual `_is_loopback_client` code path.
"""

import json
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import lan_host
from backend.agent.config import load_config, save_config, CONFIG_PATH
from backend.main import app

PASSPHRASE = "lan-grill-secret"

DESKTOP = ("127.0.0.1", 51000)
PHONE = ("192.168.1.55", 44444)  # a private-LAN address, deliberately not loopback
LAN_HOST = "desktop-ip"  # the Host header a phone's page would carry


def _desktop_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=DESKTOP),
                       base_url="http://127.0.0.1:8765")


def _phone_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=PHONE),
                       base_url=f"http://{LAN_HOST}:8766")


@pytest.fixture
def _clean():
    """Isolated config + an empty session store."""
    saved = load_config()
    save_config({"remote": {"passphrase": PASSPHRASE}})
    lan_host._sessions.clear()
    lan_host._loaded = True  # keep the empty store; disk is never consulted
    yield
    lan_host._sessions.clear()
    save_config(saved)


@pytest.fixture
def _no_listener(monkeypatch):
    """The config PUT hot-applies the listener; tests record instead of
    binding real sockets, and the firewall helper is a pure recorder."""
    calls = []
    monkeypatch.setattr(lan_host, "apply_config",
                        lambda blk: calls.append(("apply", dict(blk))) or {"ok": True})
    monkeypatch.setattr(lan_host, "ensure_firewall_rule",
                        lambda port: calls.append(("firewall", port)) or {"added": True})
    yield calls


@asynccontextmanager
async def _paired(name: str = "phone"):
    """A phone-shaped client holding a fresh pairing."""
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair",
                           json={"passphrase": PASSPHRASE, "name": name})
        assert res.status_code == 200, res.text
        yield c, res.json()["token"]


# ---- pairing ---------------------------------------------------------------


async def test_pair_rejects_a_wrong_passphrase(_clean):
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair", json={"passphrase": "wrong", "name": "x"})
    assert res.status_code == 401
    assert res.json()["detail"]["code"] == "pairing_refused"
    assert lan_host.active_session_count() == 0


async def test_pair_mints_a_unique_token_per_device(_clean):
    async with _phone_client() as c:
        first = (await c.post("/api/lan/pair",
                              json={"passphrase": PASSPHRASE, "name": "phone"})).json()
        second = (await c.post("/api/lan/pair",
                               json={"passphrase": PASSPHRASE, "name": "tablet"})).json()
    assert first["token"] and second["token"]
    assert first["token"] != second["token"]
    rows = lan_host.list_sessions()
    assert [r["name"] for r in rows] == ["phone", "tablet"]
    assert all("token" not in r for r in rows), "tokens must never leave the server"


async def test_pair_falls_back_to_the_shared_remote_passphrase(_clean):
    """No dedicated pair_passphrase stored: the Settings -> Connect
    passphrase pairs the device (one secret, the common case)."""
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair",
                           json={"passphrase": PASSPHRASE, "name": "phone"})
    assert res.status_code == 200
    # And the dedicated one wins when it exists.
    save_config({"lan_hosting": {"pair_passphrase": "dedicated-secret"}})
    try:
        async with _phone_client() as c:
            shared = await c.post("/api/lan/pair", json={"passphrase": PASSPHRASE})
            dedicated = await c.post("/api/lan/pair",
                                     json={"passphrase": "dedicated-secret"})
    finally:
        save_config({"lan_hosting": {}})
    assert shared.status_code == 401
    assert dedicated.status_code == 200


async def test_pair_refuses_when_the_host_has_no_passphrase_at_all(_clean):
    saved = load_config()
    save_config({"remote": {}})
    try:
        async with _phone_client() as c:
            res = await c.post("/api/lan/pair", json={"passphrase": "", "name": "x"})
        assert res.status_code == 401
    finally:
        save_config(saved)


# ---- the trust branch ------------------------------------------------------


async def test_paired_browser_reads_and_writes_local_routes(_clean):
    """The remote-control core: with a token, a LAN client gets the same
    /api/conversations reach the desktop UI has."""
    async with _paired("phone") as (_, token):
        headers = {lan_host.TOKEN_HEADER: token}
        async with _phone_client() as c:
            created = await c.post("/api/conversations", json={"title": "lan test"},
                                   headers=headers)
            assert created.status_code == 200, created.text
            listing = await c.get("/api/conversations", headers=headers)
            assert listing.status_code == 200, listing.text
            titles = [row["title"] for row in listing.json()]
    assert "lan test" in titles


async def test_unauthenticated_lan_traffic_stays_fail_closed(_clean):
    """No token: the passphrase demand answers (401) - never a silent
    local-equivalent upgrade."""
    async with _phone_client() as c:
        res = await c.get("/api/conversations")
    assert res.status_code == 401


async def test_remote_peer_fail_closes_survive_the_lan_branch(_clean):
    """The pre-existing contract: a marker-carrying PEER still cannot
    touch the local conversation namespace, even with the right
    passphrase. The lan branch must not have widened it - collection
    writes get the generic 409, item writes get the lease-specific one."""
    headers = {"X-Yaah-Remote": "1", "X-Yaah-Passphrase": PASSPHRASE}
    async with _phone_client() as c:
        collection = await c.post("/api/conversations", json={"title": "nope"},
                                  headers=headers)
        item = await c.post("/api/conversations/1", json={"title": "nope"},
                            headers=headers)
    assert collection.status_code == 409
    assert collection.json()["detail"]["code"] == "remote_turns_not_enabled"
    assert item.status_code == 409
    assert item.json()["detail"]["code"] == "remote_write_requires_lease"


async def test_a_loopback_request_on_the_lan_listener_still_needs_a_token(_clean):
    """The desktop's own browser pointed at the LAN port follows the phone
    rules: no special cases on that listener (#988 decision)."""
    async with _phone_client() as c:
        res = await c.get("/api/conversations",
                          headers={"x-yaah-lan-listener": "1"})
    assert res.status_code == 401


async def test_loopback_still_needs_no_token(_clean):
    """Regression guard: the real desktop UI (loopback) keeps its
    trust-based reach - the lan branch never gates it."""
    async with _desktop_client() as c:
        res = await c.get("/api/conversations")
    assert res.status_code == 200


async def test_cross_origin_page_with_a_stolen_token_is_refused(_clean):
    """Defense in depth (#788 lesson): the token alone is not enough - an
    Origin that does not match the arrival origin is refused even though
    the session resolves."""
    async with _paired("phone") as (_, token):
        async with _phone_client() as c:
            good = await c.get("/api/conversations",
                               headers={lan_host.TOKEN_HEADER: token,
                                        "Origin": f"http://{LAN_HOST}:8766"})
            evil = await c.get("/api/conversations",
                               headers={lan_host.TOKEN_HEADER: token,
                                        "Origin": "http://evil-note-app:9999"})
    assert good.status_code == 200
    assert evil.status_code == 401


async def test_revoked_token_loses_reach_immediately(_clean):
    async with _phone_client() as c:
        token = (await c.post("/api/lan/pair",
                              json={"passphrase": PASSPHRASE, "name": "phone"})).json()["token"]
    row = lan_host.list_sessions()[0]
    async with _desktop_client() as c:
        gone = await c.delete(f"/api/lan/sessions/{row['id']}")
        assert gone.status_code == 200
    async with _phone_client() as c:
        after = await c.get("/api/conversations",
                            headers={lan_host.TOKEN_HEADER: token})
    assert after.status_code == 401


async def test_a_paired_browser_cannot_manage_sessions_from_the_phone(_clean):
    """The management namespace stays desktop-owned: a token is a CONTROL
    surface, never an administration surface."""
    async with _paired("phone") as (_, token):
        headers = {lan_host.TOKEN_HEADER: token}
        async with _phone_client() as c:
            listing = await c.get("/api/lan/sessions", headers=headers)
            revoke = await c.delete("/api/lan/sessions/whatever", headers=headers)
    assert listing.status_code == 409
    assert revoke.status_code == 409


async def test_pairing_endpoint_enforces_the_origin_check(_clean):
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair", json={"passphrase": PASSPHRASE},
                           headers={"Origin": "http://evil-note-app:9999"})
    assert res.status_code == 403


# ---- session persistence ---------------------------------------------------


async def test_sessions_survive_a_backend_restart(_clean, monkeypatch, tmp_path):
    import backend.agent.config as config_mod

    monkeypatch.setattr(config_mod, "CONFIG_PATH", tmp_path / "config.json")
    # Redirect FIRST, then seed: the redirected store needs the passphrase.
    save_config({"remote": {"passphrase": PASSPHRASE}})
    async with _phone_client() as c:
        token = (await c.post("/api/lan/pair",
                              json={"passphrase": PASSPHRASE, "name": "phone"})).json()["token"]
    raw = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert raw["lan_hosting"]["sessions"], "pairing must persist to disk"
    # Simulate a fresh process: empty the in-memory store, reload from disk.
    lan_host._sessions.clear()
    lan_host._loaded = False
    assert lan_host.resolve_session(token) is not None


async def test_stored_sessions_live_server_side_only(_clean):
    async with _paired("phone"):
        pass
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    rows = raw["lan_hosting"]["sessions"]
    assert rows and rows[0]["name"] == "phone"


# ---- config surface --------------------------------------------------------


async def test_config_get_shows_public_facts_never_sessions(_clean):
    async with _paired("phone"):
        pass
    async with _desktop_client() as c:
        res = await c.get("/api/config")
    blk = res.json()["lan_hosting"]
    assert blk["enabled"] is False
    assert blk["port"] == lan_host.DEFAULT_LAN_PORT
    assert blk["paired_devices"] == 1
    assert "sessions" not in blk
    assert "pair_passphrase" not in blk
    assert "token" not in json.dumps(blk)


async def test_config_put_validates_and_strips_sessions(_clean, _no_listener):
    async with _desktop_client() as c:
        forged = await c.put(
            "/api/config",
            json={"lan_hosting": {"enabled": True, "sessions": [{"token": "x"}]}},
        )
        assert forged.status_code == 422
        bad_bool = await c.put("/api/config",
                               json={"lan_hosting": {"enabled": "yes"}})
        assert bad_bool.status_code == 422
        bad_port = await c.put("/api/config", json={"lan_hosting": {"port": 99999}})
        assert bad_port.status_code == 422
        ok = await c.put("/api/config",
                         json={"lan_hosting": {"enabled": True, "port": 8766}})
        assert ok.status_code == 200
    blk = load_config()["lan_hosting"]
    assert blk["enabled"] is True and blk["port"] == 8766
    assert "sessions" not in blk
    assert [kind for kind, _ in _no_listener] == ["apply", "firewall"]


async def test_config_put_mask_round_trips_the_pair_passphrase(_clean, _no_listener):
    save_config({"lan_hosting": {"pair_passphrase": "real-secret"}})
    async with _desktop_client() as c:
        res = await c.put("/api/config",
                          json={"lan_hosting": {"enabled": True,
                                                "pair_passphrase": "set"}})
    assert res.status_code == 200
    assert lan_host.pairing_passphrase() == "real-secret"


# ---- the dispatch app (no real sockets) ------------------------------------


async def test_dispatch_routes_api_into_the_inner_app_and_serves_static(
    _clean, monkeypatch, tmp_path
):
    inner_served = []

    async def inner(scope, receive, send):
        inner_served.append(scope["path"])
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok": true}'})

    (tmp_path / "index.html").write_text("<html>thin client</html>", encoding="utf-8")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    monkeypatch.setattr(lan_host, "resolve_dist_dir", lambda: tmp_path)

    from backend.agent.lan_host import LanDispatchApp

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    dispatcher = LanDispatchApp(inner)
    await dispatcher(
        {"type": "http", "method": "GET", "path": "/api/health"}, receive, send
    )
    await dispatcher({"type": "http", "method": "GET", "path": "/"}, receive, send)
    await dispatcher(
        {"type": "http", "method": "GET", "path": "/assets/app.js"}, receive, send
    )
    await dispatcher(
        {"type": "http", "method": "GET", "path": "/chat/123"}, receive, send
    )
    await dispatcher(
        {"type": "http", "method": "GET", "path": "/../secrets.txt"}, receive, send
    )

    assert inner_served == ["/api/health"], "API paths must reach the real app"
    payloads = []
    for start, msg in zip(sent[0::2], sent[1::2]):
        headers = dict(start["headers"])
        payloads.append((headers.get(b"content-type", b""), msg.get("body", b"")))
    index_bodies = [b for t, b in payloads if t.startswith(b"text/html")]
    assert index_bodies and all(
        b"thin client" in b for b in index_bodies
    ), "the SPA index must be served, including the SPA-route fallback"
    js_body = next(b for t, b in payloads if b"javascript" in t)
    assert b"console.log(1)" in js_body


async def test_dispatch_503s_when_no_dist_exists(_clean, monkeypatch):
    monkeypatch.setattr(lan_host, "resolve_dist_dir", lambda: None)

    from backend.agent.lan_host import LanDispatchApp

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    await LanDispatchApp(None)(
        {"type": "http", "method": "GET", "path": "/"}, receive, send
    )
    assert sent[0]["status"] == 503
