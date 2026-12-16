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
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    yield
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()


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
    
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        # The POST must return immediately (before the run finishes).
        res = await c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""})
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
    
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(PATH, json={"message": "hi", "workspace": WS})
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

    async def fake_claimed(*args, **kwargs):
        yield loop_mod._ndjson({"type": "text", "text": "hello"})
        yield loop_mod._ndjson({"type": "done"})

    async def fake_claim(cid_):
        return True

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
    
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        await c.post(PATH, json={"message": "hi", "workspace": WS})
        await asyncio.sleep(0.1)
    
    assert len(frames) >= 2, "the hub must receive the events"
    # The frame's conversation_id echoes the qualified key.
    assert frames[0]["conversation_id"] == hub_key
    assert frames[0]["event"]["type"] == "text"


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

    async def _exploding_run(conversation_id, user_text, workspace="", **kwargs):
        """A run generator that raises mid-iteration - the driver-level
        failure shape the run's own error path never delivers."""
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
