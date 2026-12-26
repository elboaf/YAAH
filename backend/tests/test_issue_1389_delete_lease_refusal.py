"""#1389: DELETE /api/agents/{id} must refuse wholesale while the pinned
conversation holds an active remote-edit lease.

Pre-#1389 the agent row was deleted first, then delete_conversation raised
RemoteProtocolError("lease_held") with no route-level mapping: a bare 500,
an orphaned conversation + transcript, and a retry-DELETE that 404s with no
route-level cleanup path. The fix runs the lease check and both deletes in
ONE shared transaction, so the refusal happens at the removal boundary: no
agent row, conversation row, or scheduler state is touched before the lease
verdict (423 lease_held), and agent row + conversation both survive.
"""
from datetime import datetime

import pytest

from backend.db.database import (
    acquire_remote_edit_lease,
    create_agent,
    create_conversation,
    get_agent,
    get_conversation_meta,
    get_remote_conversation_snapshot,
    release_remote_edit_lease,
)
from backend.tests.test_scheduler import make_agent


async def _pinned_agent(tmp_path):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))
    return conv, agent_row


async def _hold_lease(conv, holder_id="phone-1"):
    snapshot = await get_remote_conversation_snapshot(conv)
    return await acquire_remote_edit_lease(
        conv, snapshot["revision"], holder_id
    )


@pytest.mark.asyncio
async def test_delete_agent_with_held_lease_refuses_423_and_keeps_both_rows(tmp_path):
    """Active lease on the pinned chat -> DELETE answers 423 with
    {"code": "lease_held"}, and BOTH rows survive (no orphan, retry works
    once the lease is released)."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv, agent_row = await _pinned_agent(tmp_path)
    lease = await _hold_lease(conv)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.delete(f"/api/agents/{agent_row['id']}")

    assert r.status_code == 423, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "lease_held"
    assert detail["holder_id"] == "phone-1"

    # Atomic-by-refusal: neither half of the delete landed.
    assert await get_agent(agent_row["id"]) is not None, "agent row was deleted anyway"
    assert await get_conversation_meta(conv) is not None, "conversation was orphaned"

    # The refusal is recoverable: release the lease, DELETE succeeds, and
    # the retry-404 dead end never happens.
    assert await release_remote_edit_lease(conv, lease["lease_token"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r2 = await c.delete(f"/api/agents/{agent_row['id']}")
    assert r2.status_code == 200, r2.text
    assert await get_agent(agent_row["id"]) is None
    assert await get_conversation_meta(conv) is None


@pytest.mark.asyncio
async def test_delete_agent_without_lease_still_deletes(tmp_path):
    """No lease -> unchanged behavior: 200, agent + conversation deleted."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv, agent_row = await _pinned_agent(tmp_path)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.delete(f"/api/agents/{agent_row['id']}")

    assert r.status_code == 200, r.text
    assert await get_agent(agent_row["id"]) is None
    assert await get_conversation_meta(conv) is None
