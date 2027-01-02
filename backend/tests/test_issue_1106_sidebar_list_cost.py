"""#1106: sidebar refresh must not scan the whole conversation history.

Two durable acceptance signals (from the validation note on #1106):

1. The query plan for list_workspaces' per-workspace count uses an index
   on conversations(workspace) - `SEARCH c USING ... INDEX`, no `SCAN c`.
2. list_conversations returns the explicit narrow column set the UI reads,
   never the wide columns (frozen_system_prompt, compaction_summary, ...).
"""
import pytest

from backend.db.database import (
    create_conversation,
    list_conversations,
    list_workspaces,
    open_db,
    upsert_workspace,
)


@pytest.mark.asyncio
async def test_workspace_count_uses_index():
    """EXPLAIN QUERY PLAN for list_workspaces: index lookup, no full scan."""
    await create_conversation("planned", "C:\\proj\\Alpha")

    async with open_db() as db:
        cur = await db.execute(
            "EXPLAIN QUERY PLAN"
            " SELECT w.id, w.path, w.label, w.last_opened_at, w.position,"
            "  (SELECT COUNT(*) FROM conversations c"
            "   WHERE c.workspace IS w.path) AS conversation_count"
            "  FROM workspaces w"
        )
        plan = " | ".join(str(r[-1]) for r in await cur.fetchall())

    assert "SEARCH c USING" in plan, plan
    assert "SCAN c" not in plan, plan


@pytest.mark.asyncio
async def test_list_conversations_narrow_columns():
    """list_conversations returns exactly the columns the UI reads."""
    await create_conversation("narrow", None)

    rows = await list_conversations()
    assert rows, "expected at least the conversation just created"

    expected = {
        "id", "title", "workspace", "created_at", "updated_at",
        "chat_type", "model", "effort", "subagent_model",
        "session_goal", "session_todos", "manual_title",
    }
    for row in rows:
        assert set(row.keys()) == expected

    # The wide, prompt-heavy columns must never come back off the list.
    wide = {
        "frozen_system_prompt", "frozen_system_prompt_ws", "frozen_voice_gate",
        "compaction_summary", "persisted_skill_tail", "persisted_skill_tail_ws",
        "system_prompt_override", "context_tokens", "context_model",
        "compaction_watermark", "cost_spent", "completion_tokens_total",
    }
    for row in rows:
        assert wide.isdisjoint(row.keys())


@pytest.mark.asyncio
async def test_api_conversations_shape_has_no_wide_columns():
    """GET /api/conversations (the sidebar + paired-LAN payload) must
    not carry frozen_system_prompt or compaction_summary (#1106)."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    await create_conversation("shape", None)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/api/conversations")
    assert r.status_code == 200
    rows = r.json()
    assert rows
    for row in rows:
        assert "frozen_system_prompt" not in row
        assert "compaction_summary" not in row


@pytest.mark.asyncio
async def test_workspace_counts_still_correct_with_index(tmp_path):
    """The index changes the plan, not the counts."""
    # Real resolved directories, like the existing workspace tests:
    # a fake path resolves against the cwd, which differs between a
    # dev machine and CI, so registry and conversation rows would
    # land under different paths and the count delta would be 0.
    ws_alpha = tmp_path / "alpha"
    ws_alpha.mkdir()
    ws_beta = tmp_path / "beta"
    ws_beta.mkdir()
    await upsert_workspace(str(ws_alpha))
    await upsert_workspace(str(ws_beta))

    await create_conversation("in-alpha", str(ws_alpha))
    await create_conversation("in-alpha-2", str(ws_alpha))
    await create_conversation("in-beta", str(ws_beta))

    rows = {w["path"]: w["conversation_count"]
            for w in await list_workspaces()}
    assert rows[str(ws_alpha.resolve())] == 2
    assert rows[str(ws_beta.resolve())] == 1
