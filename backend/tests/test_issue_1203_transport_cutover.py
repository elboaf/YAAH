"""#1203 (ADR-0036): transport cutover - turn POSTs return immediately;
all clients (initiating or mirroring) read the hub WebSocket plus tape catch-up.

Pinned behaviors:
1. Local turn POST returns {"run_started": True} immediately (no streaming).
2. Remote turn POST returns {"run_started": True} immediately (no streaming).
3. Events flow to hub subscribers under the owner-qualified key for remote turns.
4. Events flow to hub subscribers under the int key for local turns.
5. The NDJSON endpoint shape is gone (no StreamingResponse in the turn routes).

The turn bodies are stubbed at the module seam (the claim/ownership shape is the
subject, not the model loop); the real endpoints, the real driver tasks and the
real hub registries carry the load.
"""

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import hub as hub_mod
from backend.agent import loop as loop_mod
from backend.agent import remote_runner as runner_mod
from backend.agent.remote_run_state import remote_runs as real_runs
from backend.db.database import create_conversation
from backend.main import app


WS = "remote:host-a:C:/repo"
PATH = "/api/remote/devices/host-a/turns/731"


@pytest.fixture
def _clean_hub():
    """Drop any subscription/tape state a test left behind."""
    hub_mod.reset()
    yield
    hub_mod.reset()


@pytest.fixture
def _clean_runs():
    """Drop any claim/driver state a test's stub turn left behind."""
    from backend.agent.loop import _handoff_custody
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    _handoff_custody.clear()
    yield
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    _handoff_custody.clear()


# --------------------------------------------------------------------------
# 1. Local turn POST returns immediately.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_turn_post_returns_immediately(_clean_hub, _clean_runs, monkeypatch):
    """The cutover contract: the turn POST returns {"run_started": True}
    without waiting for the run to finish. The driver task consumes the run
    to completion in the background; the client reads the hub."""
    cid = await create_conversation("1203-local-immediate")
    
    started = asyncio.Event()
    release_run = asyncio.Event()
    
    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # The REAL run_agent already claimed (the seam below replaces the
        # claim path with _always_claim): no try_begin_run here.
        try:
            started.set()
            await release_run.wait()
            yield '{"type": "text", "text": "done"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)
    
    # The seam is the INNER run body (_run_agent_claimed), NOT the
    # module-level run_agent: the endpoint's factory resolves run_agent
    # from the loop module at call time, so a main-module patch is never
    # seen. The inner seam keeps the real run_agent's claim/tape/hub
    # fan-out logic under test - the delivery channel is the subject.
    async def _always_claim(conversation_id):
        loop_mod._running_convs.add(conversation_id)
        return True

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)
    
    try:
        # #1229 review (Minor): a deadline on BOTH immediate-return
        # POSTs - if either route ever starts awaiting the driver, the
        # test must report the regression instead of hanging (HTTPX's
        # ASGI transport awaits the app directly, so the later
        # started.wait() timeout does not protect the POST itself).
        # The stub's event is released in the finally so a failed
        # assertion or timeout cannot leave the driver parked.
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            # The POST must return immediately (before the run finishes).
            res = await asyncio.wait_for(
                c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""}),
                timeout=5)
            assert res.status_code == 200
            assert res.json() == {"run_started": True}

            # The driver is running (claim held).
            await asyncio.wait_for(started.wait(), timeout=5)
            assert loop_mod.agent_is_running(cid)

            # Let the run finish.
            release_run.set()
            for _ in range(100):
                if not loop_mod.agent_is_running(cid):
                    break
                await asyncio.sleep(0.01)
    finally:
        release_run.set()

    assert not loop_mod.agent_is_running(cid), "the claim must release"


# --------------------------------------------------------------------------
# 2. Remote turn POST returns immediately.
# --------------------------------------------------------------------------


@pytest.fixture
def _remote_device(monkeypatch):
    """Register the test device and resolve the cached workspace row."""
    import backend.main as mainmod
    from backend.agent import remote as remote_mod
    
    class _FakeSession:
        host_id = "host-a"
    
    monkeypatch.setattr(mainmod, "_teardown_started", False)
    monkeypatch.setattr(mainmod, "_remote_device_profiles",
                        lambda: [{"host_id": "host-a"}])
    monkeypatch.setattr(remote_mod, "get_remote", lambda host_id=None: _FakeSession())
    
    async def fake_list(owner_id):
        return [{"conversation_id": "731", "workspace": WS}]
    
    monkeypatch.setattr(mainmod, "list_remote_conversations", fake_list)


@pytest.mark.asyncio
async def test_remote_turn_post_returns_immediately(_clean_hub, _clean_runs,
                                                     monkeypatch, _remote_device):
    """The cutover contract: the remote turn POST returns {"run_started": True}
    without waiting for the turn to finish."""
    started = asyncio.Event()
    release_turn = asyncio.Event()
    
    async def fake_turn(owner_id, conversation_id, message, workspace="",
                        model_override="", effort_override=None, claimed=False):
        assert claimed is True
        try:
            started.set()
            await release_turn.wait()
            yield '{"type": "done"}\n'
        finally:
            await real_runs.release(owner_id, conversation_id)
    
    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)
    
    try:
        # #1229 review (Minor): deadline on the immediate-return POST -
        # a route that starts awaiting the turn must fail the test, not
        # hang it. The stub's event releases in the finally.
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            res = await asyncio.wait_for(
                c.post(PATH, json={"message": "hi", "workspace": WS}),
                timeout=5)
            assert res.status_code == 200
            assert res.json() == {"run_started": True}

            # The driver is running (claim held).
            await asyncio.wait_for(started.wait(), timeout=5)
            assert await real_runs.is_running("host-a", "731")

            # Let the turn finish.
            release_turn.set()
            for _ in range(100):
                if not await real_runs.is_running("host-a", "731"):
                    break
                await asyncio.sleep(0.01)
    finally:
        release_turn.set()

    assert not await real_runs.is_running("host-a", "731")


# --------------------------------------------------------------------------
# 3. Events flow to hub subscribers (local + remote).
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_events_reach_hub_subscriber(_clean_hub, _clean_runs, monkeypatch):
    """A local turn's events fan out to the hub under the int key.

    Stubbed at the INNER seam (_run_agent_claimed) so the real run_agent's
    claim/tape/fan-out logic runs - the hub publish lives inside run_agent,
    not in the inner generator."""
    cid = await create_conversation("1203-local-hub")

    frames = []

    async def send(payload):
        frames.append(json.loads(payload))

    hub_mod.subscribe(cid, {"send": send, "conversation_id": cid})

    async def fake_claim(cid_):
        # #1229: the real claim adds the conversation to _running_convs
        # (the endpoint's claim-verdict read checks that set); the stub
        # must match the real claim's observable state.
        loop_mod._running_convs.add(cid_)
        return True

    async def fake_claimed(*args, **kwargs):
        yield loop_mod._ndjson({"type": "text", "text": "hello"})
        yield loop_mod._ndjson({"type": "done"})

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_claimed)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease", fake_claim)
    # The shutdown gate must be open for the driver to start.
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""})
        assert res.status_code == 200
        # Give the driver task time to run and fan out.
        for _ in range(100):
            if len(frames) >= 2:
                break
            await asyncio.sleep(0.01)

    assert len(frames) >= 2, f"the hub must receive the events, got {frames}"
    assert frames[0]["event"]["type"] == "text"
    assert frames[1]["event"]["type"] == "done"


@pytest.mark.asyncio
async def test_remote_events_reach_hub_subscriber_under_qualified_key(_clean_hub,
                                                                       _clean_runs,
                                                                       monkeypatch,
                                                                       _remote_device):
    """A remote turn's events fan out to the hub under the OWNER-QUALIFIED key
    (the shape #1182's review demanded and the bare remote id must never take)."""
    frames = []
    
    async def send(payload):
        frames.append(json.loads(payload))
    
    hub_key = hub_mod.remote_hub_key("host-a", "731")
    hub_mod.subscribe(hub_key, {"send": send, "conversation_id": hub_key})
    
    async def fake_turn(owner_id, conversation_id, message, workspace="",
                        model_override="", effort_override=None, claimed=False):
        assert claimed is True
        try:
            yield '{"type": "text", "text": "remote hello"}\n'
            yield '{"type": "done"}\n'
        finally:
            await real_runs.release(owner_id, conversation_id)
    
    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)
    
    # #1229 review (Minor): wait for the DRIVER to finish, then assert
    # the EXACT sequence under the qualified key - two copies of the
    # text frame and no done would pass a ">= 2 frames" check, and no
    # other test in this suite proves the dialog's done frame arrives.
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await asyncio.wait_for(
            c.post(PATH, json={"message": "hi", "workspace": WS}),
            timeout=5)
        assert res.status_code == 200
        # The driver releases its claim in its finally - poll for that.
        for _ in range(500):
            if not await real_runs.is_running("host-a", "731"):
                break
            await asyncio.sleep(0.01)
    assert not await real_runs.is_running("host-a", "731"), \
        "the driver must finish before the sequence assertion"

    assert len(frames) >= 2, "the hub must receive the events"
    # The frame's conversation_id echoes the qualified key.
    assert frames[0]["conversation_id"] == hub_key
    # The EXACT sequence: one text, then done - no duplicates, no
    # missing terminal frame.
    assert [f["event"]["type"] for f in frames] == ["text", "done"], frames


# --------------------------------------------------------------------------
# 4. The NDJSON endpoint shape is gone.
# --------------------------------------------------------------------------


def test_turn_routes_do_not_stream():
    """The cutover is atomic: the turn routes no longer return StreamingResponse."""
    import inspect
    from backend.main import api_agent_turn, api_remote_device_turn
    
    # The endpoint signatures and return types must not mention StreamingResponse.
    src_local = inspect.getsource(api_agent_turn)
    src_remote = inspect.getsource(api_remote_device_turn)
    
    assert "StreamingResponse" not in src_local, "local turn still streams"
    assert "StreamingResponse" not in src_remote, "remote turn still streams"
    assert "x-ndjson" not in src_local and "x-ndjson" not in src_remote, \
        "NDJSON media type still referenced"


# --------------------------------------------------------------------------
# 6. Admission refusals are honest verdicts (#1203 gap fix).
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shutdown_gate_refuses_the_post_with_503(
        _clean_hub, _clean_runs, monkeypatch):
    """The shutdown refusal must reach the client as a 503, not as a
    successful {"run_started": True}: with the response stream gone the
    HTTP status is the ONLY channel that can carry the refusal. A
    never-scheduled dummy task is indistinguishable from a started run
    at the endpoint - the refusal is a verdict sentinel, no task."""
    import backend.main as mainmod

    cid = await create_conversation("1203-shutdown-503")

    consumed = False

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        nonlocal consumed
        consumed = True
        assert loop_mod.try_begin_run(conversation_id)
        try:
            yield '{"type": "text", "text": "never runs"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)
    monkeypatch.setattr(mainmod, "teardown_started", lambda: True)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 503, res.text
        assert "shutting down" in res.json()["detail"]

    assert not consumed, "the run generator must never be created"
    assert cid not in loop_mod._server_runs, \
        "a refused admission must not publish a registry entry"
    assert not loop_mod.agent_is_running(cid), "no claim may be held"


@pytest.mark.asyncio
async def test_start_server_run_refusal_returns_a_verdict_not_a_task(_clean_runs, monkeypatch):
    """The refusal shape at the loop layer: RUN_SHUTTING_DOWN is a
    sentinel (not a never-scheduled task), so the endpoint's verdict
    checks cannot mistake a refusal for a started run."""
    import backend.main as mainmod

    cid = await create_conversation("1203-verdict-sentinel")

    monkeypatch.setattr(mainmod, "teardown_started", lambda: True)
    verdict = loop_mod.start_server_run(
        cid, lambda: _never_consumed())
    assert verdict is loop_mod.RUN_SHUTTING_DOWN
    assert cid not in loop_mod._server_runs


async def _never_consumed():
    raise AssertionError("the refused generator must never be created")
    yield  # pragma: no cover - keeps this an async generator function


# --------------------------------------------------------------------------
# 7. A driver failure fans out to hub subscribers (parity with the remote
#    driver: local subscribers must never wait on a terminal event that
#    will never come).
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_driver_failure_reaches_hub_subscribers(_clean_hub, _clean_runs, monkeypatch):
    """A run generator that raises OUTSIDE its own error path (the
    driver-level failure the run never gets to report) must fan out a
    fatal error event to every subscriber, exactly like the remote
    driver's except branch - and settle the tape so a catch-up poll
    never reads a run that no longer exists."""
    from backend.agent import scheduler as scheduler_mod

    cid = await create_conversation("1203-driver-failure")

    class BoomError(Exception):
        pass

    armed = {}

    async def _exploding_run(conversation_id, user_text, workspace="", **kwargs):
        """A run generator that raises mid-iteration - the driver-level
        failure shape the run's own error path never delivers.

        #1229 review (Minor): arm the tape FIRST and verify it reports
        running before raising - a missing tape already reads
        running:false, so the post-failure assertion would pass even if
        the driver stopped settling tapes."""
        armed["buf"] = scheduler_mod.rearm_interactive_tape(conversation_id)
        snap = scheduler_mod.tape_snapshot(conversation_id)
        assert snap.get("running"), \
            "the armed tape must report running before the failure"
        raise BoomError("driver died before the run body")
        yield  # pragma: no cover - keeps this an async generator function

    # A plain callable factory: the endpoint's _run_factory calls the seam
    # and the DRIVER consumes the returned async generator (an async
    # generator FUNCTION would return a generator, but the driver's
    # callable-factory detection would then CALL it again - a plain
    # wrapper keeps one call, one generator).
    def _seam(*args, **kwargs):
        return _exploding_run(*args, **kwargs)

    monkeypatch.setattr("backend.main.run_agent", _seam)

    frames: list[dict] = []

    async def send(payload):
        frames.append(json.loads(payload))

    session = {"send": send, "close": None}
    hub_mod.subscribe(cid, session)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 200
        assert res.json() == {"run_started": True}

        # Wait for the driver to fail and its frame to land.
        for _ in range(200):
            if frames:
                break
            await asyncio.sleep(0.01)

    assert frames, "the driver failure must fan out to subscribers"
    event = frames[-1]["event"]
    assert event["type"] == "error"
    assert event["fatal"] is True, \
        "a driver-level failure is marked fatal (the mirror's terminal branch)"
    assert "BoomError" in event["message"]

    # The tape settles: a catch-up poll must not read a live run that
    # no longer exists.
    snap = scheduler_mod.tape_snapshot(cid)
    assert not snap.get("running"), \
        "the failed driver must settle the tape buffer"

    assert not loop_mod.agent_is_running(cid)


@pytest.mark.asyncio
async def test_fatal_driver_error_lands_on_the_tape(_clean_hub, _clean_runs, monkeypatch):
    """#1229 review (Major): the fatal error a driver fans to live
    subscribers must ALSO be recorded on the run's own tape, so a
    catch-up reader that missed the live frame still sees the failure
    outcome instead of text + running:false with no error."""
    from backend.agent import scheduler as scheduler_mod

    cid = await create_conversation("1203-fatal-on-tape")

    class BoomError(Exception):
        pass

    async def _exploding_run(conversation_id, user_text, workspace="", **kwargs):
        """Arms the run's tape and connects it to the driver's registry
        entry THROUGH THE driver_entry channel the real run_agent uses
        (kwarg from the factory) - #1229 review round 6: an earlier
        version of this stub wrote the buffer into the registry dict
        DIRECTLY, masking the gap it was supposed to prove closed. A
        stub that receives no entry (the unconnected shape) leaves the
        tape empty and this test fails."""
        channel = kwargs.get("driver_entry")
        assert channel, "run_agent must pass the driver's entry channel"
        entry = channel.get("entry")
        assert entry, "the channel must carry the driver's registry entry"
        own = scheduler_mod.rearm_interactive_tape(conversation_id)
        # The identity guard mirrors run_agent's own arm: never write
        # into a successor's entry.
        if loop_mod._server_runs.get(conversation_id) is entry:
            entry["tape"] = own
        # The event is ALSO recorded on the tape by the run's own tap
        # (run_agent's inner loop) in production; the stub replaces that
        # seam, so record it here the same way (identity-guarded).
        scheduler_mod._tape_append(conversation_id,
                                   {"type": "text", "text": "working"},
                                   expected=own)
        yield loop_mod._ndjson({"type": "text", "text": "working"})
        raise BoomError("driver died mid-run")

    monkeypatch.setattr("backend.main.run_agent",
                        lambda *a, **k: _exploding_run(*a, **k))
    scheduler_mod._tape_buffers.pop(cid, None)

    frames: list[dict] = []

    async def send(payload):
        frames.append(json.loads(payload))

    hub_mod.subscribe(cid, {"send": send, "close": None})

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 200
        for _ in range(200):
            if frames:
                break
            await asyncio.sleep(0.01)

    assert frames, "the driver failure must fan out to subscribers"
    snap = scheduler_mod.tape_snapshot(cid)
    types = [ev["type"] for ev in snap["events"]]
    assert types == ["text", "error"], \
        f"the tape must carry the failure outcome, got {types}"
    err = snap["events"][-1]
    assert err["fatal"] is True and "BoomError" in err["message"]
    assert not snap.get("running"), "the failed driver settles the tape"
    # The live frame carried its tape sequence (catch-up cursor).
    assert frames[-1].get("tape_seq") is not None, \
        "the published fatal frame rides its tape sequence"


@pytest.mark.asyncio
async def test_real_run_agent_arm_connects_the_tape_to_the_registry(
        _clean_hub, _clean_runs, monkeypatch):
    """#1229 review (bot follow-up): the driver-failure test above stubs
    ``run_agent`` and writes through the channel itself; this test drives
    the REAL ``run_agent`` (the arm at loop.py's driver_entry channel)
    with the inner claimed body stubbed, and asserts the arm connects
    the armed tape buffer to the registry entry - the production shape
    the endpoint's factory uses on BOTH the primary and the LAN handoff
    path (the LAN path was missing ``entry_out`` until this round)."""
    from backend.agent import scheduler as scheduler_mod

    cid = await create_conversation("1229-arm-connection")

    stub_started = asyncio.Event()
    release = asyncio.Event()

    async def _always_claim(conversation_id):
        loop_mod._running_convs.add(conversation_id)
        return True

    async def parking_claimed(*args, **kwargs):
        stub_started.set()
        await release.wait()
        yield loop_mod._ndjson({"type": "text", "text": "done"})

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", parking_claimed)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)
    scheduler_mod._tape_buffers.pop(cid, None)

    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            res = await asyncio.wait_for(
                c.post(f"/api/agent/{cid}",
                       json={"message": "go", "workspace": ""}),
                timeout=5)
            assert res.status_code == 200
            # The real run_agent's arm ran: the registry entry carries
            # the armed tape buffer (the production connection the
            # driver's fatal branch reads at failure time).
            await asyncio.wait_for(stub_started.wait(), timeout=5)
            entry = loop_mod._server_runs.get(cid)
            assert entry is not None, "the registry entry must exist"
            assert entry["tape"] is not None, \
                "the arm must connect the tape to the registry entry"
            release.set()
            for _ in range(100):
                if not loop_mod.agent_is_running(cid):
                    break
                await asyncio.sleep(0.01)
    finally:
        release.set()

    assert not loop_mod.agent_is_running(cid), "the claim must release"


def test_settle_identity_guard_spares_a_successors_buffer():
    """#1229 review (Minor): the driver releases its claim BEFORE it
    settles the tape; a successor that claimed and re-armed in that gap
    owns the key now. Settlement with the expected buffer must retire
    only the caller's own buffer, never the successor's."""
    from backend.agent import scheduler as scheduler_mod

    conv = "remote:host-a:settle-identity"
    own = scheduler_mod.rearm_interactive_tape(conv)
    try:
        # The predecessor's settlement, identity-guarded.
        scheduler_mod.settle_interactive_tape(conv, expected=own)
        assert own["running"] is False and own["owner"] == "settled"
        # A successor re-arms a fresh buffer on the same key.
        succ = scheduler_mod.rearm_interactive_tape(conv)
        assert succ is not own
        # A LATE settlement of the predecessor must not retire it.
        scheduler_mod.settle_interactive_tape(conv, expected=own)
        snap = scheduler_mod.tape_snapshot(conv)
        assert snap["running"] is True, \
            "the successor's live buffer must keep reporting running"
    finally:
        scheduler_mod._tape_buffers.pop(conv, None)


@pytest.mark.asyncio
async def test_remote_tape_served_while_the_peer_is_offline(_clean_hub, _clean_runs, monkeypatch):
    """#1229 review (Minor): the tape is THIS backend's retained record
    (the remote driver appends into it here). A saved peer going offline
    must not 503 the catch-up reader - the retained events stay
    recoverable. An unknown device still 404s."""
    from backend.agent import scheduler as scheduler_mod
    from backend.agent import remote as remote_mod
    from backend.agent.config import load_config, save_config
    import backend.main as mainmod

    key = hub_mod.remote_hub_key("host-a", "731")
    buf = scheduler_mod.rearm_interactive_tape(key)
    scheduler_mod._tape_append(key, {"type": "text", "text": "retained"})
    scheduler_mod.settle_interactive_tape(key, expected=buf)
    saved_cfg = load_config()
    try:
        # A saved device with no live session (offline).
        monkeypatch.setattr(mainmod, "_remote_device_profiles",
                            lambda: [{"host_id": "host-a", "url": "http://h"}])
        monkeypatch.setattr(remote_mod, "get_remote",
                            lambda host_id=None: None)
        save_config({"remote": {"passphrase": "tape-offline-secret"}})
        headers = {"X-Yaah-Remote": "1",
                   "X-Yaah-Passphrase": "tape-offline-secret"}
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            res = await c.get("/api/remote/devices/host-a/tape?conversation_id=731",
                              headers=headers)
        assert res.status_code == 200, res.text
        body = res.json()
        assert [ev["type"] for ev in body["events"]] == ["text"]
        # An unknown device is still a 404 (saved-device validation stays).
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            res = await c.get(
                "/api/remote/devices/host-zz/tape?conversation_id=731",
                headers=headers)
        assert res.status_code == 404
    finally:
        scheduler_mod._tape_buffers.pop(key, None)
        save_config(saved_cfg)


# --------------------------------------------------------------------------
# 8. #1229 review: the claim verdict reaches the POSTING client. The
#    endpoint awaits the CLAIM verdict (never the model work) and
#    answers the refusal itself - request-scoped, not a conversation-
#    wide terminal event.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_busy_refusal_reaches_the_posting_client(
        _clean_hub, _clean_runs, monkeypatch):
    """A scheduled run wins the claim during the POST's metadata wait:
    the POST must answer 409 with the busy detail instead of a
    run_started for a turn that never runs."""
    import backend.main as mainmod
    from backend.db.database import RemoteProtocolError

    cid = await create_conversation("1203-busy-verdict")

    meta_gate = asyncio.Event()

    async def gated_meta(conversation_id_arg):
        await meta_gate.wait()
        return {"workspace": "", "chat_type": "chat"}

    monkeypatch.setattr(mainmod, "get_conversation_meta", gated_meta)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    # The claim is REFUSED busy: the conversation is already claimed
    # (the scheduled-run shape) when the run body checks.
    async def busy_claim(conversation_id):
        return False

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        busy_claim)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        post = asyncio.create_task(
            c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""}))
        # Let the POST park at the metadata gate (past the early check),
        # then release: the claim refuses and the verdict must reach
        # THIS request.
        for _ in range(200):
            if cid in loop_mod._reserved_cancel_events:
                break
            await asyncio.sleep(0.01)
        meta_gate.set()
        res = await asyncio.wait_for(post, timeout=10)
        assert res.status_code == 409, res.text
        assert "already running" in res.json()["detail"], res.text

    assert cid not in loop_mod._server_runs, \
        "a refused admission must not publish a registry entry"
    assert not loop_mod.agent_is_running(cid), "no claim may be held"


@pytest.mark.asyncio
async def test_lease_refusal_reaches_the_posting_client(
        _clean_hub, _clean_runs, monkeypatch):
    """The remote-edit-lease refusal (the #1229 anchor case): a local
    send against a chat with an active remote lease gets the refusal on
    the POST, not a run_started whose claim_refused yield the driver
    discards."""
    import backend.main as mainmod
    from backend.db.database import RemoteProtocolError

    cid = await create_conversation("1203-lease-verdict")

    async def lease_held(conversation_id):
        raise RemoteProtocolError("lease_held")

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        lease_held)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 409, res.text
        assert "lease" in res.json()["detail"], res.text

    assert cid not in loop_mod._server_runs
    assert not loop_mod.agent_is_running(cid)
    # The refusal-path cleanup left no residue for the next turn.
    assert cid not in loop_mod._reserved_cancel_events


@pytest.mark.asyncio
async def test_successful_claim_still_answers_run_started(
        _clean_hub, _clean_runs, monkeypatch):
    """The happy path is untouched: a claimed run answers
    {"run_started": True} immediately - the wait covers the claim
    only, never the model work."""
    import backend.main as mainmod

    cid = await create_conversation("1203-claimed-ok")
    release = asyncio.Event()

    async def held_run(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id)
        try:
            await release.wait()
            yield '{"type": "text", "text": "ok"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", held_run)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 200, res.text
        assert res.json() == {"run_started": True}
        # The POST returned while the run is still held: the wait did
        # NOT wait for the run.
        assert loop_mod.agent_is_running(cid)
    release.set()
    for _ in range(200):
        if not loop_mod.agent_is_running(cid):
            break
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_drained_handoff_items_recover_from_the_tape(
        _clean_hub, _clean_runs, monkeypatch):
    """#1229 review round 6 (Major): the queued_autosend handoff drains
    the queue and rides ONLY the hub frame - a client that misses that
    frame (ws-only drop) had no way to recover the prompts. The drained
    items now ride the tape snapshot's handoff field until a client
    accepts them (the accept endpoint clears the record)."""
    import backend.main as mainmod
    from backend.agent import scheduler as scheduler_mod

    cid = await create_conversation("1229-handoff-custody")

    async def _queued_run(conversation_id, user_text, workspace="", **kwargs):
        # The run's end drains the queue into the handoff: seed one
        # queued message, then let the real drain path produce the
        # queued_autosend event through the stub's own yield.
        loop_mod._message_queues[conversation_id] = [
            {"id": 1, "text": "follow up"},
        ]
        remaining = loop_mod._handoff_end_items(
            conversation_id, workspace="", fire_after_release=True)
        if remaining:
            yield loop_mod._ndjson({"type": "queued_autosend",
                                    "items": remaining})
        yield loop_mod._ndjson({"type": "done"})

    # The seam is the INNER run body (the suite's established shape):
    # the endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent wrapper - claim, entry channel, tape tap, hub fan-out -
    # stays under test.
    seen_custody: list = []

    async def _inner_body(conversation_id, user_text, workspace="", **kwargs):
        loop_mod._running_convs.add(conversation_id)
        try:
            loop_mod._message_queues[conversation_id] = [
                {"id": 1, "text": "follow up"},
            ]
            remaining = loop_mod._handoff_end_items(
                conversation_id, workspace="", fire_after_release=True)
            # The record's window: written at the drain, readable
            # through the tape snapshot until the frame is published.
            seen_custody.extend(loop_mod.handoff_custody_snapshot(cid))
            if remaining:
                yield loop_mod._ndjson({"type": "queued_autosend",
                                        "items": remaining})
            yield loop_mod._ndjson({"type": "done"})
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _inner_body)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    frames: list = []

    hub_mod.subscribe(cid, {"send": lambda p: frames.append(json.loads(p)),
                            "close": None})

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 200, res.text
        for _ in range(200):
            if frames:
                break
            await asyncio.sleep(0.01)

    assert frames, "the run's events must fan out to the hub"
    assert seen_custody and seen_custody[0]["text"] == "follow up", \
        f"the drained handoff items must be held in custody at the drain: {seen_custody}"
    # #1229 review round 16: the record SURVIVES the run's retirement -
    # a client that missed the live frame recovers it from the settled
    # snapshot, and the accept (the live-frame route) clears it. The
    # OLD contract ("the retired run releases the record") is the shape
    # the round-16 finding removed: the clear raced the client's async
    # accept and dropped the batch for any frame-missed client.
    await asyncio.sleep(0.05)
    assert loop_mod.handoff_custody_snapshot(cid),         "the custody record must outlive the run until an accept"
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c2:
        acc = await c2.post(f"/api/agent/{cid}/handoff-accept")
        assert acc.status_code == 200, acc.text
    for _ in range(200):
        if not loop_mod.handoff_custody_snapshot(cid):
            break
        await asyncio.sleep(0.01)
    assert not loop_mod.handoff_custody_snapshot(cid),         "accepting the handoff must clear the custody record"
    snap = scheduler_mod.tape_snapshot(cid)
    types = [e.get("type") for e in snap["events"]]
    assert types == ["queued_autosend", "done"], \
        f"the handoff must ride the tape: {snap}"


@pytest.mark.asyncio
async def test_new_claim_supersedes_a_held_handoff_record(
        _clean_hub, _clean_runs, monkeypatch):
    """A new run claiming the conversation supersedes any retained
    handoff record - a catch-up client must never re-fire prompts the
    new run already owns."""
    from backend.agent import loop as loop_mod

    cid = await create_conversation("1229-handoff-superseded")
    loop_mod.retain_handoff_items(cid, [{"id": 1, "text": "stale"}])
    assert loop_mod.handoff_custody_snapshot(cid)
    # note_run_started (the claim stamp) clears the record.
    from backend.agent import detached as detached_mod
    detached_mod.note_run_started(cid)
    assert not loop_mod.handoff_custody_snapshot(cid), \
        "a new claim must supersede a held handoff record"


@pytest.mark.asyncio
async def test_missed_frame_client_recovers_handoff_from_the_snapshot(
        _clean_hub, _clean_runs, monkeypatch):
    """#1229 review round 8 (bot follow-up): the ws-only-drop shape -
    NO hub subscriber at all. A client that missed the live handoff
    frame must recover the drained prompts from the tape SNAPSHOT
    (the `handoff_items` field) while the record is held, and the
    accept endpoint must clear it (the real route - the client once
    posted to the plural `/api/agents/...` prefix and 404'd silently).
    """
    import backend.main as mainmod
    from backend.agent import scheduler as scheduler_mod

    cid = await create_conversation("1229-handoff-missed-frame")

    # The deterministic pin for the ws-only-drop window: the run body
    # holds the record OPEN (the real driver's retirement clear is
    # stubbed away) and signals once the tape snapshot carries the
    # items. The window itself is the contract - a frame-missed client
    # reads it here; the retirement clear (the driver's finally) is
    # pinned by the round-6 test above.
    recovery_seen: list = []

    async def _inner_body_held(conversation_id, user_text, workspace="", **kwargs):
        loop_mod._running_convs.add(conversation_id)
        try:
            loop_mod._message_queues[conversation_id] = [
                {"id": 7, "text": "recovered follow up"},
            ]
            remaining = loop_mod._handoff_end_items(
                conversation_id, workspace="", fire_after_release=True)
            if remaining:
                yield loop_mod._ndjson({"type": "queued_autosend",
                                        "items": remaining})
            # The recovery read happens INSIDE the held window.
            for _ in range(400):
                snap = scheduler_mod.tape_snapshot(conversation_id)
                if snap.get("handoff_items"):
                    recovery_seen.append(snap)
                    break
                await asyncio.sleep(0.01)
            yield loop_mod._ndjson({"type": "done"})
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _inner_body_held)
    monkeypatch.setattr(mainmod, "_teardown_started", False)
    # Stub the clear for the WINDOW assertion only (the publication
    # site and the driver's retirement finally both resolve it through
    # the loop module's globals, so the setattr is seen at both). The
    # accept roundtrip below must exercise the REAL route -> the real
    # clear, so the stub is removed right before that POST.
    real_clear = loop_mod.clear_handoff_custody

    def _no_clear(conversation_id: int) -> None:
        return None

    monkeypatch.setattr(loop_mod, "clear_handoff_custody", _no_clear)
    # The run body must finish BEFORE the client-side assertions: the
    # turn POST returns at admission, and the driver (the run body's
    # consumer) races the recovery poll below.
    run_done = asyncio.Event()

    async def _inner_body_held_gated(conversation_id, user_text, workspace="", **kwargs):
        async for line in _inner_body_held(conversation_id, user_text,
                                           workspace=workspace, **kwargs):
            yield line
        run_done.set()

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _inner_body_held_gated)
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 200, res.text

        # The run body's recovery read ran to completion before the
        # assertions (the driver consumes the body; the POST returns
        # at admission, not at run end).
        for _ in range(400):
            if run_done.is_set():
                break
            await asyncio.sleep(0.01)
        assert run_done.is_set(), "the run body must complete"

        assert recovery_seen, \
            "the tape snapshot must carry the drained prompts in the drop window"
        snap = recovery_seen[0]
        assert snap["handoff_items"][0]["text"] == "recovered follow up", snap

        # The accept roundtrip on the REAL route: the client accepts
        # what it recovered and the record clears (no re-fire on the
        # next catch-up read). The stub comes off first: this POST
        # must exercise the real route -> real clear.
        monkeypatch.setattr(loop_mod, "clear_handoff_custody", real_clear)
        acc = await c.post(f"/api/agent/{cid}/handoff-accept")
        assert acc.status_code == 200, \
            f"the accept route must exist at /api/agent/{{id}}/handoff-accept: {acc.status_code}"
        assert acc.json() == {"ok": True}
        for _ in range(200):
            if not loop_mod.handoff_custody_snapshot(cid):
                break
            await asyncio.sleep(0.01)
        assert not loop_mod.handoff_custody_snapshot(cid), \
            "accepting the handoff must clear the custody record"


@pytest.mark.asyncio
async def test_custody_record_survives_the_run_until_a_client_accepts(
        _clean_hub, _clean_runs, monkeypatch):
    """#1229 review round 16 (CodeRabbit, 4966932744): the custody
    record's clear used to fire at the handoff frame's publication -
    before the client's async accept POST landed and before a concurrent
    snapshot read could see it. The record now survives the run's own
    retirement and clears on the client's accept (or a new claim's
    supersession, pinned by the test above). The ws-only-drop shape:
    NO hub subscriber - the only delivery path is the snapshot."""
    import backend.main as mainmod

    cid = await create_conversation("1229-handoff-survives-run")

    async def _inner_body(conversation_id, user_text, workspace="", **kwargs):
        loop_mod._running_convs.add(conversation_id)
        try:
            loop_mod._message_queues[conversation_id] = [
                {"id": 11, "text": "survivor follow up"},
            ]
            remaining = loop_mod._handoff_end_items(
                conversation_id, workspace="", fire_after_release=True)
            if remaining:
                yield loop_mod._ndjson({"type": "queued_autosend",
                                        "items": remaining})
            yield loop_mod._ndjson({"type": "done"})
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _inner_body)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 200, res.text
        # The run fully retires (the driver's task is done): the OLD
        # shape's clear fired here and the record was gone before any
        # client could read it.
        for _ in range(400):
            entry = loop_mod._server_runs.get(cid)
            if entry is None or entry.get("task") is None or entry["task"].done():
                break
            await asyncio.sleep(0.01)
        # The record SURVIVED the retirement.
        held = loop_mod.handoff_custody_snapshot(cid)
        assert held and held[0]["text"] == "survivor follow up", \
            f"the custody record must outlive the run until an accept: {held}"
        # The accept clears it (the real route).
        acc = await c.post(f"/api/agent/{cid}/handoff-accept")
        assert acc.status_code == 200, acc.text
        for _ in range(200):
            if not loop_mod.handoff_custody_snapshot(cid):
                break
            await asyncio.sleep(0.01)
        assert not loop_mod.handoff_custody_snapshot(cid), \
            "accepting the handoff must clear the custody record"


@pytest.mark.asyncio
async def test_claim_failure_reaches_the_posting_client(
        _clean_hub, _clean_runs, monkeypatch):
    """#1229 review round 16 (CodeRabbit, main.py:1856): an UNEXPECTED
    claim failure (the claim transaction raising) must reach the POST
    as a 500 - the old shape never signalled the verdict event, the
    wait timed out, and the POST answered run_started for a driver
    already dead. Pending stays distinct from failed: a wedged claim
    (timeout, no verdict at all) still answers run_started - pinned by
    test_successful_claim_still_answers_run_started's timeout twin."""
    import backend.main as mainmod

    cid = await create_conversation("1203-claim-failure-verdict")

    async def broken_claim(conversation_id):
        raise RuntimeError("sqlite exploded mid-claim")

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        broken_claim)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 500, res.text
        assert "sqlite exploded mid-claim" in res.json()["detail"], res.text

    # The failed-admission cleanup left no residue for the next turn.
    assert cid not in loop_mod._server_runs
    assert not loop_mod.agent_is_running(cid)
    assert cid not in loop_mod._reserved_cancel_events


@pytest.mark.asyncio
async def test_batch_matched_accept_spares_a_foreign_record(_clean_hub, _clean_runs):
    """#1229 review round 16 (CodeRabbit, main.py:2078 arch context): the
    accept must not let a client that received ONE handoff erase a
    DIFFERENT (successor run's) custody record. The batch-matched route
    clears only the exact batch the client received; the blanket route
    stays for the live-frame path."""
    from backend.agent.loop import retain_handoff_items, handoff_custody_snapshot

    cid = await create_conversation("1229-batch-accept")
    held = [{"id": 11, "text": "survivor follow up"}]
    retain_handoff_items(cid, held)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        # A STALE accept (a different batch) must NOT clear the record.
        res = await c.post(f"/api/agent/{cid}/handoff-accept-batch",
                           json={"items": [{"id": 99, "text": "another run's batch"}]})
        assert res.status_code == 200, res.text
        assert handoff_custody_snapshot(cid) == held,             "a mismatched batch must not erase the held record"

        # The EXACT batch clears it.
        res = await c.post(f"/api/agent/{cid}/handoff-accept-batch",
                           json={"items": held})
        assert res.status_code == 200, res.text
        assert handoff_custody_snapshot(cid) == [],             "the matching accept must clear the record"

        # The blanket route still clears whatever is held (live-frame path).
        retain_handoff_items(cid, held)
        res = await c.post(f"/api/agent/{cid}/handoff-accept")
        assert res.status_code == 200, res.text
        assert handoff_custody_snapshot(cid) == []

    # #1229 review round 17 (CodeRabbit, main.py:2235): the compare and
    # the clear are atomic (one lock in loop.clear_handoff_custody_if_
    # matches), so a successor replacement racing the accept can no
    # longer be erased. A stale accept of batch A against a held batch
    # B is a no-op; the matching accept clears.
    from backend.agent.loop import clear_handoff_custody_if_matches

    batch_a = [{"id": 1, "text": "old handoff"}]
    batch_b = [{"id": 2, "text": "successor handoff"}]
    retain_handoff_items(cid, batch_a)
    # Simulate the successor's replacement landing AFTER this client's
    # snapshot: the accept's compare now sees B, not the A it captured.
    retain_handoff_items(cid, batch_b)
    assert clear_handoff_custody_if_matches(cid, batch_a) is False
    assert handoff_custody_snapshot(cid) == batch_b,             "a stale accept must not erase a successor's record"
    # The matching batch clears under the same lock.
    assert clear_handoff_custody_if_matches(cid, batch_b) is True
    assert handoff_custody_snapshot(cid) == []
