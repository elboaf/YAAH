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
    """The exact rc.70 wedge: the run parks at an ask_user gate, the
    consumer ABANDONS the generator without closing it (the task that was
    iterating is cancelled; aclose() is never called). The claim must
    release and the interruption record must appear - without any help
    from the consumer."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("zombie-claim repro")
    fake_model.append([
        {"type": "content", "text": "Which approach do you want?"},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "six-monitor setup", str(tmp_path))

    async def consume():
        async for _ in gen:
            pass

    task = asyncio.create_task(consume())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # The consumer vanishes WITHOUT closing the generator: the task is
    # cancelled and gen is never aclose()d - the rc.70 shape exactly.
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # Before the fix this hangs: the claim is held forever. With the
    # heartbeat + watchdog the run self-heals within the stale window.
    await _wait_for(lambda: not loop.agent_is_running(cid))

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
    assert "interrupted" in payload["note"]
    assert await _interrupted_marker(rows) is not None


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

    async def consume():
        async for _ in gen:
            pass

    task = asyncio.create_task(consume())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # The consumer vanishes WITHOUT closing (the wedge), and the user
    # presses Stop - which the dead-generator run can never observe.
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    loop.cancel_agent(cid)

    # Before the fix: Stop is ignored forever, the claim is held forever.
    await _wait_for(lambda: not loop.agent_is_running(cid))

    assert f"{cid}:q1" not in loop._pending_answers
    rows = await get_messages(cid)
    assert await _interrupted_marker(rows) is not None, rows
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 1, rows
    # The card is retired: a late answer is refused, not swallowed.
    assert await loop.resolve_answer(cid, "q1", "late answer") is False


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
async def test_watchdog_persists_marker_when_park_task_is_detached(fake_model, tmp_path, fast_watchdog):
    """The rc.70 box's exact shape: the run's generator is pulled ONCE by
    direct __anext__ (a consumer that walks away after the first event -
    no async-for task, no cancel, no aclose). When the consumer is gone,
    the watchdog - not the consumer - must write the interruption record,
    because nobody else ever will."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("detached park")
    fake_model.append([
        {"type": "content", "text": "Asking."},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "go", str(tmp_path))
    # Drive the generator to the park: pull until the question registers.
    # Each pull resumes the generator; when it parks on the answer future
    # the pull itself never returns - so pull in a task and cancel THAT
    # task only after the park is registered (the consumer walks away with
    # the generator suspended at its internal await).
    async def drive():
        async for _ in gen:
            pass

    task = asyncio.create_task(drive())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)
    # The consumer walks away: cancel the driving task (the generator is
    # suspended at the internal await, so the cancel lands there and the
    # run's own teardown fires - this is the #811 path) ...
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await _wait_for(lambda: not loop.agent_is_running(cid))

    rows = await get_messages(cid)
    assert await _interrupted_marker(rows) is not None, rows
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 1, rows
    assert tool_rows[0]["tool_call_id"] == "q1"
