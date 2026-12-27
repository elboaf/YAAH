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
from backend.db.database import (
    create_agent,
    create_conversation,
    get_agent,
    get_conversation_meta,
    update_agent,
)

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
        # Record the conversation id and whether its conversation row
        # still exists, so the ordering (cancel BEFORE the row is deleted)
        # is asserted, not just the fact of cancellation (#1363 review).
        # The sync spy reads the row with plain sqlite3 - aiosqlite cannot
        # be awaited from this synchronous call site.
        import sqlite3

        from backend.db.database import DB_PATH

        with sqlite3.connect(DB_PATH) as db:
            row = db.execute(
                "SELECT 1 FROM conversations WHERE id = ?", (cid,)
            ).fetchone()
        nonlocal cancel_seen
        cancel_seen = (cid, row is not None)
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
    # The cancel targeted THIS conversation while its row still existed:
    # cancel-first ordering, per the docstring above.
    assert cancel_seen[0] == conv, "cancel must target the fire's conversation"
    assert cancel_seen[1] is not None, "cancel ran after the conversation was deleted"

    release.set()
    await drain_pending(max_wait=2.0)
    assert not loop.agent_is_running(conv)


@pytest.mark.asyncio
async def test_delete_raises_keeps_retry_state_and_both_rows(monkeypatch, tmp_path):
    """A raised delete rolls BOTH rows back and preserves the retry state
    (#1397): the conversation delete fires INSIDE the route's shared
    transaction, so its failure rolls the agent-row delete back too - the
    agent row survives the rollback, and clearing retry state for a row
    that still exists would silently strip the schedule. The parked retry
    state is preserved for the same reason the lease refusal preserves it
    (#1389): nothing committed, nothing touched. (The clear-on-success
    behavior is covered by test_delete_agent_without_lease_still_deletes
    in the #1389 suite.)"""
    from httpx import ASGITransport, AsyncClient

    from backend import main as main_mod
    from backend.agent import scheduler as sched

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))
    sched._retry_state[agent_row["id"]] = {"attempts": 1, "scheduled_next": "2030-01-01T00:00:00"}

    async def boom(_cid, *, db=None):
        raise RuntimeError("lease held")

    monkeypatch.setattr(main_mod, "delete_conversation", boom)

    from backend.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        # The client re-raises unhandled server exceptions; the contract
        # under test is that the rollback left BOTH rows and the retry
        # state untouched before the exception surfaces.
        with pytest.raises(RuntimeError, match="lease held"):
            await c.delete(f"/api/agents/{agent_row['id']}")

    assert agent_row["id"] in sched._retry_state, (
        "a raised (rolled-back) delete cleared the retry state of an "
        "agent row that still exists")
    assert await get_agent(agent_row["id"]) is not None, (
        "the raised delete did not roll the agent-row delete back")
    assert await get_conversation_meta(conv) is not None

    # Teardown: the rolled-back delete leaves this test's enabled,
    # immediately-due agent and its retry entry behind; a later test's
    # direct sched._tick() would process the leftover through that test's
    # run_agent stub. Clear the retry entry and disable the agent so no
    # shared state leaks into another test.
    sched.clear_retry_state(agent_row["id"])
    await update_agent(agent_row["id"], {"enabled": 0})
