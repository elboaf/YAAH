"""#1323: agent_chat disable stops an in-flight run through the shared
scheduler-aware stop - twin-surface parity with the API pause path.

Acceptance criteria (issue body + validation note):

1. Helper-disable on an agent with an in-flight run cancels that run
   through the same path the API pause uses (the test drives both
   surfaces and asserts the same cancellation calls).
2. Helper-disable with no active run behaves exactly as today
   (park + timer cancel; no run-cancel artifacts).
3. Disabling an already-disabled agent (retry) is idempotent: no
   error, no double-cancel artifacts.
4. No changes to timer semantics/caps/inbox spine; the admission/
   disable race stays out of scope.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from backend.main import app
from backend.agent import loop, scheduler as sched_mod
from backend.agent.tools import AGENT_CHAT_TOOL, execute_tool
from backend.db.database import (
    add_timer,
    create_agent,
    create_agent_pair,
    create_conversation,
    get_agent,
    list_pending_timers,
)
from backend.tests.test_scheduler import FakeStream, make_agent

pytestmark = pytest.mark.asyncio


# ------------------------------------------------------------------ helpers


async def _paired_agent(ws, **kw):
    """An agent + pinned chat pair through the supported write path
    (create_agent_pair): both rows carry the SAME normalized workspace -
    which is what the helper's workspace-bound disable check compares
    (agent.workspace vs the CALLING conversation's workspace)."""
    fields = make_agent(workspace=ws, **kw)
    return await create_agent_pair(fields, title=fields["name"])


async def _hang_agent_run(agent_row, monkeypatch):
    """Start a real run on the agent's pinned conversation and wait
    until the run claims it (loop.agent_is_running). The model hangs,
    so the run stays in flight until a cancel settles it. Returns the
    hang event that releases it."""
    hang = asyncio.Event()

    async def fake_chat(messages, tools=None, stream=True, model="", effort=""):
        await hang.wait()
        return FakeStream([{"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    outcome = await sched_mod.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"
    while not loop.agent_is_running(agent_row["conversation_id"]):
        await asyncio.sleep(0.05)
    return hang


async def _wait_for_settle(agent_id):
    async def settle():
        while (await get_agent(agent_id))["last_status"] == "running":
            await asyncio.sleep(0.05)

    await asyncio.wait_for(settle(), timeout=10)


# ------------------------------------------------------- criterion 1 (helper)


async def test_helper_disable_cancels_in_flight_run_through_shared_stop(
    tmp_path, monkeypatch
):
    """Criterion 1: the helper disable goes through the shared stop -
    the SAME cancel path the API pause uses - and an in-flight run is
    stopped: the row parks, the run settles, the result says so."""
    agent_row = await _paired_agent(str(tmp_path))
    conv_id = agent_row["conversation_id"]
    hang = await _hang_agent_run(agent_row, monkeypatch)

    calls = []
    real_helper = sched_mod.stop_agent_runs

    async def spy(agent_id, conversation_id):
        calls.append((agent_id, conversation_id))
        return await real_helper(agent_id, conversation_id)

    monkeypatch.setattr(sched_mod, "stop_agent_runs", spy)

    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "disable", "agent_id": agent_row["id"]},
        str(tmp_path), conversation_id=conv_id,
    )

    assert result["ok"] is True
    assert result["run_cancelled"] is True
    assert "asked to cancel" in result["note"]
    # The shared stop was the single cancel path, with the agent's own
    # conversation id.
    assert calls == [(agent_row["id"], conv_id)]
    # The run is cancelled: the claim is gone once it settles, and the
    # row parked.
    hang.set()
    await _wait_for_settle(agent_row["id"])
    assert not loop.agent_is_running(conv_id)
    assert (await get_agent(agent_row["id"]))["enabled"] == 0


# ------------------------------------------------------- criterion 1 (API twin)


async def test_api_pause_uses_the_same_shared_stop(tmp_path, monkeypatch):
    """Criterion 1 (API twin): the enabled->disabled PATCH branch goes
    through the shared stop - same call, same conversation id."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))

    calls = []
    real_helper = sched_mod.stop_agent_runs

    async def spy(agent_id, conversation_id):
        calls.append((agent_id, conversation_id))
        return await real_helper(agent_id, conversation_id)

    monkeypatch.setattr(sched_mod, "stop_agent_runs", spy)

    body = {
        "workspace": str(tmp_path),
        "name": agent_row["name"],
        "prompt": agent_row["prompt"],
        "schedule_type": agent_row["schedule_type"],
        "schedule_spec": json.loads(agent_row["schedule_spec"]),
        "model": agent_row["model"] or "",
        "effort": agent_row["effort"] or "",
        "notify_on_success": bool(agent_row["notify_on_success"]),
        "enabled": False,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.patch(f"/api/agents/{agent_row['id']}", json=body)
        assert r.status_code == 200

    assert calls == [(agent_row["id"], agent_row["conversation_id"])]
    assert (await get_agent(agent_row["id"]))["enabled"] == 0
    sched_mod.stop_scheduler()


# ------------------------------------------------------- criterion 2 (no run)


async def test_helper_disable_no_run_parks_and_cancels_timers(tmp_path, monkeypatch):
    """Criterion 2: with no active run the helper stop is a no-op -
    disable behaves exactly as today (park + timer cancel)."""
    agent_row = await _paired_agent("C:/ws")
    fire = (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    await add_timer(agent_row["id"], agent_row["id"], fire, "pick up")

    calls = []
    real_helper = sched_mod.stop_agent_runs

    async def spy(agent_id, conversation_id):
        calls.append((agent_id, conversation_id))
        return await real_helper(agent_id, conversation_id)

    monkeypatch.setattr(sched_mod, "stop_agent_runs", spy)

    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "disable", "agent_id": agent_row["id"]},
        "C:/ws", conversation_id=agent_row["conversation_id"],
    )

    assert result["ok"] is True
    assert result["run_cancelled"] is False
    assert result["timers_cancelled"] == 1
    assert "asked to cancel" not in result["note"]
    assert calls == [(agent_row["id"], agent_row["conversation_id"])]
    agent = await get_agent(agent_row["id"])
    assert agent["enabled"] == 0
    assert await list_pending_timers(agent_row["id"]) == []


# ------------------------------------------------------- criterion 3 (idempotent)


async def test_helper_disable_already_disabled_is_idempotent(tmp_path):
    """Criterion 3: a second disable (retry) neither errors nor
    double-cancels: the stop no-ops (no run), the row stays parked."""
    agent_row = await _paired_agent("C:/ws", enabled=0)
    for attempt in range(2):
        result = await execute_tool(
            AGENT_CHAT_TOOL, {"action": "disable", "agent_id": agent_row["id"]},
            "C:/ws", conversation_id=agent_row["conversation_id"],
        )
        assert result["ok"] is True, f"attempt {attempt + 1} errored"
        assert result["run_cancelled"] is False
        assert result["timers_cancelled"] == 0
    agent = await get_agent(agent_row["id"])
    assert agent["enabled"] == 0


# ------------------------------------------------- the issue's sharpest edge


async def test_helper_disable_leaves_no_unstoppable_run(tmp_path, monkeypatch):
    """The sharpest edge from the issue: after a helper disable no API
    path can stop the run - with the shared stop, the helper disable
    ITSELF stops it (the run settles, not runs to its step limit)."""
    agent_row = await _paired_agent(str(tmp_path))
    conv_id = agent_row["conversation_id"]
    hang = await _hang_agent_run(agent_row, monkeypatch)

    result = await execute_tool(
        AGENT_CHAT_TOOL, {"action": "disable", "agent_id": agent_row["id"]},
        str(tmp_path), conversation_id=conv_id,
    )
    assert result["ok"] is True and result["run_cancelled"] is True
    hang.set()
    await _wait_for_settle(agent_row["id"])
    assert not loop.agent_is_running(conv_id)
    assert (await get_agent(agent_row["id"]))["enabled"] == 0