"""#1402: a fire refused with kind="conversation_gone" must not settle 'ok'.

#1361 added a third claim-refusal shape: the conversation row is deleted
between fire_agent's meta pre-check and the settle task's claim, and
run_agent yields kind="conversation_gone" (fatal=False) -- the run never
started. Before this fix the scheduler's observer recognized only the
busy (#1373) and claim_refused (#1376) miss branches, so the refusal fell
through to the SUCCESS settle: last_status='ok', the parked retry state
popped, and the schedule rolled forward -- a fire that never ran reported
success.

The settle now treats the refusal as a MISSED fire with its own vocabulary
('gone_missed'): no 'ok' stamp, retry bookkeeping untouched, and NO
postpone -- there is no slot worth retrying for a deleted chat; fire_agent's
next tick finds the row gone and disables the agent anyway. A mid-race
refusal is also visible to the caller: fire_agent answers "gone" (the
honest verdict the pre-check's conversation-gone path already uses, which
the run-now endpoint maps to 409).

The fakes mirror run_agent's real refusal shape: an NDJSON string,
fatal=False, kind="conversation_gone", with the #1229 claim_verdict event
set before the yield (the contract #1376 round 3 pinned).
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
)


def _fields(conv, **kw):
    f = {
        "id": kw.pop("id", "gone1402"),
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


def _install_gone_refusal(monkeypatch, conv, ran):
    """Mirror run_agent's conversation_gone refusal: the conversation was
    deleted mid-race, so run_agent yields kind=conversation_gone,
    fatal=False, and returns without running. The verdict event is set
    before the yield (#1376 round 3 contract)."""

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
        verdict = kw.get("claim_verdict")
        if verdict is not None:
            verdict.set()
        yield json.dumps({
            "type": "error",
            "message": "conversation not found",
            "fatal": False,
            "kind": "conversation_gone",
        })

    monkeypatch.setattr(loop, "run_agent", fake_run)


async def _settle_fire(agent):
    outcome = await sched.fire_agent(agent)
    for _ in range(150):
        await asyncio.sleep(0.01)
    return outcome


@pytest.mark.asyncio
async def test_conversation_gone_refusal_settles_gone_missed_not_ok(monkeypatch):
    """A fire refused by a mid-race deletion settles 'gone_missed', keeps
    its retry state, and does NOT postpone -- the slot stays exactly as the
    fire parked it (the tick's disable path owns a deleted chat's row)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(_fields(conv, id="gone1402-a"))
    ran = []
    _install_gone_refusal(monkeypatch, conv, ran)

    agent = await get_agent(row["id"])
    outcome = await _settle_fire(agent)
    # The mid-race refusal is visible to the caller: "gone", not "started".
    assert outcome == "gone", (
        f"a conversation_gone refusal answered {outcome!r}"
    )
    assert ran, "run_agent must have been invoked (and refused)"

    # The slot the fire parked at fire time (fire_agent rolls the schedule
    # forward AT FIRE TIME; a regular fire always parks a fresh slot).
    parked_slot = sched._retry_state[row["id"]]["parked_slot"]

    row2 = await get_agent(row["id"])
    # The fire never ran: it must NOT claim success.
    assert row2["last_status"] == "gone_missed", (
        f"a conversation_gone-refused fire settled {row2['last_status']!r}"
    )
    assert row2["last_finished_at"], "the miss must be timestamped"
    # Retry bookkeeping survives a missed fire: no pop, no attempts bump.
    state = sched._retry_state.get(row["id"])
    assert state is not None, "a missed fire must not pop the retry state"
    assert state["attempts"] == 0, "a missed fire must not consume a retry"
    # NO postpone for a deleted chat: the slot stays where the fire parked
    # it (the busy postpone would re-time a schedule that has no future).
    assert row2["next_fire_at"] == parked_slot, (
        f"a conversation_gone miss must not move the slot: "
        f"{row2['next_fire_at']!r} != parked {parked_slot!r}"
    )
    # The fire's run marker is dropped by identity (the miss path's #1378
    # discipline): a stale marker would freeze the PATCH handler's guards.
    assert sched.run_marker(row["id"]) is None

    sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_conversation_gone_one_shot_settles_gone_missed(monkeypatch):
    """#199 discipline on the miss path: a one-shot refused by a mid-race
    deletion settles 'gone_missed' and never touches the schedule slot."""
    conv = await create_conversation("agent chat", chat_type="agent")
    parked = (datetime.now() + timedelta(hours=2)).isoformat(timespec="seconds")
    row = await create_agent(_fields(conv, id="gone1402-os", next_fire_at=parked))
    ran = []
    _install_gone_refusal(monkeypatch, conv, ran)

    agent = await get_agent(row["id"])
    outcome = await sched.fire_agent(agent, one_shot=True)
    for _ in range(150):
        await asyncio.sleep(0.01)
    assert outcome == "gone"

    row2 = await get_agent(row["id"])
    assert row2["last_status"] == "gone_missed"
    # The one-shot's parked slot stays exactly as it was.
    assert row2["next_fire_at"] == parked, (
        "a one-shot miss must not touch the schedule (#199)"
    )


@pytest.mark.asyncio
async def test_normal_fire_still_settles_ok(monkeypatch):
    """Control: without the refusal, a fire settles 'ok' as before -- the
    new miss branch must not change the happy path."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(_fields(conv, id="gone1402-ok"))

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
async def test_busy_refusal_still_settles_busy_missed_and_postpones(monkeypatch):
    """Control for the #1373/#1376 vocabulary: a busy refusal is NOT a
    deletion -- it still settles 'busy_missed' and STILL postpones the
    slot. The gone branch must not swallow the retryable races."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(_fields(conv, id="gone1402-busy"))
    ran = []

    async def fake_run(cid, prompt, workspace, **kw):
        ran.append(cid)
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

    agent = await get_agent(row["id"])
    outcome = await _settle_fire(agent)
    assert outcome == "busy"

    row2 = await get_agent(row["id"])
    assert row2["last_status"] == "busy_missed"
    # The busy race IS retryable: the slot is postponed ~BUSY_RETRY_SECONDS.
    nxt = datetime.fromisoformat(row2["next_fire_at"])
    lower = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS - 5)
    upper = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS + 10)
    assert lower <= nxt <= upper, (
        f"next_fire_at {nxt} not postponed ~{sched.BUSY_RETRY_SECONDS}s"
    )

    sched._retry_state.pop(row["id"], None)