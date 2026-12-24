"""#1182 - the run event hub: one WebSocket fan-out for every run's live events.

The load-bearing guarantees under test:
1. The hub fans one run event out to every subscriber of the conversation
   and to nobody else (per-conversation isolation).
2. A run's events reach the hub through the ONE tap in run_agent - the
   initiating client's NDJSON response is untouched (dual-path).
3. /ws on the primary listener is loopback-trusted; on the LAN listener
   the handshake is refused without a valid pairing token (same session
   resolver + exact-origin gate as the M11 image channel).
4. The socket is a live tail only: subscribe/unsubscribe frames drive the
   hub registry, and a disconnect drops every subscription.
5. Review-round guarantees (#1182 review): a non-loopback primary-listener
   client needs the host passphrase; an Origin header is checked on BOTH
   listeners (ws -> http conversion); a revoked LAN session loses its
   open socket's feed; drop_session removes a session from every
   registration; an interactive run records its events into the tape so a
   reconnecting client can catch up.
"""

import asyncio
import json

import pytest
from starlette.testclient import TestClient

from backend.agent import hub
from backend.agent import lan_host
from backend.agent.config import load_config, save_config
from backend.main import app

CONV = 4242


async def _drain_one_event(agent_id: str, payload: str = "do the thing"):
    """#1261: the spine's drain replaces _run_and_settle - one queued
    event, one drain pass (the tape contracts under test are unchanged)."""
    from backend.db.database import add_agent_event, create_agent

    # The agent's conversation must exist (FK) under the test's CONV id:
    # create_conversation mints its own id, so insert the row directly.
    from backend.db.database import get_conversation, open_db

    if await get_conversation(CONV) is None:
        async with open_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, chat_type) VALUES (?, ?, 'agent')",
                (CONV, "tape chat"),
            )
            await db.commit()
    # A previous test in the same DB may have left the agent row behind.
    async with open_db() as db:
        await db.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        await db.commit()
    await create_agent({
        "id": agent_id,
        "workspace": "",
        "name": "tape agent",
        "prompt": "do the thing",
        "schedule_type": "interval",
        "schedule_spec": "{}",
        "enabled": 1,
        "conversation_id": CONV,
    })
    await add_agent_event("run_now", f"run_now:{agent_id}:1", agent_id, payload)
    from backend.agent import scheduler as scheduler_mod

    await scheduler_mod.drain_agent(agent_id)



@pytest.fixture(autouse=True)
def _clean_hub():
    hub.reset()
    yield
    hub.reset()


@pytest.fixture
def _lan(monkeypatch):
    """Isolated config + empty session store + hosting ENABLED, like the
    #988 suite's _clean fixture (YAAH_NO_HOSTING is set suite-wide)."""
    saved = load_config()
    # Neutralize the listener machinery BEFORE the config write: the
    # stored block is read by the app lifespan, and a real bind would
    # collide with whatever already holds 8766 (the #988 suite's
    # _no_listener fixture does the same recording swap).
    monkeypatch.setattr(lan_host, "apply_config",
                        lambda *a, **k: {"ok": True})
    monkeypatch.setattr(lan_host, "ensure_firewall_rule",
                        lambda port: {"added": True})
    save_config({"remote": {"passphrase": "hub-grill-secret"},
                 "lan_hosting": {"enabled": True, "port": 8766}})
    monkeypatch.setattr(lan_host, "suppressed", lambda: False)
    lan_host._sessions.clear()
    lan_host._socket_sessions.clear()
    lan_host._loaded = True
    yield
    lan_host._sessions.clear()
    lan_host._socket_sessions.clear()
    save_config(saved)


def _pair(passphrase="hub-grill-secret"):
    out = lan_host.pair(passphrase, "phone")
    assert out is not None
    return out["token"]


def _lan_dispatch_app():
    """The REAL dispatcher shape: the yaah.lan_listener scope mark set by
    the dispatcher itself, exactly as production delivers it (#988 rule)."""
    return lan_host.LanDispatchApp(app)


# ---- 1. hub fan-out ---------------------------------------------------------

def test_fanout_reaches_only_subscribers_of_the_conversation():
    async def scenario():
        got_a, got_other = [], []

        async def send_a(payload):
            got_a.append(json.loads(payload))

        async def send_other(payload):
            got_other.append(json.loads(payload))

        session_a = {"send": send_a, "conversation_id": CONV}
        session_other = {"send": send_other, "conversation_id": CONV - 1}
        hub.subscribe(CONV, session_a)
        hub.subscribe(CONV, session_a)  # idempotent: a set
        hub.subscribe(CONV - 1, session_other)
        assert hub.subscriber_count(CONV) == 1

        hub.fanout_line(CONV, json.dumps({"type": "text", "text": "hi"}))
        # create_task needs a loop tick to actually run.
        await asyncio.sleep(0.05)

        assert len(got_a) == 1
        frame = got_a[0]
        assert frame["type"] == "run_event"
        assert frame["conversation_id"] == CONV
        assert frame["event"] == {"type": "text", "text": "hi"}
        # The other conversation's subscriber saw nothing.
        assert got_other == []

        hub.unsubscribe(CONV, session_a)
        hub.fanout_line(CONV, json.dumps({"type": "text", "text": "again"}))
        await asyncio.sleep(0.05)
        assert len(got_a) == 1  # dropped: no more frames for it

    asyncio.run(scenario())


def test_fanout_drops_non_numeric_conversation_ids_quietly():
    # A remote turn's owner-qualified id is not a local conversation:
    # the tap must drop it without error (remote_runner shares the tap).
    hub.fanout_line("owner1:conv-abc", json.dumps({"type": "text"}))


def test_fanout_with_no_subscribers_is_a_noop():
    hub.fanout_line(CONV, json.dumps({"type": "done"}))


# ---- 2. the run_agent tap (dual-path) ---------------------------------------

@pytest.mark.asyncio
async def test_run_agent_tap_publishes_every_event_and_leaves_ndjson_untouched(monkeypatch):
    """The one tap: every event of a run flows to the hub AND to the
    initiating client's stream, unmodified."""
    from backend.agent import loop as agent_loop

    async def fake_claimed(*args, **kwargs):
        yield agent_loop._ndjson({"type": "text", "text": "hello"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)
    # No real claim machinery in the unit test: pin the claim helpers.
    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    frames = []

    async def send(payload):
        frames.append(json.loads(payload))

    hub.subscribe(CONV, {"send": send, "conversation_id": CONV})

    lines = [
        line
        async for line in agent_loop.run_agent(
            CONV, "hi", "", persist_user=False
        )
    ]
    await asyncio.sleep(0.05)

    # Dual-path: the NDJSON stream carries both events verbatim...
    parsed = [json.loads(line) for line in lines]
    assert [ev["type"] for ev in parsed] == ["text", "done"]
    # ...and the hub mirrored both to the subscriber.
    assert len(frames) == 2
    assert [f["event"]["type"] for f in frames] == ["text", "done"]
    assert all(f["conversation_id"] == CONV for f in frames)


# ---- 3/4. the /ws route -----------------------------------------------------

def test_ws_primary_listener_subscription_lifecycle():
    """The /ws route on the primary listener: subscribe/unsubscribe
    frames drive the hub registry (the route acks each one, so the test
    synchronizes on the ack, never on a sleep). The end-to-end frame
    delivery (hub -> socket) is pinned by the hub unit tests and the
    run_agent tap test."""
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "subscribe", "conversation_id": CONV}))
            ack = json.loads(ws.receive_text())
            # #1182 review round 10: the ack carries the conversation's
            # tape cursor (0 here - nothing was recorded for CONV).
            assert ack == {"type": "subscribed", "conversation_id": CONV,
                           "tape_cursor": hub.tape_cursor(CONV), "epoch": hub.BACKEND_EPOCH}
            assert hub.subscriber_count(CONV) == 1
            # A garbage frame is ignored, the socket stays open.
            ws.send_text("not json")
            ws.send_text(json.dumps({"type": "subscribe", "conversation_id": 0}))
            assert hub.subscriber_count(CONV) == 1
            ws.send_text(json.dumps({"type": "unsubscribe", "conversation_id": CONV}))
            ack = json.loads(ws.receive_text())
            assert ack == {"type": "unsubscribed", "conversation_id": CONV}
            assert hub.subscriber_count(CONV) == 0


def test_ws_disconnect_drops_every_subscription():
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            for cid in (CONV, CONV + 1):
                ws.send_text(json.dumps({"type": "subscribe", "conversation_id": cid}))
                # Synchronize on the route's ack for each subscription.
                ack = json.loads(ws.receive_text())
                assert ack == {"type": "subscribed", "conversation_id": cid,
                               "tape_cursor": hub.tape_cursor(cid), "epoch": hub.BACKEND_EPOCH}
            assert hub.subscriber_count(CONV) == 1
            assert hub.subscriber_count(CONV + 1) == 1
        # The context exit closes the socket; the finally drops both.
    assert hub.subscriber_count(CONV) == 0
    assert hub.subscriber_count(CONV + 1) == 0


def test_ws_lan_listener_refuses_without_a_token(_lan):
    # A phone-shaped handshake on the LAN listener without a pairing
    # token is refused, like every other LAN surface (#988 identity rule:
    # through the REAL dispatcher, so the scope mark is set for real).
    refused = []

    async def run():
        with TestClient(_lan_dispatch_app(),
                        base_url="http://desktop-ip:8766") as client:
            try:
                with client.websocket_connect("/ws") as ws:
                    # A refused handshake raises on the first receive.
                    ws.receive_text()
            except Exception as exc:  # noqa: BLE001 - refusal shape varies
                refused.append(exc)
                return
        refused.append(None)

    asyncio.run(run())
    assert refused and refused[0] is not None


def test_ws_lan_listener_accepts_a_paired_token(_lan):
    token = _pair()
    frames = []

    async def run():
        with TestClient(_lan_dispatch_app(),
                        base_url="http://desktop-ip:8766") as client:
            with client.websocket_connect(f"/ws?token={token}") as ws:
                ws.send_text(json.dumps({"type": "subscribe",
                                         "conversation_id": CONV}))
                ack = json.loads(ws.receive_text())
                assert ack == {"type": "subscribed", "conversation_id": CONV,
                               "tape_cursor": hub.tape_cursor(CONV), "epoch": hub.BACKEND_EPOCH}
                assert hub.subscriber_count(CONV) == 1
                frames.append({"subscribed": True})

    asyncio.run(run())
    assert frames and frames[0]["subscribed"] is True


def test_drop_session_removes_every_registration():
    # A session subscribed to many conversations is dropped socket-wide:
    # a send failure or a disconnect must never leave a dead socket
    # registered under a conversation it no longer serves (#1182 review).
    async def send(payload):
        pass

    session = {"send": send, "loop": None}
    hub.subscribe(CONV, session)
    hub.subscribe(CONV + 1, session)
    hub.subscribe(CONV + 2, session)
    assert hub.subscriber_count(CONV) == 1
    hub.drop_session(session)
    assert hub.subscriber_count(CONV) == 0
    assert hub.subscriber_count(CONV + 1) == 0
    assert hub.subscriber_count(CONV + 2) == 0


def test_send_failure_closes_the_socket_and_drops_registrations():
    # #1182 review round 2: a send failure or timeout drops the session
    # AND closes the socket. A half-dead socket whose route still sits
    # in receive_text() would otherwise stay "connected" while
    # receiving nothing - the client must see the close and reconnect.
    async def scenario():
        closed = []

        async def bad_send(payload):
            raise RuntimeError("peer gone")

        async def close():
            closed.append(True)

        session = {"send": bad_send, "close": close, "loop": None}
        hub.subscribe(CONV, session)
        hub.subscribe(CONV + 1, session)
        hub.fanout_line(CONV, json.dumps({"type": "text", "text": "hi"}))
        await asyncio.sleep(0.1)
        assert hub.subscriber_count(CONV) == 0
        assert hub.subscriber_count(CONV + 1) == 0
        assert closed == [True]

    asyncio.run(scenario())


def test_send_timeout_closes_the_socket():
    # Same contract for a wedged send (the SEND_TIMEOUT_S path): the
    # socket is closed, not just unregistered.
    async def scenario():
        closed = []
        started = asyncio.Event()

        async def wedged_send(payload):
            started.set()
            await asyncio.Event().wait()  # never completes

        async def close():
            closed.append(True)

        session = {"send": wedged_send, "close": close, "loop": None}
        hub.subscribe(CONV, session)
        # Shrink the bound so the test does not wait the full 5 s.
        original = hub.SEND_TIMEOUT_S
        hub.SEND_TIMEOUT_S = 0.1
        try:
            hub.fanout_line(CONV, json.dumps({"type": "text", "text": "hi"}))
            await asyncio.wait_for(started.wait(), timeout=2)
            deadline = asyncio.get_event_loop().time() + 3
            while not closed and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.05)
            assert closed == [True]
            assert hub.subscriber_count(CONV) == 0
        finally:
            hub.SEND_TIMEOUT_S = original

    asyncio.run(scenario())


def test_ws_client_reconnects_and_resubscribes_after_a_drop():
    # #1182 review round 2: the disconnect/reconnect contract end to
    # end - a client whose socket drops can open a NEW socket and
    # subscribe again; the hub delivers to the new session and the dead
    # one keeps nothing.
    async def run():
        with TestClient(app) as client:
            with client.websocket_connect("/ws") as ws1:
                ws1.send_text(json.dumps({"type": "subscribe",
                                          "conversation_id": CONV}))
                ack = json.loads(ws1.receive_text())
                assert ack["type"] == "subscribed"
                # The first socket dies (client-side drop).
            hub.fanout_line(CONV, json.dumps({"type": "text", "text": "lost"}))
            # Reconnect: a fresh socket, same conversation.
            with client.websocket_connect("/ws") as ws2:
                ws2.send_text(json.dumps({"type": "subscribe",
                                          "conversation_id": CONV}))
                ack = json.loads(ws2.receive_text())
                assert ack["type"] == "subscribed"
                hub.fanout_line(CONV, json.dumps(
                    {"type": "text", "text": "after-reconnect"}))
                frame = json.loads(ws2.receive_text())
                assert frame["type"] == "run_event"
                assert frame["event"] == {"type": "text",
                                          "text": "after-reconnect"}
            # The dropped socket is gone from the registry: no leak.
            assert hub.subscriber_count(CONV) == 0

    asyncio.run(run())


def test_fanout_schedules_cross_loop_delivery_on_the_owner_loop():
    # A session whose owning loop differs from the publisher's loop is
    # delivered via run_coroutine_threadsafe onto ITS loop - the send
    # must never be awaited from the wrong loop (the LAN listener runs
    # on its own thread/loop; #1182 review).
    import queue
    import threading

    async def scenario():
        got = []

        async def send(payload):
            got.append(json.loads(payload))

        q: "queue.Queue" = queue.Queue()

        def owner():
            loop = asyncio.new_event_loop()
            q.put(loop)
            loop.run_forever()
            loop.close()

        t = threading.Thread(target=owner, daemon=True)
        t.start()
        owner_loop = q.get(timeout=5)

        session = {"send": send, "loop": owner_loop}
        hub.subscribe(CONV, session)
        hub.fanout_line(CONV, json.dumps({"type": "text", "text": "cross"}))
        # The frame lands on the owner loop, not the publisher's.
        deadline = asyncio.get_event_loop().time() + 2
        while not got and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert len(got) == 1
        assert got[0]["event"] == {"type": "text", "text": "cross"}
        owner_loop.call_soon_threadsafe(owner_loop.stop)

    asyncio.run(scenario())


def test_ws_primary_listener_refuses_a_non_loopback_client_without_a_passphrase():
    # The packaged sidecar can bind 0.0.0.0: a non-loopback client on the
    # PRIMARY listener must present the host passphrase (the query form),
    # exactly like the http middleware's remote branch (#1182 review,
    # Critical). No passphrase set => refuse.
    from backend.agent import config as cfgmod

    saved = load_config()
    save_config({"remote": {"passphrase": ""}})
    try:
        refused = []

        def run():
            with TestClient(app, client=("203.0.113.9", 51234)) as client:
                try:
                    with client.websocket_connect("/ws") as ws:
                        ws.receive_text()
                except Exception:  # noqa: BLE001 - refusal shape varies
                    refused.append(True)
                    return
            refused.append(False)

        run()
        assert refused == [True]

        # With a passphrase set, the WRONG one is still refused...
        save_config({"remote": {"passphrase": "sidecar-secret"}})
        refused2 = []

        def run2():
            with TestClient(app, client=("203.0.113.9", 51234)) as client:
                try:
                    with client.websocket_connect("/ws?token=wrong") as ws:
                        ws.receive_text()
                except Exception:  # noqa: BLE001
                    refused2.append(True)
                    return
            refused2.append(False)

        run2()
        assert refused2 == [True]

        # ...and the right one opens the socket.
        with TestClient(app, client=("203.0.113.9", 51234)) as client:
            with client.websocket_connect("/ws?token=sidecar-secret") as ws:
                ws.send_text(json.dumps({"type": "subscribe",
                                         "conversation_id": CONV}))
                ack = json.loads(ws.receive_text())
                assert ack == {"type": "subscribed", "conversation_id": CONV,
                               "tape_cursor": hub.tape_cursor(CONV), "epoch": hub.BACKEND_EPOCH}
    finally:
        save_config(saved)


def test_ws_origin_gate_applies_on_the_primary_listener():
    # A WebSocket handshake is not subject to CORS: a browser page from
    # another origin must not be able to open a socket to the primary
    # listener and tail run events (#1182 review, Critical). The Origin
    # check runs on BOTH listeners, with the ws -> http scheme conversion.
    # The accepted set: the connection's own origin PLUS the exact
    # _UI_ORIGINS set - the Tauri webview connects to the loopback
    # sidecar by absolute origin, so its Origin (http://tauri.localhost)
    # differs from the socket host and must still pass (#1182 review
    # round 4).
    saved = load_config()
    save_config({"remote": {"passphrase": ""}})
    try:
        def _refused(origin):
            with TestClient(app, client=("127.0.0.1", 51234)) as client:
                try:
                    with client.websocket_connect(
                        "/ws", headers={"Origin": origin}
                    ) as ws:
                        ws.receive_text()
                except Exception:  # noqa: BLE001
                    return True
                return False

        def _accepted(origin):
            with TestClient(app, client=("127.0.0.1", 51234)) as client:
                with client.websocket_connect(
                    "/ws", headers={"Origin": origin}
                ) as ws:
                    ws.send_text(json.dumps({"type": "subscribe",
                                             "conversation_id": CONV}))
                    ack = json.loads(ws.receive_text())
                    assert ack == {"type": "subscribed",
                                   "conversation_id": CONV,
                                   "tape_cursor": hub.tape_cursor(CONV), "epoch": hub.BACKEND_EPOCH}

        # A foreign page is refused - and the refusal is a CLOSE, not a
        # silent accept: the handshake must never reach the subscribe
        # ack.
        assert _refused("http://evil.example") is True
        assert _refused("http://localhost:9999") is True

        # The listener's own origin passes: the ws-scope scheme converts
        # to http before the comparison (#1182 review).
        _accepted("http://testserver")
        # The Tauri webview origin passes even though the socket host is
        # 127.0.0.1: the exact _UI_ORIGINS set covers it (#788 posture).
        _accepted("http://tauri.localhost")
    finally:
        save_config(saved)


def test_ws_lan_listener_closes_a_revoked_session_socket(_lan):
    # Revoking a device cuts its ALREADY-OPEN socket: the next frame on
    # it is refused and the socket closes (#1182 review; the http surface
    # promises the immediate cutoff).
    token = _pair()
    with TestClient(_lan_dispatch_app(),
                    base_url="http://desktop-ip:8766") as client:
        with client.websocket_connect(f"/ws?token={token}") as ws:
            ws.send_text(json.dumps({"type": "subscribe",
                                     "conversation_id": CONV}))
            ack = json.loads(ws.receive_text())
            assert ack == {"type": "subscribed", "conversation_id": CONV,
                               "tape_cursor": hub.tape_cursor(CONV), "epoch": hub.BACKEND_EPOCH}
            assert hub.subscriber_count(CONV) == 1
            # Revoke the session the socket was paired with.
            sessions = lan_host.list_sessions()
            assert len(sessions) == 1
            assert lan_host.revoke_session(sessions[0]["id"]) is True
            # The next subscribe frame hits the revalidation: the socket
            # is closed, no ack is sent.
            ws.send_text(json.dumps({"type": "subscribe",
                                     "conversation_id": CONV + 1}))
            try:
                reply = ws.receive_text()
                raise AssertionError(f"expected a close, got {reply!r}")
            except AssertionError:
                raise
            except Exception:  # noqa: BLE001 - refusal shape varies
                pass
    assert hub.subscriber_count(CONV) == 0
    assert hub.subscriber_count(CONV + 1) == 0


def test_revocation_cuts_delivery_without_another_frame(_lan):
    # #1182 review: a revoked device's open socket keeps NO feed - the
    # delivery gate is tripped by the revocation itself, no further
    # client frame needed, and the socket is closed and unregistered.
    # A VALID paired client on another socket still receives events.
    #
    # The fan-out runs on the TestClient portal's loop (the same loop
    # that owns both sockets): a fanout from ANY other thread has no
    # running loop and the hub drops the event by design.
    token = _pair()
    token2 = _pair()

    with TestClient(_lan_dispatch_app(),
                    base_url="http://desktop-ip:8766") as client:
        with client.websocket_connect(f"/ws?token={token}") as ws:
            ws.send_text(json.dumps({"type": "subscribe",
                                     "conversation_id": CONV}))
            ack = json.loads(ws.receive_text())
            assert ack == {"type": "subscribed", "conversation_id": CONV,
                               "tape_cursor": hub.tape_cursor(CONV), "epoch": hub.BACKEND_EPOCH}
            # A second, valid paired client stays subscribed.
            with client.websocket_connect(
                    f"/ws?token={token2}") as ws2:
                ws2.send_text(json.dumps({"type": "subscribe",
                                          "conversation_id": CONV}))
                ack2 = json.loads(ws2.receive_text())
                assert ack2["type"] == "subscribed"
                assert hub.subscriber_count(CONV) == 2

                # Revoke the first device only (the public rows
                # never carry the token; match by creation order -
                # the victim paired first).
                sessions = lan_host.list_sessions()
                assert len(sessions) == 2
                victim = sessions[0]
                assert lan_host.revoke_session(victim["id"]) is True

                # The revoked socket is unregistered everywhere and
                # its delivery gate is tripped.
                assert hub.subscriber_count(CONV) == 1
                assert not lan_host._socket_sessions.get(token)

                # Fan out on the portal's loop: the revoked socket
                # must receive NOTHING, the valid client still does.
                async def _fanout():
                    hub.fanout_line(CONV,
                                    json.dumps({"type": "text",
                                                "text": "hi"}))
                client.portal.call(_fanout)
                frame = json.loads(ws2.receive_text())
                assert frame["type"] == "run_event"
                assert frame["event"] == {"type": "text", "text": "hi"}
                assert hub.subscriber_count(CONV) == 1


def test_delivery_gate_drops_a_revoked_session_even_when_queued():
    # The gate is checked at DELIVERY time, not just at fan-out
    # (#1182 review). Two orderings, both demanded by the review:
    #
    # 1. QUEUED-BEFORE / STARTED-AFTER: a send queued onto the owner
    #    loop BEFORE the revocation must not fire once the send actually
    #    starts - the gate is re-checked when the send runs, not only
    #    when it is queued.
    # 2. IN-FLIGHT: a send already past the gate when the revocation
    #    lands is on the wire (inherent), but no FURTHER delivery
    #    happens and the socket is closed.
    async def scenario():
        got = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_send(payload):
            started.set()
            await release.wait()
            got.append(payload)

        async def close():
            pass

        session = {"send": slow_send, "close": close, "loop": None}
        hub.subscribe(CONV, session)

        # (1) Queue a send, then revoke BEFORE letting the send start.
        # The queue point is modelled explicitly: the frame is created
        # here but its guarded send has not run yet.
        queued = asyncio.create_task(
            hub._send_guarded(session, json.dumps({"type": "text"})))
        hub.revoke_session(session)
        release.set()
        await queued
        assert got == []  # queued-before/started-after: dropped
        assert hub.subscriber_count(CONV) == 0

        # (2) A fresh session for the in-flight ordering.
        got.clear()
        started.clear()
        release = asyncio.Event()

        async def slow_send2(payload):
            started.set()
            await release.wait()
            got.append(payload)

        session2 = {"send": slow_send2, "close": close, "loop": None}
        hub.subscribe(CONV, session2)
        task = asyncio.create_task(
            hub._send_guarded(session2, json.dumps({"type": "text"})))
        await asyncio.wait_for(started.wait(), timeout=2)
        # Revoke while the send is IN FLIGHT (past the gate, inside the
        # await): the frame is already on the wire.
        hub.revoke_session(session2)
        release.set()
        await task
        assert hub.subscriber_count(CONV) == 0
        # A second frame queued AFTER the revocation never delivers.
        await hub._send_guarded(session2, json.dumps({"type": "text"}))
        assert got == [json.dumps({"type": "text"})]  # only the in-flight one

    asyncio.run(scenario())


def test_ws_lan_listener_accepts_a_paired_token_with_matching_origin(_lan):
    # The paired-token acceptance path WITH a matching Origin header:
    # the ws-scope scheme converts to http before the comparison, so the
    # browser's real Origin (http://desktop-ip:8766) passes (#1182
    # review - the old code compared against ws://desktop-ip:8766 and
    # closed a legitimately paired browser). The Origin must equal the
    # connection's own origin (the test client's transport origin), which
    # is what a real browser sends for a same-origin page.
    token = _pair()

    def run():
        with TestClient(_lan_dispatch_app(),
                        base_url="http://testserver") as client:
            with client.websocket_connect(
                f"/ws?token={token}",
                headers={"Origin": "http://testserver"},
            ) as ws:
                ws.send_text(json.dumps({"type": "subscribe",
                                         "conversation_id": CONV}))
                ack = json.loads(ws.receive_text())
                assert ack == {"type": "subscribed", "conversation_id": CONV,
                               "tape_cursor": hub.tape_cursor(CONV), "epoch": hub.BACKEND_EPOCH}

    run()


@pytest.mark.asyncio
async def test_interactive_run_records_into_the_tape_for_catch_up(monkeypatch):
    # ADR-0035's catch-up contract: a client whose socket drops mid-run
    # recovers the missed events from the tape over REST. An ordinary
    # chat used to produce NO tape events - the buffer only existed for
    # scheduled fires (#1182 review, Major).
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    async def fake_claimed(*args, **kwargs):
        yield agent_loop._ndjson({"type": "text", "text": "working"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        lines = [
            line
            async for line in agent_loop.run_agent(
                CONV, "hi", "", persist_user=False
            )
        ]
        snap = scheduler_mod.tape_snapshot(CONV)
        # The events are on the tape (catch-up source), and the NDJSON
        # stream is untouched (dual-path).
        types = [ev["type"] for ev in snap["events"]]
        assert types == ["text", "done"]
        # #1182 review round 2: the run is OVER, so the tape must not
        # report it as still running - a mirror reconciling a reconnect
        # against `running` would otherwise keep a stale thinking state.
        assert snap["running"] is False
        parsed = [json.loads(line) for line in lines]
        assert [ev["type"] for ev in parsed] == ["text", "done"]
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_scheduled_fire_records_each_event_once(monkeypatch):
    # #1182 review round 4 (Major): a scheduled fire used to append
    # every event TWICE - run_agent's fan-out tap wrote it into the
    # buffer AND the fire's own relay appended the same event again.
    # Only the generator writes now, before socket fan-out.
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    async def fake_claimed(*args, **kwargs):
        yield agent_loop._ndjson({"type": "text", "text": "pondering"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    async def fire():
        # The REAL _run_and_settle: re-stamps the buffer, relays the
        # run_agent stream through _tape_append, settles in the finally.
        await _drain_one_event("one-shot-1", "do the thing")

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        asyncio.run(fire())
        snap = scheduler_mod.tape_snapshot(CONV)
        types = [ev["type"] for ev in snap["events"]]
        # ONE entry per event - the tap did not double-write.
        assert types == ["text", "done"]
        assert snap["running"] is False
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_interactive_run_after_a_scheduled_fire_records_its_events(monkeypatch):
    # #1182 review round 4: a scheduled fire's COMPLETED buffer used to
    # stay in _tape_buffers, and the next interactive run in the same
    # conversation saw a live buffer, kept its dead owner tag, and
    # appended NOTHING - the catch-up tape went silent for every later
    # interactive run. The fix: a settled buffer is re-armed by the next
    # interactive run (rearm_interactive_tape), so its events land on a
    # fresh interactive buffer.
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    async def fake_claimed(*args, **kwargs):
        yield agent_loop._ndjson({"type": "text", "text": "pondering"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        # 1. A scheduled fire runs and completes: its buffer settles.
        await _drain_one_event("one-shot-1", "do the thing")
        fire_snap = scheduler_mod.tape_snapshot(CONV)
        assert [ev["type"] for ev in fire_snap["events"]] == ["text", "done"]
        assert fire_snap["running"] is False

        # 2. A LATER interactive run in the same conversation records
        #    its own events - the settled fire buffer does not swallow it.
        lines = [
            line
            async for line in agent_loop.run_agent(
                CONV, "hi", "", persist_user=False
            )
        ]
        snap = scheduler_mod.tape_snapshot(CONV)
        types = [ev["type"] for ev in snap["events"]]
        assert types == ["text", "done"]
        assert snap["running"] is False
        parsed = [json.loads(line) for line in lines]
        assert [ev["type"] for ev in parsed] == ["text", "done"]
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_rearm_leaves_a_live_fire_buffer_untouched(monkeypatch):
    """The single-writer rule, scheduled side: a scheduled fire's run_agent
    calls rearm with scheduled=True while its own buffer is LIVE - the
    generator keeps the same buffer so the scheduler can settle it.

    #1182 review round 14 (independent verification): the caller STATES
    its role. The previous cut inferred "the fire's own" from a claim
    generation stamped into the buffer - but the stamp runs before the
    fire's claim exists, so that token was always None at rearm time and
    every successful fire's buffer was retired right here."""
    from backend.agent import scheduler as scheduler_mod

    live = {"seq": 0, "running": True, "events": [], "owner": "scheduled"}
    scheduler_mod._tape_buffers[CONV] = live
    try:
        armed = scheduler_mod.rearm_interactive_tape(CONV, scheduled=True)
        assert scheduler_mod._tape_buffers[CONV] is live
        assert scheduler_mod._tape_buffers[CONV]["owner"] == "scheduled"
        # The writer gets its own buffer back to pass as `expected=`.
        assert armed is live
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_tape_running_flag_tracks_an_interactive_run(monkeypatch):
    # #1182 review round 2: the tape's `running` flag answers for ANY
    # run in the conversation. The interactive buffer used to keep
    # running=True forever (only the scheduler fire's finally cleared
    # it), so a reconnect reconciler could never tell a finished
    # interactive run from a still-active one.
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_claimed(*args, **kwargs):
        started.set()
        await release.wait()
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    async def scenario():
        scheduler_mod._tape_buffers.pop(CONV, None)
        agent_loop._running_convs.discard(CONV)
        gen = agent_loop.run_agent(CONV, "hi", "", persist_user=False)
        task = asyncio.ensure_future(_drain(gen))
        await asyncio.wait_for(started.wait(), timeout=5)
        # Mid-run: the tape reports the conversation as running.
        assert scheduler_mod.tape_snapshot(CONV)["running"] is True
        release.set()
        await asyncio.wait_for(task, timeout=5)
        # Run over: the flag is cleared AND the claim released - the
        # buffer must not read as running anymore.
        assert scheduler_mod.tape_snapshot(CONV)["running"] is False

    async def _drain(gen):
        async for _ in gen:
            pass

    try:
        asyncio.run(scenario())
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)
        agent_loop._running_convs.discard(CONV)


def test_ws_lan_listener_refuses_a_cross_origin_handshake(_lan):
    token = _pair()
    refused = []

    async def run():
        with TestClient(_lan_dispatch_app(),
                        base_url="http://desktop-ip:8766") as client:
            # A cross-origin page (a different host) learned the token:
            # the exact-origin gate refuses BEFORE resolve_session, so
            # the handshake never opens.
            try:
                with client.websocket_connect(
                    f"/ws?token={token}",
                    headers={"Origin": "http://evil.example"},
                ) as ws:
                    ws.receive_text()
            except Exception:  # noqa: BLE001
                refused.append(True)
                return
        refused.append(False)

    asyncio.run(run())
    assert refused == [True]

# ---- tape resume: cumulative seq across runs (#1182 review round 9) ----

@pytest.mark.asyncio
async def test_second_run_in_a_conversation_is_not_starved_by_a_stale_offset(monkeypatch):
    # #1182 review round 9 (CodeRabbit, "Missed events in a later run"):
    # the tape buffer used to reset seq to 0 at the start of every fire /
    # interactive run, while the frontend's reconnect reconciler kept the
    # PREVIOUS run's offset across reconnects. A client holding offset 3
    # polled a fresh run with after=3 and every event - re-indexed from 0
    # - fell before the cursor and was silently dropped. The sequence is
    # now cumulative per conversation: the fresh run's events land AFTER
    # the old cursor.
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    async def fake_claimed(*args, **kwargs):
        yield agent_loop._ndjson({"type": "text", "text": "pondering"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        # 1. First scheduled fire: two events, seq ends at 2.
        await _drain_one_event("one-shot-1", "do the thing")
        first = scheduler_mod.tape_snapshot(CONV)
        # The fake yields text+done per fire.
        assert first["offset"] == 2
        assert [ev["type"] for ev in first["events"]] == ["text", "done"]

        # 2. A SECOND scheduled fire re-stamps the buffer but CONTINUES
        #    the sequence: the fresh events are indexed from 3, not 0.
        await _drain_one_event("one-shot-2", "do the thing again")
        second = scheduler_mod.tape_snapshot(CONV)
        assert second["offset"] == 4
        # #1182 round 14: every served event rides its cumulative tape
        # sequence (the client's drain dedups on it).
        assert [
            {k: v for k, v in ev.items() if k != "tape_seq"}
            for ev in second["events"][-2:]
        ] == [
            {"type": "text", "text": "pondering"},
            {"type": "done"},
        ]
        assert [ev["tape_seq"] for ev in second["events"][-2:]] == [3, 4]

        # 3. THE BUG SHAPE: a reconnect reconciler holding the FIRST
        #    run's offset (2) polls the second run. The old buffer
        #    (seq reset to 0) returned NOTHING - after=2 with two events
        #    indexed 0..1 starved the cursor. The cumulative seq returns
        #    the second run's events.
        resuming = scheduler_mod.tape_snapshot(CONV, after=2)
        assert [ev["type"] for ev in resuming["events"]] == ["text", "done"]
        assert resuming["offset"] == 4
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_interactive_run_continues_the_sequence_across_runs(monkeypatch):
    # The interactive half of the cumulative-seq fix: rearm_interactive_
    # tape must CONTINUE a settled buffer's seq, so a client resuming
    # with the previous run's offset still receives the next run's
    # events (and the first events of a fresh conversation still start
    # at 0).
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    async def fake_claimed(*args, **kwargs):
        yield agent_loop._ndjson({"type": "text", "text": "pondering"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    async def _drain(gen):
        async for _ in gen:
            pass

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        # 1. First interactive run: events 0..1.
        await _drain(agent_loop.run_agent(CONV, "hi", "", persist_user=False))
        assert scheduler_mod.tape_snapshot(CONV)["offset"] == 2

        # 2. Second interactive run in the same conversation: the fresh
        #    buffer continues from 2; a poll with the old offset (2)
        #    receives the new run's events instead of nothing.
        await _drain(agent_loop.run_agent(CONV, "hi", "", persist_user=False))
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["offset"] == 4
        resuming = scheduler_mod.tape_snapshot(CONV, after=2)
        assert [ev["type"] for ev in resuming["events"]] == ["text", "done"]
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_tape_snapshot_clamps_a_cursor_beyond_the_buffer():
    # Belt-and-braces for the slice clamp: a cursor above seq (or from a
    # pre-reset buffer shape) can never index past the end or before the
    # oldest buffered event.
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        scheduler_mod._tape_append(CONV, {"type": "thinking", "text": "a"})
        scheduler_mod._tape_append(CONV, {"type": "thinking", "text": "b"})
        # Cursor beyond seq: nothing new, no crash, no negative index.
        ahead = scheduler_mod.tape_snapshot(CONV, after=99)
        assert ahead["events"] == []
        assert ahead["offset"] == 2
        # Cursor before the oldest buffered event: the whole window.
        behind = scheduler_mod.tape_snapshot(CONV, after=-5)
        assert [ev["text"] for ev in behind["events"]] == ["a", "b"]
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


# ---- 10. the tape cursor: live frames and catch-up never overlap ----------

def test_tape_cursor_advances_with_every_tape_append():
    """#1182 review round 10 (CodeRabbit, gap 1): the hub's per-
    conversation tape cursor advances with every _tape_append - the
    cursor is the sequence the buffer assigned, so a reconnect catch-up
    drain that polls with it never re-fetches events the live paths
    already delivered (appendTape concatenates without dedup)."""
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        assert hub.tape_cursor(CONV) == 0
        scheduler_mod._tape_append(CONV, {"type": "thinking", "text": "one"})
        assert hub.tape_cursor(CONV) == 1
        scheduler_mod._tape_append(CONV, {"type": "tool_start", "name": "bash"})
        assert hub.tape_cursor(CONV) == 2
        # The cursor only moves forward.
        hub.note_tape_seq(CONV, 1)
        assert hub.tape_cursor(CONV) == 2
        # Junk values are ignored, never crash the writer.
        hub.note_tape_seq(CONV, "not-a-number")
        hub.note_tape_seq(CONV, None)
        hub.note_tape_seq(CONV, -5)
        assert hub.tape_cursor(CONV) == 2
        # reset() clears the cursors (test isolation).
        hub.reset()
        assert hub.tape_cursor(CONV) == 0
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)
        hub.reset()


@pytest.mark.asyncio
async def test_interactive_run_tape_cursor_supports_reconnect_resume(monkeypatch):
    """#1182 review round 10 (CodeRabbit, gap 1), end to end through the
    run_agent tap: after an interactive run, the hub cursor equals the
    tape sequence - a reconnect drain polling `after=cursor` gets NO
    events back (the live mirror already delivered them over the
    socket), while polling 0 still serves the full tape as the catch-up
    source for a client that missed everything."""
    from backend.agent import loop as agent_loop

    async def fake_claimed(*args, **kwargs):
        yield agent_loop._ndjson({"type": "thinking", "text": "pondering"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers.pop(CONV, None)
    hub.reset()
    try:
        lines = [
            line
            async for line in agent_loop.run_agent(
                CONV, "hi", "", persist_user=False
            )
        ]
        assert len(lines) == 2
        snap0 = scheduler_mod.tape_snapshot(CONV, 0)
        cursor = hub.tape_cursor(CONV)
        assert cursor == snap0["offset"] == len(snap0["events"])
        # Resume from the cursor: nothing new - the live frames carried
        # these events, so a drain re-appending them would double the
        # tape.
        resume = scheduler_mod.tape_snapshot(CONV, cursor)
        assert resume["events"] == []
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)
        hub.reset()


def test_ws_subscribe_ack_carries_the_tape_cursor():
    """#1182 review round 10 (CodeRabbit, gap 1): the subscribe ack
    ships the conversation's tape cursor, so a client whose page
    reloaded mid-run seeds its catch-up offset from the backend's own
    sequence instead of guessing 0."""
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers[CONV] = {
        "seq": 6, "running": True, "events": [], "owner": "interactive",
    }
    # One real append: the writer advances both the buffer sequence and
    # the hub cursor (the production shape - the cursor is the sequence
    # the buffer assigned, never a hand-stamped dict).
    scheduler_mod._tape_append(CONV, {"type": "thinking", "text": "seeded"})
    try:
        with TestClient(app) as client:
            with client.websocket_connect("/ws") as ws:
                ws.send_text(json.dumps(
                    {"type": "subscribe", "conversation_id": CONV}))
                ack = json.loads(ws.receive_text())
                assert ack["type"] == "subscribed"
                assert ack["conversation_id"] == CONV
                assert ack["tape_cursor"] == 7
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_tape_snapshot_carries_the_pending_question_for_mid_run_hydration():
    """#1182 review round 14 (CodeRabbit, "Restore an unanswered question
    when a client subscribes mid-run"): the snapshot ships the pending
    ask_user registration (call_id + args) - a client whose cursor is
    past the question's tool_start hydrates its card from here. The
    registration is dropped the moment the wait ends, so a snapshot can
    never replay a question that has a result."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers[CONV] = {
        "seq": 2, "running": True, "events": [], "owner": "interactive",
    }
    try:
        # Nothing pending yet: the field is present and null.
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["pending_question"] is None
        # The run parks on a question: the registration rides the
        # snapshot with its args (the card's render data).
        agent_loop.note_pending_question(
            CONV, "q1",
            {"question": "Deploy?", "options": [{"label": "Yes"}]},
        )
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["pending_question"] == {
            "call_id": "q1",
            "args": {"question": "Deploy?", "options": [{"label": "Yes"}]},
        }
        # The wait ends (answered / cancelled): the record is gone and
        # the next snapshot never replays the question.
        agent_loop.clear_pending_question(CONV, "q1")
        assert scheduler_mod.tape_snapshot(CONV)["pending_question"] is None
        # #1182 review round 14 (CodeRabbit, "Keep tape sequence IDs
        # scoped to a backend instance"): the snapshot carries the
        # backend epoch - a client whose cursors came from a different
        # instance (a restart) resets both on this signal.
        assert scheduler_mod.tape_snapshot(CONV)["epoch"] == hub.BACKEND_EPOCH
    finally:
        agent_loop.clear_pending_question(CONV)
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_remote_pending_question_never_surfaces_as_the_local_conversation():
    """#1182 review round 14 (CodeRabbit re-check, security: "Isolate the
    registrations"): a remote-owned turn asks its question through the
    same _wait_answer as a local run, with the REMOTE conversation's
    numeric id. The hydration registry used to key on that id alone, so
    remote conversation N overwrote - or was served as - LOCAL
    conversation N in the local tape snapshot: a question the desktop
    user never asked, rendered on the desktop's own chat.

    The registry is keyed by (owner, conversation); the snapshot reads
    ONLY the local key. Matching ids for a local and a remote turn must
    never merge, and neither wait's teardown may clear the other's
    record."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers[CONV] = {
        "seq": 0, "running": True, "events": [], "owner": "interactive",
    }
    try:
        # A REMOTE turn (owner "phone-a") parks on a question for the
        # SAME numeric conversation id, first.
        agent_loop.note_pending_question(
            CONV, "remote-q", {"question": "Deploy on the phone?"}, "phone-a",
        )
        # The local tape snapshot knows nothing about it.
        assert scheduler_mod.tape_snapshot(CONV)["pending_question"] is None

        # The LOCAL run parks too - same id, a different question.
        agent_loop.note_pending_question(
            CONV, "local-q", {"question": "Rename the branch?"},
        )
        snap = scheduler_mod.tape_snapshot(CONV)["pending_question"]
        assert snap == {
            "call_id": "local-q",
            "args": {"question": "Rename the branch?"},
        }

        # The remote wait ends: the LOCAL record survives untouched.
        agent_loop.clear_pending_question(CONV, "remote-q", "phone-a")
        assert scheduler_mod.tape_snapshot(CONV)["pending_question"] == {
            "call_id": "local-q",
            "args": {"question": "Rename the branch?"},
        }

        # A second remote owner on the same id is kept apart as well.
        agent_loop.note_pending_question(
            CONV, "tablet-q", {"question": "Reboot?"}, "tablet-b",
        )
        assert scheduler_mod.tape_snapshot(CONV)["pending_question"]["call_id"] == "local-q"

        # The local wait ends: the snapshot is empty again, although the
        # tablet's remote record still exists (the phone's was cleared
        # above) - remote registrations are not this surface's to serve.
        agent_loop.clear_pending_question(CONV, "local-q")
        assert scheduler_mod.tape_snapshot(CONV)["pending_question"] is None
        assert list(agent_loop._pending_question_args) == [("tablet-b", CONV)]
    finally:
        agent_loop.clear_pending_question(CONV)
        assert agent_loop._pending_question_args == {}
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_wait_answer_registers_a_remote_question_under_its_owner():
    """The same guarantee through the real registration site: _wait_answer
    with an owner_id (a remote-owned turn) must not become the local
    conversation's pending question, and its teardown must not remove a
    local run's registration."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers[CONV] = {
        "seq": 0, "running": True, "events": [], "owner": "interactive",
    }
    remote_started = asyncio.Event()

    finished = asyncio.Event()

    async def remote_wait():
        cancel_ev = asyncio.Event()
        remote_started.set()
        try:
            await agent_loop._wait_answer(
                CONV, "r-call", cancel_ev, owner_id="phone-a",
                args={"question": "From the phone"},
            )
        except asyncio.CancelledError:
            # A torn-down remote stream: _wait_answer's own finally has
            # already run its cleanup before the error propagates here.
            pass
        finally:
            finished.set()

    task = asyncio.create_task(remote_wait())
    try:
        await remote_started.wait()
        await asyncio.sleep(0)   # let _wait_answer register
        # Only a remote question is pending: the local snapshot is clean.
        assert scheduler_mod.tape_snapshot(CONV)["pending_question"] is None

        agent_loop.note_pending_question(
            CONV, "l-call", {"question": "From the desktop"},
        )
        assert scheduler_mod.tape_snapshot(CONV)["pending_question"]["call_id"] == "l-call"

        # The remote wait is torn down (run over / stream death): its
        # registration goes, the LOCAL run's stays.
        task.cancel()
        await asyncio.wait_for(finished.wait(), timeout=2)
        assert task.done()
        assert ("phone-a", CONV) not in agent_loop._pending_question_args
        assert ("phone-a", str(CONV)) not in agent_loop._remote_pending_answers
        assert scheduler_mod.tape_snapshot(CONV)["pending_question"]["call_id"] == "l-call"
    finally:
        if not task.done():
            task.cancel()
        agent_loop.clear_pending_question(CONV)
        agent_loop._pending_answers.pop(f"{CONV}:r-call", None)
        agent_loop._pending_answers.pop(f"{CONV}:l-call", None)
        agent_loop._remote_pending_answers.discard(("phone-a", str(CONV)))
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_wait_answer_registration_carries_the_remote_tape_sequence():
    """#1229 review round 6 (CodeRabbit follow-up): the registration's
    tape_seq lookup reads the RUN's OWN tape buffer - a remote-owned
    turn's buffer lives under the owner-qualified hub key, not the bare
    conversation id. A lookup on the bare key finds nothing (or a
    LOCAL run's buffer) and the registration would carry no sequence,
    defeating the client's stale-response guard."""
    from backend.agent import hub as hub_mod
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    remote_key = hub_mod.remote_hub_key("phone-a", CONV)
    # The remote run's buffer is armed under the QUALIFIED key (the
    # remote driver's rearm site); a LOCAL buffer sits under the bare
    # id with a DIFFERENT sequence - the lookup must not read it.
    scheduler_mod._tape_buffers[CONV] = {
        "seq": 3, "running": True, "events": [], "owner": "interactive",
    }
    scheduler_mod._tape_buffers[remote_key] = {
        "seq": 9, "running": True, "events": [], "owner": "interactive",
    }
    remote_started = asyncio.Event()
    finished = asyncio.Event()

    async def remote_wait():
        cancel_ev = asyncio.Event()
        remote_started.set()
        try:
            await agent_loop._wait_answer(
                CONV, "r-call", cancel_ev, owner_id="phone-a",
                args={"question": "From the phone"},
            )
        except asyncio.CancelledError:
            pass
        finally:
            finished.set()

    task = asyncio.create_task(remote_wait())
    try:
        await remote_started.wait()
        await asyncio.sleep(0)   # let _wait_answer register
        # The registration carries the QUALIFIED buffer's sequence (9),
        # not the local buffer's (3) - the guard compares like with
        # like (the hub frame's tape_seq is the same sequence).
        rec = agent_loop._pending_question_args[("phone-a", CONV)]
        assert rec["tape_seq"] == 9, rec
    finally:
        if not task.done():
            task.cancel()
        agent_loop.clear_pending_question(CONV, owner_id="phone-a")
        agent_loop._pending_answers.pop(f"{CONV}:r-call", None)
        agent_loop._remote_pending_answers.discard(("phone-a", str(CONV)))
        scheduler_mod._tape_buffers.pop(CONV, None)
        scheduler_mod._tape_buffers.pop(remote_key, None)


# ---- 11. review round 11: tape atomicity + the refused fire ----------

def test_run_outcome_survives_handoff_and_empty_resume_slice():
    from backend.agent import scheduler as scheduler_mod

    try:
        scheduler_mod.rearm_interactive_tape(CONV)
        scheduler_mod._tape_append(CONV, {"type": "error", "message": "latest failure"})
        scheduler_mod._tape_append(CONV, {"type": "queued_autosend"})
        scheduler_mod.settle_interactive_tape(CONV)
        full = scheduler_mod.tape_snapshot(CONV)
        assert full["events"][-1]["type"] == "queued_autosend"
        resumed = scheduler_mod.tape_snapshot(CONV, after=full["offset"])
        assert resumed["events"] == []
        assert resumed["outcome"]["message"] == "latest failure"
        scheduler_mod.rearm_interactive_tape(CONV)
        assert scheduler_mod.tape_snapshot(CONV).get("outcome") is None
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_tape_snapshot_captures_events_and_cursor_as_one_step():
    """#1182 review round 11 (CodeRabbit): the snapshot's events slice
    and its offset are captured under the tape lock - a concurrent
    writer can never slip an event between the two reads (the next pull
    would then re-deliver it and the client's appendTape, which
    concatenates without dedup, would double it). The lock is the
    mechanism; this test pins the observable contract: the returned
    events are EXACTLY the window [cursor, seq) the response reports -
    never a wider slice from a later append."""
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        scheduler_mod._tape_append(CONV, {"type": "thinking", "text": "a"})
        scheduler_mod._tape_append(CONV, {"type": "thinking", "text": "b"})
        snap = scheduler_mod.tape_snapshot(CONV, after=1)
        # The window is [after, seq): exactly event "b", and the offset
        # is the sequence PAST it.
        assert [ev["text"] for ev in snap["events"]] == ["b"]
        assert snap["offset"] == 2
        # A second snapshot from the same cursor returns the same window
        # plus anything appended after - never fewer, never a gap.
        scheduler_mod._tape_append(CONV, {"type": "thinking", "text": "c"})
        snap2 = scheduler_mod.tape_snapshot(CONV, after=1)
        assert [ev["text"] for ev in snap2["events"]] == ["b", "c"]
        assert snap2["offset"] == 3
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_refused_fire_never_touches_the_winning_runs_buffer(monkeypatch):
    """#1182 review round 11 (CodeRabbit): a scheduled fire that loses
    the conversation's claim (an interactive run claimed it during the
    fire's awaits) must never replace or settle the winner's live tape
    buffer. The refused fire's run_agent stream yields a non-fatal
    busy error; the fire's relay appends nothing and its finally leaves
    the interactive buffer's running flag and owner tag intact."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    async def fake_claimed(*args, **kwargs):
        # The refusal shape run_agent yields when the claim is held.
        yield agent_loop._ndjson({
            "type": "error",
            "message": "a turn is already running in this conversation",
            "fatal": False,
            "kind": "busy",
        })

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def scenario():
        # The interactive run owns the conversation and its LIVE buffer.
        scheduler_mod._tape_buffers[CONV] = {
            "seq": 4, "running": True, "events": [], "owner": "interactive",
        }
        agent_loop._running_convs.add(CONV)
        try:
            await _drain_one_event("one-shot-refused", "do the thing")
        finally:
            agent_loop._running_convs.discard(CONV)
        buf = scheduler_mod._tape_buffers.get(CONV)
        # The winner's buffer is untouched: still live, still owned by
        # the interactive run, sequence intact, nothing appended.
        assert buf is not None
        assert buf["running"] is True
        assert buf["owner"] == "interactive"
        assert buf["seq"] == 4
        assert buf["events"] == []
        # And the tape still reports the conversation as running - the
        # refused fire did not settle it.
        assert scheduler_mod.tape_snapshot(CONV)["running"] is True

    try:
        await scenario()
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_fire_racing_a_late_claim_never_stamps_over_the_winner(monkeypatch):
    """#1182 review round 12 (CodeRabbit, "race remains before that
    point"): fire_agent's initial agent_is_running check passes, then an
    interactive run claims the conversation DURING the fire's awaits -
    before the fire stamps its tape and before the interactive run rearms
    its own. The claim re-check inside the locked stamp step must see the
    claim and SKIP the stamp: the fire appends nothing and settles
    nothing, so the interactive run's rearm finds an unclaimed
    conversation, arms its own buffer, and its events record.

    The race the round-11 test could not reach: it started with the
    interactive buffer ALREADY in place (a live buffer the round-11
    guard already handled). Here the conversation is CLAIMED but has
    NO buffer yet - the interactive run claimed during the fire's
    awaits and has not rearmed. The stamp's claim re-check must see
    the claim and skip: without it the fire stamped a scheduled buffer
    over an unbuffered claim, and the interactive rearm (which refuses
    a live foreign buffer) left the run recording nowhere."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    # THE RACE WINDOW (#1261 shape, injected at the stamp boundary
    # per the review round): the drain's busy check passed (the
    # conversation was unclaimed), then the interactive run claimed the
    # conversation during the drain's awaits - AFTER the busy check and
    # BEFORE the locked stamp step. The claim is injected through an
    # awaited drain dependency that sits exactly in that window
    # (_drain_prompt, awaited after the claim and before the stamp), so
    # the re-check inside the locked stamp step genuinely sees a claimed,
    # UNBUFFERED conversation - not a claim the fake run_agent adds
    # after the stamp already passed.
    real_drain_prompt = scheduler_mod._drain_prompt
    claimed_once = {"done": False}

    async def prompt_then_claim(agent, events):
        # The interactive run's claim lands here - during the drain's
        # await, after the busy check and before the stamp: claimed, but
        # it has NOT rearmed its buffer yet.
        if not claimed_once["done"]:
            claimed_once["done"] = True
            agent_loop._running_convs.add(CONV)
        return await real_drain_prompt(agent, events)

    async def fake_run_agent(conversation_id, user_text, workspace, **kwargs):
        # The REAL run_agent refuses a busy claim (kind=busy, fatal=False)
        # when the conversation is already claimed - and the claim was
        # injected above, during the drain's awaits. The drain's stream
        # therefore ends in a refusal: it never executed, so the events
        # stay pending and uncharged (the #1261 review refusal posture).
        yield agent_loop._ndjson({
            "type": "error",
            "message": "a turn is already running in this conversation",
            "fatal": False,
            "kind": "busy",
        })

    # The drain reads run_agent from backend.agent.loop INSIDE the
    # function body - patch the module attribute it reads.
    monkeypatch.setattr("backend.agent.loop.run_agent", fake_run_agent)
    monkeypatch.setattr(
        scheduler_mod, "_drain_prompt", prompt_then_claim
    )

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        await _drain_one_event("one-shot-race", "do the thing")
        # Assert INSIDE the try (before any teardown path can run): the
        # fire never stamped - the stamp's claim re-check saw the
        # injected claim and skipped, so NO scheduled buffer was ever
        # created (the buffer map holds nothing for this conversation).
        # The run_agent fake yielded the busy refusal (the real shape for
        # a claimed conversation), so the drain's refusal posture kept
        # the event pending and uncharged.
        assert scheduler_mod._tape_buffers.get(CONV) is None, (
            "the fire must not stamp a scheduled buffer over a claimed "
            "conversation"
        )
        from backend.db.database import get_agent_events

        rows = await get_agent_events("one-shot-race")
        assert rows, "the one-shot event must exist"
        assert rows[0]["state"] == "pending", (
            "a refused fire must NOT retire the event (it stays pending)"
        )
        assert rows[0]["attempts"] == 0, (
            "a refused admission is not an attempt - the claim bump is returned"
        )
    finally:
        # The interactive run's own teardown is not running here (the
        # fake yields straight through run_agent's wrapper), so the
        # claim must be released by hand.
        agent_loop._running_convs.discard(CONV)


@pytest.mark.asyncio
async def test_rearm_retires_a_scheduled_buffer_when_the_conversation_is_claimed(monkeypatch):
    """#1182 review round 13 (CodeRabbit, "a race remains after the
    stamp"): the fire stamped its scheduled tape, then an interactive
    run claimed the conversation DURING the fire's awaits - the
    interactive run's rearm must NOT leave the scheduled buffer in
    place. Ownership follows the successful claim: the claimed
    conversation's live scheduled buffer is retired (settled - events
    stay readable) and the rearm arms a fresh interactive buffer, so
    the winner records its events and the fire's relay (whose append
    takes its own buffer object as `expected` and is refused once that
    object is no longer current) never writes into the winner's tape."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    # THE RACE STATE: the fire stamped a live scheduled buffer; the
    # interactive run has claimed the conversation (agent_is_running)
    # but has not rearmed yet. #1182 review round 14 (independent
    # verification): the interactive run's rearm carries no `scheduled`
    # role, which is what marks the live scheduled buffer as a loser's -
    # a real fire that won its claim would call rearm(scheduled=True).
    scheduler_mod._tape_buffers[CONV] = {
        "seq": 7, "running": True, "events": [
            {"type": "thinking", "text": "fire early event"},
        ], "owner": "scheduled",
    }
    agent_loop._running_convs.add(CONV)
    try:
        # The interactive run's rearm (the real call site: inside
        # run_agent's successful-claim body).
        scheduler_mod.rearm_interactive_tape(CONV)
        buf = scheduler_mod._tape_buffers.get(CONV)
        assert buf is not None
        # The winner now owns the tape and its events record.
        assert buf["owner"] == "interactive"
        assert buf["running"] is True
        assert buf["seq"] == 7  # the cumulative sequence continues
        assert buf["events"] == []
        scheduler_mod._tape_append(CONV, {"type": "thinking", "text": "interactive works"})
        assert [ev["type"] for ev in buf["events"]] == ["thinking"]
        assert buf["seq"] == 8
        # The snapshot serves the interactive run's events, not the
        # retired scheduled buffer's.
        snap = scheduler_mod.tape_snapshot(CONV, after=7)
        # #1182 round 14: the served event rides its cumulative sequence.
        assert snap["events"] == [
            {"type": "thinking", "text": "interactive works", "tape_seq": 8}
        ]
        assert snap["offset"] == 8
    finally:
        agent_loop._running_convs.discard(CONV)
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_successful_fire_keeps_its_own_tape_through_the_real_claim_path(monkeypatch):
    """#1182 review round 14 (CodeRabbit re-check, "a successful scheduled
    fire records every event twice" / "test a successful fire through the
    real claim path"): a NORMAL successful fire - _run_and_settle stamps,
    run_agent claims (the claim is taken AFTER the stamp), rearm runs
    inside the claim body - must keep the buffer it stamped and record
    each event exactly once, with the same sequence on the socket.

    Stub only the model body. The real run_agent must acquire the claim,
    keep the scheduled buffer and publish after recording.
    """
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    frames = []
    monkeypatch.setattr(hub, "fanout_line", lambda cid, line: frames.append(
        json.loads(line) if isinstance(line, str) else line))
    claimed_buffers = []

    async def fake_claimed(conversation_id, *args, **kwargs):
        assert agent_loop.agent_is_running(conversation_id)
        claimed_buffers.append(scheduler_mod._tape_buffers[conversation_id])
        yield agent_loop._ndjson({"type": "thinking", "text": "fire works"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    # A finished predecessor buffer, so "seq continues" is observable.
    scheduler_mod._tape_buffers[CONV] = {
        "seq": 5, "running": False, "events": [], "owner": "scheduled",
        "settled": True,
    }
    agent_loop._running_convs.discard(CONV)
    try:
        await _drain_one_event("own-buffer-fire", "do the thing")
        buf = scheduler_mod._tape_buffers.get(CONV)
        assert buf is not None
        assert len(claimed_buffers) == 1 and claimed_buffers[0] is buf
        assert not agent_loop.agent_is_running(CONV)
        # Still the scheduled fire's buffer, continuing the sequence.
        assert buf["owner"] == "scheduled"
        assert buf["seq"] == 7
        # One recording per frame, no second append by the scheduler.
        assert [ev["type"] for ev in buf["events"]] == ["thinking", "done"]
        assert [ev["tape_seq"] for ev in buf["events"]] == [6, 7]
        assert frames == buf["events"]
        # ... and the fire's own finally settled exactly this buffer.
        assert buf["running"] is False and buf["settled"] is True
    finally:
        agent_loop._running_convs.discard(CONV)
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_fire_that_lost_the_claim_race_cannot_write_into_the_winners_tape():
    """The round-13 race under the new ownership rule: the fire stamped a
    live buffer, then an INTERACTIVE run won the claim. The winner's rearm
    retires that buffer; the losing fire's relay still holds the old
    object and its append must be REFUSED (ownership is object identity,
    checked atomically in _tape_append) - so the fire can neither write
    into the winner's tape nor settle it."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    fire_buf = {"seq": 4, "running": True, "events": [], "owner": "scheduled"}
    scheduler_mod._tape_buffers[CONV] = fire_buf
    agent_loop._running_convs.discard(CONV)
    try:
        assert agent_loop.try_begin_run(CONV)           # the interactive run
        winner = scheduler_mod.rearm_interactive_tape(CONV)   # not scheduled
        assert winner is not fire_buf and winner["owner"] == "interactive"
        assert fire_buf["running"] is False and fire_buf["settled"] is True
        # The losing fire's relay tries to record an event.
        assert scheduler_mod._tape_append(
            CONV, {"type": "text", "text": "loser"}, expected=fire_buf) is False
        assert winner["events"] == [] and winner["seq"] == 4
        # The winner's own write lands, and with its sequence.
        assert scheduler_mod._tape_append(
            CONV, {"type": "text", "text": "winner"}, expected=winner) is True
        assert winner["seq"] == 5
    finally:
        agent_loop._running_convs.discard(CONV)
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_tape_ownership_check_and_append_are_one_atomic_step():
    """#1182 review round 14 (CodeRabbit re-check): "keep the ownership
    check and append atomic". The writer passes its buffer object and
    _tape_append tests identity under the SAME lock acquisition as the
    append - a rearm that replaces the buffer between a writer's decision
    and its write cannot make that write land in the replacement."""
    from backend.agent import scheduler as scheduler_mod

    mine = {"seq": 2, "running": True, "events": [], "owner": "interactive"}
    scheduler_mod._tape_buffers[CONV] = mine
    try:
        replacement = {"seq": 2, "running": True, "events": [],
                       "owner": "interactive"}
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers[CONV] = replacement   # swapped underneath
        assert scheduler_mod._tape_append(
            CONV, {"type": "text", "text": "late"}, expected=mine) is False
        assert replacement["events"] == [] and replacement["seq"] == 2
        # A pre-existing caller (no `expected`) keeps the unconditional append.
        assert scheduler_mod._tape_append(
            CONV, {"type": "text", "text": "ok"}) is True
        assert replacement["seq"] == 3
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_rearm_an_interactive_run_replaces_a_live_fire_buffer():
    """The interactive side of the rule: a run that claims the conversation
    and does NOT declare itself scheduled owns an INTERACTIVE buffer. The
    still-live scheduled buffer it finds can only be a fire that lost the
    claim race, so it is retired (events stay readable) and the winner's
    buffer continues the cumulative sequence.

    #1182 review round 14 (independent verification): the old test here
    expected rearm to KEEP the fire's buffer for an unidentified caller
    because the conversation was "unclaimed" - but rearm only ever runs
    inside a successful claim body, so "unclaimed" was a state production
    never reaches; the role is the only reliable signal."""
    from backend.agent import scheduler as scheduler_mod

    fire = {"seq": 3, "running": True, "events": [
        {"type": "thinking", "text": "fire early event", "tape_seq": 3},
    ], "owner": "scheduled"}
    scheduler_mod._tape_buffers[CONV] = fire
    try:
        armed = scheduler_mod.rearm_interactive_tape(CONV)
        buf = scheduler_mod._tape_buffers.get(CONV)
        assert buf is not None
        assert buf is armed
        assert buf is not fire
        assert buf["owner"] == "interactive"
        assert buf["running"] is True
        # The cumulative sequence continues; the retired events stay
        # readable for catch-up on the old object.
        assert buf["seq"] == 3 and buf["events"] == []
        assert fire["running"] is False and fire["settled"] is True
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_fanned_out_frames_carry_their_tape_sequence(monkeypatch):
    """#1182 review round 12 (CodeRabbit, "tapeOffset does not advance"):
    the run loop's fan-out tap stamps each recorded event's tape
    sequence onto the FANNED-OUT payload (the initiating NDJSON line
    stays verbatim - dual-path). The client mirror advances its
    catch-up cursor past every stamped frame, so an event the socket
    delivered between two pulls is never re-fetched by a later drain."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    fanned: list[dict] = []
    real_fanout = hub.fanout_line

    def spy_fanout(conversation_id, event):
        try:
            fanned.append(json.loads(event) if isinstance(event, str) else dict(event))
        except (ValueError, TypeError):
            pass
        return real_fanout(conversation_id, event)

    monkeypatch.setattr(hub, "fanout_line", spy_fanout)

    async def fake_claimed(*args, **kwargs):
        yield agent_loop._ndjson({"type": "thinking", "text": "one"})
        yield agent_loop._ndjson({"type": "done"})

    monkeypatch.setattr(agent_loop, "_run_agent_claimed", fake_claimed)

    async def fake_claim(cid):
        return True

    monkeypatch.setattr(
        agent_loop, "_try_begin_run_excluding_remote_lease", fake_claim
    )

    scheduler_mod._tape_buffers.pop(CONV, None)
    hub.reset()
    try:
        lines = [
            line
            async for line in agent_loop.run_agent(
                CONV, "hi", "", persist_user=False
            )
        ]
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)
        hub.reset()
    # The payload handed to fan-out carries the sequence (the run loop
    # stamps it before fan-out), and the initiating NDJSON lines are
    # UNTOUCHED (no tape_seq on the stream the initiating client reads).
    assert [ev.get("tape_seq") for ev in fanned] == [1, 2]
    assert [json.loads(line) for line in lines] == [
        {"type": "thinking", "text": "one"},
        {"type": "done"},
    ]


@pytest.mark.asyncio
async def test_fanned_out_wire_frame_carries_tape_seq_beside_the_event():
    """#1182 review round 12: the hub's wire frame carries the tape
    sequence as a FRAME field beside the event (the client mirror reads
    frame.tape_seq to advance its catch-up cursor) - the event payload
    itself stays clean."""
    got: list[dict] = []

    async def send(payload):
        got.append(json.loads(payload))

    session = {"send": send, "conversation_id": CONV}
    hub.subscribe(CONV, session)
    try:
        hub.fanout_line(CONV, json.dumps(
            {"type": "thinking", "text": "stamped", "tape_seq": 7}))
        # create_task needs a loop tick to actually run.
        await asyncio.sleep(0.05)
    finally:
        hub.unsubscribe(CONV, session)
    assert len(got) == 1, "no frame delivered"
    frame = got[0]
    assert frame["type"] == "run_event"
    assert frame["conversation_id"] == CONV
    assert frame["tape_seq"] == 7
    # #1182 review round 14 (CodeRabbit, "Keep tape sequence IDs scoped
    # to a backend instance"): the epoch rides every stamped frame.
    assert frame["epoch"] == hub.BACKEND_EPOCH
    assert "tape_seq" not in frame["event"]
    assert frame["event"] == {"type": "thinking", "text": "stamped"}


def test_rearm_does_not_steal_a_settled_scheduled_buffer():
    """#1182 review round 11: a SETTLED scheduled buffer (a fire that
    finished) is re-armable by the next interactive run - the old
    `running`-only check would have let a settled-but-still-flagged
    buffer block the re-arm. A LIVE fire buffer stays untouched."""
    from backend.agent import scheduler as scheduler_mod

    settled = {
        "seq": 7, "running": True, "events": [], "owner": "scheduled",
        "settled": True,
    }
    scheduler_mod._tape_buffers[CONV] = settled
    try:
        scheduler_mod.rearm_interactive_tape(CONV)
        buf = scheduler_mod._tape_buffers[CONV]
        assert buf is not settled
        assert buf["owner"] == "interactive"
        assert buf["seq"] == 7  # the cumulative sequence continues
        assert buf["running"] is True
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_tape_snapshot_carries_the_pending_approval_and_plan_gates():
    """#1229 review round 16 (CodeRabbit, main.py:1775): an ask-mode tool
    approval and an exit_plan plan approval hydrate from the snapshot's
    OWN field (pending_gate) - a client that missed the approval_request
    frame recovered no card and the run parked with nothing to answer.
    The lanes never leak into each other: an approval record never rides
    pending_question, a question record never rides pending_gate."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers[CONV] = {
        "seq": 2, "running": True, "events": [], "owner": "interactive",
    }
    try:
        # Nothing pending: both fields present and null.
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["pending_question"] is None
        assert snap["pending_gate"] is None
        # An approval registration rides pending_gate with the tool + args.
        agent_loop.note_pending_question(
            CONV, "tc1", {"command": "rm -rf /tmp/x"},
            kind="approval", tool="bash",
        )
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["pending_gate"] == {
            "call_id": "tc1",
            "args": {"command": "rm -rf /tmp/x"},
            "kind": "approval",
            "tool": "bash",
        }
        assert snap["pending_question"] is None,             "an approval record must never hydrate a question card"
        # A plan registration rides the same field with kind "plan".
        agent_loop.note_pending_question(
            CONV, "tc2", {"plan": "1. do it"}, kind="plan",
        )
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["pending_gate"]["kind"] == "plan"
        assert snap["pending_gate"]["call_id"] == "tc2"
        # The gate clears: the field goes null (the wait's finally owns it).
        agent_loop.clear_pending_question(CONV, "tc2")
        agent_loop.clear_pending_question(CONV, "tc1")
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["pending_gate"] is None
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)
        agent_loop.clear_pending_question(CONV)


def test_tape_append_preserves_the_park_metadata():
    """#1316 review (CodeRabbit, Major): the producer must not trim the
    park mark away. The local loop's park frame carries "parked": True
    plus a "question parked" reason (#1295); the remote driver's parks
    carry the reason-only shape. The client's parked-stop predicates
    (tapeHasParkedStop / tapeOutcomeIsPark) read exactly these fields
    off the serialized snapshot - trimmed away, a real parked stop reads
    as a cancellation and the terminal reconcile wipes the parked card
    (#1316's bug shape through the tape path). The mark must survive in
    BOTH the event window and the outcome (the same trimmed dict)."""
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        # The local loop's park frame (loop.py's ask_user park exit).
        scheduler_mod._tape_append(CONV, {
            "type": "tool_start", "name": "ask_user",
            "call_id": "call-1", "args": {"question": "Which option?"},
        })
        scheduler_mod._tape_append(CONV, {
            "type": "stopped",
            "parked": True,
            "reason": "question parked (conv=4242 call=call-1) - run ended mid-question",
        })
        snap = scheduler_mod.tape_snapshot(CONV)
        stop = snap["events"][-1]
        assert stop["parked"] is True
        assert "question parked" in stop["reason"]
        # The outcome is the same trimmed frame - the mark rides too.
        assert snap["outcome"]["parked"] is True
        assert "question parked" in snap["outcome"]["reason"]
        # The remote driver's reason-only park shape rides the same fields.
        scheduler_mod._tape_append(CONV, {
            "type": "stopped", "reason": "question parked - run ended",
        })
        snap = scheduler_mod.tape_snapshot(CONV)
        assert "question parked" in snap["outcome"]["reason"]
        # A plain (non-park) stop stays clean: no fabricated flag.
        scheduler_mod._tape_append(CONV, {
            "type": "stopped", "reason": "cancelled by user",
        })
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["outcome"]["reason"] == "cancelled by user"
        assert "parked" not in snap["outcome"]
        assert "parked" not in snap["events"][-1]
    finally:
        scheduler_mod._tape_buffers.pop(CONV, None)
