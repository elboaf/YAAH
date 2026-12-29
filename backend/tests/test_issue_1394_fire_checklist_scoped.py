"""#1394: a scheduled fire's checklist must not displace the goal's checklist.

The bug (surfaced by the CodeRabbit round on PR #1377): TodoWrite persisted
the fire's checklist to the conversation row's `session_todos` - the SAME
column the completion verifier (#1276 audit) and the goal overlay consume.
#1369 suppressed the fire's OBJECTIVE write but left the checklist write
landing: a row pairing the OLD saved goal with the NEW fire checklist - a
pair the agent never committed. A later interactive turn's audit could then
judge the fire's unrelated pending items as owed under the preserved goal.

Owner ruling (issue body, grill round): shape 1 - separate storage. A
scheduled fire's checklist gets its OWN column (`scheduled_todos`); the
verifier and the goal overlay read the goal scope (`session_todos`) only;
the fire's checklist is hidden from the overlay by design.

Covered here:
1. DB migration + round-trip for the `scheduled_todos` column.
2. Executor routing: scheduled=True writes `scheduled_todos`, leaves
   `session_todos` untouched; scheduled=False keeps the old write.
3. The regression the issue names: saved goal + fire checklist -> the
   verifier audit on a later turn sees the goal's OWN checklist, never the
   fire's.
4. Loop tail re-injection: a scheduled turn does not re-inject the fire's
   checklist into model context.
"""
import asyncio
import json

import pytest

from backend.agent import loop
from backend.agent import config as cfgmod
from backend.agent import todo as todo_mod
from backend.agent import tools as tools_mod
from backend.db import database


# ---------------------------------------------------------------- migration

@pytest.mark.asyncio
async def test_scheduled_todos_column_migrates_and_roundtrips():
    # Fresh DB: get_db runs SCHEMA + migrations, which must add the column.
    cid = await database.create_conversation("Fire checklist scope")
    row = await database.get_conversation(cid)
    assert "scheduled_todos" in row
    assert row["scheduled_todos"] is None

    items = [{"content": "step one", "status": "in_progress",
              "priority": "high"}]
    await database.update_conversation(
        cid, touch_updated_at=False, scheduled_todos=json.dumps(items)
    )
    row = await database.get_conversation(cid)
    assert json.loads(row["scheduled_todos"]) == items

    # Empty clears it to NULL (same invariant as session_todos).
    await database.update_conversation(
        cid, touch_updated_at=False, scheduled_todos=""
    )
    row = await database.get_conversation(cid)
    assert row["scheduled_todos"] is None


# ---------------------------------------------------------------- executor

@pytest.mark.asyncio
async def test_todowrite_scheduled_writes_fire_scope_only():
    """The scheduled posture routes the checklist to `scheduled_todos`;
    `session_todos` (the goal scope) stays untouched."""
    cid = await database.create_conversation("funnel routing")
    goal_items = [{"content": "goal step", "status": "pending",
                   "priority": "high"}]
    fire_items = [{"content": "fire step", "status": "in_progress",
                   "priority": "medium"}]
    await database.update_conversation(
        cid, touch_updated_at=False,
        session_todos=json.dumps(goal_items),
        session_goal="Original objective",
    )
    result = await tools_mod.EXECUTORS[todo_mod.TODO_WRITE_TOOL](
        workspace=".", conversation_id=cid, scheduled=True, todos=fire_items,
    )
    assert result["todos"] == fire_items
    row = await database.get_conversation(cid)
    assert json.loads(row["scheduled_todos"]) == fire_items
    assert json.loads(row["session_todos"]) == goal_items, (
        "scheduled TodoWrite displaced the goal checklist column"
    )
    assert row["session_goal"] == "Original objective"


@pytest.mark.asyncio
async def test_todowrite_interactive_still_writes_goal_scope():
    """Control: an interactive TodoWrite keeps writing `session_todos`."""
    cid = await database.create_conversation("interactive control")
    items = [{"content": "goal step", "status": "pending",
              "priority": "high"}]
    result = await tools_mod.EXECUTORS[todo_mod.TODO_WRITE_TOOL](
        workspace=".", conversation_id=cid, todos=items,
    )
    assert result["todos"] == items
    row = await database.get_conversation(cid)
    assert json.loads(row["session_todos"]) == items
    assert row["scheduled_todos"] is None


# ------------------------------------------------- the issue's regression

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


def _todowrite_turn(items):
    # One scripted stream's events: a TodoWrite tool call, then the stop.
    return [
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "tw1",
                "type": "function",
                "function": {
                    "name": todo_mod.TODO_WRITE_TOOL,
                    "arguments": json.dumps({"todos": items}),
                },
            }],
        },
        {"type": "content", "text": "Done"},
        {"type": "finish"},
    ]


@pytest.mark.asyncio
async def test_fire_checklist_never_reaches_the_verifier_audit(
    tmp_path, monkeypatch
):
    """The issue's regression: saved goal + fire with checklist -> the
    verifier audit on a LATER interactive turn sees the goal's own
    checklist, not the fire's.

    Turn 1 (scheduled): the fire writes a checklist through the real
    TodoWrite path. Turn 2 (interactive, verifier on): the audit's prompt
    must carry the goal's checklist only - the fire's items appear in no
    verifier prompt.
    """
    from backend.db.database import (
        create_conversation, get_conversation, update_conversation,
    )

    cid = await create_conversation("fire then audit")
    goal_items = [{"content": "goal step", "status": "pending",
                   "priority": "high"}]
    fire_items = [{"content": "fire step", "status": "in_progress",
                   "priority": "medium"}]
    await update_conversation(
        cid, touch_updated_at=False,
        session_goal="Original objective",
        session_todos=json.dumps(goal_items),
    )

    # --- Turn 1: a scheduled fire writes its own checklist.
    fire_scripts = [_todowrite_turn(fire_items)]

    async def fire_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        if not stream:
            return {"choices": [{"message": {"content": "Fire"}}]}
        return FakeStream(fire_scripts.pop(0) if fire_scripts
                          else [{"type": "content", "text": "Done"},
                                {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fire_chat)
    cfgmod.save_config({"memory": {"enabled": False}})

    events = await collect(loop.run_agent(
        cid, "nightly fire prompt", str(tmp_path),
        scheduled=True, include_history=False,
    ))
    # The fire settles naturally (the #1139 fixed profile: no verifier,
    # no gate - the run ends after the model's completion).
    assert [e["type"] for e in events].count("done") == 1, (
        "the fire did not settle: "
        + str([e.get("type") for e in events])
    )

    row = await get_conversation(cid)
    assert json.loads(row["scheduled_todos"]) == fire_items
    assert json.loads(row["session_todos"]) == goal_items, (
        "the fire displaced the goal checklist before the audit even ran"
    )

    # --- Turn 2: an interactive turn under the verifier. The audit reads
    # the goal scope only.
    verify_prompts: list[str] = []

    async def audit_chat(messages, tools=None, stream=True,
                         model="", effort=None, max_tokens=None):
        if not stream:
            first = messages[0]["content"]
            if "completion verifier" not in first:
                # The title call: answer instantly.
                return {"choices": [{"message": {"content": "Audit"}}]}
            verify_prompts.append(messages[1]["content"])
            return {"choices": [{"message": {"content": json.dumps({
                "passed": True, "reason": "evidence present",
                "nextAction": "",
            })}}]}
        return FakeStream([{"type": "content", "text": "All done"},
                           {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", audit_chat)

    events = await collect(loop.run_agent(cid, "continue the goal",
                                          str(tmp_path)))
    assert [e["type"] for e in events].count("done") == 1
    assert verify_prompts, "the audit must have run"
    # The audit's checklist block is the goal scope's list; the fire's
    # items must appear in NO verifier checklist block. (The transcript
    # replay can carry the fire's tool-call args - that is the turn's own
    # history, not the audit's checklist judgment.)
    import re
    for prompt in verify_prompts:
        assert "goal step" in prompt, (
            "the audit lost the goal's own checklist"
        )
        blocks = re.findall(r"<checklist>(.*?)</checklist>", prompt,
                            re.DOTALL)
        assert blocks, "the audit must carry the checklist block"
        for block in blocks:
            assert "fire step" not in block, (
                "the fire's checklist leaked into the verifier audit"
            )

    # The fire checklist never reached the goal scope, even after the turn.
    row = await get_conversation(cid)
    assert json.loads(row["session_todos"]) == goal_items
    assert json.loads(row["scheduled_todos"]) == fire_items


@pytest.mark.asyncio
async def test_fire_checklist_not_reinjected_into_model_context(
    tmp_path, monkeypatch
):
    """Loop tail re-injection: a scheduled turn re-injects the goal scope's
    checklist only. The fire's checklist is hidden - it never rides a tail
    message (owner ruling point 2: the visible surface is the goal scope
    alone)."""
    from backend.db.database import (
        create_conversation, update_conversation,
    )

    cid = await create_conversation("tail injection")
    goal_items = [{"content": "goal step", "status": "pending",
                   "priority": "high"}]
    await update_conversation(
        cid, touch_updated_at=False,
        session_goal="Original objective",
        session_todos=json.dumps(goal_items),
        scheduled_todos=json.dumps([{"content": "fire step",
                                     "status": "in_progress",
                                     "priority": "medium"}]),
    )

    seen_messages: list[list[dict]] = []

    async def capture_chat(messages, tools=None, stream=True,
                           model="", effort=None, max_tokens=None):
        if not stream:
            return {"choices": [{"message": {"content": "Tail"}}]}
        seen_messages.append(messages)
        return FakeStream([{"type": "content", "text": "Done"},
                           {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", capture_chat)
    cfgmod.save_config({"memory": {"enabled": False}})

    # include_history=True so the checklist tail is injected at all; the
    # scheduled posture still routes the injection through the goal scope.
    await collect(loop.run_agent(
        cid, "nightly fire prompt", str(tmp_path),
        scheduled=True, include_history=True,
    ))
    assert seen_messages, "the model must have been called"
    joined = json.dumps(seen_messages[0])
    assert "goal step" in joined, (
        "the goal checklist tail was not injected"
    )
    assert "fire step" not in joined, (
        "the fire's checklist leaked into model context via the tail"
    )