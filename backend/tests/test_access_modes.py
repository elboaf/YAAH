"""Access modes: the tool-approval gate (PLAN-access-modes.md).

Covers classification, ask-mode blocking/resolution, plan-mode blocking,
sub-agent coverage, and config round-trip. The gate reuses the ask_user
future machinery, so the ask-mode tests follow the ask_user test pattern
in test_agent.py.
"""
import asyncio
import json

import pytest

from backend.agent import loop
from backend.agent.tools import tool_risk


# ---------------------------------------------------------------- classify


def test_read_tools_are_free_in_every_mode():
    for name in ("read_file", "search_files",
                 "web_search", "web_fetch", "view_image", "load_skill",
                 "spawn_agent"):
        assert tool_risk(name) == "read", name


def test_mutating_tools_ask():
    for name in ("write_file", "edit_file", "create_file", "delete_file",
                 "move_file"):
        assert tool_risk(name) == "mutating", name


def test_shell_tools_ask():
    for name in ("bash", "powershell"):
        assert tool_risk(name) == "shell", name


def test_unknown_and_mcp_tools_classify_as_shell():
    """Safe by default: an unclassified tool (MCP, future) prompts under
    ask mode and blocks under plan mode."""
    assert tool_risk("mcp_some_server_dangerous") == "shell"
    assert tool_risk("totally_unknown_tool") == "shell"


# ---------------------------------------------------------------- gate unit


@pytest.mark.asyncio
async def test_gate_passes_reads_and_full_mode(tmp_path):
    """Read tools pass in every mode; full mode passes everything."""
    cancel = asyncio.Event()
    assert await loop.run_gate("read_file", {}, "c1", 1, cancel, mode="ask") is None
    assert await loop.run_gate("read_file", {}, "c1", 1, cancel, mode="plan") is None
    assert await loop.run_gate("bash", {}, "c1", 1, cancel, mode="full") is None
    assert await loop.run_gate("write_file", {}, "c1", 1, cancel, mode="full") is None


@pytest.mark.asyncio
async def test_gate_plan_mode_blocks_without_executing(tmp_path):
    cancel = asyncio.Event()
    result = await loop.run_gate("write_file", {"path": "x.txt"}, "c1", 1, cancel, mode="plan")
    assert result is not None and "error" in result
    assert "plan mode" in result["error"]
    # bash too
    result = await loop.run_gate("bash", {"command": "echo hi"}, "c1", 1, cancel, mode="plan")
    assert result is not None and "plan mode" in result["error"]


@pytest.mark.asyncio
async def test_gate_ask_mode_blocks_until_resolved(tmp_path):
    """The gate blocks on the future; approve executes (None), deny returns
    the denial error, free text denies with guidance."""
    cancel = asyncio.Event()
    task = asyncio.create_task(
        loop.run_gate("bash", {"command": "echo hi"}, "c1", 1, cancel, mode="ask")
    )
    # Wait for the future to register.
    for _ in range(200):
        if "1:c1" in loop._pending_answers:
            break
        await asyncio.sleep(0.01)
    assert await loop.resolve_answer(1, "c1", "approve")
    assert await task is None

    task = asyncio.create_task(
        loop.run_gate("bash", {"command": "echo hi"}, "c2", 1, cancel, mode="ask")
    )
    for _ in range(200):
        if "1:c2" in loop._pending_answers:
            break
        await asyncio.sleep(0.01)
    assert await loop.resolve_answer(1, "c2", "deny")
    result = await task
    assert result is not None and "denied" in result["error"]

    task = asyncio.create_task(
        loop.run_gate("bash", {"command": "echo hi"}, "c3", 1, cancel, mode="ask")
    )
    for _ in range(200):
        if "1:c3" in loop._pending_answers:
            break
        await asyncio.sleep(0.01)
    assert await loop.resolve_answer(1, "c3", "use python instead")
    result = await task
    assert result is not None and "use python instead" in result["error"]


@pytest.mark.asyncio
async def test_gate_cancel_unblocks_with_error(tmp_path):
    cancel = asyncio.Event()
    task = asyncio.create_task(
        loop.run_gate("bash", {"command": "echo hi"}, "c1", 1, cancel, mode="ask")
    )
    for _ in range(200):
        if "1:c1" in loop._pending_answers:
            break
        await asyncio.sleep(0.01)
    cancel.set()
    result = await task
    assert result is not None and "error" in result


@pytest.mark.asyncio
async def test_gate_stream_teardown_releases_claim(tmp_path):
    """Issue #811: when the stream dies while parked on the approval gate
    (task cancelled, cancel_ev NOT set), the gate must propagate the
    cancellation so the generator's finally releases the run claim. The
    chat should not wedge as a zombie that holds the claim forever."""
    cancel = asyncio.Event()
    task = asyncio.create_task(
        loop.run_gate("bash", {"command": "echo hi"}, "c1", 1, cancel, mode="ask")
    )
    # Wait for the gate to park.
    for _ in range(200):
        if "1:c1" in loop._pending_answers:
            break
        await asyncio.sleep(0.01)
    # Simulate stream death: cancel the task WITHOUT setting cancel_ev.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The pending answer registry must have been cleaned up.
    assert "1:c1" not in loop._pending_answers


# ---------------------------------------------------------------- loop e2e


class FakeStream:
    """Async iterator over preset events (same shape as test_agent's)."""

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
    """Patch model_client.chat to return scripted responses per call."""
    scripts: list[list[dict]] = []

    async def fake_chat(messages, tools=None, stream=True):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    return scripts


@pytest.mark.asyncio
async def test_ask_mode_turn_blocks_and_denial_continues(fake_model, tmp_path, monkeypatch):
    """Full loop: in ask mode a write_file emits approval_request, blocks,
    and a denial lets the turn continue with the error result."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cfgmod, "DEFAULTS", {**cfgmod.DEFAULTS, "access_mode": "ask"})
    # current_access_mode reads load_config() -> CONFIG_PATH (patched).
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("t-gate")
    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "w1",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"path": "a.txt", "content": "hi"}),
                },
            }],
        },
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    agent = loop.run_agent(cid, "go", str(tmp_path))

    async def deny_when_asked():
        for _ in range(200):
            if await loop.resolve_answer(cid, "w1", "deny"):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("approval never became pending")

    results = await asyncio.gather(_collect(agent), deny_when_asked())
    events = results[0]
    types = [e["type"] for e in events]
    assert "approval_request" in types
    assert "approval_decision" in types
    decision = next(e for e in events if e["type"] == "approval_decision")
    assert decision["approved"] is False
    tool_result = next(e for e in events if e["type"] == "tool_result")
    assert "denied" in json.dumps(tool_result["result"])
    # The file must NOT exist.
    assert not (tmp_path / "a.txt").exists()


async def _collect(agent_gen):
    out = []
    async for e in agent_gen:
        out.append(json.loads(e))
    return out


@pytest.mark.asyncio
async def test_ask_mode_approval_executes_tool(fake_model, tmp_path, monkeypatch):
    """Approve executes the tool for real."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    from backend.db.database import create_conversation

    cid = await create_conversation("t-gate2")
    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "w1",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"path": "a.txt", "content": "hi"}),
                },
            }],
        },
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    agent = loop.run_agent(cid, "go", str(tmp_path))

    async def approve_when_asked():
        for _ in range(200):
            if await loop.resolve_answer(cid, "w1", "approve"):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("approval never became pending")

    results = await asyncio.gather(_collect(agent), approve_when_asked())
    events = results[0]
    decision = next(e for e in events if e["type"] == "approval_decision")
    assert decision["approved"] is True
    assert (tmp_path / "a.txt").exists()


@pytest.mark.asyncio
async def test_plan_mode_blocks_in_loop_and_prompt_notes_it(fake_model, tmp_path, monkeypatch):
    """Plan mode: write_file returns the plan-mode error without executing;
    the system prompt carries the plan-mode section."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    # Capture the system prompt via the model client's messages arg.
    captured = {}
    scripts: list[list[dict]] = [
        [
            {
                "type": "tool_calls",
                "tool_calls": [{
                    "id": "w1",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps({"path": "a.txt", "content": "hi"}),
                    },
                }],
            },
        ],
        [{"type": "content", "text": "plan: I will write a.txt"}, {"type": "finish"}],
    ]

    async def fake_chat(messages, tools=None, stream=True):
        captured["system"] = messages[0]["content"]
        return FakeStream(scripts.pop(0))

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    from backend.db.database import create_conversation

    cid = await create_conversation("t-plan")
    # Write the config with plan mode BEFORE the turn.
    cfgmod.save_config({"access_mode": "plan"})

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))
    types = [e["type"] for e in events]
    assert "approval_request" not in types
    tool_result = next(e for e in events if e["type"] == "tool_result")
    assert "plan mode" in json.dumps(tool_result["result"])
    assert "Access mode: PLAN" in captured["system"]
    assert not (tmp_path / "a.txt").exists()


@pytest.mark.asyncio
async def test_sub_agent_tool_calls_hit_the_gate(fake_model, tmp_path, monkeypatch):
    """A sub-agent's write_file passes through the parent's gate: in ask
    mode it blocks until the user resolves the namespaced key."""
    from backend.agent import config as cfgmod
    from backend.agent import subagents

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "c1",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"path": "sub.txt", "content": "x"}),
                },
            }],
        },
        {"type": "finish", "reason": "tool_calls"},
    ])
    fake_model.append([
        {"type": "content", "text": "wrote it"},
        {"type": "finish"},
    ])

    cancel = asyncio.Event()
    gate_calls = []

    async def gate(name, args, call_id):
        gate_calls.append((name, call_id))
        # Deny: the sub-agent must see the error, not the file write.
        return {"error": "user denied the write_file tool call"}

    result = await subagents.run_sub_agent(
        subagents.get_agent_def("general-purpose"),
        "write a file",
        str(tmp_path),
        cancel_ev=cancel,
        gate=gate,
        on_event=lambda ev: None,
    )
    assert result["status"] == "completed"
    assert gate_calls == [("write_file", "c1")]
    tool_entry = result["transcript"][2]
    assert "denied" in tool_entry["content"]
    assert not (tmp_path / "sub.txt").exists()


# ---------------------------------------------------------------- config API


def test_config_roundtrip_and_validation(tmp_path, monkeypatch):
    """access_mode persists and invalid values fall back to ask."""
    from fastapi.testclient import TestClient

    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    import backend.main as mainmod

    monkeypatch.setattr(mainmod, "load_config", cfgmod.load_config)
    from backend.main import app

    with TestClient(app) as client:
        r = client.get("/api/config")
        assert r.status_code == 200
        assert r.json()["access_mode"] == "ask"  # default

        r = client.put("/api/config", json={"access_mode": "plan"})
        assert r.status_code == 200
        assert client.get("/api/config").json()["access_mode"] == "plan"

        # Invalid falls back to ask (both at the API and the gate).
        r = client.put("/api/config", json={"access_mode": "yolo"})
        assert r.status_code == 200
        assert client.get("/api/config").json()["access_mode"] == "ask"
        assert loop.current_access_mode() == "ask"


# ---------------------------------------------------------------- exit_plan


@pytest.mark.asyncio
async def test_exit_plan_parks_and_the_answer_settles_the_row(fake_model, tmp_path, monkeypatch):
    """#1263 ruling 5: exit_plan parks like ask_user — the run ENDS
    mid-plan (stopped frame, no tool_result), the plan persists as a
    durable parked_questions row (kind "plan"), and the approval answer
    settles the row through the dual-path answer."""
    from backend.agent import config as cfgmod
    from backend.db.database import (
        create_conversation, get_parked_question, get_parked_questions,
    )

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "p1",
                "type": "function",
                "function": {
                    "name": "exit_plan",
                    "arguments": json.dumps({"plan": "I will write a.txt"}),
                },
            }],
        },
    ])

    cfgmod.save_config({"access_mode": "plan"})
    cid = await create_conversation("t-exit-plan")

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))
    types = [e["type"] for e in events]
    # The run ended mid-plan: stopped, no done, no tool_result for the plan.
    assert "stopped" in types
    assert "done" not in types
    assert not any(e["type"] == "tool_result" and e["name"] == "exit_plan"
                   for e in events)
    assert not (tmp_path / "a.txt").exists()

    # The plan is durable: one parked row, the plan text in it.
    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"
    assert rows[0]["call_id"] == "p1"
    assert "I will write a.txt" in rows[0]["question"]

    # The approval answer settles the row (dual-path: no live future).
    assert await loop.resolve_answer(cid, "p1", "approve") is True
    row = await get_parked_question(cid, "p1")
    assert row["status"] == "answered"
    # Owner ruling (#1288): the parked plan approval flips the saved
    # access mode to full, as the old blocking body did - and opens the
    # #1101 pending-change hold so other clients sync it.
    assert loop.current_access_mode() == "full"
    assert loop._pending_mode_changes.get(0, {}).get("mode") == "full"
    # A second answer to the settled row is refused (409 shape).
    assert await loop.resolve_answer(cid, "p1", "approve") is False


@pytest.mark.asyncio
async def test_exit_plan_feedback_settles_the_row_and_keeps_plan_mode(fake_model, tmp_path, monkeypatch):
    """Typed feedback settles the parked plan row as a change request:
    plan mode stays on (the answer path does not touch the mode) and the
    row is answered."""
    from backend.agent import config as cfgmod
    from backend.db.database import (
        create_conversation, get_parked_question, get_parked_questions,
    )

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "p1",
                "type": "function",
                "function": {
                    "name": "exit_plan",
                    "arguments": json.dumps({"plan": "v1"}),
                },
            }],
        },
    ])

    cfgmod.save_config({"access_mode": "plan"})
    cid = await create_conversation("t-exit-plan2")

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))
    assert any(e["type"] == "stopped" for e in events)

    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"

    # The feedback answer settles the row; plan mode is untouched.
    assert await loop.resolve_answer(cid, "p1", "use less files") is True
    row = await get_parked_question(cid, "p1")
    assert row["status"] == "answered"
    assert cfgmod.load_config()["access_mode"] == "plan"


@pytest.mark.asyncio
async def test_parked_plan_flip_tied_to_successful_settlement(tmp_path, monkeypatch):
    """Review round 6 (CodeRabbit): the parked plan approval's mode flip
    is tied to a SUCCESSFUL guarded settlement. When a concurrent answer
    or cancellation wins the row between the answer path's read and its
    settlement, the loser reports False and must NOT touch the global
    mode - the winner's flip is the only one that lands."""
    from backend.agent import config as cfgmod
    from backend.db import database as dbmod
    from backend.db.database import (
        create_conversation, get_parked_question, open_db,
    )

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "cfg-race.json")

    cfgmod.save_config({"access_mode": "plan"})
    loop._pending_mode_changes.clear()
    cid = await create_conversation("t-exit-plan-race")

    # A parked kind-"plan" row with no agent (interactive shape).
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO parked_questions"
            " (conversation_id, call_id, question, status)"
            " VALUES (?, ?, ?, 'parked')",
            (cid, "race1", json.dumps({"kind": "plan", "question": "go?"})),
        )
        await db.commit()
        row_id = cur.lastrowid

    # The concurrent winner: a cancellation settles the row first, so the
    # approval answer's guarded UPDATE matches nothing.
    assert await dbmod.settle_parked_question(row_id, "cancelled") is True

    # The approval answer loses the race: False, and the mode is UNTOUCHED.
    assert await loop._answer_parked_row(cid, "race1", "approve") is False
    assert cfgmod.load_config()["access_mode"] == "plan"
    assert loop._pending_mode_changes.get(0, {}).get("mode") != "full"

    row = await get_parked_question(cid, "race1")
    assert row["status"] == "cancelled"

    # The winning path (fresh row, no competition) DOES flip, as pinned by
    # test_exit_plan_parks_and_the_answer_settles_the_row.
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO parked_questions"
            " (conversation_id, call_id, question, status)"
            " VALUES (?, ?, ?, 'parked')",
            (cid, "race2", json.dumps({"kind": "plan", "question": "go?"})),
        )
        await db.commit()

    assert await loop._answer_parked_row(cid, "race2", "approve") is True
    assert cfgmod.load_config()["access_mode"] == "full"
    assert loop._pending_mode_changes.get(0, {}).get("mode") == "full"

@pytest.mark.asyncio
async def test_parked_plan_losing_settlement_after_the_read(tmp_path, monkeypatch):
    """Review round 7 (CodeRabbit): the race the previous test did not
    exercise. A concurrent settlement wins AFTER _answer_parked_row
    read the still-`parked` row - the guarded UPDATE then matches
    nothing. The loser must return False and leave the global mode
    untouched: no `full` save, no pending-mode change published."""
    from backend.agent import config as cfgmod
    from backend.db import database as dbmod
    from backend.db.database import (
        create_conversation, get_parked_question, open_db,
    )

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "cfg-race2.json")

    cfgmod.save_config({"access_mode": "plan"})
    loop._pending_mode_changes.clear()
    cid = await create_conversation("t-exit-plan-race2")

    # A parked kind-"plan" row with no agent (interactive shape).
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO parked_questions"
            " (conversation_id, call_id, question, status)"
            " VALUES (?, ?, ?, 'parked')",
            (cid, "race3", json.dumps({"kind": "plan", "question": "go?"})),
        )
        await db.commit()
        row_id = cur.lastrowid

    # Interleave: the answer path reads the parked row, and ONLY THEN a
    # concurrent cancellation settles it - the guarded UPDATE inside the
    # settlement loses the row.
    real_settle = dbmod.settle_parked_question
    real_get = dbmod.get_parked_question
    interleaved = [False]

    async def _race_after_read(conversation_id, call_id):
        row = await real_get(conversation_id, call_id)
        if row is not None and not interleaved[0]:
            interleaved[0] = True
            assert await real_settle(row["id"], "cancelled") is True
        return row

    monkeypatch.setattr(dbmod, "get_parked_question", _race_after_read)
    monkeypatch.setattr(loop, "save_config",
                        lambda *a, **k: pytest.fail("mode saved on the losing answer"))
    monkeypatch.setattr(loop, "note_access_mode_change",
                        lambda *a, **k: pytest.fail("pending-mode change on the losing answer"))

    assert await loop._answer_parked_row(cid, "race3", "approve") is False
    assert interleaved[0] is True  # the race actually fired
    assert cfgmod.load_config()["access_mode"] == "plan"
    assert loop._pending_mode_changes.get(0, {}).get("mode") != "full"

    row = await get_parked_question(cid, "race3")
    assert row["status"] == "cancelled"


@pytest.mark.asyncio
async def test_parked_plan_losing_settlement_after_the_read(tmp_path, monkeypatch):
    """Review round 7 (CodeRabbit): the race the previous test did not
    exercise. A concurrent settlement wins AFTER _answer_parked_row
    read the still-`parked` row - the guarded UPDATE then matches
    nothing. The loser must return False and leave the global mode
    untouched: no `full` save, no pending-mode change published."""
    from backend.agent import config as cfgmod
    from backend.db import database as dbmod
    from backend.db.database import (
        create_conversation, get_parked_question, open_db,
    )

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "cfg-race2.json")

    cfgmod.save_config({"access_mode": "plan"})
    loop._pending_mode_changes.clear()
    cid = await create_conversation("t-exit-plan-race2")

    # A parked kind-"plan" row with no agent (interactive shape).
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO parked_questions"
            " (conversation_id, call_id, question, status)"
            " VALUES (?, ?, ?, 'parked')",
            (cid, "race3", json.dumps({"kind": "plan", "question": "go?"})),
        )
        await db.commit()
        row_id = cur.lastrowid

    # Interleave: the answer path reads the parked row, and ONLY THEN a
    # concurrent cancellation settles it - the guarded UPDATE inside the
    # settlement loses the row.
    real_settle = dbmod.settle_parked_question
    real_get = dbmod.get_parked_question
    interleaved = [False]

    async def _race_after_read(conversation_id, call_id):
        row = await real_get(conversation_id, call_id)
        if row is not None and not interleaved[0]:
            interleaved[0] = True
            assert await real_settle(row["id"], "cancelled") is True
        return row

    monkeypatch.setattr(dbmod, "get_parked_question", _race_after_read)
    monkeypatch.setattr(loop, "save_config",
                        lambda *a, **k: pytest.fail("mode saved on the losing answer"))
    monkeypatch.setattr(loop, "note_access_mode_change",
                        lambda *a, **k: pytest.fail("pending-mode change on the losing answer"))

    assert await loop._answer_parked_row(cid, "race3", "approve") is False
    assert interleaved[0] is True  # the race actually fired
    assert cfgmod.load_config()["access_mode"] == "plan"
    assert loop._pending_mode_changes.get(0, {}).get("mode") != "full"

    row = await get_parked_question(cid, "race3")
    assert row["status"] == "cancelled"


@pytest.mark.asyncio
async def test_exit_plan_unit_paths(tmp_path, monkeypatch):
    """Unit: calling outside plan mode is an error; a blank plan is
    rejected; in plan mode the call PARKS (raises _ParkedQuestion) and
    registers the durable row + hydration record."""
    from backend.agent import config as cfgmod
    from backend.db.database import (
        create_conversation, get_parked_questions,
    )

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    # Outside plan mode: immediate error, nothing pending.
    result = await loop._exit_plan(1, "c0", {"plan": "p"}, asyncio.Event())
    assert "error" in result
    assert not loop._pending_answers

    cfgmod.save_config({"access_mode": "plan"})
    cid = await create_conversation("t-exit-plan-unit")

    # Blank plan rejected without registering anything.
    result = await loop._exit_plan(cid, "c1", {}, asyncio.Event())
    assert "error" in result
    assert not loop._pending_answers

    # In plan mode with a real plan: the call PARKS - it raises
    # _ParkedQuestion, writes the durable row, and registers the
    # hydration record (kind "plan") for the card.
    with pytest.raises(loop._ParkedQuestion):
        await loop._exit_plan(cid, "c2", {"plan": "p"}, asyncio.Event())
    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"
    assert rows[0]["call_id"] == "c2"
    rec = loop.pending_gate_record(cid)
    assert rec is not None and rec["kind"] == "plan"


def test_exit_plan_schema_only_injected_in_plan_mode(tmp_path, monkeypatch):
    """get_schemas() itself never carries exit_plan; the loop appends it
    only while plan mode is on."""
    from backend.agent import config as cfgmod
    from backend.agent.tools import get_schemas

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)
    names = {s["function"]["name"] for s in get_schemas()}
    assert "exit_plan" not in names


# ---------------------------------------------------------------- mDNS port truth (issue #466)

def test_effective_api_port_follows_env_marker(monkeypatch):
    """The headless server exports YAAH_API_PORT before binding; the
    mDNS beacon must advertise that port (LAN clients dial what this
    process actually binds), and garbage in the env falls back to
    API_PORT rather than crashing the lifespan."""
    import backend.main as mainmod

    monkeypatch.setattr(mainmod, "API_PORT", 8765)
    monkeypatch.setenv("YAAH_API_PORT", "9001")
    assert mainmod._effective_api_port() == 9001
    monkeypatch.setenv("YAAH_API_PORT", "not-a-port")
    assert mainmod._effective_api_port() == 8765
    monkeypatch.delenv("YAAH_API_PORT")
    assert mainmod._effective_api_port() == 8765


def test_advertising_callsites_use_effective_port(monkeypatch):
    """Both beacon starts (lifespan + the hosting toggle in api_set_config)
    must go through _effective_api_port - a hardcoded API_PORT would
    advertise 8765 while the service listens on the configured port."""
    import inspect

    import backend.main as mainmod

    lifespan_src = inspect.getsource(mainmod.lifespan)
    assert "_effective_api_port()" in lifespan_src
    assert "start_advertising(API_PORT)" not in lifespan_src

    toggle_src = inspect.getsource(mainmod.api_set_config)
    assert "_effective_api_port()" in toggle_src
    assert "start_advertising(API_PORT)" not in toggle_src
