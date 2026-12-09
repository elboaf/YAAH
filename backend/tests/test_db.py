"""Tests for the DB layer and API routes."""
import pytest
from httpx import ASGITransport, AsyncClient

from backend.main import app
from backend.db.database import (
    add_message, create_conversation, get_messages, update_conversation,
    upsert_remote_conversation, list_remote_conversations, get_remote_messages,
) 


@pytest.mark.asyncio
async def test_conversation_and_message_roundtrip():
    cid = await create_conversation("Test Task", "/tmp/ws")
    await add_message(cid, "user", "hello")
    await add_message(
        cid,
        "assistant",
        "",
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
    )
    msgs = await get_messages(cid)
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "hello"
    assert msgs[1]["tool_calls"][0]["function"]["name"] == "bash"


@pytest.mark.asyncio
async def test_remote_cache_scopes_colliding_ids_by_host_and_preserves_order():
    local_id = await create_conversation("Local task")
    await add_message(local_id, "user", "local transcript")
    conversation = {"id": local_id, "title": "Remote task", "workspace": "C:/repo", "updated_at": "2025-01-02"}
    await upsert_remote_conversation("host-a", conversation, [
        {"id": 10, "role": "user", "content": "first"},
        {"id": 11, "role": "assistant", "content": "second"},
    ])
    await upsert_remote_conversation("host-b", {**conversation, "title": "Other"}, [
        {"id": 10, "role": "user", "content": "other host"},
    ])
    assert [m["content"] for m in await get_messages(local_id)] == ["local transcript"]
    assert (await list_remote_conversations("host-a"))[0]["title"] == "Remote task"
    assert [m["content"] for m in await get_remote_messages("host-a", str(local_id))] == ["first", "second"]
    assert [m["content"] for m in await get_remote_messages("host-b", str(local_id))] == ["other host"]
    assert await get_remote_messages("unknown-host", str(local_id)) is None


@pytest.mark.asyncio
async def test_health_endpoint(): 
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_conversation_api():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/conversations", json={"title": "API Task"})
        assert r.status_code == 200
        cid = r.json()["id"]
        r = await client.post(
            f"/api/conversations/{cid}/messages",
            json={"role": "user", "content": "hi"},
        )
        assert r.status_code == 200
        r = await client.get(f"/api/conversations/{cid}/messages")
        assert len(r.json()) == 1


@pytest.mark.asyncio
async def test_files_tree_and_preview_api(tmp_path):
    import httpx
    from backend.main import app

    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "x.txt").write_text("alpha\nbeta\n")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/api/files", params={"workspace": str(tmp_path)})
        assert r.status_code == 200
        tree = r.json()["tree"]
        assert tree[0]["name"] == "sub" and tree[0]["type"] == "dir"

        r = await c.post(
            "/api/files/preview",
            json={"workspace": str(tmp_path), "path": "sub/x.txt"},
        )
        assert r.status_code == 200
        assert "alpha" in r.json()["content"]


@pytest.mark.asyncio
async def test_export_markdown():
    import httpx
    from backend.db.database import add_message, create_conversation
    from backend.main import app

    cid = await create_conversation("Export Test")
    await add_message(cid, "user", "hello")
    await add_message(cid, "assistant", "doing thing", tool_calls=[
        {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
    ])
    await add_message(cid, "tool", '{"ok": 1}', tool_call_id="c1")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get(f"/api/conversations/{cid}/export")
        assert r.status_code == 200
        body = r.text
        assert "# Export Test" in body
        assert "tool call: bash" in body
        assert "attachment" in r.headers["content-disposition"]


@pytest.mark.asyncio
async def test_conversation_update_system_prompt():
    import httpx
    from backend.db.database import create_conversation, get_conversation
    from backend.main import app

    cid = await create_conversation("cfg")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.patch(f"/api/conversations/{cid}", json={"system_prompt_override": "be terse"})
        assert r.json()["ok"] is True
    conv = await get_conversation(cid)
    assert conv["system_prompt_override"] == "be terse"


@pytest.mark.asyncio
async def test_export_markdown_includes_say_briefing():
    """#226 slice B: a persisted briefing renders as a *Briefing:* line in
    the Markdown export, directly under its assistant block."""
    import httpx
    from backend.db.database import add_message, create_conversation
    from backend.main import app

    cid = await create_conversation("Export Say")
    await add_message(cid, "user", "hello")
    await add_message(
        cid, "assistant", "doing thing", say="Wired the fix; tests green.",
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
    )
    await add_message(cid, "tool", '{"ok": 1}', tool_call_id="c1")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get(f"/api/conversations/{cid}/export")
        assert r.status_code == 200
        assert "*Briefing:* Wired the fix; tests green." in r.text


@pytest.mark.asyncio
async def test_messages_say_column_migration_on_legacy_db(monkeypatch, tmp_path):
    """#226 slice B: a pre-#226 database (messages table without `say`)
    upgrades in place — the column appears and the old rows survive."""
    import aiosqlite

    import backend.db.database as database

    old_db = tmp_path / "legacy.db"
    async with aiosqlite.connect(old_db) as db:
        await db.execute(
            """CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                tool_calls TEXT,
                tool_call_id TEXT,
                images TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )"""
        )
        await db.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (1, 'assistant', 'old row')"
        )
        await db.commit()

    # Point the module at the legacy file for this test only (get_db
    # reads DB_PATH at call time); no module reload, no pollution.
    monkeypatch.setattr(database, "DB_PATH", old_db)
    db = await database.get_db()
    try:
        cur = await db.execute("PRAGMA table_info(messages)")
        cols = {r[1] for r in await cur.fetchall()}
        assert "say" in cols
        cur = await db.execute("SELECT content, say FROM messages")
        row = await cur.fetchone()
        assert row["content"] == "old row"
        assert row["say"] is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_get_conversation_meta_excludes_wide_columns():
    """#1116: the narrow single-row read must NOT carry the wide columns.

    The projection is the contract: a caller that needs frozen_system_prompt
    / compaction_summary / persisted_skill_tail / system_prompt_override /
    compaction_watermark keeps get_conversation. This test pins the
    exclusion so a future widening is caught.
    """
    from backend.db.database import create_conversation, get_conversation, get_conversation_meta

    cid = await create_conversation("Meta probe")
    await update_conversation(cid, system_prompt_override="be terse")

    wide = await get_conversation(cid)
    meta = await get_conversation_meta(cid)

    wide_cols = {
        "frozen_system_prompt", "frozen_system_prompt_ws", "frozen_voice_gate",
        "compaction_summary", "compaction_watermark", "persisted_skill_tail",
        "persisted_skill_tail_ws", "system_prompt_override",
    }
    assert wide_cols & set(wide), "the wide read should still carry the wide columns"
    assert not (wide_cols & set(meta)), (
        f"the meta read leaked wide columns: {wide_cols & set(meta)}"
    )
    # The meta read still carries the identity/routing columns.
    for col in ("id", "title", "workspace", "chat_type", "model", "effort",
                "subagent_model", "session_goal", "session_todos",
                "context_tokens", "context_model", "cost_spent",
                "completion_tokens_total"):
        assert col in meta, f"meta read is missing {col}"
    # Same row identity as the wide read.
    assert meta["id"] == wide["id"] == cid
