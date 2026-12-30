"""#1455: bounded transcript reads - tail-only endpoint shape, before_id
pagination correctness, and the backward-compat default.

The UI-facing endpoint gains optional ``limit`` / ``before_id`` params;
param-less callers keep today's full-transcript behavior. The backend's
own consumers (agent replay, memory extract, Markdown export) call
``get_messages`` directly and never adopt the bound.
"""
import pytest
from httpx import ASGITransport, AsyncClient

from backend.main import app
from backend.db.database import (
    add_message,
    create_conversation,
    get_message_rows,
    get_messages,
)


async def _seed(cid: int, n: int) -> list[int]:
    """Add n user/assistant alternating rows; return their ids in order."""
    ids = []
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        mid = await add_message(cid, role, f"row-{i}")
        ids.append(mid)
    return ids


@pytest.mark.asyncio
async def test_paramless_get_messages_stays_full_transcript():
    cid = await create_conversation("Full read")
    ids = await _seed(cid, 5)
    rows = await get_messages(cid)
    assert [r["id"] for r in rows] == ids
    # The endpoint without params keeps the full behavior (backward compat).
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get(f"/api/conversations/{cid}/messages")
    assert r.status_code == 200
    assert [m["id"] for m in r.json()] == ids


@pytest.mark.asyncio
async def test_limit_returns_newest_rows_ascending():
    cid = await create_conversation("Tail read")
    ids = await _seed(cid, 10)
    rows = await get_message_rows(cid, limit=3)
    assert [r["id"] for r in rows] == ids[-3:]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get(f"/api/conversations/{cid}/messages", params={"limit": 3})
    assert r.status_code == 200
    assert [m["id"] for m in r.json()] == ids[-3:]


@pytest.mark.asyncio
async def test_before_id_pages_have_no_gaps_or_dupes():
    cid = await create_conversation("Paged read")
    ids = await _seed(cid, 10)
    page_size = 3
    collected: list[int] = []
    cursor = None
    while True:
        rows = await get_message_rows(cid, limit=page_size, before_id=cursor)
        if not rows:
            break
        # Each page is ASC (newest-last); pages walk the transcript from
        # the newest backwards, so the cursor is the page's FIRST (oldest)
        # row id.
        collected.extend(r["id"] for r in rows)
        cursor = rows[0]["id"]
    # Expected: the id list reversed, chunked into ASC pages (the newest
    # page first). Every row appears exactly once - no gaps, no dupes.
    rev = list(reversed(ids))
    expected: list[int] = []
    for i in range(0, len(rev), page_size):
        expected.extend(rev[i:i + page_size][::-1])
    assert collected == expected


@pytest.mark.asyncio
async def test_before_id_boundary_is_strict():
    cid = await create_conversation("Strict cursor")
    ids = await _seed(cid, 5)
    rows = await get_message_rows(cid, limit=10, before_id=ids[2])
    assert [r["id"] for r in rows] == ids[:2]


@pytest.mark.asyncio
async def test_endpoint_rejects_bad_params():
    cid = await create_conversation("Bad params")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get(f"/api/conversations/{cid}/messages", params={"limit": 0})
        assert r.status_code == 400
        r = await client.get(
            f"/api/conversations/{cid}/messages",
            params={"limit": 5, "before_id": 0},
        )
        assert r.status_code == 400


@pytest.mark.asyncio
async def test_rows_decode_exactly_like_get_messages():
    cid = await create_conversation("Decode parity")
    mid = await add_message(
        cid,
        "assistant",
        "",
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
    )
    full = (await get_messages(cid))[0]
    bounded = (await get_message_rows(cid, limit=1))[0]
    assert bounded["id"] == mid
    assert bounded["tool_calls"] == full["tool_calls"]
    assert bounded["images"] == full["images"]
    assert bounded["attachments"] == full["attachments"]
    assert bounded["meta"] == full["meta"]
    assert bounded["sub_agent_transcript"] == full["sub_agent_transcript"]
