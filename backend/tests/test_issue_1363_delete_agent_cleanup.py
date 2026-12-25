"""#1363: DELETE /api/agents/{id} must behave like pause-plus-remove.

Two halves, mirroring the pause branch of api_agents_update:
1. A parked retry state (failed fire mid-backoff) must be cleared, so the
   docstring contract of clear_retry_state ("paused OR deleted") holds.
2. An in-flight run must be asked to stop BEFORE its conversation row is
   deleted underneath it.
"""
import asyncio
from datetime import datetime

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import create_agent, create_conversation, get_agent
from backend.tests.test_scheduler import make_agent, drain_pending


@pytest.mark.asyncio
async def test_delete_agent_clears_parked_retry_state(monkeypatch, tmp_path):
    """A failed fire parks retry state; deleting the agent must drop it."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))

    async def fail_run(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fail_run)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()
    state = sched._retry_state.get(agent_row["id"])
    assert state is not None, "failed fire must park retry state"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.delete(f"/api/agents/{agent_row['id']}")
    assert r.status_code == 200

    assert agent_row["id"] not in sched._retry_state, (
        "DELETE left the deleted agent's parked retry state behind")


@pytest.mark.asyncio
async def test_delete_agent_cancels_mid_run_fire(monkeypatch, tmp_path):
    """DELETE while a scheduled fire is in flight must ask the run to stop
    (cancel_agent_run) - the run never continues against a conversation
    whose row was just deleted."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))

    release = asyncio.Event()
    cancel_seen = False

    async def slow_run(cid, prompt, workspace, **kw):
        loop._running_convs.add(cid)
        try:
            # Hold the run until the test releases it.
            await release.wait()
            yield  # pragma: no cover
        finally:
            loop._running_convs.discard(cid)

    real_cancel = sched.cancel_agent_run

    def spy_cancel(cid):
        nonlocal cancel_seen
        cancel_seen = True
        real_cancel(cid)

    monkeypatch.setattr(loop, "run_agent", slow_run)
    monkeypatch.setattr(sched, "cancel_agent_run", spy_cancel)

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    # Wait until the fire has claimed the conversation.
    for _ in range(200):
        if loop.agent_is_running(conv):
            break
        await asyncio.sleep(0.01)
    assert loop.agent_is_running(conv), "scheduled fire must claim the conversation"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.delete(f"/api/agents/{agent_row['id']}")
    assert r.status_code == 200
    assert cancel_seen, "DELETE never asked the in-flight run to stop"

    release.set()
    await drain_pending(max_wait=2.0)
    assert not loop.agent_is_running(conv)
