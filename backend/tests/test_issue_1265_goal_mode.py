"""Goal mode (issue #1265) - the acceptance criteria settled in the grill
round:

- goal round-trip: editor (POST/PATCH /api/agents) and the goal tool write
  the row; the view reads it back.
- completion resets on goal change (decision 1).
- completion cancels timers with a transcript note (decision 6).
- decision-prompt shape: the delimited Goal mode block is present with a
  goal, absent without (byte-identical fire prompt otherwise).
- progress injection reflects TodoWrite state (session_todos).
- completed goals render as cheap no-op reports; the agent stays
  scheduled (decision 5).
"""
import json
import uuid

import pytest

from backend.agent import goal as goal_mod
from backend.agent.goal_tools import (
    COMPLETE_GOAL_TOOL,
    SET_GOAL_TOOL,
    _note_goal_change_cancels,
    _set_goal_executor,
    _complete_goal_executor,
)
from backend.agent.tools import execute_tool
from backend.db import database
from backend.db.database import (
    add_timer,
    create_agent,
    create_conversation,
    get_agent,
    get_messages,
    get_timer,
    list_pending_timers,
    update_agent,
)
from backend.tests.test_scheduler import make_agent
from backend.tests.test_agent import fake_model  # noqa: F401 - fixture


def _now_utc() -> str:
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


async def _agent(conv=None, **kw):
    if conv is None:
        conv = await create_conversation("agent chat", chat_type="agent")
    return await create_agent(make_agent(conversation_id=conv, **kw))


async def _tool(name, conversation_id, **arguments):
    """Call a goal tool through the real dispatch funnel (the injection
    point the loop uses)."""
    return await execute_tool(
        name, arguments, "C:/ws", conversation_id=conversation_id
    )


# ------------------------------------------------------------- round-trip


@pytest.mark.asyncio
async def test_goal_round_trip_tool_and_row():
    """AC: the goal tool writes the row; the view reads it back."""
    agent = await _agent()
    res = await _tool(SET_GOAL_TOOL, agent["conversation_id"], goal="Ship the demo")
    assert res["goal"] == "Ship the demo"
    assert res["goal_mode_active"] is True
    row = await get_agent(agent["id"])
    assert row["goal"] == "Ship the demo"
    assert int(row["goal_completed"]) == 0


@pytest.mark.asyncio
async def test_goal_round_trip_editor_path():
    """AC: the editor (update_agent via the API fields) writes the goal;
    the row carries it and the completion flag starts clean."""
    agent = await _agent()
    row = await update_agent(agent["id"], {"goal": "Tidy the workspace"})
    assert row["goal"] == "Tidy the workspace"
    assert int(row["goal_completed"]) == 0


@pytest.mark.asyncio
async def test_goal_tool_needs_a_pinned_agent():
    conv = await create_conversation("plain chat", chat_type="chat")
    res = await _tool(SET_GOAL_TOOL, conv, goal="x")
    assert "error" in res


# ------------------------------------------------------------- completion reset


@pytest.mark.asyncio
async def test_completion_resets_on_goal_change():
    """Decision 1: changing or clearing the goal text resets the
    completion flag; writing goal_completed alone never does."""
    agent = await _agent(goal="Old goal", goal_completed=1)
    row = await update_agent(agent["id"], {"goal": "New goal"})
    assert row["goal"] == "New goal"
    assert int(row["goal_completed"]) == 0
    # A no-op set (same text) does NOT reset.
    await update_agent(agent["id"], {"goal_completed": 1})
    row = await update_agent(agent["id"], {"goal": "New goal"})
    assert int(row["goal_completed"]) == 1
    # Clearing the goal resets too.
    await update_agent(agent["id"], {"goal": "Third", "goal_completed": 1})
    row = await update_agent(agent["id"], {"goal": ""})
    assert row["goal"] == ""
    assert int(row["goal_completed"]) == 0


@pytest.mark.asyncio
async def test_goal_tool_change_resets_completion():
    """The goal tool's write goes through update_agent: a changed goal
    resets the flag even when the tool set it earlier."""
    agent = await _agent(goal="Old goal")
    await update_agent(agent["id"], {"goal_completed": 1})
    res = await _tool(SET_GOAL_TOOL, agent["conversation_id"], goal="New goal")
    assert res["changed"] is True
    row = await get_agent(agent["id"])
    assert int(row["goal_completed"]) == 0


@pytest.mark.asyncio
async def test_complete_goal_marks_and_stays_scheduled():
    """Decision 5: completion marks the flag; the agent row stays (no
    auto-pause) and completed fires render as no-op reports."""
    agent = await _agent(goal="Ship the demo")
    res = await _tool(COMPLETE_GOAL_TOOL, agent["conversation_id"])
    assert res["goal_completed"] is True
    row = await get_agent(agent["id"])
    assert int(row["goal_completed"]) == 1
    assert int(row["enabled"]) == 1  # stays scheduled
    block = goal_mod.goal_mode_block(
        row["goal"], completed=bool(row["goal_completed"])
    )
    assert "[COMPLETED]" in block
    assert goal_mod.GOAL_COMPLETED_NOTE in block


@pytest.mark.asyncio
async def test_complete_goal_without_a_goal_errors():
    agent = await _agent()
    res = await _tool(COMPLETE_GOAL_TOOL, agent["conversation_id"])
    assert "error" in res


# ------------------------------------------------------------- cancellation


@pytest.mark.asyncio
async def test_goal_change_cancels_pending_timers_with_note():
    """Decision 6: editing the goal cancels the agent's pending timers,
    each resolved with a transcript note."""
    agent = await _agent(goal="Old goal")
    from backend.agent.tools import SET_FOLLOWUP_TOOL

    res = await execute_tool(
        SET_FOLLOWUP_TOOL,
        {"minutes": 30, "note": "check back"},
        "C:/ws",
        conversation_id=agent["conversation_id"],
        timer_depth=0,
    )
    timer_id = res["timer_id"]
    assert await list_pending_timers(agent["id"])
    await _tool(SET_GOAL_TOOL, agent["conversation_id"], goal="New goal")
    assert await list_pending_timers(agent["id"]) == []
    row = await get_timer(timer_id)
    assert row["state"] == "cancelled"
    messages = await get_messages(agent["conversation_id"])
    notes = [
        m for m in messages
        if "goal edited" in (m.get("content") or "")
        and "cancelled" in (m.get("content") or "")
    ]
    assert notes, "transcript carries the goal-change cancellation note"


@pytest.mark.asyncio
async def test_completion_cancels_pending_timers_with_note():
    """Decision 6: completing the goal cancels pending timers too."""
    agent = await _agent(goal="Ship the demo")
    from backend.agent.tools import SET_FOLLOWUP_TOOL

    res = await execute_tool(
        SET_FOLLOWUP_TOOL,
        {"minutes": 30, "note": "check back"},
        "C:/ws",
        conversation_id=agent["conversation_id"],
        timer_depth=0,
    )
    timer_id = res["timer_id"]
    await _tool(COMPLETE_GOAL_TOOL, agent["conversation_id"])
    assert await list_pending_timers(agent["id"]) == []
    row = await get_timer(timer_id)
    assert row["state"] == "cancelled"
    messages = await get_messages(agent["conversation_id"])
    notes = [
        m for m in messages
        if "goal completed" in (m.get("content") or "")
    ]
    assert notes, "transcript carries the completion cancellation note"


@pytest.mark.asyncio
async def test_noop_goal_set_cancels_nothing():
    """A set of the SAME goal text is a no-op: no cancellation, no note."""
    agent = await _agent(goal="Same goal")
    from backend.agent.tools import SET_FOLLOWUP_TOOL

    res = await execute_tool(
        SET_FOLLOWUP_TOOL,
        {"minutes": 30, "note": "check back"},
        "C:/ws",
        conversation_id=agent["conversation_id"],
        timer_depth=0,
    )
    timer_id = res["timer_id"]
    out = await _tool(SET_GOAL_TOOL, agent["conversation_id"], goal="Same goal")
    assert out["changed"] is False
    assert await list_pending_timers(agent["id"]) != []
    assert await get_timer(timer_id) is not None


@pytest.mark.asyncio
async def test_note_goal_change_cancels_helper_is_quiet_without_timers():
    """The shared hook (also used by the editor PATCH path) is a no-op
    when the agent has no pending timers."""
    agent = await _agent(goal="x")
    await _note_goal_change_cancels(agent["id"], "edited")  # must not raise
    messages = await get_messages(agent["conversation_id"])
    assert not [m for m in messages if "cancelled" in (m.get("content") or "")]


# ------------------------------------------------------------- prompt shape


def test_goal_mode_block_shape():
    """AC: the delimited block carries the goal, the progress list and
    the four-way decision line."""
    todos = [
        {"content": "step one", "status": "in_progress", "priority": "high"},
        {"content": "step two", "status": "pending", "priority": "medium"},
    ]
    block = goal_mod.goal_mode_block("Ship the demo", todos=todos)
    assert block is not None
    assert goal_mod.GOAL_MODE_OPEN in block and goal_mod.GOAL_MODE_CLOSE in block
    assert "Ship the demo" in block
    assert "[in_progress][high] step one" in block
    assert "[pending][medium] step two" in block
    for decision in ("act:", "set_followup", "report:"):
        assert decision in block
    # #1291 review (Minor): the ask option is GONE - a scheduled fire runs
    # allow_ask_user=False, so offering "ask: ask_user" always led to a
    # skip result and the owner decision never reached anyone. The open
    # question is recorded in the report instead.
    assert "- ask:" not in block
    assert "record the open question in the" in block


def test_goal_mode_block_absent_without_goal():
    """AC: an empty goal yields no block - the fire prompt stays exactly
    as today (goal mode is opt-in)."""
    assert goal_mod.goal_mode_block("") is None
    assert goal_mod.goal_mode_block("   ") is None


def test_goal_mode_block_empty_progress_note():
    block = goal_mod.goal_mode_block("Ship the demo")
    assert "no progress recorded yet" in block


def test_goal_tools_excluded_from_sub_agents():
    """#1265 review (Major): the goal tools resolve the creator from the
    calling conversation's pinned agent, and the sub-agent dispatcher
    forwards the PARENT's conversation_id - a delegated call would mutate
    the parent's goal and cancel its timers. Both goal tools are always
    excluded from the sub-agent tool set (same posture as ask_user)."""
    from backend.agent import subagents

    defn = subagents.AgentDef(name="x", description="", body="", tools=None)
    names = {s["function"]["name"] for s in subagents._resolve_tools(defn, workspace=None)}
    assert "set_goal" not in names
    assert "complete_goal" not in names


@pytest.mark.asyncio
async def test_goal_tools_forward_conversation_id_through_progress_helper():
    """#1265 review (Major): _execute_with_progress must forward the chat
    id for the goal tools (the funnel injects it into the arguments).
    Without the forward the executor receives None and reports
    "no pinned agent" even in a scheduled agent's own conversation."""
    import backend.agent.loop as loop_mod

    agent = await _agent()
    conv = agent["conversation_id"]
    box: dict = {}
    async for _ in loop_mod._execute_with_progress(
        SET_GOAL_TOOL, {"goal": "ship it"}, "C:/ws", "call-1", box,
        conversation_id=conv,
    ):
        pass
    result = box.get("result")
    assert result is not None and "error" not in result, result
    assert result["goal"] == "ship it"


@pytest.mark.asyncio
async def test_progress_injection_reflects_todo_state():
    """AC: progress injection reflects TodoWrite state - the block reads
    the conversation's durable session_todos."""
    agent = await _agent(goal="Ship the demo")
    todos = [
        {"content": "write the code", "status": "completed", "priority": "high"},
        {"content": "open the PR", "status": "in_progress", "priority": "high"},
    ]
    await database.update_conversation(
        agent["conversation_id"],
        session_todos=json.dumps(todos),
    )
    conv = await database.get_conversation_meta(agent["conversation_id"])
    parsed = json.loads(conv["session_todos"])
    block = goal_mod.goal_mode_block(agent["goal"], todos=parsed)
    assert "[completed][high] write the code" in block
    assert "[in_progress][high] open the PR" in block


# ------------------------------------------------------------- editor API path


@pytest.mark.asyncio
async def test_editor_api_round_trip_and_cancellation():
    """AC: the editor (POST/PATCH /api/agents) writes the goal; the view
    reads it back; a changed goal on PATCH cancels pending timers."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        created = await c.post(
            "/api/agents",
            json={
                "name": "goal agent",
                "prompt": "do the thing",
                "goal": "First goal",
            },
        )
        assert created.status_code == 200, created.text
        agent_id = created.json()["id"]
        assert created.json()["goal"] == "First goal"
        assert created.json()["goal_completed"] is False

        # A pending timer, then a goal edit through the API: the timer is
        # cancelled with a transcript note (decision 6).
        from backend.agent.tools import SET_FOLLOWUP_TOOL

        res = await execute_tool(
            SET_FOLLOWUP_TOOL,
            {"minutes": 30, "note": "check back"},
            "C:/ws",
            conversation_id=created.json()["conversation_id"],
            timer_depth=0,
        )
        timer_id = res["timer_id"]
        patched = await c.patch(
            f"/api/agents/{agent_id}",
            json={
                "name": "goal agent",
                "prompt": "do the thing",
                "goal": "Second goal",
            },
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["goal"] == "Second goal"
        assert await list_pending_timers(agent_id) == []
        assert (await get_timer(timer_id))["state"] == "cancelled"
        messages = await get_messages(
            created.json()["conversation_id"]
        )
        notes = [
            m for m in messages
            if "goal edited" in (m.get("content") or "")
        ]
        assert notes, "PATCH cancellation left its transcript note"

        # An empty goal turns goal mode off.
        cleared = await c.patch(
            f"/api/agents/{agent_id}",
            json={
                "name": "goal agent",
                "prompt": "do the thing",
                "goal": "",
            },
        )
        assert cleared.json()["goal"] == ""
# ------------------------------------------------- #1291 review fixes


@pytest.mark.asyncio
async def test_complete_goal_refuses_when_the_goal_changed():
    """#1291 review (Minor): complete_goal marks ONLY the goal the call
    checked. A concurrent owner edit (update_agent by id) between the
    read and the write must not let the completion land on the
    REPLACEMENT goal - the write is conditional on the stored text."""
    agent = await _agent(goal="Goal A")
    conv = agent["conversation_id"]
    # Simulate the race: the executor reads the row, then the owner
    # replaces the goal before the completion write runs. The conditional
    # UPDATE (WHERE goal = ?) refuses the stale completion.
    row = await get_agent(agent["id"])
    checked = row["goal"]
    await update_agent(agent["id"], {"goal": "Goal B"})
    assert await database.complete_goal_if_unchanged(
        agent["id"], checked
    ) is False
    fresh = await get_agent(agent["id"])
    assert int(fresh["goal_completed"]) == 0  # Goal B stays open work
    assert fresh["goal"] == "Goal B"


@pytest.mark.asyncio
async def test_complete_goal_tool_succeeds_on_an_unchanged_goal():
    """The happy path keeps working: an unchanged goal completes and the
    flag lands (enabled untouched)."""
    agent = await _agent(goal="Ship the demo")
    res = await _tool(COMPLETE_GOAL_TOOL, agent["conversation_id"])
    assert "error" not in res, res
    assert res["goal_completed"] is True
    row = await get_agent(agent["id"])
    assert int(row["goal_completed"]) == 1
    assert int(row["enabled"]) == 1


@pytest.mark.asyncio
async def test_goal_reset_compares_the_stored_goal_in_the_update():
    """#1291 review (Minor): the completion reset happens INSIDE the
    UPDATE against the stored goal - no pre-read that can go stale.
    Sequential proof of the same semantics: a changed goal resets, a
    same-text write does not, and an explicit goal_completed in the same
    write wins (the completion tool's path never resets)."""
    agent = await _agent(goal="Old goal")
    await update_agent(agent["id"], {"goal_completed": 1})
    # Changed text: reset.
    row = await update_agent(agent["id"], {"goal": "New goal"})
    assert int(row["goal_completed"]) == 0
    # Same text: no reset.
    await update_agent(agent["id"], {"goal_completed": 1})
    row = await update_agent(agent["id"], {"goal": "New goal"})
    assert int(row["goal_completed"]) == 1
    # Explicit goal_completed alongside the goal: the explicit write wins.
    row = await update_agent(
        agent["id"], {"goal": "New goal", "goal_completed": 1}
    )
    assert int(row["goal_completed"]) == 1


@pytest.mark.asyncio
async def test_enabled_only_patch_leaves_the_goal_untouched():
    """#1291 review (Minor): the pause/resume row buttons send an
    enabled-only PATCH. The goal joins the write only when the body
    explicitly sends it - a cached/stale goal is never resent, so a
    pause can never roll the goal back (which would reset completion and
    cancel the pending timers as if the owner had edited it)."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        created = await c.post(
            "/api/agents",
            json={
                "name": "goal agent",
                "prompt": "do the thing",
                "goal": "Keep the demo tidy",
            },
        )
        assert created.status_code == 200, created.text
        agent_id = created.json()["id"]
        await update_agent(agent_id, {"goal_completed": 1})

        # A pending timer on the row: a goal edit (or a stale-goal resend)
        # would cancel it as if the owner had edited the goal (#1291
        # review: the regression check must prove the timers survive).
        timer = await add_timer(agent_id, agent_id, _now_utc(), "check back")
        pending_before = await list_pending_timers(agent_id)
        assert any(t["id"] == timer["id"] for t in pending_before)

        # An enabled-only PATCH (no goal key in the body at all).
        patched = await c.patch(
            f"/api/agents/{agent_id}",
            json={
                "name": "goal agent",
                "prompt": "do the thing",
                "enabled": False,
            },
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["goal"] == "Keep the demo tidy"
        assert patched.json()["goal_completed"] is True
        row = await get_agent(agent_id)
        assert int(row["goal_completed"]) == 1
        # The pending timer is untouched: still pending, same fire time.
        timer_row = await get_timer(timer["id"])
        assert timer_row["state"] == "pending"
        assert timer_row["fire_at"] == timer["fire_at"]
        assert await list_pending_timers(agent_id) == pending_before
@pytest.mark.asyncio
async def test_goal_tool_dispatches_through_a_real_autonomous_fire(
    fake_model, tmp_path,
):
    """#1291 review (Major, bot's correction): the forwarding must be
    proven on the REAL dispatch paths, not just a direct helper call.
    The autonomous path (scheduler fires: policy="autonomous" -> mode
    "full") runs set_goal through _execute_with_progress with the chat
    id - the row write comes back, no "no pinned agent" error."""
    import backend.agent.loop as loop_mod

    agent = await _agent()
    conv = agent["conversation_id"]
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "g1", "type": "function",
            "function": {
                "name": SET_GOAL_TOOL,
                "arguments": json.dumps({"goal": "ship the demo"}),
            },
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    events = []
    async for e in loop_mod.run_agent(
        conv, "go", str(tmp_path), policy="autonomous",
        include_history=False, scheduled=True,
    ):
        events.append(json.loads(e))
    result = next(e for e in events if e["type"] == "tool_result")["result"]
    assert "error" not in result, result
    assert result["goal"] == "ship the demo"
    row = await get_agent(agent["id"])
    assert row["goal"] == "ship the demo"


@pytest.mark.asyncio
async def test_goal_tool_dispatches_through_the_approved_path(
    fake_model, tmp_path, monkeypatch,
):
    """#1291 review (Major, bot's correction): the ask-mode APPROVED
    re-exec path (the COMMON path for mutating tools under ask mode)
    also carries the chat id - an approved set_goal lands the row write.
    The approval is resolved through the real gate machinery."""
    import asyncio

    from backend.agent import config as cfgmod

    import backend.agent.loop as loop_mod

    # The suite runs access_mode=full (conftest); the approved re-exec
    # path only exists under ask mode (test_access_modes.py's pattern).
    cfgmod.save_config({"access_mode": "ask"})

    agent = await _agent()
    conv = agent["conversation_id"]
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "g2", "type": "function",
            "function": {
                "name": SET_GOAL_TOOL,
                "arguments": json.dumps({"goal": "tidy the workspace"}),
            },
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    run = loop_mod.run_agent(conv, "go", str(tmp_path))

    async def approve_when_asked():
        for _ in range(200):
            if await loop_mod.resolve_answer(conv, "g2", "approve"):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("approval never became pending")

    results = await asyncio.gather(_collect_all(run), approve_when_asked())
    events = results[0]
    types = [e["type"] for e in events]
    assert "approval_request" in types and "approval_decision" in types
    decision = next(e for e in events if e["type"] == "approval_decision")
    assert decision["approved"] is True
    result = next(e for e in events if e["type"] == "tool_result")["result"]
    assert "error" not in result, result
    assert result["goal"] == "tidy the workspace"
    row = await get_agent(agent["id"])
    assert row["goal"] == "tidy the workspace"


async def _collect_all(agent_gen):
    out = []
    async for e in agent_gen:
        out.append(json.loads(e))
    return out
