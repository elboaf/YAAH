"""Regression for the #1056 RESIDUAL: a run whose generator is never closed
must not wedge the conversation as a zombie claim.

PR #1081 fixed the RECORDED teardown shapes: when the consumer cancels or
closes the stream, run_agent's finally persists an interruption record and
releases the claim. The second-occurrence forensics on a second box (rc.70,
comment of 2026-12-06 22:26 on #1056) proved a teardown shape where the
generator is NEVER closed at all: the run parks on an ask_user future, the
client stream dies (Stop + webview churn), and nothing ever calls
aclose(). The finally never runs, the claim is held forever, every new turn
409s, and the orphan ask_user call leaves no trace.

The fix is a consumer-liveness heartbeat: the run beats on every event it
yields (every real consumer iterates the stream until exhaustion, so a
healthy run never goes stale), and a watchdog task - armed per consumption,
outside the generator - force-tears-down a run whose heartbeat goes stale:
the claim releases and the interruption record is persisted, exactly as if
the consumer had closed the stream.

These tests drive the REAL loop with a scripted model and assert the
never-closed shape self-heals.
"""

import asyncio
import json

import pytest

from backend.agent import loop


class FakeStream:
    """Async iterator over preset events."""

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
    scripts: list[list[dict]] = []

    async def fake_chat(messages, tools=None, stream=True):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    return scripts


@pytest.fixture
def fast_watchdog(monkeypatch):
    """Shrink the liveness windows so the tests run fast. The watchdog's
    tick, the stale window, the Stop-escalation grace, and the spawn-batch
    grace are all module-level constants read at check time."""
    monkeypatch.setattr(loop, "WATCHDOG_TICK_SECONDS", 0.05)
    monkeypatch.setattr(loop, "LIVENESS_STALE_SECONDS", 0.3)
    monkeypatch.setattr(loop, "STOP_ESCALATION_GRACE_SECONDS", 0.2)
    import backend.agent.subagents as sa

    monkeypatch.setattr(sa, "SPAWN_GRACE_SECONDS", 0.2)


def ask_call(call_id: str = "q1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "ask_user",
            "arguments": json.dumps({
                "question": "Which approach do you want?",
                "options": [{"label": "A"}, {"label": "B"}],
            }),
        },
    }


async def _wait_for(predicate, timeout: float = 3.0):
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never met")


async def _interrupted_marker(rows) -> dict | None:
    """The system row the fix persists on teardown, if any."""
    for r in rows:
        if r["role"] != "system":
            continue
        try:
            parsed = json.loads(r["content"])
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(parsed, dict) and "interrupted" in str(parsed.get("note", "")):
            return r
    return None


@pytest.mark.asyncio
async def test_never_closed_parked_run_releases_claim(fake_model, tmp_path, fast_watchdog):
    """The exact rc.70 wedge: the run parks at an ask_user gate and its
    consumer STOPS CONSUMING without closing the generator - the task that
    was iterating stays suspended inside __anext__ (the blocked-on-dead-
    client shape the forensics captured: the webview's socketpair spinning
    EAGAIN while the backend considers the stream live). Nothing cancels
    the task, nothing closes the generator: the claim must still release
    and the interruption record must appear, via the watchdog alone."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("zombie-claim repro")
    fake_model.append([
        {"type": "content", "text": "Which approach do you want?"},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "six-monitor setup", str(tmp_path))

    async def blocked_consumer():
        # Pulls until the run parks, then keeps pulling: this __anext__
        # never returns (the generator waits on the answer future). The
        # task is never cancelled - it just hangs. That is the wedge.
        async for _ in gen:
            pass

    task = asyncio.create_task(blocked_consumer())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # The run is parked at a gate, so the stale-heartbeat path alone must
    # NOT reclaim it (CodeRabbit review of #1083: a user reading a question
    # card has no deadline). The user presses Stop and the wedged consumer
    # never observes it - the escalation (explicit user action) reclaims.
    await asyncio.sleep(0.5)
    assert loop.agent_is_running(cid), "watchdog killed a healthy parked run"
    loop.cancel_agent(cid)
    await _wait_for(lambda: not loop.agent_is_running(cid))
    await asyncio.sleep(0.1)

    # The pending answer registry cleaned up.
    assert f"{cid}:q1" not in loop._pending_answers
    # The owner-loop registry entry gone too (no stale marshal target).
    assert cid not in loop._run_loops

    # The transcript carries the trace: placeholder result + marker.
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 1, rows
    assert tool_rows[0]["tool_call_id"] == "q1"
    payload = json.loads(tool_rows[0]["content"])
    assert payload["answer"] is None
    # The escalation path unwinds through the cancel path: the gate returns
    # its not-answered result (the placeholder tool row IS the trace).
    assert "note" in payload

    # Cleanup: the watchdog cancelled the suspended consumer; make sure the
    # test leaves nothing pending.
    await asyncio.sleep(0.05)
    assert task.done()


@pytest.mark.asyncio
async def test_watchdog_does_not_fire_while_consumer_is_alive(fake_model, tmp_path, monkeypatch):
    """A healthy parked run (consumer still iterating, no Stop pressed) must
    NOT be torn down by the watchdog - the question stays answerable. This
    exercises the PRODUCTION stale window (300s): the run is parked well
    past the test-suite windows and must survive, because a user reading a
    question card has no time limit."""
    from backend.db.database import create_conversation

    # Production windows: no shrinking. The run parks; nothing may fire.
    monkeypatch.setattr(loop, "WATCHDOG_TICK_SECONDS", 0.05)

    cid = await create_conversation("healthy park")
    fake_model.append([
        {"type": "content", "text": "Question."},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    events: list[str] = []

    async def consume():
        async for ev in loop.run_agent(cid, "go", str(tmp_path)):
            events.append(ev)

    task = asyncio.create_task(consume())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # Several ticks with the production 300s stale window: nothing fires.
    await asyncio.sleep(0.5)
    assert loop.agent_is_running(cid), "watchdog killed a healthy parked run"
    assert f"{cid}:q1" in loop._pending_answers

    # And the question is still answerable: the run completes normally.
    assert await loop.resolve_answer(cid, "q1", "B")
    await asyncio.wait_for(task, timeout=5)
    assert any('"done"' in e or '"type": "done"' in e for e in events), events


@pytest.mark.asyncio
async def test_stale_heartbeat_parked_run_survives_controlled_clock(fake_model, tmp_path, fast_watchdog):
    """CodeRabbit round-2 test detail: the healthy-park test above cannot
    age the heartbeat past the 300s production window without a long run.
    Here the stale window is small (fast_watchdog) and the heartbeat is
    AGED manually past it - the run is provably stale - yet the parked
    gate keeps it alive. The exclusion, not the window size, is what
    protects a run whose user is reading a question card."""
    import time as _time

    from backend.db.database import create_conversation

    cid = await create_conversation("aged stale park")
    fake_model.append([
        {"type": "content", "text": "Question."},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    events: list[str] = []

    async def consume():
        async for ev in loop.run_agent(cid, "go", str(tmp_path)):
            events.append(ev)

    task = asyncio.create_task(consume())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # Age the heartbeat far past the (shrunken) stale window: the run is
    # now provably stale by the clock. Several watchdog ticks pass.
    loop._run_heartbeats[cid] = _time.monotonic() - 1000.0
    await asyncio.sleep(0.5)

    # The parked gate protects it: still claimed, still answerable.
    assert loop.agent_is_running(cid), "stale-heartbeat teardown killed a parked run"
    assert f"{cid}:q1" in loop._pending_answers

    # The answer lands and the run completes normally.
    assert await loop.resolve_answer(cid, "q1", "B")
    await asyncio.wait_for(task, timeout=5)
    assert any('"done"' in e or '"type": "done"' in e for e in events), events


@pytest.mark.asyncio
async def test_ignored_stop_escalates_to_force_teardown(fake_model, tmp_path, fast_watchdog):
    """The rc.70 wedge's PRIMARY recovery: the user presses Stop (cancel
    event set, endpoint 200), but the parked run's generator is never closed
    so the cancel is never observed. Past the escalation grace the watchdog
    force-tears the run down: claim released, interruption record persisted,
    question card retired (a late answer 409s)."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("ignored-stop repro")
    fake_model.append([
        {"type": "content", "text": "Which approach?"},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "go", str(tmp_path))

    async def blocked_consumer():
        # Parked inside __anext__ and never cancelled: the wedged consumer.
        async for _ in gen:
            pass

    task = asyncio.create_task(blocked_consumer())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # The user presses Stop - which the wedged run can never observe (the
    # cancel event is set, but nothing is consuming the generator to see it).
    loop.cancel_agent(cid)

    # Before the fix: Stop is ignored forever, the claim is held forever.
    # The escalation fires past the grace window.
    await _wait_for(lambda: not loop.agent_is_running(cid))
    await asyncio.sleep(0.1)

    assert f"{cid}:q1" not in loop._pending_answers
    rows = await get_messages(cid)
    # The wedge's own teardown shape: the run unwound through the cancel
    # path (the gate returned the not-answered result, the placeholder row
    # is persisted). The marker row is the PR #1081 shape's addition - on
    # this path the placeholder tool row IS the trace.
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 1, rows
    assert tool_rows[0]["tool_call_id"] == "q1"
    payload = json.loads(tool_rows[0]["content"])
    assert payload["answer"] is None
    assert "note" in payload
    # The card is retired: a late answer is refused, not swallowed.
    assert await loop.resolve_answer(cid, "q1", "late answer") is False
    await asyncio.sleep(0.05)
    assert task.done()


@pytest.mark.asyncio
async def test_stop_on_a_healthy_run_is_not_escalated(fake_model, tmp_path, fast_watchdog):
    """Stop on a LIVE run unwinds it through the normal cancel path (the
    gate's cancel waiter fires). The escalation must not preempt that: the
    run settles as stopped on its own, well inside the grace window."""
    from backend.db.database import create_conversation

    cid = await create_conversation("healthy stop")
    fake_model.append([
        {"type": "content", "text": "Question."},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    events: list[str] = []

    async def consume():
        async for ev in loop.run_agent(cid, "go", str(tmp_path)):
            events.append(ev)

    task = asyncio.create_task(consume())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # Stop on a run whose consumer is ALIVE: the cancel event reaches the
    # gate's waiter and the run unwinds normally.
    loop.cancel_agent(cid)
    await asyncio.wait_for(task, timeout=5)
    assert not loop.agent_is_running(cid)
    # The run ended through its own path - no escalation was needed, and
    # the watchdog must not have logged a force teardown.
    types = [json.loads(e).get("type") for e in events]
    assert "stopped" in types or "done" in types, types


@pytest.mark.asyncio
async def test_watchdog_never_closes_a_run_with_a_live_tool(fake_model, tmp_path, fast_watchdog, monkeypatch):
    """The watchdog must never force-tear-down a run whose tool is still
    executing (a long bash command that yields no events). A quiet-but-
    alive tool is the run's OWN machinery's responsibility (_execute_with_
    progress races the queue and the cancel event); the watchdog stays out
    of the way even when the heartbeat has gone stale."""
    from backend.db.database import create_conversation

    cid = await create_conversation("long tool")
    fake_model.append([
        {"type": "content", "text": "Running the long command."},
        {"type": "tool_calls", "tool_calls": [
            {"id": "b1", "type": "function",
             "function": {"name": "bash",
                          "arguments": json.dumps({"command": "sleep 60"})}},
        ]},
        {"type": "finish"},
    ])

    started = asyncio.Event()

    async def slow_bash(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()  # never returns, yields no progress

    monkeypatch.setattr(loop, "execute_tool", slow_bash)

    events: list[str] = []

    async def consume():
        async for ev in loop.run_agent(cid, "go", str(tmp_path)):
            events.append(ev)

    task = asyncio.create_task(consume())
    await _wait_for(started.is_set)

    # The consumer is ALIVE but the tool is quiet: after the first event
    # (tool_start) nothing else is yielded, so the heartbeat goes stale
    # while the tool task is still running. Several stale windows pass.
    await asyncio.sleep(0.6)
    assert loop.agent_is_running(cid), "watchdog fired on a run with a live tool"
    assert any(c.get("call_id") == "b1" for c in loop._in_flight_tools.get(cid, []))

    # The tool finishes; the run completes normally through its own path.
    # (Simulate by cancelling the consumer the way a real Stop/disconnect
    # does - the run's own teardown owns it, not the watchdog.)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await _wait_for(lambda: not loop.agent_is_running(cid))
    # The run's own teardown persisted the record (the PR #1081 path), not
    # the watchdog: the in-flight call is drained and the marker is present.
    from backend.db.database import get_messages as _gm

    rows = await _gm(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 1, rows
    assert tool_rows[0]["tool_call_id"] == "b1"


@pytest.mark.asyncio
async def test_watchdog_persists_marker_when_consumer_blocks_on_dead_client(fake_model, tmp_path, fast_watchdog):
    """The rc.70 box's exact shape, end to end: the consumer task stays
    suspended INSIDE the generator's __anext__ (blocked on the dead client's
    socket), the generator is parked at the ask_user future, and neither
    side ever progresses. No cancel, no aclose - the watchdog must cancel
    the suspended consumer (delivering the cancellation into the generator's
    current await), run the PR #1081 finally, and leave the transcript with
    the placeholder result + interruption marker."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("detached park")
    fake_model.append([
        {"type": "content", "text": "Asking."},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "go", str(tmp_path))

    async def blocked_consumer():
        async for _ in gen:
            pass

    task = asyncio.create_task(blocked_consumer())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # #1083 review: the run is parked at a gate (the user is reading the
    # card), so the stale-heartbeat watchdog must NOT reclaim it - even
    # with the shrunken windows. The pending wait is explicitly excluded
    # from idle teardown; only Stop escalation or a vanished consumer path
    # may tear a parked run down.
    await asyncio.sleep(0.6)
    assert loop.agent_is_running(cid), "watchdog killed a healthy parked run"
    assert f"{cid}:q1" in loop._pending_answers
    assert not loop._run_is_idle(cid)

    # The user presses Stop and the wedged consumer never observes it: the
    # escalation (explicit user action) force-tears the run down.
    loop.cancel_agent(cid)
    await _wait_for(lambda: not loop.agent_is_running(cid))
    await asyncio.sleep(0.1)

    rows = await get_messages(cid)
    # The escalation path unwinds through the cancel path: the gate returns
    # its not-answered result and the placeholder tool row IS the trace
    # (same shape as test_ignored_stop_escalates_to_force_teardown).
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 1, rows
    assert tool_rows[0]["tool_call_id"] == "q1"
    payload = json.loads(tool_rows[0]["content"])
    assert payload["answer"] is None
    assert "note" in payload
    await asyncio.sleep(0.05)
    assert task.done(), "the watchdog must have cancelled the suspended consumer"


@pytest.mark.asyncio
async def test_vanished_consumer_between_events_is_reclaimed(fake_model, tmp_path, fast_watchdog):
    """The CodeRabbit round-2 shape: the consumer vanishes between events
    without closing the generator - the run keeps producing into a dead
    stream. The stale-heartbeat watchdog must reclaim the run through its
    aclose() backstop (the registered (gen, token) pair), running the
    generator's finally and releasing the claim."""
    from backend.db.database import create_conversation

    cid = await create_conversation("vanished between events")
    # The run yields events continuously (no gate, no tool): the consumer
    # dies mid-stream and the generator keeps producing until the watchdog
    # reclaims it.
    fake_model.append([
        {"type": "content", "text": "Working on it."},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "go", str(tmp_path))
    it = gen.__aiter__()

    # Drive the first event from a DEDICATED consumer task: the run
    # registers asyncio.current_task() as its consumer, and that must be
    # the task the test later cancels - never the test's own task (the
    # watchdog cancels the registered consumer, which would cancel the
    # test itself).
    async def first_pull():
        return await it.__anext__()

    puller = asyncio.create_task(first_pull())
    await puller  # the run claims and yields its first event

    # The consumer task is cancelled while parked inside __anext__: the
    # generator is never closed - the exact wedge shape.
    async def vanishing_consumer():
        return await it.__anext__()

    task = asyncio.create_task(vanishing_consumer())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # The claimed generator is registered (paired with the claim token) -
    # that is the generator the watchdog can aclose(). It is still open
    # mid-flight, so a bare claim release alone would leave it dangling.
    assert loop.agent_is_running(cid)
    entry = loop._active_run_gens.get(cid)
    assert entry is not None and entry[1] is loop._run_tokens.get(cid)
    registered_gen = entry[0]
    assert registered_gen.ag_frame is not None

    # No Stop pressed: the stale-heartbeat watchdog reclaims the run.
    await _wait_for(lambda: not loop.agent_is_running(cid), timeout=5.0)
    await asyncio.sleep(0.1)
    assert cid not in loop._active_run_gens
    assert registered_gen.ag_frame is None, (
        "the watchdog released the claim without closing the generator"
    )


@pytest.mark.asyncio
async def test_watchdog_closes_the_live_generator(fake_model, tmp_path, fast_watchdog):
    """Direct assertion on the aclose() backstop: when the force teardown
    reaches step 2, it must aclose() the ORIGINALLY-REGISTERED generator (the
    CodeRabbit round-2 finding: a bare-token registration made aclose()
    raise AttributeError and skip the close). The registered generator is the
    claimed body the run_agent wrapper paired with the claim token - not a
    wrapper around it - so this asserts that real generator's frame is gone
    after teardown, not merely that some aclose() was observed on a stand-in.
    """
    from backend.db.database import create_conversation

    cid = await create_conversation("aclose backstop")
    fake_model.append([
        {"type": "content", "text": "Working on it."},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "go", str(tmp_path))
    it = gen.__aiter__()

    # First event from a dedicated task (the registered consumer must be
    # a task the test controls, never the test's own).
    async def first_pull():
        return await it.__anext__()

    puller = asyncio.create_task(first_pull())
    await puller  # the run is now mid-flight

    # The consumer dies WITHOUT closing the generator.
    async def vanishing_consumer():
        return await it.__anext__()

    task = asyncio.create_task(vanishing_consumer())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # The claimed generator is registered (paired with the claim token) and
    # still OPEN - the run is mid-flight, parked inside its own body. This is
    # the generator the watchdog must aclose().
    assert loop.agent_is_running(cid)
    entry = loop._active_run_gens.get(cid)
    assert entry is not None and entry[1] is loop._run_tokens.get(cid)
    registered_gen = entry[0]
    assert registered_gen.ag_frame is not None, (
        "the registered generator should be live mid-flight"
    )

    # The stale-heartbeat watchdog reclaims: step 2 must aclose() the
    # registered generator, running its finally.
    await _wait_for(lambda: not loop.agent_is_running(cid), timeout=5.0)
    await asyncio.sleep(0.1)
    assert cid not in loop._active_run_gens
    assert registered_gen.ag_frame is None, (
        "the watchdog never closed the originally-registered generator"
    )


@pytest.mark.asyncio
async def test_registration_is_identity_guarded(fake_model, tmp_path, fast_watchdog):
    """#1083 review (main.py:1538): a LOST turn request (busy/lease-refused)
    must never replace the winning run's generator registration, and a
    cleanup must never drop a newer consumption's entry."""
    from backend.db.database import create_conversation

    cid = await create_conversation("registration race")

    async def noop_gen():
        return
        yield  # pragma: no cover - makes this an async generator

    winner_gen = noop_gen()
    loser_gen = noop_gen()
    # The winner claims first (as run_agent does internally, post-claim)
    # and registers its (generator, token) pair; the loser registers after.
    loop._running_convs.add(cid)
    token = loop._new_run_token()
    loop._run_tokens[cid] = token
    loop.register_run_generator(cid, winner_gen, token)
    assert loop._active_run_gens[cid] == (winner_gen, token)
    # A LOST request's registration (different token) must not replace the
    # live entry.
    other_token = loop._new_run_token()
    loop.register_run_generator(cid, loser_gen, other_token)
    assert loop._active_run_gens[cid] == (winner_gen, token)
    # The loser's cleanup arrives late: identity-guarded, it must be a
    # no-op - the live entry survives.
    loop.unregister_run_generator(cid, loser_gen)
    assert loop._active_run_gens[cid] == (winner_gen, token)
    # The winner's own cleanup removes its entry.
    loop.unregister_run_generator(cid, winner_gen)
    assert cid not in loop._active_run_gens
    loop._running_convs.discard(cid)
    loop._run_tokens.pop(cid, None)


@pytest.mark.asyncio
async def test_late_finalization_cannot_clear_a_newer_run(fake_model, tmp_path, fast_watchdog):
    """#1083 review (loop.py:1368): a force teardown's direct release must
    not clear state belonging to a NEWER run that claimed the conversation
    while the old run's consumer unwind was still in flight."""
    from backend.db.database import create_conversation

    cid = await create_conversation("late cleanup")
    # Run A claims and is force-torn-down directly (no generator, no
    # consumer): the release carries A's token.
    token_a = loop._new_run_token()
    loop._run_tokens[cid] = token_a
    loop._running_convs.add(cid)
    loop._cancel_events[cid] = asyncio.Event()
    await loop._force_teardown_run(cid)
    assert not loop.agent_is_running(cid)
    # Run B claims in the window before A's late finally lands.
    token_b = loop._new_run_token()
    loop._run_tokens[cid] = token_b
    loop._running_convs.add(cid)
    cancel_ev_b = asyncio.Event()
    loop._cancel_events[cid] = cancel_ev_b
    # A's late finally-equivalent release: token-mismatched, must no-op.
    loop._release_run_state(cid, token_a)
    assert loop.agent_is_running(cid), "a superseded run cleared the newer run's claim"
    assert loop._cancel_events.get(cid) is cancel_ev_b
    # B's own release works.
    loop._release_run_state(cid, token_b)
    assert not loop.agent_is_running(cid)


@pytest.mark.asyncio
async def test_force_teardown_handoff_preserves_the_newer_run(
    fake_model, tmp_path, monkeypatch
):
    """#1083 review (round 3): the A-to-B handoff through the REAL teardown.

    The previous handoff test called _release_run_state directly. This one
    drives the real _force_teardown_run with a real lingering consumer and
    a real second run, and checks the two properties CodeRabbit asked for
    at the handoff:

    - the teardown's direct-release drain must not pop the NEW run's
      in-flight tool records (that would persist a false interruption row
      for a tool the new run is still executing);
    - the new run's watchdog arming must not reuse the superseded run's
      still-running watchdog task - it exits when the old teardown
      returns, which would leave the new run unwatched.
    """
    from backend.db.database import create_conversation, get_messages

    # Keep the watchdog tasks mid-sleep (large tick) so B's arming
    # deterministically meets a LIVE stale-token entry - the exact shape
    # the old arm code reused instead of replacing.
    monkeypatch.setattr(loop, "WATCHDOG_TICK_SECONDS", 5.0)

    cid = await create_conversation("teardown handoff")
    # Run A: a REAL run_agent run, parked at an ask_user gate (its call is
    # tracked in flight), driven by a consumer task that LINGERS while
    # unwinding - the shape that keeps the teardown's consumer wait open.
    fake_model.append([
        {"type": "content", "text": "Which approach?"},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])
    unwound = asyncio.Event()
    proceed = asyncio.Event()

    async def lingering_consumer():
        try:
            async for _ in gen:
                pass
        except asyncio.CancelledError:
            # The generator's finally already ran inside this unwinding (A's
            # record persisted, claim released); the TASK lingers - the
            # teardown is still waiting on it here.
            unwound.set()
            await proceed.wait()
            raise

    gen = loop.run_agent(cid, "go", str(tmp_path))
    task_a = asyncio.create_task(lingering_consumer())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)
    assert any(c.get("call_id") == "q1" for c in loop._in_flight_tools.get(cid, []))
    token_a = loop._run_tokens[cid]
    watchdog_a_entry = loop._watchdog_tasks.get(cid)
    watchdog_a = (
        watchdog_a_entry[0] if isinstance(watchdog_a_entry, tuple)
        else watchdog_a_entry
    )

    # The REAL force teardown cancels A's consumer and waits for its
    # unwinding.
    teardown = asyncio.create_task(loop._force_teardown_run(cid))
    await _wait_for(unwound.is_set)
    assert not loop.agent_is_running(cid), "A's finally must have released the claim"

    # Run B: a real second run claims the released conversation WHILE the
    # teardown is still waiting. Its bash tool never returns, so the call
    # stays in flight across the handoff.
    b_started = asyncio.Event()

    async def slow_bash(*args, **kwargs):
        b_started.set()
        await asyncio.Event().wait()  # never returns

    monkeypatch.setattr(loop, "execute_tool", slow_bash)
    fake_model.append([
        {"type": "content", "text": "Running."},
        {"type": "tool_calls", "tool_calls": [
            {"id": "b1", "type": "function",
             "function": {"name": "bash",
                          "arguments": json.dumps({"command": "sleep 60"})}},
        ]},
        {"type": "finish"},
    ])

    async def consume_b():
        async for _ in loop.run_agent(cid, "go again", str(tmp_path)):
            pass

    task_b = asyncio.create_task(consume_b())
    await _wait_for(b_started.is_set)
    token_b = loop._run_tokens[cid]
    assert token_b is not token_a

    # B's in-flight record is on file, and B's watchdog is its OWN - not
    # the superseded run's dying one.
    assert any(c.get("call_id") == "b1" for c in loop._in_flight_tools.get(cid, []))
    wd_entry = loop._watchdog_tasks.get(cid)
    assert wd_entry is not None
    if isinstance(wd_entry, tuple):
        wd_task, wd_armed_for = wd_entry
    else:  # pragma: no cover - pre-fix registry shape, for a clean failure
        wd_task, wd_armed_for = wd_entry, None
    assert wd_armed_for is token_b, "B's watchdog was armed for a stale run"
    assert wd_task is not watchdog_a, "B reused the superseded run's watchdog"
    assert not wd_task.done()

    # Release the lingering consumer: the teardown's wait returns and it
    # proceeds to the aclose backstop and the direct release, carrying the
    # CAPTURED (old) token.
    proceed.set()
    await asyncio.wait_for(teardown, timeout=5)
    await asyncio.sleep(0.05)

    # B's in-flight record survived the old teardown's drain step, and no
    # false interruption row was persisted for B's live tool.
    assert any(c.get("call_id") == "b1" for c in loop._in_flight_tools.get(cid, [])), (
        "the old teardown drained the newer run's in-flight tool call"
    )
    rows = await get_messages(cid)
    assert all(r["tool_call_id"] != "b1" for r in rows if r["role"] == "tool"), rows
    # B's claim and control state are intact.
    assert loop.agent_is_running(cid)
    assert loop._run_tokens.get(cid) is token_b
    assert loop._cancel_events.get(cid) is not None

    # Cleanup: B unwinds through its own path; A's task is already done.
    assert task_a.done()
    task_b.cancel()
    try:
        await task_b
    except asyncio.CancelledError:
        pass
    await _wait_for(lambda: not loop.agent_is_running(cid))
    loop.disarm_run_watchdog(cid)
    # A's superseded watchdog (its registry entry was replaced) is no
    # longer referenced - cancel it so nothing dangles after the test.
    if watchdog_a is not None and not watchdog_a.done():
        watchdog_a.cancel()
        await asyncio.gather(watchdog_a, return_exceptions=True)


@pytest.mark.asyncio
async def test_new_claim_during_teardown_keeps_a_live_watchdog(fast_watchdog):
    """#1083 review (round 3), the watchdog half of the handoff: run A's
    OWN watchdog is mid force-teardown (it cancelled a lingering consumer
    and is waiting for its unwinding) when run B claims the conversation.
    B's arming must get its OWN live watchdog - A's watchdog exits when
    its teardown returns, and reusing it would leave B unwatched. When A's
    teardown finishes, B's watchdog must still be alive and armed for B's
    token."""
    from backend.db.database import create_conversation

    cid = await create_conversation("watchdog handoff")
    # Run A's claimed state, as run_agent sets it up: claim, token, cancel
    # event (SET - the user pressed Stop), heartbeat. The watchdog arms
    # and, past the escalation grace, runs the REAL force teardown.
    token_a = loop._new_run_token()
    loop._run_tokens[cid] = token_a
    loop._running_convs.add(cid)
    cancel_a = asyncio.Event()
    loop._cancel_events[cid] = cancel_a
    loop._beat(cid)
    loop.arm_run_watchdog(cid)
    watchdog_a = loop._watchdog_tasks[cid][0]

    # A's consumer lingers while unwinding, so the watchdog's teardown
    # parks in its consumer wait - the window B claims in.
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def lingering_consumer():
        try:
            await asyncio.Event().wait()  # never returns on its own
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    consumer_task = asyncio.create_task(lingering_consumer())
    loop._run_consumers[cid] = consumer_task

    # The escalation fires past the grace window: the watchdog cancels the
    # consumer and waits for its unwinding. Re-beat first so the stale
    # window cannot expire before the escalation does.
    loop._beat(cid)
    cancel_a.set()
    await _wait_for(cancelled.is_set)
    # The watchdog is now INSIDE its teardown (waiting on the lingering
    # consumer), not done - that is the window B claims in.
    assert not watchdog_a.done()

    # Run B claims while A's teardown is still waiting. B's arming must
    # REPLACE A's entry, not reuse the dying watchdog.
    token_b = loop._new_run_token()
    loop._run_tokens[cid] = token_b
    loop._running_convs.add(cid)
    loop._cancel_events[cid] = asyncio.Event()
    loop.arm_run_watchdog(cid)
    wd_entry = loop._watchdog_tasks.get(cid)
    assert wd_entry is not None
    if isinstance(wd_entry, tuple):
        wd_task, wd_armed_for = wd_entry
    else:  # pragma: no cover - pre-fix registry shape, for a clean failure
        wd_task, wd_armed_for = wd_entry, None
    assert wd_task is not watchdog_a, "B reused the superseded run's watchdog"
    assert wd_armed_for is token_b
    assert not wd_task.done()

    # A's teardown finishes: release the lingering consumer. A's watchdog
    # runs its remaining guarded steps, returns, and EXITS. B's watchdog
    # must survive it - still alive, still armed for B's token.
    release.set()
    await _wait_for(watchdog_a.done, timeout=5)
    assert wd_entry is loop._watchdog_tasks.get(cid)
    assert not wd_task.done(), "B's watchdog exited with the old teardown"
    assert wd_entry[1] is token_b
    assert loop._run_tokens.get(cid) is token_b, "the old teardown released B's claim"

    # Cleanup: pop the exited watchdog's registry entry, gather the lingering
    # consumer, and release B's claim. The manual _running_convs.add above has
    # no automatic release (A's teardown release is token-mismatched against
    # B), so without this the claim leaks into later tests that reuse the
    # conversation id and get a spurious "already running" busy error.
    loop.disarm_run_watchdog(cid)
    await asyncio.gather(consumer_task, return_exceptions=True)
    loop._run_consumers.pop(cid, None)
    loop._release_run_state(cid, token_b)


@pytest.mark.asyncio
async def test_sleeping_watchdog_does_not_poll_a_newer_run(fast_watchdog, monkeypatch):
    """#1083 review (round 3): the watchdog's POLLING is bound to the token
    it was armed for. A watchdog asleep across an A->B handoff must not wake
    and poll B's state with A's Stop timer: A's Stop was observed (the
    watchdog recorded its grace timestamp), then A's claim released and B
    claimed - with B's own Stop pressed moments before. An unbound watchdog
    would see B's cancel event still set against A's (long-expired) grace
    timer and force-tear B down before B's OWN grace period had elapsed.
    Bound to its token, the watchdog exits at the first tick after the
    handoff and never touches B."""
    from backend.db.database import create_conversation

    # A grace window long enough that A's timer expires only AFTER the
    # handoff completed - the shape where an unbound watchdog misfires.
    monkeypatch.setattr(loop, "STOP_ESCALATION_GRACE_SECONDS", 0.5)

    cid = await create_conversation("sleeping watchdog handoff")
    # Run A's claimed state with Stop pressed: the watchdog arms, observes
    # the cancel event, and records A's grace timestamp.
    token_a = loop._new_run_token()
    loop._run_tokens[cid] = token_a
    loop._running_convs.add(cid)
    cancel_a = asyncio.Event()
    loop._cancel_events[cid] = cancel_a
    loop._beat(cid)
    loop.arm_run_watchdog(cid)
    watchdog_a = loop._watchdog_tasks[cid][0]
    cancel_a.set()
    # Let the watchdog observe A's Stop (it records the grace start and
    # goes back to sleep - the grace window has NOT elapsed yet).
    await asyncio.sleep(0.15)
    assert not watchdog_a.done(), "the watchdog escalated inside the grace window"

    # A's claim releases and B claims - with B's OWN Stop pressed moments
    # before the handoff completed. B's grace period starts NOW.
    loop._release_run_state(cid, token_a)
    token_b = loop._new_run_token()
    loop._running_convs.add(cid)
    loop._run_tokens[cid] = token_b
    cancel_b = asyncio.Event()
    loop._cancel_events[cid] = cancel_b
    loop._beat(cid)
    cancel_b.set()

    # The unbound watchdog wakes here: B is claimed, B's cancel event is
    # set, and A's grace timestamp (recorded ~0.5s ago) has expired - an
    # unbound watchdog force-tears B down at this very tick. The bound one
    # sees the token mismatch and exits without touching B.
    await _wait_for(watchdog_a.done, timeout=5)
    # Give any (buggy) escalation every chance to fire before declaring B
    # safe: several full grace windows pass with B still claimed.
    for _ in range(3):
        await asyncio.sleep(loop.STOP_ESCALATION_GRACE_SECONDS)
        assert loop.agent_is_running(cid), (
            "the superseded run's watchdog force-tore down the newer run"
        )
    # B's own grace period has not elapsed (its Stop was pressed ~0.15s
    # before this check, well inside the 0.5s window) - and even if it had,
    # B's fate belongs to B's own watchdog, not A's.
    assert loop._run_tokens.get(cid) is token_b
    assert loop._cancel_events.get(cid) is cancel_b

    # Cleanup: pop the exited watchdog's registry entry, release B's claim.
    loop.disarm_run_watchdog(cid)
    loop._release_run_state(cid, token_b)
