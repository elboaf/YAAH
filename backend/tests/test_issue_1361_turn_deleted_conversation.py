"""#1361 - the turn endpoint must refuse a send to a DELETED conversation.

Pinned behaviors:

  1. POST /api/agent/{id} on a deleted conversation answers 404
     "conversation not found" BEFORE any admission: no cancel-event
     reservation survives, no run is claimed, and the run body is never
     reached (the old shape answered 200 + run_started, then the run
     died on the messages FK at its first DB write).
  2. A surviving conversation still admits its turn normally (the guard
     is narrow: only the missing row refuses).
  3. DELETE purges every per-conversation in-process registry entry
     (queue, steer flag, stop hold, pending notices, handoff custody,
     reserved cancel event, tape buffer, detached keys) so a queued
     message cannot be re-sent into the deleted row's FK crash and a
     reused rowid cannot resurrect stale state.
  4. The delete of a scheduled agent's pinned conversation purges the
     agent's retry bookkeeping too.
"""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import detached as detached_mod
from backend.agent import loop as loop_mod
from backend.agent import scheduler as scheduler_mod
from backend.db.database import create_conversation, delete_conversation
from backend.main import app


@pytest.fixture
def _clean_registries():
    """Every per-conversation registry starts and ends empty for the
    ids this suite touches (they are process-global)."""
    ids = range(1, 10000)

    def _purge_all():
        for cid in ids:
            loop_mod._message_queues.pop(cid, None)
            loop_mod._steer_flags.pop(cid, None)
            loop_mod._stopped_generations.pop(cid, None)
            loop_mod._pending_notices.pop(cid, None)
            loop_mod._reserved_cancel_events.pop(cid, None)
            loop_mod._handoff_custody.pop(cid, None)
            loop_mod._server_runs.pop(cid, None)
            loop_mod._pre_admission_stops.discard(cid)
            detached_mod._convs.pop(cid, None)
            with detached_mod._lock:
                for key in [k for k in detached_mod._notified if k[0] in ids]:
                    detached_mod._notified.discard(key)
                detached_mod._pending[:] = [
                    e for e in detached_mod._pending
                    if int(e.get("conversation_id") or 0) not in ids
                ]
            with scheduler_mod._tape_lock:
                scheduler_mod._tape_buffers.pop(cid, None)

    _purge_all()
    yield
    _purge_all()


async def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# --------------------------------------------------------------------------
# 1. The turn endpoint refuses a deleted conversation up front.
# --------------------------------------------------------------------------


async def test_turn_on_deleted_conversation_404s_before_the_claim(_clean_registries, monkeypatch):
    cid = await create_conversation("1361-doomed")
    async with await _client() as c:
        r = await c.delete(f"/api/conversations/{cid}")
        assert r.status_code == 200 and r.json() == {"ok": True}

        # The run body must never be reached: stub it to fail loudly.
        def _boom(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError(
                "the run body must not start on a deleted conversation")

        monkeypatch.setattr(loop_mod, "_run_agent_claimed", _boom)
        monkeypatch.setattr(loop_mod, "run_agent", _boom)

        r = await c.post(f"/api/agent/{cid}",
                         json={"message": "hello", "workspace": ""})
        assert r.status_code == 404
        assert r.json()["detail"] == "conversation not found"
        # No admission burned: no cancel-event reservation survived, no
        # run was claimed.
        assert cid not in loop_mod._reserved_cancel_events
        assert not loop_mod.agent_is_running(cid)
        assert loop_mod.server_run_task(cid) is None


async def test_turn_on_live_conversation_still_admits(_clean_registries, monkeypatch):
    cid = await create_conversation("1361-live")

    started = asyncio.Event()

    async def fake_run_agent(conversation_id, user_text, workspace="", **kwargs):
        try:
            started.set()
            await asyncio.sleep(0)
            yield '{"type": "done"}\n'
        finally:
            loop_mod._running_convs.discard(conversation_id)

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_run_agent)

    async with await _client() as c:
        r = await c.post(f"/api/agent/{cid}",
                         json={"message": "hello", "workspace": ""})
        assert r.status_code == 200, r.text
        assert r.json().get("run_started") is True
        await asyncio.wait_for(started.wait(), timeout=5)


# --------------------------------------------------------------------------
# 2. The delete purges every per-conversation registry entry.
# --------------------------------------------------------------------------


async def test_delete_purges_all_per_conversation_state(_clean_registries):
    cid = await create_conversation("1361-purge")

    # Seed EVERY registry the issue names.
    loop_mod.enqueue_message(cid, "queued while alive")
    loop_mod._steer_flags[cid] = asyncio.Event()
    loop_mod.note_run_stopped(cid, 3)
    loop_mod._pending_notices[cid] = [{"id": 1, "text": "a notice"}]
    loop_mod.retain_handoff_items(cid, [{"frame": 1}])
    loop_mod.cancel_event_for_run(cid)
    loop_mod._server_runs[cid] = {"task": None, "event": None, "tape": None}
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers[cid] = {"events": [], "seq": 0}
    detached_mod._convs[cid] = 2
    with detached_mod._lock:
        detached_mod._notified.add((cid, 4242, 1))
        detached_mod._pending.append(
            {"pid": 4242, "conversation_id": cid, "spawn_id": 1})

    async with await _client() as c:
        r = await c.delete(f"/api/conversations/{cid}")
        assert r.status_code == 200

    assert loop_mod.queue_items(cid) == []
    assert cid not in loop_mod._steer_flags
    assert cid not in loop_mod._stopped_generations
    assert cid not in loop_mod._pending_notices
    assert loop_mod.handoff_custody_snapshot(cid) == []
    assert cid not in loop_mod._reserved_cancel_events
    assert loop_mod.server_run_task(cid) is None
    with scheduler_mod._tape_lock:
        assert cid not in scheduler_mod._tape_buffers
    assert cid not in detached_mod._convs
    with detached_mod._lock:
        assert not any(k[0] == cid for k in detached_mod._notified)
        assert not any(int(e.get("conversation_id") or 0) == cid
                       for e in detached_mod._pending)


async def test_delete_agent_pinned_conversation_purges_retry_state(_clean_registries, monkeypatch):
    """The agent-delete route deletes the pinned conversation too: the
    agent's retry bookkeeping and the conversation's registries both go."""
    from backend.db.database import create_agent as db_create_agent
    from backend.db.database import get_agent as db_get_agent

    cid = await create_conversation("1361-agent-pinned")
    agent = await db_create_agent({
        "id": "aa-1361-agent", "name": "1361-agent",
        "schedule_type": "daily", "schedule_spec": "09:00",
        "workspace": "", "conversation_id": cid, "prompt": "hi",
    })
    aid = agent["id"]
    scheduler_mod._retry_state[aid] = {"attempts": 2}
    loop_mod.enqueue_message(cid, "queued")

    async with await _client() as c:
        r = await c.delete(f"/api/agents/{aid}")
        assert r.status_code == 200

    assert aid not in scheduler_mod._retry_state
    assert loop_mod.queue_items(cid) == []
    assert await db_get_agent(aid) is None


async def test_claim_refuses_a_conversation_deleted_after_the_early_guard(
        _clean_registries, monkeypatch):
    """#1361 review (minor): the early 404 guard is a read that completes
    BEFORE the claim's awaits. A delete committing in that window must
    not admit the run: the claim transaction re-checks the row under the
    same BEGIN IMMEDIATE lock delete_conversation uses, refuses with
    "conversation_gone", and the endpoint maps the refusal to 404 -
    never run_started with the run dead on the messages FK."""
    cid = await create_conversation("1361-claim-race")

    real_claim = loop_mod._try_begin_run_excluding_remote_lease

    async def race_claim(conversation_id):
        # The delete commits while the endpoint is between its early
        # guard and the claim.
        await delete_conversation(conversation_id)
        return await real_claim(conversation_id)

    monkeypatch.setattr(
        loop_mod, "_try_begin_run_excluding_remote_lease", race_claim)

    def _boom(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError(
            "the run body must not start on a deleted conversation")

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _boom)

    async with await _client() as c:
        r = await c.post(f"/api/agent/{cid}",
                         json={"message": "hello", "workspace": ""})
        assert r.status_code == 404
        assert r.json()["detail"] == "conversation not found"

    # No admission burned, no reservation survived.
    assert cid not in loop_mod._reserved_cancel_events
    assert not loop_mod.agent_is_running(cid)


async def test_delete_signals_the_reserved_cancel_event(_clean_registries):
    """#1361 review (minor): the delete purge signals a run's RESERVED
    cancel event before it is dropped - a run still in interactive setup
    adopts the reservation, so the deletion's cancel must land on THAT
    object. Signalling it directly closes the window where cancel_agent
    alone fell through to the driver event the setup replaces."""
    cid = await create_conversation("1361-reserved-cancel")
    reserved = loop_mod.cancel_event_for_run(cid)
    assert not reserved.is_set()

    loop_mod.purge_conversation_state(cid, cancel_live_run=True)

    assert reserved.is_set()
    assert cid not in loop_mod._reserved_cancel_events
    # The delete's cancel_agent fallback may add the pre-admission marker
    # (no reservation existed for a non-running chat); the purge must then
    # drop it again (#1412) - pinned in test_purge_drops_pre_admission_stop_marker.
    assert cid not in loop_mod._pre_admission_stops


async def test_purge_drops_pre_admission_stop_marker(_clean_registries):
    """#1412: a Stop on an idle chat (no live run) sets the pre-admission
    marker via cancel_agent's last-resort fallback. Deleting that chat must
    not leak the marker: a rowid-reused conversation's first run would read
    it at the #1222 pre-admission check and cancel itself before step one."""
    cid = await create_conversation("1412-stale-stop")
    loop_mod.cancel_agent(cid)
    assert cid in loop_mod._pre_admission_stops

    assert await delete_conversation(cid)
    loop_mod.purge_conversation_state(cid, cancel_live_run=True)

    assert cid not in loop_mod._pre_admission_stops
    # Also covered by the agent-delete path (cancel_live_run=False).
    loop_mod._pre_admission_stops.add(cid)
    loop_mod.purge_conversation_state(cid)
    assert cid not in loop_mod._pre_admission_stops


async def test_delete_conversation_route_clears_pinned_agent_retry_state(_clean_registries):
    """#1361 review (minor): the agents pinned to a deleted chat are
    captured BEFORE the delete - the FK is ON DELETE SET NULL, so the
    route's post-delete retry cleanup cannot find them by the retired
    relationship. Their parked retry entries must still go."""
    from backend.db.database import create_agent as db_create_agent
    from backend.db.database import get_agent_for_conversation

    cid = await create_conversation("1361-pinned-retry")
    agent = await db_create_agent({
        "id": "aa-1361-pinned", "name": "1361-pinned",
        "schedule_type": "daily", "schedule_spec": "09:00",
        "workspace": "", "conversation_id": cid, "prompt": "hi",
    })
    aid = agent["id"]
    scheduler_mod._retry_state[aid] = {"attempts": 3}

    async with await _client() as c:
        r = await c.delete(f"/api/conversations/{cid}")
        assert r.status_code == 200

    # The retry bookkeeping went WITH the delete, even though the agent
    # row survives and its conversation_id was just set to NULL.
    assert aid not in scheduler_mod._retry_state
    assert await get_agent_for_conversation(cid) is None
