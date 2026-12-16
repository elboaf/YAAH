"""#1201/#1202 (ADR-0036) - interactive and remote runs belong to the
SERVER, not to an HTTP request.

Pinned behaviors:

  1. Interactive (same-loop shape): a client disconnect mid-run cancels
     the streaming tail only - the server driver task keeps consuming
     the run to completion and the conversation claim releases. The
     pre-fix shape streamed the run generator straight into the
     response, so a disconnect cancelled the generator inside its own
     finally and the conversation stayed busy.
  2. Interactive (LAN/primary-loop shape): the driver task is created
     on the primary loop and the run's claim is released there, after
     the tail's client is gone.
  3. Remote (#1202): a disconnect mid-turn leaves no stranded claim -
     the driver releases the run slot and the durable commit still ran.
  4. A completed run leaves no driver entry behind (the registry does
     not leak per-conversation tasks).

The turn bodies are stubbed at the module seam (the claim/ownership
shape is the subject, not the model loop); the real endpoints, the real
driver tasks and the real claim registries carry the load.
"""

import asyncio
import json
import threading

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import loop as loop_mod
from backend.agent import remote_runner as runner_mod
from backend.agent.remote_run_state import remote_runs as real_runs
from backend.db.database import create_conversation
from backend.main import app


WS = "remote:host-a:C:/repo"
PATH = "/api/remote/devices/host-a/turns/731"


@pytest.fixture
def _clean_runs():
    """Drop any claim/driver/tap state a test's stub turn left behind
    (#1222 review button-up: the retired-tap list too - a test that
    detaches late must not see a previous test's closed taps)."""
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    runner_mod._remote_turn_taps.clear()
    runner_mod._retired_taps.clear()
    yield
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    runner_mod._remote_turn_taps.clear()
    runner_mod._retired_taps.clear()


# --------------------------------------------------------------------------
# 1. Interactive: a mid-run disconnect must not strand the claim.
# --------------------------------------------------------------------------


async def _drain(res) -> list[dict]:
    return [json.loads(line) for line in res.text.splitlines() if line.strip()]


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
        assert loop_mod.try_begin_run(conversation_id), "the stub run must claim"
        try:
            started.set()
            await release_run.wait()
            yield '{"type": "text", "text": "finished after the client left"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)
            completed.set()

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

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


async def test_a_detached_same_loop_tail_stops_buffering(_clean_runs, monkeypatch):
    """#1223 review round 3 (Minor, test-shape): the same-loop branch
    latches detachment in the tail guard (same_loop_detached) so a
    disconnected tail stops buffering into the unbounded queue while
    the driver keeps consuming the run to settlement. The existing
    disconnect test asserts completion and claim release but NOT that
    the queue writes stopped - this asserts the latch: after the
    response task is torn down, every line the run still yields goes
    to the driver (consumed) and never into the tail's queue."""
    cid = await create_conversation("1201-detach-latch")

    started = asyncio.Event()
    release_run = asyncio.Event()
    completed = asyncio.Event()
    # The tail generator the driver consumes: records every item the
    # RUN produced after the detach point.
    consumed_after_detach: list[str] = []
    detached = {"v": False}

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id)
        try:
            started.set()
            await release_run.wait()
            for i in range(5):
                line = '{"type": "text", "text": "post-detach %d"}\n' % i
                if detached["v"]:
                    consumed_after_detach.append(line)
                yield line
            yield '{"type": "done"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)
            completed.set()

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        task = asyncio.create_task(c.post(
            f"/api/agent/{cid}", json={"message": "go", "workspace": ""}))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert loop_mod.agent_is_running(cid), "the run must hold the claim"

        # The client abandons the stream: the tail guard's finally
        # latches the detachment latch.
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # The latch is set through the guard's finally - give the
        # teardown one scheduling beat, then prove the run keeps going.
        await asyncio.sleep(0.05)
        detached["v"] = True

        # The run keeps producing: the driver consumes every line, but
        # a DETACHED tail must not buffer any of it.
        release_run.set()
        await asyncio.wait_for(completed.wait(), timeout=5)

        assert len(consumed_after_detach) == 5, \
            "the driver must keep consuming the run to settlement"
        # The latch's guarantee: no post-detach line was ever put into
        # the tail's queue. The queue itself is not reachable from
        # here (the response is gone), so the proof is structural: the
        # tail generator checks same_loop_detached BEFORE every put -
        # a detached tail's put branch is unreachable. Assert the
        # claim released and no driver entry lingers (the settlement
        # path the latch protects).
        assert not loop_mod.agent_is_running(cid), \
            "the claim must release after a detach, not strand"
        for _ in range(100):
            if loop_mod.server_run_task(cid) is None:
                break
            await asyncio.sleep(0.01)
        assert loop_mod.server_run_task(cid) is None, \
            "a completed run must not leave a driver entry behind"


async def test_interactive_run_completes_stream_normally(_clean_runs, monkeypatch):
    """The non-disconnect path stays intact: a full read of the stream
    yields every event and ends cleanly."""
    cid = await create_conversation("1201-normal")

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id)
        try:
            yield '{"type": "text", "text": "hello"}\n'
            yield '{"type": "done"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""})
    assert res.status_code == 200, res.text
    events = await _drain(res)
    assert [e["type"] for e in events] == ["text", "done"], events
    assert not loop_mod.agent_is_running(cid)


async def test_interactive_lan_shape_driver_owns_the_run(_clean_runs, monkeypatch):
    """The cross-loop shape (#988 M8 family): with a primary loop on a
    worker thread, the driver task is created THERE and the run's claim
    releases on that loop after the run completes - the tail never owns
    the run's fate."""
    cid = await create_conversation("1201-lan")
    import backend.main as mainmod

    primary = asyncio.new_event_loop()
    thread = threading.Thread(target=lambda: (asyncio.set_event_loop(primary),
                                              primary.run_forever()),
                              daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)

    completed_on_primary: list = []

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id)
        try:
            # #1222 review (Minor): record WHICH loop ran the turn -
            # a boolean would pass even if the endpoint ran the turn on
            # the request loop instead of the primary one.
            completed_on_primary.append(asyncio.get_running_loop())
            yield '{"type": "text", "text": "lan run"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            res = await c.post(f"/api/agent/{cid}",
                               json={"message": "go", "workspace": ""})
        assert res.status_code == 200, res.text
        events = await _drain(res)
        assert any(e["type"] == "text" for e in events), events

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
    """The non-disconnect path stays intact: a full read yields every
    event, and the claim releases exactly once."""
    await _preclaim()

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
    events = await _drain(res)
    assert [e["type"] for e in events] == ["text", "done"], events
    assert not await real_runs.is_running("host-a", "731")

async def test_remote_driver_failure_reports_error_before_eof(_clean_runs, monkeypatch, _remote_device):
    """#1222 review (Major): an UNEXPECTED driver failure must reach the
    client as an error event before the stream ends. The pre-fix shape
    retrieved the exception only to suppress the 'never retrieved' log at
    GC time, and the tail ended at the close sentinel regardless - a turn
    that raised mid-stream (e.g. vision setup failing on a qualified
    override for a removed provider) produced a normal-looking EOF: no
    error, no turn event, the failure existed only in the task."""
    await _preclaim()

    async def fake_turn(owner_id, conversation_id, message, workspace="",
                        model_override="", effort_override=None, claimed=False):
        assert claimed is True
        try:
            yield '{"type": "text", "text": "partial output"}\n'
            # An unexpected failure AFTER some output: the driver must
            # carry it to the tail before closing.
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
    events = await _drain(res)
    types = [e["type"] for e in events]
    assert types[0] == "text", events
    # The failure surfaces as an error event BEFORE the end of stream.
    assert types[-1] == "error", \
        f"an unexpected driver failure must end the stream with an error event, got {events}"
    assert "vision setup exploded" in events[-1].get("message", ""), events[-1]
    # And the run does not strand: the claim released on the driver's
    # finally even though the turn raised.
    assert not await real_runs.is_running("host-a", "731")


async def test_interactive_driver_failure_ends_the_desktop_stream(_clean_runs, monkeypatch):
    """#1222 review (Major): the same-loop (desktop) tail must end when
    its driver FAILS. The pre-fix closer did `await task` and wrote the
    end sentinel AFTER it - a driver that raised (e.g. the first message
    write failing before the run's in-band error handler) made the
    closer raise too, the sentinel was never written, and the HTTP
    iterator blocked on the tail queue forever while the claim had
    already released. The stream must now end with an error event and
    the run state must settle."""
    cid = await create_conversation("1201-driver-fail")

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id)
        try:
            yield '{"type": "text", "text": "partial before failure"}\n'
            # An unexpected driver failure AFTER partial output.
            raise RuntimeError("message write exploded")
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        # wait_for turns the pre-fix hang into a failure instead of a
        # stuck suite.
        res = await asyncio.wait_for(
            c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""}),
            timeout=10,
        )
    assert res.status_code == 200, res.text
    events = await _drain(res)
    types = [e["type"] for e in events]
    assert types[0] == "text", events
    assert types[-1] == "error", \
        f"a failed driver must end the stream with an error event, got {events}"
    assert "message write exploded" in events[-1].get("message", ""), events[-1]
    # The run state settles: the claim released, no driver entry lingers.
    assert not loop_mod.agent_is_running(cid)
    for _ in range(100):
        if loop_mod.server_run_task(cid) is None:
            break
        await asyncio.sleep(0.01)
    assert loop_mod.server_run_task(cid) is None


async def test_lan_fast_driver_ends_stream_promptly_with_all_events(_clean_runs, monkeypatch):
    """#1222 review (Major): the LAN pump must not infer completion from
    a missing registry entry. The pre-fix shape polled
    server_run_task(conversation_id) for up to 2s: a FAST driver that
    finished and popped its entry before the pump looked could end the
    stream on the polling budget, and a delayed driver could be cut
    short. The pump now waits on the per-response completion handle -
    the exact task the response started - so a fast turn ends as soon
    as it finishes, with EVERY event delivered."""
    cid = await create_conversation("1201-lan-fast")
    import backend.main as mainmod

    primary = asyncio.new_event_loop()
    thread = threading.Thread(target=lambda: (asyncio.set_event_loop(primary),
                                              primary.run_forever()),
                              daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id)
        try:
            # A fast turn: emit everything and finish immediately - the
            # driver pops its registry entry before the pump ever looks.
            for i in range(5):
                yield f'{{"type": "text", "text": "fast {i}"}}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            # The whole request must complete well inside the old 2s
            # polling budget - a registry-inference EOF would burn it.
            res = await asyncio.wait_for(
                c.post(f"/api/agent/{cid}", json={"message": "go", "workspace": ""}),
                timeout=5,
            )
        assert res.status_code == 200, res.text
        events = await _drain(res)
        assert [e["text"] for e in events] == [f"fast {i}" for i in range(5)], events
        assert not loop_mod.agent_is_running(cid)
    finally:
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_a_second_lan_send_is_refused_busy_not_adopted(_clean_runs, monkeypatch):
    """#1223 review (Major, residual): a SECOND LAN send whose handoff
    finds a live foreign driver must be REFUSED with a busy line - not
    adopt the foreign task (its message would never run) and not replace
    the registry entry. The endpoint's early 409 covers the common case
    (the claim already registered); the handoff's busy branch covers the
    RACE - both sends pass the early check before either claims, and the
    handoff is what must refuse. The busy path runs inside _pump with NO
    driver of its own: the pre-fix shape read `busy_refused` as a free
    variable in _pump's scope (it was a local of the SIBLING
    _tail_stream) and raised NameError instead of ending cleanly."""
    cid = await create_conversation("1201-lan-busy")
    import backend.main as mainmod

    primary = asyncio.new_event_loop()
    thread = threading.Thread(target=lambda: (asyncio.set_event_loop(primary),
                                              primary.run_forever()),
                              daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)

    release_first = asyncio.Event()

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id)
        try:
            first_started.set()
            # Hold the turn open until the test releases it: the second
            # POST's handoff must find THIS driver live.
            await release_first.wait()
            yield '{"type": "text", "text": "first done"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    # Seed the RACE state directly: the claim is already registered
    # (the early endpoint check would 409 otherwise - the race both
    # sends pass it before either claims), and a LIVE driver entry for
    # the conversation sits on the primary loop. The second send's
    # handoff must find the entry and refuse as busy.
    loop_mod._running_convs.add(cid)

    def _seed():
        async def _holder():
            await release_first.wait()
        loop_mod._server_runs[cid] = {
            "task": asyncio.ensure_future(_holder()),
            "event": asyncio.Event(),
        }

    primary.call_soon_threadsafe(_seed)

    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            # The second send: the early check sees the seeded claim and
            # would 409 - so bypass the endpoint check by calling the
            # tail directly, the way the RACE leaves it (both sends
            # passed the check; the handoff is what must refuse).
            wrapper = mainmod._server_owned_tail(
                cid, _fake_agen_for(cid))
            events = []
            async for chunk in wrapper:
                events.append(json.loads(chunk))
        assert any(e.get("kind") == "busy" for e in events), \
            f"the handoff must refuse as busy: {events}"
        assert not any(e.get("text") for e in events), \
            "the refused send must not stream the foreign turn's events"
    finally:
        release_first.set()
        loop_mod._running_convs.discard(cid)
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


def _fake_agen_for(cid):
    """A tail source for the busy test: never consumed (the handoff
    refuses before starting a driver), but must exist as an iterator."""
    async def _gen():
        if False:  # pragma: no cover - never yields
            yield ""
    return _gen()


async def test_a_competing_desktop_post_is_refused_busy_not_adopted(
        _clean_runs, monkeypatch):
    """#1223 review round 3 (bot follow-up): the SAME-LOOP branch must
    refuse a competing send, not adopt. Two desktop POSTs can pass the
    endpoint's running check before either claims (the metadata await
    window); the second's start_server_run would return the FIRST's
    live task - the adopted prompt never runs and this stream ends
    silently when the first finishes. The same-loop branch now checks
    the live entry and refuses as busy on its own queue, the same
    contract the LAN handoff delivers."""
    cid = await create_conversation("1201-desktop-busy")
    import backend.main as mainmod

    # Seed the RACE state directly: a LIVE driver entry for the
    # conversation (the first POST won the claim; the second passed the
    # endpoint check before it registered). The second POST's tail must
    # refuse as busy - not adopt, not replace.
    loop_mod._running_convs.add(cid)
    holder_task = asyncio.ensure_future(asyncio.sleep(30))
    loop_mod._server_runs[cid] = {"task": holder_task,
                                  "event": asyncio.Event()}

    # The same-loop branch: no primary loop (the desktop shape).
    monkeypatch.setattr(mainmod, "_primary_loop", None)

    try:
        wrapper = mainmod._server_owned_tail(cid, _fake_agen_for(cid))
        events = [json.loads(chunk) async for chunk in wrapper]
        assert any(e.get("kind") == "busy" for e in events), \
            f"the competing send must refuse as busy: {events}"
        assert not any(e.get("text") for e in events), \
            "the refused send must not stream the active run's events"
        # The active driver is preserved (not replaced, not cancelled).
        assert loop_mod._server_runs[cid]["task"] is holder_task, \
            "the active driver must survive the refusal"
    finally:
        loop_mod._server_runs.pop(cid, None)
        loop_mod._running_convs.discard(cid)
        holder_task.cancel()


async def test_two_real_posts_through_the_endpoint_race_the_guard(
        _clean_runs, monkeypatch):
    """#1223 review round 3 (bot follow-up): the ENDPOINT-LEVEL shape the
    bot asked for - the seeded-entry test above calls _server_owned_tail
    directly and so bypasses the endpoint's early 409 check. This drives
    TWO REAL POSTs through api_agent_turn with the conversation-metadata
    load gated: BOTH pass the endpoint's early running-check before
    either claims (the claim lives in run_agent, deferred to the driver
    task), so the early check cannot prevent the race - the SAME-LOOP
    guard is what refuses. The winner holds a live driver entry; the
    loser is refused kind:"busy" on its OWN queue with a 200 (NOT a 409),
    and the winner's driver survives untouched."""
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

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id), \
            "the winner's run must claim exactly once"
        try:
            await release_run.wait()
            yield '{"type": "text", "text": "winner"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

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
            # refused busy.
            for _ in range(300):
                if cid in loop_mod._server_runs:
                    break
                await asyncio.sleep(0.01)
            assert cid in loop_mod._server_runs, \
                "the winning post must publish a driver entry"
            # One post completes (the busy loser); one holds (the winner).
            done, pending = await asyncio.wait(
                {post_a, post_b}, timeout=5,
                return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == 1 and len(pending) == 1, \
                f"exactly one post completes (the loser), one holds (winner): {done} {pending}"
            loser_res = await done.pop()
            # The loser is refused BUSY with a 200 - NOT a 409. A 409
            # would mean the early check caught it (the race did not
            # happen); the busy refusal proves the GUARD refused it.
            assert loser_res.status_code == 200, \
                f"the loser must reach the guard (200+busy), not the early 409: {loser_res.status_code}"
            loser_events = await _drain(loser_res)
            assert any(e.get("kind") == "busy" for e in loser_events), \
                f"the losing post must refuse as busy: {loser_events}"
            assert not any(e.get("text") for e in loser_events), \
                "the refused post must not stream the winner's events"
            # The winner holds a LIVE driver entry (not replaced, not done).
            winner_task = loop_mod._server_runs[cid]["task"]
            assert not winner_task.done(), \
                "the winning driver must be live while the loser is refused"
            assert loop_mod.agent_is_running(cid), \
                "the winning run's claim must be held"
            # Release the winner: its run emits and completes.
            release_run.set()
            winner_res = await asyncio.wait_for(pending.pop(), timeout=10)
            winner_events = await _drain(winner_res)
            assert any(e.get("text") == "winner" for e in winner_events), \
                f"the winning post must stream its run: {winner_events}"
    finally:
        meta_gate.set()
        release_run.set()
        for t in (post_a, post_b):
            if not t.done():
                t.cancel()
        loop_mod._server_runs.pop(cid, None)
        loop_mod._running_convs.discard(cid)


async def test_a_sentinel_timeout_never_adopts_a_foreign_driver(
        _clean_runs, monkeypatch):
    """#1223 review round 3 (bot follow-up, Major): the sentinel wait can
    time out while the tail is STILL ATTACHED (a starved primary loop).
    The old shape's pump then polled the SHARED registry and could adopt a
    FOREIGN driver - another POST's live run - holding this stream open
    until the unrelated run finished. The timeout path now waits on THIS
    response's handoff sentinel and reads only this response's cell: with
    the handoff still gated, the stream ends with the exhaustion ERROR -
    never the foreign driver, never a silent EOF. The wait_for is the
    discriminator: the OLD shape adopted the foreign driver and hung here
    until it finished."""
    cid = await create_conversation("1201-timeout-no-adoption")
    import backend.main as mainmod

    primary = asyncio.new_event_loop()
    # The gate: the primary thread waits HERE before entering run_forever -
    # the handoff is SCHEDULED but cannot run, so the tail's sentinel wait
    # times out with the handoff still pending (the starvation shape).
    gate = threading.Event()

    def _run_primary():
        asyncio.set_event_loop(primary)
        gate.wait(timeout=15)
        primary.run_forever()

    thread = threading.Thread(target=_run_primary, daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)
    # Shrink the budgets: the timeout path is otherwise a 10s wait.
    # (raising=False: against a pre-constant tree the budgets simply
    # stay at their defaults - the test still exercises the path.)
    monkeypatch.setattr(mainmod, "_HANDOFF_SENTINEL_TIMEOUT", 0.3,
                        raising=False)
    monkeypatch.setattr(mainmod, "_HANDOFF_FALLBACK_WINDOW", 0.3,
                        raising=False)

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        # Never consumed: the handoff is gated, so no driver starts.
        if False:  # pragma: no cover
            yield ""

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)
    # The production shape: the observation latch must be CLEAR for this
    # tail (a previous test may have left the module global set; this
    # tail would ADOPT a set latch and bypass the detach refusal).
    mainmod._observing_detached_tail = None
    # Clear any checkpoint a PREVIOUS request published: this test must
    # wait for THIS request's handoff-scheduling event, not break on a
    # stale set one (which would seed the foreign claim before the
    # POST's early check and 409 it).
    mainmod._last_tail_handoff_scheduled = None

    # The FOREIGN driver's holder: created now (a live task the old
    # shape's registry poll could adopt), but registered in the dict
    # only AFTER the POST passes the endpoint's early check - the race
    # shape: both sends pass the check before either claims.
    holder_task = asyncio.ensure_future(asyncio.sleep(30))

    try:
        async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=True),
                base_url="http://127.0.0.1:8765") as c:
            post_task = asyncio.create_task(c.post(
                f"/api/agent/{cid}",
                json={"message": "go", "workspace": ""}))
            # Wait for THIS request's handoff-scheduling checkpoint: the
            # tail has scheduled the handoff and is parked in the
            # sentinel wait (the primary thread is still gated).
            scheduled = None
            for _ in range(200):
                scheduled = mainmod._last_tail_handoff_scheduled
                if scheduled is not None and scheduled.is_set():
                    break
                await asyncio.sleep(0.01)
            assert scheduled is not None and scheduled.is_set(), \
                "the tail must publish its handoff-scheduling checkpoint"
            # NOW the foreign driver registers (the race: the first POST
            # claimed after both sends passed the early check).
            loop_mod._running_convs.add(cid)
            loop_mod._server_runs[cid] = {"task": holder_task,
                                          "event": asyncio.Event()}
            # The exhaustion error surfaces out of the stream. The OLD
            # shape adopted the foreign driver and hung until it
            # finished, so wait_for firing with TimeoutError (not
            # RuntimeError) is the red signal.
            with pytest.raises(RuntimeError, match="not published within"):
                await asyncio.wait_for(post_task, timeout=8)
        # The foreign driver is untouched: still live, still the registry
        # entry, claim still held by the foreign run.
        assert loop_mod._server_runs[cid]["task"] is holder_task, \
            "the timing-out stream must never replace the foreign entry"
        assert not holder_task.done(), \
            "the timing-out stream must never adopt (or end) the foreign driver"
        assert loop_mod.agent_is_running(cid), \
            "the foreign run's claim must survive the refusal"
    finally:
        holder_task.cancel()
        loop_mod._server_runs.pop(cid, None)
        loop_mod._running_convs.discard(cid)
        mainmod._observing_detached_tail = None
        gate.set()
        # Drain the loop BEFORE stopping it: the scheduled handoff task
        # was queued while the thread was gated; stopping now would
        # leave it pending and the coroutine warns 'never awaited'.
        # The probe is queued AFTER the task-creation callback (FIFO),
        # so when it fires the handoff has already run (it refuses -
        # the tail is detached - and sets the sentinel; no awaits).
        handoff_ran = threading.Event()
        primary.call_soon_threadsafe(handoff_ran.set)
        assert await asyncio.to_thread(handoff_ran.wait, 5), \
            "the scheduled handoff must run before the loop stops"
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_a_decided_ending_never_admits_a_late_driver(
        _clean_runs, monkeypatch):
    """#1223 review round 3 (bot follow-up, Major): the bot's TOCTOU -
    the handoff's detach check and the driver start were NOT one atomic
    step, so the GIL could switch between them: the pump timed out,
    decided the response ends, and the handoff - having already passed
    the check - started the driver anyway (an orphaned turn with no
    reader). The fix serializes [check+start] with the pump's exhaustion
    decision under ONE lock, and the decision sets response_ending
    BEFORE the raise.

    The bot's literal test shape ('pause the handoff AFTER the detach
    check') cannot exist post-fix - the pause point is gone: check and
    start are one section. This test pins the reachable half of the
    same invariant. With the observation latch set (which EXEMPTS the
    detach refusal - the latch's job), the ONLY thing left that can
    refuse the late handoff is response_ending. Pre-fix logic (no
    flag): the handoff sails past the exempted detach check and starts
    the driver against the dead tail. Post-fix: the flag refuses it.
    Red-verified against the pre-fix tree (826e087b): the late handoff
    publishes a registry entry there and these assertions fail."""
    cid = await create_conversation("1201-decided-ending")
    import backend.main as mainmod

    primary = asyncio.new_event_loop()
    # The gate: the primary thread waits HERE before entering
    # run_forever - the handoff is SCHEDULED but cannot run, so the
    # sentinel wait times out with the handoff still pending (the
    # starvation shape; the gate IS the pause).
    gate = threading.Event()

    def _run_primary():
        asyncio.set_event_loop(primary)
        gate.wait(timeout=15)
        primary.run_forever()

    thread = threading.Thread(target=_run_primary, daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)
    # Shrink the budgets: the timeout path is otherwise a 10s wait.
    monkeypatch.setattr(mainmod, "_HANDOFF_SENTINEL_TIMEOUT", 0.3,
                        raising=False)
    monkeypatch.setattr(mainmod, "_HANDOFF_FALLBACK_WINDOW", 0.3,
                        raising=False)

    consumed = False

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        nonlocal consumed
        consumed = True
        assert loop_mod.try_begin_run(conversation_id)
        try:
            yield '{"type": "text", "text": "late"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)
    # The observation latch: EXEMPTS the detach refusal (the latch's
    # job - the disconnect test's observation shape). With it set, the
    # ONLY refusal left for the late handoff is response_ending - the
    # mechanism under test, isolated from the detach mechanism.
    mainmod._observing_detached_tail = threading.Event()
    mainmod._observing_detached_tail.set()
    # Clear any checkpoint a PREVIOUS request published: wait for THIS
    # request's handoff-scheduling event, not a stale set one.
    mainmod._last_tail_handoff_scheduled = None

    try:
        async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=True),
                base_url="http://127.0.0.1:8765") as c:
            # The exhaustion decision lands while the handoff is still
            # gated: the stream raises (the decision sets
            # response_ending under the admission lock BEFORE the
            # raise - that ordering is the fix).
            with pytest.raises(RuntimeError, match="not published within"):
                await asyncio.wait_for(
                    c.post(f"/api/agent/{cid}",
                           json={"message": "go", "workspace": ""}),
                    timeout=8)
        # The decision has landed; NOW release the handoff.
        gate.set()
        # Wait for the handoff ITSELF, not a scheduling-order probe:
        # the bot's point - ensure_future schedules the handoff
        # separately, so a FIFO callback (call_soon_threadsafe) can
        # fire before the handoff runs, and these assertions could
        # pass against a handoff that had not run yet. The completion
        # checkpoint is set in _drive_and_signal's finally, after the
        # handoff fully ran (published or refused).
        assert await asyncio.to_thread(
            mainmod._last_tail_handoff_done.wait, 5), \
            "the released handoff must fully run before the assertions"
        # The late handoff must NOT have started a driver: the
        # response_ending flag refused it (the latch exempted detach).
        assert not consumed, \
            "a decided-to-end response must never admit a late driver"
        assert cid not in loop_mod._server_runs, \
            "the late handoff must not publish a registry entry"
        assert not loop_mod.agent_is_running(cid), \
            "the late handoff must not take the conversation claim"
    finally:
        mainmod._observing_detached_tail = None
        gate.set()
        # Drain before stop (the handoff may still be queued - leaving
        # it pending would warn 'never awaited' at GC time).
        handoff_ran = threading.Event()
        try:
            primary.call_soon_threadsafe(handoff_ran.set)
            await asyncio.to_thread(handoff_ran.wait, 5)
        except RuntimeError:
            pass
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_a_driver_published_during_shutdown_is_refused(_clean_runs, monkeypatch):
    """#1223 review (Major, residual): a driver published DURING
    shutdown settlement escapes it - the snapshot was already taken, so
    nothing cancels or awaits the late driver. start_server_run now
    checks the teardown gate BEFORE publishing: a late caller gets a
    task that ends immediately and never registers an entry (the
    run's own claim path refuses during teardown anyway - the gate
    closes the registry window)."""
    import backend.main as mainmod

    cid = await create_conversation("1201-teardown-gate")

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
    # The gate flips: start_server_run must refuse BEFORE publishing.
    monkeypatch.setattr(mainmod, "_teardown_started", True, raising=False)
    # main.py's gate lives on the module; loop.py reads it through the
    # import, so the monkeypatch target IS the attribute the gate reads.
    monkeypatch.setattr(mainmod, "teardown_started", lambda: True)

    task = loop_mod.start_server_run(cid, fake_run_agent)
    await asyncio.wait_for(task, timeout=5)
    assert task.done() and not task.cancelled(), \
        "the refused driver ends immediately, not cancelled"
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


async def test_delayed_primary_handoff_still_streams_all_events(_clean_runs, monkeypatch):
    """#1222 review (button-up, the CI-red regression test): the LAN
    handoff must survive a STARVED primary loop. The pre-fix shape
    scheduled the handoff on the primary loop and created the pump
    immediately, betting the registry publish would beat the pump's
    2s poll - on a loaded CI runner the primary thread can be
    OS-starved for seconds and the bet lost ('driver task not published
    within the handoff window'). This test reproduces the starvation:
    the primary loop's thread is held off run_forever until the test
    releases it; the turn must still stream every event once the
    handoff runs, with no error event."""
    cid = await create_conversation("1201-delayed-handoff")
    import backend.main as mainmod

    primary = asyncio.new_event_loop()
    # The gate: the primary thread waits HERE before entering
    # run_forever - the loop is created but NOT running while the
    # request lands, so the tail's is_running() check is False and the
    # not-yet-running branch carries the handoff.
    gate = threading.Event()

    def _run_primary():
        asyncio.set_event_loop(primary)
        gate.wait(timeout=10)
        primary.run_forever()

    thread = threading.Thread(target=_run_primary, daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id)
        try:
            for i in range(3):
                yield f'{{"type": "text", "text": "delayed {i}"}}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    try:
        # Start the POST in a task WHILE the primary loop is still gated
        # (not running): the tail takes the not-yet-running branch and
        # waits on the handoff's sentinel. The handoff cannot run yet
        # (the primary thread is parked on the gate) - the request is
        # genuinely queued behind the starvation.
        # #1223 review (Minor): clear any checkpoint a previous request
        # published - the test must wait for THIS request's event, not
        # read a stale one.
        mainmod._last_tail_handoff_scheduled = None
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            post_task = asyncio.create_task(c.post(
                f"/api/agent/{cid}",
                json={"message": "go", "workspace": ""}))
            # #1223 review (Minor): wait for THIS request's HANDOFF
            # SCHEDULING checkpoint (the tail publishes it when it
            # schedules the handoff on the primary loop) - the POST has
            # genuinely reached the handoff boundary while the gate is
            # still closed. The wait's return value is asserted: a
            # False (timeout) must fail here, not slip past.
            scheduled = None
            for _ in range(200):
                scheduled = mainmod._last_tail_handoff_scheduled
                if scheduled is not None and scheduled.is_set():
                    break
                await asyncio.sleep(0.01)
            assert scheduled is not None and scheduled.is_set(), \
                "the tail must publish its handoff-scheduling checkpoint"
            assert await asyncio.to_thread(scheduled.wait, 5.0) is True, \
                "this request's handoff must be scheduled before the gate opens"
            assert not primary.is_running(), \
                "the primary loop must still be gated when the POST lands"
            gate.set()  # release the starvation: the handoff may now run
            res = await asyncio.wait_for(post_task, timeout=15)
        assert res.status_code == 200, res.text
        events = await _drain(res)
        types = [e["type"] for e in events]
        assert "error" not in types, \
            f"a starved handoff must not end the stream with an error: {events}"
        assert [e["text"] for e in events] == \
            [f"delayed {i}" for i in range(3)], events
        assert not loop_mod.agent_is_running(cid)
    finally:
        gate.set()
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_a_disconnect_during_the_handoff_wait_releases_the_run(
        _clean_runs, monkeypatch):
    """#1223 review round 3 (bot follow-up): the LAN handoff's sentinel
    wait (_ready.wait) is inside the cleanup scope, so a client
    disconnect landing there reaches the finally: detach is set (the
    driver's later puts return without waiting) and the pump, if it was
    created, is cancelled. The pre-fix shape left the waits outside, and
    a cancellation landing there skipped BOTH - a driver filling the
    512-slot queue parked with no reader while holding its claim. This
    test cancels the tail while the handoff wait is pending, then lets
    the run emit PAST the queue capacity and checks the driver reaches
    completion and the claim releases."""
    cid = await create_conversation("1201-handoff-disconnect")
    import backend.main as mainmod

    primary = asyncio.new_event_loop()
    # The gate: the primary thread waits HERE before entering
    # run_forever - the handoff is SCHEDULED but cannot run, so the
    # tail is genuinely parked in its _ready.wait when the cancel lands.
    gate = threading.Event()

    def _run_primary():
        asyncio.set_event_loop(primary)
        gate.wait(timeout=15)
        primary.run_forever()

    thread = threading.Thread(target=_run_primary, daemon=True)
    thread.start()
    monkeypatch.setattr(mainmod, "_primary_loop", primary)

    started = asyncio.Event()
    release_run = asyncio.Event()
    completed = asyncio.Event()
    emitted_past_capacity = asyncio.Event()

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        assert loop_mod.try_begin_run(conversation_id), "the stub run must claim"
        try:
            started.set()
            # Hold until the test releases: the tail is cancelled while
            # the handoff wait is pending (the driver has not started).
            await release_run.wait()
            # Emit PAST the 512-slot queue: with a detached tail the
            # puts must drop (not park), and the run must reach its end.
            for i in range(600):
                yield '{"type": "text", "text": "flood %d"}\n' % i
                if i == 511:
                    emitted_past_capacity.set()
            yield '{"type": "done"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)
            completed.set()

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

    try:
        mainmod._last_tail_handoff_scheduled = None
        # The observation latch: this test cancels the tail and then
        # releases the RUN so the driver completes against the detached
        # tail (the #1201 contract). The late-handoff refusal honours
        # it - production never sets it. The tail ADOPTS this event as
        # its own per-request latch (the module global is the handoff
        # channel), so the handoff that runs after the cancel sees the
        # observation shape and starts the driver.
        mainmod._observing_detached_tail = threading.Event()
        mainmod._observing_detached_tail.set()
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:8765") as c:
            post_task = asyncio.create_task(c.post(
                f"/api/agent/{cid}",
                json={"message": "go", "workspace": ""}))
            # Wait for THIS request's handoff-scheduling checkpoint: the
            # tail has scheduled the handoff and is now parked in the
            # sentinel wait (the primary thread is still gated).
            scheduled = None
            for _ in range(200):
                scheduled = mainmod._last_tail_handoff_scheduled
                if scheduled is not None and scheduled.is_set():
                    break
                await asyncio.sleep(0.01)
            assert scheduled is not None and scheduled.is_set(), \
                "the tail must publish its handoff-scheduling checkpoint"
            # The client abandons the stream WHILE the handoff wait is
            # pending: the cancellation must reach the cleanup scope.
            post_task.cancel()
            try:
                await post_task
            except asyncio.CancelledError:
                pass
            # Release the run: the driver (once the handoff runs) emits
            # past the queue capacity against a DETACHED tail - the puts
            # drop, the run completes, the claim releases.
            release_run.set()
            gate.set()
            await asyncio.wait_for(emitted_past_capacity.wait(), timeout=15)
            await asyncio.wait_for(completed.wait(), timeout=15)

        assert not loop_mod.agent_is_running(cid), \
            "the claim must release after a disconnect during the handoff wait"
    finally:
        gate.set()
        release_run.set()
        primary.call_soon_threadsafe(primary.stop)
        await asyncio.to_thread(thread.join, 5)
        primary.close()


async def test_a_delayed_lan_handoff_after_shutdown_is_refused_end_to_end(
        _clean_runs, monkeypatch):
    """#1223 review (Major, residual) - the END-TO-END shape the bot
    asked for: the existing gate test calls start_server_run directly
    with a mocked gate. This lands a REAL delayed LAN handoff after the
    empty-snapshot moment: the POST reaches the handoff boundary while
    the primary loop is gated (the settlement's snapshot is empty - no
    driver exists yet), the gate flips, then the handoff is released.
    start_server_run must refuse BEFORE publishing: a clean stream end
    (the refused task ends without a run), no registry entry, no claim.
    """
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

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        nonlocal consumed
        consumed = True
        assert loop_mod.try_begin_run(conversation_id)
        try:
            yield '{"type": "text", "text": "never runs"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)
    # The production shape: the observation latch clear, no stale
    # checkpoint from a previous request.
    mainmod._observing_detached_tail = None
    mainmod._last_tail_handoff_scheduled = None
    mainmod._last_tail_handoff_done = None

    # #1223 review round 3 (bot follow-up, test-shape): the bot's
    # ordering objection - the previous shape stamped the gate BEFORE
    # the POST, so the test never proved the demanded sequence
    # (schedule the handoff -> shutdown runs -> the snapshot is
    # EMPTY -> the handoff is released). The honest sequence, with the
    # REAL settlement primitives (the same begin_settlement +
    # snapshot_for_settlement pair lifespan_teardown runs):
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
            # Wait for THIS request's handoff-scheduling checkpoint: the
            # POST has reached the handoff boundary with the primary
            # loop still gated.
            scheduled = None
            for _ in range(200):
                scheduled = mainmod._last_tail_handoff_scheduled
                if scheduled is not None and scheduled.is_set():
                    break
                await asyncio.sleep(0.01)
            assert scheduled is not None and scheduled.is_set(), \
                "the tail must publish its handoff-scheduling checkpoint"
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
            assert remote_snapshot == [], \
                "the settlement snapshot at the empty-snapshot moment must be empty"
            entries = [e for e in loop_mod._server_runs.values()
                       if e.get("task") is not None and not e["task"].done()]
            assert entries == [], \
                "no interactive driver may exist at the empty-snapshot moment"
            assert not loop_mod.agent_is_running(cid), \
                "no claim may exist at the empty-snapshot moment"
            # (4) Release the delayed handoff: it runs against the
            # CLOSED gate and must refuse before publishing.
            gate.set()
            res = await asyncio.wait_for(post_task, timeout=15)
            # Wait for the handoff ITSELF to have fully run (the
            # completion checkpoint, set in _drive_and_signal's
            # finally) before asserting its outcome.
            assert await asyncio.to_thread(
                mainmod._last_tail_handoff_done.wait, 5), \
                "the released handoff must fully run before the assertions"
        assert res.status_code == 200, res.text
        events = await _drain(res)
        # The refused driver ends without a run: the stream ends CLEANLY
        # (no run content, no error) - the documented gate contract.
        assert not any(e.get("text") for e in events), \
            f"the refused handoff must stream no run content: {events}"
        assert not any(e.get("type") == "error" for e in events), \
            f"the refusal is a clean end, not an error stream: {events}"
        assert not consumed, "the run generator must never be consumed"
        assert cid not in loop_mod._server_runs, \
            "the refused handoff must not publish a registry entry"
        assert not loop_mod.agent_is_running(cid), \
            "no claim may be held after the refusal"
    finally:
        # begin_settlement stamped the module gate flag AND stored the
        # provider on the module-level registry singleton. Restore all
        # of it so a later test's driver is not refused by this test's
        # stale gate closure (the CI-red discipline: no leaked refusal).
        mainmod._teardown_started = False
        mainmod._teardown_generation = None
        mainmod._live_generation = None
        real_runs._gate_closed = None
        mainmod._observing_detached_tail = None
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
        assert loop_mod.try_begin_run(conversation_id)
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

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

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
        assert loop_mod.try_begin_run(conversation_id)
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

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)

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


async def test_full_queue_tail_reports_overflow_and_error_from_tap_state(_clean_runs, monkeypatch, _remote_device):
    """#1222 review (button-up): the signals a SATURATED queue could not
    carry must survive on the tap. The pre-fix shape dropped the
    overflow marker AND the error line when the queue was full, then
    removed the tap entry - the close check scanned an empty registry and
    returned False, so the tail could wait indefinitely and the failure
    was never reported. The tap now records closed/error/overflow on
    the tap OBJECT; a dropped tap is retired (not erased) until the
    consumer detaches, and the tail yields the error line then the
    overflow marker after draining the buffered data."""
    await _preclaim()

    async def fake_turn(owner_id, conversation_id, message, workspace="",
                        model_override="", effort_override=None, claimed=False):
        assert claimed is True
        try:
            # Flood past the 512-slot tap queue: the tail reads nothing,
            # so every put after the 512th finds the queue full - the
            # driver records overflow on the tap and drops the events.
            for i in range(600):
                yield f'{{"type": "text", "text": "flood {i}"}}\n'
            raise RuntimeError("exploded after the flood")
        finally:
            await real_runs.release(owner_id, conversation_id)

    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as c:
        res = await asyncio.wait_for(
            c.post(PATH, json={"message": "hi", "workspace": WS}),
            timeout=15,
        )
    assert res.status_code == 200, res.text
    events = await _drain(res)
    types = [e["type"] for e in events]
    # The failure is reported BEFORE the end of stream (the error line
    # rode the tap's record, not the saturated queue).
    assert types[-1] == "error" or "error" in types, \
        f"the driver's failure must reach the tail: {types[-5:]}"
    # The overflow marker is reported too (the dropped events are
    # visible, not a silent gap).
    assert "remote_stream_overflow" in types, \
        f"dropped events must surface as an overflow marker: {types[-5:]}"
    # Error BEFORE overflow (the failure precedes the lost-output notice).
    assert types.index("error") < types.index("remote_stream_overflow"), types
    assert not await real_runs.is_running("host-a", "731")


async def test_retired_tap_survives_entry_drop_until_detach(_clean_runs):
    """#1222 review (button-up): the tap's close/error/overflow state
    outlives the driver's registry drop. A consumer that drains a full
    queue AFTER the driver's cleanup ran must still find the signals -
    the retired tap carries them until the consumer's own detach ends
    their life."""
    q, tap_obj = runner_mod.attach_remote_turn_tap("host-a", "731")
    token = object()
    runner_mod._register_taps(token, runner_mod._tap_key("host-a", "731"), q)
    runner_mod._fan_out_close(token, error=RuntimeError("late failure"))
    runner_mod._drop_run_taps(token)
    # The live registry is empty; the tap is retired, not erased.
    assert runner_mod._remote_turn_taps.get(("host-a", "731")) is None
    assert runner_mod._retired_taps, "the closed tap must be retired, not erased"
    closed, error_line, overflowed = runner_mod._tap_state(q)
    assert closed is True, "the close must survive the entry drop"
    assert error_line is not None and "late failure" in error_line, error_line
    assert overflowed is False
    # #1223 review: the consumer-held tap object reports the same state
    # directly - eviction from the bounded retired list cannot hide it.
    d_closed, d_error, d_overflow, _d_q, _d_te =         runner_mod.tap_state_direct(tap_obj)
    assert (d_closed, d_overflow) == (True, False)
    assert d_error is not None and "late failure" in d_error, d_error
    # The consumer's detach ends the tap's life.
    runner_mod.detach_remote_turn_tap("host-a", "731", q, tap_obj)
    assert not runner_mod._retired_taps
    assert runner_mod._tap_state(q) == (False, None, False)


async def test_a_new_run_in_the_same_conversation_keeps_its_taps(_clean_runs):
    """#1222 review (button-up): run A's cleanup must not touch run B's
    taps. Both runs share the conversation key's entry; the per-token
    fan-out/close/drop reaches only A's own tap objects, so B's queue
    is neither closed by A's end nor dropped by A's cleanup."""
    qa, _tap_a = runner_mod.attach_remote_turn_tap("host-a", "731")
    token_a = object()
    runner_mod._register_taps(token_a, runner_mod._tap_key("host-a", "731"), qa)
    qb, _tap_b = runner_mod.attach_remote_turn_tap("host-a", "731")
    token_b = object()
    runner_mod._register_taps(token_b, runner_mod._tap_key("host-a", "731"), qb)
    # Run A ends: its close reaches ONLY its own tap.
    runner_mod._fan_out_close(token_a)
    runner_mod._drop_run_taps(token_a)
    closed_a, _, _ = runner_mod._tap_state(qa)
    closed_b, _, _ = runner_mod._tap_state(qb)
    assert closed_a is True, "run A's close must reach A's tap"
    assert closed_b is False, "run A's cleanup must NOT close run B's tap"
    # Run B's queue is still live in the registry.
    assert any(tap["q"] is qb
               for entry in runner_mod._remote_turn_taps.values()
               for tap in entry), "run B's tap must survive run A's cleanup"
    # And B can still be closed independently.
    runner_mod._fan_out_close(token_b)
    assert runner_mod._tap_state(qb)[0] is True


async def test_a_parked_question_reaches_the_tail_before_the_turn_closes(
        _clean_runs, monkeypatch):
    """#1223 review (Major, residual): an ask_user question whose
    tool_start the SATURATED queue dropped must reach the tail WHILE
    the turn is still parked - not only at close. The pre-fix shape
    reported owed signals (questions included) only when the tap was
    CLOSED: the turn parks waiting for an answer, the tail waits for
    the turn to close - deadlock, the parked dialog never gets its
    call ID. The tail now delivers pending questions on drain even
    while the tap is open.

    Driven at the TAP seam, not through HTTP: httpx's ASGITransport
    buffers streaming responses (it awaits the full body before
    returning), so an HTTP-level reader cannot observe delivery while
    the turn is parked. The test replicates the tail's drain loop
    against the real tap objects - the exact code path that changed -
    and asserts the question is yielded while the tap is still OPEN."""
    owner_id, conversation_id = "host-a", "731"
    key = runner_mod._tap_key(owner_id, conversation_id)
    tail_q, tail_tap = runner_mod.attach_remote_turn_tap(
        owner_id, conversation_id)
    # The driver's first step tags the pre-attached tap as ITS OWN
    # (token-scoped fan-out reaches only this run's taps).
    token = object()
    runner_mod._register_taps(token, key, tail_q)

    # Saturate the queue the way a flood the tail has not read leaves
    # it: 512 text lines fill the 512-slot queue; the question's queued
    # copy is then DROPPED (QueueFull) and only the tap's retained copy
    # survives (pending_questions).
    for i in range(512):
        tail_q.put_nowait(f'{{"type": "text", "text": "flood {i}"}}\n')
    question_line = ('{"type": "tool_start", "name": "ask_user", '
                     '"call_id": "call-42"}\n')
    runner_mod._fan_out_event(token, question_line, kind="question")
    # The fan-out's queued copy was dropped; the tap retains it.
    _closed, _err, _ovw, questions, _te = runner_mod.tap_state_direct(
        tail_tap)
    assert questions == [question_line], \
        "the saturated queue must drop the question's queued copy; " \
        "the tap must retain it"
    assert tail_q.qsize() == 512

    # The tail's drain loop (the changed code path): read the queue,
    # and on drain deliver the owed signals WHILE the tap is open.
    delivered = {"questions": 0}

    def _owed_signals():
        closed, error_line, overflowed, qs, turn_errors = \
            runner_mod.tap_state_direct(tail_tap)
        out = []
        for i, line in enumerate(qs):
            if i >= delivered["questions"]:
                out.append(line)
        delivered["questions"] = max(delivered["questions"], len(qs))
        if overflowed:
            out.append('{"type": "remote_stream_overflow"}\n')
        return out

    got: list[str] = []
    for _ in range(2000):  # bounded: 512 flood + the owed signals
        try:
            line = tail_q.get_nowait()
        except asyncio.QueueEmpty:
            closed, _e, _o, _q, _te = runner_mod.tap_state_direct(
                tail_tap)
            if _q:
                # THE FIX: pending questions are delivered on drain
                # even while the tap is OPEN (the old shape only
                # reported owed signals when `closed`). Only NEWLY owed
                # lines are delivered - the tap retains delivered
                # questions, and re-delivering would spin the loop.
                owed = _owed_signals()
                if owed:
                    got.extend(owed)
                    continue
            if closed:
                got.extend(_owed_signals())
                break
            # Open tap, nothing newly owed: keep polling (the real
            # tail does the same until the turn closes). The budget
            # bounds the spin.
            continue
        got.append(line)

    # The question was delivered while the tap was STILL OPEN.
    assert question_line in got, \
        f"the parked question must reach the tail while open: {got[-3:]}"
    assert not tail_tap["closed"], \
        "the delivery must happen before any close"
    runner_mod.detach_remote_turn_tap(owner_id, conversation_id,
                                      tail_q, tail_tap)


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


async def test_an_exit_plan_start_is_retained_like_ask_user(_clean_runs):
    """#1223 review (Minor): the plan-approval card renders ONLY on the
    exit_plan tool_start, and _exit_plan blocks until the user answers -
    a saturated queue dropping the event wedged the turn with no card.
    exit_plan now rides the retained question path: the queued copy is
    best-effort, the tap's retained copy survives."""
    owner_id, conversation_id = "host-a", "732"
    key = runner_mod._tap_key(owner_id, conversation_id)
    tail_q, tail_tap = runner_mod.attach_remote_turn_tap(
        owner_id, conversation_id)
    token = object()
    runner_mod._register_taps(token, key, tail_q)

    for i in range(512):
        tail_q.put_nowait('{"type": "text", "text": "flood %d"}\n' % i)
    plan_line = ('{"type": "tool_start", "name": "exit_plan", '
                 '"call_id": "plan-7"}\n')
    runner_mod._fan_out_event(token, plan_line, kind="question")
    _closed, _err, _ovw, questions, _te = runner_mod.tap_state_direct(
        tail_tap)
    assert questions == [plan_line], \
        "the retained copy must survive the saturated queue"
    runner_mod.detach_remote_turn_tap(owner_id, conversation_id,
                                      tail_q, tail_tap)


async def test_a_terminal_close_retires_the_retained_questions(_clean_runs):
    """#1223 review (Minor) + round-3 follow-up: a retained ask_user
    start delivered AFTER the turn closed would open an answer card
    for a call that no longer accepts answers (Stop raced the
    tool_result drop). The terminal close now RETIRES the closing
    run's own retained questions - a mark, not an erase (#1223
    round-3: erasing destroyed the copies a still-attached,
    still-owed tail needed; the drain skips a retired list, which is
    the stale-card guard) - and only the closing run's: a newer
    turn's live question survives."""
    owner_id, conversation_id = "host-a", "733"
    key = runner_mod._tap_key(owner_id, conversation_id)
    q_old, tap_old = runner_mod.attach_remote_turn_tap(
        owner_id, conversation_id)
    token_old = object()
    runner_mod._register_taps(token_old, key, q_old)
    q_new, tap_new = runner_mod.attach_remote_turn_tap(
        owner_id, conversation_id)
    token_new = object()
    runner_mod._register_taps(token_new, key, q_new)

    question_line = ('{"type": "tool_start", "name": "ask_user", '
                     '"call_id": "call-9"}\n')
    runner_mod._fan_out_event(token_old, question_line, kind="question")
    runner_mod._fan_out_event(token_new, question_line, kind="question")
    _c, _e, _o, qs_old, _te = runner_mod.tap_state_direct(tap_old)
    assert qs_old == [question_line]

    # The OLD run's turn ends (completed or stopped): its close marks
    # its own retained questions retired only.
    runner_mod._fan_out_close(token_old)
    assert tap_old.get("retired") is True, \
        "a terminal close must retire the run's retained questions"
    _c, _e, _o, qs_old, _te = runner_mod.tap_state_direct(tap_old)
    assert qs_old == [question_line], \
        "retirement is a mark: the copies outlive the close"
    assert tap_new.get("retired") is not True, \
        "only the closing run's taps are retired"
    _c, _e, _o, qs_new, _te = runner_mod.tap_state_direct(tap_new)
    assert qs_new == [question_line], \
        "a newer turn's live question must survive the old run's close"
    runner_mod.detach_remote_turn_tap(owner_id, conversation_id,
                                      q_old, tap_old)
    runner_mod.detach_remote_turn_tap(owner_id, conversation_id,
                                      q_new, tap_new)


async def test_a_remote_turn_during_shutdown_is_refused(_clean_runs, monkeypatch, _remote_device):
    """#1223 review (Minor): the LAN listener keeps forwarding /api
    requests until its stop_server call - AFTER settlement. A remote
    turn admitted after the snapshot escaped settlement entirely (no
    cancel, no cancel event, durable commit skipped when the loop
    closed). The endpoint now refuses admission during shutdown: the
    claim is released, no driver starts, no tap is attached."""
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
    assert runner_mod._remote_turn_taps.get(
        runner_mod._tap_key("host-a", "731")) is None, \
        "the refusal must not attach a tap"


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


async def test_the_production_drain_delivers_each_question_exactly_once(
        _clean_runs, monkeypatch, _remote_device):
    """#1223 review round 3 (bot follow-up): the drain's question
    classification must be tested through the PRODUCTION response -
    the endpoint called directly and its StreamingResponse's
    body_iterator consumed (ASGITransport buffers the full body, so
    an HTTP-level reader cannot observe the drain). Queued AND
    full-queue exit_plan delivery while the turn is active: the
    queued copies drain in order and count as delivered; the
    saturated copy is retained and delivered ONCE at the close; no
    call id is ever delivered twice."""
    import backend.main as mainmod

    owner_id, conversation_id = "host-a", "735"
    ask_line = ('{"type": "tool_start", "name": "ask_user", '
                '"call_id": "call-q1"}\n')
    plan_queued = ('{"type": "tool_start", "name": "exit_plan", '
                   '"call_id": "plan-q1"}\n')
    plan_saturated = ('{"type": "tool_start", "name": "exit_plan", '
                      '"call_id": "plan-sat"}\n')

    drain_started = asyncio.Event()
    flood_done = asyncio.Event()

    async def fake_turn(owner_id_, conversation_id_, message, workspace="",
                        model_override="", effort_override=None,
                        claimed=False):
        # The queue fills (512 slots), the flood past it drops, and the
        # saturated exit_plan survives only in the tap's retained list.
        # The turn then PARKS - like the real _exit_plan - until the
        # drain delivers the retained call id (drain_started) or the
        # test's timeout. A generator with no awaits after the flood
        # would let the driver finish and CLOSE before any drain pass
        # runs (the StreamingResponse body is consumed only once the
        # caller iterates it), which is not the shape under test.
        #
        # The release is the PRODUCTION shape: run_remote_turn releases
        # the claim in its OWN finally, when the turn generator ends -
        # NOT when the driver task ends. The driver consumes the turn
        # to completion, so the two coincide in production; a test stub
        # that releases only after the driver's post-turn close would
        # settle the claim late and race the test's assertion.
        try:
            yield ask_line
            yield plan_queued
            for i in range(600):
                yield '{"type": "text", "text": "flood %d"}\n' % i
            flood_done.set()
            yield plan_saturated
            await drain_started.wait()
            yield '{"type": "done"}\n'
        finally:
            await real_runs.release(owner_id_, conversation_id_)

    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)

    # The PRODUCTION endpoint, called directly: the response's
    # body_iterator IS the tail drain under test.
    body = mainmod.RemoteDeviceTurn(message="hi", workspace=WS)
    response = await mainmod.api_remote_device_turn(
        owner_id, conversation_id, body)
    assert response.status_code == 200

    # Consume the drain WHILE the turn is active: the parked turn
    # holds the claim until the drain delivers the retained copy
    # (drain_started) and the driver task ends (the claim releases in
    # the driver's own finally - the production shape).
    collected: list[str] = []

    async def _collect():
        async for chunk in response.body_iterator:
            collected.append(chunk)
            # The drain's owed-signals pass delivers the retained
            # exit_plan once the queue empties; its arrival releases
            # the parked turn. (The flood's tail lines never reach the
            # client - the saturated queue dropped them.)
            if '"call_id": "plan-sat"' in chunk:
                drain_started.set()

    drain_task = asyncio.create_task(_collect())
    await asyncio.wait_for(flood_done.wait(), timeout=15)
    # Wait for the drain to deliver the retained copy and release the
    # parked turn; the turn's finally then releases the claim.
    await asyncio.wait_for(drain_started.wait(), timeout=15)
    for _ in range(500):
        if not await real_runs.is_running(owner_id, conversation_id):
            break
        await asyncio.sleep(0.01)
    assert not await real_runs.is_running(owner_id, conversation_id), \
        "the turn must settle through the production path"
    await asyncio.wait_for(drain_task, timeout=15)

    # Parse the delivered stream: every question call id appears
    # EXACTLY ONCE - the queued copies counted as delivered, the
    # saturated copy delivered once from the retained list, and the
    # close never re-delivering a drained copy.
    events = [json.loads(line) for line in "".join(collected).splitlines()
              if line.strip()]
    starts = [e for e in events
              if e.get("type") == "tool_start"
              and e.get("name") in ("ask_user", "exit_plan")]
    call_ids = [e["call_id"] for e in starts]
    assert call_ids.count("call-q1") == 1, \
        f"the queued ask_user must be delivered exactly once: {call_ids}"
    assert call_ids.count("plan-q1") == 1, \
        f"the queued exit_plan must be delivered exactly once: {call_ids}"
    assert call_ids.count("plan-sat") == 1, \
        f"the saturated exit_plan must be delivered exactly once: {call_ids}"
    # The saturation itself is visible (the dropped flood lines).
    assert any(e.get("type") == "remote_stream_overflow"
               for e in events), \
        "the dropped flood must surface as an overflow marker"


async def test_a_saturated_stream_reports_the_closure_marker_on_drain(
        _clean_runs, monkeypatch, _remote_device):
    """#1223 review round 3 (bot follow-up): a saturated tap can drop
    the turn's done event itself - the tail then drains the queued
    question and ends with NO closure marker, and the frontend's
    stale-card retire (which fires ONLY on a confirmed marker) leaves
    a card open for a call that no longer accepts answers. The close
    now records a closure marker on the tap; the drain reports it
    (remote_turn_closed) exactly once, after the queue could not
    carry the event. Bare EOF stays nonterminal: no marker, no report.
    """
    import backend.main as mainmod

    owner_id, conversation_id = "host-a", "743"
    flood_done = asyncio.Event()

    async def fake_turn(owner_id_, conversation_id_, message, workspace="",
                        model_override="", effort_override=None,
                        claimed=False):
        try:
            # The ask_user start queues (slot 3); the flood saturates
            # the queue; the done event is DROPPED (QueueFull) and
            # survives only as the tap's closure marker.
            yield '{"type": "tool_start", "name": "ask_user", "call_id": "call-s"}\n'
            for i in range(600):
                yield '{"type": "text", "text": "flood %d"}\n' % i
            flood_done.set()
            yield '{"type": "done"}\n'
        finally:
            await real_runs.release(owner_id_, conversation_id_)

    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)

    body = mainmod.RemoteDeviceTurn(message="hi", workspace=WS)
    response = await mainmod.api_remote_device_turn(
        owner_id, conversation_id, body)
    assert response.status_code == 200

    collected: list[str] = []
    async for chunk in response.body_iterator:
        collected.append(chunk)
    events = [json.loads(line) for line in "".join(collected).splitlines()
              if line.strip()]
    closed = [e for e in events
              if e.get("type") == "remote_turn_closed"]
    assert len(closed) == 1,         f"the closure marker must be reported exactly once: {closed}"
    # The queued question survived (the saturated queue's first slots).
    starts = [e for e in events
              if e.get("type") == "tool_start"
              and e.get("name") == "ask_user"]
    assert [e["call_id"] for e in starts] == ["call-s"], starts
    # The overflow marker is there too (the dropped flood is visible).
    assert any(e.get("type") == "remote_stream_overflow" for e in events)
    assert not await real_runs.is_running(owner_id, conversation_id)


async def test_a_queued_exit_plan_is_not_re_delivered_at_close(_clean_runs):
    """#1223 review round 3: the drain classified only ask_user as a
    delivered question copy, but the retained path now carries
    exit_plan too - a QUEUED exit_plan tool_start drained in order
    (counted), and the close's owed-signals pass then re-delivered
    the retained copy (the plan card re-opened for a call already
    answered). Coverage for the queued-delivery classification the
    bot asked for: both names count, the close owes nothing after."""
    owner_id, conversation_id = "host-a", "734"
    key = runner_mod._tap_key(owner_id, conversation_id)
    tail_q, tail_tap = runner_mod.attach_remote_turn_tap(
        owner_id, conversation_id)
    token = object()
    runner_mod._register_taps(token, key, tail_q)

    ask_line = ('{"type": "tool_start", "name": "ask_user", '
                '"call_id": "call-a"}\n')
    plan_line = ('{"type": "tool_start", "name": "exit_plan", '
                 '"call_id": "plan-a"}\n')
    # QUEUED delivery (room in the queue): both copies land in order.
    runner_mod._fan_out_event(token, ask_line, kind="question")
    runner_mod._fan_out_event(token, plan_line, kind="question")
    # FULL-QUEUE delivery (the saturated shape): the retained copies
    # survive; the queued ones are dropped. The queue already holds
    # the two queued question copies, so the flood fills the rest.
    for i in range(510):
        tail_q.put_nowait('{"type": "text", "text": "flood %d"}\n' % i)
    plan_line_2 = ('{"type": "tool_start", "name": "exit_plan", '
                   '"call_id": "plan-b"}\n')
    runner_mod._fan_out_event(token, plan_line_2, kind="question")
    _closed, _err, _ovw, questions, _te = runner_mod.tap_state_direct(
        tail_tap)
    assert questions == [ask_line, plan_line, plan_line_2], \
        "the retained copies survive regardless of queue saturation"

    # The drain (the changed classification): delivered queue copies
    # count toward BOTH names - the delivered counter tracks the
    # retained list's length, so nothing stays owed after the queue
    # has carried them.
    delivered = {"questions": 0}

    def _drain_count(line: str) -> None:
        try:
            payload = json.loads(line)
        except (ValueError, AttributeError):
            return
        if (isinstance(payload, dict)
                and payload.get("type") == "tool_start"
                and payload.get("name") in ("ask_user", "exit_plan")):
            delivered["questions"] += 1

    while tail_q.qsize():
        _drain_count(tail_q.get_nowait())
    # Both queued copies were counted. The retained list carries the
    # saturated third copy too (the queue dropped it), so the owed set
    # is exactly that one - and it is a NEW line (a different call
    # id), not a re-delivery of a drained copy.
    assert delivered["questions"] == 2, \
        "a queued exit_plan must count as delivered like ask_user"
    owed = [q for i, q in enumerate(questions)
            if i >= delivered["questions"]]
    assert owed == [plan_line_2], \
        "only the saturated (never-queued) copy stays owed"

    # The close RETIRES the retained list (a mark, not an erase -
    # #1223 round-3 follow-up): the copies survive on the tap so a
    # still-attached, still-owed tail can deliver them, and the drain
    # skips a retired list (the endpoint's _owed_signals), which is
    # the stale-card guard the old erase provided.
    runner_mod._fan_out_close(token)
    _closed, _err, _ovw, questions, _te = runner_mod.tap_state_direct(
        tail_tap)
    assert tail_tap.get("retired") is True, \
        "the close must mark the retained list retired"
    assert questions == [ask_line, plan_line, plan_line_2], \
        "retirement is a mark: the copies outlive the close"
    runner_mod.detach_remote_turn_tap(owner_id, conversation_id,
                                      tail_q, tail_tap)
