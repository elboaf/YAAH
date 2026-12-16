"""#988 - LAN thin-client hosting: pairing, trust branch, dispatch, config.

The load-bearing guarantee under test: a PAIRED BROWSER (valid lan session
token, origin-consistent) from beyond loopback gets local-equivalent reach
on the conversation namespace, while EVERY pre-existing fail-close for
remote peers and unauthenticated LAN traffic stays exactly as closed as
before this feature.

Identity: no monkeypatching of the middleware's loopback check. The ASGI
transport carries a real client address per role, and PHONE requests go
through the REAL LanDispatchApp so the `yaah.lan_listener` scope mark is
set by the dispatcher itself - exactly as production delivers it.

Review hardening pinned here (CodeRabbit round on PR #991): the lan trust
class exists ONLY on the marked listener with hosting enabled; management
routes are unmarked-desktop-only; the fallback passphrase is masked from
LAN pages; presence only moves behind the origin gate; non-integer ports
are rejected; byte comparison accepts non-ASCII passphrases.
"""

import asyncio
import json
import sys
import time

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
    """A phone-shaped client that travels through the REAL dispatcher, so
    the yaah.lan_listener scope mark is set exactly as in production."""
    return AsyncClient(
        transport=ASGITransport(
            app=lan_host.LanDispatchApp(app), client=PHONE
        ),
        base_url=f"http://{LAN_HOST}:8766",
    )


@pytest.fixture
def _clean(monkeypatch):
    """Isolated config + an empty session store + hosting ENABLED (the
    surface under test). conftest.py sets YAAH_NO_HOSTING=1 suite-wide;
    these tests patch the suppression read to False so the lan trust
    class is live (the M4 gate itself gets its own test below)."""
    saved = load_config()
    save_config({"remote": {"passphrase": PASSPHRASE},
                 "lan_hosting": {"enabled": True, "port": 8766}})
    monkeypatch.setattr(lan_host, "suppressed", lambda: False)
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
                        lambda: calls.append(("apply",)) or {"ok": True})
    monkeypatch.setattr(lan_host, "ensure_firewall_rule",
                        lambda port: calls.append(("firewall", port)) or {"added": True})
    yield calls


async def _pair(name: str = "phone") -> str:
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair",
                           json={"passphrase": PASSPHRASE, "name": name})
        assert res.status_code == 200, res.text
        return res.json()["token"]


# ---- pairing ---------------------------------------------------------------


async def test_pair_rejects_a_wrong_passphrase(_clean):
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair", json={"passphrase": "wrong", "name": "x"})
    assert res.status_code == 401
    assert res.json()["detail"]["code"] == "pairing_refused"
    assert lan_host.active_session_count() == 0


async def test_pair_accepts_a_non_ascii_passphrase(_clean):
    """compare_digest on str rejects non-ASCII (a 500 in the first cut);
    byte comparison pairs correctly (#988 review minor)."""
    secret = "pässwörd-pass"
    save_config({"lan_hosting": {"enabled": True, "port": 8766, "pair_passphrase": secret}})
    async with _phone_client() as c:
        good = await c.post("/api/lan/pair", json={"passphrase": secret})
        bad = await c.post("/api/lan/pair", json={"passphrase": "password"})
    assert good.status_code == 200
    assert bad.status_code == 401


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
    save_config({"lan_hosting": {"enabled": True, "port": 8766,
                                 "pair_passphrase": "dedicated-secret"}})
    try:
        async with _phone_client() as c:
            shared = await c.post("/api/lan/pair", json={"passphrase": PASSPHRASE})
            dedicated = await c.post("/api/lan/pair",
                                     json={"passphrase": "dedicated-secret"})
    finally:
        save_config({"lan_hosting": {"enabled": True, "port": 8766}})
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


async def test_pair_refuses_when_hosting_is_disabled(_clean):
    """Hosting OFF means the pairing surface does not exist (M6/M3): the
    route refuses before it even looks at the passphrase."""
    save_config({"lan_hosting": {"enabled": False, "port": 8766}})
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair", json={"passphrase": PASSPHRASE})
    # The lan trust class is gone entirely: the middleware answers before
    # the route's own 409 can (401 from the peer passphrase gate).
    assert res.status_code == 401


async def test_suppressed_hosting_kills_the_lan_trust_class_entirely(_clean, monkeypatch):
    """M4: YAAH_NO_HOSTING=1 (the headless server's --no-hosting) must
    disable the lan trust class even when the stored block says enabled
    and a marked listener somehow still sees traffic - no pairing, no
    token auth, phone rules off (loopback through the marked scope is
    trusted again, exactly like the primary listener)."""
    monkeypatch.setattr(lan_host, "suppressed", lambda: True)
    async with _phone_client() as c:
        pair = await c.post("/api/lan/pair", json={"passphrase": PASSPHRASE})
        with_token = await c.get("/api/conversations",
                                 headers={lan_host.TOKEN_HEADER: "stolen"})
    assert pair.status_code in (401, 403, 404)  # never 200
    assert with_token.status_code == 401
    result = lan_host.apply_config()
    assert result.get("suppressed") is True


# ---- the trust branch ------------------------------------------------------


async def test_paired_browser_reads_and_writes_local_routes(_clean):
    """The remote-control core: with a token, a LAN client gets the same
    /api/conversations reach the desktop UI has."""
    token = await _pair("phone")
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
    async with _phone_client() as c:
        res = await c.get("/api/conversations")
    assert res.status_code == 401


async def test_remote_peer_fail_closes_survive_the_lan_branch(_clean):
    """A marker-carrying PEER still cannot touch the local conversation
    namespace, even with the right passphrase - and never rides the lan
    trust class (M3)."""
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


async def test_loopback_still_needs_no_token(_clean):
    """Regression guard: the real desktop UI (loopback, unmarked scope)
    keeps its trust-based reach - the lan branch never gates it."""
    async with _desktop_client() as c:
        res = await c.get("/api/conversations")
    assert res.status_code == 200


async def test_a_loopback_request_on_the_lan_listener_still_needs_a_token(_clean):
    """The desktop's own browser pointed at the LAN port follows the phone
    rules: no special cases on that listener (#988 decision). This rides
    the REAL dispatcher, so the scope mark comes from production code -
    with the guard removed, this test fails (the DESKTOP address through
    the marked scope would otherwise be trusted)."""
    async with _desktop_client() as c:
        direct = await c.get("/api/conversations")
    assert direct.status_code == 200  # control: the unmarked desktop is trusted
    # S17 (round-2 review, id 4796198716): the phone-shaped client proves
    # non-loopback needs a token, but NOT that a LOOPBACK request on the
    # LAN port does - if the guard stopped overriding loopback trust,
    # this would still pass. A DESKTOP-addressed client through the real
    # dispatcher carries the production scope mark with a loopback
    # source: THAT is the case the guard exists for.
    async with _desktop_client() as c:
        res = await c.get(
            "/api/conversations",
            transport=lan_host.LanDispatchApp(app),
        ) if False else None
    transport = ASGITransport(app=lan_host.LanDispatchApp(app), client=DESKTOP)
    async with AsyncClient(transport=transport,
                           base_url=f"http://{LAN_HOST}:8766") as c:
        res = await c.get("/api/conversations")
    assert res.status_code == 401


async def test_the_lan_trust_class_does_not_exist_on_the_primary_listener(_clean):
    """M3/M6: /api/lan/pair and token auth are LAN-listener-only. The same
    request shape against the PRIMARY listener stays peer-gated."""
    async with _desktop_client() as c:
        pair = await c.post("/api/lan/pair", json={"passphrase": PASSPHRASE})
    assert pair.status_code == 404  # the route refuses non-LAN-listener callers
    # A token header is meaningless on the primary listener: loopback is
    # trusted (200) WITHOUT it, so the stolen token neither helps nor is
    # needed; from the PHONE side the unmarked request is peer-gated.
    async with _desktop_client() as c:
        unmarked_loopback = await c.get(
            "/api/conversations", headers={lan_host.TOKEN_HEADER: "stolen"})
    assert unmarked_loopback.status_code == 200  # loopback trust, not the token
    headers = {"X-Yaah-Remote": "1", "X-Yaah-Passphrase": PASSPHRASE}
    async with _phone_client() as c:
        peer_lane = await c.get(
            "/api/conversations", headers={**headers, lan_host.TOKEN_HEADER: "stolen"})
    assert peer_lane.status_code == 409  # peer fail-close, never the lan class


async def test_cross_origin_page_with_a_stolen_token_is_refused(_clean):
    """Defense in depth (#788 lesson): the token alone is not enough - an
    Origin that does not match the arrival origin is refused even though
    the session resolves."""
    token = await _pair("phone")
    async with _phone_client() as c:
        good = await c.get("/api/conversations",
                           headers={lan_host.TOKEN_HEADER: token,
                                    "Origin": f"http://{LAN_HOST}:8766"})
        evil = await c.get("/api/conversations",
                           headers={lan_host.TOKEN_HEADER: token,
                                    "Origin": "http://evil-note-app:9999"})
    assert good.status_code == 200
    assert evil.status_code == 401


async def test_a_refused_cross_origin_probe_does_not_refresh_presence(_clean):
    """Presence only moves behind the origin gate (review minor): the
    device's last_seen must not advance for a request the origin check
    rejects."""
    token = await _pair("phone")
    before = lan_host.list_sessions()[0]["last_seen"]
    async with _phone_client() as c:
        await c.get("/api/conversations",
                    headers={lan_host.TOKEN_HEADER: token,
                             "Origin": "http://evil-note-app:9999"})
    assert lan_host.list_sessions()[0]["last_seen"] == before


async def test_revoked_token_loses_reach_immediately(_clean):
    token = await _pair("phone")
    row = lan_host.list_sessions()[0]
    async with _desktop_client() as c:
        gone = await c.delete(f"/api/lan/sessions/{row['id']}")
        assert gone.status_code == 200
    async with _phone_client() as c:
        after = await c.get("/api/conversations",
                            headers={lan_host.TOKEN_HEADER: token})
    assert after.status_code == 401


async def test_a_paired_browser_cannot_manage_sessions_from_the_phone(_clean):
    token = await _pair("phone")
    headers = {lan_host.TOKEN_HEADER: token}
    async with _phone_client() as c:
        listing = await c.get("/api/lan/sessions", headers=headers)
        revoke = await c.delete("/api/lan/sessions/whatever", headers=headers)
    assert listing.status_code == 409
    assert revoke.status_code == 409


async def test_a_remote_peer_with_the_shared_passphrase_cannot_manage_sessions(_clean):
    """M1: the first cut checked only 'no lan session' - a marker-carrying
    peer rode that straight into the device list. Management is
    unmarked-desktop-only, full stop."""
    headers = {"X-Yaah-Remote": "1", "X-Yaah-Passphrase": PASSPHRASE}
    async with _phone_client() as c:
        listing = await c.get("/api/lan/sessions", headers=headers)
        revoke = await c.delete("/api/lan/sessions/whatever", headers=headers)
        apply = await c.post("/api/lan/apply", headers=headers)
    assert listing.status_code == 409
    assert revoke.status_code == 409
    assert apply.status_code == 409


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
    save_config({"remote": {"passphrase": PASSPHRASE},
                 "lan_hosting": {"enabled": True, "port": 8766}})
    async with _phone_client() as c:
        token = (await c.post("/api/lan/pair",
                              json={"passphrase": PASSPHRASE, "name": "phone"})).json()["token"]
    store_raw = json.loads((tmp_path / "lan_sessions.json").read_text(encoding="utf-8"))
    assert store_raw, "pairing must persist to its own store file"
    # Simulate a fresh process: empty the in-memory store, reload from disk.
    lan_host._sessions.clear()
    lan_host._loaded = False
    assert lan_host.resolve_session(token) is not None


async def test_stored_sessions_live_server_side_only(_clean):
    await _pair("phone")
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # Round-2 store split: config.json carries NO session rows at all -
    # the stale-write race class (id 4796198584) is gone by construction.
    assert "sessions" not in (raw.get("lan_hosting") or {})
    assert "token" not in json.dumps(raw.get("lan_hosting") or {})
    store_raw = json.loads(lan_host._sessions_path().read_text(encoding="utf-8"))
    assert store_raw and store_raw[0]["name"] == "phone"


async def test_heartbeat_persist_failure_does_not_block_an_authenticated_request(
    _clean, monkeypatch
):
    """Review minor (round-3 nitpick, lines 403-411): a failing store
    write must not 500 an authenticated LAN call. The failure is injected
    at the REAL writer - the lan_sessions.json store _persist_sessions
    writes through os.replace - not at save_config (which the store split
    took out of the heartbeat path entirely). The heartbeat swallow keeps
    the request alive; pair still reports durable-write failures."""
    token = await _pair("phone")

    # S15 (round-2 review, id 4796198725): pairing just persisted, so the
    # throttle window would skip the heartbeat entirely and the failure
    # would never fire - the test would pass vacuously. Zero the throttle
    # stamp so the request's heartbeat IS eligible.
    lan_host._last_persist = 0.0
    boom_calls = []
    real_persist = lan_host._persist_sessions

    def _failing_persist(*a, force=False, **k):
        boom_calls.append(1)
        return real_persist(*a, force=force, **k)

    monkeypatch.setattr(lan_host, "_persist_sessions", _failing_persist)

    class _BoomStore:
        def __enter__(self):
            raise OSError("disk on fire")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(lan_host, "_store_lock", _BoomStore())
    async with _phone_client() as c:
        res = await c.get("/api/conversations",
                          headers={lan_host.TOKEN_HEADER: token})
    assert res.status_code == 200
    assert boom_calls, "the heartbeat must reach _persist_sessions (no vacuous green)"


async def test_pair_reports_a_durable_write_failure(_clean, monkeypatch):
    """Unlike the heartbeat, pairing MUST report that the token did not
    stick: a 'success' that vanishes on restart is a lie."""
    real_replace = lan_host.os.replace

    def _boom(src, dst):
        raise OSError("disk on fire")

    monkeypatch.setattr(lan_host.os, "replace", _boom)
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair", json={"passphrase": PASSPHRASE})
    monkeypatch.setattr(lan_host.os, "replace", real_replace)
    assert res.status_code == 500
    assert res.json()["detail"]["code"] == "pair_not_persisted"
    # S9 (id 4796198589): the failed pair's row must NOT linger in
    # memory - a retry must not accumulate ghost devices.
    assert lan_host.active_session_count() == 0


# ---- config surface --------------------------------------------------------


async def test_config_get_shows_public_facts_never_sessions(_clean):
    await _pair("phone")
    async with _desktop_client() as c:
        res = await c.get("/api/config")
    blk = res.json()["lan_hosting"]
    assert blk["enabled"] is True
    assert blk["port"] == 8766
    assert blk["paired_devices"] == 1
    assert "sessions" not in blk
    assert "pair_passphrase" not in blk
    assert "token" not in json.dumps(blk)


async def test_config_get_masks_the_fallback_passphrase_from_lan_pages(_clean):
    """M2: a paired browser must not be able to read the Connect
    passphrase while it is the fallback pairing secret - otherwise it can
    re-pair itself after a revoke. The desktop view keeps the plaintext."""
    async with _desktop_client() as c:
        desktop = await c.get("/api/config")
    assert desktop.json()["remote"]["passphrase"] == PASSPHRASE
    token = await _pair("phone")
    async with _phone_client() as c:
        lan_view = await c.get("/api/config", headers={lan_host.TOKEN_HEADER: token})
    assert lan_view.json()["remote"]["passphrase"] == "set"
    # S2 (round-2 review, id 4796198683): ALWAYS masked on the LAN view -
    # with a dedicated passphrase set, the Connect secret still
    # authenticates peer requests and must never reach a browser.
    save_config({"lan_hosting": {"enabled": True, "port": 8766,
                                 "pair_passphrase": "dedicated-secret"}})
    async with _phone_client() as c:
        dedicated = await c.get("/api/config", headers={lan_host.TOKEN_HEADER: token})
    assert dedicated.json()["remote"]["passphrase"] == "set"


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
        float_port = await c.put("/api/config", json={"lan_hosting": {"port": 8766.9}})
        assert float_port.status_code == 422
        bool_port = await c.put("/api/config", json={"lan_hosting": {"port": True}})
        assert bool_port.status_code == 422
        ok = await c.put("/api/config",
                         json={"lan_hosting": {"enabled": True, "port": 8766}})
        assert ok.status_code == 200
        str_port = await c.put("/api/config", json={"lan_hosting": {"port": "8770"}})
        assert str_port.status_code == 200
    blk = load_config()["lan_hosting"]
    assert blk["enabled"] is True and blk["port"] == 8770
    # Round-2 store split: config.json carries no session rows - the
    # forged token exists nowhere on disk.
    assert "sessions" not in blk
    assert "token" not in json.dumps(blk)
    assert [entry[0] for entry in _no_listener] == ["apply", "firewall"] * 2


async def test_config_put_requires_the_desktop_for_lan_hosting(_clean):
    """M6: a peer passphrase or a lan token must not flip hosting config.
    Only unmarked loopback traffic may persist lan_hosting changes."""
    async with _phone_client() as c:
        token = (await c.post("/api/lan/pair",
                              json={"passphrase": PASSPHRASE})).json()["token"]
        by_token = await c.put("/api/config",
                               headers={lan_host.TOKEN_HEADER: token},
                               json={"lan_hosting": {"enabled": False}})
        by_peer = await c.put("/api/config",
                              headers={"X-Yaah-Remote": "1",
                                       "X-Yaah-Passphrase": PASSPHRASE},
                              json={"lan_hosting": {"enabled": False}})
    # The route-level guard answers both (the lan trust class is real for
    # the phone, so a plain 401 would be wrong there): desktop-only, 403.
    assert by_token.status_code == 403
    assert by_peer.status_code == 403
    assert load_config()["lan_hosting"]["enabled"] is True


async def test_config_put_mask_round_trips_the_pair_passphrase(_clean, _no_listener):
    save_config({"lan_hosting": {"pair_passphrase": "real-secret"}})
    async with _desktop_client() as c:
        res = await c.put("/api/config",
                          json={"lan_hosting": {"enabled": True,
                                                "pair_passphrase": "set"}})
    assert res.status_code == 200
    assert lan_host.pairing_passphrase() == "real-secret"


# ---- M8: shared agent state across the two loops ---------------------------


async def test_shared_event_set_marshals_to_the_owner_loop(_clean):
    """A cancel/steer event belongs to the loop that started the run. From
    a DIFFERENT loop (the LAN listener's), set() must marshal through
    call_soon_threadsafe so the owner loop's selector actually wakes -
    a raw set() from the wrong thread queues the callback silently."""
    import asyncio as aio
    import threading

    from backend.agent import loop as loop_mod

    owner = aio.new_event_loop()
    started = threading.Event()

    def _run_owner():
        aio.set_event_loop(owner)
        started.set()
        owner.run_forever()

    thread = threading.Thread(target=_run_owner, daemon=True)
    thread.start()
    assert started.wait(timeout=5)
    owner.call_soon_threadsafe(lambda: loop_mod._run_loops.__setitem__(
        4242, aio.get_running_loop()))
    for _ in range(50):
        if 4242 in loop_mod._run_loops:
            break
        await aio.sleep(0.02)

    # S16 (round-2 review, id 4796198733): ev.set() from ANY loop makes
    # is_set() true, so the old assertion passed even with marshaling
    # broken. The callback records which loop executed it; only the
    # OWNER loop's value proves marshaling worked.
    ran_on: list = []
    owner_loop_box: list = []

    def _probe():
        ran_on.append(aio.get_running_loop())

    owner.call_soon_threadsafe(lambda: owner_loop_box.append(aio.get_running_loop()))
    for _ in range(50):
        if owner_loop_box:
            break
        await aio.sleep(0.02)
    loop_mod.marshal_shared(4242, _probe)
    for _ in range(50):
        if ran_on:
            break
        await aio.sleep(0.02)

    owner.call_soon_threadsafe(lambda: loop_mod._run_loops.pop(4242, None))
    owner.call_soon_threadsafe(owner.stop)
    await aio.to_thread(thread.join, 5)
    owner.close()
    assert ran_on, "the callback must have run"
    assert ran_on[0] is owner_loop_box[0], (
        "the callback must execute on the OWNER loop, not the caller's - "
        "a raw cross-thread set() queues without waking the owner selector"
    )


async def test_no_registered_owner_means_a_direct_call(_clean):
    """Single-loop deployments and the whole existing suite: without a
    registry entry, marshal_shared is just fn(*args)."""
    from backend.agent import loop as loop_mod

    calls = []
    loop_mod.marshal_shared(999999, calls.append, "direct")
    assert calls == ["direct"]


async def test_bridge_routes_a_lan_request_onto_the_primary_loop(_clean, monkeypatch):
    """The M8 bridge: a request consumed on a NON-primary loop (the LAN
    listener's) while a primary loop is captured must execute the turn
    generator on the PRIMARY loop, with events crossing back to the
    caller's loop - and the run must unregister cleanly at the end."""
    import asyncio as aio
    import threading

    from backend.agent import loop as loop_mod
    from backend.main import _server_owned_tail

    async def fake_run_agent(*_a, **_k):
        loop_mod.register_run_loop(777)
        try:
            yield '{"type": "text", "text": "hi"}' + chr(10)
            yield '{"type": "done"}' + chr(10)
        finally:
            loop_mod.unregister_run_loop(777)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    primary = aio.new_event_loop()

    def _run_primary():
        aio.set_event_loop(primary)
        primary.run_forever()

    thread = threading.Thread(target=_run_primary, daemon=True)
    thread.start()
    monkeypatch.setattr("backend.main._primary_loop", primary)

    other = aio.new_event_loop()
    owner_loop_seen: list = []

    async def fake_with_registration():
        # mirror what the real run_agent does, but capture the loop it
        # runs on so the assertion can compare against the primary
        loop_mod.register_run_loop(777)
        owner_loop_seen.append(aio.get_running_loop())
        try:
            yield '{"type": "done"}' + chr(10)
        finally:
            loop_mod.unregister_run_loop(777)

    async def _consume():
        async for chunk in _server_owned_tail(777, fake_with_registration()):
            chunks.append(chunk)

    # #1223 review (Minor): the timeout runs INSIDE `other` - the old
    # shape timed the AWAIT of a to_thread worker, so a missing EOF left
    # the worker coroutine running and `other.close()` could raise
    # 'Cannot close a running event loop' instead of reporting the
    # timeout. The tail is closed on that loop, the worker is joined,
    # and only then is the loop closed.
    async def _run_with_timeout():
        tail = _server_owned_tail(777, fake_with_registration())
        try:
            await aio.wait_for(_drain_tail(tail), timeout=10)
        finally:
            await tail.aclose()

    async def _drain_tail(tail):
        async for chunk in tail:
            chunks.append(chunk)

    chunks: list = []
    worker_box: list = []

    def _run_worker():
        # The worker thread: run the scenario (timeout inside `other`),
        # then record the outcome for the join.
        try:
            other.run_until_complete(_run_with_timeout())
        except BaseException as e:  # noqa: BLE001 - reported after join
            worker_box.append(e)

    worker = threading.Thread(target=_run_worker, daemon=True)
    try:
        worker.start()
        # Join the worker with a bounded wait: a scenario that hangs
        # fails HERE (a clean timeout report), not in other.close().
        await aio.to_thread(worker.join, 15)
        assert not worker.is_alive(), \
            "the worker coroutine must finish (the in-loop timeout fires)"
        if worker_box:
            raise worker_box[0]
    finally:
        primary.call_soon_threadsafe(primary.stop)
        await aio.to_thread(thread.join, 5)
        # Join first, close second: a still-running worker would make
        # close() raise instead of reporting the real failure.
        if worker.is_alive():
            worker.join(timeout=5)
        if not other.is_running():
            other.close()
        else:
            # Still running: let the worker's own finally close it.
            pass
        primary.close()
    assert chunks and 'done' in chunks[-1]
    assert owner_loop_seen and owner_loop_seen[0] is primary, (
        "the run must execute on the PRIMARY loop, not the caller's")


# ---- M11: image URLs carry the token as a query parameter ------------------


async def test_image_get_accepts_the_token_as_a_query_parameter(_clean):
    """<img> tags cannot send headers (M11): on image paths ONLY, the
    token may travel as ?token=... - same session resolution, same
    origin gate. Passing the gate shows up as a NON-401 answer (the
    route itself may 404 for a bogus image id; the middleware is what
    would 401)."""
    token = await _pair("phone")
    async with _phone_client() as c:
        via_query = await c.get("/api/images/does-not-exist.png",
                                params={"token": token})
        via_header = await c.get("/api/images/does-not-exist.png",
                                 headers={lan_host.TOKEN_HEADER: token})
    assert via_query.status_code == via_header.status_code != 401


async def test_query_tokens_are_refused_outside_image_paths(_clean):
    """The query-param channel is image-only: on any other path it would
    put the token into access logs, so it must not authenticate there."""
    token = await _pair("phone")
    async with _phone_client() as c:
        res = await c.get("/api/conversations", params={"token": token})
    assert res.status_code == 401


# ---- round-2 (post-merge) review fixes: pins --------------------------------


async def test_a_paired_browser_cannot_change_the_connect_passphrase(_clean):
    """S1 (round-2, 4796198695): while the Connect passphrase works as the
    fallback pairing secret, a paired browser must not rotate it through
    remote.* - that is a credential change from the phone. Peers are
    refused equally. #1014: the LAN config allowlist now refuses ALL
    non-allowlisted keys (including remote.*), so the unrelated-key
    case is also 403 — the per-key passphrase check is a second layer
    that fires only on the primary listener (peer) path."""
    async with _phone_client() as c:
        token = (await c.post("/api/lan/pair",
                              json={"passphrase": PASSPHRASE})).json()["token"]
        by_token = await c.put("/api/config",
                               headers={lan_host.TOKEN_HEADER: token},
                               json={"remote": {"passphrase": "rotated"}})
        by_peer = await c.put("/api/config",
                              headers={"X-Yaah-Remote": "1",
                                       "X-Yaah-Passphrase": PASSPHRASE},
                              json={"remote": {"passphrase": "rotated"}})
        unrelated = await c.put("/api/config",
                                headers={lan_host.TOKEN_HEADER: token},
                                json={"remote": {"hosting_enabled": True}})
    assert by_token.status_code == 403
    assert by_peer.status_code == 403
    # #1014: 'remote' is not on the LAN config allowlist, so the whole
    # request is refused before the per-key passphrase check fires.
    assert unrelated.status_code == 403
    assert lan_host.pairing_passphrase() == PASSPHRASE


async def test_bind_failure_is_reported_and_retriable(_clean, monkeypatch, tmp_path):
    """M9: a bind failure (port already taken) must surface as an error
    result so Settings can show it and the same port can be retried -
    never a silent fire-and-forget that reports ok and stays down."""
    import socket as socket_mod

    # the blocker must hold 0.0.0.0 - a 127.0.0.1 bind does NOT conflict
    # with the listener's wildcard bind on Windows
    blocker = socket_mod.socket()
    blocker.setsockopt(socket_mod.SOL_SOCKET, socket_mod.SO_REUSEADDR, 1)
    blocker.bind(("0.0.0.0", 0))
    port = blocker.getsockname()[1]
    blocker.listen(1)
    try:
        conflict = await asyncio.to_thread(lan_host._server.start, port)
        assert conflict.get("ok") is False, conflict
        assert conflict.get("error"), "the failure must carry a message"
        # after the failed attempt, manager state is clean for a retry
        retry = await asyncio.to_thread(lan_host._server.start, port)
        assert retry.get("ok") is False  # still conflicting
    finally:
        blocker.close()
        await asyncio.to_thread(lan_host._server._stop_locked)


async def test_a_zombie_lan_port_never_grants_loopback_trust(_clean, monkeypatch):
    """S8 (round-2, 4796198654): with hosting OFF, a loopback request on
    the (still-accepting) LAN port gets PHONE rules - no desktop-local
    treatment, no pairing, just the passphrase gate."""
    save_config({"lan_hosting": {"enabled": False, "port": 8766}})
    transport = ASGITransport(app=lan_host.LanDispatchApp(app), client=DESKTOP)
    async with AsyncClient(transport=transport,
                           base_url=f"http://{LAN_HOST}:8766") as c:
        res = await c.get("/api/conversations")
    assert res.status_code == 401


async def test_a_refused_claim_leaves_no_owner_loop_entry(_clean, monkeypatch):
    """S10 (round-2, 4796198612): a run that never acquires its claim
    (busy) must not register - or overwrite - an owner-loop entry."""
    import asyncio as aio

    from backend.agent import loop as loop_mod

    loop_mod._run_loops[31337] = aio.get_running_loop()  # a "live" run
    events = []

    # The REAL claim machinery: _try_begin_run_excluding_remote_lease
    # (SQLite BEGIN IMMEDIATE + lease check) must refuse while the live
    # run holds 31337 in _running_convs, and run_agent must yield the
    # busy error WITHOUT registering its loop over the live entry.
    loop_mod._running_convs.add(31337)
    try:
        async for chunk in loop_mod.run_agent(
            31337, "second turn", workspace="", persist_user=False
        ):
            events.append(chunk)
    finally:
        loop_mod._running_convs.discard(31337)
    assert any('"kind": "busy"' in chunk for chunk in events), (
        "the attempt must be refused by the real claim path, not just skipped"
    )
    assert loop_mod._run_loops.get(31337) is aio.get_running_loop(), (
        "the live entry must survive an unclaimed attempt"
    )


async def test_an_answer_reports_ok_only_when_delivered(_clean):
    """S11 (round-2, 4796198600): ok must mean the future WAS settled -
    two concurrent answers cannot both claim success. Round-3: the
    verdict is the awaited tri-state, and a lost race past the deadline
    retires the question (returns False) while a race INSIDE the
    deadline does not."""
    import asyncio as aio

    from backend.agent import loop as loop_mod

    fut = aio.get_running_loop().create_future()
    loop_mod._pending_answers["5:call-1"] = fut
    try:
        first = await loop_mod.resolve_answer(5, "call-1", "answer-a")
        second = await loop_mod.resolve_answer(5, "call-1", "answer-b")
        assert first is True
        assert second is False, "the second answer must not claim ok"
        assert fut.result() == "answer-a"
    finally:
        loop_mod._pending_answers.pop("5:call-1", None)


async def test_a_superscript_port_string_422s_cleanly(_clean):
    """S12 (round-2, 4796198702): isdigit() accepts superscript digits
    that int() rejects - the ValueError must map to the 422, not leak."""
    async with _desktop_client() as c:
        # a true superscript (No category): isdigit() True, int() ValueError
        res = await c.put("/api/config",
                          json={"lan_hosting": {"port": chr(0x00B2) + "766"}})
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "invalid_lan_hosting_port"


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
    sent.clear()
    await dispatcher(
        {"type": "http", "method": "GET", "path": "/chat/123"}, receive, send
    )
    assert sent[0]["status"] == 200, "the SPA deep link itself must serve the index"
    assert b"thin client" in sent[1]["body"]
    sent.clear()
    await dispatcher(
        {"type": "http", "method": "GET", "path": "/../secrets.txt"}, receive, send
    )
    assert sent[0]["status"] == 403, "a traversal attempt must be refused, never the SPA fallback"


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


# ---- round-3 review (PR #1003, ids 47968331xx) -----------------------------


async def test_an_unconfirmed_delivery_cannot_apply_after_the_503(
    _clean, monkeypatch
):
    """Round-4 bot correction (thread 4796833143): a timed-out delivery's
    callback can still sit QUEUED on the owner loop - if it ran later it
    would apply an answer the caller was told was not confirmed, and a
    retry would race it. REAL two-loop regression, no delivery stub: the
    owner loop is parked inside a callback while the delivery is in
    flight, the attempt times out and is disarmed, the queued callback
    then REALLY runs on the owner loop - and must be a verified no-op -
    and the retry's answer is the one that lands."""
    import asyncio as aio
    import threading

    from backend.agent import loop as loop_mod

    monkeypatch.setattr(loop_mod, "_DELIVERY_TIMEOUT", 0.1)
    owner = aio.new_event_loop()
    threading.Thread(target=owner.run_forever, daemon=True).start()
    owner.call_soon_threadsafe(
        lambda: loop_mod._run_loops.__setitem__(4242, aio.get_running_loop())
    )
    for _ in range(50):
        if 4242 in loop_mod._run_loops:
            break
        await aio.sleep(0.02)

    fut = aio.get_running_loop().create_future()
    loop_mod._pending_answers["4242:late"] = fut
    park = threading.Event()

    def _park_owner():
        park.wait()  # the owner is busy/wedged while delivery is in flight

    try:
        owner.call_soon_threadsafe(_park_owner)
        await aio.sleep(0.05)  # let the owner actually enter the park

        delivery = aio.ensure_future(
            loop_mod.resolve_answer(4242, "late", "original answer")
        )
        verdict = await aio.wait_for(delivery, timeout=5)
        assert verdict is None, "the parked owner must yield unconfirmed"
        # Disarmed BEFORE the 503-shaped verdict; question not retired.
        assert not fut.done()
        assert "4242:late" in loop_mod._pending_answers

        # The retry goes through the REAL marshal path too; both the
        # disarmed callback and the retry callback are queued on the
        # parked owner loop right now.
        retry = aio.ensure_future(
            loop_mod.resolve_answer(4242, "late", "the retry answer")
        )
        await aio.sleep(0.05)  # let the retry queue behind the first
        park.set()  # the owner wakes and runs BOTH queued callbacks
        assert await aio.wait_for(retry, timeout=5) is True
        # The load-bearing assertion: the TIMED-OUT attempt never applied
        # - the retry's answer won the future.
        assert fut.result() == "the retry answer"
    finally:
        loop_mod._pending_answers.pop("4242:late", None)
        park.set()
        owner.call_soon_threadsafe(lambda: loop_mod._run_loops.pop(4242, None))
        owner.call_soon_threadsafe(owner.stop)
        await aio.sleep(0.1)
        owner.close()


async def test_an_unreadable_store_blocks_writes_until_it_loads(_clean):
    """Round-3 review (4796833120): a temporarily UNREADABLE store is
    not an EMPTY store. The old code marked the map loaded and let the
    next pairing persist an only-new-session file over the existing
    one - every previously paired device silently dropped its pairing.
    Writes stay held off until the store actually loads."""
    store = lan_host._sessions_path()
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{not json at all", encoding="utf-8")
    lan_host._sessions.clear()
    lan_host._loaded = False
    try:
        with pytest.raises(OSError):
            lan_host.pair(PASSPHRASE, "new phone")
        # The unreadable file was NOT replaced by a new-session store.
        assert store.read_text(encoding="utf-8") == "{not json at all"
        # Once the file reads fine again, its device is live and a
        # write may proceed.
        store.write_text(
            '[{"token": "t-old", "id": "old1", "name": "old phone", '
            '"created": 1, "last_seen": 1}]',
            encoding="utf-8",
        )
        lan_host._sessions.clear()
        lan_host._loaded = False
        lan_host._load_sessions()
        assert lan_host.resolve_session("t-old") is not None
        row = lan_host.pair(PASSPHRASE, "new phone")
        assert row is not None
    finally:
        lan_host._sessions.clear()
        lan_host._loaded = True  # _clean teardown expects the isolated state


async def test_an_answer_after_the_deadline_cannot_be_applied(_clean, monkeypatch):
    """Round-3 review (4796833143): timeout and delivery are mutually
    exclusive. The callback is withheld past the deadline; the endpoint
    must NOT return 409-and-later-apply. The run's own teardown pops the
    future, so the registry entry stays and the pending question outlives
    the refused request."""
    import asyncio as aio

    from backend.agent import loop as loop_mod

    fut = aio.get_running_loop().create_future()
    loop_mod._pending_answers["5:call-9"] = fut
    real = loop_mod.marshal_delivery_async

    async def with_held(*a, **k):
        await aio.sleep(10)  # owner loop never runs the callback in time

    monkeypatch.setattr(loop_mod, "marshal_delivery_async", with_held)
    monkeypatch.setattr(loop_mod, "_DELIVERY_TIMEOUT", 0.05)
    try:
        verdict = await loop_mod.resolve_answer(5, "call-9", "late answer")
        assert verdict is None, "unconfirmed delivery must NOT claim False"
        # The 409-and-later-apply hole would have popped the future here.
        assert "5:call-9" in loop_mod._pending_answers, (
            "the question must stay pending - a raced delivery could still apply"
        )
        # A retry during the same run gets the question, never a 409.
        monkeypatch.setattr(loop_mod, "marshal_delivery_async", real)
        retry = await loop_mod.resolve_answer(5, "call-9", "the real answer")
        assert retry is True
        assert fut.result() == "the real answer"
    finally:
        loop_mod._pending_answers.pop("5:call-9", None)


async def test_marshal_delivery_runs_on_the_owner_loop_without_blocking(
    _clean,
):
    """Round-3 review (4796833133): cross-loop delivery must await its
    acknowledgement instead of blocking the caller's loop, and the
    callback must still execute on the OWNER loop. The caller loop is
    DRIVEN THROUGHOUT the owner's deliberate 0.2s delay and its tick
    count is asserted - the old done.wait(5) form would freeze it
    completely."""
    import asyncio as aio
    import threading

    from backend.agent import loop as loop_mod

    owner = aio.new_event_loop()
    threading.Thread(target=owner.run_forever, daemon=True).start()
    owner_loop_ref: list = []
    owner.call_soon_threadsafe(lambda: (
        loop_mod._run_loops.__setitem__(4242, aio.get_running_loop()),
        owner_loop_ref.append(aio.get_running_loop()),
    ))
    for _ in range(50):
        if owner_loop_ref:
            break
        await aio.sleep(0.02)
    assert owner_loop_ref, "owner loop must be registered"

    ran_on: list = []

    def _probe():
        # Run INSIDE the owner loop's callback: a deliberate 0.2s stall
        # there used to be a 0.2s full freeze of the caller's loop.
        time.sleep(0.2)
        ran_on.append(aio.get_running_loop())

    # Drive from a SECOND thread/loop, like the LAN listener's loop.
    other = aio.new_event_loop()
    threading.Thread(target=other.run_forever, daemon=True).start()

    async def _scenario():
        delivery = aio.ensure_future(
            loop_mod.marshal_delivery_async(4242, _probe)
        )
        ticks = 0
        while not delivery.done():
            await aio.sleep(0.01)
            ticks += 1
        verdict = await delivery
        return ticks, verdict

    ticks, verdict = aio.run_coroutine_threadsafe(_scenario(), other).result(
        timeout=10
    )
    assert verdict is True
    # The caller loop kept servicing timers THROUGHOUT the owner stall:
    # with a 0.2s owner delay, a blocked loop would tick ~0 times.
    assert ticks >= 10, (
        f"the caller loop froze during cross-loop delivery (ticks={ticks})"
    )
    assert ran_on and ran_on[0] is owner_loop_ref[0], (
        "the callback must execute on the OWNER loop, not the caller's"
    )
    owner.call_soon_threadsafe(lambda: loop_mod._run_loops.pop(4242, None))
    owner.call_soon_threadsafe(owner.stop)
    other.call_soon_threadsafe(other.stop)
    await aio.sleep(0.1)
    owner.close()
    other.close()


async def test_a_port_change_stops_the_old_listener_after_the_new_bind(_clean, monkeypatch):
    """Round-3 review (4796833129): a successful re-bind onto a NEW port
    must retire the snapshot listener - the old code returned and left
    port A live and unmanaged (no later disable or shutdown could stop
    it). The saved listener stays INTACT when the new bind fails (M9)."""
    import threading

    import uvicorn

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False
            self.force_exit = False

        def run(self):
            pass

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    mgr = lan_host._LanServer()
    old_server = FakeServer(None)
    old_thread = threading.Thread(target=lambda: None, daemon=True)
    old_thread.start()
    mgr._server, mgr._thread, mgr._port = old_server, old_thread, 8766
    monkeypatch.setattr(mgr, "_wait_started", lambda timeout: True)

    res = mgr.start(8899)
    assert res["ok"] is True
    assert mgr._port == 8899
    assert mgr._server is not old_server
    assert old_server.should_exit is True, (
        "the displaced listener must be stopped, not left live and unmanaged"
    )


async def test_a_failed_rebind_keeps_the_saved_listener(_clean, monkeypatch):
    """The M9 counterpart the round-3 fix must preserve: a failed re-bind
    restores the snapshot and must NOT stop the still-running listener."""
    import threading

    import uvicorn

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False
            self.force_exit = False

        def run(self):
            pass

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    mgr = lan_host._LanServer()
    old_server = FakeServer(None)
    old_thread = threading.Thread(target=lambda: None, daemon=True)
    old_thread.start()
    mgr._server, mgr._thread, mgr._port = old_server, old_thread, 8766
    monkeypatch.setattr(mgr, "_wait_started", lambda timeout: False)

    res = mgr.start(8899)
    assert res["ok"] is False
    assert mgr._server is old_server and mgr._port == 8766
    assert old_server.should_exit is False, (
        "the saved listener must survive a failed re-bind"
    )


async def test_a_network_peer_cannot_change_the_connect_passphrase(_clean):
    """Round-3 review (4796833160): the passphrase write-guard keyed on
    the X-Yaah-Remote / lan-listener markers missed the THIRD caller
    class - a non-loopback client that authenticates with
    X-Yaah-Passphrase alone (the middleware classifies it a remote peer,
    but neither marker is present). The write must be refused and the
    stored secret untouched."""
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(
        transport=ASGITransport(app=app, client=PHONE),
        base_url=f"http://{LAN_HOST}:8765",
    ) as c:
        res = await c.put(
            "/api/config",
            json={"remote": {"passphrase": "peer-owned-secret"}},
            headers={"x-yaah-passphrase": PASSPHRASE},
        )
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "remote_passphrase_desktop_only"
    assert load_config()["remote"]["passphrase"] == PASSPHRASE


async def test_the_desktop_loopback_can_still_change_the_connect_passphrase(_clean):
    """The guard's allowed path: an unmarked loopback desktop write keeps
    working (this is the Settings -> Connect flow)."""
    async with _desktop_client() as c:
        res = await c.put("/api/config",
                          json={"remote": {"passphrase": "rotated-secret"}})
    assert res.status_code == 200
    assert load_config()["remote"]["passphrase"] == "rotated-secret"


async def test_a_peer_can_still_update_unrelated_remote_keys(_clean):
    """The guard is scoped to the passphrase only: a peer's permitted
    unrelated remote updates keep working."""
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(
        transport=ASGITransport(app=app, client=PHONE),
        base_url=f"http://{LAN_HOST}:8765",
    ) as c:
        res = await c.put(
            "/api/config",
            json={"remote": {"full_access": True}},
            headers={"x-yaah-passphrase": PASSPHRASE},
        )
    assert res.status_code == 200


async def test_a_full_queue_disconnect_detaches_the_tail_not_the_run(_clean, monkeypatch):
    """#1201 (ADR-0036) inverts the old round-3 guarantee (4796833151):
    a phone disconnect while the tail queue is FULL must not strand the
    tail's shutdown (the queue is marked closed and the DONE write has a
    bounded exit), but the RUN must survive - the driver task on the
    primary loop keeps consuming the generator to completion, and its
    finally runs only when the RUN ends, not when the client leaves.
    Under the pre-#1201 shape this sequence closed the run (the old
    test asserted exactly that); now it must complete instead."""
    import asyncio as aio
    import threading

    from backend.main import _server_owned_tail

    primary = aio.new_event_loop()
    # #1223 review: the thread is RETAINED - the finally joins it after
    # the stop, so close() cannot race a still-running run_forever.
    primary_thread = threading.Thread(target=primary.run_forever, daemon=True)
    primary_thread.start()
    monkeypatch.setattr("backend.main._primary_loop", primary)

    finally_ran: list = []
    completed: list = []
    # #1222 review (Minor): the producer must OUTRUN the bounded queue
    # (512 slots) so the disconnect genuinely happens against a FULL
    # tail - the old 300-event source could never fill it, and the test
    # passed even when a driver stalled only on a full queue. The
    # producer's own counter is the checkpoint: when it reaches the
    # capacity the queue is full and the next put parks (backpressure).
    produced = []
    produced_at_disconnect: list[int] = []

    async def fake_agen():
        try:
            for i in range(700):  # > the 512-slot handoff queue
                yield f'{{"type": "text", "i": {i}}}' + chr(10)
                produced.append(i)
                await aio.sleep(0)
            completed.append(True)
        finally:
            finally_ran.append(True)

    # `other` runs ONLY via run_until_complete in a worker thread, the
    # same pattern as the existing bridge test (a pre-running run_forever
    # loop would reject a nested run_until_complete).
    other = aio.new_event_loop()

    import backend.main as _main_mod

    # #1223 review (Minor): the timeout runs INSIDE `other` (the old
    # shape timed the AWAIT of the to_thread worker - a missing EOF left
    # the worker running and close() could raise instead of reporting
    # the timeout), the tail is closed on that loop, and the worker is
    # joined before the loop closes.
    result_box: list = []
    error_box: list = []

    async def _scenario():
        wrapper = _server_owned_tail(777, fake_agen())
        try:
            first = await aio.wait_for(wrapper.__anext__(), timeout=15)
            # #1222 review (button-up, test-shape): wait for the PARK
            # checkpoint instead of sleeping - the queue is full AND a
            # put is genuinely in flight when the checkpoint fires. The
            # consumer reads only `first`, so nothing drains - the park
            # is real.
            # #1222 review (button-up, test-shape, round 2): the
            # checkpoint is read AFTER the first event (the tail
            # publishes it when its first bounded put parks), and the
            # producer-count check moves INSIDE the scenario - before
            # aclose() - so it proves the queue was full AT DISCONNECT
            # time, not after the producer ran on.
            park = _main_mod._last_tail_park
            assert park is not None, "the tail must publish its park checkpoint"
            # #1223 review (Minor): the checkpoint result is ASSERTED,
            # not discarded - a False return (no write parked within
            # the window) would pass silently, and the producer count
            # alone does not prove the NEXT write actually parked.
            parked = await aio.wait_for(aio.to_thread(park.wait, 5.0), timeout=10)
            assert parked, "the tail's bounded put must reach the park checkpoint"
            # The checkpoint fired: the queue is full and a put is parked.
            # Record the count HERE (before the disconnect), not after.
            produced_at_disconnect.append(len(produced))
            # #1223 review (Minor): the disconnect itself is bounded -
            # a teardown that hangs fails as a timeout, not a hung suite.
            await aio.wait_for(wrapper.aclose(), timeout=10)
            result_box.append(first)
        finally:
            await aio.wait_for(wrapper.aclose(), timeout=10)

    def _run_worker():
        try:
            other.run_until_complete(_scenario())
        except BaseException as e:  # noqa: BLE001 - reported after join
            error_box.append(e)

    worker = threading.Thread(target=_run_worker, daemon=True)
    worker.start()
    try:
        # #1223 review: the join budget must cover the scenario's
        # sequential in-loop timeouts (15 + 10 + 10), or the join can
        # expire before the scenario's own bound fires.
        await aio.to_thread(worker.join, 45)
        assert not worker.is_alive(), \
            "the worker coroutine must finish (the in-loop timeout fires)"
        if error_box:
            raise error_box[0]
        first = result_box[0]
        assert "i" in first
        # #1222 review (button-up, test-shape): the count is checked AT
        # DISCONNECT time (recorded inside the scenario before aclose),
        # not after the producer ran on - the old shape could reach 512
        # after the disconnect and still pass.
        assert produced_at_disconnect and produced_at_disconnect[0] >= 512, \
            "the test must exercise a FULL handoff queue, not a shallow one"
        # The run must COMPLETE on the primary loop despite the
        # disconnect. (completed is a plain list - cross-loop safe; the
        # primary loop is stopped only AFTER this assertion - see the
        # finally below.)
        for _ in range(100):
            if completed:
                break
            await aio.sleep(0.05)
        assert completed, "the driver must consume the run to completion"
        assert finally_ran == [True], \
            "the run's finally runs at RUN end, once"
    finally:
        # #1223 review: cleanup runs on EVERY path - a worker error, a
        # join timeout, or a failed assertion below. The primary loop
        # stays ALIVE until here: the driver task on it keeps consuming
        # the run, and the completion assertions above must be able to
        # observe that (a loop stopped before them wedges the driver
        # mid-drain and reports a false failure). `other` is closed
        # only after its worker has exited - a running worker would
        # make close() raise and mask the real failure.
        if worker.is_alive():
            worker.join(timeout=5)
        if not worker.is_alive():
            other.close()
        primary.call_soon_threadsafe(primary.stop)
        # #1223 review: join the primary THREAD after the stop - the
        # 0.1s sleep does not guarantee run_forever has returned, and
        # close() under a still-running loop can raise and mask the
        # original failure. A timed-out join is reported SEPARATELY:
        # raising inside `finally` would replace an active test
        # failure as the propagated exception, so the teardown failure
        # is printed and the original failure (or a clean pass) still
        # propagates.
        await aio.to_thread(primary_thread.join, 5)
        if primary_thread.is_alive():
            # The loop is STILL RUNNING: close() under it raises and
            # would mask the original failure - leave the loop open
            # (the daemon thread dies with the process). The teardown
            # timeout FAILS the test when no earlier failure is active
            # (sys.exc_info() in the finally shows the in-flight
            # exception); when one IS active, it is reported separately
            # on stderr and the original failure still propagates.
            if sys.exc_info()[0] is None:
                raise RuntimeError(
                    "the primary loop thread did not stop within 5s - "
                    "the loop was left running (teardown failure)")
            print("WARNING: the primary loop thread did not stop within "
                  "5s - the loop was left running (teardown failure)",
                  file=sys.stderr)
        else:
            primary.close()


async def test_token_less_image_get_gets_a_structured_denial(_clean, monkeypatch, tmp_path):
    """#1024: a plain <img> src (no header possible, no ?token= query) on
    the LAN listener must be refused with a machine-readable code, not
    the generic 'wrong passphrase' string - the denial names the real
    cause (the image URL carries no session)."""
    from backend.agent import imagedata

    monkeypatch.setattr(imagedata, "IMAGES_ROOT", tmp_path)
    (tmp_path / "pic.png").write_bytes(b"\x89PNG fake")
    token = await _pair("phone")
    async with _phone_client() as c:
        # The M11 channel still works.
        ok = await c.get("/api/images/pic.png", params={"token": token})
        assert ok.status_code == 200
        # Exactly what a plain <img src="/api/images/pic.png"> sends.
        bare = await c.get("/api/images/pic.png")
    assert bare.status_code == 401
    detail = bare.json()["detail"]
    assert detail["code"] == "lan_image_session_missing"
    assert "token" in detail["message"]


def test_heartbeat_persist_throttle_is_per_session(_clean, monkeypatch, tmp_path):
    """#1025: the persist throttle keys per SESSION, not process-global.
    Two devices stamping inside one window must BOTH reach disk; the old
    global stamp dropped every but one session per 60s. The steady-state
    idle suppression (no movement -> no write) must still hold."""
    import json as json_mod

    monkeypatch.setattr(lan_host, "_sessions_path",
                        lambda: tmp_path / "lan_sessions.json")
    lan_host._sessions.clear()
    lan_host._persisted_seen.clear()
    lan_host._loaded = True
    lan_host._sessions["tokA"] = {"token": "tokA", "id": "a",
                                  "name": "phone-a", "created": 1.0,
                                  "last_seen": 1.0}
    lan_host._sessions["tokB"] = {"token": "tokB", "id": "b",
                                  "name": "phone-b", "created": 1.0,
                                  "last_seen": 1.0}
    # Device A stamps and persists (consumes no window for B anymore).
    lan_host._sessions["tokA"]["last_seen"] = 100.0
    lan_host._persist_sessions()
    # Device B stamps inside the SAME window: its own durable value is
    # still 1.0, so the interval test fires and the snapshot lands.
    lan_host._sessions["tokB"]["last_seen"] = 100.0
    lan_host._persist_sessions()
    disk = json_mod.loads((tmp_path / "lan_sessions.json").read_text("utf-8"))
    stamps = {row["name"]: row["last_seen"] for row in disk}
    assert stamps["phone-a"] == 100.0
    assert stamps["phone-b"] == 100.0, "device B's stamp was dropped"

    # Steady state: no movement, no writes.
    writes = []
    real_replace = lan_host.os.replace

    def _counting(a, b):
        writes.append(1)
        return real_replace(a, b)

    monkeypatch.setattr(lan_host.os, "replace", _counting)
    for _ in range(5):
        lan_host._persist_sessions()
    assert writes == [], "an idle heartbeat must not write"


async def test_a_slow_reader_still_gets_eof_after_a_full_queue_drains(_clean, monkeypatch):
    """#1222 review (Major): the LAN handoff's end-of-stream signal must
    survive a full queue. The pre-fix shape wrote the _DONE sentinel into
    the bounded 512-slot queue with a 0.5s timeout and dropped it on
    Full - a driver that finished while the queue was occupied, and a
    reader paused past the timeout, lost the ONLY end signal and then
    polled an empty queue forever. Completion is now a flag the reader
    checks after draining the buffered data; this test reproduces the
    wedge: flood the queue past capacity, let the run COMPLETE while the
    reader is away, then resume - the reader must get every buffered
    event AND a clean end (the generator returns), not a hang."""
    import asyncio as aio
    import threading

    from backend.main import _server_owned_tail

    primary = aio.new_event_loop()
    # #1223 review: the thread is RETAINED - the finally joins it after
    # the stop, so close() cannot race a still-running run_forever.
    primary_thread = threading.Thread(target=primary.run_forever, daemon=True)
    primary_thread.start()
    monkeypatch.setattr("backend.main._primary_loop", primary)

    import backend.main as _main_mod

    completed: list = []
    # #1222 review (button-up, test-shape): 513 events, not 700. With
    # 700 the backpressure keeps the producer parked INSIDE the queue,
    # so the driver cannot FINISH while the reader is paused - the test
    # would exercise a different interleaving than the original case
    # (driver completes with the queue full). 513 = one event read +
    # 512 slots: the queue fills exactly, the driver finishes, and the
    # EOF attempt happens while the queue is still full.
    async def fake_agen():
        try:
            for i in range(513):
                yield f'{{"type": "text", "i": {i}}}' + chr(10)
                await aio.sleep(0)
            completed.append(True)
        finally:
            pass

    other = aio.new_event_loop()
    result_box: list = []
    error_box: list = []

    async def _scenario():
        wrapper = _server_owned_tail(778, fake_agen())
        try:
            # #1223 review: the first read is bounded IN-LOOP (the old
            # shape awaited it unbounded - a tail that never produced
            # left the worker running after the join timed out).
            first = await aio.wait_for(wrapper.__anext__(), timeout=15)
            # The reader goes away: no one drains the queue while the
            # driver floods it and then FINISHES (the run completes
            # entirely while the queue is full - the pre-fix _DONE
            # write hits QueueFull).
            # #1223 review (Minor): wait for the run's completion AND
            # the pump's EOF ATTEMPT (the published checkpoint, set
            # after the sentinel write + close flag) - NOT the
            # generator's end, which fires BEFORE the pump tries. A
            # sentinel-only implementation can no longer pass by
            # freeing a slot before the attempt.
            for _ in range(500):
                if completed and _main_mod._last_tail_eof is not None \
                        and _main_mod._last_tail_eof.is_set():
                    break
                await aio.sleep(0.01)
            assert _main_mod._last_tail_eof is not None \
                and _main_mod._last_tail_eof.is_set(), \
                "the pump's EOF attempt must have happened before the resume"
            # Resume: drain the tail to its end. The pre-fix shape
            # blocked here forever (the sentinel was dropped); the
            # in-loop bound turns a regression into a failure instead
            # of a hung suite (#1223 review: the drain itself is
            # bounded ON `other`, not by the worker join alone).
            got = [first]

            async def _drain():
                async for item in wrapper:
                    got.append(item)

            await aio.wait_for(_drain(), timeout=20)
            result_box.append(got)
        finally:
            await aio.wait_for(wrapper.aclose(), timeout=10)

    def _run_worker():
        try:
            other.run_until_complete(_scenario())
        except BaseException as e:  # noqa: BLE001 - reported after join
            error_box.append(e)

    worker = threading.Thread(target=_run_worker, daemon=True)
    worker.start()
    try:
        # #1223 review: the join budget covers the scenario's sequential
        # in-loop timeouts (15 first-read + 20 drain + 10 aclose).
        await aio.to_thread(worker.join, 50)
        assert not worker.is_alive(), \
            "the worker coroutine must finish (the in-loop timeout fires)"
        if error_box:
            raise error_box[0]
        got = result_box[0]
        # The reader observed completion: the run finished while it was
        # away.
        assert completed, "the run must complete while the reader is paused"
        # #1223 review (Minor): assert the COMPLETE event sequence -
        # every buffered event arrived, in order - not just the length
        # and the last item.
        expected = [f'{{"type": "text", "i": {i}}}' + chr(10)
                    for i in range(513)]
        assert [g.strip() for g in got] == [e.strip() for e in expected], \
            f"every event must arrive in order (got {len(got)})"
        assert got[-1].strip().endswith('"i": 512}'), got[-1]
    finally:
        # #1223 review: cleanup runs on EVERY path - a worker error, a
        # join timeout, or a failed assertion above. The primary loop
        # stays ALIVE until here (the driver task on it keeps consuming
        # the run; the assertions above must observe that). `other` is
        # closed only after its worker has exited - a running worker
        # would make close() raise and mask the real failure.
        if worker.is_alive():
            worker.join(timeout=5)
        if not worker.is_alive():
            other.close()
        primary.call_soon_threadsafe(primary.stop)
        # #1223 review: join the primary THREAD after the stop - the
        # 0.1s sleep does not guarantee run_forever has returned, and
        # close() under a still-running loop can raise and mask the
        # original failure. A timed-out join is reported SEPARATELY:
        # raising inside `finally` would replace an active test
        # failure as the propagated exception, so the teardown failure
        # is printed and the original failure (or a clean pass) still
        # propagates.
        await aio.to_thread(primary_thread.join, 5)
        if primary_thread.is_alive():
            # The loop is STILL RUNNING: close() under it raises and
            # would mask the original failure - leave the loop open
            # (the daemon thread dies with the process). The teardown
            # timeout FAILS the test when no earlier failure is active
            # (sys.exc_info() in the finally shows the in-flight
            # exception); when one IS active, it is reported separately
            # on stderr and the original failure still propagates.
            if sys.exc_info()[0] is None:
                raise RuntimeError(
                    "the primary loop thread did not stop within 5s - "
                    "the loop was left running (teardown failure)")
            print("WARNING: the primary loop thread did not stop within "
                  "5s - the loop was left running (teardown failure)",
                  file=sys.stderr)
        else:
            primary.close()
