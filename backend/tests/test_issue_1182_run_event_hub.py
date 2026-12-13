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
    # The buffer now carries an owner tag: the tap writes only for an
    # interactive-owned buffer, the fire (owner="scheduled") relays
    # through its own single append.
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
        await scheduler_mod._run_and_settle(
            "one-shot-1", CONV, "do the thing", "", "default", "medium",
            one_shot=True,
        )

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
        await scheduler_mod._run_and_settle(
            "one-shot-1", CONV, "do the thing", "", "default", "medium",
            one_shot=True,
        )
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
    # The single-writer rule's other half: while a scheduled fire's
    # buffer is LIVE (running), an interactive run's rearm must not
    # replace it - the fire's relay is that run's one writer, and a
    # re-stamp here would double every event (round 3's shape).
    from backend.agent import scheduler as scheduler_mod

    live = {"seq": 0, "running": True, "events": [], "owner": "scheduled"}
    scheduler_mod._tape_buffers[CONV] = live
    try:
        scheduler_mod.rearm_interactive_tape(CONV)
        assert scheduler_mod._tape_buffers[CONV] is live
        assert scheduler_mod._tape_buffers[CONV]["owner"] == "scheduled"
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
        await scheduler_mod._run_and_settle(
            "one-shot-1", CONV, "do the thing", "", "default", "medium",
            one_shot=True,
        )
        first = scheduler_mod.tape_snapshot(CONV)
        # The fake yields text+done per fire.
        assert first["offset"] == 2
        assert [ev["type"] for ev in first["events"]] == ["text", "done"]

        # 2. A SECOND scheduled fire re-stamps the buffer but CONTINUES
        #    the sequence: the fresh events are indexed from 3, not 0.
        await scheduler_mod._run_and_settle(
            "one-shot-2", CONV, "do the thing again", "", "default", "medium",
            one_shot=True,
        )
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


# ---- 11. review round 11: tape atomicity + the refused fire ----------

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
            await scheduler_mod._run_and_settle(
                "one-shot-refused", CONV, "do the thing", "", "default",
                "medium", one_shot=True,
            )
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

    async def fake_run_agent(conversation_id, user_text, workspace, **kwargs):
        # The interactive run's body: it claims + rearms INSIDE
        # run_agent's successful-claim body (the real shape), and its
        # tape tap (the real run_agent's body) records every event.
        agent_loop._running_convs.add(CONV)
        scheduler_mod.rearm_interactive_tape(CONV)
        for ev in (
            {"type": "thinking", "text": "interactive works"},
            {"type": "done"},
        ):
            buf = scheduler_mod._tape_buffers.get(CONV)
            if buf is not None and buf.get("owner") == "interactive":
                scheduler_mod._tape_append(CONV, ev)
            yield agent_loop._ndjson(ev)

    # _run_and_settle imports run_agent from backend.agent.loop INSIDE
    # the function body - patch the module attribute it reads.
    monkeypatch.setattr("backend.agent.loop.run_agent", fake_run_agent)

    # THE RACE WINDOW: fire_agent's initial agent_is_running check
    # passed, then it awaited (_patch / list_instructions); the
    # interactive run claimed the conversation in that window. The
    # claim is therefore ALREADY held when _run_and_settle reaches its
    # stamp step - the re-check inside the locked step must see it.
    agent_loop._running_convs.add(CONV)
    scheduler_mod._tape_buffers.pop(CONV, None)
    try:
        await scheduler_mod._run_and_settle(
            "one-shot-race", CONV, "do the thing", "", "default",
            "medium", one_shot=True,
        )
        # Assert INSIDE the try (before any teardown path can run): the
        # fire never stamped - the buffer is the interactive run's, its
        # events recorded, and its sequence intact (no foreign re-stamp
        # reset it). The fire's relay appended nothing and its finally
        # settled nothing (stamped=False).
        buf = scheduler_mod._tape_buffers.get(CONV)
        assert buf is not None
        assert buf["owner"] == "interactive"
        assert [ev["type"] for ev in buf["events"]] == ["thinking", "done"]
        assert buf["seq"] == 2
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
    the winner records its events and the fire's relay (whose finally
    settles only what it stamped, and whose append refuses a foreign
    buffer's owner) never writes into the winner's tape."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    # THE RACE STATE: the fire stamped a live scheduled buffer; the
    # interactive run has claimed the conversation (agent_is_running)
    # but has not rearmed yet. #1182 round 14: the claim carries a
    # generation token, and the fire's stamp predates it - the
    # mismatch is what marks the claim as FOREIGN (the fire's own
    # successful claim would match its stamp's generation).
    scheduler_mod._tape_buffers[CONV] = {
        "seq": 7, "running": True, "events": [
            {"type": "thinking", "text": "fire early event"},
        ], "owner": "scheduled", "gen": None,
    }
    agent_loop._running_convs.add(CONV)
    agent_loop._run_generations[CONV] = next(agent_loop._run_gen_counter)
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
        agent_loop._run_generations.pop(CONV, None)
        scheduler_mod._tape_buffers.pop(CONV, None)


@pytest.mark.asyncio
async def test_rearm_keeps_a_scheduled_buffer_whose_own_run_rearmed(monkeypatch):
    """#1182 review round 14 (CodeRabbit, "a successful scheduled fire
    records every event twice"): the fire stamped its scheduled buffer
    AND holds the claim when run_agent rearms - the round-13 rule
    ("claimed => foreign") retired the fire's OWN stamp, and both the
    interactive tap and the fire's relay appended every event. The
    claim's generation token discriminates: the rearm inside the
    stamping run's own body (generation match) keeps the buffer, so
    the fire's relay stays the single writer."""
    from backend.agent import loop as agent_loop
    from backend.agent import scheduler as scheduler_mod

    # THE FIRE'S OWN STATE: it stamped the buffer, then claimed the
    # conversation - the generation token recorded with the claim is
    # the one stamped into the buffer.
    gen = next(agent_loop._run_gen_counter)
    scheduler_mod._tape_buffers[CONV] = {
        "seq": 4, "running": True, "events": [
            {"type": "thinking", "text": "fire first event"},
        ], "owner": "scheduled", "gen": gen,
    }
    agent_loop._running_convs.add(CONV)
    agent_loop._run_generations[CONV] = gen
    try:
        # run_agent's successful-claim body calls rearm - inside the
        # STAMPING run, the generation matches.
        scheduler_mod.rearm_interactive_tape(CONV)
        buf = scheduler_mod._tape_buffers.get(CONV)
        assert buf is not None
        # The fire's buffer SURVIVES its own rearm: owner, events and
        # sequence untouched - no interactive replacement was armed.
        assert buf["owner"] == "scheduled"
        assert buf["running"] is True
        assert [ev["type"] for ev in buf["events"]] == ["thinking"]
        assert buf["seq"] == 4
        # The relay's identity check (owner + generation) passes for
        # this fire: its append lands in its own buffer.
        scheduler_mod._tape_append(CONV, {"type": "done"})
        assert [ev["type"] for ev in buf["events"]] == ["thinking", "done"]
        assert buf["seq"] == 5
    finally:
        agent_loop._running_convs.discard(CONV)
        agent_loop._run_generations.pop(CONV, None)
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_rearm_keeps_an_unclaimed_live_fire_buffer_untouched():
    """The round-11 shape stays intact: NO claim on the conversation
    means the live scheduled buffer is the fire's own - one writer per
    run - and the rearm leaves it untouched."""
    from backend.agent import scheduler as scheduler_mod

    scheduler_mod._tape_buffers[CONV] = {
        "seq": 3, "running": True, "events": [], "owner": "scheduled",
    }
    try:
        scheduler_mod.rearm_interactive_tape(CONV)
        buf = scheduler_mod._tape_buffers.get(CONV)
        assert buf is not None
        assert buf["owner"] == "scheduled"
        assert buf["running"] is True
        assert "settled" not in buf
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
