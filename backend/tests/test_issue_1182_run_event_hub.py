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
    lan_host._loaded = True
    yield
    lan_host._sessions.clear()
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
            assert ack == {"type": "subscribed", "conversation_id": CONV}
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
                assert ack == {"type": "subscribed", "conversation_id": cid}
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
                assert ack == {"type": "subscribed", "conversation_id": CONV}
                assert hub.subscriber_count(CONV) == 1
                frames.append({"subscribed": True})

    asyncio.run(run())
    assert frames and frames[0]["subscribed"] is True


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