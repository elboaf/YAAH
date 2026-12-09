"""#1116: the /api/agents poll must not read the wide conversation row.

CodeRabbit's Linked-issues check asked for a test that proves the
second half of the acceptance criterion: not only does
`get_conversation_meta` exclude the wide columns (pinned in
test_db.py), but the 5 s /api/agents poll (`_agent_view`) reads only
the meta projection - it must never call the wide `get_conversation`.
"""
import json
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from backend.main import app
from backend.db.database import (
    create_conversation,
    create_agent as db_create_agent,
    update_conversation,
)


@pytest.mark.asyncio
async def test_api_agents_reads_meta_projection_not_wide_read(monkeypatch):
    conv = await create_conversation("agent-chat", chat_type="agent")
    await update_conversation(conv, system_prompt_override="be terse")

    agent_id = uuid.uuid4().hex[:12]
    await db_create_agent(
        {
            "id": agent_id,
            "workspace": "",
            "name": "meta-poll",
            "prompt": "p",
            "schedule_type": "interval",
            "schedule_spec": json.dumps({"minutes": 30}),
            "approval_policy": "sandbox-only",
            "enabled": 1,
            "memory_enabled": 1,
            "conversation_id": conv,
        }
    )

    import backend.db.database as db_mod

    wide_calls = []
    saved_row = db_mod._get_conversation_row

    async def _spy_row(conversation_id):
        wide_calls.append(conversation_id)
        return await saved_row(conversation_id)

    # _agent_view imports get_conversation_meta into backend.main at
    # module scope; the wide read it must NOT use goes through
    # _get_conversation_row (get_conversation looks that name up in the
    # database module at call time). Spy on the row reader, NOT on
    # get_conversation: a caller may hold a module-scope binding to
    # get_conversation from before the patch, and the row spy records a
    # wide read through either path. get_conversation_meta never calls
    # _get_conversation_row, so the narrow read stays allowed.
    monkeypatch.setattr(db_mod, "_get_conversation_row", _spy_row)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/agents")

    assert resp.status_code == 200
    agents = resp.json()["agents"]
    mine = [a for a in agents if a["id"] == agent_id]
    assert len(mine) == 1
    assert mine[0]["chat_title"] == "agent-chat"
    # The poll for this agent must have used the narrow read only.
    assert wide_calls == [], (
        f"/api/agents read the wide conversation row: {wide_calls}"
    )
