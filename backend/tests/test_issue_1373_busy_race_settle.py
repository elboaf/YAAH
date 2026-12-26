"""#1373: a scheduled fire that loses the claim race must not settle 'ok'.

An interactive turn claims the conversation during fire_agent's awaits
(between the agent_is_running pre-check and run_agent's claim); the real
run_agent refuses with kind="busy", fatal=False. Before this fix the
scheduler counted that refusal as a clean end and settled the fire as a
SUCCESS: last_status='ok', the parked retry state popped, and the schedule
rolled forward - the cycle silently lost while the UI reported it done.

The settle must now treat the refusal as a MISSED fire: no 'ok' stamp,
retry bookkeeping untouched, and the slot postponed (the BUSY_RETRY_SECONDS
shape fire_agent's pre-check busy already uses).
"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import create_agent, create_conversation, get_agent


def _fields(conv, **kw):
    f = {
        "id": kw.pop("id", "busrace1"),
        "workspace": "C:/ws",
        "name": "n",
        "prompt": "p",
        "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 30}),
        "approval_policy": "sandbox-only",
        "enabled": 1,
        "memory_enabled": 1,
        "conversation_id": conv,
        "next_fire_at": datetime.now().isoformat(timespec="seconds"),
    }
    f.update(kw)
    return f


def _install_busy_refusal(monkeypatch, conv, ran):
    """Mirror run_agent's claim refusal: the conversation is claimed (the
    interactive turn that won the race), so run_agent yields kind=busy,
    fatal=False, and returns without running."""

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        # #1376 round 3: mirror run_agent's real verdict contract -- the
        # claim_verdict event is set before the (possible) refusal yield.
        verdict = kw.get("claim_verdict")
        if verdict is not None:
            verdict.set()
        if loop.agent_is_running(cid):
            yield json.dumps({
                "type": "error",
                "message": "a turn is already running in this conversation",
                "fatal": False,
                "kind": "busy",
            })
            return
        yield json.dumps({"type": "text", "text": "hi"})

    # The interactive turn claims the conversation DURING fire_agent's
    # awaits (list_instructions runs after the agent_is_running check).
    orig_li = sched.list_instructions

    async def claim_mid_fire(aid):
        loop._running_convs.add(conv)  # simulate the interactive claim
        return await orig_li(aid)

    monkeypatch.setattr(sched, "list_instructions", claim_mid_fire)
    monkeypatch.setattr(loop, "run_agent", fake_run)


async def _settle_fire(agent):
    outcome = await sched.fire_agent(agent)
    for _ in range(150):
        await asyncio.sleep(0.01)
    return outcome


@pytest.mark.asyncio
async def test_busy_race_settles_busy_missed_not_ok(monkeypatch):
    """A fire refused by the claim race settles 'busy_missed', keeps its
    retry state, and postpones the slot - it never reads as success."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(_fields(conv, id="busrace-a"))
    ran = []
    _install_busy_refusal(monkeypatch, conv, ran)

    agent = await get_agent(row["id"])
    outcome = await _settle_fire(agent)
    # #1376 review round: the late busy refusal is now visible to the
    # caller -- fire_agent answers "busy" (the endpoint's 409 shape).
    assert outcome == "busy"
    assert ran, "run_agent must have been invoked (and refused)"

    row2 = await get_agent(row["id"])
    # The fire never ran: it must NOT claim success.
    assert row2["last_status"] == "busy_missed", (
        f"a fire that never ran settled {row2['last_status']!r}"
    )
    assert row2["last_finished_at"], "the miss must be timestamped"
    # Retry bookkeeping survives a missed fire: fire_agent parked a fresh
    # state at fire time (a regular fire always does), and the missed
    # settle must leave it in place - no pop, no attempts bump. The old
    # code popped it here, wiping a mid-retry fire's remaining budget.
    state = sched._retry_state.get(row["id"])
    assert state is not None, "a missed fire must not pop the retry state"
    assert state["attempts"] == 0, "a missed fire must not consume a retry"
    # The slot is postponed ~BUSY_RETRY_SECONDS ahead, not rolled forward
    # as if the fire completed.
    nxt = datetime.fromisoformat(row2["next_fire_at"])
    lower = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS - 5)
    upper = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS + 10)
    assert lower <= nxt <= upper, (
        f"next_fire_at {nxt} not postponed ~{sched.BUSY_RETRY_SECONDS}s"
    )
    # Cleanup: the simulated interactive claim must not leak into other tests.
    loop._running_convs.discard(conv)
    sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_busy_race_one_shot_settles_busy_missed_and_keeps_slot(
    monkeypatch
):
    """#199 discipline on the miss path: a one-shot refused by the claim
    race settles 'busy_missed' and never touches the schedule slot."""
    conv = await create_conversation("agent chat", chat_type="agent")
    parked = (datetime.now() + timedelta(hours=2)).isoformat(timespec="seconds")
    row = await create_agent(_fields(conv, id="busrace-os", next_fire_at=parked))
    ran = []
    _install_busy_refusal(monkeypatch, conv, ran)

    agent = await get_agent(row["id"])
    outcome = await sched.fire_agent(agent, one_shot=True)
    for _ in range(150):
        await asyncio.sleep(0.01)
    # #1376 review round: the late refusal answers "busy" (202 shape).
    assert outcome == "busy"

    row2 = await get_agent(row["id"])
    assert row2["last_status"] == "busy_missed"
    # The one-shot's parked slot stays exactly as it was.
    assert row2["next_fire_at"] == parked, (
        "a one-shot miss must not touch the schedule (#199)"
    )
    loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_normal_fire_still_settles_ok(monkeypatch):
    """Control: without the race, a fire settles 'ok' and pops the retry
    state as before - the miss path must not change the happy path."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(_fields(conv, id="busrace-ok"))

    async def fake_run(cid, prompt, workspace, **kw):
        yield json.dumps({"type": "text", "text": "hi"})

    monkeypatch.setattr(loop, "run_agent", fake_run)

    agent = await get_agent(row["id"])
    outcome = await _settle_fire(agent)
    assert outcome == "started"

    row2 = await get_agent(row["id"])
    assert row2["last_status"] == "ok"
    assert sched._retry_state.get(row["id"]) is None, (
        "a completed fire pops the retry state as before"
    )

@pytest.mark.asyncio
async def test_busy_race_postpone_skipped_when_slot_was_edited_mid_race(
    monkeypatch
):
    """#1373 review round: the miss settle's postpone is conditional -- it
    lands only while the stored next_fire_at is still the slot this fire
    parked. A schedule edit (PUT recomputes next_fire_at from now, and an
    active run keeps its retry state) that commits during the claim race
    owns a fresh slot; the settle must not overwrite it with now +
    BUSY_RETRY_SECONDS. last_status/last_finished_at still settle
    unconditionally."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(_fields(conv, id="busrace-edit"))
    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        # #1376 round 3: the claim verdict is final before the refusal.
        verdict = kw.get("claim_verdict")
        if verdict is not None:
            verdict.set()
        yield json.dumps({
            "type": "error",
            "message": "a turn is already running in this conversation",
            "fatal": False,
            "kind": "busy",
        })

    # The schedule edit lands DURING fire_agent's awaits (list_instructions
    # runs after the fire wrote the slot): a fresh slot for the edited
    # schedule. The retry state survives an edit while a run is active, so
    # the fire's parked bookkeeping is still in place at settle time.
    orig_li = sched.list_instructions
    edited_slot = {}

    async def claim_and_edit(aid):
        loop._running_convs.add(conv)  # simulate the interactive claim
        from backend.db.database import update_agent as db_update
        edited_slot["value"] = (datetime.now() + timedelta(hours=5)
                                ).isoformat(timespec="seconds")
        await db_update(aid, {"next_fire_at": edited_slot["value"]})
        return await orig_li(aid)

    monkeypatch.setattr(sched, "list_instructions", claim_and_edit)
    monkeypatch.setattr(loop, "run_agent", fake_run)

    agent = await get_agent(row["id"])
    outcome = await sched.fire_agent(agent)
    for _ in range(150):
        await asyncio.sleep(0.01)
    # #1376 review round: the late refusal answers "busy".
    assert outcome == "busy"
    assert ran, "run_agent must have been invoked (and refused)"

    row2 = await get_agent(row["id"])
    # The miss still settles: status + timestamp are unconditional.
    assert row2["last_status"] == "busy_missed"
    assert row2["last_finished_at"]
    # The edited slot survives untouched: the miss did not postpone over it.
    assert row2["next_fire_at"] == edited_slot["value"], (
        f"edited slot clobbered: {row2['next_fire_at']!r} "
        f"(edit wrote {edited_slot['value']!r})")
    # Retry bookkeeping untouched: no pop, no budget consumed.
    state = sched._retry_state.get(row["id"])
    assert state is not None and state["attempts"] == 0
    loop._running_convs.discard(conv)
    sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_busy_race_postpone_is_atomic_against_edit_between_read_and_write(
    monkeypatch,
):
    """#1373 review round 2: the settle's read-decide/write sequence must
    not be a stale-write window. The schedule edit commits AFTER the miss
    branch's get_agent read (which still sees the parked slot) but BEFORE
    the postpone write -- injected by wrapping the CAS the settle calls,
    so the real code path runs end to end. The atomic compare-and-set
    (WHERE next_fire_at IS the parked slot) the edit's commit defeats:
    the edited slot survives; status/finish-time still settle
    unconditionally."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(_fields(conv, id="busrace-cas"))
    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        # #1376 round 3: the claim verdict is final before the refusal.
        verdict = kw.get("claim_verdict")
        if verdict is not None:
            verdict.set()
        yield json.dumps({
            "type": "error",
            "message": "a turn is already running in this conversation",
            "fatal": False,
            "kind": "busy",
        })

    monkeypatch.setattr(loop, "run_agent", fake_run)

    # The interactive claim lands during fire_agent's awaits (after the
    # fire parked its slot), so the run is refused and the miss branch runs.
    orig_li = sched.list_instructions

    async def claim_mid_fire(aid):
        loop._running_convs.add(conv)
        return await orig_li(aid)

    monkeypatch.setattr(sched, "list_instructions", claim_mid_fire)

    # Inject the schedule edit BETWEEN the settle's read and its write:
    # wrap the CAS the miss branch calls -- on first invocation, commit a
    # schedule edit, then run the real CAS. The read has already seen the
    # parked slot, so the settle decides "postpone"; the edit's commit
    # changes the stored slot, and the CAS must decline.
    from backend.db.database import (
        compare_and_set_next_fire as real_cas,
        update_agent as db_update,
    )

    edited = (datetime.now() + timedelta(hours=5)).isoformat(timespec="seconds")
    fired = {"edit": False, "cas_calls": 0}

    async def cas_with_edit_between(aid, expected, value):
        fired["cas_calls"] += 1
        if not fired["edit"]:
            fired["edit"] = True
            await db_update(aid, {"next_fire_at": edited})
        return await real_cas(aid, expected, value)

    monkeypatch.setattr(sched, "_db_cas_next_fire", cas_with_edit_between)

    agent = await get_agent(row["id"])
    outcome = await sched.fire_agent(agent)
    for _ in range(150):
        await asyncio.sleep(0.01)
    # #1376 review round: the late refusal answers "busy".
    assert outcome == "busy"
    assert ran, "run_agent must have been invoked (and refused)"
    assert fired["cas_calls"] >= 1, "the miss branch must use the CAS"
    assert fired["edit"], "the injected edit must have run"

    row2 = await get_agent(row["id"])
    # Status + finish-time settle unconditionally, even though the
    # postpone was declined.
    assert row2["last_status"] == "busy_missed"
    assert row2["last_finished_at"]
    # The edited slot survives: the stale postpone was declined by the CAS.
    assert row2["next_fire_at"] == edited, (
        f"stale postpone overwrote the edit: {row2['next_fire_at']!r} "
        f"(edit wrote {edited!r})")

    # The CAS is not a blanket block: with no competing commit it lands.
    landed = await real_cas(row["id"], edited, "postpone-value")
    assert landed
    row3 = await get_agent(row["id"])
    assert row3["next_fire_at"] == "postpone-value"

    loop._running_convs.discard(conv)
    sched._retry_state.pop(row["id"], None)
