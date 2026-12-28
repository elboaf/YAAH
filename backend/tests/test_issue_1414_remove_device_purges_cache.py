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
from backend.main import api_remote_device_messages, app
from backend.db.database import (
    _cache_purge_generations,
    get_cache_purge_generation,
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
    _cache_purge_generations.clear()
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
    # #1414 review: a queued commit intent for `other` is part of its cache.
    # Without this seed a regression that drops the host_id filter from the
    # pending-commit delete would pass this test unnoticed.
    await queue_remote_commit(
        other, "7", "r:1",
        {"id": 7, "title": "Other chat", "workspace": None},
        [{"id": "m7", "role": "user", "content": "keep me"}],
        commit_id="other-commit-1414",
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
    # The queued commit intent survives too: the pending-commit delete is
    # scoped to the removed host, never to every host.
    kept_commits = await pending_remote_commits(other, "7")
    assert [entry["commit_id"] for entry in kept_commits] == ["other-commit-1414"]


@pytest.mark.asyncio
async def test_inflight_refresh_after_purge_is_fenced(monkeypatch):
    """#1414 review: a refresh that holds the session across its remote
    awaits can finish AFTER the device removal purged its cache. The
    purge-generation guard must fence that stale writer instead of
    recreating rows for a device that no longer exists - and a re-added
    device (a fresh upsert with the current generation) writes normally.
    """
    import asyncio

    await _seed_cached_device()

    # An in-flight refresh: the messages route grabbed the session, then
    # stalls inside its proxy call (the remote await window).
    session = remote_mod.RemoteSession(
        "http://host:8765", "p",
        {"windows": True, "hostname": "stub", "host_id": HOST},
    )
    gate = asyncio.Event()

    class _Res:
        status_code = 200

        def json(self):
            return [{"id": 42, "title": "Cached chat"}]

    async def stalled_proxy(method, path, **kw):
        await gate.wait()
        return _Res()

    monkeypatch.setattr(session, "proxy", stalled_proxy)
    monkeypatch.setattr(remote_mod, "get_remote", lambda host_id=None: session)
    # _seed_cached_device already saved the profile; the route's profile
    # check passes while the refresh holds the session.

    refresh = asyncio.create_task(
        api_remote_device_messages(HOST, "42")
    )
    await asyncio.sleep(0.05)  # let the refresh reach the stalled proxy
    assert not gate.is_set()  # the refresh is genuinely mid-flight here

    # The removal lands while the refresh is mid-flight.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.delete(f"/api/remote/devices/{HOST}")
        assert r.status_code == 200
    gate.set()
    # The stale refresh completes; its upsert must be fenced. With the cache
    # purged and the writer fenced, the route's cached-read 404s - the honest
    # answer for a removed device, not a crash.
    with pytest.raises(Exception) as excinfo:
        await refresh
    assert getattr(excinfo.value, "status_code", None) == 404

    assert await list_remote_conversations(HOST) == []
    assert not await get_remote_messages(HOST, "42")

    # A re-added device writes normally: a fresh upsert lands with the
    # CURRENT generation and re-creates the parent row.
    await upsert_remote_conversation(
        HOST,
        {"id": 42, "title": "Fresh device", "workspace": None,
         "updated_at": "2026-12-04T00:00:00", "revision": "r:3"},
        [{"id": "m1", "role": "user", "content": "fresh"}],
    )
    kept = await list_remote_conversations(HOST)
    assert [row["conversation_id"] for row in kept] == ["42"]
    assert kept[0]["title"] == "Fresh device"






@pytest.mark.asyncio
async def test_fence_check_races_a_purge_committed_after_the_check(monkeypatch):
    """#1414 review (round 2): the generation re-check must hold the write
    lock, not just run inside a deferred transaction.

    The race the review demands, driven through the real code path: a
    writer opens its write transaction, passes its in-transaction check,
    and pauses BEFORE its write; the purge races in during that pause.
    With the check under BEGIN IMMEDIATE the writer holds the write lock
    across the pause, so the purge's BEGIN IMMEDIATE blocks on its busy
    timeout until the writer commits - the ordering is forced (writer
    first, purge second) and no orphan row survives. Pre-fix the deferred
    BEGIN took no write lock, the purge committed inside the pause window,
    and the writer's stale-snapshot write then collided with the purged
    state instead of being ordered behind it.
    """
    import asyncio
    import contextlib

    import backend.db.database as database_mod

    await _seed_cached_device()  # generation 0, one cached row

    # Pause the writer AFTER its BEGIN IMMEDIATE (write lock held) and
    # BEFORE its check/write land, with the event loop free so the purge
    # task genuinely races. The pause wraps open_db so it rides the real
    # upsert path.
    real_open_db = database_mod.open_db
    paused = asyncio.Event()
    release = asyncio.Event()

    class _PausingDB:
        def __init__(self, db):
            self._db = db

        async def execute(self, sql, *args, **kwargs):
            result = await self._db.execute(sql, *args, **kwargs)
            # Pause after the writer's transaction opens, whichever BEGIN
            # shape the code uses (the seam must fire pre-fix too, or the
            # negative control degrades into a timeout instead of the real
            # assertion).
            stripped = sql.strip()
            if stripped in ("BEGIN", "BEGIN IMMEDIATE") and not paused.is_set():
                paused.set()
                await release.wait()
            return result

        def __getattr__(self, name):
            return getattr(self._db, name)

        async def __aenter__(self):
            await self._db.__aenter__()
            return self

        async def __aexit__(self, *exc):
            return await self._db.__aexit__(*exc)

    @contextlib.asynccontextmanager
    async def _pausing_open_db():
        async with real_open_db() as db:
            yield _PausingDB(db)

    monkeypatch.setattr(database_mod, "open_db", _pausing_open_db)

    # A refresh that sampled the generation before any purge existed.
    writer = asyncio.create_task(upsert_remote_conversation(
        HOST,
        {"id": 42, "title": "Cached chat", "workspace": "C:/Proj",
         "updated_at": "2026-12-01T00:00:00", "revision": "r:1"},
        [{"id": "m1", "role": "user", "content": "hello"}],
        purge_generation=0,
    ))
    await asyncio.wait_for(paused.wait(), timeout=30)
    # The writer holds the write lock across the pause: the purge's
    # BEGIN IMMEDIATE must block on its busy timeout until the writer
    # commits. Pre-fix (deferred BEGIN, no lock) the purge committed here.
    purge_task = asyncio.create_task(purge_remote_device_cache(HOST))
    await asyncio.sleep(0.3)
    assert not purge_task.done(), (
        "the purge committed while the writer held the write-lock window "
        "(the in-transaction check does not hold the write lock)"
    )

    release.set()
    await asyncio.wait_for(writer, timeout=30)
    removed = await asyncio.wait_for(purge_task, timeout=30)
    # Ordering forced: the writer's write landed first, the purge then
    # removed exactly that row. No orphan survives.
    assert removed == 1, (
        f"purge removed {removed} row(s) - the writer slipped past the "
        "fence and recreated rows for the removed device"
    )
    assert await list_remote_conversations(HOST) == []
    assert not await get_remote_messages(HOST, "42")
    gen_after_first_purge = get_cache_purge_generation(HOST)

    # The purge bumped the generation: a stale token from before the purge
    # is fenced when the writer's check runs after the purge committed,
    # and a re-added device (no token -> the live generation) writes
    # normally.
    await upsert_remote_conversation(
        HOST,
        {"id": 42, "title": "Stale refresh", "workspace": None,
         "updated_at": "2026-12-05T00:00:00", "revision": "r:9"},
        [{"id": "m9", "role": "user", "content": "stale"}],
        purge_generation=0,
    )
    assert await list_remote_conversations(HOST) == []

    # Checkpoint AFTER the generation check: the writer passes its check
    # (its token still matches) and pauses BEFORE its write; the purge
    # races in during that pause. A check that does not hold the write
    # lock lets the purge commit inside the pause window, and the
    # writer's write then lands on purged state - the stale row must not
    # survive. (Round 2 review: the pre-fix test paused only at the BEGIN,
    # never after the check.)
    paused2 = asyncio.Event()
    release2 = asyncio.Event()

    class _PausingDB2:
        def __init__(self, db):
            self._db = db

        async def execute(self, sql, *args, **kwargs):
            result = await self._db.execute(sql, *args, **kwargs)
            stripped = sql.strip()
            if (stripped.startswith("SELECT sync_status FROM remote_conversations")
                    and not paused2.is_set()):
                # Paused AFTER the generation check passed and BEFORE any
                # write of this transaction.
                paused2.set()
                await release2.wait()
            return result

        def __getattr__(self, name):
            return getattr(self._db, name)

        async def __aenter__(self):
            await self._db.__aenter__()
            return self

        async def __aexit__(self, *exc):
            return await self._db.__aexit__(*exc)

    @contextlib.asynccontextmanager
    async def _pausing_open_db2():
        async with real_open_db() as db:
            yield _PausingDB2(db)

    monkeypatch.setattr(database_mod, "open_db", _pausing_open_db2)

    writer2 = asyncio.create_task(upsert_remote_conversation(
        HOST,
        {"id": 42, "title": "Racing refresh", "workspace": None,
         "updated_at": "2026-12-07T00:00:00", "revision": "r:5"},
        [{"id": "m5", "role": "user", "content": "racing"}],
        purge_generation=gen_after_first_purge,
    ))
    await asyncio.wait_for(paused2.wait(), timeout=30)
    # Writer paused after its check, before its write. Pre-fix (deferred
    # BEGIN, no write lock across the check) the purge commits right
    # here; with the check under BEGIN IMMEDIATE it must block instead.
    purge_task2 = asyncio.create_task(purge_remote_device_cache(HOST))
    await asyncio.sleep(0.3)
    assert not purge_task2.done(), (
        "the purge committed while the writer was paused between its "
        "generation check and its write (the check does not hold the "
        "write lock)"
    )
    release2.set()
    await asyncio.wait_for(writer2, timeout=30)
    removed2 = await asyncio.wait_for(purge_task2, timeout=30)
    # The writer's write landed first (it passed the check while the
    # purge was blocked); the purge then removed that row. The stale
    # writer's row must not survive the purge.
    assert removed2 == 1, (
        f"purge removed {removed2} row(s) - the writer slipped past the "
        "fence between its check and its write and recreated a row for "
        "the removed device"
    )
    assert await list_remote_conversations(HOST) == []
    assert not await get_remote_messages(HOST, "42")

    await upsert_remote_conversation(
        HOST,
        {"id": 42, "title": "Fresh device", "workspace": None,
         "updated_at": "2026-12-06T00:00:00", "revision": "r:3"},
        [{"id": "m1", "role": "user", "content": "fresh"}],
    )
    kept = await list_remote_conversations(HOST)
    assert [row["conversation_id"] for row in kept] == ["42"]
    assert kept[0]["title"] == "Fresh device"
