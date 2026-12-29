"""#1415 (owner ruling, remedy A): deleting a conversation takes its
pinned agent rows with it - no zombie.

Pre-fix, DELETE /api/conversations/{id} kept every pinned agent row: the
FK is ON DELETE SET NULL, so the row survived orphaned (conversation_id
NULL), never fired again, answered 409 'agent chat was deleted' forever,
and stayed visible in GET /api/agents with no UI repair path. The ruling:
the agent's pinned chat IS the agent, so the delete route removes the
agent rows in ONE transaction with the conversation delete (the #1397
shape) - agent_instructions cleans up via its own FK cascade.
"""
from datetime import datetime

import pytest

from backend.db.database import (
    add_instruction,
    create_agent,
    create_conversation,
    get_agent,
    get_conversation_meta,
    list_agents,
    list_instructions,
)
from backend.tests.test_scheduler import make_agent


@pytest.mark.asyncio
async def test_conv_delete_removes_the_pinned_agent_row(tmp_path):
    """The ruling's core assertion: after the conversation delete the
    agent row is GONE - not orphaned, not disabled, not listed."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))
    await add_instruction(agent_row["id"], "remember the sea")
    assert await list_instructions(agent_row["id"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.delete(f"/api/conversations/{conv}")
    assert r.status_code == 200, r.text

    assert await get_conversation_meta(conv) is None
    # The zombie shape is dead: no row, no list entry.
    assert await get_agent(agent_row["id"]) is None, (
        "the pinned agent row survived the conversation delete "
        "(the #1415 zombie shape)")
    assert agent_row["id"] not in [a["id"] for a in await list_agents()]
    # The agent's instructions went with it via the FK cascade.
    assert await list_instructions(agent_row["id"]) == []


@pytest.mark.asyncio
async def test_conv_delete_rolls_back_both_rows_on_lease_refusal(tmp_path):
    """Atomicity (the #1397 shape, this route's direction): a held remote
    edit lease refuses the delete BEFORE anything is touched - 423, and
    BOTH the conversation and the pinned agent rows survive."""
    from httpx import ASGITransport, AsyncClient

    from backend.db import database as dbmod
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))

    # Grant a live lease on the chat (the phone-editing scenario).
    async with dbmod.open_db() as db:
        await db.execute(
            "INSERT INTO remote_edit_leases"
            "(conversation_id, lease_token, holder_id, expires_at)"
            " VALUES (?, ?, ?, ?)",
            (conv, "tok-1415", "phone-1", int(datetime.now().timestamp()) + 120),
        )
        await db.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.delete(f"/api/conversations/{conv}")
    assert r.status_code == 423, r.text
    assert r.json()["detail"]["code"] == "lease_held"

    # Atomic-by-refusal: nothing half-deleted.
    assert await get_conversation_meta(conv) is not None
    assert await get_agent(agent_row["id"]) is not None
    assert agent_row["id"] in [a["id"] for a in await list_agents()]