"""#1382: the fire queue - a scheduled fire becomes durable work.

A clock slot (or "Run now") appends one durable fire_queue row instead of
losing the fire to a busy chat or a crash. The scheduler's tick drains
pending rows when the agent is idle: busy-slot -> pending -> idle-drain ->
transcript chip; crash -> re-drain; source_id UNIQUE dedupes a double
tick; agent delete cascades the pending rows away; a slot missed while
YAAH is closed still skips silently (ADR-0038); several pending fires for
one agent drain the newest and settle the older ones 'superseded', each
leaving a labeled transcript row.
"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import (
    create_agent,
    create_conversation,
    enqueue_fire,
    get_agent,
    get_messages,
    list_pending_fires,
)


def make_agent(conv, **kw):
    import uuid

    fields = {
        "id": kw.pop("id", None) or uuid.uuid4().hex[:12],
        "workspace": "C:/ws",
        "name": "nightly",
        "prompt": "summarize commits",
        "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 30}),
        "approval_policy": "sandbox-only",
        "enabled": 1,
        "memory_enabled": 1,
        "conversation_id": conv,
    }
    fields.update(kw)
    return fields


async def drain_pending(max_wait=2.0):
    for _ in range(int(max_wait / 0.01)):
        await asyncio.sleep(0.01)


async def wait_until(pred, timeout=5.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        result = pred()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.mark.asyncio
async def test_busy_slot_queues_and_idle_drain_runs_with_chip(monkeypatch):
    """AC 1 + 9: a slot firing on a busy agent creates a pending row (no
    409 to any caller); when the agent goes idle the tick drains it and
    the run starts with the fire prompt, leaving a labeled chip row."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        conv,
        next_fire_at=(datetime.now() - timedelta(seconds=1)).isoformat(
            timespec="seconds"),
    ))
    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append((cid, prompt, kw.get("user_meta")))
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    # The agent is mid-turn: the due tick must NOT lose the fire.
    loop._running_convs.add(conv)
    try:
        await sched._tick()
        pending = await list_pending_fires(row["id"])
        assert len(pending) == 1, "a busy slot must append one queue row"
        assert pending[0]["source"] == "scheduled"
        assert pending[0]["state"] == "pending"
        # The agent goes idle: the next tick drains the row. The drain
        # runs inside _tick, which fires EVERY due agent and drains EVERY
        # pending row in the shared suite DB - a foreign test's leaked
        # stale-due agent can land in `ran` before this test's own run.
        # Assert on this test's OWN row only (cid == conv), never ran[0].
        loop._running_convs.discard(conv)
        await sched._tick()
        assert await wait_until(
            lambda: any(r[0] == conv for r in ran)
        ), "drain must start this agent's run"
        await drain_pending()
        mine = next(r for r in ran if r[0] == conv)
        assert mine[1].startswith("summarize commits")
        # The transcript chip is labeled with the fire slot (#1382 AC 9).
        meta = mine[2] or {}
        assert meta.get("agent_prompt") is True
        assert meta.get("fire_label"), "a drained fire's chip carries its slot label"
    finally:
        loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_crash_stays_pending_redrains_then_settles(monkeypatch):
    """AC 2: a fire whose run crashes stays pending and re-drains; after
    the attempts cap it settles 'failed' (visible, not silent)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))

    async def crash(cid, prompt, workspace, **kw):
        raise RuntimeError("provider down")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", crash)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (1, 1))
    fire_id = (await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:T1",
        datetime.now().isoformat(timespec="seconds"),
    ))["id"]

    # Attempt 1: crash -> the row re-pends with attempts bumped.
    await sched._tick()
    await drain_pending()
    assert await _row_attempts(fire_id) >= 1
    # Attempt 2: crash -> the cap is spent -> 'failed'.
    await sched._tick()
    await drain_pending()
    assert await _row_state(fire_id) == "failed", (
        "an exhausted queued fire must settle 'failed', never stay pending")


async def _row_state(fire_id):
    from backend.db.database import open_db

    async with open_db() as db:
        cur = await db.execute(
            "SELECT state FROM fire_queue WHERE id = ?", (fire_id,))
        r = await cur.fetchone()
        return r["state"] if r else None


async def _row_attempts(fire_id):
    from backend.db.database import open_db

    async with open_db() as db:
        cur = await db.execute(
            "SELECT attempts FROM fire_queue WHERE id = ?", (fire_id,))
        r = await cur.fetchone()
        return r["attempts"] if r else -1


@pytest.mark.asyncio
async def test_double_tick_dedupes_by_source_id():
    """AC 3: two ticks for the same slot never create two rows - the
    UNIQUE source_id is the dedupe."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    slot = (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds")
    now = datetime.now()

    loop._running_convs.add(conv)
    try:
        agent = await get_agent(row["id"])
        # Two ticks for the same slot: fire_agent refuses busy both times,
        # the tick appends - the UNIQUE source_id keeps ONE row.
        await sched._enqueue_slot_fire({**agent, "next_fire_at": slot}, now)
        await sched._enqueue_slot_fire({**agent, "next_fire_at": slot}, now)
        pending = await list_pending_fires(row["id"])
        assert len(pending) == 1
        assert pending[0]["source_id"] == f"scheduled:{row['id']}:{slot}"
        # The enqueue helper itself dedupes too.
        again = await enqueue_fire(
            row["id"], "scheduled", pending[0]["source_id"], slot)
        assert again is None
    finally:
        loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_delete_agent_cascades_pending_rows(monkeypatch):
    """AC 4: deleting the agent deletes its pending fire rows (FK cascade);
    no run starts for a deleted agent."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    fire_id = (await enqueue_fire(
        row["id"], "manual", f"manual:{row['id']}:x1",
        datetime.now().isoformat(timespec="seconds"),
    ))["id"]

    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://t") as c:
        r = await c.delete(f"/api/agents/{row['id']}")
    assert r.status_code == 200
    # The FK cascade took the pending rows with the agent row.
    pending = await list_pending_fires()
    assert all(f["agent_id"] != row["id"] for f in pending), (
        "deleting the agent must cascade its pending fire rows away")
    # The deleted agent's row is gone from the queue: nothing left to run.
    # (The cascade is the guarantee - a global drain may legitimately run
    # OTHER tests' pending rows in the shared DB, so this test asserts on
    # its own rows only.)
    assert fire_id not in [f["id"] for f in await list_pending_fires()]
    assert ran == [], (
        "deleting the agent must not start any run for it")


@pytest.mark.asyncio
async def test_missed_while_closed_still_skips_silently():
    """AC 5 (ADR-0038 regression): a slot missed while YAAH is closed is
    NOT queued - the boot pass skips it and rolls the slot forward."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        conv,
        next_fire_at=(datetime.now() - timedelta(hours=6)).isoformat(
            timespec="seconds"),
    ))
    fired = []

    async def fake_run(cid, prompt, workspace, **kw):
        fired.append(cid)
        return
        yield  # pragma: no cover

    original = loop.run_agent
    loop.run_agent = fake_run
    try:
        await sched.startup_roll_forward()
        await drain_pending()
    finally:
        loop.run_agent = original
    assert fired == []
    assert await list_pending_fires(row["id"]) == [], (
        "a slot missed while closed must never become a queue row")
    agent = await get_agent(row["id"])
    assert datetime.fromisoformat(agent["next_fire_at"]) > datetime.now()


@pytest.mark.asyncio
async def test_run_now_on_idle_runs_now_on_busy_queues(monkeypatch):
    """AC 6: "Run now" on an idle agent behaves as today; on a busy agent
    it queues (202 {ok, queued}) instead of erroring."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://t") as c:
        # Idle: starts now, exactly as today.
        r = await c.post(f"/api/agents/{row['id']}/run")
        assert r.status_code == 200, r.text
        await drain_pending()
        assert ran == [conv]
        # Busy: queued, 202 - never a 409.
        loop._running_convs.add(conv)
        try:
            r = await c.post(f"/api/agents/{row['id']}/run")
            assert r.status_code == 202, r.text
            body = r.json()
            assert body["ok"] is True and body["queued"] is True
        finally:
            loop._running_convs.discard(conv)
        pending = await list_pending_fires(row["id"])
        assert len(pending) == 1
        assert pending[0]["source"] == "manual"


@pytest.mark.asyncio
async def test_backlog_newest_drains_older_superseded(monkeypatch):
    """AC 7: several pending fires for one agent - the newest drains, the
    older ones settle 'superseded', each with a labeled transcript row."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    now = datetime.now()
    ids = []
    for i in range(3):
        r = await enqueue_fire(
            row["id"], "scheduled", f"scheduled:{row['id']}:slot{i}",
            (now - timedelta(minutes=30 - i)).isoformat(timespec="seconds"),
        )
        ids.append(r["id"])

    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await sched._tick()
    await drain_pending()
    # The drain runs inside _tick (shared suite DB): wait for THIS
    # agent's own drain, never a foreign test's leaked run.
    assert await wait_until(lambda: conv in ran), "the newest fire must drain"
    from backend.db.database import open_db

    async with open_db() as db:
        cur = await db.execute(
            "SELECT state FROM fire_queue WHERE id = ?", (ids[-1],))
        r = await cur.fetchone()
        assert r["state"] in ("running", "done"), (
            f"the newest fire settled {r['state']!r}, want running/done")
    for old_id in ids[:-1]:
        async with open_db() as db:
            cur = await db.execute(
                "SELECT state FROM fire_queue WHERE id = ?", (old_id,))
            r = await cur.fetchone()
            assert r["state"] == "superseded", (
                f"backlog row {old_id} settled {r['state']!r}, want 'superseded'")
    # Each superseded row left a labeled transcript row.
    msgs = await get_messages(conv)
    chips = [m for m in msgs if (m.get("meta") or {}).get("fire_superseded")]
    assert len(chips) == len(ids) - 1


@pytest.mark.asyncio
async def test_agent_view_carries_pending_fires():
    """AC 8: the sidebar marker reads pending_fires off the agent view."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:v1",
        datetime.now().isoformat(timespec="seconds"),
    )
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://t") as c:
        r = await c.get("/api/agents")
        body = r.json()
        agent = next(a for a in body["agents"] if a["id"] == row["id"])
        assert agent["pending_fires"] == 1
