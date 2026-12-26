"""#1378: an agent edit/pause PATCH must not rewrite next_fire_at while the
agent's chat is mid-run.

fire_agent's busy posture parks the slot at now + BUSY_RETRY_SECONDS ("wait
out the in-flight run"); the PATCH endpoint used to recompute it from the
edit time unconditionally, erasing the postpone and handing a paused agent a
fresh future slot it never set. The fix skips the recompute while
agent_is_running(conv_id) is true; the settle path's _ensure_future_slot
owns the roll-forward.

Acceptance criteria covered:
1. busy edit/pause keeps the parked slot; idle edit still recomputes;
2. the busy postpone survives a pause (issue repro shape);
3. a stale busy-postponed slot rolls forward through _ensure_future_slot.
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
    get_agent,
    update_agent as db_update_agent,
)

from backend.tests.test_scheduler import make_agent, drain_pending

pytestmark = pytest.mark.asyncio


def _body(tmp_path, **kw):
    """The full-record replace body the Agents dialog / sidebar sends."""
    body = {
        "workspace": str(tmp_path), "name": "nightly",
        "prompt": "summarize commits", "schedule_type": "interval",
        "schedule_spec": {"minutes": 30}, "model": "", "effort": "",
        "notify_on_success": False, "enabled": True,
    }
    body.update(kw)
    return body


async def _busy_agent(tmp_path, *, id="clobbusy"):
    """An agent whose chat is claimed busy; the busy tick parks the slot."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id=id,
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))
    gate = asyncio.Event()

    async def slow_run(cid, prompt, workspace, **kw):
        await gate.wait()
        return
        yield  # pragma: no cover

    # The stub never claims the conversation, so mirror the real claim:
    # agent_is_running reads exactly loop._running_convs.
    loop._running_convs.add(conv)
    return conv, agent_row, gate


async def _patch(app, agent_id, body):
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.patch(f"/api/agents/{agent_id}", json=body)
    assert r.status_code == 200
    return r


async def test_edit_while_busy_keeps_the_postponed_slot(tmp_path):
    """A rename/edit while the run is in flight must not re-time the
    schedule: the row keeps fire_agent's busy-postponed slot."""
    from backend.main import app

    conv, agent_row, gate = await _busy_agent(tmp_path, id="clobedit")
    assert await sched.fire_agent(await get_agent(agent_row["id"])) == "busy"
    postponed = datetime.fromisoformat(
        (await get_agent(agent_row["id"]))["next_fire_at"])

    await _patch(app, agent_row["id"], _body(tmp_path, name="renamed"))
    row = await get_agent(agent_row["id"])
    edited_slot = datetime.fromisoformat(row["next_fire_at"])
    assert row["name"] == "renamed", "the edit itself must still land"
    assert edited_slot <= postponed + timedelta(seconds=1), (
        f"the busy edit rewrote the slot from the busy postpone "
        f"({postponed}) to edit-time+interval ({edited_slot})")

    gate.set()
    loop._running_convs.discard(conv)


async def test_pause_while_busy_keeps_the_postponed_slot(tmp_path):
    """The issue's repro: pausing a mid-run agent (the sidebar's pause/stop
    sends exactly this body) must leave the busy-postponed slot alone --
    no fresh 30-minute schedule for a paused agent."""
    from backend.main import app

    conv, agent_row, gate = await _busy_agent(tmp_path, id="clobpause")
    assert await sched.fire_agent(await get_agent(agent_row["id"])) == "busy"
    postponed = datetime.fromisoformat(
        (await get_agent(agent_row["id"]))["next_fire_at"])

    await _patch(app, agent_row["id"], _body(tmp_path, enabled=False))
    row = await get_agent(agent_row["id"])
    paused_slot = datetime.fromisoformat(row["next_fire_at"])
    assert row["enabled"] == 0, "the pause itself must still land"
    assert paused_slot <= postponed + timedelta(seconds=1), (
        f"the pause PATCH rewrote the paused agent's slot from the busy "
        f"postpone ({postponed}) to edit-time+interval ({paused_slot})")

    gate.set()
    loop._running_convs.discard(conv)


async def test_idle_edit_still_recomputes_the_slot(tmp_path):
    """The unchanged contract: an idle agent's edit restarts the clock from
    now (never immediate) -- the recompute only steps aside while busy."""
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobidle",
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=(datetime.now() - timedelta(minutes=5)
                      ).isoformat(timespec="seconds"),
    ))

    before = datetime.now()
    await _patch(app, agent_row["id"], _body(tmp_path, name="idle-edit"))
    row = await get_agent(agent_row["id"])
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert row["name"] == "idle-edit"
    assert slot > before + timedelta(minutes=29), (
        f"idle edit must recompute a fresh future slot, got {slot}")

    loop._running_convs.discard(conv)


async def test_stale_postponed_slot_rolls_forward_at_settle(tmp_path):
    """Acceptance 3: a busy-postponed slot left in the past does not cause
    an immediate fire -- the settle path's _ensure_future_slot rolls it to
    the schedule's next slot (the resume path rides the same roll)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobroll",
        workspace=str(tmp_path),
        conversation_id=conv,
        # The busy postpone, long since past (run outlived the slot).
        next_fire_at=(datetime.now() - timedelta(minutes=10)
                      ).isoformat(timespec="seconds"),
    ))

    await sched._ensure_future_slot(agent_row["id"])
    row = await get_agent(agent_row["id"])
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot > datetime.now(), (
        f"settle must roll the stale slot forward, got {slot}")

    loop._running_convs.discard(conv)
    await drain_pending(0.0)


async def test_busy_schedule_edit_applies_at_settle(tmp_path):
    """#1378 review (inline 64b6d3ed): a schedule edit while the chat is
    mid-run keeps the busy postpone's slot during the run, but settlement
    must apply the EDITED schedule even when the retained slot is still
    future -- otherwise the old cadence's slot fires one more run."""
    from backend.main import app

    conv, agent_row, gate = await _busy_agent(tmp_path, id="clobsettle")
    assert await sched.fire_agent(await get_agent(agent_row["id"])) == "busy"
    postponed = datetime.fromisoformat(
        (await get_agent(agent_row["id"]))["next_fire_at"])
    assert postponed > datetime.now(), "test premise: the busy slot is future"

    # Edit the schedule mid-run: interval/30 -> daily at 09:00.
    await _patch(app, agent_row["id"], _body(
        tmp_path, schedule_type="daily", schedule_spec={"time": "09:00"}))
    row = await get_agent(agent_row["id"])
    assert datetime.fromisoformat(row["next_fire_at"]) <= (
        postponed + timedelta(seconds=1)), (
        "the busy edit must not rewrite next_fire_at during the run")

    # Settlement: the retained (future, old-cadence) slot is replaced by
    # the edited schedule's next slot -- never the old 12:30-style slot.
    await sched._ensure_future_slot(agent_row["id"])
    row = await get_agent(agent_row["id"])
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot.hour == 9 and slot.minute == 0, (
        f"settlement must apply the edited daily-09:00 schedule, got {slot}")

    gate.set()
    loop._running_convs.discard(conv)


async def test_busy_rename_keeps_the_postponed_slot_at_settle(tmp_path):
    """The rename-only counterpart: no schedule change is recorded, so
    settlement's roll keeps the busy postpone (it is future, not overdue).
    """
    from backend.main import app

    conv, agent_row, gate = await _busy_agent(tmp_path, id="clobrename")
    assert await sched.fire_agent(await get_agent(agent_row["id"])) == "busy"
    postponed = datetime.fromisoformat(
        (await get_agent(agent_row["id"]))["next_fire_at"])

    await _patch(app, agent_row["id"], _body(tmp_path, name="renamed"))
    await sched._ensure_future_slot(agent_row["id"])
    row = await get_agent(agent_row["id"])
    assert datetime.fromisoformat(row["next_fire_at"]) <= (
        postponed + timedelta(seconds=1)), (
        "a rename-only busy edit must keep the postpone at settlement")

    gate.set()
    loop._running_convs.discard(conv)


async def test_patch_on_overdue_busy_row_leaves_slot_and_status(tmp_path):
    """#1378 review (inline e8ab534b): the ACTUAL PATCH path with an
    overdue busy row -- ensure_scheduled() -> startup_roll_forward() must
    not recompute the overdue slot, and must not stamp the live run
    'error' (the UI would show a failed run that is still running)."""
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobpath",
        workspace=str(tmp_path),
        conversation_id=conv,
        # The run outlived its slot: the busy-postponed row is overdue.
        next_fire_at=(datetime.now() - timedelta(minutes=10)
                      ).isoformat(timespec="seconds"),
        last_status="running",
    ))
    loop._running_convs.add(conv)

    await _patch(app, agent_row["id"], _body(tmp_path, name="edited"))
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "running", (
        "a live run must not be stamped 'error' by the PATCH's roll-forward")
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot < datetime.now(), (
        f"the overdue busy slot must stay parked until settlement, got {slot}")

    loop._running_convs.discard(conv)


async def test_startup_roll_forward_skips_live_conversation():
    """#1378 review (inline c879c95c): startup_roll_forward skips a row
    whose conversation has a live run -- no 'error' stamp, no slot
    recompute. At boot the live-claim set is empty, so crash-leftover
    recovery still runs (covered by test_scheduler)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobboot",
        conversation_id=conv,
        next_fire_at=(datetime.now() - timedelta(minutes=10)
                      ).isoformat(timespec="seconds"),
        last_status="running",
    ))
    loop._running_convs.add(conv)

    await sched.startup_roll_forward()
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "running"
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot < datetime.now(), "the live row's slot must stay untouched"

    loop._running_convs.discard(conv)


async def test_settle_roll_aborts_when_slot_moved_mid_roll(tmp_path, monkeypatch):
    """#1378 review (race round): settlement's roll is a compare-and-set on
    the slot the settle read saw. A schedule edit committing between that
    read and the write owns a fresh slot; the stale roll write must be a
    no-op, not a re-time from the OLD schedule."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobrace",
        workspace=str(tmp_path),
        conversation_id=conv,
        # Overdue so the roll fires at all.
        next_fire_at=(datetime.now() - timedelta(minutes=10)
                      ).isoformat(timespec="seconds"),
    ))

    real_cas = sched._db_cas_next_fire

    async def cas_after_edit(aid, expected, value):
        # The concurrent edit lands between the settle read and the CAS:
        # it writes its own fresh slot, so `expected` no longer matches.
        await real_cas(
            aid, expected,
            (datetime.now() + timedelta(hours=9)).isoformat(timespec="seconds"),
        )
        return await real_cas(aid, expected, value)  # now a no-op

    monkeypatch.setattr(sched, "_db_cas_next_fire", cas_after_edit)
    await sched._ensure_future_slot(agent_row["id"])
    row = await get_agent(agent_row["id"])
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot.hour != datetime.fromisoformat(
        sched.compute_next_fire(
            row["schedule_type"], row["schedule_spec"], datetime.now()
        ).isoformat(timespec="seconds")
    ).hour or slot > datetime.now() + timedelta(hours=8), (
        f"the settle roll must not overwrite the concurrent edit's slot, "
        f"got {slot}")
    assert slot > datetime.now() + timedelta(hours=8), (
        f"the mover's fresh slot must survive the aborted roll, got {slot}")

    loop._running_convs.discard(conv)


async def test_stale_patch_write_cannot_lose_a_mid_handler_edit(tmp_path, monkeypatch):
    """#1378 review (race round): settlement races the PATCH handler -- the
    settle roll (applying the edited schedule) lands between the handler's
    entry read and its write. The handler's post-write check re-times from
    the FRESH stored schedule when the row moved, so an edit that landed
    mid-handler is never overwritten by the old cadence's slot."""
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobmid",
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=(datetime.now() - timedelta(minutes=10)
                      ).isoformat(timespec="seconds"),
    ))

    real_update = db_update_agent

    async def update_with_interleaved_settle(agent_id, fields):
        # Race A shape: a second edit lands mid-handler -- the settle roll
        # applies it (the busy stash is consumed), and THEN this handler's
        # write lands with the OLD schedule's slot, overwriting the edit.
        # The handler's post-write epoch check must catch the moved row and
        # re-time from the FRESH stored schedule.
        await real_update(agent_id, {
            "schedule_type": "daily",
            "schedule_spec": json.dumps({"time": "09:00"}),
            # updated_at is not a writable column, so the aliasing window
            # (two writes inside the same second) cannot be forced here;
            # the settle roll's own CAS guard is the backstop for that
            # window (test_settle_roll_aborts_when_slot_moved_mid_roll).
        })
        await sched._ensure_future_slot(agent_id)
        return await real_update(agent_id, fields)

    from backend import main

    monkeypatch.setattr(main, "db_update_agent", update_with_interleaved_settle)
    await _patch(app, agent_row["id"], _body(
        tmp_path, schedule_type="daily", schedule_spec={"time": "09:00"}))
    row = await get_agent(agent_row["id"])
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot.hour == 9 and slot.minute == 0, (
        f"the edited daily-09:00 schedule must win over the interleaved "
        f"settle roll's old-cadence slot, got {slot}")

    loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_clear_run_marker_identity_guarded():
    """#1378 review (race round 2): the settle clear drops ONLY the fire's
    own marker -- a late settle can never clear a newer fire's marker."""
    sched.set_run_marker("a-marker-1", "tok1")
    assert sched.clear_run_marker("a-marker-1", "tok2") is False
    assert sched.run_marker("a-marker-1") == "tok1"
    assert sched.clear_run_marker("a-marker-1", "tok1") is True
    assert sched.run_marker("a-marker-1") is None


async def test_settle_owns_the_edit_when_claim_releases_before_settle(
        tmp_path, monkeypatch):
    """#1378 review (race round 2, the bot's sequence): a busy PATCH records
    the edit and saves the new schedule without touching next_fire_at; the
    run releases its claim BEFORE settlement; the handler resumes within the
    same second (updated_at constant -- the old epoch check could not see
    it). The handler's idle clear must NOT drop the edit: settlement applies
    the edited schedule and the old cadence's slot never fires again."""
    from backend.main import app

    conv, agent_row, gate = await _busy_agent(tmp_path, id="clobrel")
    aid = agent_row["id"]
    # Mirror a fire in flight: fire_agent stamped the run marker; the busy
    # tick parked the slot ~60s out (future).
    token = "firetoken-rel"
    sched.set_run_marker(aid, token)
    postponed = (datetime.now() + timedelta(seconds=55)).isoformat(
        timespec="seconds")
    await db_update_agent(aid, {"next_fire_at": postponed})

    real_update = db_update_agent

    async def update_releasing_claim(agent_id, fields):
        # The run releases its claim mid-handler -- the handler's write is
        # already committed; what follows (the post-write check, the idle
        # clear, ensure_scheduled) now sees an idle row while the fire's
        # marker is still up. The handler resumes within the same second.
        rec = await real_update(agent_id, fields)
        loop._running_convs.discard(conv)
        return rec

    from backend import main

    monkeypatch.setattr(main, "db_update_agent", update_releasing_claim)

    # The busy PATCH: interval/30 -> daily 09:00. The branch saw busy (the
    # claim was still held): the edit is stashed, the slot untouched.
    await _patch(app, aid, _body(
        tmp_path, schedule_type="daily", schedule_spec={"time": "09:00"}))
    row = await get_agent(aid)
    assert datetime.fromisoformat(row["next_fire_at"]) <= (
        datetime.fromisoformat(postponed) + timedelta(seconds=1)), (
        "the busy edit must not rewrite next_fire_at")
    # The claim is gone but the fire's marker is still here: the handler's
    # idle cleanup must not have consumed the stash.
    assert sched._busy_schedule_edits.get(aid) is not None, (
        "the handler's idle clear dropped the edit before settlement")

    # Settlement: the settle path that owns the marker applies the stashed
    # edit through the CAS roll -- daily 09:00 wins.
    await sched._ensure_future_slot(aid, token)
    row = await get_agent(aid)
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot.hour == 9 and slot.minute == 0, (
        f"the edited daily-09:00 schedule must win at settlement, got {slot}")

    gate.set()
    loop._running_convs.discard(conv)


async def test_fire_during_handler_leaves_the_slot_to_settlement(
        tmp_path, monkeypatch):
    """#1378 review (race round 2): a fire starts DURING the PATCH handler's
    life (it stamps its marker and parks the OLD schedule's slot after the
    handler's write). The handler detects the marker, re-records its edit so
    the fire's settlement applies it, and skips its own retry-state clear."""
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobmidfire",
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=(datetime.now() - timedelta(minutes=10)
                      ).isoformat(timespec="seconds"),
    ))
    aid = agent_row["id"]

    real_update = db_update_agent

    async def update_with_fire(agent_id, fields):
        rec = await real_update(agent_id, fields)
        # The fire (which read the OLD schedule before the write) parks its
        # slot AFTER the handler's write landed, then stamps its marker.
        await real_update(agent_id, {
            "next_fire_at": (datetime.now() + timedelta(minutes=30)
                             ).isoformat(timespec="seconds"),
        })
        sched.set_run_marker(agent_id, "firetok-mid")
        return rec

    from backend import main

    monkeypatch.setattr(main, "db_update_agent", update_with_fire)
    await _patch(app, aid, _body(
        tmp_path, schedule_type="daily", schedule_spec={"time": "09:00"}))
    # The handler saw the marker appear mid-handler: the edit is re-recorded
    # for the fire's settlement.
    assert sched._busy_schedule_edits.get(aid) is not None, (
        "the handler must re-record the edit for the fire's settlement")

    # The fire's settlement applies the edited schedule.
    await sched._ensure_future_slot(aid, "firetok-mid")
    row = await get_agent(aid)
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot.hour == 9 and slot.minute == 0, (
        f"the edited daily-09:00 schedule must win over the fire's old-cadence "
        f"park, got {slot}")

    loop._running_convs.discard(conv)

async def test_gated_fire_settles_the_busy_edit_end_to_end(
        tmp_path, monkeypatch):
    """#1378 review (bot round 3, reworked on the bot's own recipe):
    a REAL fire through fire_agent + _run_and_settle -- no direct
    _ensure_future_slot call anywhere. The claim is ESTABLISHED through
    the real claim primitive (try_begin_run, the same function the
    production run uses) before the run body starts; the claim is
    released WHILE the busy PATCH is in progress (gated inside the
    handler's write); updated_at is HELD CONSTANT across the whole race
    (the second-resolution epoch cannot see the claim release); and the
    future-slot assertions read the STORED slot from the database, not
    the pre-fire in-memory dict."""
    from backend.agent import loop as loop_mod
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        id="clobgated",
        workspace=str(tmp_path),
        conversation_id=conv,
        # A due row: the regular fire parks the old schedule's slot
        # (~30 min out, FUTURE) -- so at settlement the retained-slot
        # roll fires ONLY on the stale-edit branch, the shape a direct
        # _ensure_future_slot call (overdue-slot premise) never
        # exercised.
        next_fire_at=(datetime.now() + timedelta(hours=999)
                      ).isoformat(timespec="seconds"),
    ))
    aid = agent_row["id"]

    started = asyncio.Event()
    release = asyncio.Event()
    claimed = []

    async def gated_run(cid, prompt, workspace, **kw):
        # Establish the claim through the REAL claim primitive -- the
        # production run's own entry point, not a manual set mutation.
        # The fire's busy pre-check ran BEFORE this (idle: the row is
        # due, no claim), so the fire proceeds; the run body then holds
        # the claim for its whole life.
        assert loop_mod.try_begin_run(cid) is True, (
            "the run must claim the conversation through try_begin_run")
        claimed.append(cid)
        started.set()
        await release.wait()
        yield json.dumps({"type": "text", "text": "done"})

    monkeypatch.setattr(loop_mod, "run_agent", gated_run)

    # 1. The regular fire starts for real and settles through
    #    _run_and_settle -- but the run blocks on the gate event, so the
    #    settlement has NOT happened yet.
    agent = await get_agent(aid)
    outcome = await sched.fire_agent(agent)
    assert outcome == "started"
    await asyncio.wait_for(started.wait(), timeout=5)
    assert claimed == [conv], "the run must have claimed the conversation"
    # The parked slot is read from the DATABASE (the bot's demand):
    # fire_agent's write landed the old cadence's next slot, in the
    # future -- the premise for the stale-edit roll.
    row = await get_agent(aid)
    parked_slot = row["next_fire_at"]
    assert datetime.fromisoformat(parked_slot) > datetime.now(), (
        "test premise: the stored parked slot is future (old cadence)")
    assert datetime.fromisoformat(parked_slot) < (
        datetime.now() + timedelta(hours=1)), (
        "test premise: the parked slot is interval/30-ish, not the "
        "999-hours row value")
    # The claim is held (the real primitive, inside the run); the
    # marker is up.
    assert loop_mod.agent_is_running(conv), (
        "the claim must still be held while the run is in flight")
    assert sched.run_marker(aid) is not None, (
        "the fire's marker must be up while the run is in flight")

    # Hold the epoch constant: updated_at is pinned to the value the
    # fire's park write stamped. From here on the handler's writes
    # re-pin it, so the epoch stays constant across the whole race --
    # the claim release cannot be detected by the row's epoch.
    from backend.db.database import get_db

    pinned_epoch = row["updated_at"]

    async def pin_epoch():
        db = await get_db()
        try:
            await db.execute(
                "UPDATE agents SET updated_at = ? WHERE id = ?",
                (pinned_epoch, aid))
            await db.commit()
        finally:
            await db.close()

    # #1378 review (bot round 4): a single post-write re-pin is not enough
    # -- the settlement's status write (update_agent) stamps updated_at
    # through SQLite's own clock, so a settle that crosses a wall-clock
    # second boundary moves the epoch to a value the assertions cannot
    # predict. Pin from every writer of the row instead: update_agent and
    # compare_and_set_next_fire re-pin the instant their write lands, so
    # the epoch premise holds at every read no matter WHEN the fire
    # settles (a slow settle crossing the second boundary lands on the
    # pinned value, never on a fresh datetime('now') stamp).
    from backend.db import database as db_mod
    from backend import main as main_mod

    real_update_agent = db_mod.update_agent
    real_cas_db = db_mod.compare_and_set_next_fire
    pinned = [False]  # guard: pin only while this test owns the row

    async def update_repinning(agent_id, fields):
        rec = await real_update_agent(agent_id, fields)
        if pinned[0] and agent_id == aid:
            await pin_epoch()
        return rec

    async def cas_repinning_db(agent_id, expected, value):
        landed = await real_cas_db(agent_id, expected, value)
        if pinned[0] and landed and agent_id == aid:
            await pin_epoch()
        return landed

    monkeypatch.setattr(db_mod, "update_agent", update_repinning)
    monkeypatch.setattr(
        db_mod, "compare_and_set_next_fire", cas_repinning_db)
    # The scheduler imported both names directly at module load: patch its
    # references too, so every settle write re-pins.
    monkeypatch.setattr(sched, "_db_update_agent", update_repinning)
    monkeypatch.setattr(sched, "_db_cas_next_fire", cas_repinning_db)
    # main.py's PATCH handler imported db_update_agent by name as well.
    monkeypatch.setattr(main_mod, "db_update_agent", update_repinning)

    pinned[0] = True
    await pin_epoch()

    # 2. Gate the PATCH write and release the claim WHILE the handler is
    #    in progress: the wrapper runs inside the handler's coroutine,
    #    at its main row write (the fields carry the edited schedule).
    #    The release lands mid-handler -- the handler's post-write idle
    #    checks (fresh read, marker re-read, idle clear) all now see an
    #    idle row while the fire's marker is still up.
    # The re-pinning wrappers are installed above; the handler's own write
    # is re-pinned by update_repinning the moment it lands. This wrapper
    # only adds the claim release, layered on the pinning wrapper.
    real_update = main_mod.db_update_agent
    released_mid_patch = []

    async def update_releasing_claim(agent_id, fields):
        rec = await real_update(agent_id, fields)
        if "name" in fields and not released_mid_patch:
            # The claim releases while the PATCH is in progress -- the
            # handler resumes into its post-write checks with the claim
            # gone and the marker up.
            loop_mod._running_convs.discard(conv)
            released_mid_patch.append(agent_id)
        return rec

    monkeypatch.setattr(main_mod, "db_update_agent",
                        update_releasing_claim)


    # The busy PATCH lands mid-run: interval/30 -> daily 09:00. The
    # handler entered while the claim was held (busy) and the fire's
    # marker is up: it records the edit and keeps the stored slot the
    # fire parked.
    await _patch(app, aid, _body(
        tmp_path, schedule_type="daily", schedule_spec={"time": "09:00"}))
    assert released_mid_patch == [aid], (
        "the claim must have been released inside the PATCH handler")
    row = await get_agent(aid)
    assert row["next_fire_at"] == parked_slot, (
        "the busy edit must not rewrite the stored slot (read from the "
        "database, not the pre-fire dict)")
    assert sched._busy_schedule_edits.get(aid) is not None, (
        "the handler must record the edit while the marker is up")
    # The epoch held: the claim release is invisible to the row.
    assert row["updated_at"] == pinned_epoch, (
        f"updated_at must stay constant across the race "
        f"({pinned_epoch} -> {row['updated_at']})")

    # 3. Let the gated run finish: _run_and_settle's success settlement
    #    applies the stashed edit through the marker-guarded roll -- the
    #    daily-09:00 slot replaces the old cadence's parked slot, the
    #    stash is consumed, and the fire's marker is dropped.
    release.set()
    # #1378 review (bot round 5): drain_pending only sleeps, and
    # _run_and_settle clears the run marker BEFORE its final status
    # write -- so a marker-wait (or a fixed sleep) can read the row
    # after the write committed but before its re-pin wrapper ran,
    # failing the constant-epoch assertion nondeterministically.
    # Wait for the fire TASK itself: the scheduler keeps a strong ref
    # in _fire_tasks and drops it in the done callback, so an empty
    # set means _run_and_settle -- marker clear, stash consume, and
    # the final status write included -- has fully returned.
    await drain_pending(2.0)
    for _ in range(1500):
        if not sched._fire_tasks:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("the gated fire task never finished (15s)")
    # The settled slot is read from the database.
    row = await get_agent(aid)
    slot = datetime.fromisoformat(row["next_fire_at"])
    assert slot.hour == 9 and slot.minute == 0, (
        f"the gated fire's settlement must apply the edited daily-09:00 "
        f"schedule, got {slot}")
    assert sched.run_marker(aid) is None, (
        "the fire's settlement must clear its own run marker")
    assert aid not in sched._busy_schedule_edits, (
        "the settlement must consume the busy-edit stash")
    # The epoch held through settlement too: the CAS wrapper above re-pins
    # right after the roll writes (SQLite's clock would otherwise stamp it),
    # so this asserts the test's own invariant -- the epoch never moves on
    # its own, which is the premise of the reported race. The bot's
    # second-boundary concern: the pre-settlement assertion (above) is
    # already re-pinned, so no assertion here races the clock.
    assert row["updated_at"] == pinned_epoch, (
        "updated_at must remain constant through settlement once the "
        "CAS stamp is re-pinned (the epoch premise of the reported race)")

    loop_mod._running_convs.discard(conv)