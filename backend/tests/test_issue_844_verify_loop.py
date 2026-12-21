"""#844 Stage C: gate completion on the post-turn verifier, loop with
nextAction. Drives the real agent loop with a faked model client.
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


@pytest.mark.asyncio
async def test_verifier_blocks_done_until_passing(tmp_path, monkeypatch):
    """A failed verifier must NOT emit done — it surfaces a `goal` iteration
    title, loops, and only emits done once the verifier passes."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("verify me")
    ws = str(tmp_path)

    turn_scripts: asyncio.Queue = asyncio.Queue()
    verdicts: asyncio.Queue = asyncio.Queue()
    calls = {"turn": 0, "verify": 0}

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            # tool-less completion verifier
            calls["verify"] += 1
            content = await verdicts.get()
            return {"choices": [{"message": {"content": content}}]}
        calls["turn"] += 1
        events = await turn_scripts.get()
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    # Memory ships enabled by default (ADR-0037), and this test's user prose
    # ("Fix bug A", 3 words) passes the extraction no-prose gate - turn the
    # toggle off so the background writer cannot ride a tool-less model call
    # and inflate the turn/verify counters.
    cfgmod.save_config({"memory": {"enabled": False}})

    # Turn 1: model calls a real tool; Turn 2/3: model finishes (no tools).
    await turn_scripts.put([
        {"type": "tool_calls", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "bash",
                          "arguments": json.dumps({"command": "echo work"})}},
        ]},
    ])
    await turn_scripts.put([{"type": "content", "text": "Done the work"},
                            {"type": "finish"}])
    await turn_scripts.put([{"type": "content", "text": "Finished"},
                            {"type": "finish"}])

    # Verifier: fail once (with a nextAction), then pass.
    await verdicts.put(json.dumps({
        "passed": False, "reason": "no evidence yet",
        "nextAction": "write the file",
    }))
    await verdicts.put(json.dumps({
        "passed": True, "reason": "evidence present", "nextAction": "",
    }))

    events = await collect(loop.run_agent(cid, "Fix bug A", ws))
    types = [e["type"] for e in events]

    # done emitted exactly once, AFTER the verification_failed goal.
    assert types.count("done") == 1
    gi, di = types.index("goal"), types.index("done")
    assert events[gi]["phase"] == "verification_failed"
    assert gi < di
    # 3 turn calls (tool, finish, finish) + 2 verifier calls (fail, pass).
    assert calls["turn"] == 3
    assert calls["verify"] == 2

    goal = next(e for e in events if e["type"] == "goal")
    assert goal["passed"] is False
    assert goal["nextAction"] == "write the file"


@pytest.mark.asyncio
async def test_verifier_pass_first_try_emits_no_goal(tmp_path, monkeypatch):
    """When the verifier passes on the first audit, no `goal` event fires and
    the turn completes directly — the common case stays cheap."""
    from backend.db.database import create_conversation

    cid = await create_conversation("verify ok")
    ws = str(tmp_path)

    turn_scripts: asyncio.Queue = asyncio.Queue()
    verdicts: asyncio.Queue = asyncio.Queue()
    calls = {"turn": 0, "verify": 0}

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            calls["verify"] += 1
            content = await verdicts.get()
            return {"choices": [{"message": {"content": content}}]}
        calls["turn"] += 1
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    await turn_scripts.put([{"type": "content", "text": "All done"},
                            {"type": "finish"}])
    await verdicts.put(json.dumps({
        "passed": True, "reason": "done", "nextAction": "",
    }))

    events = await collect(loop.run_agent(cid, "do the thing", ws))
    types = [e["type"] for e in events]
    assert types.count("goal") == 0
    assert types.count("done") == 1
    assert calls["verify"] == 1


@pytest.mark.asyncio
async def test_verifier_infra_error_fails_open(tmp_path, monkeypatch):
    """A verifier infra error (provider failure) must NOT wedge the turn —
    it fails open and the turn completes."""
    from backend.db.database import create_conversation

    cid = await create_conversation("verify flaky")
    ws = str(tmp_path)

    turn_scripts: asyncio.Queue = asyncio.Queue()
    chat_calls = {"n": 0}

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        chat_calls["n"] += 1
        if not stream:
            # verifier: raise like a provider failure — verify() must catch
            # it and fail open.
            from backend.agent import model_client
            raise model_client.ModelError("500 server error")
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    await turn_scripts.put([{"type": "content", "text": "Done"},
                            {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "finish it", ws))
    types = [e["type"] for e in events]
    assert types.count("done") == 1
    assert "goal" not in types          # no failed-iteration gate
    assert chat_calls["n"] == 2         # one turn + one (failed) verifier


@pytest.mark.asyncio
async def test_verifier_disabled_never_calls_verifier(tmp_path, monkeypatch):
    """completion_verifier=False restores the old behavior: the turn ends on
    the model's own stop, with no verifier call and no goal event."""
    from backend.db.database import create_conversation

    cid = await create_conversation("no verify")
    ws = str(tmp_path)

    turn_scripts: asyncio.Queue = asyncio.Queue()
    calls = {"turn": 0, "verify": 0}

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            calls["verify"] += 1
            return {"choices": [{"message": {"content": '{"passed": false}'}}]}
        calls["turn"] += 1
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    # Disable via config (DEFAULTS + the override).
    def disabled_cfg(**_):
        cfg = dict(cfgmod.DEFAULTS)
        cfg["completion_verifier"] = False
        return cfg
    monkeypatch.setattr(loop, "load_config", disabled_cfg)

    await turn_scripts.put([{"type": "content", "text": "Done"},
                            {"type": "finish"}])
    events = await collect(loop.run_agent(cid, "go", ws))
    types = [e["type"] for e in events]
    assert types.count("done") == 1
    assert "goal" not in types
    assert calls["verify"] == 0          # verifier never invoked


def _objective_capture():
    """A fake_chat that records every call's messages, plus a turn queue.

    Only the model *turn* consumes a scripted stream; the verifier and the
    best-effort title call are non-streaming dict responses (they must not
    drain the turn queue — otherwise the verifier blocks on an empty queue and
    the turn never completes). The verifier is faked to pass so the loop
    finishes after the single scripted turn.
    """
    calls: list[list] = []
    turn_scripts: asyncio.Queue = asyncio.Queue()

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        calls.append([dict(m) for m in messages])
        if not stream:
            return {"choices": [{"message": {"content": '{"passed": true}'}}]}
        return FakeStream(await turn_scripts.get())

    return calls, turn_scripts, fake_chat


def _cfg(**overrides):
    cfg = dict(cfgmod.DEFAULTS)
    cfg.update(overrides)
    return cfg


@pytest.mark.asyncio
async def test_objective_tail_absent_when_verifier_disabled(tmp_path, monkeypatch):
    """#844 Stage C (CodeRabbit finding): the durable objective rides a tail
    message ONLY when the verifier is on. With completion_verifier=False the
    prompt must be byte-identical to the pre-#844 shape — no <objective> tail
    appended, so an off verifier leaves the prompt unchanged."""
    from backend.db.database import create_conversation

    cid = await create_conversation("no tail when off")
    ws = str(tmp_path)
    calls, turn_scripts, fake_chat = _objective_capture()

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    monkeypatch.setattr(loop, "load_config", lambda **k: _cfg(completion_verifier=False))

    await turn_scripts.put([{"type": "content", "text": "Done"},
                            {"type": "finish"}])
    await collect(loop.run_agent(cid, "Fix bug A", ws))

    for call in calls:
        assert not any(
            "<objective>" in (m.get("content") or "") for m in call
        ), "objective tail must not be injected when the verifier is off"


@pytest.mark.asyncio
async def test_objective_tail_present_when_verifier_enabled(tmp_path, monkeypatch):
    """The inverse: with the verifier on, the durable objective IS injected as
    a tail message — the gate is not simply 'always absent'."""
    from backend.db.database import create_conversation

    cid = await create_conversation("tail when on")
    ws = str(tmp_path)
    calls, turn_scripts, fake_chat = _objective_capture()

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    monkeypatch.setattr(loop, "load_config", lambda **k: _cfg(completion_verifier=True))

    await turn_scripts.put([{"type": "content", "text": "Done"},
                            {"type": "finish"}])
    await collect(loop.run_agent(cid, "Fix bug A", ws))

    assert calls, "expected at least one model call"
    assert any(
        "<objective>" in (m.get("content") or "")
        for call in calls
        for m in call
    ), "objective tail must be injected when the verifier is on"


@pytest.mark.asyncio
async def test_whitespace_prompt_clears_persisted_goal(tmp_path, monkeypatch):
    """#844 (CodeRabbit finding): an empty/whitespace prompt must CLEAR the
    durable goal. The loop passes the (empty) string straight to
    update_conversation — a bare None would be dropped by the write path and
    leave a stale goal behind."""
    from backend.db.database import (
        create_conversation,
        get_conversation,
        update_conversation,
    )

    cid = await create_conversation("clear me")
    ws = str(tmp_path)
    await update_conversation(cid, session_goal="old durable goal")
    assert (await get_conversation(cid))["session_goal"] == "old durable goal"

    calls, turn_scripts, fake_chat = _objective_capture()
    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    monkeypatch.setattr(loop, "load_config", lambda **k: _cfg())

    # A whitespace-only prompt resolves to an empty objective.
    await turn_scripts.put([{"type": "content", "text": "ok"},
                            {"type": "finish"}])
    await collect(loop.run_agent(cid, "   ", ws))

    assert (await get_conversation(cid))["session_goal"] is None, (
        "an empty prompt must clear the durable goal to NULL"
    )


# ---------------------------------------------------------------------------
# #848 review follow-ups
# ---------------------------------------------------------------------------


def test_verifier_transcript_shows_tool_calls_and_links_results():
    """The verifier audits tool work, so the transcript renders each
    assistant tool call with its name and serialized arguments, and pairs
    each result back to the call it answers by tool_call_id (#848 review)."""
    messages = [
        {
            "role": "assistant",
            "content": "calling the tool",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "arguments": '{"command": "echo hi"}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "hi"},
    ]
    t = loop._build_verifier_transcript(messages, "")
    assert "[tool call: bash {\"command\": \"echo hi\"}]" in t
    assert "[tool result: bash]" in t
    assert "hi" in t


@pytest.mark.asyncio
async def test_verifier_usage_recorded_in_cost_total(tmp_path, monkeypatch):
    """The verifier is a real billed call: its provider usage is recorded in
    the conversation cost total, once (#848 review)."""
    from backend.db import database

    cid = await database.create_conversation("usage me")
    ws = str(tmp_path)

    async def fake_chat(messages, tools=None, stream=True, **kw):
        if not stream:
            # verifier call: pass, with billed usage
            return {
                "choices": [{"message": {"content": json.dumps(
                    {"passed": True, "reason": "done", "nextAction": ""})}}],
                "usage": {"cost": 0.01, "completion_tokens": 42},
            }
        # turn call: finishes with no usage of its own
        return FakeStream([{"type": "content", "text": "done"},
                           {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    captured = []

    async def _capture(conversation_id, cost, completion_tokens):
        captured.append((conversation_id, cost, completion_tokens))

    monkeypatch.setattr(loop, "add_conversation_cost", _capture)

    events = await collect(loop.run_agent(cid, "Fix bug A", ws))
    assert [e["type"] for e in events].count("done") == 1
    # The turn contributed no usage, so the only recorded spend is the
    # verifier's.
    assert captured == [(cid, 0.01, 42)]


@pytest.mark.asyncio
async def test_verifier_infra_error_records_no_usage(tmp_path, monkeypatch):
    """An infra-error verifier response carries no usage and must not record
    any spend (#848 review)."""
    from backend.db import database

    cid = await database.create_conversation("usage me")
    ws = str(tmp_path)

    async def fake_chat(messages, tools=None, stream=True, **kw):
        if not stream:
            # verifier: infra error, no usage
            return {"error": True, "reason": "boom"}
        return FakeStream([{"type": "content", "text": "done"},
                           {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    captured = []

    async def _capture(conversation_id, cost, completion_tokens):
        captured.append((conversation_id, cost, completion_tokens))

    monkeypatch.setattr(loop, "add_conversation_cost", _capture)

    events = await collect(loop.run_agent(cid, "Fix bug A", ws))
    assert [e["type"] for e in events].count("done") == 1
    # The turn contributed no usage and the infra-error verifier recorded
    # none.
    assert captured == []


@pytest.mark.asyncio
async def test_failed_verifier_persists_goal_row(tmp_path, monkeypatch):
    """#848 (follow-up): the failed-verification goal row is persisted so a
    reload's iteration count still includes it (the count is derived from
    saved {goal:{...}} rows). The streamed event is unchanged."""
    from backend.db.database import (
        create_conversation,
        get_messages,
        update_conversation,
    )

    cid = await create_conversation("persist the goal")
    await update_conversation(cid, session_goal="do the thing")
    ws = str(tmp_path)

    turn_scripts: asyncio.Queue = asyncio.Queue()
    verdicts: asyncio.Queue = asyncio.Queue()

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            content = await verdicts.get()
            return {"choices": [{"message": {"content": content}}]}
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    # Turn 1 (fails the verifier) and the steered re-run Turn 2 (passes).
    await turn_scripts.put([{"type": "content", "text": "Done"},
                            {"type": "finish"}])
    await turn_scripts.put([{"type": "content", "text": "Finished"},
                            {"type": "finish"}])
    await verdicts.put(json.dumps({
        "passed": False, "reason": "no evidence yet",
        "nextAction": "write the file",
    }))
    await verdicts.put(json.dumps({
        "passed": True, "reason": "evidence present", "nextAction": "",
    }))

    events = await collect(loop.run_agent(cid, "Fix bug A", ws))
    # The streamed event is unchanged (still carries the verdict fields).
    goal_ev = next(e for e in events if e["type"] == "goal")
    assert goal_ev["phase"] == "verification_failed"
    assert goal_ev["nextAction"] == "write the file"

    # The goal row is persisted as a system row so a reload counts it.
    persisted = await get_messages(cid)
    goal_rows = [
        json.loads(m["content"])
        for m in persisted
        if m["role"] == "system" and m["content"].strip().startswith("{")
    ]
    assert any(
        "goal" in row and row["goal"].get("phase") == "verification_failed"
        for row in goal_rows
    ), "failed-verification goal row must be persisted"


async def _drain_until(agent_gen, last_types):
    """Collect events until one of `last_types` arrives, then close the
    generator (releasing the conversation claim) and return the events."""
    out = []
    try:
        async for e in agent_gen:
            ev = json.loads(e)
            out.append(ev)
            if ev["type"] in last_types:
                break
    finally:
        await agent_gen.aclose()
    return out


@pytest.mark.asyncio
async def test_stop_during_checkpoint_save_settles_turn_as_stopped(
    tmp_path, monkeypatch,
):
    """A Stop pressed during the turn-end slotcache checkpoint must settle
    the turn as `stopped` right away. The checkpoint save POST runs with a
    30 s timeout and probes add more delay - an UNRACED inline await holds
    the run hostage past Stop. Successful checkpoints must stay awaited,
    and the cancelled save attempt must be torn down, not orphaned.

    #1148 kept the checkpoint BEFORE the auxiliary completions (the
    targeting fix moved the save to the conversation's tracked slot,
    not the ordering), so by the Stop the verifier has NOT run yet -
    the test's invariant is that the CANCELLED checkpoint settles the
    turn, and that the aux calls after it never fire."""
    import backend.agent.slotcache as slotcache
    from backend.db.database import create_conversation, update_conversation

    cid = await create_conversation("stop during checkpoint")
    await update_conversation(cid, session_goal="do the thing")
    ws = str(tmp_path)

    calls = {"flush": 0, "flush_done": 0}
    in_checkpoint = asyncio.Event()

    async def fake_flush(**kwargs):
        calls["flush"] += 1
        in_checkpoint.set()
        # Only a Stop (cancellation of the awaited task) can end this -
        # production's save POST behaves the same way (30 s timeout).
        await asyncio.sleep(3600)
        calls["flush_done"] += 1

    # The loop calls through its own module global (backend.agent.slotcache).
    monkeypatch.setattr(loop.slotcache, "flush", fake_flush)

    verifier_calls = {"n": 0}

    async def fake_verifier(*a, **k):
        # #1148: the checkpoint runs BEFORE the verifier, so a Stop
        # inside the flush means the verifier never runs.
        verifier_calls["n"] += 1
        return {"passed": True, "error": None, "usage": None}

    monkeypatch.setattr(loop.verify, "run_completion_verifier", fake_verifier)

    async def fake_chat(messages, tools=None, stream=True, model="",
                        effort=None, max_tokens=None):
        return FakeStream(
            [{"type": "content", "text": "Done"}, {"type": "finish"}]
        )

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    agent_gen = loop.run_agent(cid, "Fix bug A", ws)
    drained = asyncio.create_task(_drain_until(agent_gen, {"done", "stopped"}))
    # Deterministic ordering: stop only once the turn is INSIDE the
    # checkpoint await (a fixed sleep races the turn's setup latency and
    # the cancel gets consumed by the earlier model-call race instead).
    await asyncio.wait_for(in_checkpoint.wait(), 5)
    loop._cancel_events[cid].set()
    events = await asyncio.wait_for(drained, 5)

    types = [e["type"] for e in events]
    # The turn settles as a user stop - no done, no hang. The checkpoint
    # precedes the verifier (#1148's ordering: save the clean prefix
    # before any aux completion can reuse the slot), so the Stop inside
    # the flush means the verifier never ran.
    assert types.count("stopped") == 1
    assert "done" not in types
    assert calls["flush"] == 1, "checkpoint must have been reached"
    assert calls["flush_done"] == 0, "the save attempt must be torn down"
    assert verifier_calls["n"] == 0, "the verifier runs after the checkpoint"

@pytest.mark.asyncio
async def test_stop_during_post_task_refresh_settles_turn_as_stopped(
    tmp_path, monkeypatch,
):
    """#971 review: the post-task refresh waits on the per-slot lock a
    sibling gate can hold during probe/restore work. A Stop pressed
    during that wait must settle the turn as `stopped` right away - an
    unraced await held the run hostage past the lock. A refresh that
    finishes first is still fully awaited (the next gate depends on it)."""
    from backend.db.database import create_conversation

    cid = await create_conversation("stop during refresh")
    ws = str(tmp_path)

    calls = {"refresh": 0, "refresh_done": 0}
    in_refresh = asyncio.Event()

    async def fake_refresh(**kwargs):
        calls["refresh"] += 1
        in_refresh.set()
        # Only a Stop (cancellation of the awaited task) can end this -
        # production's lock wait behaves the same way (a sibling gate
        # holds the slot lock during probe/restore work).
        await asyncio.sleep(3600)
        calls["refresh_done"] += 1

    monkeypatch.setattr(loop.slotcache, "refresh_post_task", fake_refresh)

    async def fake_chat(messages, tools=None, stream=True, model="",
                        effort=None, max_tokens=None):
        if not stream:
            # The title call: answer instantly so the turn reaches the
            # refresh quickly.
            return {"choices": [{"message": {"content": "Stop Test"}}]}
        return FakeStream(
            [{"type": "content", "text": "Done"}, {"type": "finish"}]
        )

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    agent_gen = loop.run_agent(cid, "Fix bug A", ws)
    drained = asyncio.create_task(_drain_until(agent_gen, {"done", "stopped"}))
    # Deterministic ordering: stop only once the turn is INSIDE the
    # refresh await.
    await asyncio.wait_for(in_refresh.wait(), 5)
    loop._cancel_events[cid].set()
    events = await asyncio.wait_for(drained, 5)

    types = [e["type"] for e in events]
    # The turn settles as a user stop - no done, no hang.
    assert types.count("stopped") == 1
    assert "done" not in types
    assert calls["refresh"] == 1, "the refresh must have been reached"
    assert calls["refresh_done"] == 0, "the refresh attempt must be torn down"


# ------------------------------------------------- checklist audit (#1276)

@pytest.mark.asyncio
async def test_verifier_prompt_includes_checklist_block(tmp_path, monkeypatch):
    """#1276: the audit prompt carries the durable TodoWrite checklist as a
    second untrusted block; an owed item with no evidence fails the audit."""
    from backend.db.database import (
        create_conversation, get_messages, update_conversation,
    )

    cid = await create_conversation("Pause the video please")
    ws = str(tmp_path)
    items = [
        {"content": "Pause the video", "status": "pending", "priority": "high"},
        {"content": "Close the tab", "status": "completed", "priority": "low"},
    ]
    await update_conversation(
        cid, touch_updated_at=False, session_todos=json.dumps(items)
    )

    turn_scripts: asyncio.Queue = asyncio.Queue()
    verdicts: asyncio.Queue = asyncio.Queue()
    verify_prompts: list[str] = []

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            first = messages[0]["content"]
            if "completion verifier" not in first:
                # The title call: answer instantly.
                return {"choices": [{"message": {"content": "Pause It"}}]}
            verify_prompts.append(messages[1]["content"])
            content = await verdicts.get()
            return {"choices": [{"message": {"content": content}}]}
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    cfgmod.save_config({"memory": {"enabled": False}})

    await turn_scripts.put([
        {"type": "content", "text": "Done, everything is finished"},
        {"type": "finish"},
    ])
    # The audit fails: the pending item has no action evidence in the turn.
    await verdicts.put(json.dumps({
        "passed": False, "reason": "pending item unevidenced",
        "nextAction": "", "owedItems": ["Pause the video"],
    }))
    # Re-verify (same owed item still pending, still unevidenced) -> block.
    await verdicts.put(json.dumps({
        "passed": False, "reason": "still owed",
        "nextAction": "Pause the video with the media controls",
        "owedItems": ["Pause the video"],
    }))
    # The nudged second turn finishes; the re-audit passes.
    await turn_scripts.put([
        {"type": "content", "text": "Paused it now"},
        {"type": "finish"},
    ])
    await verdicts.put(json.dumps({
        "passed": True, "reason": "evidence present", "nextAction": "",
    }))

    events = await collect(loop.run_agent(cid, "Pause the video please", ws))
    types = [e["type"] for e in events]

    assert "<checklist>" in verify_prompts[0]
    assert "- [pending] Pause the video" in verify_prompts[0]
    assert types.count("done") == 1
    goal = next(e for e in events if e["type"] == "goal")
    assert goal["phase"] == "verification_failed"
    # The nudge names WHAT is owed.
    assert "Pause the video" in goal["nextAction"]


@pytest.mark.asyncio
async def test_checklist_reverify_clears_false_owed_item(tmp_path, monkeypatch):
    """#1276: a failed audit naming owed items gets ONE re-check against the
    transcript + the current checklist row. When the re-check passes, the
    false owed item is cleared and the turn completes WITHOUT a goal event
    and WITHOUT an extra agent step - the cleared verdict falls through to
    the done path of the ORIGINAL attempt (#1280 review: the old `continue`
    skipped completion and burned a step on max_steps=1)."""
    from backend.db.database import (
        create_conversation, update_conversation,
    )

    cid = await create_conversation("Do the task")
    ws = str(tmp_path)
    items = [
        {"content": "Pause the video", "status": "pending", "priority": "high"},
    ]
    await update_conversation(
        cid, touch_updated_at=False, session_todos=json.dumps(items)
    )

    turn_scripts: asyncio.Queue = asyncio.Queue()
    verdicts: asyncio.Queue = asyncio.Queue()
    calls = {"verify": 0}

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            first = messages[0]["content"]
            if "completion verifier" not in first:
                # The title call: answer instantly.
                return {"choices": [{"message": {"content": "Do It"}}]}
            calls["verify"] += 1
            content = await verdicts.get()
            return {"choices": [{"message": {"content": content}}]}
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    cfgmod.save_config({"memory": {"enabled": False}})

    await turn_scripts.put([
        {"type": "content", "text": "All done"},
        {"type": "finish"},
    ])
    # First audit: fails, names the owed item (the hallucinated owed item).
    await verdicts.put(json.dumps({
        "passed": False, "reason": "owed", "nextAction": "do it",
        "owedItems": ["Pause the video"],
    }))
    # Re-verify: passes - the evidence was there all along. The cleared
    # verdict completes the turn: NO second agent turn is scripted.
    await verdicts.put(json.dumps({
        "passed": True, "reason": "evidence present", "nextAction": "",
    }))

    events = await collect(loop.run_agent(cid, "Do the task", ws))
    types = [e["type"] for e in events]

    # The false owed item cleared: no goal event, the turn completes, and
    # exactly two verifier calls ran (audit + re-check) with ONE agent turn.
    assert types.count("goal") == 0
    assert types.count("done") == 1
    assert calls["verify"] == 2


@pytest.mark.asyncio
async def test_checklist_goal_level_failure_blocks_without_reverify(tmp_path, monkeypatch):
    """#1276: a failed audit with NO named owed items (a goal-level failure)
    keeps the original verdict - no re-check call, no widened gate."""
    from backend.db.database import create_conversation

    cid = await create_conversation("Do the task")
    ws = str(tmp_path)

    turn_scripts: asyncio.Queue = asyncio.Queue()
    verdicts: asyncio.Queue = asyncio.Queue()
    calls = {"verify": 0}

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            first = messages[0]["content"]
            if "completion verifier" not in first:
                # The title call: answer instantly.
                return {"choices": [{"message": {"content": "Do It"}}]}
            calls["verify"] += 1
            content = await verdicts.get()
            return {"choices": [{"message": {"content": content}}]}
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    cfgmod.save_config({"memory": {"enabled": False}})

    await turn_scripts.put([
        {"type": "content", "text": "Done"},
        {"type": "finish"},
    ])
    await verdicts.put(json.dumps({
        "passed": False, "reason": "objective not met",
        "nextAction": "finish the objective",
    }))
    # The nudged second turn finishes; the post-nudge audit passes.
    await turn_scripts.put([
        {"type": "content", "text": "Done for real"},
        {"type": "finish"},
    ])
    await verdicts.put(json.dumps({
        "passed": True, "reason": "ok", "nextAction": "",
    }))

    events = await collect(loop.run_agent(cid, "Do the task", ws))
    types = [e["type"] for e in events]
    goal = next(e for e in events if e["type"] == "goal")
    assert goal["phase"] == "verification_failed"
    assert goal["nextAction"] == "finish the objective"
    # No checklist persisted -> no owed items -> no re-check: turn-1 audit
    # fails (goal-level, no re-check), the post-nudge audit passes.
    assert calls["verify"] == 2


@pytest.mark.asyncio
async def test_checklist_reverify_unconfirmed_fail_keeps_goal_verdict(
    tmp_path, monkeypatch
):
    """#1280 review: when the re-check still fails but names NO item the
    first audit owed, the first verdict's goal-level failure governs - the
    loop keeps it verbatim (goal row + nudge) instead of converting a valid
    negative verdict into an error sentinel that silently clears it."""
    from backend.db.database import create_conversation, update_conversation

    cid = await create_conversation("Do the task")
    ws = str(tmp_path)
    items = [
        {"content": "Pause the video", "status": "pending", "priority": "high"},
    ]
    await update_conversation(
        cid, touch_updated_at=False, session_todos=json.dumps(items)
    )

    turn_scripts: asyncio.Queue = asyncio.Queue()
    verdicts: asyncio.Queue = asyncio.Queue()
    calls = {"verify": 0}

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            first = messages[0]["content"]
            if "completion verifier" not in first:
                return {"choices": [{"message": {"content": "Do It"}}]}
            calls["verify"] += 1
            content = await verdicts.get()
            return {"choices": [{"message": {"content": content}}]}
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    cfgmod.save_config({"memory": {"enabled": False}})

    await turn_scripts.put([
        {"type": "content", "text": "Done"},
        {"type": "finish"},
    ])
    # First audit: fails, names an owed item.
    await verdicts.put(json.dumps({
        "passed": False, "reason": "owed", "nextAction": "do it",
        "owedItems": ["Pause the video"],
    }))
    # Re-check: STILL fails, but names a DIFFERENT item - not confirmed.
    await verdicts.put(json.dumps({
        "passed": False, "reason": "still owed", "nextAction": "other thing",
        "owedItems": ["Something else"],
    }))
    # The nudged second turn finishes; the post-nudge audit passes.
    await turn_scripts.put([
        {"type": "content", "text": "Done for real"},
        {"type": "finish"},
    ])
    await verdicts.put(json.dumps({
        "passed": True, "reason": "ok", "nextAction": "",
    }))

    events = await collect(loop.run_agent(cid, "Do the task", ws))
    types = [e["type"] for e in events]

    # The FIRST verdict governs: the goal row carries its reason and
    # nextAction (with the owed item folded in), not the re-check's.
    goal = next(e for e in events if e["type"] == "goal")
    assert goal["phase"] == "verification_failed"
    assert goal["reason"] == "owed"
    assert "do it" in goal["nextAction"]
    assert "Pause the video" in goal["nextAction"]
    # audit + re-check + post-nudge audit.
    assert calls["verify"] == 3


@pytest.mark.asyncio
async def test_audit_uses_objective_from_the_same_row_as_checklist(
    tmp_path, monkeypatch
):
    """#1280 review: a TodoWrite this turn that refined session_goal in the
    same write that replaced the checklist must not leave the audit judging
    a (new checklist, old objective) pair - the audit re-reads the objective
    from the row the checklist came from."""
    from backend.db.database import create_conversation, update_conversation

    cid = await create_conversation("Do the task")
    ws = str(tmp_path)

    turn_scripts: asyncio.Queue = asyncio.Queue()
    verdicts: asyncio.Queue = asyncio.Queue()
    audit_objectives: list[str] = []

    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            first = messages[0]["content"]
            if "completion verifier" not in first:
                return {"choices": [{"message": {"content": "Do It"}}]}
            audit_objectives.append(messages[1]["content"])
            content = await verdicts.get()
            return {"choices": [{"message": {"content": content}}]}
        # The turn's agent call: simulate a mid-turn TodoWrite that refined
        # the objective AND replaced the checklist in the same write.
        from backend.db import database
        await database.update_conversation(
            cid,
            touch_updated_at=False,
            session_todos=json.dumps([
                {"content": "refined item", "status": "pending",
                 "priority": "high"},
            ]),
            session_goal="Do the task, but only the video part",
        )
        return FakeStream(await turn_scripts.get())

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    cfgmod.save_config({"memory": {"enabled": False}})

    await turn_scripts.put([
        {"type": "content", "text": "Done"},
        {"type": "finish"},
    ])
    await verdicts.put(json.dumps({
        "passed": True, "reason": "ok", "nextAction": "",
    }))

    events = await collect(loop.run_agent(cid, "Do the task", ws))
    assert any(e["type"] == "done" for e in events)
    # The audit ran with the REFINED objective - the same row revision the
    # checklist came from.
    assert audit_objectives
    assert "only the video part" in audit_objectives[0]
