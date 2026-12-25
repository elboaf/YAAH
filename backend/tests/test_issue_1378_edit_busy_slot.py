"""#1378: an agent edit/pause PATCH must not rewrite next_fire_at while the
agent's chat is mid-run.

fire_agent's busy posture parks the slot at now + BUSY_RETRY_SECONDS ("wait
out the in-flight run"); the PATCH endpoint used to recompute it from the
edit time unconditionally, erasing the postpone and handing a paused agent a
fresh future slot it never set. The fix skips the recompute while
agent_is_running(conv_id) is true; the settle path's _ensure_future_slot
owns the roll-forward.

Acceptance criteria covered:
1. busy edit/pause keeps the parked slot; idle edit still recomputes;
2. the busy postpone survives a pause (issue repro shape);
3. a stale busy-postponed slot rolls forward through _ensure_future_slot.
"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import create_agent, create_conversation, get_agent

from backend.tests.test_scheduler import make_agent, drain_pending

pytestmark = pytest.mark.asyncio


def _body(tmp_path, **kw):
    """The full-record replace body the Agents dialog / sidebar sends."""
    body = {
        "workspace": str(tmp_path), "name": "nightly",
        "prompt": "summarize commits", "schedule_type": "interval",
        "schedule_spec": {"minutes": 30}, "model": "", "effort": "",
        "notify_on_success": False, "enabled": True,
    }
    body.update(kw)
    return body


async def _busy_agent(tmp_path, *, id="clobbusy"):
    """An agent whose chat is claimed busy; the busy tick parks the slot."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id=id,
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))
    gate = asyncio.Event()

    async def slow_run(cid, prompt, workspace, **kw):
        await gate.wait()
        return
        yield  # pragma: no cover

    # The stub never claims the conversation, so mirror the real claim:
    # agent_is_running reads exactly loop._running_convs.
    loop._running_convs.add(conv)
    return conv, agent_row, gate


async def _patch(app, agent_id, body):
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.patch(f"/api/agents/{agent_id}", json=body)
    assert r.status_code == 200
    return r


async def test_edit_while_busy_keeps_the_postponed_slot(tmp_path):
    """A rename/edit while the run is in flight must not re-time the
    schedule: the row keeps fire_agent's busy-postponed slot."""
    from backend.main import app

    conv, agent_row, gate = await _busy_agent(tmp_path, id="clobedit")
    assert await sched.fire_agent(await get_agent(agent_row["id"])) == "busy"
    postponed = datetime.fromisoformat(
        (await get_agent(agent_row["id"]))["next_fire_at"])

    await _patch(app, agent_row["id"], _body(tmp_path, name="renamed"))
    row = await get_agent(agent_row["id"])
    edited_slot = datetime.fromisoformat(row["next_fire_at"])
    assert row["name"] == "renamed", "the edit itself must still land"
    assert edited_slot <= postponed + timedelta(seconds=1), (
        f"the busy edit rewrote the slot from the busy postpone "
        f"({postponed}) to edit-time+interval ({edited_slot})")

    gate.set()
    loop._running_convs.discard(conv)


async def test_pause_while_busy_keeps_the_postponed_slot(tmp_path):
    """The issue's repro: pausing a mid-run agent (the sidebar's pause/stop
    sends exactly this body) must leave the busy-postponed slot alone --
    no fresh 30-minute schedule for a paused agent."""
    from backend.main import app

    conv, agent_row, gate = await _busy_agent(tmp_path, id="clobpause")
    assert await sched.fire_agent(await get_agent(agent_row["id"])) == "busy"
    postponed = datetime.fromisoformat(
        (await get_agent(agent_row["id"]))["next_fire_at"])

    await _patch(app, agent_row["id"], _body(tmp_path, enabled=False))
    row = await get_agent(agent_row["id"])
    paused_slot = datetime.fromisoformat(row["next_fire_at"])
    assert row["enabled"] == 0, "the pause itself must still land"
    assert paused_slot <= postponed + timedelta(seconds=1), (
        f"the pause PATCH rewrote the paused agent's slot from the busy "
        f"postpone ({postponed}) to edit-time+interval ({paused_slot})")

    gate.set()
    loop._running_convs.discard(conv)


async def test_idle_edit_still_recomputes_the_slot(tmp_path):
    """The unchanged contract: an idle agent's edit restarts the clock from
    now (never immediate) -- the recompute only steps aside while busy."""
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobidle",
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=(datetime.now() - timedelta(minutes=5)
                      ).isoformat(timespec="seconds"),
    ))

    before = datetime.now()
    await _patch(app, agent_row["id"], _body(tmp_path, name="idle-edit"))
    row = await get_agent(agent_row["id"])
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert row["name"] == "idle-edit"
    assert slot > before + timedelta(minutes=29), (
        f"idle edit must recompute a fresh future slot, got {slot}")

    loop._running_convs.discard(conv)


async def test_stale_postponed_slot_rolls_forward_at_settle(tmp_path):
    """Acceptance 3: a busy-postponed slot left in the past does not cause
    an immediate fire -- the settle path's _ensure_future_slot rolls it to
    the schedule's next slot (the resume path rides the same roll)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobroll",
        workspace=str(tmp_path),
        conversation_id=conv,
        # The busy postpone, long since past (run outlived the slot).
        next_fire_at=(datetime.now() - timedelta(minutes=10)
                      ).isoformat(timespec="seconds"),
    ))

    await sched._ensure_future_slot(agent_row["id"])
    row = await get_agent(agent_row["id"])
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot > datetime.now(), (
        f"settle must roll the stale slot forward, got {slot}")

    loop._running_convs.discard(conv)
    await drain_pending(0.0)
