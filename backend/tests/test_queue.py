"""Queued messages + steering (issue #7): server-side per-conversation
queue, step-boundary injection, steer interruption, and end-of-run rules.
The fake model (installed on the loop's own module reference, the same
pattern test_agent.py uses) drives multi-step turns so the tests can
queue mid-run, steer, and assert the event tape + persisted transcript."""

import asyncio
import json

import pytest

from backend.agent import loop


class _FakeStream:
    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._wrap(self._events.pop(0))

    async def _wrap(self, e):
        return e


class FakeClient:
    """Two model steps: step 1 calls a bash tool, step 2 answers final."""

    def __init__(self, hook=None, step1_tools=True):
        self.calls = 0
        self.hook = hook  # async fn(client) run before step 1's stream opens
        self.step1_tools = step1_tools

    async def chat(self, messages, tools=None, stream=False, **kw):
        if self.calls == 0 and self.hook:
            self.calls += 1
            await self.hook(self)
            step1 = True
        else:
            self.calls += 1
            step1 = False
        if step1 and self.step1_tools:
            return _FakeStream(
                [
                    {
                        "type": "tool_calls",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "bash",
                                    "arguments": json.dumps(
                                        {"command": "echo tool ran"}
                                    ),
                                },
                            }
                        ],
                    },
                    {"type": "finish"},
                ]
            )
        return _FakeStream([{"type": "content", "text": "done"}, {"type": "finish"}])


class ModelError(Exception):
    pass


# The loop does `from backend.agent import model_client` - a real module
# (backend/agent/model_client.py) whose module-level `chat` the loop calls.
# The fake replaces that module's `chat` function (and ModelError stays
# real), so both attribute lookups hit the fake.
@pytest.fixture()
def patch_model(monkeypatch):
    import backend.agent.model_client as mc

    def _install(client):
        async def fake_chat(messages, tools=None, stream=False, model="", effort=""):
            return await client.chat(messages, tools=tools, stream=stream)

        monkeypatch.setattr(mc, "chat", fake_chat)

    return _install


async def _collect(gen):
    out = []
    async for line in gen:
        out.append(json.loads(line))
    return out


@pytest.mark.asyncio
async def test_queue_drains_at_step_boundary(patch_model, tmp_path):
    """A message queued mid-run lands as a real user turn between steps:
    persisted, announced (user_injected), and appended to model context."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("q7-boundary")

    async def queue_mid_run(client):
        loop.enqueue_message(cid, "check the logs too")

    patch_model(FakeClient(hook=queue_mid_run))

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))
    types = [e["type"] for e in events]
    assert "user_injected" in types
    inj = next(e for e in events if e["type"] == "user_injected")
    assert inj["text"] == "check the logs too"
    assert types[-1] == "done"
    # Persisted transcript: the injected user row lands right after the
    # assistant emission that carried the tool call (the tool RESULT row
    # persists after it - the injection fires at the start of the result
    # handling in the current wiring), then the final assistant row.
    rows = await get_messages(cid)
    roles = [r["role"] for r in rows]
    assert roles == ["user", "assistant", "user", "tool", "assistant"]


@pytest.mark.asyncio
async def test_steer_flag_is_per_conversation(tmp_path):
    """steer_agent flips only the target conversation's flag; unknown
    conversations report False."""
    from backend.db.database import create_conversation

    cid = await create_conversation("q7-steer")
    other = await create_conversation("q7-steer-other")
    loop._cancel_events[cid] = loop.asyncio.Event()
    loop._steer_flags[cid] = loop.asyncio.Event()
    try:
        assert loop.steer_agent(cid) is True
        assert loop._steer_flags[cid].is_set()
        assert loop.steer_agent(other) is False
    finally:
        loop._cancel_events.pop(cid, None)
        loop._steer_flags.pop(cid, None)


@pytest.mark.asyncio
async def test_steer_keeps_real_tool_result_and_labels_injection(patch_model, tmp_path):
    """#949: steering mid-tool must NOT kill the tool or fabricate an error
    result. The tool runs to its natural end, its REAL result is returned to
    the model, and the queued message lands right after it, framed as a
    labeled steer (re-prioritization, not a failure to recover from)."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("q7-steer-real-result")

    async def steer_mid_run(client):
        loop.enqueue_message(cid, "switch to the other approach")
        loop.steer_agent(cid)

    patch_model(FakeClient(hook=steer_mid_run))

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))
    results = [e for e in events if e["type"] == "tool_result"]
    assert len(results) == 1
    res = results[0]["result"]
    # The real result survives: no fabricated steer error.
    assert "error" not in res
    assert res.get("exit_code") == 0
    assert "tool ran" in res.get("output", "")
    inj = next(e for e in events if e["type"] == "user_injected")
    assert inj["text"] == "switch to the other approach"
    assert inj["steered"] is True
    assert [e["type"] for e in events][-1] == "done"

    # Persisted user row carries the steer marker so replay reframes it.
    rows = await get_messages(cid)
    steered_rows = [
        r for r in rows
        if r["role"] == "user" and (r.get("meta") or {}).get("steer")
    ]
    assert len(steered_rows) == 1
    assert steered_rows[0]["content"] == "switch to the other approach"


@pytest.mark.asyncio
async def test_steer_mid_tool_keeps_result_then_injects(patch_model, monkeypatch, tmp_path):
    """#949, the exact reported wound: the steer lands while a tool is
    RUNNING. The tool must not be killed - its real result returns to the
    model - and the queued message lands right after the result, labeled as
    a steer."""
    from backend.db.database import create_conversation

    cid = await create_conversation("q7-steer-mid-tool")

    async def _noop(client):
        return None

    real_execute = loop.execute_tool
    armed = {"done": False}

    async def steer_while_tool_runs(name, args, workspace, **kw):
        # Fire the steer while the (still-running) tool is in flight, then
        # let the real tool complete normally.
        if not armed["done"]:
            armed["done"] = True
            loop.enqueue_message(cid, "change of plan mid-tool")
            loop.steer_agent(cid)
            await asyncio.sleep(0.05)
        return await real_execute(name, args, workspace, **kw)

    monkeypatch.setattr(loop, "execute_tool", steer_while_tool_runs)
    patch_model(FakeClient(hook=_noop))

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))
    types = [e["type"] for e in events]
    tr_idx = types.index("tool_result")
    inj_idx = types.index("user_injected")
    # The REAL tool result comes first, the injection after it - never a
    # fabricated error replacing the result.
    assert tr_idx < inj_idx
    res = events[tr_idx]["result"]
    assert "error" not in res
    assert res.get("exit_code") == 0
    assert "tool ran" in res.get("output", "")
    inj = events[inj_idx]
    assert inj["text"] == "change of plan mid-tool"
    assert inj["steered"] is True
    assert types[-1] == "done"


@pytest.mark.asyncio
async def test_natural_completion_autosends_queued(patch_model, tmp_path):
    """Run ends naturally with a still-queued message: queued_autosend
    fires so the frontend can send it as a fresh turn."""
    from backend.db.database import create_conversation

    cid = await create_conversation("q7-auto")
    patch_model(FakeClient())
    loop.enqueue_message(cid, "what got done?")
    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))
    auto = [e for e in events if e["type"] == "queued_autosend"]
    assert len(auto) == 1
    assert auto[0]["items"][0]["text"] == "what got done?"


@pytest.mark.asyncio
async def test_hard_stop_holds_queue(patch_model, tmp_path):
    """A cancelled run holds the queue: no autosend, items remain queued."""
    from backend.db.database import create_conversation

    cid = await create_conversation("q7-stop")

    async def cancel_immediately(client):
        loop.cancel_agent(cid)

    patch_model(FakeClient(hook=cancel_immediately))
    loop.enqueue_message(cid, "held message")
    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))
    types = [e["type"] for e in events]
    assert "queued_autosend" not in types
    assert loop.queue_items(cid), "hard Stop must hold the queue"


@pytest.mark.asyncio
async def test_queue_shape_fifo_and_remove():
    loop._message_queues.clear()
    a = loop.enqueue_message(1, "first")
    b = loop.enqueue_message(1, "second")
    loop.enqueue_message(2, "other conv")
    assert [i["text"] for i in loop.queue_items(1)] == ["first", "second"]
    assert loop.remove_queued(1, b["id"]) is True
    assert loop.remove_queued(1, b["id"]) is False
    assert [i["text"] for i in loop.queue_items(1)] == [a["text"]]


async def test_steer_after_run_ended_returns_queued_items():
    """When the steer request arrives after the run ended, the queued items
    should be returned to the client so it can send them as a fresh turn (#460)."""
    from backend.main import app
    from backend.agent.loop import enqueue_message, queue_items, _steer_flags, _running_convs
    from fastapi.testclient import TestClient

    client = TestClient(app)

    conversation_id = 200
    enqueue_message(conversation_id, "queued message after run ended")

    # Simulate the run having ended (no steer flag set, not running)
    if conversation_id in _steer_flags:
        del _steer_flags[conversation_id]
    if conversation_id in _running_convs:
        del _running_convs[conversation_id]

    # The steer should return the queued items with run_ended=True
    response = client.post(f"/api/agent/{conversation_id}/steer")
    assert response.status_code == 200
    result = response.json()
    assert result["ok"] is True
    assert result["run_ended"] is True
    assert len(result["queued"]) == 1
    assert result["queued"][0]["text"] == "queued message after run ended"
