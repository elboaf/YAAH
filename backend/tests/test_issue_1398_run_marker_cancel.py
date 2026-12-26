"""#1398: a cooperatively cancelled scheduled fire must clear its own run
marker.

fire_agent stamps a durable run marker before the fire starts; every
clear_run_marker call sat in _run_and_settle AFTER the
`except asyncio.CancelledError: raise` re-raise, so a fire cancelled by a
pause or delete PATCH never cleared its marker. On a pause the agent row
survives, and the leaked marker permanently disabled the PATCH handler's
idle guards (`marker_now is None`): a resumed agent's schedule edit kept
the OLD slot instead of recomputing from the edited schedule.

Acceptance criteria covered:
1. a cancelled fire clears its own marker by identity; a newer fire's
   marker survives the older fire's cancellation;
2. the user-visible symptom: after a pause-while-busy, resume + schedule
   edit recomputes next_fire_at from the edited schedule (the idle
   recompute gate works again).

Run shape mirrors test_scheduler.test_pausing_mid_run_cancels_and_clears_retry:
the real run_agent drives a model call gated on an event; cancelling the
fire task unwinds the run with CancelledError at its suspension point.
"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.agent.scheduler import compute_next_fire
from backend.db.database import (
    create_agent,
    create_conversation,
    get_agent,
)

from backend.tests.test_scheduler import (
    FakeStream,
    fake_model,
    make_agent,
)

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


async def _patch(app, agent_id, body):
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://t") as c:
        r = await c.patch(f"/api/agents/{agent_id}", json=body)
    assert r.status_code == 200, f"PATCH failed: {r.status_code} {r.text}"
    return r


async def _hang_fire(agent_row, hang, monkeypatch):
    """Fire the agent with a model call gated on `hang` OR on the run's
    cancel event -- whichever the test releases first. Returns the fire
    task; waits until the run has really claimed the conversation."""
    async def fake_chat(messages, tools=None, stream=True, model="",
                        effort=""):
        # Wait on BOTH gates: loop.py's _cancel_events registry entry is
        # the event the route's cancel_agent sets for this run, so a
        # cooperative cancel from the route releases the model the same
        # way the test's `hang` does. Without the cancel gate the model
        # only ever answers `hang`, and the tests would have to
        # task.cancel() to finish the fire at all - which would make the
        # route-completion assertions pass even when the route never
        # asks for cancellation.
        cancel_ev = None
        for _ in range(1000):
            cancel_ev = loop._cancel_events.get(
                agent_row["conversation_id"])
            if cancel_ev is not None:
                break
            await asyncio.sleep(0.01)
        waiters = [asyncio.ensure_future(hang.wait())]
        if cancel_ev is not None:
            waiters.append(asyncio.ensure_future(cancel_ev.wait()))
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        for w in waiters:
            if not w.done():
                w.cancel()
        return FakeStream([{"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    assert await sched.fire_agent(agent_row) == "started"
    for _ in range(1000):
        if loop.agent_is_running(agent_row["conversation_id"]):
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("the fire never claimed the conversation")
    task = next(iter(sched._fire_tasks))
    return task


async def _wait_task_done(task, timeout=10.0):
    for _ in range(int(timeout / 0.01)):
        if task.done():
            return
        await asyncio.sleep(0.01)
    pytest.fail("the fire task never finished")


async def test_cancelled_fire_clears_its_own_run_marker(
        fake_model, tmp_path, monkeypatch):
    """The core leak: fire, cancel the fire task mid-run, the marker is
    gone. Before #1398 the re-raise skipped every clear_run_marker call
    and the marker outlived the cancelled fire forever."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))
    aid = agent_row["id"]

    hang = asyncio.Event()
    task = await _hang_fire(agent_row, hang, monkeypatch)
    token = sched.run_marker(aid)
    assert token is not None, "the fire must stamp its marker"

    # While fire #1 is still blocked, replace its stored marker with a
    # NEWER token (fire #2's stamp shape). Cancelling fire #1 must clear
    # only its OWN token through the cancellation handler -- the newer
    # marker survives. With an unconditional clear in the handler this
    # assertion fails; the direct clear_run_marker assertion alone would
    # pass either way, so the test must go through the handler.
    newer = "newer-fire-token"
    sched.set_run_marker(aid, newer)

    task.cancel()
    await _wait_task_done(task)

    assert sched.run_marker(aid) == newer, (
        "the cancellation handler must be identity-guarded: cancelling "
        "fire #1 must not clear a newer fire's marker")
    # And fire #1's own token is gone: clearing it (as the handler does)
    # must report the stale token, not the newer one.
    assert sched.clear_run_marker(aid, token) is False
    assert sched.run_marker(aid) == newer


async def test_cancelling_an_old_fire_keeps_a_new_fire_s_marker(
        fake_model, tmp_path, monkeypatch):
    """The identity guard: a stale-token settle from fire #1 must not drop
    fire #2's marker -- only THIS fire's token pops."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))
    aid = agent_row["id"]

    hang = asyncio.Event()
    task1 = await _hang_fire(agent_row, hang, monkeypatch)
    token1 = sched.run_marker(aid)
    assert token1 is not None

    # Release run #1 and let it settle; then fire #2 and hold it.
    hang.set()
    await _wait_task_done(task1)
    assert sched.run_marker(aid) is None

    hang2 = asyncio.Event()
    task2 = await _hang_fire(agent_row, hang2, monkeypatch)
    token2 = sched.run_marker(aid)
    assert token2 is not None and token2 != token1

    # A stale-token settle from fire #1: the identity-guarded clear with
    # the OLD token must not touch fire #2's marker.
    assert sched.clear_run_marker(aid, token1) is False
    assert sched.run_marker(aid) == token2

    # And the real path: cancelling fire #2 clears only its own marker.
    task2.cancel()
    await _wait_task_done(task2)
    assert sched.run_marker(aid) is None


async def test_resume_and_schedule_edit_after_cancelled_fire_recomputes_slot(
        fake_model, tmp_path, monkeypatch):
    """The user-visible symptom the issue proves: pause a busy agent (the
    marker leaked pre-fix), resume + edit to interval 30 -- the row kept
    the OLD slot because the PATCH handler's idle recompute was disabled
    by the stale marker. With the marker cleared by the cancellation, the
    edited schedule re-times next_fire_at."""
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv,
        schedule_type="daily", schedule_spec=json.dumps({"time": "09:00"})))
    aid = agent_row["id"]

    hang = asyncio.Event()
    task = await _hang_fire(agent_row, hang, monkeypatch)

    # Pause the busy agent: enabled -> 0 through the real PATCH route.
    # The route's own cancel request (cancel_agent_run) must be the ONLY
    # thing that releases the fire: no task.cancel(), no early hang.set()
    # -- a route that never asks for cancellation cannot finish the fire,
    # so _wait_task_done would fail instead of passing vacuously.
    await _patch(app, aid, _body(tmp_path, enabled=False,
                                 schedule_type="daily",
                                 schedule_spec={"time": "09:00"}))
    await _wait_task_done(task)
    assert sched.run_marker(aid) is None, (
        "the pause-cancelled fire must not leak its marker")

    # Resume + edit to interval 30 (the issue's exact repro shape).
    before = datetime.now()
    await _patch(app, aid, _body(tmp_path, enabled=True,
                                 schedule_type="interval",
                                 schedule_spec={"minutes": 30}))
    row = await get_agent(aid)
    slot = datetime.fromisoformat(row["next_fire_at"])
    expected = compute_next_fire("interval", json.dumps({"minutes": 30}),
                                 after=before)
    assert slot > before, (
        f"the idle recompute must move the slot into the future, got {slot}")
    assert abs((slot - expected).total_seconds()) < 5, (
        f"the edited interval/30 schedule must re-time the slot "
        f"(got {slot}, expected ~{expected})")


async def test_delete_while_busy_clears_marker(tmp_path, monkeypatch):
    """The delete route cancels the fire too; the row dies with the agent,
    but the in-memory marker keyed by the dead id must not leak."""
    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))
    aid = agent_row["id"]

    hang = asyncio.Event()
    task = await _hang_fire(agent_row, hang, monkeypatch)

    # The DELETE route's cancel request (cancel_agent_run) is the only
    # thing that releases the fire -- no task.cancel(), no hang.set():
    # a route that never asks for cancellation would time out here
    # instead of passing vacuously.
    from httpx import ASGITransport, AsyncClient
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://t") as c:
        r = await c.delete(f"/api/agents/{aid}")
    assert r.status_code == 200
    await _wait_task_done(task)

    assert sched.run_marker(aid) is None, (
        "the delete-cancelled fire must not leak its marker")