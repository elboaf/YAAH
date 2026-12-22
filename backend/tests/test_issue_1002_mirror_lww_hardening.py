"""#1002 - #988 landing two: mirror-view + last-writer-wins hardening tests.

The multi-surface behaviors landing one deliberately deferred, pinned so
later refactors cannot silently break them. Producer-side: each test drives
the real seam (the ASGI app / the real run generator) and can fail.

Pinned here:
  1. Mirror views of one stream - the same conversation served from two
     client identities reflects the same run: phone-started turns stream
     back to the phone (real NDJSON seam), and stop / queue / steer from
     either surface act on the same run claim.
  2. Last-writer-wins resolution - a second turn against a running
     conversation is refused with 409 (the run guard serializes), the
     refusal is surfaced (the stream event kind the UI reads), and the
     user row is persisted EXACTLY ONCE (no duplicate, no corruption).
  3. Cross-loop integration - a phone-started run (real M8 bridge onto
     the primary loop) blocked on ask_user, answered mid-flight from the
     other surface through the real marshal path, end to end.
  4. The M11 image-query channel for the revoke case: a revoked device's
     cached image URLs stop resolving.

Out of scope (per the issue): any behavior change; headless-server
reconciliation. If a test proves a behavior wrong, that is a separate
fix issue.
"""

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import hub as hub_mod
from backend.agent import lan_host, loop as loop_mod
from backend.agent.config import load_config, save_config
from backend.main import app

PASSPHRASE = "lan-grill-secret"

DESKTOP = ("127.0.0.1", 51000)
PHONE = ("192.168.1.55", 44444)  # a private-LAN address, deliberately not loopback
LAN_HOST = "desktop-ip"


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
    """Isolated config + an empty session store + hosting ENABLED."""
    saved = load_config()
    save_config({"remote": {"passphrase": PASSPHRASE},
                 "lan_hosting": {"enabled": True, "port": 8766}})
    monkeypatch.setattr(lan_host, "suppressed", lambda: False)
    lan_host._sessions.clear()
    lan_host._loaded = True  # keep the empty store; disk is never consulted
    yield
    lan_host._sessions.clear()
    save_config(saved)


async def _pair(name: str = "phone") -> str:
    async with _phone_client() as c:
        res = await c.post("/api/lan/pair",
                           json={"passphrase": PASSPHRASE, "name": name})
        assert res.status_code == 200, res.text
        return res.json()["token"]


# --------------------------------------------------------------------------
# Shared scaffolding: a scripted model and a controllable in-flight run.
# --------------------------------------------------------------------------


class FakeStream:
    """Async iterator over preset events (the test_agent.py pattern)."""

    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


@pytest.fixture
def fake_model(monkeypatch):
    """Patch model_client.chat to return scripted responses per call."""
    scripts: list[list[dict]] = []

    async def fake_chat(messages, tools=None, stream=True):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop_mod.model_client, "chat", fake_chat)
    monkeypatch.setattr(loop_mod, "_generate_conversation_title",
                        lambda *_a, **_k: _none_title())
    return scripts


async def _none_title(*_a, **_k):
    return None


async def _conversation(title: str = "mirror") -> int:
    from backend.db.database import create_conversation

    return await create_conversation(title)


async def _run_in_background(cid: int, message: str = "go", *, workspace: str = ""):
    """Drive run_agent on the CURRENT loop, collecting events as they land.
    The run blocks wherever the script blocks (ask_user waits on the
    pending-answer future), so the caller can drive the other surfaces
    against the same claim mid-flight."""
    events: list[dict] = []
    task = asyncio.create_task(_collect(loop_mod.run_agent(cid, message, workspace), events))
    # Wait until the run actually claimed the conversation.
    for _ in range(500):
        if loop_mod.agent_is_running(cid):
            break
        await asyncio.sleep(0.01)
    assert loop_mod.agent_is_running(cid), "the run never claimed the conversation"
    return task, events


async def _collect(gen, events: list[dict]):
    async for line in gen:
        events.append(json.loads(line))


async def _subscribe_hub(cid: int, frames: list) -> dict:
    """Register a test session on the hub for `cid` BEFORE the POST.

    #1203: the turn POST returns immediately and the phone reads the
    event hub, so the test session subscribes first and appends every
    delivered frame. ``send`` MUST be a coroutine (the hub awaits it
    under a send timeout; a sync send raises TypeError and the session
    is dropped after one frame). The dict identity is the unsubscribe
    handle - a fresh dict per call, never a shared one.
    """
    async def send(payload):
        frames.append(json.loads(payload))

    session = {"send": send}
    hub_mod.subscribe(cid, session)
    return session


async def _await_driver(cid: int) -> None:
    """Await the conversation's server-run driver (None = already done).

    The driver entry is published synchronously before the POST
    returns; awaiting the task consumes the run to settlement (claim
    release + tape settle). The bridge test drives it from the PRIMARY
    loop's thread, where the driver actually lives.
    """
    task = loop_mod.server_run_task(cid)
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), timeout=15)


async def _drain_hub(frames: list) -> None:
    """Let the hub's scheduled frame deliveries land (one create_task
    beat behind each publish, then quiet)."""
    quiet = 0
    for _ in range(300):
        n = len(frames)
        await asyncio.sleep(0.01)
        if len(frames) == n:
            quiet += 1
            if quiet >= 3:
                break
        else:
            quiet = 0


async def _wait_for(predicate, timeout: float = 5.0) -> None:
    """Block until the predicate holds (bounded)."""
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never met")


async def _wait_parked(cid: int, call_id: str = "q1") -> None:
    """Block until the run has registered its ask_user question.

    #1263: the ask no longer BLOCKS - the run registers the question and
    the in-memory future, then ENDS mid-question. The registration window
    is short, so this waits for the durable parked row instead (the stable
    mid-question state: the row stands until an answer or cancel settles
    it). The claim alone is no proof the run is mid-flight: it is taken
    early in setup, so a test that acts on the claim alone can outrun the
    run. The parked row is the stable window where the card, the answer
    path and the cancel path all have something to act on.
    """
    from backend.db.database import get_parked_question_by_conv

    for _ in range(500):
        if await get_parked_question_by_conv(cid) is not None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"the run never parked on the question (conv={cid})")


# --------------------------------------------------------------------------
# 1. Mirror views of one stream
# --------------------------------------------------------------------------


async def test_a_phone_started_turn_streams_back_on_the_phone_seam(_clean, fake_model):
    """The mirror view, producer side: a turn started through the REAL
    LAN dispatcher reaches the phone as hub frames - the same
    conversation the desktop view reads (#1203: the POST returns
    immediately; the hub + tape carry every event to every client)."""
    from backend.db.database import get_messages

    cid = await _conversation("mirror-phone")
    fake_model.append([{"type": "content", "text": "streamed to the phone"},
                       {"type": "finish"}])

    token = await _pair("mirror-phone")
    frames: list[dict] = []
    session = await _subscribe_hub(cid, frames)
    try:
        async with _phone_client() as c:
            res = await c.post(f"/api/agent/{cid}",
                               json={"message": "hello", "workspace": ""},
                               headers={lan_host.TOKEN_HEADER: token})
            assert res.status_code == 200, res.text
            assert res.json() == {"run_started": True}, res.text
        # The driver is published synchronously before the POST returns;
        # await it (same-loop seam: the task is on THIS loop) so the run
        # is fully consumed, then drain the hub's scheduled deliveries.
        await _await_driver(cid)
        await _drain_hub(frames)
    finally:
        hub_mod.unsubscribe(cid, session)

    events = [f["event"] for f in frames]
    texts = [e.get("text", "") for e in events if e["type"] == "text"]
    assert "streamed to the phone" in texts
    assert events[-1]["type"] == "done"
    # And the persisted transcript is the ONE source both views mirror.
    rows = await get_messages(cid)
    assert any(r["role"] == "user" and r["content"] == "hello" for r in rows)
    assert any(r["role"] == "assistant" and "streamed to the phone" in (r["content"] or "")
               for r in rows)


async def test_stop_and_queue_from_either_surface_act_on_the_same_run(_clean, fake_model, monkeypatch):
    """Stop, queue and steer are conversation-scoped: a run started on one
    surface is controlled from the other. Driven through the real loop
    state (claim, cancel event, queue, steer flag) - not sentinels.

    #1263: the mid-flight window is a BLOCKING tool (a slow bash), not an
    ask_user - the ask now ENDS the run (park), releasing the claim, so an
    ask-flavored blocker would not hold the conversation anymore."""
    cid = await _conversation("mirror-control")
    # A bash call that hangs keeps the run mid-flight (claim held).
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [
            {"id": "b1", "type": "function",
             "function": {"name": "bash", "arguments": json.dumps({"command": "echo hi"})}},
        ]},
        {"type": "finish"},
    ])
    started = asyncio.Event()

    async def slow_bash(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()  # never returns

    monkeypatch.setattr(loop_mod, "execute_tool", slow_bash)

    task, events = await _run_in_background(cid, "start on the desktop")
    await _wait_for(lambda: started.is_set())

    # --- queue from the PHONE surface, against the desktop's run --------
    token = await _pair("mirror-phone")
    async with _phone_client() as c:
        queued = await c.post(f"/api/agent/{cid}/queue",
                              json={"message": "also check the tests"},
                              headers={lan_host.TOKEN_HEADER: token})
        assert queued.status_code == 200, queued.text
        listed = await c.get(f"/api/agent/{cid}/queue",
                             headers={lan_host.TOKEN_HEADER: token})
        assert listed.status_code == 200
        assert any(i["text"] == "also check the tests" for i in listed.json()["items"])

        # --- steer from the PHONE surface --------------------------------
        # The steer flag exists only while the run is mid-step; register
        # the event the way _run_agent_claimed does, then steer.
        steer_ev = asyncio.Event()
        loop_mod._steer_flags[cid] = steer_ev
        steered = await c.post(f"/api/agent/{cid}/steer",
                               headers={lan_host.TOKEN_HEADER: token})
        assert steered.status_code == 200, steered.text
        assert steered.json() == {"ok": True}
        assert steer_ev.is_set(), "the steer must reach the run's event"

        # --- the run is still busy: a second turn 409s -------------------
        busy = await c.post(f"/api/agent/{cid}",
                            json={"message": "second turn", "workspace": ""},
                            headers={lan_host.TOKEN_HEADER: token})
        assert busy.status_code == 409

        # --- stop from the DESKTOP surface -------------------------------
    async with _desktop_client() as c:
        stopped = await c.post(f"/api/agent/{cid}/cancel")
        assert stopped.status_code == 200

    # Stop ends the run at the tool boundary and the claim releases.
    await asyncio.wait_for(task, timeout=10)
    assert not loop_mod.agent_is_running(cid), "the claim must release after stop"
    assert events[-1]["type"] == "stopped"
    loop_mod._steer_flags.pop(cid, None)


# --------------------------------------------------------------------------
# 2. Last-writer-wins: the run guard serializes, the refusal is surfaced,
#    the user row lands exactly once.
# --------------------------------------------------------------------------


async def test_a_second_turn_is_refused_409_and_the_row_lands_once(_clean, fake_model, monkeypatch):
    """Two surfaces send against one running conversation: the guard
    refuses the second turn (409), and the persisted transcript carries
    the user row EXACTLY ONCE - no duplicate, no corruption.

    #1263: the mid-flight window is a BLOCKING tool (a slow bash), not an
    ask_user - the ask now ENDS the run (park), releasing the claim, so an
    ask-flavored blocker would not hold the conversation anymore."""
    from backend.db.database import get_messages

    cid = await _conversation("lww")
    # A bash call that hangs keeps the run mid-flight (claim held).
    fake_model.append([
        {"type": "content", "text": "working on it"},
        {"type": "tool_calls", "tool_calls": [
            {"id": "b1", "type": "function",
             "function": {"name": "bash", "arguments": json.dumps({"command": "echo hi"})}},
        ]},
        {"type": "finish"},
    ])
    started = asyncio.Event()

    async def slow_bash(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()  # never returns

    monkeypatch.setattr(loop_mod, "execute_tool", slow_bash)

    task, events = await _run_in_background(cid, "first writer")
    await _wait_for(lambda: started.is_set())

    # The second surface's turn is refused up front...
    async with _desktop_client() as c:
        refused = await c.post(f"/api/agent/{cid}",
                               json={"message": "second writer", "workspace": ""})
        assert refused.status_code == 409
        assert "already running" in refused.text

    # ...and if a client bypasses the endpoint and drives the generator
    # directly, the claim refuses with the busy event the UI reads.
    busy_events: list[dict] = []
    async for line in loop_mod.run_agent(cid, "second writer", ""):
        busy_events.append(json.loads(line))
    assert any(e["type"] == "error" and e.get("kind") == "busy" for e in busy_events)

    # Release the run, let it settle, then inspect the transcript.
    loop_mod.cancel_agent(cid)
    await asyncio.wait_for(task, timeout=10)

    rows = await get_messages(cid)
    user_rows = [r for r in rows if r["role"] == "user"]
    assert len(user_rows) == 1, f"the user row must land exactly once: {user_rows}"
    assert user_rows[0]["content"] == "first writer"


# --------------------------------------------------------------------------
# 3. Cross-loop integration: phone-started run + answer mid-flight.
# --------------------------------------------------------------------------


async def test_phone_started_run_answered_mid_flight_through_the_bridge(
    _clean, fake_model, monkeypatch
):
    """The M8 bridge + marshal path end to end: a phone-started turn runs
    on the PRIMARY loop (the bridge), parks on ask_user, and an answer
    delivered from the OTHER surface settles the durable parked row
    through the dual-path answer.

    #1263: the ask no longer blocks - the run ENDS mid-question, so the
    bridged run's end shape is the park (stopped, no done) and the answer
    rides the parked-row path (a plain chat has no inbox, so no resume
    event fires). The bridge + marshal contract this test pins is the
    CROSS-LOOP delivery: the answer lands on the primary loop's store.

    The primary loop is a separate event loop in a worker thread, exactly
    as production delivers it (the LAN listener's loop is not the primary);
    the answer is delivered through the REAL resolve_answer, which marshals
    onto the owner loop."""
    import threading

    from backend.db.database import get_messages, get_parked_question

    cid = await _conversation("bridge-answer")
    fake_model.append([
        {"type": "content", "text": "I need your call."},
        {"type": "tool_calls", "tool_calls": [
            {"id": "q1", "type": "function",
             "function": {"name": "ask_user",
                          "arguments": json.dumps({"question": "How to test?"})}},
        ]},
        {"type": "finish"},
    ])

    # The primary loop: a real event loop on a worker thread.
    primary = asyncio.new_event_loop()

    def _run_primary():
        asyncio.set_event_loop(primary)
        primary.run_forever()

    thread = threading.Thread(target=_run_primary, daemon=True)
    thread.start()
    monkeypatch.setattr("backend.main._primary_loop", primary)

    events: list[dict] = []
    try:
        # The phone's turn: driven on the CALLER's loop (the LAN
        # listener's shape), the run owned by a server task on the
        # PRIMARY loop (#1201/#1203 - the endpoint's cross-loop
        # admission handoff). #1203: the POST returns immediately; the
        # phone reads the hub, so subscribe first and await the driver's
        # end from the PRIMARY loop's thread side (the task lives
        # there - poll its done flag, never await a foreign task).
        token = await _pair("bridge-phone")

        frames: list[dict] = []
        session = await _subscribe_hub(cid, frames)
        try:
            async with _phone_client() as c:
                res = await c.post(f"/api/agent/{cid}",
                                   json={"message": "start from the phone",
                                         "workspace": ""},
                                   headers={lan_host.TOKEN_HEADER: token})
                assert res.status_code == 200, res.text
                assert res.json() == {"run_started": True}, res.text

            # Wait until the run has parked: the durable row stands (the
            # run ENDED mid-question, so the row is the stable state).
            from backend.db.database import get_parked_question_by_conv
            for _ in range(1000):
                if await get_parked_question_by_conv(cid) is not None:
                    break
                await asyncio.sleep(0.01)
            assert await get_parked_question_by_conv(cid) is not None, \
                "the bridged run never parked the question"

            # The answer arrives from the OTHER surface. This is the same
            # call POST /answer makes; resolve_answer marshals the
            # settlement onto the owner (primary) loop and reports
            # truthfully - the parked-row path settles the durable row.
            verdict = await loop_mod.resolve_answer(cid, "q1", "I'll test it myself")
            assert verdict is True, f"the answer must settle: {verdict!r}"

            # The driver is published synchronously before the POST returns;
            # the run ended at the park, so the entry is done. Poll its
            # done flag from here, then drain the hub's deliveries.
            task = loop_mod.server_run_task(cid)
            for _ in range(1500):
                if task is None or task.done():
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("the bridged run never completed")
            await _drain_hub(frames)
        finally:
            hub_mod.unsubscribe(cid, session)
    finally:
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()

    events = [f["event"] for f in frames]
    types = [e["type"] for e in events]
    # The park shape: the run ended mid-question (stopped, no done).
    assert "stopped" in types, events
    assert "done" not in types, events
    texts = [e.get("text", "") for e in events if e["type"] == "text"]
    assert any("I need your call." in t for t in texts), texts

    # The question is durable and the answer settled it.
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"


# --------------------------------------------------------------------------
# 4. M11 image-query channel: a revoked device's cached URLs stop resolving.
# --------------------------------------------------------------------------


async def test_a_revoked_device_cached_image_urls_stop_resolving(_clean, monkeypatch, tmp_path):
    """The revoke case for the M11 channel: <img> tags carry the session
    token as ?token=... (they cannot send headers). While the device is
    paired, the query channel serves the image; after revoke, the SAME url
    stops resolving - the token is the only thing that made it reachable."""
    from backend.agent import imagedata

    # A real stored image under the test images root.
    img_dir = tmp_path / "images"
    img_dir.mkdir()
    (img_dir / "cached.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    monkeypatch.setattr(imagedata, "IMAGES_ROOT", img_dir)

    token = await _pair("revoke-me")
    url = "/api/images/cached.png"

    # Paired: the query-param channel resolves (non-401 - the file exists).
    async with _phone_client() as c:
        before = await c.get(url, params={"token": token})
    assert before.status_code == 200, before.text

    # Revoke the device (desktop-only management route).
    async with _desktop_client() as c:
        sessions = await c.get("/api/lan/sessions")
        assert sessions.status_code == 200
        device_id = next(
            s["id"] for s in sessions.json()["devices"]
            if s.get("name") == "revoke-me"
        )
        revoked = await c.delete(f"/api/lan/sessions/{device_id}")
        assert revoked.status_code == 200, revoked.text

    # Same cached url: the revoked token no longer resolves.
    async with _phone_client() as c:
        after = await c.get(url, params={"token": token})
    assert after.status_code == 401, (
        f"a revoked device must not keep its cached image urls: {after.status_code}"
    )
