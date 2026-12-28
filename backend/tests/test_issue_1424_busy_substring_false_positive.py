import asyncio
import json

import pytest

from backend.agent import loop, wake


def _busy_line() -> str:
    """The real idle->busy claim refusal shape run_agent emits (#1373):
    top-level type=error, non-fatal, kind=busy."""
    return json.dumps({
        "type": "error", "message": "a turn is already running in this "
                                    "conversation",
        "fatal": False, "kind": "busy",
    })


def _false_positive_line() -> str:
    """A tool_start whose model-supplied args serialize to the refusal's
    quoted shape -- the #1424 false-positive shape."""
    return json.dumps({
        "type": "tool_start", "name": "spawn_agent", "call_id": "c1",
        "args": {"task": "watch queue",
                 "job": {"kind": "busy", "slot": 2}},
    })


def _compact_false_positive_line() -> str:
    """The compact-spacing twin: text content that echoes the quoted shape."""
    return json.dumps({
        "type": "content",
        "text": "note: \"kind\":\"busy\" appears here in prose",
    })


# ------------------------------------------------- parser unit checks

def test_busy_refusal_requires_top_level_fields():
    """A raw substring match false-positives on model-supplied args (#1424):
    only the top-level type=error/kind=busy event is the refusal."""
    import backend.agent.detached as detached

    for fn in (wake._busy_refusal, detached._busy_refusal):
        assert fn(_false_positive_line()) is False, "tool_start args false-positived"
        assert fn(_compact_false_positive_line()) is False, "compact text false-positived"
        assert fn(_busy_line()) is True, "the real refusal must still match"
        assert fn(json.dumps({"type": "tool_result", "result": {"kind": "busy"}})) is False
        assert fn("garbage busy not json") is False


def test_claim_refused_refusal_requires_top_level_fields():
    """The claim_refused twin is parsed the same way (#1424)."""
    import backend.agent.detached as detached

    real = json.dumps({
        "type": "error", "message": "edit lease held",
        "fatal": False, "kind": "claim_refused",
    })
    fp = json.dumps({
        "type": "tool_start", "name": "read_file", "call_id": "c1",
        "args": {"note": "lease held", "job": {"kind": "claim_refused"}},
    })
    fn = detached._claim_refused_refusal
    assert fn(fp) is False, "tool_start args false-positived"
    assert fn(real) is True, "the real refusal must still match"
    assert fn("garbage claim_refused not json") is False


# ------------------------------------------------- wake bridge end-to-end

@pytest.mark.asyncio
async def test_wake_stream_survives_busy_shaped_tool_args(monkeypatch):
    """The false positive must not re-enqueue the wake into the
    still-running conversation (#1424): the drain consumes past the
    false positive and the wake prompt lands in the queue exactly once
    -- at the REAL busy refusal, which is the stream's last event (the
    drain returns at it)."""
    from backend.db.database import create_conversation

    conv = await create_conversation("wake target", chat_type="chat")
    queued = []
    reached_real_refusal = []

    async def fake_run(cid, prompt, workspace, **kw):
        yield _false_positive_line()
        yield json.dumps({"type": "content", "text": "ok"})
        reached_real_refusal.append(True)
        yield _busy_line()

    monkeypatch.setattr(loop, "run_agent", fake_run)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    monkeypatch.setattr(
        loop, "enqueue_message",
        lambda cid, text, **kw: queued.append(text) or {"id": 1},
    )

    outcome = await wake._fire_wake(conv, "[wake] 1 new event(s)")
    assert outcome == "started"
    for _ in range(200):
        if not wake._run_tasks:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    # CodeRabbit review #1435: without this marker the queue assertion
    # below passes even under the ORIGINAL substring defect -- a drain
    # that abandoned the stream at the false positive would enqueue the
    # same text once. The marker proves the drain consumed PAST it.
    assert reached_real_refusal, (
        "the drain never reached the real busy refusal -- it abandoned "
        "the stream at the false-positive line"
    )
    assert queued == ["[wake] 1 new event(s)"], (
        f"expected exactly one real-refusal re-queue, got: {queued}"
    )


# ------------------------------------------------- detached end-to-end

@pytest.mark.asyncio
async def test_deliver_stream_survives_busy_shaped_tool_args(monkeypatch):
    """The notification twin (#1424): the false positive must not abandon
    the notification's stream; only the real busy refusal re-queues, and
    it does so exactly once."""
    import backend.agent.detached as detached
    import backend.db.database as dbmod
    import backend.main as main_mod

    queued = []
    reached_real_refusal = []

    async def fake_run(cid, text, *a, **kw):
        yield _false_positive_line()
        yield json.dumps({"type": "content", "text": "ok"})
        reached_real_refusal.append(True)
        yield _busy_line()

    async def fake_get_conversation(cid):
        return {"workspace": ""}

    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    monkeypatch.setattr(loop, "run_agent", fake_run)
    monkeypatch.setattr(
        loop, "enqueue_message",
        lambda cid, text, **kw: queued.append(text) or {"id": 1},
    )
    monkeypatch.setattr(dbmod, "get_conversation", fake_get_conversation)
    monkeypatch.setattr(
        main_mod, "_resolve_turn_scope", lambda conv: ("", None, ""),
    )

    outcome = await detached._deliver(7, "notification text", None)
    assert outcome == "started"
    for _ in range(200):
        if not detached._run_tasks:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    # CodeRabbit review #1435: same marker discipline as the wake twin --
    # the queue assertion alone passes under the original substring defect.
    assert reached_real_refusal, (
        "the drain never reached the real busy refusal -- it abandoned "
        "the stream at the false-positive line"
    )
    assert queued == ["notification text"], (
        f"expected exactly one real-refusal re-queue, got: {queued}"
    )
