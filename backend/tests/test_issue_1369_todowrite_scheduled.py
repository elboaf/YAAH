"""#1369: a scheduled fire's TodoWrite objective write is suppressed.

#1346 guarded the DIRECT session_goal write on the scheduled posture;
the TodoWrite tool path was the writer it missed: a scheduled fire whose
model calls TodoWrite with an `objective` (e.g. echoing its own fire
prompt) landed the standing-instructions blob on the row as
`session_goal` - the goal overlay then showed the blob as the chat's
objective, and a later continuation turn adopted it.

Two layers are pinned here:
1. Schema side: a scheduled run never SEES the `objective` parameter
   (get_schemas(scheduled=True) drops it from TodoWrite's schema).
2. Executor side: even if the model still sends one (a stale schema, a
   hand-rolled call), the dispatch funnel carries the scheduled posture
   and the executor drops the objective - the checklist still persists.
"""
import json

import pytest

from backend.agent import loop
from backend.agent import config as cfgmod
from backend.agent import todo as todo_mod
from backend.agent import tools as tools_mod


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


def _install_todowrite(monkeypatch, scripts):
    """Fake model client: scripted event lists per call (test_access_modes
    precedent). Turn 1 emits ONE TodoWrite tool call carrying an
    `objective`; turn 2 finishes naturally."""
    async def fake_chat(messages, tools=None, stream=True,
                        model="", effort=None, max_tokens=None):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    cfgmod.save_config({"memory": {"enabled": False}})


def _todowrite_turn(objective):
    # One scripted stream's events: the tool call, then the natural stop.
    return [
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "tw1",
                "type": "function",
                "function": {
                    "name": todo_mod.TODO_WRITE_TOOL,
                    "arguments": json.dumps({
                        "todos": [{"content": "step one",
                                   "status": "in_progress",
                                   "priority": "high"}],
                        "objective": objective,
                    }),
                },
            }],
        },
        {"type": "content", "text": "Done"},
        {"type": "finish"},
    ]


@pytest.mark.asyncio
async def test_scheduled_fire_todowrite_objective_never_writes_session_goal(
    tmp_path, monkeypatch
):
    """The fire-prompt blob must not land on the row as session_goal via
    the TodoWrite tool path, even when the model sends an objective."""
    from backend.db.database import create_conversation, get_conversation

    cid = await create_conversation("agent chat")
    blob = "You are a nightly summarizer.\nStanding instructions: be terse."
    _install_todowrite(monkeypatch, [_todowrite_turn(blob)])

    events = await collect(loop.run_agent(
        cid, "nightly fire prompt", str(tmp_path),
        scheduled=True, include_history=False,
    ))
    types = [e["type"] for e in events]
    assert types.count("done") == 1, "the fire must settle normally"
    # The tool path actually ran (the write was attempted, not skipped).
    assert "tool_result" in types

    row = await get_conversation(cid)
    goal = (row or {}).get("session_goal") or ""
    assert not goal.strip(), (
        "scheduled fire left the fire-prompt blob on session_goal via "
        "TodoWrite: " + repr(goal[:140])
    )
    # #1394: the fire's checklist is fire-scoped - it lands in its OWN
    # column, never the goal checklist column.
    todos = json.loads((row or {}).get("scheduled_todos") or "[]")
    assert todos == [{"content": "step one", "status": "in_progress",
                      "priority": "high"}]
    assert (row or {}).get("session_todos") is None, (
        "scheduled fire displaced the goal checklist column"
    )


def test_scheduled_fire_todowrite_schema_has_no_objective():
    """Schema side: a scheduled run never SEES the objective parameter."""
    schemas = tools_mod.get_schemas(scheduled=True)
    tw = [s for s in schemas
          if s["function"]["name"] == todo_mod.TODO_WRITE_TOOL]
    assert tw, "TodoWrite must be offered on a scheduled run"
    params = tw[0]["function"]["parameters"]
    assert "objective" not in params.get("properties", {}), (
        "scheduled run still sees TodoWrite's objective parameter"
    )
    assert "todos" in params.get("properties", {})

    # Control: an interactive run keeps the parameter (#868).
    schemas = tools_mod.get_schemas(scheduled=False)
    tw = [s for s in schemas
          if s["function"]["name"] == todo_mod.TODO_WRITE_TOOL]
    assert "objective" in tw[0]["function"]["parameters"].get("properties", {})


@pytest.mark.asyncio
async def test_execute_tool_scheduled_drops_objective_keeps_todos():
    """Dispatch funnel: execute_tool(scheduled=True) reaches the executor
    with the posture; the checklist persists (fire-scoped, #1394), the goal
    does not."""
    from backend.db.database import (
        create_conversation, get_conversation, update_conversation,
    )

    cid = await create_conversation("funnel test")
    await update_conversation(cid, touch_updated_at=False,
                              session_goal="Original objective")
    items = [{"content": "Fix A", "status": "pending", "priority": "high"}]
    result = await tools_mod.execute_tool(
        todo_mod.TODO_WRITE_TOOL,
        {"todos": items, "objective": "fire prompt blob"},
        workspace=".", conversation_id=cid, scheduled=True,
    )
    assert result["todos"] == items
    assert result.get("objective") is None, (
        "scheduled funnel echoed a suppressed objective"
    )
    row = await get_conversation(cid)
    # #1394: the fire's checklist is fire-scoped - it lands in its own
    # column and never displaces the goal checklist.
    assert json.loads(row["scheduled_todos"]) == items
    assert row["session_todos"] is None, (
        "scheduled TodoWrite displaced the goal checklist column"
    )
    assert row["session_goal"] == "Original objective", (
        "scheduled TodoWrite clobbered the stored goal"
    )


@pytest.mark.asyncio
async def test_interactive_todowrite_still_writes_objective(tmp_path, monkeypatch):
    """Control: an interactive turn's TodoWrite objective still persists."""
    from backend.db.database import create_conversation, get_conversation

    cid = await create_conversation("agent chat")
    _install_todowrite(monkeypatch, [_todowrite_turn("Refined run summary")])

    await collect(loop.run_agent(
        cid, "fix bug A", str(tmp_path),
    ))
    row = await get_conversation(cid)
    # The interactive direct write sets the root prompt first; the
    # TodoWrite objective then refines it (#868).
    goal = (row or {}).get("session_goal") or ""
    assert goal == "Refined run summary", (
        "interactive TodoWrite objective did not persist: " + repr(goal)
    )


@pytest.mark.asyncio
async def test_delegated_scheduled_todowrite_preserves_goal_persists_checklist(
    tmp_path, monkeypatch
):
    """#1369 review round: the scheduled posture rides into delegated
    runs. A scheduled parent's sub-agent never SEES the TodoWrite
    `objective` parameter, and even a hand-rolled objective in the child's
    call is dropped at the funnel: the parent's stored goal survives and
    the child's checklist still persists (to the PARENT conversation, the
    row a sub-agent's chat-scoped tools resolve to)."""
    from backend.agent import config as cfgmod
    from backend.agent import subagents
    from backend.agent.todo import parse_todo_result
    from backend.db.database import (
        create_conversation, get_conversation, update_conversation,
    )

    cid = await create_conversation("scheduled parent")
    await update_conversation(cid, touch_updated_at=False,
                              session_goal="Original objective")

    # 1. Schema side: a scheduled sub-agent's advertised tools carry no
    #    objective parameter on TodoWrite.
    defn = subagents.get_agent_def("general-purpose")
    assert defn is not None
    tools = subagents._resolve_tools(defn, workspace=str(tmp_path),
                                     scheduled=True)
    tw = [t for t in tools
          if t["function"]["name"] == todo_mod.TODO_WRITE_TOOL]
    assert tw, "general-purpose must carry TodoWrite"
    assert "objective" not in tw[0]["function"]["parameters"].get(
        "properties", {}
    ), "scheduled sub-agent still sees TodoWrite's objective parameter"

    # 2. Executor side: the child's dispatch (run_sub_agent ->
    #    execute_tool) carries the posture - a hand-rolled objective in
    #    the child's call is dropped, the checklist persists.
    cfgmod.save_config({"memory": {"enabled": False}})
    items = [{"content": "child step", "status": "in_progress",
              "priority": "high"}]

    async def fake_chat(messages, tools=None, stream=True, **kw):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    scripts = [
        [{"type": "tool_calls", "tool_calls": [{
            "id": "c-tw", "type": "function",
            "function": {
                "name": todo_mod.TODO_WRITE_TOOL,
                "arguments": json.dumps({
                    "todos": items,
                    "objective": "fire prompt blob",
                }),
            },
        }]},
         {"type": "finish", "reason": "tool_calls"}],
        # Second turn: the child finishes naturally.
        [{"type": "content", "text": "checklist written"},
         {"type": "finish"}],
    ]
    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)

    result = await subagents.run_sub_agent(
        defn, "write the checklist", str(tmp_path),
        conversation_id=cid, scheduled=True,
    )
    assert result["status"] == "completed"

    row = await get_conversation(cid)
    assert row["session_goal"] == "Original objective", (
        "delegated scheduled TodoWrite clobbered the parent's goal"
    )
    # #1394: the delegated fire checklist is fire-scoped too - it lands in
    # its own column and never displaces the parent's goal checklist.
    stored = json.loads(row["scheduled_todos"])
    assert parse_todo_result({"todos": stored})[0] == items, (
        "the child checklist did not persist"
    )
    assert row["session_todos"] is None, (
        "delegated scheduled TodoWrite displaced the goal checklist column"
    )
