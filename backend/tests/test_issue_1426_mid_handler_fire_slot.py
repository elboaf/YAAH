import asyncio, json
from datetime import datetime, timedelta
import pytest
from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import (create_agent, create_conversation, get_agent,
                                 update_agent as db_update_agent)
from backend.tests.test_scheduler import make_agent
pytestmark = pytest.mark.asyncio

async def test_fire_stamp_and_settle_inside_handler_clobbers_edit(tmp_path, monkeypatch):
    from backend.main import app
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="repro-lost-edit", workspace=str(tmp_path), conversation_id=conv,
        next_fire_at=(datetime.now() + timedelta(hours=999)).isoformat(timespec="seconds")))
    aid = agent_row["id"]

    async def gated_run(cid, prompt, workspace, **kw):
        assert loop.try_begin_run(cid) is True
        yield json.dumps({"type": "text", "text": "done"})
    monkeypatch.setattr(loop, "run_agent", gated_run)

    state = {"agent": None, "done": False}
    async def update_with_fire(agent_id, fields):
        rec = await db_update_agent(agent_id, fields)
        if state["agent"] is not None and not state["done"]:
            state["done"] = True
            task = asyncio.create_task(sched.fire_agent(state["agent"]))
            state["agent"] = None
            await task
            assert sched.run_marker(agent_id) is None  # stamp-and-settle invisible
        return rec

    from backend import main
    state["agent"] = await get_agent(aid)  # the fire's pre-write row read
    monkeypatch.setattr(main, "db_update_agent", update_with_fire)

    body = {"workspace": str(tmp_path), "name": "nightly", "prompt": "summarize commits",
            "schedule_type": "daily", "schedule_spec": {"time": "09:00"},
            "model": "", "effort": "", "notify_on_success": False, "enabled": True}
    from httpx import ASGITransport, AsyncClient
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.patch(f"/api/agents/{aid}", json=body)
    assert r.status_code == 200

    row = await get_agent(aid)
    assert row["schedule_type"] == "daily"
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert (slot.hour, slot.minute) == (9, 0)
    loop._running_convs.discard(conv)


async def test_park_and_status_commit_atomically(tmp_path, monkeypatch):
    """#1426 review (atomicity): the fire's slot CAS and its run-status
    write commit in ONE transaction. When the status write fails, the CAS
    must roll back too -- a half-landed park (slot advanced, no status)
    leaves the missed fire with no durable evidence."""
    from backend.db.database import cas_next_fire_with_status

    conv = await create_conversation("agent chat", chat_type="agent")
    slot0 = (datetime.now() + timedelta(hours=999)).isoformat(timespec="seconds")
    agent_row = await create_agent(make_agent(
        id="atomic-park", workspace=str(tmp_path), conversation_id=conv,
        next_fire_at=slot0, last_status="ok"))
    aid = agent_row["id"]

    async def boom(*a, **kw):
        raise RuntimeError("status write failed")

    # The helper's second UPDATE (the status write) goes through db.execute
    # directly; fail the FIRST execute that carries the status columns.
    import backend.db.database as dbmod
    real_execute = dbmod.get_db

    async def failing_get_db():
        db = await real_execute()
        orig = db.execute

        async def execute(sql, *args, **kwargs):
            if "last_status = ?" in sql:
                raise RuntimeError("status write failed")
            return await orig(sql, *args, **kwargs)

        db.execute = execute
        return db

    monkeypatch.setattr(dbmod, "get_db", failing_get_db)
    with pytest.raises(RuntimeError):
        await cas_next_fire_with_status(
            aid, slot0, "PARKED", {"last_status": "running"})
    monkeypatch.undo()

    row = await get_agent(aid)
    assert row["next_fire_at"] == slot0, (
        "the CAS must roll back with the failed status write -- a half-landed "
        "park is exactly the missed-fire-with-no-evidence shape")
    assert row["last_status"] == "ok"

    # Lost-CAS preservation: a concurrent edit's slot survives AND the
    # status write still commits standalone.
    landed = await cas_next_fire_with_status(
        aid, "SOME-OTHER-EDIT", "PARKED2", {"last_status": "running"})
    assert landed is False
    row = await get_agent(aid)
    assert row["next_fire_at"] == slot0, "the concurrent edit's slot must survive"
    assert row["last_status"] == "running", (
        "a lost CAS must NOT drop the status write -- the row would stay "
        "last_status='running' forever without it")


async def test_patch_recovery_lost_cas_keeps_concurrent_edit(tmp_path, monkeypatch):
    """#1426 review (recovery race): the PATCH handler's post-write
    recovery write is conditional on the observed row. An idle PATCH moves
    next_fire_at itself, so recovery fires with no fire at all; a SECOND
    PATCH committing a different schedule inside the first handler's
    re-read await must keep its own schedule AND slot -- the first
    handler's recovery write is a no-op, not an old-cadence overwrite."""
    from httpx import ASGITransport, AsyncClient

    from backend import main
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    # Daily 09:00 schedule; the row's slot is far in the future so no fire
    # is due anywhere in this test.
    slot_a = (datetime.now() + timedelta(hours=999)).isoformat(timespec="seconds")
    agent_row = await create_agent(make_agent(
        id="recovery-race", workspace=str(tmp_path), conversation_id=conv,
        schedule_type="daily", schedule_spec=json.dumps({"time": "09:00"}),
        next_fire_at=slot_a))
    aid = agent_row["id"]

    async def gated_run(cid, prompt, workspace, **kw):
        yield json.dumps({"type": "text", "text": "done"})

    monkeypatch.setattr(loop, "run_agent", gated_run)

    # PATCH B commits a daily 11:00 schedule (and its own slot) INSIDE
    # PATCH A's recovery re-read await: A's `fresh` read sees the 09:00
    # schedule + slot_a; B then rewrites the row; A's conditional recovery
    # write must find the schedule/slot moved and land nothing.
    gate = asyncio.Event()
    real_get = main.db_get_agent
    reads = {"n": 0}

    async def gated_get(agent_id):
        row = await real_get(agent_id)
        reads["n"] += 1
        # The handler's recovery re-read is the SECOND db_get_agent of the
        # PATCH (the first is the entry read). Hold A there while B commits.
        if reads["n"] == 2 and not gate.is_set():
            body_b = {"workspace": str(tmp_path), "name": "nightly",
                      "prompt": "summarize commits",
                      "schedule_type": "daily",
                      "schedule_spec": {"time": "11:00"},
                      "model": "", "effort": "", "notify_on_success": False,
                      "enabled": True}
            async with AsyncClient(transport=ASGITransport(app=app),
                                   base_url="http://t") as c:
                rb = await c.patch(f"/api/agents/{aid}", json=body_b)
            assert rb.status_code == 200
            gate.set()
        return row

    monkeypatch.setattr(main, "db_get_agent", gated_get)

    body_a = {"workspace": str(tmp_path), "name": "nightly",
              "prompt": "summarize commits",
              "schedule_type": "daily", "schedule_spec": {"time": "09:00"},
              "model": "", "effort": "", "notify_on_success": False,
              "enabled": True}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        ra = await c.patch(f"/api/agents/{aid}", json=body_a)
    assert ra.status_code == 200

    row = await real_get(aid)
    assert row["schedule_spec"] == json.dumps({"time": "11:00"}), (
        "PATCH B's schedule must survive")
    slot_b = datetime.fromisoformat(row["next_fire_at"])
    assert (slot_b.hour, slot_b.minute) == (11, 0), (
        "PATCH A's recovery must NOT land its old-cadence slot under "
        "PATCH B's schedule -- the conditional write is a no-op when the "
        "observed row moved")



async def test_rename_patch_does_not_steal_retry_slot_from_settling_fire(
        tmp_path, monkeypatch):
    """#1426 review (marker-owning settle): the slot-movement recovery
    signal counts only while NO run marker is up. A failing fire's
    retry-park write commits BEFORE clear_run_marker, so a PATCH that
    reads the row inside that await window sees the moved retry slot with
    marker_now == marker_at_entry. Before the gate, the handler's recovery
    replaced the retry slot with the regular schedule slot -- losing the
    retry. The retry slot must survive."""
    from httpx import ASGITransport, AsyncClient

    from backend import main
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    slot0 = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    agent_row = await create_agent(make_agent(
        id="retry-steal-race", workspace=str(tmp_path), conversation_id=conv,
        schedule_type="daily", schedule_spec=json.dumps({"time": "09:00"}),
        next_fire_at=slot0))
    aid = agent_row["id"]

    fired = {"slot": None, "marker": None}
    real_patch = sched._patch

    async def observing_patch(agent_id, **fields):
        result = await real_patch(agent_id, **fields)
        if fields.get("next_fire_at") and fired["slot"] is None:
            fired["slot"] = fields["next_fire_at"]
            fired["marker"] = sched.run_marker(agent_id)
        return result

    async def failing_run(cid, prompt, workspace, **kw):
        loop.try_begin_run(cid)
        try:
            raise RuntimeError("provider 502")
            yield  # pragma: no cover - the generator must yield
        finally:
            loop._running_convs.discard(cid)

    monkeypatch.setattr(loop, "run_agent", failing_run)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))
    monkeypatch.setattr(sched, "_patch", observing_patch)

    # Drive the settle directly with the fire's own marker token: the
    # retry-park write commits while the marker is still up (the real
    # clear_run_marker runs only after the write returns -- that ordering
    # IS the await window under test, reproduced without racing the task
    # scheduler).
    marker_token = "retry-window-token"
    sched.set_run_marker(aid, marker_token)
    sched._retry_state[aid] = {"attempts": 0, "scheduled_next": slot0}

    await sched._run_and_settle(
        aid, conv, "summarize commits", str(tmp_path), "", "",
        one_shot=False, subagent_model="", run_token=marker_token)
    assert fired["slot"] is not None, (
        "the settle's retry-park write never landed")
    assert sched.run_marker(aid) is None, (
        "the settle cleared the marker")

    # Replay the bot's await window: the retry slot is committed and the
    # marker is STILL up. The handler enters with the entry read seeing
    # slot0 (the pre-retry slot): its own idle recompute lands the next
    # daily 09:00, and the fresh read sees the committed retry slot -- the
    # slot moved with marker_now == marker_at_entry. The pre-fix
    # fire_moved_slot fires and its recovery lands the regular slot over
    # the retry slot; the gated handler must leave the retry slot alone.
    # Replay the bot's await window: the retry slot is committed and the
    # marker is STILL up. The handler's entry read is staged to see the
    # PRE-retry slot (slot0): its own idle recompute lands the next daily
    # 09:00, and the fresh read sees the committed retry slot -- the slot
    # moved with marker_now == marker_at_entry. The pre-fix fire_moved_slot
    # fires and its recovery lands the regular slot over the retry slot;
    # the gated handler must leave the retry slot alone.
    real_get = main.db_get_agent
    reads = {"n": 0}

    async def staged_get(agent_id):
        row = await real_get(agent_id)
        reads["n"] += 1
        if reads["n"] == 1:  # the handler's entry read
            row = dict(row)
            row["next_fire_at"] = slot0  # the entry read saw the old slot
        return row

    monkeypatch.setattr(main, "db_get_agent", staged_get)
    sched.set_run_marker(aid, fired["marker"])

    body = {"workspace": str(tmp_path), "name": "renamed",
            "prompt": "summarize commits",
            "schedule_type": "daily", "schedule_spec": {"time": "09:00"},
            "model": "", "effort": "", "notify_on_success": False,
            "enabled": True}
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://t") as c:
        r = await c.patch(f"/api/agents/{aid}", json=body)
    assert r.status_code == 200

    row = await get_agent(aid)
    assert row["next_fire_at"] == fired["slot"], (
        "the settling fire's retry slot must survive a PATCH whose entry "
        "read saw it while a run marker owns the row's settlement")
    assert row["name"] == "renamed"
    sched.clear_run_marker(aid, fired["marker"])
