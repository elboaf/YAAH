"""#1346: a scheduled fire never runs the completion verifier and never
writes the fire prompt as the chat's durable session goal.

Drives the real agent loop with a faked model client. The scheduled
posture is exercised through run_agent's `scheduled=True` kwarg - the
exact flag scheduler._run_and_settle passes on every fire.
"""
import asyncio
import json

import pytest

from backend.agent import loop
from backend.agent import config as cfgmod


class FakeStream:
    """Async iterator over preset stream events."""

    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


async def collect(agent_gen):
    out = []
    async for e in agent_gen:
        out.append(json.loads(e))
    return out


def _install(monkeypatch, calls, verdict="pass"):
    """Fake model client: scripted finish turn; the tool-less completion
    verifier always answers the given verdict; the best-effort title call
    is a plain dict response. Memory ships enabled by default - off, so
    the background writer cannot ride a tool-less call and inflate the
    counters."""
    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            calls["verify"] += 1
            return {"choices": [{"message": {"content": json.dumps({
                "passed": verdict == "pass", "reason": "fake",
                "nextAction": "keep going",
            })}}]}
        calls["turn"] += 1
        return FakeStream([{"type": "content", "text": "Done"},
                           {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    cfgmod.save_config({"memory": {"enabled": False}})


@pytest.mark.asyncio
async def test_scheduled_fire_never_verifies(tmp_path, monkeypatch):
    """A scheduled fire with a persistently-FAILING verdict settles on the
    model's natural stop: no verifier call, no `goal` iteration, one `done`.
    Pre-#1346 this looped to the step budget (200 turn + 200 verifier calls,
    settling error)."""
    from backend.db.database import create_conversation

    cid = await create_conversation("agent chat")
    calls = {"turn": 0, "verify": 0}
    _install(monkeypatch, calls, verdict="fail")

    events = await collect(loop.run_agent(
        cid, "summarize commits", str(tmp_path),
        scheduled=True, include_history=False,
        policy="autonomous", allow_ask_user=False,
    ))
    types = [e["type"] for e in events]
    assert types.count("done") == 1
    assert "goal" not in types
    assert calls["verify"] == 0
    assert calls["turn"] == 1


@pytest.mark.asyncio
async def test_scheduled_fire_never_writes_session_goal(tmp_path, monkeypatch):
    """The fire prompt (agent prompt + standing instructions) must not land
    on the chat row as `session_goal` - the goal overlay would show it as
    the chat's objective."""
    from backend.db.database import create_conversation, get_conversation

    cid = await create_conversation("agent chat")
    calls = {"turn": 0, "verify": 0}
    _install(monkeypatch, calls)

    prompt = "You are a nightly summarizer.\nStanding instructions: be terse."
    await collect(loop.run_agent(
        cid, prompt, str(tmp_path),
        scheduled=True, include_history=False,
    ))
    row = await get_conversation(cid)
    goal = (row or {}).get("session_goal")
    assert not (goal or "").strip()


@pytest.mark.asyncio
async def test_scheduled_fire_does_not_adopt_stored_goal(tmp_path, monkeypatch):
    """A stored session_goal from an earlier interactive turn must not
    become the scheduled fire's verifier objective: the fire's local goal
    stays empty, so even a stale row cannot re-arm the verifier."""
    from backend.db.database import (
        create_conversation, get_conversation, update_conversation,
    )

    cid = await create_conversation("agent chat")
    await update_conversation(
        cid, session_goal="ship the quarterly report",
    )
    calls = {"turn": 0, "verify": 0}
    _install(monkeypatch, calls)

    await collect(loop.run_agent(
        cid, "fire prompt", str(tmp_path),
        scheduled=True, include_history=False,
    ))
    # The stored goal is untouched (no overwrite with the fire prompt),
    # and the verifier never ran against it.
    assert calls["verify"] == 0
    row = await get_conversation(cid)
    assert (row or {}).get("session_goal") == "ship the quarterly report"


@pytest.mark.asyncio
async def test_interactive_turn_still_verifies(tmp_path, monkeypatch):
    """Control: an interactive turn keeps the #844 verifier - one audit call
    for a passing verdict, and the prompt becomes the session goal."""
    from backend.db.database import create_conversation, get_conversation

    cid = await create_conversation("verify me")
    calls = {"turn": 0, "verify": 0}
    _install(monkeypatch, calls)

    events = await collect(loop.run_agent(
        cid, "Fix bug A", str(tmp_path),
    ))
    types = [e["type"] for e in events]
    assert types.count("done") == 1
    assert "goal" not in types          # pass on first audit: no goal event
    assert calls["verify"] == 1
    row = await get_conversation(cid)
    assert (row or {}).get("session_goal") == "Fix bug A"
