"""#1414: DELETE /api/remote/devices/{host_id} purges the removed device's
cached transcripts and queued commit intents.

Before the fix the handler unregistered the session and dropped the saved
profile but never touched the database: remote_conversations, remote_messages
and remote_pending_commits rows keyed by the host_id survived forever,
unreachable (every device-scoped read 404s once the profile is gone) yet
permanent - and a queued durable-commit intent for the removed device could
never be acknowledged or replayed.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import remote as remote_mod
from backend.agent.config import load_config, save_config
from backend.main import app
from backend.db.database import (
    get_remote_messages,
    list_remote_conversations,
    pending_remote_commits,
    purge_remote_device_cache,
    queue_remote_commit,
    upsert_remote_conversation,
)

HOST = "repro-host-1414"


@pytest.fixture(autouse=True)
def _no_remote_session():
    remote_mod.clear_remote()
    saved_devices = load_config().get("remote_devices", [])
    save_config({"remote_devices": []})
    yield
    remote_mod.clear_remote()
    save_config({"remote_devices": saved_devices})


async def _seed_cached_device():
    """Cache one conversation + one queued commit intent for HOST."""
    await upsert_remote_conversation(
        HOST,
        {"id": 42, "title": "Cached chat", "workspace": "C:/Proj",
         "updated_at": "2026-12-01T00:00:00", "revision": "r:1"},
        [{"id": "m1", "role": "user", "content": "hello"}],
    )
    await queue_remote_commit(
        HOST, "42", "r:1",
        {"id": 42, "title": "Cached chat", "workspace": "C:/Proj"},
        [{"id": "m1", "role": "user", "content": "hello"}],
        commit_id="repro-commit-1414",
    )
    save_config({"remote_devices": [{"host_id": HOST, "name": "Laptop"}]})


@pytest.mark.asyncio
async def test_removed_device_keeps_its_cached_transcript_forever():
    """The issue's reproduction: all three caches SURVIVE the removal."""
    await _seed_cached_device()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.delete(f"/api/remote/devices/{HOST}")
        assert r.status_code == 200 and r.json() == {"ok": True}

    # Every cache is purged with the device (#1414).
    assert await list_remote_conversations(HOST) == []
    assert not await get_remote_messages(HOST, "42")
    assert await pending_remote_commits(HOST, "42") == []

    # And the orphan is unreachable: 404 despite the cache being there.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(f"/api/remote/devices/{HOST}/conversations/42/messages")
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_purge_helper_reports_removed_conversations():
    """purge_remote_device_cache returns the parent-row count and is a
    no-op for an unknown host."""
    await _seed_cached_device()

    removed = await purge_remote_device_cache(HOST)
    assert removed == 1
    assert await purge_remote_device_cache(HOST) == 0
    assert await list_remote_conversations(HOST) == []
    assert await pending_remote_commits(HOST) == []


@pytest.mark.asyncio
async def test_purge_is_scoped_to_the_removed_host():
    """A second device's cache survives the first device's removal."""
    other = "other-host-1414"
    await upsert_remote_conversation(
        other,
        {"id": 7, "title": "Other chat", "workspace": None,
         "updated_at": "2026-12-02T00:00:00", "revision": "r:1"},
        [{"id": "m7", "role": "user", "content": "keep me"}],
    )
    await _seed_cached_device()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.delete(f"/api/remote/devices/{HOST}")
        assert r.status_code == 200

    assert await list_remote_conversations(HOST) == []
    kept = await list_remote_conversations(other)
    assert [row["conversation_id"] for row in kept] == ["7"]
    assert await get_remote_messages(other, "7") == [
        {"id": "m7", "role": "user", "content": "keep me"}
    ]
