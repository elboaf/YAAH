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
    recover_running_fires,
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

    # Attempt 1: crash -> the row re-pends with attempts bumped and the
    # retry parks on the agent (retry_at one minute out).
    await sched._drain_fire_queue()
    await drain_pending()
    assert await _row_attempts(fire_id) >= 1
    # The deadline gate (#1382 review F3) holds the row until retry_at:
    # an immediate second drain must NOT re-claim it.
    await sched._drain_fire_queue()
    await drain_pending()
    assert await _row_state(fire_id) == "pending", (
        "a parked retry must not re-claim before its deadline")
    # The deadline passes: the row drains, attempt 2 crashes, the cap is
    # spent -> 'failed'.
    agent = await get_agent(row["id"])
    meta = json.loads(agent["retry_meta"])
    meta["retry_at"] = (datetime.now() - timedelta(seconds=1)).isoformat(
        timespec="seconds")
    await sched._patch(row["id"], retry_meta=json.dumps(meta))
    await sched._drain_fire_queue()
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


@pytest.mark.asyncio
async def test_queued_slot_never_double_fires(monkeypatch):
    """#1382 review (F1): a busy slot's ~60s postponement must not let the
    due tick direct-fire a slot that already has a queue row - the row is
    the only execution path."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        conv,
        next_fire_at=(datetime.now() - timedelta(seconds=1)).isoformat(
            timespec="seconds"),
    ))
    fired = []

    async def fake_fire(agent, **kw):
        fired.append(agent["id"])
        return "busy"

    monkeypatch.setattr(sched, "fire_agent", fake_fire)
    # The agent is mid-turn: the due tick queues the fire (one row), and
    # the drain skips it (busy). The slot's ~60s postpone comes due again
    # on the next tick - the row already exists, so the due loop must
    # skip this agent entirely (no second DIRECT fire; the drain stays
    # the only execution path and it is still busy).
    loop._running_convs.add(conv)
    try:
        await sched._tick()
        pending = await list_pending_fires(row["id"])
        assert len(pending) == 1
        fired.clear()
        await sched._tick()
        assert row["id"] not in fired, (
            "a slot with a pending queue row must never direct-fire")
    finally:
        loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_supersede_keeps_newer_rows_pending():
    """#1382 review (F2): a row appended AFTER keep_id was selected stays
    pending - only rows OLDER than the selected fire supersede."""
    from backend.db.database import open_db

    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    now = datetime.now()
    older = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:old",
        (now - timedelta(minutes=30)).isoformat(timespec="seconds"))
    newer = await enqueue_fire(
        row["id"], "manual", f"manual:{row['id']}:new",
        now.isoformat(timespec="seconds"))

    # Simulate the drain having selected the OLDER row as keep_id while a
    # newer row sits in the backlog: supersede must spare the newer row.
    await sched._supersede_backlog(row["id"], older["id"])
    async with open_db() as db:
        cur = await db.execute(
            "SELECT state FROM fire_queue WHERE id = ?", (newer["id"],))
        r = await cur.fetchone()
        assert r["state"] == "pending", (
            "a row appended after keep_id must stay pending")


@pytest.mark.asyncio
async def test_retry_row_waits_for_its_deadline(monkeypatch):
    """#1382 review (F3): a re-pended retry row with a parked retry_meta
    deadline is NOT re-claimed before the deadline; a first-time row
    (attempts 0) drains immediately."""
    import json as _json

    from backend.db.database import open_db

    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    retry_at = (datetime.now() + timedelta(minutes=5)).isoformat(
        timespec="seconds")
    await sched._patch(row["id"], retry_meta=_json.dumps({
        "attempts": 1, "scheduled_next": None, "retry_at": retry_at,
    }))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:retry",
        datetime.now().isoformat(timespec="seconds"))
    # Give the row one attempt so the deadline gate applies.
    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET attempts = 1 WHERE id = ?", (r["id"],))
        await db.commit()

    started = []

    async def fake_fire(agent, **kw):
        started.append(agent["id"])
        return "started"

    monkeypatch.setattr(sched, "fire_agent", fake_fire)
    await sched._drain_fire_queue()
    assert row["id"] not in started, (
        "a parked retry must not drain before retry_at")

    # First-time rows are never gated: attempts back to 0, no deadline.
    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET attempts = 0 WHERE id = ?", (r["id"],))
        await db.commit()
    await sched._patch(row["id"], retry_meta=None)
    await sched._drain_fire_queue()
    assert row["id"] in started, "a first-time row drains immediately"


@pytest.mark.asyncio
async def test_busy_verdict_after_claim_re_pends(monkeypatch):
    """#1382 review (F4): a drained fire whose fire_agent answers a
    no-start verdict (busy) leaves the claimed row re-pending, never
    stranded as 'running'."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:b1",
        datetime.now().isoformat(timespec="seconds"))

    async def busy_fire(agent, **kw):
        return "busy"

    monkeypatch.setattr(sched, "fire_agent", busy_fire)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 1))
    await sched._drain_fire_queue()
    assert await _row_state(r["id"]) == "pending", (
        "a busy verdict must re-pend the claimed row, never strand it")
    assert await _row_attempts(r["id"]) == 1


@pytest.mark.asyncio
async def test_startup_exception_re_pends_then_fails_with_bookkeeping(
    monkeypatch,
):
    """#1382 review (F5+F6): a drained fire that raises at startup goes
    back to pending while the budget lasts; at the cap it settles failed
    AND the agent carries the terminal failure status."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:s1",
        datetime.now().isoformat(timespec="seconds"))

    async def boom(agent, **kw):
        raise RuntimeError("startup exploded")

    monkeypatch.setattr(sched, "fire_agent", boom)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (1, 1))
    # Attempt 1: raised at startup, budget left -> re-pended.
    await sched._drain_fire_queue()
    assert await _row_state(r["id"]) == "pending"
    # Attempt 2: raised at startup, cap spent -> failed + status error.
    await sched._drain_fire_queue()
    assert await _row_state(r["id"]) == "failed"
    agent = await get_agent(row["id"])
    assert agent["last_status"] == "error", (
        "an exhausted drained-fire failure must set the agent's status")


@pytest.mark.asyncio
async def test_abandoned_running_row_recovers_on_boot(monkeypatch):
    """#1382 review (F10): a queue row left 'running' across a restart is
    recovered to pending with its budget charged; at the cap it settles
    failed visibly."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:ab",
        datetime.now().isoformat(timespec="seconds"))
    # Simulate the crash: the row sits 'running'.
    from backend.db.database import open_db

    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET state = 'running' WHERE id = ?",
            (r["id"],))
        await db.commit()

    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 1))
    await sched.startup_roll_forward()
    assert await _row_state(r["id"]) == "pending", (
        "an abandoned running row must recover to pending")
    assert await _row_attempts(r["id"]) == 1

    # At the cap: recovered straight to failed with the status bookkeeping.
    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET state = 'running', attempts = 2 "
            "WHERE id = ?", (r["id"],))
        await db.commit()
    await sched.startup_roll_forward()
    assert await _row_state(r["id"]) == "failed"
    agent = await get_agent(row["id"])
    assert agent["last_status"] == "error"


@pytest.mark.asyncio
async def test_queued_manual_one_shot_keeps_its_mode(monkeypatch):
    """#1382 review (F11), rewritten in round 5 (owed demand, thread
    DdAU): the queued row carries one_shot. A queued one-shot on a PAUSED
    agent is NOT refused - the drain CLAIMS it and the run starts while
    the agent stays paused, without resuming the agent or touching
    next_fire_at. An enabled one-shot fires with one_shot=True."""
    from httpx import ASGITransport, AsyncClient

    from backend.db.database import fire_row_one_shot, open_db
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, enabled=0))
    slot_before = None  # the paused agent's slot must stay untouched
    seen = []

    async def fake_run(cid, prompt, workspace, **kw):
        seen.append((cid, kw))
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://t") as c:
        loop._running_convs.add(conv)
        try:
            r = await c.post(f"/api/agents/{row['id']}/run?one_shot=true")
            assert r.status_code == 202, r.text
        finally:
            loop._running_convs.discard(conv)
        pending = await list_pending_fires(row["id"])
        assert len(pending) == 1
        # The payload recorded the one-shot mode.
        assert fire_row_one_shot(pending[0]) is True
        # Paused agent: the row IS claimed - the API's own paused
        # one-shot path already accepted the request (202 {queued}), and
        # the drain honors it while the agent stays paused. The run starts
        # without resuming the agent or touching next_fire_at.
        slot_before = (await get_agent(row["id"]))["next_fire_at"]
        await sched._drain_fire_queue()
        # Assert on THIS test's row only: the shared suite DB carries
        # other tests' stale-due agents (the paused-rows test documents
        # the leak), so `seen` can hold foreign conversations in a
        # full-file run.
        assert await wait_until(lambda: any(c == conv for c, _ in seen)), (
            "a paused agent's queued one-shot must run while paused")
    assert seen[0][1].get("scheduled") is True, (
        "the drained run is the queued fire's run")
    # The run consumed the row's mode; the row settles with the run.
    async def settled():
        return await _row_state(pending[0]["id"]) in ("done", "failed")

    assert await wait_until(settled), (
        "the queued one-shot's row settles with its run")
    agent = await get_agent(row["id"])
    assert agent["enabled"] == 0, (
        "the run must not resume the paused agent")
    assert agent["next_fire_at"] == slot_before, (
        "a queued one-shot never re-times the schedule")

    # Enabled agent, chat idle: a fresh one-shot fires WITH one_shot=True.
    await sched._patch(row["id"], enabled=1)
    r2 = await enqueue_fire(
        row["id"], "manual", f"manual:{row['id']}:os2",
        datetime.now().isoformat(timespec="seconds"), one_shot=True)
    await sched._drain_fire_queue()
    assert await wait_until(
        lambda: sum(1 for c, _ in seen if c == conv) == 2), (
        "the enabled queued one-shot must run")
    assert seen[-1][1].get("scheduled") is True
    async def settled2():
        return await _row_state(r2["id"]) in ("done", "failed")

    assert await wait_until(settled2), (
        "the second queued one-shot's row settles with its run")


@pytest.mark.asyncio
async def test_real_busy_path_postponement_does_not_double_fire(monkeypatch):
    """#1382 review round 2 (F1): the REAL busy path - fire_agent's busy
    pre-check writes the ~60s postponement itself, then the tick's
    _enqueue_slot_fire CAS must compare against the slot the database
    ACTUALLY holds (the postponement), not the caller's stale pre-fire
    read. A stale expected value is a guaranteed no-op and the postponed
    slot stays due: a later tick direct-fires the same slot again.
    run_agent is faked (the run never starts), fire_agent is NOT."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        conv,
        next_fire_at=(datetime.now() - timedelta(seconds=1)).isoformat(
            timespec="seconds"),
    ))

    async def never_start(cid, prompt, workspace, **kw):
        raise RuntimeError("the run must never start")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", never_start)
    # The agent is mid-turn: fire_agent's busy pre-check fires for real.
    loop._running_convs.add(conv)
    try:
        await sched._tick()
        # The busy path postponed the slot ~60s out (fire_agent's write),
        # and the queue-row CAS then replaced it with the NEXT recurring
        # slot - computed from `now` (interval 30m -> now + 30m), strictly
        # after the postponement (now + 60s). A stale expected value would
        # have no-opped the CAS and left the postponement standing.
        agent = await get_agent(row["id"])
        stored = datetime.fromisoformat(agent["next_fire_at"])
        assert stored > datetime.now() + timedelta(minutes=29), (
            "the slot advance must replace the busy postponement with the "
            "next recurring slot, not no-op against the caller's stale "
            "pre-fire read")
        assert len(await list_pending_fires(row["id"])) == 1
    finally:
        loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_schedule_edit_before_slot_re_read_wins_the_cas(monkeypatch):
    """#1382 review round 3 (owed demand, thread DdAO): a schedule EDIT
    that commits after fire_agent's busy verdict but before
    _enqueue_slot_fire re-reads the row must survive the slot advance.
    The advance now CAS-es against the observed slot AND schedule: the
    edited row no-ops the stale write, so the edited schedule keeps its
    own slot (the 60-minute fallback), and the queue row stays durable.
    A slot-only CAS would have matched the re-read and replaced the
    edited slot with the old snapshot's next slot (now + 30m)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        conv,
        next_fire_at=(datetime.now() - timedelta(seconds=1)).isoformat(
            timespec="seconds"),
    ))

    async def never_start(cid, prompt, workspace, **kw):
        raise RuntimeError("the run must never start")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", never_start)
    loop._running_convs.add(conv)
    # The edit commits inside the busy path's await window: fire_agent's
    # busy pre-check reads the agent row, then awaits the settle/verdict
    # path -- the PATCH lands between those awaits and the queue-append,
    # so the re-read below sees the EDITED schedule.
    edited = {"schedule_type": "interval",
              "schedule_spec": json.dumps({"minutes": 60})}
    real_get_agent = sched.get_agent
    fired = {"edit": False}

    async def racing_get_agent(agent_id):
        agent = await real_get_agent(agent_id)
        if not fired["edit"] and agent and agent.get("next_fire_at"):
            fired["edit"] = True
            await sched._patch(agent_id, **edited)
        return await real_get_agent(agent_id)

    monkeypatch.setattr(sched, "get_agent", racing_get_agent)
    try:
        await sched._tick()
        agent = await get_agent(row["id"])
        assert (agent["schedule_type"], agent["schedule_spec"]) == (
            edited["schedule_type"], edited["schedule_spec"]), (
            "the concurrent edit must survive the slot advance")
        stored = datetime.fromisoformat(agent["next_fire_at"])
        assert stored > datetime.now() + timedelta(minutes=59), (
            "the edited schedule keeps its own slot - the stale slot "
            "computed from the old 30m snapshot must not land on it")
        assert len(await list_pending_fires(row["id"])) == 1, (
            "the queue row stays durable through the lost CAS")
    finally:
        loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_paused_agent_rows_stay_pending_and_drain_after_resume(
    monkeypatch,
):
    """#1382 review round 2 (F2): a paused agent's regular queue rows are
    never claimed - repeated drains must not burn the retry budget on
    'disabled' refusals. The rows stay pending and drain after a resume."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, enabled=0))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:pz",
        datetime.now().isoformat(timespec="seconds"))

    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    # Three drains while paused: the row is never claimed, never charged,
    # never failed. Assert on THIS test's row only (the shared suite DB
    # carries other tests' stale-due agents - a foreign row can land in
    # `ran`; the busy-slot test documents the same leak).
    for _ in range(3):
        await sched._drain_fire_queue()
        await drain_pending()
        assert await _row_state(r["id"]) == "pending"
        assert await _row_attempts(r["id"]) == 0
    assert conv not in ran, "a paused agent's fire must never run"
    # Resume: the next drain claims and runs the fire.
    await sched._patch(row["id"], enabled=1)
    await sched._drain_fire_queue()
    assert await wait_until(lambda: conv in ran), (
        "a resumed agent's queued fire must drain")


@pytest.mark.asyncio
async def test_supersede_raise_re_pends_claimed_row(monkeypatch):
    """#1382 review round 2 (F3): a raise inside the backlog supersede
    (the pending-row read) must not strand the just-claimed row as
    'running' - the startup-failure handler re-pends it while the budget
    lasts."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:sb",
        datetime.now().isoformat(timespec="seconds"))

    async def boom(agent_id, keep_id):
        raise RuntimeError("backlog read exploded")

    monkeypatch.setattr(sched, "_supersede_backlog", boom)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 1))
    await sched._drain_fire_queue()
    assert await _row_state(r["id"]) == "pending", (
        "a supersede raise must re-pend the claimed row, never strand it")


@pytest.mark.asyncio
async def test_enqueue_fire_non_duplicate_integrity_error_propagates():
    """#1382 review round 2 (F4): only the source_id unique conflict
    answers None. Any other IntegrityError (an FK violation after the
    agent row was deleted) PROPAGATES - the caller must never report a
    lost row as 'already queued'."""
    import aiosqlite

    with pytest.raises(aiosqlite.IntegrityError):
        await enqueue_fire(
            "no-such-agent", "manual", "manual:x:1",
            datetime.now().isoformat(timespec="seconds"))


@pytest.mark.asyncio
async def test_recovery_charges_attempts_atomically(monkeypatch):
    """#1382 review round 2 (F5): the crash recovery's state flip AND
    attempt charge commit in ONE write - the recovered row never sits
    'pending' without its charge (an uncharged recovery would let the
    fire run past its retry budget)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:rc",
        datetime.now().isoformat(timespec="seconds"))
    from backend.db.database import open_db

    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET state = 'running' WHERE id = ?",
            (r["id"],))
        await db.commit()

    recovered = await recover_running_fires()
    assert [x["id"] for x in recovered] == [r["id"]]
    # One write landed both: pending AND charged.
    assert await _row_state(r["id"]) == "pending"
    assert await _row_attempts(r["id"]) == 1


@pytest.mark.asyncio
async def test_drain_never_claims_a_row_over_the_retry_budget(monkeypatch):
    """#1382 review round 3 (owed demand, thread DdAe): the attempt cap
    is decided at claim time. A pending row whose attempts already exceed
    the budget - the shape a boot crash between recover_running_fires
    (charged) and the settle loop leaves behind - must settle 'failed'
    visibly at the next drain, never run."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:cap",
        datetime.now().isoformat(timespec="seconds"))
    from backend.db.database import open_db

    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET state = 'pending', attempts = 3 WHERE id = ?",
            (r["id"],))
        await db.commit()

    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 1))
    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await sched._drain_fire_queue()
    assert await _row_state(r["id"]) == "failed", (
        "a charged-over-cap pending row settles failed at claim time")
    assert conv not in ran, "an over-cap row must never run"
    agent = await get_agent(row["id"])
    assert agent["last_status"] == "error", (
        "the cap settle owes the terminal bookkeeping")


@pytest.mark.asyncio
async def test_interrupted_recovery_pending_cap_row_settles_failed_at_drain(monkeypatch):
    """#1382 review round 2 owed demand: the cap decision is
    crash-safe. A boot crash between recover_running_fires' committed
    charge and startup_roll_forward's settle loop leaves an
    over-budget row 'pending' - recovery never looks at pending rows
    again. The next drain must settle it 'failed' visibly at claim
    time; the fire must never run past its retry budget."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:icr",
        datetime.now().isoformat(timespec="seconds"))
    from backend.db.database import open_db

    # The crash window, exactly: recover_running_fires committed the
    # charge (a running row -> pending, attempts + 1), then the
    # process died before the settle loop could fail the capped row.
    # The row is left 'running' with the charge that pushes it OVER the
    # budget (retry_count 2: attempts 2 -> 3 on recovery).
    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET state = 'running', attempts = 2 "
            "WHERE id = ?",
            (r["id"],))
        await db.commit()
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 1))
    from backend.db.database import recover_running_fires as _db_recover
    await _db_recover()  # committed charge: pending, attempts 3 (over cap)
    assert await _row_state(r["id"]) == "pending"
    assert await _row_attempts(r["id"]) == 3, (
        "the recovery charge survives the crash")
    # The settle loop never ran (crash). Recovery passes on later
    # boots never see a pending row - only the drain can settle it.
    await sched.startup_roll_forward()
    assert await _row_state(r["id"]) == "pending", (
        "recovery selects only running rows; the pending leftover survives")

    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await sched._drain_fire_queue()
    assert await _row_state(r["id"]) == "failed", (
        "the crash-leftover over-cap pending row settles failed at claim")
    assert conv not in ran, "an over-cap row must never run"
    agent = await get_agent(row["id"])
    assert agent["last_status"] == "error", (
        "the cap settle owes the terminal bookkeeping")


@pytest.mark.asyncio
async def test_agent_update_mid_fire_does_not_recover_live_row(monkeypatch):
    """#1382 review round 2 (F6): startup_roll_forward runs after every
    agent CRUD too. A 'running' queue row whose fire is LIVE must not be
    recovered by that pass - only the boot pass (boot=True) recovers
    crash leftovers."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    r = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:lf",
        datetime.now().isoformat(timespec="seconds"))
    from backend.db.database import open_db

    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET state = 'running' WHERE id = ?",
            (r["id"],))
        await db.commit()

    # The agent-CRUD pass (boot=False): the live row is untouched.
    await sched.startup_roll_forward(boot=False)
    assert await _row_state(r["id"]) == "running", (
        "an agent update mid-fire must never recover the live row")
    assert await _row_attempts(r["id"]) == 0
    # The boot pass: the same row recovers (charged).
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 1))
    await sched.startup_roll_forward(boot=True)
    assert await _row_state(r["id"]) == "pending"
    assert await _row_attempts(r["id"]) == 1


@pytest.mark.asyncio
async def test_slot_advance_uses_fresh_clock_not_the_ticks_stale_now(monkeypatch):
    """#1382 review round 4 (owed demand, thread ...MUT43w): the slot
    advance computes the next recurring slot from FRESH wall-clock time,
    never the tick's frozen `now`. A tick that started at 23:59:58 with a
    daily 07:00 schedule, plus an edit committing inside its await window,
    must not land the advance on the stale clock's 07:00 TODAY (already
    past at advance time) - the fresh clock rolls it to tomorrow 07:00.
    """
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        conv,
        next_fire_at=(datetime.now() - timedelta(seconds=1)).isoformat(
            timespec="seconds"),
    ))

    async def never_start(cid, prompt, workspace, **kw):
        raise RuntimeError("the run must never start")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", never_start)
    loop._running_convs.add(conv)
    # The edit commits inside the tick's await window, after `now` froze:
    # a daily 07:00 schedule lands on the row while the tick still holds
    # its stale clock.
    edited = {"schedule_type": "daily",
              "schedule_spec": json.dumps({"time": "07:00"})}
    real_get_agent = sched.get_agent
    fired = {"edit": False}

    async def racing_get_agent(agent_id):
        agent = await real_get_agent(agent_id)
        if not fired["edit"] and agent and agent.get("next_fire_at"):
            fired["edit"] = True
            await sched._patch(agent_id, **edited)
        return await real_get_agent(agent_id)

    monkeypatch.setattr(sched, "get_agent", racing_get_agent)
    try:
        await sched._tick()
        agent = await get_agent(row["id"])
        assert (agent["schedule_type"], agent["schedule_spec"]) == (
            edited["schedule_type"], edited["schedule_spec"]), (
            "the concurrent edit survives the slot advance")
        stored = datetime.fromisoformat(agent["next_fire_at"])
        # The stale-clock roll would put the slot at 07:00 TODAY - within
        # a day in the PAST. The fresh-clock roll is strictly ahead.
        assert stored > datetime.now(), (
            "the advance must compute from fresh wall-clock time - the "
            "the tick's frozen `now` can be stale by the await window "
            "and land a past daily slot")
        assert len(await list_pending_fires(row["id"])) == 1, (
            "the queue row stays durable through the slot advance")
    finally:
        loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_paused_queued_one_shot_api_detail_says_stays_paused(monkeypatch):
    """#1382 review round 4 (owed demand, thread ...MUT5kA), rewritten in
    round 5 (owed demand, thread DdAU): the drain now CLAIMS a paused
    agent's queued one-shot - the run starts while the agent stays paused.
    The 202 the API answers must tell that story: the agent is paused at
    queue time (the pause landed between the API's entry read and
    fire_agent's verdict - fire_agent answered busy for the mid-turn
    chat), so the detail promises the run starts WHILE PAUSED - not "when
    the turn finishes" (there is no turn; the agent is paused) and not
    the old "after the resume"."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, enabled=1))

    async def busy_verdict(agent, **kw):
        # fire_agent answered busy for the mid-turn chat; the entry read
        # passed it an enabled row, the pause lands in the stored row
        # inside the verdict window.
        return "busy"

    monkeypatch.setattr(sched, "fire_agent", busy_verdict)
    from backend.main import api_agents_run
    from backend.main import db_get_agent as real_db_get_agent
    paused = {"done": False}

    async def pausing_db_get_agent(agent_id):
        agent = await real_db_get_agent(agent_id)
        if not paused["done"] and agent:
            paused["done"] = True
            await sched._patch(agent_id, enabled=0)
        return await real_db_get_agent(agent_id)

    from backend import main as main_mod
    monkeypatch.setattr(main_mod, "db_get_agent",
                        pausing_db_get_agent)
    resp = await api_agents_run(row["id"], one_shot=True)
    assert paused["done"], "the race window never opened"
    assert resp.status_code == 202
    body = json.loads(resp.body)
    assert body["ok"] and body["queued"]
    assert "stays paused" in body["detail"], (
        "the 202 detail must tell the paused one-shot story")
    assert "resumed" not in body["detail"]
    assert "turn finishes" not in body["detail"]


@pytest.mark.asyncio
async def test_budget_rides_the_claim_the_drain_snapshot_race(monkeypatch):
    """#1382 review round 5 (owed demand): the retry budget is decided on
    THE CLAIMED row - the budget guard is the claim's own WHERE clause, so
    no interleaving of a queued fire can claim an over-budget row blind.

    The demanded shape: the drain's snapshot holds over-budget row A; a
    fire queues within-budget row B before the drain reaches the claim.
    The old shape decided the cap on the fresh read (B, within budget ->
    passed) and then claimed the SNAPSHOT row A blind - A ran past its
    retry budget. The fix: the claim re-selects the newest pending row and
    flips it WITH `attempts <= cap` in the same UPDATE. Under the race it
    flips B (or nothing) - A is never claimed, never runs."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    a = await enqueue_fire(
        row["id"], "scheduled", f"scheduled:{row['id']}:race-a",
        datetime.now().isoformat(timespec="seconds"))
    from backend.db.database import open_db

    # A: over budget (retry cap 2), pending - the snapshot newest.
    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET state = 'pending', attempts = 3 WHERE id = ?",
            (a["id"],))
        await db.commit()
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 1))

    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)

    real_list = sched._db_list_pending_fires
    armed = {"done": False}

    async def racing_list(agent_id=None):
        # The agent-scoped call is the drain's fresh re-read: B lands
        # right after it - between the cap check and the claim, the exact
        # gap the bot named. The fresh read sees B (within budget, the
        # cap check passes) while keep is still A (over budget).
        rows = await real_list(agent_id)
        if agent_id is not None and not armed["done"]:
            armed["done"] = True
            await enqueue_fire(
                row["id"], "scheduled", f"scheduled:{row['id']}:race-b",
                datetime.now().isoformat(timespec="seconds"))
            rows = await real_list(agent_id)
        return rows

    monkeypatch.setattr(sched, "_db_list_pending_fires", racing_list)
    await sched._drain_fire_queue()
    monkeypatch.setattr(sched, "_db_list_pending_fires", real_list)

    # A: never CLAIMED - retired by the backlog rule (B is newer) or
    # still pending; either way its row state proves the claim did not
    # take it. B (within budget) was claimed and its fire ran.
    assert await _row_state(a["id"]) != "running", (
        "A was never claimed - the claim re-selected the newest (B)")
    assert conv in ran, "B's fire ran - the claim took the within-budget row"
    assert await _row_state(a["id"]) in ("superseded", "pending"), (
        "A retired visibly, never run")
