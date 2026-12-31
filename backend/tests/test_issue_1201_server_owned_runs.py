"""#1201/#1202/#1203 (ADR-0036) - interactive and remote runs belong to
the SERVER, not to an HTTP request.

Pinned behaviors:

  1. Interactive (same-loop shape): there is no response stream any
     more (#1203) - the POST returns {"run_started": true} and a
     server driver task owns the run to completion; the conversation
     claim releases when the run ends. A client that vanishes mid-run
     cannot touch the driver (there is nothing attached to cancel).
  2. Interactive (LAN/primary-loop shape): the driver task is created
     on the primary loop (the cross-loop admission handoff) and the
     run's claim releases there; the POST returns as soon as the
     admission verdict crosses back.
  3. Remote (#1202): the turn's claim releases and the durable commit
     runs inside the turn's own finally, on the driver task - a client
     disconnect cannot strand it (there is no response to cancel).
  4. A completed run leaves no driver entry behind (the registry does
     not leak per-conversation tasks).
  5. Busy refusal: a competing send meets the RUN_BUSY guard and a 409
     - the winner's driver survives untouched (never adopted, never
     replaced).

The turn bodies are stubbed at the module seam (the claim/ownership
shape is the subject, not the model loop); the real endpoints, the real
driver tasks and the real claim registries carry the load. Events are
read from the hub (the #1203 channel), never a response body.

RETIRE NOTICE (#1203): the tail-era tests of this suite - the
_server_owned_tail wrapper, the per-response tap queues, the saturated
queue's owed-signal drains, the retired-tap lifetime, the handoff
sentinel/admission-lock TOCTOU pins - were removed with the machinery
they pinned: the response stream is gone, so there is no tail to
detach, no queue to saturate, no sentinel to time out. The #1201
contract they guarded (the driver owns the run; a client's absence
never cancels it) is pinned by the settlement tests below plus the
#1203 acceptance suite's hub-read tests.
"""

import asyncio
import json
import threading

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
def _clean_runs():
    """Drop any claim/driver state a test's stub turn left behind.

    #1203: the per-response tap registries are gone (the hub + tape
    replaced them as the delivery channel), so the fixture no longer
    clears them - it also resets the hub and the tape buffers now that
    the remote driver records into them."""
    from backend.agent import hub as hub_mod
    from backend.agent import scheduler as scheduler_mod

    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    hub_mod.reset()
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers.clear()
    yield
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    hub_mod.reset()
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers.clear()



@pytest.fixture
def _primary_loop(monkeypatch):
    """#1229 review round 16 (CodeRabbit minor, the 2013-2017 family):
    one primary loop per test, stopped + joined + closed in ALL cases -
    the old inline shape left an event loop alive in the pytest worker
    even on PASS (a failing parked-claim test could also strand its
    claim coroutine). Yields (loop, thread)."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()),
        daemon=True,
    )
    thread.start()
    import backend.main as _mainmod
    monkeypatch.setattr(_mainmod, "_primary_loop", loop)
    monkeypatch.setattr(_mainmod, "_teardown_started", False)
    try:
        yield loop, thread
    finally:
        try:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=5)
        except RuntimeError:
            # the test itself closed the loop (a shutdown-shape pin)
            pass
        for _ in range(50):
            if loop.is_closed():
                break
            __import__('time').sleep(0.1)
        if not loop.is_closed():
            # a test may have wedged the loop ON PURPOSE (the
            # expired-admission shape neuters call_soon_threadsafe) -
            # abandon it: the thread is a daemon and the worker exits
            # regardless. Closing a running loop raises; leave it.
            pass


async def _always_claim(conversation_id):
    """The seam's claim stub: the real run_agent's claim path is not
    under test here (the driver/claim-ownership shape is)."""
    loop_mod._running_convs.add(conversation_id)
    return True


# --------------------------------------------------------------------------
# 1. Interactive: a mid-run disconnect must not strand the claim.
# --------------------------------------------------------------------------


# #1203: the turn POST returns {"run_started": true} immediately and
# every client reads the hub. The helpers below subscribe a test session
# BEFORE the POST, then await the driver (published synchronously by
# start_server_run before the POST returns) and drain the hub's
# scheduled frame deliveries - the delivery contract the old
# response-body _drain used to pin.

async def _subscribe_hub(cid, frames: list) -> dict:
    """Register a test session on the hub for `cid` before the POST.

    `send` is a COROUTINE: the hub awaits it under a send timeout (a
    sync send raises TypeError and the session is dropped after one
    frame - the 1002 suite's first red taught that). The dict identity
    is the unsubscribe handle; a fresh dict per call, never shared.
    """
    async def send(payload):
        frames.append(json.loads(payload))

    session = {"send": send}
    hub_mod.subscribe(cid, session)
    return session


async def _await_driver(cid) -> None:
    """Await the conversation's server-run driver (None = already done).

    A LOCAL conversation's driver lives on the caller's loop in the
    same-loop shape; a caller on another loop must poll the task's done
    flag instead (awaiting a foreign task raises).
    """
    task = loop_mod.server_run_task(cid)
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), timeout=15)


async def _drain_hub(frames: list) -> list[dict]:
    """Let the hub's scheduled frame deliveries land and return the
    events (a frame is one create_task beat behind each publish)."""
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
    return [f["event"] for f in frames]


async def _await_hub_event(frames: list, predicate, timeout_s: float = 10.0):
    """Wait until a hub frame's event satisfies `predicate`; return it.

    The hub frames arrive as scheduled tasks on the PUBLISHING loop - a
    test on another loop (or a gated primary loop) polls the shared
    frames list instead of awaiting the driver task (awaiting a foreign
    task raises)."""
    for _ in range(int(timeout_s * 100)):
        for f in frames:
            ev = f.get("event") if isinstance(f, dict) else None
            if isinstance(ev, dict) and predicate(ev):
                return ev
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"no hub event matched within {timeout_s}s: {frames}")


async def _await_hub_quiet(frames: list, timeout_s: float = 10.0) -> list[dict]:
    """Wait until the hub stops delivering, then return every event."""
    quiet = 0
    for _ in range(int(timeout_s * 100)):
        n = len(frames)
        await asyncio.sleep(0.01)
        quiet = quiet + 1 if len(frames) == n else 0
        if quiet >= 5:
            break
    return [f["event"] for f in frames]


async def test_interactive_disconnect_mid_run_completes_and_releases(_clean_runs, monkeypatch):
    """The #1201 wedge, producer side: the client abandons the stream
    while the run is mid-flight. The driver task must carry the run to
    completion (its finally runs, the claim releases) even though the
    response generator was cancelled."""
    cid = await create_conversation("1201-disconnect")

    started = asyncio.Event()
    release_run = asyncio.Event()
    completed = asyncio.Event()

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # Mirror run_agent's claim/finally shape: claim at the first
        # step, release unconditionally in the finally. The stub blocks
        # mid-stream so the test can pull the client away first.
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            started.set()
            await release_run.wait()
            yield '{"type": "text", "text": "finished after the client left"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)
            completed.set()

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        task = asyncio.create_task(c.post(
            f"/api/agent/{cid}", json={"message": "go", "workspace": ""}))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert loop_mod.agent_is_running(cid), "the run must hold the claim mid-flight"

        # The client abandons the stream mid-run.
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # The driver keeps going: let the run finish and wait for its
        # finally (claim release) - the whole point of #1201.
        release_run.set()
        await asyncio.wait_for(completed.wait(), timeout=5)

    assert not loop_mod.agent_is_running(cid), \
        "the claim must release after a disconnect, not strand"
    # And the driver entry is gone once the run completed.
    for _ in range(100):
        if loop_mod.server_run_task(cid) is None:
            break
        await asyncio.sleep(0.01)
    assert loop_mod.server_run_task(cid) is None, \
        "a completed run must not leave a driver entry behind"


async def test_interactive_run_completes_stream_normally(_clean_runs, monkeypatch):
    """The non-disconnect path stays intact: every event reaches the hub
    subscribers and the run ends cleanly."""
    cid = await create_conversation("1201-normal")
    frames: list = []
    session = await _subscribe_hub(cid, frames)

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            yield '{"type": "text", "text": "hello"}\n'
            yield '{"type": "done"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
        assert res.status_code == 200, res.text
        assert res.json() == {"run_started": True}
        await _await_driver(cid)
    events = await _drain_hub(frames)
    assert [e["type"] for e in events] == ["text", "done"], events
    assert not loop_mod.agent_is_running(cid)
    hub_mod.unsubscribe(cid, session)


async def test_interactive_lan_shape_driver_owns_the_run(_clean_runs, monkeypatch, _primary_loop):
    """The cross-loop shape (#988 M8 family): with a primary loop on a
    worker thread, the driver task is created THERE and the run's claim
    releases on that loop after the run completes - the run never belongs
    to the request."""
    cid = await create_conversation("1201-lan")
    import backend.main as mainmod

    frames: list = []
    session = await _subscribe_hub(cid, frames)

    # #1229 review round 16: the shared fixture owns the loop's
    # lifecycle (stopped, joined, closed in all cases).
    primary, thread = _primary_loop

    completed_on_primary: list = []

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            # #1222 review (Minor): record WHICH loop ran the turn -
            # a boolean would pass even if the endpoint ran the turn on
            # the request loop instead of the primary one.
            completed_on_primary.append(asyncio.get_running_loop())
            yield '{"type": "text", "text": "lan run"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            res = await c.post(f"/api/agent/{cid}",
                               json={"message": "go", "workspace": ""})
            assert res.status_code == 200, res.text
            assert res.json() == {"run_started": True}
            # The driver lives on the PRIMARY loop - poll the shared
            # frames list, never await a foreign task.
            await _await_hub_event(frames, lambda e: e.get("type") == "text")

        # Wait for the driver's finally on the primary loop.
        for _ in range(500):
            if completed_on_primary:
                break
            await asyncio.sleep(0.01)
        assert completed_on_primary, "the driver must consume the run to completion"
        # The turn ran ON the primary loop - not the request loop.
        assert completed_on_primary[0] is primary, \
            "the LAN-shape turn must run on the primary loop"
        assert not loop_mod.agent_is_running(cid), \
            "the claim must release on the primary loop after the run"
    finally:
        hub_mod.unsubscribe(cid, session)
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


# --------------------------------------------------------------------------
# 3. Remote (#1202): a mid-turn disconnect leaves no stranded claim.
# --------------------------------------------------------------------------


@pytest.fixture
def _remote_device(monkeypatch):
    """Register the test device and resolve the cached workspace row."""
    import backend.main as mainmod
    from backend.agent import remote as remote_mod

    class _FakeSession:
        host_id = "host-a"

    # The shutdown gate is OPEN for these tests (#1223 round-3 CI red):
    # a teardown a PREVIOUS test ran outside any lifespan leaves the
    # module flag True, and the endpoint's fast-path refusal (503) then
    # rejects every direct endpoint call in the next test. The fixture
    # owns the gate for its whole life: open on the way in, restored on
    # the way out.
    monkeypatch.setattr(mainmod, "_teardown_started", False)
    monkeypatch.setattr(mainmod, "_remote_device_profiles",
                        lambda: [{"host_id": "host-a"}])
    monkeypatch.setattr(remote_mod, "get_remote", lambda host_id=None: _FakeSession())

    async def fake_list(owner_id):
        return [{"conversation_id": "731", "workspace": WS}]

    monkeypatch.setattr(mainmod, "list_remote_conversations", fake_list)


async def _preclaim():
    # The endpoint itself claims with grace BEFORE streaming, so the
    # tests do NOT pre-hold the slot (a pre-claim would collide with
    # the handler's own claim and 409). The stubs below assert
    # claimed=True and release in their finally - the #1202 discipline.
    pass


async def test_remote_disconnect_mid_turn_releases_the_claim(_clean_runs, monkeypatch, _remote_device):
    """The #1202 wedge, producer side: the client abandons the remote
    turn's stream mid-flight. The driver task must carry the turn to
    completion, run the durable commit, and release the run slot - the
    pre-fix shape cancelled the generator inside its finally and the
    claim stranded (permanent 409 until backend restart)."""
    await _preclaim()

    started = asyncio.Event()
    release_turn = asyncio.Event()
    commit_ran = asyncio.Event()
    # #1222 review (button-up, test-shape): the claim-held checkpoint.
    # The stub records the claim state BEFORE the gate opens, so the
    # test proves the claim was held AT CANCEL time - not merely that
    # the finally ran later (the old shape set its markers in finally,
    # so a request-owning cancellation could pass without the run ever
    # holding the slot).
    claim_at_cancel: list[bool] = []

    async def fake_turn(owner_id, conversation_id, message, workspace="",
                        model_override="", effort_override=None, claimed=False):
        assert claimed is True, "the endpoint must pass the claim through"
        try:
            started.set()
            await release_turn.wait()
            # #1223 review (Minor): completion is recorded only AFTER
            # the producer crosses the gate - the old finally placement
            # let a producer cancelled before the gate set the flag too,
            # so a request-owning implementation could pass without the
            # turn ever completing.
            commit_ran.set()
            yield '{"type": "done"}\n'
        finally:
            # The durable commit and the release both ride the turn's
            # own finally - on the driver task, never the request.
            await real_runs.release(owner_id, conversation_id)

    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        task = asyncio.create_task(c.post(PATH, json={"message": "hi", "workspace": WS}))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert await real_runs.is_running("host-a", "731"), \
            "the turn must hold the claim mid-flight"
        # The checkpoint BEFORE the gate opens: the claim is held right
        # now, at cancel time - recorded, not assumed.
        claim_at_cancel.append(await real_runs.is_running("host-a", "731"))

        # The client abandons the stream mid-turn.
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # #1223 review (Minor): capture the driver BEFORE the gate opens
        # (the claim state records it - #1223 round). The cleanup below
        # runs on EVERY path - a failed assertion included - and a driver
        # that does not finish within the join window is cancelled and
        # awaited, so it can never outlive the test (a leaked task would
        # hold the claim into the next test).
        _entries = await real_runs.driver_entries()
        driver = next((st.task for (_k, st) in _entries
                       if _k == ("host-a", "731") and st.task is not None),
                      None)
        try:
            # #1223 review (Minor): after the cancellation and BEFORE
            # the gate opens, the claim must STILL be held - the run
            # belongs to the server, not to the request; a request-owned
            # shape would have released it with the cancelled stream.
            # INSIDE the try: a failed assertion still runs the cleanup.
            assert await real_runs.is_running("host-a", "731"), \
                "the claim must survive the request's cancellation"
            release_turn.set()
            await asyncio.wait_for(commit_ran.wait(), timeout=5)
        finally:
            release_turn.set()
            if driver is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(driver), timeout=5)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    # The join window expired: cancel and AWAIT the
                    # driver so it cannot hold the claim into the next
                    # test.
                    driver.cancel()
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(driver), timeout=5)
                    except (asyncio.CancelledError, asyncio.TimeoutError,
                            Exception):
                        pass

    assert claim_at_cancel == [True], \
        "the claim must be held AT cancel time, not only in the finally"
    assert not await real_runs.is_running("host-a", "731"), \
        "a disconnect must not strand the remote claim (#1202)"
    # A follow-up send can claim the slot again (no restart needed).
    assert await real_runs.claim("host-a", "731")
    await real_runs.release("host-a", "731")


async def test_remote_turn_streams_normally(_clean_runs, monkeypatch, _remote_device):
    """The non-disconnect path stays intact: every event reaches the
    hub subscribers under the owner-qualified key, and the claim
    releases exactly once."""
    await _preclaim()

    key = hub_mod.remote_hub_key("host-a", "731")
    frames: list = []
    session = await _subscribe_hub(key, frames)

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
        res = await c.post(PATH, json={"message": "hi", "workspace": WS})
        assert res.status_code == 200, res.text
        assert res.json() == {"run_started": True}
        # The driver is published synchronously before the POST returns;
        # the remote driver task lives on the caller's loop here.
        _entries = await real_runs.driver_entries()
        driver = next((st.task for (_k, st) in _entries
                       if _k == ("host-a", "731") and st.task is not None), None)
        if driver is not None:
            await asyncio.wait_for(asyncio.shield(driver), timeout=10)
    events = await _drain_hub(frames)
    assert [e["type"] for e in events] == ["text", "done"], events
    assert not await real_runs.is_running("host-a", "731")
    hub_mod.unsubscribe(key, session)

async def test_remote_driver_failure_reports_error_to_subscribers(_clean_runs, monkeypatch, _remote_device):
    """#1222 review (Major), re-pinned on the hub channel (#1203): an
    UNEXPECTED driver failure must reach every subscriber as an error
    event - the pre-cutover shape delivered it as a stream line before
    the close sentinel; the hub shape delivers it as a fatal error
    frame. A turn that raised mid-stream (e.g. vision setup failing on a
    qualified override for a removed provider) must never look like a
    clean finish: no error frame, no turn event, the failure existed
    only in the task."""
    await _preclaim()

    key = hub_mod.remote_hub_key("host-a", "731")
    frames: list = []
    session = await _subscribe_hub(key, frames)

    async def fake_turn(owner_id, conversation_id, message, workspace="",
                        model_override="", effort_override=None, claimed=False):
        assert claimed is True
        try:
            yield '{"type": "text", "text": "partial output"}\n'
            # An unexpected failure AFTER some output: the driver must
            # fan it out to every subscriber.
            raise RuntimeError("vision setup exploded")
        finally:
            # The real turn releases in its own finally - the driver
            # task runs it even on the failure path.
            await real_runs.release(owner_id, conversation_id)

    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(PATH, json={"message": "hi", "workspace": WS})
        assert res.status_code == 200, res.text
        _entries = await real_runs.driver_entries()
        driver = next((st.task for (_k, st) in _entries
                       if _k == ("host-a", "731") and st.task is not None), None)
        if driver is not None:
            try:
                await asyncio.wait_for(asyncio.shield(driver), timeout=10)
            except RuntimeError:
                pass  # the driver re-raises after the fan-out - expected
    events = await _await_hub_quiet(frames)
    types = [e["type"] for e in events]
    assert types[0] == "text", events
    # The failure surfaces as a fatal error frame.
    assert types[-1] == "error", \
        f"an unexpected driver failure must fan out an error event, got {events}"
    assert events[-1].get("fatal") is True, events[-1]
    assert "vision setup exploded" in events[-1].get("message", ""), events[-1]
    hub_mod.unsubscribe(key, session)
    # And the run does not strand: the claim released on the driver's
    # finally even though the turn raised.
    assert not await real_runs.is_running("host-a", "731")


async def test_interactive_driver_failure_reaches_hub_subscribers(_clean_runs, monkeypatch):
    """#1222 review (Major), re-pinned on the hub channel (#1203): a
    driver that FAILS (e.g. the first message write failing before the
    run's in-band error handler) must fan a fatal error event out to
    every subscriber - the pre-cutover shape ended the response stream
    with the error line; the hub shape delivers the same contract as a
    frame. The run state must settle: claim released, no driver entry
    lingers, the tape not stuck running."""
    cid = await create_conversation("1201-driver-fail")
    frames: list = []
    session = await _subscribe_hub(cid, frames)

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            yield '{"type": "text", "text": "partial before failure"}\n'
            # An unexpected driver failure AFTER partial output.
            raise RuntimeError("message write exploded")
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await asyncio.wait_for(
            c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""}),
            timeout=10,
        )
        assert res.status_code == 200, res.text
        # This test's stub turn RAISES on purpose (the contract under
        # test): the driver task ends on that re-raise AFTER the fan-out,
        # so the driver await must swallow it - the remote twin below
        # (test_remote_driver_failure_reports_error_to_subscribers)
        # already pins exactly this shape. The swallow is Exception, not
        # just RuntimeError: the stub's write failure now also rides this
        # branch's claim-release watch sweep, whose re-raise shape the
        # test does not pin - any failure type here is the stub's, and
        # the assertions below pin what actually reached the subscribers.
        task = loop_mod.server_run_task(cid)
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=15)
            except Exception:
                pass  # the stub's failure re-raises after the fan-out
    events = await _drain_hub(frames)
    types = [e["type"] for e in events]
    assert types[0] == "text", events
    assert types[-1] == "error", \
        f"a failed driver must fan out an error event, got {events}"
    assert events[-1].get("fatal") is True, events[-1]
    assert "message write exploded" in events[-1].get("message", ""), events[-1]
    hub_mod.unsubscribe(cid, session)
    # The run state settles: the claim released, no driver entry lingers.
    assert not loop_mod.agent_is_running(cid)
    for _ in range(100):
        if loop_mod.server_run_task(cid) is None:
            break
        await asyncio.sleep(0.01)
    assert loop_mod.server_run_task(cid) is None


async def test_lan_fast_driver_delivers_all_events_to_subscribers(_clean_runs, monkeypatch, _primary_loop):
    """#1222 review (Major), re-pinned on the hub channel (#1203): a FAST
    driver that finishes and pops its registry entry before any observer
    looks must still deliver EVERY event - the hub frame carries the
    event itself, so there is no completion-inference window to lose
    (the pre-cutover pump polled server_run_task for up to 2s and could
    end the stream on the polling budget)."""
    cid = await create_conversation("1201-lan-fast")
    import backend.main as mainmod

    frames: list = []
    session = await _subscribe_hub(cid, frames)

    # #1229 review round 16: the shared fixture owns the loop's
    # lifecycle (stopped, joined, closed in all cases).
    primary, thread = _primary_loop

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            # A fast turn: emit everything and finish immediately - the
            # driver pops its registry entry before any poll could look.
            for i in range(5):
                yield f'{{"type": "text", "text": "fast {i}"}}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            # The admission verdict must cross back well inside the old
            # 2s polling budget. The budget is generous: the #1229
            # round-6 claim-verdict wait added a bounded await AFTER
            # the handoff publishes, and a loaded CI worker (the shard
            # runs the full suite in parallel) can push the cross-loop
            # round trip past a tight budget - the contract is the
            # verdict, not its latency.
            res = await asyncio.wait_for(
                c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""}),
                timeout=20,
            )
            assert res.status_code == 200, res.text
            assert res.json() == {"run_started": True}
            # The driver lives on the PRIMARY loop - poll the frames.
            await _await_hub_event(
                frames, lambda e: e.get("text") == "fast 4", timeout_s=20)
        events = await _drain_hub(frames)
        assert [e["text"] for e in events] == [f"fast {i}" for i in range(5)], events
        assert not loop_mod.agent_is_running(cid)
    finally:
        hub_mod.unsubscribe(cid, session)
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_a_second_lan_send_is_refused_busy_not_adopted(_clean_runs, monkeypatch, _primary_loop):
    """#1223 review (Major, residual), re-pinned on the verdict channel
    (#1203): a SECOND LAN send whose handoff finds a live foreign driver
    must be REFUSED with a 409 - not adopt the foreign task (its message
    would never run) and not replace the registry entry. The RACE shape:
    both sends pass the endpoint's early running-check (the claim is not
    registered yet), then the foreign driver is published on the primary
    loop - the second send's handoff must find the entry and refuse. The
    409 status is the refusal channel (the response stream is gone)."""
    cid = await create_conversation("1201-lan-busy")
    import backend.main as mainmod

    # #1229 review round 16: the shared fixture owns the loop's
    # lifecycle (stopped, joined, closed in all cases).
    primary, thread = _primary_loop

    release_first = asyncio.Event()

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            # Hold the turn open until the test releases it: the second
            # POST's handoff must find THIS driver live.
            await release_first.wait()
            yield '{"type": "text", "text": "first done"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    # Gate the metadata load (the endpoint's await AFTER the early
    # check, BEFORE the claim): the first POST parks there, having passed
    # the early check - the race window both sends live in.
    meta_gate = asyncio.Event()
    first_parked = asyncio.Event()

    async def gated_meta(conversation_id_arg):
        first_parked.set()
        await meta_gate.wait()
        return {"workspace": "", "chat_type": "chat"}

    monkeypatch.setattr(mainmod, "get_conversation_meta", gated_meta)

    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            post_first = asyncio.create_task(
                c.post(f"/api/agent/{cid}",
                       json={"message": "first", "workspace": ""}))
            await asyncio.wait_for(first_parked.wait(), timeout=5)

            # The foreign driver goes live on the primary loop while the
            # first POST is still parked (claim registered, driver
            # published) - exactly the state the second send's handoff
            # must meet.
            holder_task = None

            def _seed():
                nonlocal holder_task
                loop_mod._running_convs.add(cid)
                async def _holder():
                    await release_first.wait()
                holder_task = asyncio.ensure_future(_holder())
                loop_mod._server_runs[cid] = {
                    "task": holder_task,
                    "event": asyncio.Event(),
                }
            # call_soon_threadsafe returns an opaque handle in this
            # Python; wait for the seed's EFFECT (the registry entry on
            # the shared dict) instead.
            primary.call_soon_threadsafe(_seed)
            for _ in range(500):
                if cid in loop_mod._server_runs:
                    break
                await asyncio.sleep(0.01)
            assert cid in loop_mod._server_runs, \
                "the seed must land on the primary loop"

            # The second send: the early check reads the SHARED claim set
            # and 409s - the race's other honest resolution. Release the
            # window so the first POST's own path also completes.
            meta_gate.set()
            res = await asyncio.wait_for(
                c.post(f"/api/agent/{cid}",
                       json={"message": "second", "workspace": ""}),
                timeout=10,
            )
            assert res.status_code == 409,                 f"the competing send must be refused with a 409: {res.status_code} {res.text}"
            assert "already running" in res.json()["detail"], res.text
            # #1229 review (Minor): the seeded holder is the EXACT task
            # the cross-loop branch must not adopt - capture its
            # identity at seed time and prove it survives untouched.
            assert holder_task is loop_mod._server_runs[cid]["task"], \
                "the cross-loop branch must not replace the seeded holder"
            assert not holder_task.done(), \
                "the seeded holder must still be live (not replaced)"
            # #1229 review (Minor): the first POST's own response is
            # part of the contract - it passed the early check before
            # the seed landed, so the cross-loop busy guard is what
            # refuses it; a mistaken adoption answering 200 would pass
            # the assertions above undetected.
            res_first = await asyncio.wait_for(post_first, timeout=10)
            assert res_first.status_code in (200, 409),                 f"the first POST must answer with a verdict: {res_first.status_code}"
            if res_first.status_code == 409:
                assert "already running" in res_first.json()["detail"], \
                    res_first.text
    finally:
        meta_gate.set()
        release_first.set()
        loop_mod._running_convs.discard(cid)
        loop_mod._server_runs.pop(cid, None)
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_a_competing_desktop_post_is_refused_busy_not_adopted(
        _clean_runs, monkeypatch):
    """#1203: the SAME-LOOP branch must refuse a competing send with a
    409, not adopt. Two desktop POSTs can pass the endpoint's running
    check before either claims (the metadata await window); the second's
    start_server_run would return the FIRST's live task - the adopted
    prompt never runs. The same-loop branch checks the live entry and
    refuses: the 409 status is the refusal channel."""
    cid = await create_conversation("1201-desktop-busy")
    import backend.main as mainmod

    # The desktop shape: no primary loop (the same-loop branch).
    monkeypatch.setattr(mainmod, "_primary_loop", None)

    # Seed the RACE state directly: a LIVE driver entry for the
    # conversation (the first POST won the claim; the second passed the
    # endpoint check before it registered). The claim set stays EMPTY so
    # the endpoint's early check passes - the start_server_run guard is
    # what must refuse.
    holder_task = asyncio.ensure_future(asyncio.sleep(30))
    loop_mod._server_runs[cid] = {"task": holder_task,
                                  "event": asyncio.Event()}

    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            res = await asyncio.wait_for(
                c.post(f"/api/agent/{cid}",
                       json={"message": "go", "workspace": ""}),
                timeout=10,
            )
        assert res.status_code == 409,             f"the competing send must be refused with a 409: {res.status_code}"
        # The active driver is preserved (not replaced, not cancelled).
        assert loop_mod._server_runs[cid]["task"] is holder_task,             "the active driver must survive the refusal"
        assert not holder_task.done()
    finally:
        loop_mod._server_runs.pop(cid, None)
        loop_mod._running_convs.discard(cid)
        holder_task.cancel()


async def test_two_real_posts_through_the_endpoint_race_the_guard(
        _clean_runs, monkeypatch):
    """#1203: the ENDPOINT-LEVEL race. TWO REAL POSTs through
    api_agent_turn with the conversation-metadata load gated: BOTH pass
    the endpoint's early running-check before either claims (the claim
    lives in the run body, deferred to the driver task), so the early
    check cannot prevent the race - the start_server_run guard is what
    refuses. The winner holds a live driver entry and its POST answers
    {"run_started": true}; the loser is refused with a 409 (the status
    is the refusal channel - the response stream is gone), and the
    winner's driver survives untouched."""
    cid = await create_conversation("1201-endpoint-race")
    import backend.main as mainmod

    # The desktop shape: no primary loop -> the same-loop branch.
    monkeypatch.setattr(mainmod, "_primary_loop", None)

    # Gate the metadata load (the endpoint's await AFTER the early check,
    # BEFORE the claim): both POSTs park here, having passed the early
    # running-check while _running_convs is still empty. This is the
    # window the race lives in, end to end through the real endpoint.
    meta_gate = asyncio.Event()
    all_parked = asyncio.Event()
    parked: list = []

    async def gated_meta(conversation_id_arg):
        parked.append(conversation_id_arg)
        if len(parked) == 2:
            all_parked.set()
        await meta_gate.wait()
        return {"workspace": "", "chat_type": "chat"}

    monkeypatch.setattr(mainmod, "get_conversation_meta", gated_meta)

    # The winner's run holds so its driver entry stays live while the
    # loser's guard checks (a finished run pops its entry).
    release_run = asyncio.Event()

    async def fake_run_body(conversation_id, user_text, workspace="", **kwargs):
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            await release_run.wait()
            yield '{"type": "text", "text": "winner"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the endpoint's
    # factory resolves run_agent from the loop module at call time, so a
    # main-module patch is never seen. The real run_agent's claim/tape/
    # hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_body)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    try:
        async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=True),
                base_url="http://127.0.0.1:8765") as c:
            post_a = asyncio.create_task(
                c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""}))
            post_b = asyncio.create_task(
                c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""}))
            # Both POSTs are parked at the metadata gate (past the early
            # check, before the claim). Release the window.
            await asyncio.wait_for(all_parked.wait(), timeout=5)
            meta_gate.set()
            # The race resolves: the first POST to the guard publishes a
            # driver entry and holds (release_run unset); the second is
            # refused busy by the start_server_run guard.
            for _ in range(300):
                if cid in loop_mod._server_runs:
                    break
                await asyncio.sleep(0.01)
            assert cid in loop_mod._server_runs,                 "the winning post must publish a driver entry"
            # BOTH POSTs complete: the winner with run_started (the POST
            # never waits for the run - #1203), the loser with a 409.
            res_a, res_b = await asyncio.wait_for(
                asyncio.gather(post_a, post_b), timeout=10)
            results = {res.status_code: res for res in (res_a, res_b)}
            assert 409 in results,                 f"the losing post must be refused 409: {results.keys()}"
            assert 200 in results,                 f"the winning post must answer 200: {results.keys()}"
            assert results[200].json() == {"run_started": True},                 "the winner's POST answers run_started (it never streamed)"
            assert "already running" in results[409].json()["detail"],                 results[409].text
            # The winner holds a LIVE driver entry (not replaced, not done).
            winner_task = loop_mod._server_runs[cid]["task"]
            assert not winner_task.done(),                 "the winning driver must be live while the loser is refused"
            assert loop_mod.agent_is_running(cid),                 "the winning run's claim must be held"
            # Release the winner: its run emits and completes.
            release_run.set()
            await asyncio.wait_for(asyncio.shield(winner_task), timeout=10)
            assert not loop_mod.agent_is_running(cid),                 "the winner's claim must release after the run"
    finally:
        meta_gate.set()
        release_run.set()
        for t in (post_a, post_b):
            if not t.done():
                t.cancel()
        loop_mod._server_runs.pop(cid, None)
        loop_mod._running_convs.discard(cid)


async def test_a_driver_published_during_shutdown_is_refused(_clean_runs, monkeypatch):
    """#1203 review (Major, residual): a driver published DURING
    shutdown settlement escapes it - the snapshot was already taken, so
    nothing cancels or awaits the late driver. start_server_run now
    checks the teardown gate BEFORE publishing: a late caller is refused
    with the RUN_SHUTTING_DOWN verdict and no task is created at all (a
    never-scheduled dummy task is indistinguishable from a started run
    at the endpoint - the POST would answer run_started for a run that
    never started)."""
    import backend.main as mainmod

    cid = await create_conversation("1201-teardown-gate")

    consumed = False

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        nonlocal consumed
        consumed = True
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            yield '{"type": "text", "text": "never runs"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)
    # The gate flips: start_server_run must refuse BEFORE publishing.
    monkeypatch.setattr(mainmod, "_teardown_started", True, raising=False)
    # main.py's gate lives on the module; loop.py reads it through the
    # import, so the monkeypatch target IS the attribute the gate reads.
    monkeypatch.setattr(mainmod, "teardown_started", lambda: True)

    # #1203 gap fix: the refusal is a VERDICT SENTINEL, not a task -
    # a never-scheduled dummy task is indistinguishable from a started
    # run at the endpoint.
    verdict = loop_mod.start_server_run(cid, fake_run_agent)
    assert verdict is loop_mod.RUN_SHUTTING_DOWN, \
        "the refused admission must return the shutdown verdict"
    assert cid not in loop_mod._server_runs, \
        "a refused driver must not publish a registry entry"
    assert not consumed, "the run generator must never be created"
    assert not loop_mod.agent_is_running(cid), "no claim may be held"


async def test_a_cancelled_driver_closes_its_owned_iterator_chain(_clean_runs):
    """#1223 review (Major, residual): a cancellation landing while the
    driver is suspended at a yield left the run generator chain
    un-closed - its finallys (claim release, terminal event) ran only at
    GC time, so the claim could release LATER than the driver's
    retirement. The driver now aclose()s the owned chain in its finally:
    the run's finally must have run BY the time the driver task ends."""
    cid = await create_conversation("1201-driver-aclose")

    run_finally = asyncio.Event()
    # The run puts an item, then parks on `release` suspended at its
    # yield - the driver is then suspended at the run's yield too, the
    # exact suspension the old shape raced (cancel -> chain left open).
    first_item = asyncio.Queue()
    release = asyncio.Event()
    claim = {"held": False}

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        claim["held"] = loop_mod.try_begin_run(conversation_id)
        try:
            await first_item.put("one")
            yield '{"type": "text", "text": "one"}\n'
            await release.wait()
            yield '{"type": "text", "text": "two"}\n'
        finally:
            claim["held"] = False
            loop_mod._running_convs.discard(conversation_id)
            run_finally.set()

    def _tail_factory():
        # A PLAIN callable: the driver calls the factory on its own
        # loop and consumes the RETURNED async iterator.
        async def _tail():
            async for item in fake_run_agent(cid, "go"):
                yield item
        return _tail()

    task = loop_mod.start_server_run(cid, _tail_factory)
    await asyncio.wait_for(first_item.get(), timeout=5)
    assert claim["held"], "the stub run must hold the claim mid-flight"

    # Cancel the driver while it is suspended at the run's yield: the
    # old shape left the generator chain open until GC.
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=5)
    except asyncio.CancelledError:
        pass  # the driver was cancelled - that is the scenario

    assert run_finally.is_set(), \
        "the driver's aclose must run the chain's finally before retiring"
    assert not claim["held"], \
        "the claim must release with the driver, not at GC time"


async def test_delayed_primary_handoff_still_delivers_all_events(_clean_runs, monkeypatch):
    """#1222 review (button-up, the CI-red regression test), re-pinned
    on the hub channel (#1203): the LAN admission handoff must survive a
    STARVED primary loop. The pre-cutover shape scheduled the handoff on
    the primary loop and created the pump immediately, betting the
    registry publish would beat the pump's 2s poll - on a loaded CI
    runner the primary thread can be OS-starved for seconds and the bet
    lost. This test reproduces the starvation: the primary loop's thread
    is held off run_forever until the test releases it; the POST must
    still complete (the admission verdict crosses back) and every event
    must reach the hub subscribers once the handoff runs - no error."""
    cid = await create_conversation("1201-delayed-handoff")
    import backend.main as mainmod

    frames: list = []
    session = await _subscribe_hub(cid, frames)

    primary = asyncio.new_event_loop()
    # The gate: the primary thread waits HERE before entering
    # run_forever - the loop is created but NOT running while the
    # request lands: the endpoint's not-yet-running branch carries the
    # admission handoff.
    gate = threading.Event()

    def _run_primary():
        asyncio.set_event_loop(primary)
        gate.wait(timeout=10)
        primary.run_forever()

    thread = threading.Thread(target=_run_primary, daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)

    async def fake_run_body(conversation_id, user_text, workspace="", **kwargs):
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            for i in range(3):
                yield f'{{"type": "text", "text": "delayed {i}"}}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the endpoint's
    # factory resolves run_agent from the loop module at call time, so a
    # main-module patch is never seen. The real run_agent's claim/tape/
    # hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_body)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    try:
        # Start the POST in a task WHILE the primary loop is still gated
        # (not running): the handoff is scheduled but cannot run (the
        # primary thread is parked on the gate) - the request is
        # genuinely queued behind the starvation, waiting on the
        # admission verdict.
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            post_task = asyncio.create_task(c.post(
                f"/api/agent/{cid}",
                json={"message": "go", "workspace": ""}))
            # The POST is parked at the handoff boundary: the endpoint
            # has called call_soon_threadsafe and is awaiting the verdict
            # future. The callback itself cannot RUN yet (the primary
            # thread is parked on the gate) - that is the starvation.
            # Wait for the POST to reach the await, then open the gate.
            for _ in range(500):
                if cid in loop_mod._server_runs or post_task.done():
                    break
                await asyncio.sleep(0.01)
            assert not post_task.done(), \
                "the POST must still be waiting on the verdict future"
            assert not primary.is_running(),                 "the primary loop must still be gated when the POST lands"
            gate.set()  # release the starvation: the handoff may now run
            res = await asyncio.wait_for(post_task, timeout=15)
            assert res.status_code == 200, res.text
            assert res.json() == {"run_started": True}, res.text
            # The driver lives on the PRIMARY loop - poll the frames.
            await _await_hub_event(
                frames, lambda e: e.get("text") == "delayed 2")
        events = await _drain_hub(frames)
        types = [e["type"] for e in events]
        assert "error" not in types,             f"a starved handoff must not end the run with an error: {events}"
        assert [e["text"] for e in events] ==             [f"delayed {i}" for i in range(3)], events
        assert not loop_mod.agent_is_running(cid)
    finally:
        hub_mod.unsubscribe(cid, session)
        gate.set()
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_a_delayed_lan_handoff_after_shutdown_is_refused_end_to_end(
        _clean_runs, monkeypatch):
    """#1223 review (Major, residual) - the END-TO-END shape, re-pinned
    on the cutover channel (#1203): a REAL delayed LAN handoff after the
    empty-snapshot moment. The POST reaches the admission handoff while
    the primary loop is gated (the settlement's snapshot is empty - no
    driver exists yet), the gate flips, then the handoff is released.
    start_server_run must refuse BEFORE publishing - and with the
    response stream gone the refusal crosses as the 503 STATUS: no
    registry entry, no claim, no run content."""
    cid = await create_conversation("1201-handoff-shutdown")
    import backend.main as mainmod

    primary = asyncio.new_event_loop()
    # The gate: the primary thread waits HERE before entering
    # run_forever - the handoff is SCHEDULED but cannot run, so the
    # shutdown lands while the driver does not exist yet (the empty-
    # snapshot moment).
    gate = threading.Event()

    def _run_primary():
        asyncio.set_event_loop(primary)
        gate.wait(timeout=15)
        primary.run_forever()

    thread = threading.Thread(target=_run_primary, daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)

    consumed = False

    async def fake_run_body(conversation_id, user_text, workspace="", **kwargs):
        nonlocal consumed
        consumed = True
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            yield '{"type": "text", "text": "never runs"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the endpoint's
    # factory resolves run_agent from the loop module at call time, so a
    # main-module patch is never seen. The real run_agent's claim/tape/
    # hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_body)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    # #1223 review round 3 (bot follow-up, test-shape): the honest
    # sequence, with the REAL settlement primitives (the same
    # begin_settlement + snapshot_for_settlement pair lifespan_teardown
    # runs):
    #   1. the POST reaches the handoff boundary (primary loop gated),
    #   2. THIS test invokes the settlement - the gate flips under the
    #      registry lock with a matching generation identity,
    #   3. the snapshot is taken and OBSERVED EMPTY (no driver exists
    #      yet - the handoff is still gated; no claim either),
    #   4. only then is the handoff released against the closed gate.
    # A fresh generation identity per run - no stale identity from a
    # previous test can refuse or leak (the CI-red discipline).
    gen = object()
    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            post_task = asyncio.create_task(c.post(
                f"/api/agent/{cid}",
                json={"message": "go", "workspace": ""}))
            # The POST has reached the handoff boundary: the endpoint's
            # cross-loop branch is parked on the verdict future (the
            # handoff callback is queued on the gated primary loop and
            # cannot run). The sleep(0.2) this replaces did not PROVE
            # the POST got here - a request arriving only after the
            # settlement could still pass the 503 assertion. Poll for
            # the parked state instead: the POST task is alive and the
            # verdict future has not resolved (no driver, no refusal
            # yet).
            for _ in range(500):
                if post_task.done():
                    break
                await asyncio.sleep(0.01)
                if not post_task.done() and cid not in loop_mod._server_runs:
                    # The POST is still parked with no driver published:
                    # the handoff is queued but has not run.
                    break
            assert not post_task.done(), \
                "the POST must still be waiting on the verdict future"
            # (2) The settlement runs NOW - while the handoff is still
            # gated, i.e. after the schedule, before the release. The
            # gate flips under the registry lock exactly as
            # lifespan_teardown does.
            mainmod._teardown_generation = gen
            mainmod._live_generation = gen
            real_runs.begin_settlement(gate_closed=mainmod.teardown_started)
            # (3) The snapshot is OBSERVED empty: no driver exists yet
            # (the handoff has not run), so settlement - as it stands
            # at this instant - has nothing to cancel or await. No
            # interactive claim either (the handoff never started).
            remote_snapshot = await real_runs.snapshot_for_settlement()
            assert remote_snapshot == [],                 "the settlement snapshot at the empty-snapshot moment must be empty"
            entries = [e for e in loop_mod._server_runs.values()
                       if e.get("task") is not None and not e["task"].done()]
            assert entries == [],                 "no interactive driver may exist at the empty-snapshot moment"
            assert not loop_mod.agent_is_running(cid),                 "no claim may exist at the empty-snapshot moment"
            # (4) Release the delayed handoff: it runs against the
            # CLOSED gate and must refuse before publishing. The refusal
            # crosses as the 503 status (#1203: the status IS the
            # refusal channel).
            gate.set()
            res = await asyncio.wait_for(post_task, timeout=15)
        assert res.status_code == 503,             f"the refused handoff must answer 503: {res.status_code} {res.text}"
        assert "shutting down" in res.json()["detail"], res.text
        assert not consumed, "the run generator must never be consumed"
        assert cid not in loop_mod._server_runs,             "the refused handoff must not publish a registry entry"
        assert not loop_mod.agent_is_running(cid),             "no claim may be held after the refusal"
    finally:
        # begin_settlement stamped the module gate flag AND stored the
        # provider on the module-level registry singleton. Restore all
        # of it so a later test's driver is not refused by this test's
        # stale gate closure (the CI-red discipline: no leaked refusal).
        mainmod._teardown_started = False
        mainmod._teardown_generation = None
        mainmod._live_generation = None
        real_runs._gate_closed = None
        gate.set()
        # Drain the loop before stopping (the probe is queued after any
        # remaining loop work - FIFO - so a pending handoff has run).
        handoff_ran = threading.Event()
        try:
            primary.call_soon_threadsafe(handoff_ran.set)
            await asyncio.to_thread(handoff_ran.wait, 5)
        except RuntimeError:
            pass
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_stop_before_cancel_event_registration_stops_the_run(_clean_runs, monkeypatch):
    """#1222 review (Major): a Stop that lands before the run registers
    its cancel event must still stop the run. The pre-fix shape found no
    event (cancel_agent returned ok while the run sailed on) and under
    #1201 the UI's stream abort only detaches the tail - nothing stopped
    the run. A pre-admission Stop marker now covers the window; the run
    reads it when it registers its cancel event and stops on the first
    step boundary."""
    cid = await create_conversation("1201-stop-before")

    started = asyncio.Event()
    release_run = asyncio.Event()
    saw_stop = asyncio.Event()

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # Mirror the real run's shape: claim, register, then read the
        # cancel signals at the step boundary. The stub blocks so the
        # test can fire the Stop mid-setup. The REAL run reads the
        # driver's event at registration (loop.py: inherit its set
        # state) - the stub must read the same signals, or it would
        # never see a Stop that landed on the driver's event.
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            started.set()
            await release_run.wait()
            # The run's own cancel view: registered event, the
            # endpoint's reserved signal (#1223 review), the driver's
            # event (set by cancel_agent while the run was in setup),
            # or the pre-admission marker.
            ev = loop_mod._cancel_events.get(conversation_id)
            reserved = loop_mod._reserved_cancel_events.get(conversation_id)
            driver_ev = loop_mod.server_run_event(conversation_id)
            if (ev is not None and ev.is_set()) or \
                    (reserved is not None and reserved.is_set()) or \
                    (driver_ev is not None and driver_ev.is_set()) or \
                    conversation_id in loop_mod._pre_admission_stops:
                saw_stop.set()
            yield '{"type": "stopped", "reason": "cancelled by user"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)
            loop_mod._pre_admission_stops.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        task = asyncio.create_task(c.post(
            f"/api/agent/{cid}", json={"message": "go", "workspace": ""}))
        await asyncio.wait_for(started.wait(), timeout=5)
        # The Stop lands while the run is mid-setup: the run's own
        # cancel event does not exist yet (the stub stands in for the
        # setup window) - cancel_agent must leave a signal SOMEWHERE:
        # the endpoint's reserved signal (#1223 review: the run adopts
        # it as its own cancel event), the driver's event (the
        # same-loop shape publishes it before the run's first step), or
        # the pre-admission marker.
        loop_mod.cancel_agent(cid)
        driver_ev = loop_mod.server_run_event(cid)
        reserved = loop_mod._reserved_cancel_events.get(cid)
        assert (reserved is not None and reserved.is_set()) or \
            (driver_ev is not None and driver_ev.is_set()) or \
            cid in loop_mod._pre_admission_stops or \
            (loop_mod._cancel_events.get(cid) is not None and
             loop_mod._cancel_events[cid].is_set()), \
            "a Stop before registration must leave a signal, not a no-op"
        release_run.set()
        await asyncio.wait_for(saw_stop.wait(), timeout=5)
        try:
            await asyncio.wait_for(task, timeout=5)
        except asyncio.CancelledError:
            pass

    assert not loop_mod.agent_is_running(cid), "the run must release its claim"
    assert cid not in loop_mod._pre_admission_stops, \
        "the marker must not leak into a later turn"


async def test_stop_during_metadata_load_is_not_swallowed(_clean_runs, monkeypatch):
    """#1223 review (Minor, residual): the endpoint reserved the run's
    cancel signal AFTER its first await (get_conversation_meta). A Stop
    landing during that await set only the pre-admission marker, which
    the run discarded after the claim - the Stop was lost. The
    reservation now happens BEFORE the first await, so the Stop hits the
    exact event the run adopts. And the reservation must not leak: a
    stale entry would be re-adopted by the next turn's reservation and
    a Stop that stopped THIS turn would stop the next one too."""
    import backend.db.database as dbmod
    import backend.main as mainmod

    cid = await create_conversation("1201-stop-metadata")

    # Hold the metadata load open: the Stop lands inside the window the
    # reservation now covers.
    meta_gate = asyncio.Event()
    real_meta = dbmod.get_conversation_meta

    async def slow_meta(conversation_id):
        await meta_gate.wait()
        return await real_meta(conversation_id)

    monkeypatch.setattr(mainmod, "get_conversation_meta", slow_meta)

    started = asyncio.Event()
    release_run = asyncio.Event()
    saw_stop = asyncio.Event()

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # The real run_agent claimed (the seam's claim path is
        # _always_claim): no re-claim here.
        try:
            started.set()
            await release_run.wait()
            # The run's cancel view: the endpoint's reserved signal must
            # carry the Stop (the marker was discarded by the old shape).
            reserved = loop_mod._reserved_cancel_events.get(conversation_id)
            ev = loop_mod._cancel_events.get(conversation_id)
            if (reserved is not None and reserved.is_set()) or \
                    (ev is not None and ev.is_set()):
                saw_stop.set()
            yield '{"type": "stopped", "reason": "cancelled by user"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    # The seam is the INNER run body (_run_agent_claimed): the
    # endpoint's factory resolves run_agent from the loop module at
    # call time, so a main-module patch is never seen. The real
    # run_agent's claim/tape/hub fan-out stays under test.
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)
    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _always_claim)
    import backend.main as mainmod
    monkeypatch.setattr(mainmod, "_teardown_started", False)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        task = asyncio.create_task(c.post(
            f"/api/agent/{cid}", json={"message": "go", "workspace": ""}))
        # Wait until the endpoint is parked INSIDE the metadata await -
        # the window the reservation must cover.
        for _ in range(200):
            if cid in loop_mod._reserved_cancel_events:
                break
            await asyncio.sleep(0.01)
        assert cid in loop_mod._reserved_cancel_events, \
            "the reservation must exist BEFORE the first await"
        # The Stop lands DURING the metadata load: it must hit the
        # reserved event, not the marker the run discards.
        loop_mod.cancel_agent(cid)
        reserved = loop_mod._reserved_cancel_events.get(cid)
        assert reserved is not None and reserved.is_set(), \
            "a Stop during the metadata load must set the reserved signal"
        meta_gate.set()
        await asyncio.wait_for(started.wait(), timeout=5)
        release_run.set()
        await asyncio.wait_for(saw_stop.wait(), timeout=5)
        try:
            await asyncio.wait_for(task, timeout=5)
        except asyncio.CancelledError:
            pass

    assert not loop_mod.agent_is_running(cid), "the run must release its claim"


async def test_the_reserved_signal_dies_with_the_run(_clean_runs, monkeypatch):
    """#1223 review (Minor, residual): the endpoint's reserved cancel
    signal was never removed in production - a stale entry is re-adopted
    by the NEXT turn's reservation (cancel_event_for_run reuses it), so
    a Stop that stopped THIS turn would stop the next one too. The run's
    finally now pops the reservation with the run."""
    cid = await create_conversation("1201-reserved-pop")

    ev = loop_mod.cancel_event_for_run(cid)
    assert cid in loop_mod._reserved_cancel_events, \
        "the reservation must exist after the endpoint reserves it"

    # Drive the REAL run_agent to a quick end: the claimed body is
    # stubbed (the model loop is not the subject), but run_agent's own
    # finally - the pop under test - runs for real. The claim happens
    # INSIDE run_agent (no pre-claim here - a double claim would make
    # run_agent yield busy and skip its own finally).
    async def fake_claimed(*args, **kwargs):
        yield '{"type": "done"}\n'

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_claimed)

    async def _consume():
        async for _ in loop_mod.run_agent(cid, "hi", "", cancel_event=ev):
            pass

    await asyncio.wait_for(_consume(), timeout=5)
    assert cid not in loop_mod._reserved_cancel_events, \
        "the reserved signal must die with the run, not leak into the next"


async def test_a_refused_admission_drops_its_reservation(_clean_runs, monkeypatch):
    """#1223 review round 3 (bot follow-up): a REFUSED admission (lease
    held or busy) returns before the claimed body's finally - the pop
    that kills the reservation with a COMPLETED run never runs. A Stop
    that set the reservation during the refusal window would be
    re-adopted by the NEXT turn's reservation and stop it too. The
    refusal paths now drop the reservation, identity-guarded: only
    when the dict still holds THIS run's event."""
    cid = await create_conversation("1201-reserved-refused")

    # The endpoint's reservation, then a Stop landing in the refusal
    # window (the real cancel_agent path - the reserved event is set
    # directly, outranking the marker).
    ev = loop_mod.cancel_event_for_run(cid)
    loop_mod.cancel_agent(cid)
    assert ev.is_set(), "the Stop must hit the reserved signal"

    # The REAL run_agent, refused at the claim: the lease-held path.
    async def lease_held(conversation_id):
        from backend.db.database import RemoteProtocolError
        raise RemoteProtocolError("lease_held")

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        lease_held)

    async def _consume():
        return [json.loads(line) async for line in
                loop_mod.run_agent(cid, "hi", "", cancel_event=ev)]

    events = await asyncio.wait_for(_consume(), timeout=5)
    assert events and events[0].get("kind") == "claim_refused", events
    assert cid not in loop_mod._reserved_cancel_events, \
        "a refused admission must drop its reservation"

    # The NEXT turn's reservation is a FRESH event: the stale, set one
    # is gone, so the next turn does not start cancelled.
    ev2 = loop_mod.cancel_event_for_run(cid)
    assert ev2 is not ev and not ev2.is_set(), \
        "the next turn must reserve a fresh, unset signal"

    # Identity guard: a concurrent caller's newer reservation survives
    # a stale refusal's cleanup.
    ev3 = loop_mod.cancel_event_for_run(cid)
    loop_mod._drop_reserved_cancel(cid, ev)  # stale event: not the current one
    assert loop_mod._reserved_cancel_events.get(cid) is ev3, \
        "a stale refusal must not drop a newer reservation"


async def test_shutdown_settlement_gives_remote_drivers_a_stop_window(
        _clean_runs, monkeypatch, _remote_device):
    """#1223 review (Major, residual): shutdown scheduled raw cancels
    BEFORE the cooperative stop had any window - a remote driver could
    be cancelled before it reached its durable commit - and each
    per-loop cancel callback cancelled ALL remote tasks, so a driver on
    one loop was killed by a callback running on another. The settlement
    now gives the stop a bounded window of its own, then cancels each
    driver ON ITS OWNING LOOP, and only that loop's tasks."""
    import backend.main as mainmod

    cid = "731"
    owner = "host-a"

    # The claim is seeded ON THE TEST LOOP (the settlement's loop): the
    # registry's cancel event belongs to this loop, and the settlement
    # sets it from here. The stub driver runs on the OTHER loop (the
    # stand-in owning loop) and polls the event across loops - the real
    # runner's shape (remote_runs.cancel_event is loop-agnostic; only
    # the wait is loop-bound, and the stub's poll is a sleep loop).
    assert await real_runs.claim(owner, cid)
    cancel_ev = await real_runs.cancel_event(owner, cid)
    assert cancel_ev is not None

    # A second event loop standing in for "another owning loop".
    other = asyncio.new_event_loop()
    other_thread = threading.Thread(
        target=lambda: (asyncio.set_event_loop(other), other.run_forever()),
        daemon=True)
    other_thread.start()

    started = asyncio.Event()
    commit_ran = asyncio.Event()
    stop_observed = asyncio.Event()
    claim_held_at_commit = {"v": False}

    async def fake_turn(owner_id, conversation_id, message, workspace="",
                        model_override="", effort_override=None, claimed=False):
        # The turn polls its cancel event at step boundaries (the real
        # runner's shape): it observes the stop signal, then settles
        # through its durable commit.
        for _ in range(400):
            ev = await real_runs.cancel_event(owner_id, conversation_id)
            if ev is not None and ev.is_set():
                stop_observed.set()
                break
            await asyncio.sleep(0.01)
        # The durable commit: runs while the claim is still held.
        claim_held_at_commit["v"] = await real_runs.is_running(owner_id, cid)
        commit_ran.set()
        yield '{"type": "remote_turn_committed", "revision": "1"}\n'
        yield '{"type": "done"}\n'
        await real_runs.release(owner_id, conversation_id)

    # The driver task is created on the OTHER loop (the stand-in owning
    # loop) and recorded on the claim - exactly the production shape the
    # settlement must honour.
    def _seed_driver():
        async def _drive_on_other():
            async for _line in fake_turn(owner, cid, "hi", WS,
                                         model_override="", effort_override=None,
                                         claimed=True):
                pass
        return asyncio.ensure_future(_drive_on_other())

    # _seed_driver is a PLAIN function (not a coroutine): submit it to
    # the other loop with call_soon_threadsafe and grab the task it
    # creates there.
    holder: list = []
    other.call_soon_threadsafe(lambda: holder.append(_seed_driver()))
    for _ in range(100):
        if holder:
            break
        await asyncio.sleep(0.01)
    assert holder, "the driver task must be created on the other loop"
    driver = holder[0]
    # Record the driver on the claim (the production runner does this
    # synchronously at start; the test mirrors it).
    state = real_runs._runs.get((owner, cid))
    assert state is not None, "the seeded claim must exist"
    state.task = driver
    state.loop = other

    # Give the driver a moment to reach its poll loop.
    for _ in range(100):
        if state.task is not None and not state.task.done():
            break
        await asyncio.sleep(0.01)

    # The primary loop is the test loop (as in production: the lifespan
    # captured it); the settlement runs FROM here.
    monkeypatch.setattr(mainmod, "_primary_loop", asyncio.get_running_loop())

    # The settlement must give the stop a window: the driver observes
    # the stop signal and commits BEFORE any cancel can land.
    # lifespan_teardown flips the module-level teardown gate and never
    # resets it - restore it here so the gate cannot refuse a LATER
    # test's driver in the same worker (the CI red this replaces).
    import time
    t0 = time.monotonic()
    try:
        await mainmod.lifespan_teardown()
    finally:
        mainmod._teardown_started = False
    elapsed = time.monotonic() - t0

    assert stop_observed.is_set(), \
        "the cooperative stop must reach the driver before the cancel backstop"
    assert commit_ran.is_set(), \
        "the driver must settle through its durable commit before shutdown"
    assert claim_held_at_commit["v"], \
        "the commit must happen while the claim is still held"
    # The settlement window stays bounded.
    assert elapsed < 6.0, \
        f"the settlement window must stay bounded (took {elapsed:.1f}s)"
    assert not await real_runs.is_running(owner, cid), \
        "the driver must release the claim during settlement"

    other.call_soon_threadsafe(other.stop)
    await asyncio.to_thread(other_thread.join, 5)
    other.close()


async def test_the_registry_snapshot_takes_the_lock(_clean_runs):
    """#1223 review (Minor): driver_entries() read the claim dict
    WITHOUT the lock the claim paths hold while mutating it - a release
    landing mid-comprehension raised RuntimeError, and the settlement's
    snapshot call runs BEFORE its try block, so the error would stop
    shutdown before service cleanup. The snapshot now copies under the
    lock; this drives a concurrent release against it and asserts the
    snapshot never raises."""
    # Seed a claim, then swap in a dict that mutates DURING iteration -
    # the pre-fix unlocked comprehension raised RuntimeError here.
    assert await real_runs.claim("host-a", "snap-conv")
    mutated = {"v": False}
    real_items = dict(real_runs._runs)

    class _ExplodingDict(dict):
        def items(self):
            if not mutated["v"]:
                # A release landing mid-snapshot: the dict changes size
                # while the comprehension walks it.
                real_items.pop(("host-a", "snap-conv"), None)
                mutated["v"] = True
            return super().items()

    real_runs._runs = _ExplodingDict(real_items)
    try:
        # The locked snapshot must NOT raise: the copy happens under
        # the lock, and the mutation above is the test's own doing.
        await real_runs.driver_entries()
        assert mutated["v"], "the snapshot must have read the dict"
        await real_runs.release("host-a", "snap-conv")
        entries = await real_runs.driver_entries()
        assert entries == []
    finally:
        real_runs._runs = dict(real_items)


async def test_a_remote_turn_during_shutdown_is_refused(_clean_runs, monkeypatch, _remote_device):
    """#1223 review (Minor): the LAN listener keeps forwarding /api
    requests until its stop_server call - AFTER settlement. A remote
    turn admitted after the snapshot escaped settlement entirely (no
    cancel, no cancel event, durable commit skipped when the loop
    closed). The endpoint now refuses admission during shutdown: the
    claim is released, no driver starts, no hub session is attached."""
    import backend.main as mainmod

    async def fake_turn(owner_id, conversation_id, message, workspace="",
                        model_override="", effort_override=None, claimed=False):
        yield '{"type": "done"}\n'
        await real_runs.release(owner_id, conversation_id)

    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)
    # The gate is lifespan-scoped (teardown_started()): stamp BOTH the
    # flag and the matching generation identity, or the gate reads open.
    gen = object()
    mainmod._teardown_started = True
    mainmod._teardown_generation = gen
    mainmod._live_generation = gen
    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            res = await c.post(PATH, json={"message": "hi", "workspace": WS})
    finally:
        mainmod._teardown_started = False
        mainmod._teardown_generation = None
        mainmod._live_generation = None
    assert res.status_code == 503, res.text
    assert not await real_runs.is_running("host-a", "731"), \
        "the refused turn must not strand the claim"
    # #1203: the tap registry is gone (the hub delivers); the refusal
    # must leave no driver behind either.
    _entries = await real_runs.driver_entries()
    assert all(st.task is None for (_k, st) in _entries
               if _k == ("host-a", "731")), \
        "the refusal must not publish a driver"


async def test_registry_lock_is_thread_safe_under_contention(_clean_runs):
    """#1223 review round 3 (Major): the registry's lock was an
    asyncio.Lock created at import (before any loop) and awaited from
    TWO loops - the primary (settlement) and the LAN listener's own
    loop (claim/release). Under contention the loser's waiter future
    completed from the wrong loop, so the snapshot could hang or
    raise. The lock is now a threading lock with no await inside any
    critical section: releases from a worker THREAD while the snapshot
    runs on the loop must neither raise nor lose entries."""
    owner = "host-a"
    # Seed enough claims that the snapshot and the releases genuinely
    # contend (a single entry could pass by luck).
    for i in range(50):
        assert await real_runs.claim(owner, f"thread-{i}")

    errors: list[BaseException] = []
    released = threading.Event()

    def _release_from_thread():
        # Release every claim from a WORKER THREAD (the LAN loop's
        # shape): the pre-fix asyncio.Lock completion crossed loops.
        loop = asyncio.new_event_loop()
        try:
            async def _rel():
                for i in range(50):
                    await real_runs.release(owner, f"thread-{i}")
            loop.run_until_complete(_rel())
        except BaseException as e:  # noqa: BLE001 - recorded for the assert
            errors.append(e)
        finally:
            released.set()
            loop.close()

    t = threading.Thread(target=_release_from_thread, daemon=True)
    t.start()
    # The snapshot runs concurrently on THIS loop, repeatedly - the
    # settlement's shape. Any cross-loop lock corruption surfaces as
    # an exception here (or a hang, bounded by the test timeout).
    for _ in range(50):
        entries = await real_runs.driver_entries()
        assert all(k[0] == owner for k, _st in entries)
        await asyncio.sleep(0.005)
    await asyncio.to_thread(t.join, 10)
    assert not errors, f"the worker thread's releases raised: {errors}"
    assert released.is_set()
    entries = await real_runs.driver_entries()
    assert entries == [], "every claim must be released exactly once"


async def test_admission_and_settlement_snapshot_never_split_a_driver(
        _clean_runs, monkeypatch):
    """#1223 review round 3 (Major): the old shape checked the
    teardown gate and claimed the slot as separate steps - a LAN
    request could pass the gate, the primary loop flip + snapshot
    while its driver did not exist yet (task None, skipped), and the
    request then started a driver that escaped settlement. The
    admission decision (admit) and the settlement step (flip gate +
    snapshot) now run behind ONE lock: this drives a request admitted
    on a worker thread against a racing settlement and asserts every
    started driver is either IN the snapshot or REFUSED - never in
    between."""
    import backend.main as mainmod

    admitted: list[str] = []
    refused: list[str] = []

    def _admit_on_thread(conv: str, gate: list) -> None:
        # The LAN loop's shape: a separate loop on a worker thread.
        loop = asyncio.new_event_loop()
        try:
            async def _one():
                ok = await real_runs.admit(
                    "host-a", conv, gate_closed=lambda: gate[0])
                if ok:
                    admitted.append(conv)
                else:
                    refused.append(conv)
            loop.run_until_complete(_one())
        finally:
            loop.close()

    gate = [False]  # the request side's view of the gate
    threads = [threading.Thread(
        target=_admit_on_thread, args=(f"race-{i}", gate), daemon=True)
        for i in range(20)]
    for t in threads:
        t.start()
    # Let the admissions race in flight, then flip the gate and take
    # the settlement snapshot - the exact interleaving the old shape
    # lost: requests that passed the gate BEFORE the flip must either
    # appear in the snapshot or not exist.
    await asyncio.sleep(0.05)
    gate[0] = True
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive(), "an admission thread must not hang"
    # The settlement step: flip under the lock, then snapshot.
    real_runs.begin_settlement()
    snapshot = await real_runs.snapshot_for_settlement()
    snap_keys = {k[1] for k, _st in snapshot}

    started_after = [c for c in admitted if c not in snap_keys]
    assert not started_after, (
        f"drivers admitted before the flip but missing from the "
        f"snapshot escaped settlement: {started_after}")
    # And every refusal is a conversation that never claimed: no
    # stranded claim from the refused side.
    for c in refused:
        assert not await real_runs.is_running("host-a", c),             "a refused admission must not strand a claim"
    # Cleanup: release everything the snapshot saw.
    for k, _st in snapshot:
        await real_runs.release(*k)


async def test_publish_after_the_gate_flip_is_refused_not_stranded(
        _clean_runs, monkeypatch):
    """#1223 review round 3 (bot follow-up, Major): admit() claimed the
    slot and RELEASED the lock before the driver task existed, so a
    settlement could flip the gate, snapshot the still-None claim and
    move on - then the request's publish_driver landed a driver nobody
    settles (the escape the bot flagged: 'shutdown can snapshot the
    claim while task is None ... does not necessarily cancel or wait').
    begin_settlement now stores the gate provider under the lock and
    publish_driver re-reads it under the SAME lock: a publish AFTER the
    flip is REFUSED (claim popped, the not-yet-started task cancelled),
    never stranded outside settlement."""
    import backend.main as mainmod

    gate = [False]
    # The request admits while the gate is OPEN (the claim is taken, the
    # lock released - the driver task does not exist yet).
    assert await real_runs.admit("host-a", "731",
                                 gate_closed=lambda: gate[0])
    # The settlement flips the gate and stores the provider under the
    # lock - the exact moment the old shape let the driver slip through.
    gate[0] = True
    try:
        real_runs.begin_settlement(gate_closed=lambda: gate[0])
        # A driver publishing NOW (after the flip) must be refused.
        loop = asyncio.get_running_loop()
        task = loop.create_task(asyncio.sleep(30))
        assert real_runs.publish_driver("host-a", "731", task, loop) is False, \
            "a publish after the gate flip must be refused, not stranded"
        # The claim is GONE (popped by the refusal) - not stranded.
        assert not await real_runs.is_running("host-a", "731"), \
            "the refused publish must not strand the claim"
        # The not-yet-started task was cancelled (no orphan run).
        await asyncio.sleep(0.05)
        assert task.cancelled(), \
            "the refused driver task must be cancelled, never left running"
    finally:
        # begin_settlement stamps the module gate flag AND stores the
        # provider on the module-level registry singleton. Restore BOTH
        # so a later test's driver is not refused by this test's stale
        # gate closure (the CI-red discipline: no leaked refusal).
        mainmod._teardown_started = False
        mainmod._teardown_generation = None
        real_runs._gate_closed = None
        await real_runs.release("host-a", "731")


async def test_a_driver_published_before_the_flip_is_in_the_snapshot(
        _clean_runs, monkeypatch):
    """#1223 review round 3 (bot follow-up, Major): the settlement half
    the bot asked for - a driver published BEFORE the gate flip must be
    IN the settlement's snapshot WITH its task and owning loop, so the
    settlement's cooperative stop reaches its cancel event and the raw
    cancel backstop can end it. (The refusal half - a publish AFTER the
    flip - is the sibling test.) Together the two pin the admission/
    publication window the old shape left open."""
    import backend.main as mainmod

    gate = [False]
    # The request admits while the gate is OPEN.
    assert await real_runs.admit("host-a", "731",
                                 gate_closed=lambda: gate[0])
    # The driver publishes while the gate is STILL OPEN: the publish
    # succeeds and records the task + owning loop on the claim (no
    # settlement has run, so the provider is unset and the re-check is
    # skipped - the pre-settlement shape).
    loop = asyncio.get_running_loop()
    task = loop.create_task(asyncio.sleep(30))
    assert real_runs.publish_driver("host-a", "731", task, loop) is True, \
        "a pre-flip publish must succeed and record the driver"
    # NOW the settlement flips the gate and snapshots: the claim is
    # present WITH its task - settlement sees a driver to settle.
    gate[0] = True
    try:
        real_runs.begin_settlement(gate_closed=lambda: gate[0])
        snapshot = await real_runs.snapshot_for_settlement()
        by_conv = {k[1]: st for k, st in snapshot}
        assert "731" in by_conv, \
            "a pre-flip publish must appear in the settlement snapshot"
        st = by_conv["731"]
        assert st.task is task and st.loop is loop, \
            "the snapshot must carry the published driver and its loop"
        # The settlement's cooperative stop reaches this run's cancel
        # event; the raw-cancel backstop then ends the task.
        ev = await real_runs.cancel_event("host-a", "731")
        assert ev is not None, "the settled run must expose its cancel event"
        ev.set()
        task.cancel()
        await asyncio.sleep(0.05)
        assert task.cancelled(), \
            "a settled driver must be cancellable to its end"
    finally:
        mainmod._teardown_started = False
        mainmod._teardown_generation = None
        real_runs._gate_closed = None
        await real_runs.release("host-a", "731")


# --------------------------------------------------------------------------
# #1229 review round 6: the cross-loop admission decision is ATOMIC.
#
#   a. A claim verdict that crosses the LAN hop reaches the POST: a
#      busy refusal answered cross-loop is a 409, not a run_started
#      whose refusal the driver discards.
#   b. Expiry vs the queued handoff is ONE decision: a handoff that
#      runs AFTER the verdict timeout must NOT admit the run (the
#      503 already answered), and a published verdict survives a late
#      timeout instead of being discarded.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cross_loop_busy_refusal_reaches_the_posting_client(
        _primary_loop,
        _clean_runs, monkeypatch):
    """The LAN shape's twin of the same-loop refusal tests: the claim
    is refused busy on the primary loop; the verdict crosses back and
    the POST answers 409 - the cross-loop branch waits for the claim
    verdict exactly like the same-loop one."""
    import backend.main as mainmod
    from backend.agent import scheduler as scheduler_mod

    cid = await create_conversation("1229-crossloop-busy")
    # #1229 review round 16: the shared fixture owns the loop's
    # lifecycle (stopped, joined, closed in all cases).
    primary, thread = _primary_loop

    # The claim refuses busy (the scheduled-run shape) - on the primary
    # loop, inside the real run_agent wrapper (the seam is the inner
    # body, so the claim-verdict record and its cleanup are real).
    async def busy_claim(conversation_id):
        return False

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        busy_claim)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await asyncio.wait_for(
            c.post(f"/api/agent/{cid}",
                   json={"message": "go", "workspace": ""}),
            timeout=15,
        )
        assert res.status_code == 409, res.text
        assert "already running" in res.json()["detail"], res.text

    # No driver entry, no claim held: the refusal left no residue.
    for _ in range(200):
        if cid not in loop_mod._server_runs:
            break
        await asyncio.sleep(0.01)
    assert cid not in loop_mod._server_runs
    assert not loop_mod.agent_is_running(cid)


@pytest.mark.asyncio
async def test_cross_loop_busy_refusal_wakes_a_parked_waiter_promptly(
        _primary_loop,
        _clean_runs, monkeypatch):
    """#1229 review round 8 (bot follow-up): the claim refuses busy on
    the primary loop while the LAN-side waiter is ALREADY parked on
    the verdict Event (the busy-claim stub returns before the wait
    starts otherwise). The verdict crosses back through the thread-
    safe marshal and the POST answers 409 PROMPTLY - the raw cross-
    loop set() gave no guaranteed wake-up (asyncio debug mode can
    raise); the marshal routes the set through the waiter's own loop.
    """
    import backend.main as mainmod

    cid = await create_conversation("1229-crossloop-wakeup")
    # #1229 review round 16: the shared fixture owns the loop's
    # lifecycle (stopped, joined, closed in all cases).
    primary, thread = _primary_loop

    # The claim refuses busy, but only AFTER the waiter is parked: the
    # stub waits on a gate the test releases once the POST's claim
    # wait has started (the waiter is armed by then - the endpoint
    # reaches the wait only after the driver is handed to the primary
    # loop, and the driver's first await is the claim).
    claim_started = threading.Event()
    release_claim = threading.Event()

    async def gated_busy_claim(conversation_id):
        claim_started.set()
        # Cross-thread wait: the test releases from its own loop.
        while not release_claim.is_set():
            await asyncio.sleep(0.01)
        return False

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        gated_busy_claim)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        post = asyncio.create_task(
            c.post(f"/api/agent/{cid}",
                   json={"message": "go", "workspace": ""}))
        # The claim is running on the primary loop; the endpoint's
        # waiter is about to park (the handoff already ran - the POST
        # is inside the claim-verdict wait).
        for _ in range(500):
            if claim_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert claim_started.is_set(), "the claim must run on the primary loop"
        # Let the endpoint's waiter park, then refuse.
        await asyncio.sleep(0.1)
        release_claim.set()
        # The refusal must reach the POST PROMPTLY: the verdict crossed
        # the LAN hop through the marshal and woke the parked waiter.
        res = await asyncio.wait_for(post, timeout=5)
        assert res.status_code == 409, res.text
        assert "already running" in res.json()["detail"], res.text

    for _ in range(200):
        if cid not in loop_mod._server_runs:
            break
        await asyncio.sleep(0.01)
    assert cid not in loop_mod._server_runs
    assert not loop_mod.agent_is_running(cid)


@pytest.mark.asyncio
async def test_handoff_after_verdict_timeout_does_not_admit(
        _clean_runs, monkeypatch):
    """The race the review flagged, deterministically: the verdict
    timeout expires while the handoff callback has not run yet; when
    the primary loop finally processes it, the decision is already
    claimed - the run must NOT start (the POST answered 503) and the
    future must never be touched."""
    import backend.main as mainmod

    cid = await create_conversation("1229-late-handoff")

    # A primary loop whose callbacks are PARKED: the real
    # call_soon_threadsafe still queues the handoff, but the loop's
    # wake pipe is closed until the test releases it - the callback
    # then runs only after the verdict timeout has answered 503.
    started = threading.Event()

    def _run():
        asyncio.set_event_loop(primary)
        primary.call_soon_threadsafe = lambda fn, *a: real_queue.append((fn, a))
        started.set()
        primary.run_forever()

    real_queue: list = []
    primary = asyncio.new_event_loop()
    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    started.wait(timeout=5)
    monkeypatch.setattr(mainmod, "_primary_loop", primary)
    monkeypatch.setattr(mainmod, "_teardown_started", False)
    monkeypatch.setattr(mainmod, "_RUN_START_VERDICT_TIMEOUT", 0.2)
    # #1229 review round 16 (CodeRabbit minor): releasing the queued
    # callback through the loop's REAL call_soon_threadsafe (saved
    # before the park) - a raw call_soon from a foreign thread does
    # not wake an idle loop, so admits could stay empty even with a
    # broken admission guard. The completion signal is set AFTER the
    # callback returns (the wrapper below), so the test waits for the
    # callback to have RUN, not merely to have been scheduled.
    # The GENUINE method, off the CLASS: the instance attribute is    # already the parking lambda (the loop thread replaced it before    # this line runs).
    real_csts = type(primary).call_soon_threadsafe
    handoff_done = threading.Event()

    def _release_queued():
        def _run_one(f, a):
            f(*a)
            handoff_done.set()
        for fn, args in list(real_queue):
            real_csts(primary, _run_one, fn, args)


    admits: list = []

    def _recording_start(conversation_id, source, entry_out=None):
        admits.append(conversation_id)
        return None

    monkeypatch.setattr(loop_mod, "start_server_run", _recording_start)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await asyncio.wait_for(
            c.post(f"/api/agent/{cid}",
                   json={"message": "go", "workspace": ""}),
            timeout=15,
        )
        # The timeout answered 503 while the handoff was still queued.
        assert res.status_code == 503, res.text

        # Now release the loop: the queued handoff runs, sees the
        # claimed decision, and must drop its admission.
        _release_queued()
        for _ in range(500):
            if handoff_done.is_set():
                break
            await asyncio.sleep(0.01)
        assert handoff_done.is_set(), \
            "the released handoff must actually run (call_soon_threadsafe wakes the loop)"
        await asyncio.sleep(0.2)

    assert not admits, \
        "a handoff executing after the verdict timeout must never admit"
    assert cid not in loop_mod._server_runs, \
        "no run may be published after the POST answered 503"

@pytest.mark.asyncio
async def test_a_winner_paused_past_the_deadline_keeps_its_verdict(
        _primary_loop,
        _clean_runs, monkeypatch):
    """#1229 review round 8 (bot follow-up, FNzNc): the ordering the
    existing tests do not cover. The handoff WINS the admission
    decision (it claimed), then start_server_run itself blocks PAST the
    verdict deadline - the waiter's timeout fires while the winner is
    still inside the stub. The old shape answered 503 unconditionally,
    clobbering a WON admission: the POST said "did not confirm" while
    the run was starting. The fixed shape claims conditionally - the
    decision is already claimed, so the handler waits once more for
    the verdict the in-flight winner is about to publish, and the POST
    answers the truth (run_started).

    The park is INSIDE the start stub (not the loop): the winner must
    have claimed and entered start_server_run before the deadline
    passes - that is the exact interleaving the review flagged.
    """
    import backend.main as mainmod

    cid = await create_conversation("1229-winner-paused")
    # #1229 review round 16: the shared fixture owns the loop's
    # lifecycle (stopped, joined, closed in all cases).
    primary, thread = _primary_loop
    # Short deadline: the stub parks well past it.
    monkeypatch.setattr(mainmod, "_RUN_START_VERDICT_TIMEOUT", 0.3)

    started = threading.Event()
    release = threading.Event()

    def _parking_start(conversation_id, source, entry_out=None):
        # The winner is HERE - decision claimed, start in flight -
        # when the deadline passes. Park until the test releases.
        # The park runs in the PRIMARY loop's thread: the test's own
        # loop is the request loop, and blocking it would freeze the
        # ASGI transport (the client sees EndOfStream). The release
        # crosses from the test's thread through the event.
        started.set()
        deadline = __import__("time").monotonic() + 10
        while not release.is_set():
            if __import__("time").monotonic() > deadline:
                break
            __import__("time").sleep(0.01)
        return None

    monkeypatch.setattr(loop_mod, "start_server_run", _parking_start)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        post = asyncio.create_task(
            c.post(f"/api/agent/{cid}",
                   json={"message": "go", "workspace": ""}))
        # Wait until the winner is parked inside start_server_run.
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set(), "the handoff must reach start_server_run"
        # Let the deadline pass with the winner still parked: the old
        # shape answered 503 HERE. Then release the winner.
        await asyncio.sleep(0.5)
        release.set()
        res = await asyncio.wait_for(post, timeout=15)

    # The fixed contract: the decision was WON before the deadline,
    # so the timeout must not clobber it - the POST answers the
    # verdict the in-flight winner publishes (run_started), never a
    # 503 that contradicts a run that is starting.
    assert res.status_code == 200, res.text
    assert res.json() == {"run_started": True}


async def test_a_second_window_timeout_never_follows_with_a_late_start(
        _primary_loop,
        _clean_runs, monkeypatch):
    """#1229 review round 11 (bot follow-up, FNzNc): the ordering the
    round-8 test does not cover - the handoff is parked past BOTH wait
    windows. The first timeout finds the decision claimed (the winner
    holds it) and waits on the slot; the second window expires with the
    winner STILL parked and no verdict published. The old shape
    answered 503 there - and the winner's late resume then started the
    turn anyway (the decision was claimed, so _claim_admission passed):
    a 503 followed by a late start, exactly the finding's contract
    violation. The fixed shape: the expiry flag is checked BEFORE the
    claim in _handoff - the winner's late resume finds the decision
    claimed AND expired and drops its admission; the 503 stands and no
    turn starts.

    The park runs in the PRIMARY loop's thread (blocking the test's own
    loop would freeze the ASGI transport); the release crosses from the
    test's thread through the event. The test asserts BOTH halves: the
    503, and - after releasing the winner and letting the callback
    complete - that no run was ever started for the conversation."""
    import backend.main as mainmod

    cid = await create_conversation("1229-second-window")
    # #1229 review round 16: the shared fixture owns the loop's
    # lifecycle (stopped, joined, closed in all cases).
    primary, thread = _primary_loop
    # Short deadline: the stub parks past BOTH windows (first wait +
    # the bounded slot wait).
    monkeypatch.setattr(mainmod, "_RUN_START_VERDICT_TIMEOUT", 0.3)

    started = threading.Event()
    release = threading.Event()
    started_runs: list = []

    def _parking_start(conversation_id, source, entry_out=None):
        # The winner is HERE - decision claimed, start in flight - when
        # BOTH deadlines pass. Park until the test releases; record the
        # call so the test can prove whether the late resume ever
        # reached start_server_run.
        started.set()
        started_runs.append(conversation_id)
        deadline = __import__("time").monotonic() + 10
        while not release.is_set():
            if __import__("time").monotonic() > deadline:
                break
            __import__("time").sleep(0.01)
        return None

    monkeypatch.setattr(loop_mod, "start_server_run", _parking_start)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        post = asyncio.create_task(
            c.post(f"/api/agent/{cid}",
                   json={"message": "go", "workspace": ""}))
        # Wait until the winner is parked inside start_server_run.
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set(), "the handoff must reach start_server_run"
        # Let BOTH windows expire with the winner still parked: the
        # first timeout waits on the slot, the second answers 503.
        # (The slot wait is bounded: 100 ticks of the patched
        # deadline - ~30s at 0.3s; the 503 lands at its end.)
        res = await asyncio.wait_for(post, timeout=60)
        # The winner is STILL parked here - the 503 answered while it
        # holds the decision. Release it and let the callback complete
        # on the primary loop: the late resume must find the expired
        # flag and drop.
        release.set()
        # Bounded drain: the callback's completion lands on the primary
        # loop; the test only needs the late resume to have RUN (the
        # record below is the proof), not the loop to be idle.
        await asyncio.sleep(0.5)

    # The 503 stands (the run never confirmed within the windows) -
    assert res.status_code == 503, res.text
    # the late-resume gate in _handoff held: the winner's resume
    # found the decision claimed-and-expired and DROPPED, so the
    # record holds exactly ONE start attempt (the parked stub call)
    # and NO published run. (A winner that won BEFORE any timeout -
    # the round-8 case - keeps its verdict and publishes; this
    # second-window winner lost the admission to the expired 503.)
    assert len(started_runs) == 1, started_runs
    assert loop_mod._server_runs.get(cid) is None


@pytest.mark.asyncio
async def test_expired_lan_admission_leaves_no_cancel_reservation(
        _primary_loop,
        _clean_runs, monkeypatch):
    """#1229 review round 16 (CodeRabbit minor, main.py:2026): a Stop
    pressed while the LAN POST waits for the primary loop reserves the
    cancel event and sets it; when the admission EXPIRES (503), the
    refused request must not leave that event in place - the next POST
    reuses it (cancel_event_for_run) and a Stop aimed at the refused
    request would stop the NEW turn. The refusal path drops its
    reservation (identity-guarded, skipped when a live competitor has
    re-used the event)."""
    import backend.main as mainmod
    from backend.agent.loop import _reserved_cancel_events

    cid = await create_conversation("1229-lan-expiry-reservation")
    # #1229 review round 16: the shared fixture owns the loop's
    # lifecycle (stopped, joined, closed in all cases).
    primary, thread = _primary_loop
    # The handoff never lands on the primary loop (a wedged primary):
    # the admission expires and the endpoint answers 503.
    monkeypatch.setattr(mainmod, "_RUN_START_VERDICT_TIMEOUT", 0.5)

    # The handoff never lands on the primary loop (a wedged primary:
    # call_soon_threadsafe dropped): the admission's first wait
    # expires, the winner-task liveness check finds no driver, and
    # the timeout claims the decision - the endpoint answers 503.
    primary.call_soon_threadsafe = lambda *args, **kwargs: None

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await asyncio.wait_for(
            c.post(f"/api/agent/{cid}",
                   json={"message": "go", "workspace": ""}),
            timeout=15,
        )
        assert res.status_code == 503, res.text

    # The refusal left no reservation behind: the next POST reserves a
    # FRESH event - a Stop aimed at the refused request cannot reach it.
    for _ in range(200):
        if cid not in _reserved_cancel_events:
            break
        await asyncio.sleep(0.01)
    assert cid not in _reserved_cancel_events,         "the expired admission must drop its reserved cancel signal"
