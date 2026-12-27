import asyncio, json
from datetime import datetime, timedelta
import pytest
from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import (create_agent, create_conversation, get_agent,
                                 update_agent as db_update_agent)
from backend.tests.test_scheduler import make_agent
pytestmark = pytest.mark.asyncio

async def test_fire_stamp_and_settle_inside_handler_clobbers_edit(tmp_path, monkeypatch):
    from backend.main import app
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="repro-lost-edit", workspace=str(tmp_path), conversation_id=conv,
        next_fire_at=(datetime.now() + timedelta(hours=999)).isoformat(timespec="seconds")))
    aid = agent_row["id"]

    async def gated_run(cid, prompt, workspace, **kw):
        assert loop.try_begin_run(cid) is True
        yield json.dumps({"type": "text", "text": "done"})
    monkeypatch.setattr(loop, "run_agent", gated_run)

    state = {"agent": None, "done": False}
    async def update_with_fire(agent_id, fields):
        rec = await db_update_agent(agent_id, fields)
        if state["agent"] is not None and not state["done"]:
            state["done"] = True
            task = asyncio.create_task(sched.fire_agent(state["agent"]))
            state["agent"] = None
            await task
            assert sched.run_marker(agent_id) is None  # stamp-and-settle invisible
        return rec

    from backend import main
    state["agent"] = await get_agent(aid)  # the fire's pre-write row read
    monkeypatch.setattr(main, "db_update_agent", update_with_fire)

    body = {"workspace": str(tmp_path), "name": "nightly", "prompt": "summarize commits",
            "schedule_type": "daily", "schedule_spec": {"time": "09:00"},
            "model": "", "effort": "", "notify_on_success": False, "enabled": True}
    from httpx import ASGITransport, AsyncClient
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.patch(f"/api/agents/{aid}", json=body)
    assert r.status_code == 200

    row = await get_agent(aid)
    assert row["schedule_type"] == "daily"
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert (slot.hour, slot.minute) == (9, 0)
    loop._running_convs.discard(conv)
