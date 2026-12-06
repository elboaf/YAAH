"""Regression for #1056: a run torn down mid-tool must leave a trace.

The production failure (conversation 23, Gentoo-install chat): a turn
parked at an ask_user gate while its stream died. The #811 fix released
the run claim correctly, but the transcript kept the assistant's
ask_user tool call with NO result row, NO interruption marker - the user
saw a question card that 409s when answered and a chat that "locks up
for no reason". The next resume's replay silently synthesized
"not answered" placeholders, so the model never learned the question
was abandoned.

The fix tracks in-flight tool calls and, in run_agent's finally,
persists a placeholder result row per unfinished call plus one system
row marking the turn interrupted. These tests drive the REAL loop with
a scripted model and assert the persisted transcript carries the trace.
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


def bash_call(call_id: str = "b1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "bash",
            "arguments": json.dumps({"command": "echo hi"}),
        },
    }


async def _wait_for(predicate, timeout: float = 2.0):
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
async def test_teardown_mid_ask_user_persists_interruption(fake_model, tmp_path):
    """The exact conversation-23 shape: the run parks at an ask_user gate
    and the stream dies (task cancelled, cancel_ev NOT set). The claim
    releases (#811) AND the transcript gains an interruption marker plus
    an answered placeholder for the abandoned call."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("teardown-ask repro")
    fake_model.append([
        {"type": "content", "text": "Two last things before I wipe."},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "install gentoo", str(tmp_path))

    async def consume():
        async for _ in gen:
            pass

    task = asyncio.create_task(consume())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)

    # Simulate the stream death: cancel WITHOUT setting cancel_ev.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The claim released (#811 contract still holds).
    assert not loop.agent_is_running(cid)
    # The pending answer registry cleaned up (#811 contract still holds).
    assert f"{cid}:q1" not in loop._pending_answers

    # #1056: the transcript now carries the trace.
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 1, rows
    assert tool_rows[0]["tool_call_id"] == "q1"
    payload = json.loads(tool_rows[0]["content"])
    assert payload["answer"] is None
    assert "interrupted" in payload["note"]

    marker = await _interrupted_marker(rows)
    assert marker is not None, f"no interruption marker in {rows}"


@pytest.mark.asyncio
async def test_teardown_mid_bash_persists_interruption(fake_model, tmp_path, monkeypatch):
    """The original #1056 report's shape: a bash call in flight when the
    stream dies. Same contract - placeholder result + marker row."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("teardown-bash repro")
    fake_model.append([
        {"type": "content", "text": "Running the validation."},
        {"type": "tool_calls", "tool_calls": [bash_call("b1")]},
        {"type": "finish"},
    ])

    # Make the bash tool hang so the teardown lands mid-tool.
    started = asyncio.Event()

    async def slow_bash(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()  # never returns

    monkeypatch.setattr(loop, "execute_tool", slow_bash)

    gen = loop.run_agent(cid, "go", str(tmp_path))

    async def consume():
        async for _ in gen:
            pass

    task = asyncio.create_task(consume())
    await _wait_for(lambda: started.is_set())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not loop.agent_is_running(cid)
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 1, rows
    assert tool_rows[0]["tool_call_id"] == "b1"
    assert "interrupted" in json.loads(tool_rows[0]["content"])["note"]
    assert await _interrupted_marker(rows) is not None


@pytest.mark.asyncio
async def test_natural_completion_writes_no_marker(fake_model, tmp_path):
    """The marker must stay silent on the happy path: a turn that answers
    every call and completes gets no interruption row (no false alarms)."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("clean run")
    fake_model.append([
        {"type": "content", "text": "Reading the file."},
        {"type": "tool_calls", "tool_calls": [bash_call("b1")]},
        {"type": "finish"},
    ])
    fake_model.append([
        {"type": "content", "text": "All done."},
        {"type": "finish"},
    ])

    async for _ in loop.run_agent(cid, "go", str(tmp_path)):
        pass

    rows = await get_messages(cid)
    assert await _interrupted_marker(rows) is None
    # And the in-flight registry is drained.
    assert cid not in loop._in_flight_tools


@pytest.mark.asyncio
async def test_resume_after_teardown_replays_the_answered_call(fake_model, tmp_path):
    """User-facing contract: after a teardown, the NEXT turn's replay sees
    the abandoned call answered with the interruption note - the model is
    told what happened instead of the call vanishing."""
    from backend.db.database import create_conversation
    from backend.agent.loop import load_history

    cid = await create_conversation("resume repro")
    fake_model.append([
        {"type": "content", "text": "Asking first."},
        {"type": "tool_calls", "tool_calls": [ask_call("q1")]},
        {"type": "finish"},
    ])

    gen = loop.run_agent(cid, "install gentoo", str(tmp_path))

    async def consume():
        async for _ in gen:
            pass

    task = asyncio.create_task(consume())
    await _wait_for(lambda: f"{cid}:q1" in loop._pending_answers)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Resume: a fresh turn replays the transcript from the DB.
    fake_model.append([
        {"type": "content", "text": "Continuing."},
        {"type": "finish"},
    ])
    async for _ in loop.run_agent(cid, "resume", str(tmp_path), persist_user=False):
        pass

    history = await load_history(cid)
    # The ask_user call is answered by a tool row carrying the note.
    tool_msgs = [m for m in history if m["role"] == "tool"]
    assert tool_msgs, history
    payloads = [json.loads(m["content"]) for m in tool_msgs]
    assert any(
        isinstance(p, dict) and "interrupted" in str(p.get("note", ""))
        for p in payloads
    ), payloads
