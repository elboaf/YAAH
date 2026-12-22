"""Regression for the #1056 wedge AMPLIFIER: a consumer disconnect must
never strand the run claim.

The production wedge (Linux desktop, WebKitGTK): a run parked at an
ask_user gate whose HTTP consumer dies. Starlette's BaseHTTPMiddleware
delivers the disconnect as a cancel scope - CancelledError is raised at
the consumer's current await AND re-raised at every subsequent await the
generator makes while the scope stays cancelled. Both teardown finallys
await best-effort work before releasing the claim:

  * _run_agent_claimed's finally awaits _emit_file_changes /
    _persist_file_change_summary (file-change accounting), then pops the
    control events and discards the claim.
  * run_agent's finally awaits _persist_interruption (the #1056
    interruption marker), then discards the claim.

CancelledError is a BaseException, so the ``except Exception`` guards
around those awaits do NOT catch it - each one propagates and SKIPS the
``_running_convs.discard`` that follows. The run dies but its claim
survives forever: a permanent 409 "a turn is already running in this
conversation" that only a backend restart cleared (and the finally had
already popped _cancel_events, so even /cancel was a no-op).

The sibling tests in test_issue_1056_teardown_marker.py drive a ONE-SHOT
``task.cancel()``: the cancellation lands once at the gate, the teardown
awaits then complete normally, and the claim releases - so they pass even
with the ordering bug present. These tests model the real mechanism (the
cancel scope re-raising into EVERY teardown await) by making those
best-effort awaits raise CancelledError, and assert the claim - and the
conversation's reusability - survive regardless.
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


def ask_call(call_id: str = "q1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "ask_user",
            "arguments": json.dumps({
                "question": "What kind of system do you want?",
                "options": [{"label": "Minimal server"}, {"label": "Desktop"}],
            }),
        },
    }


async def _wait_for(predicate, timeout: float = 2.0):
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never met")


def _cancel_scope_stub(*args, **kwargs):
    """Stand-in for a best-effort teardown await under a cancelled scope:
    the await raises CancelledError instead of returning, exactly as
    BaseHTTPMiddleware's cancel scope re-raises into every await the
    generator's finally makes after the consumer disconnects."""
    raise asyncio.CancelledError()


@pytest.mark.asyncio
async def test_claim_released_when_both_teardown_awaits_are_cancelled(
    fake_model, tmp_path, monkeypatch
):
    """The wedge, end to end through the REAL loop: a run blocks on a
    tool, the consumer is torn down, and BOTH teardown finallys hit a
    CancelledError at their first best-effort await (file-change
    accounting in _run_agent_claimed's finally, interruption persistence
    in run_agent's finally). The claim - and the conversation's
    reusability - must survive.

    #1263: the blocker is a BLOCKING tool (a slow bash), not an ask_user -
    the ask now ENDS the run (park), so an ask-flavored blocker never
    holds the conversation for the teardown to fight over."""
    from backend.db.database import create_conversation

    cid = await create_conversation("wedge cancel-scope")
    fake_model.append([
        {"type": "content", "text": "Two last things before I wipe."},
        {"type": "tool_calls", "tool_calls": [
            {"id": "b1", "type": "function",
             "function": {"name": "bash", "arguments": json.dumps({"command": "echo hi"})}},
        ]},
        {"type": "finish"},
    ])

    # The cancel scope re-raises into every teardown await. Patching the
    # two best-effort helpers models that without needing the HTTP stack.
    monkeypatch.setattr(loop, "_emit_file_changes", _cancel_scope_stub)
    monkeypatch.setattr(loop, "_persist_interruption", _cancel_scope_stub)

    # A bash call that hangs keeps the run mid-flight (claim held).
    started = asyncio.Event()

    async def slow_bash(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()  # never returns

    monkeypatch.setattr(loop, "execute_tool", slow_bash)

    gen = loop.run_agent(cid, "install gentoo", str(tmp_path))

    async def consume():
        async for _ in gen:
            pass

    task = asyncio.create_task(consume())
    await _wait_for(lambda: started.is_set())

    # Consumer disconnect: the driving task is cancelled, and the cancel
    # scope keeps re-raising into the generator's teardown awaits.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The claim released even though both teardown awaits were cancelled.
    assert not loop.agent_is_running(cid), "claim stranded - the wedge"
    # And the conversation is reusable: no permanent 409.
    assert loop.try_begin_run(cid) is True
    loop._running_convs.discard(cid)


@pytest.mark.asyncio
async def test_run_agent_finally_releases_claim_when_persistence_cancelled(
    fake_model, tmp_path, monkeypatch
):
    """Surgical variant pinning the exact guarantee run_agent's finally
    must provide: its best-effort _persist_interruption await raises
    CancelledError, and the claim still releases. The inner claimed body
    is stubbed so this isolates run_agent's own finally (the inner
    finally's redundant release is not in play)."""
    from backend.db.database import create_conversation

    cid = await create_conversation("wedge persist-cancelled")

    async def stub_claimed(*args, **kwargs):
        # An async generator standing in for the claimed body: register an
        # in-flight tool so run_agent's finally has an interruption record
        # to persist, emit one event, then park at the gate until the test
        # cancels. It never releases the claim - run_agent owns it - so
        # run_agent's finally is the only thing that can.
        loop._track_tool_start(cid, {"call_id": "q1", "name": "ask_user"})
        yield "parked"
        fut = asyncio.get_running_loop().create_future()
        loop._pending_answers[f"{cid}:q1"] = fut
        try:
            await asyncio.Event().wait()  # parked; cancelled by the test
        finally:
            loop._pending_answers.pop(f"{cid}:q1", None)
            raise

    monkeypatch.setattr(loop, "_run_agent_claimed", stub_claimed)
    monkeypatch.setattr(loop, "_persist_interruption", _cancel_scope_stub)

    gen = loop.run_agent(cid, "install gentoo", str(tmp_path))

    async def consume():
        async for _ in gen:
            pass

    task = asyncio.create_task(consume())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not loop.agent_is_running(cid), "claim stranded - the wedge"
    assert loop.try_begin_run(cid) is True
    loop._running_convs.discard(cid)