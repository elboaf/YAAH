"""Durable parked questions (issue #1263) - the eight settled tests.

Acceptance criteria pinned here (the issue's grill-round rulings):

  1. park-on-ask: a run calling ask_user ends cleanly mid-question with
     the question persisted as a durable parked_questions row.
  2. resume-on-answer: an answer (local endpoint) flips the row to
     `answered` and enqueues an inbox resume event with the replayed
     parked-run context; the drain restarts the session.
  3. cancel-resolution: a run cancel settles the parked rows to
     `cancelled`.
  4. no-slot-held-while-parked: the run's claim is released when the
     question parks (the wait holds no run slot).
  5. card-from-durable-row after restart: the tape snapshot hydrates the
     question card from the durable row when no live registration exists.
  6. cascade-on-delete: a parked row dies with its conversation (FK).
  7. dual-path answer (incl. 409 when neither exists): the answer
     endpoint checks the live future first, then the parked row; a
     question that is neither gets a 409.
  8. interactive park survival across close: the park survives a client
     disconnect (the run has no HTTP owner - #1201 shape).

Shape: real run_agent turns with a scripted model at the model_client
seam (the #1205 pattern), driven by the real start_server_run driver
where the run-end shape matters.
"""
import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import hub as hub_mod
from backend.agent import loop as loop_mod
from backend.agent import scheduler as scheduler_mod
from backend.db.database import (
    create_agent,
    create_conversation,
    delete_conversation,
    get_agent_events,
    get_parked_question,
    get_parked_questions,
)
from backend.main import app
from backend.tests.test_scheduler import make_agent


class FakeStream:
    """Async iterator over preset model events (the #1205 shape)."""

    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


@pytest.fixture
def fake_model(monkeypatch):
    scripts: list[list[dict]] = []

    async def fake_chat(messages, tools=None, stream=True):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop_mod.model_client, "chat", fake_chat)
    return scripts


@pytest.fixture
def _clean_park():
    """Drop park/claim/driver/tape/hub state around every test."""
    def _clear():
        loop_mod._pending_answers.clear()
        loop_mod._pending_answer_owners.clear()
        loop_mod._pending_question_args.clear()
        loop_mod._remote_pending_answers.clear()
        # #1316: cancel any deferred park-registration window handles
        # (the grace-window timer would otherwise fire into the next
        # test's cleared state).
        for _key, (_rk, _handle) in list(
                loop_mod._park_registration_windows.items()):
            _handle.cancel()
        loop_mod._park_registration_windows.clear()
        loop_mod._running_convs.clear()
        loop_mod._server_runs.clear()
        loop_mod._run_loops.clear()
        loop_mod._handoff_custody.clear()
        hub_mod.reset()
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers.clear()

    _clear()
    yield
    for entry in list(loop_mod._server_runs.values()):
        task = entry.get("task")
        if task is not None and not task.done():
            task.cancel()
    _clear()


def _ask_call(call_id: str = "q1", question: str = "How to test?") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "ask_user",
            "arguments": json.dumps({
                "question": question,
                "options": [{"label": "VM harness"}, {"label": "Myself"}],
            }),
        },
    }


async def _answer_via_endpoint(cid: int, call_id: str, answer: str):
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as client:
        r = await client.post(
            f"/api/conversations/{cid}/answer",
            json={"call_id": call_id, "answer": answer},
        )
    return r


async def _agent_for_conv(conv: int, **kw):
    return await create_agent(make_agent(
        conversation_id=conv, workspace="C:/ws", **kw))


# ---------------------------------------------------------------------------
# 1. park-on-ask
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ask_parks_the_question_durable(
        fake_model, _clean_park, tmp_path):
    """AC 1: a run calling ask_user ends cleanly mid-question with the
    question persisted as a parked_questions row."""
    cid = await create_conversation("1263 park")
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    events = []
    async for e in loop_mod.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))

    types = [e["type"] for e in events]
    # The run ended mid-question: no done frame, the ask was announced.
    assert "done" not in types
    assert "tool_start" in types
    rows = await get_parked_questions(cid)
    assert len(rows) == 1
    assert rows[0]["status"] == "parked"
    assert rows[0]["call_id"] == "q1"
    assert "How to test?" in rows[0]["question"]


# ---------------------------------------------------------------------------
# 2. resume-on-answer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_answer_resumes_via_inbox_event(
        fake_model, _clean_park, tmp_path):
    """AC 2: an answer flips the row to `answered` and enqueues an inbox
    resume event (source ask_answer, source-ID park:{id}) with the
    replayed parked-run context; the drain restarts the session."""
    cid = await create_conversation("1263 resume")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"

    # The answer arrives through the real endpoint.
    r = await _answer_via_endpoint(cid, "q1", "VM harness")
    assert r.status_code == 200, r.text

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answered_at"] is not None
    assert row["resume_event_id"] is not None

    # The resume event landed in the agent's inbox with the replayed
    # context as explicit prompt text.
    events = await get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    # #1263 review: the continuation keeps the originating grant's
    # shape - a regular arrival resumes as run_now:park:{id}.
    assert resume[0]["source_id"] == f"run_now:park:{row['id']}"
    assert "VM harness" in resume[0]["payload"]
    assert "How to test?" in resume[0]["payload"]


# ---------------------------------------------------------------------------
# 3. cancel-resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_cancel_resolves_parked_rows(
        fake_model, _clean_park, tmp_path):
    """AC 3: a run cancel settles the conversation's parked rows to
    `cancelled` (the wait ends on cancel, same as the in-memory path)."""
    cid = await create_conversation("1263 cancel")
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"

    loop_mod.cancel_agent(cid)
    # The settle is fire-and-forget: give the scheduled task a beat.
    for _ in range(100):
        rows = await get_parked_questions(cid)
        if rows and rows[0]["status"] == "cancelled":
            break
        await asyncio.sleep(0.01)
    assert rows[0]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# 4. no-slot-held-while-parked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_run_slot_held_while_parked(
        fake_model, _clean_park, tmp_path):
    """AC 4: the run's claim is released when the question parks - the
    wait holds no run slot (the row waits indefinitely, not the run)."""
    cid = await create_conversation("1263 slot")
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path)))
    assert isinstance(task, asyncio.Task), task
    await asyncio.wait_for(task, timeout=10)

    # The run ended: the claim is released, the parked row stands.
    assert cid not in loop_mod._running_convs
    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"


# ---------------------------------------------------------------------------
# 5. card-from-durable-row after restart
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_card_hydrates_from_durable_row(_clean_park):
    """AC 5: the tape snapshot hydrates the question card from the
    durable row when no live registration exists (the card survives a
    restart - the run ended mid-question, the row is the truth)."""
    cid = await create_conversation("1263 hydrate")
    row = await loop_mod._park_question_row(cid, "q1", {"question": "Which?"})
    assert row is not None

    snap = scheduler_mod.tape_snapshot(cid)
    assert snap["pending_question"] is None  # no live registration
    snap = await scheduler_mod.hydrate_parked_question(snap, cid)
    assert snap["pending_question"] is not None
    assert snap["pending_question"]["call_id"] == "q1"
    assert snap["pending_question"]["args"]["question"] == "Which?"


# ---------------------------------------------------------------------------
# 6. cascade-on-delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parked_row_dies_with_conversation(_clean_park):
    """AC 6: a parked row dies with its conversation (FK cascade)."""
    cid = await create_conversation("1263 cascade")
    row = await loop_mod._park_question_row(cid, "q1", {"question": "Which?"})
    assert row is not None
    await delete_conversation(cid)
    assert await get_parked_questions(cid) == []


# ---------------------------------------------------------------------------
# 7. dual-path answer (incl. 409 when neither exists)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dual_path_answer_and_409(_clean_park):
    """AC 7: the answer endpoint checks the live future first, then the
    parked row; a question that is neither gets a 409."""
    cid = await create_conversation("1263 dual")

    # Neither a live future nor a parked row: 409.
    r = await _answer_via_endpoint(cid, "nope", "answer")
    assert r.status_code == 409, r.text

    # A parked row: the dual path settles it (no agent -> no resume
    # event, but the row flips to answered).
    row = await loop_mod._park_question_row(cid, "q2", {"question": "Q2?"})
    assert row is not None
    r = await _answer_via_endpoint(cid, "q2", "the answer")
    assert r.status_code == 200, r.text
    settled = await get_parked_question(cid, "q2")
    assert settled["status"] == "answered"


# ---------------------------------------------------------------------------
# 8. interactive park survival across close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interactive_park_survives_client_close(
        fake_model, _clean_park, tmp_path):
    """AC 8: the park survives a client disconnect - the run has no HTTP
    owner (#1201 shape); the driver consumes the generator and the
    parked row stands after every subscriber is gone."""
    cid = await create_conversation("1263 survive")
    # The agent must exist BEFORE the ask: the park resolves the row's
    # agent_id from the conversation's pinned agent, and the answer
    # enqueues the resume event into that agent's inbox.
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path)))
    assert isinstance(task, asyncio.Task), task
    await asyncio.wait_for(task, timeout=10)

    # Every subscriber gone; the run already ended (it parks, it does
    # not wait). The row is durable.
    hub_mod.reset()
    for _ in range(10):
        await asyncio.sleep(0.01)
        assert task.done()
    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"

    # The answer still arrives and resumes through the inbox.
    r = await _answer_via_endpoint(cid, "q1", "Myself")
    assert r.status_code == 200, r.text
    events = await get_agent_events(agent_row["id"])
    assert any(e["source"] == "ask_answer" for e in events)

# ---------------------------------------------------------------------------
# Review round (CodeRabbit, 2026-12-21): quick-win fixes pinned here.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_park_write_never_reports_a_clean_park(
        fake_model, _clean_park, tmp_path, monkeypatch):
    """Review fix: a failed durable write is retried once, then the run
    surfaces an error - never a clean park it could not answer (#1263
    review, loop.py _ask_user)."""
    cid = await create_conversation("1263 writefail")
    calls = {"n": 0}

    async def always_fails(conversation_id, call_id, args, **kw):
        calls["n"] += 1
        return None  # both attempts fail

    monkeypatch.setattr(loop_mod, "_park_question_row", always_fails)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])
    events = []
    async for e in loop_mod.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))
    # Two attempts, both failed: the run surfaces an ERROR - never a
    # clean park (no parked row, no stopped-park frame) it could not
    # answer.
    assert calls["n"] == 2
    types = [e["type"] for e in events]
    assert "error" in types
    assert not any(e["type"] == "stopped" for e in events)
    rows = await get_parked_questions(cid)
    assert rows == []


@pytest.mark.asyncio
async def test_stop_during_park_insert_settles_the_row(
        fake_model, _clean_park, tmp_path, monkeypatch):
    """Review fix: Stop landing during the park insert is re-checked
    after the commit - the row settles to `cancelled`, never stays
    answerable (#1263 review, loop.py _ask_user)."""
    cid = await create_conversation("1263 stopduring")
    ev = asyncio.Event()

    # Let the real insert run, then set the cancel event (Stop landing
    # during the insert window) before the re-check reads it.
    real = loop_mod._park_question_row

    async def park_and_set(conversation_id, call_id, args, **kw):
        row_id = await real(conversation_id, call_id, args, **kw)
        ev.set()  # Stop lands during the insert window
        return row_id

    monkeypatch.setattr(loop_mod, "_park_question_row", park_and_set)
    # Drive _ask_user directly with the pre-set event (the run path's
    # cancel reservation shape).
    with pytest.raises(loop_mod._ParkedQuestion):
        await loop_mod._ask_user(cid, "q1", {"question": "Q?"}, ev)
    rows = await get_parked_questions(cid)
    assert len(rows) == 1
    assert rows[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_parked_plan_hydrates_as_plan_gate(_clean_park):
    """Review fix: a parked plan row hydrates through the plan-gate lane
    (pending_gate.kind === 'plan'), never the question lane (#1263
    review, scheduler.hydrate_parked_question)."""
    cid = await create_conversation("1263 plangate")
    await loop_mod._park_question_row(
        cid, "p1", {"plan": "Do the thing.", "kind": "plan"})
    snap = {"pending_question": None}
    out = await scheduler_mod.hydrate_parked_question(snap, cid)
    assert out.get("pending_question") is None
    gate = out.get("pending_gate")
    assert gate is not None and gate.get("kind") == "plan"
    assert gate["args"]["plan"] == "Do the thing."


@pytest.mark.asyncio
async def test_one_shot_continuation_keeps_its_grant(_clean_park):
    """Review fix: a one-shot arrival's parked answer continues under the
    SAME grant - the resume event keeps the run_now_oneshot: prefix, so
    a paused agent's drain still claims it (#1263 review,
    scheduler.produce_resume_event)."""
    from backend.db.database import add_parked_question, get_pending_events

    cid = await create_conversation("1263 oneshot")
    agent_row = await _agent_for_conv(cid, enabled=False)
    fake_row = await add_parked_question(
        cid, agent_row["id"], "q1", '{"question": "Q?"}',
        origin_source_id=f"run_now_oneshot:{agent_row['id']}:abc")
    assert fake_row is not None
    event = await scheduler_mod.produce_resume_event(
        agent_row["id"], cid, fake_row["id"], "q1", "the answer")
    assert event["source_id"] == f"run_now_oneshot:park:{fake_row['id']}"
    # The paused agent's one-shot-only selection claims it.
    pending = await get_pending_events(agent_row["id"], 3, oneshot=True)
    assert any(e["id"] == event["id"] for e in pending)


@pytest.mark.asyncio
async def test_park_row_records_origin_source_id(_clean_park):
    """Review fix: the parked row remembers the arrival event that
    produced it (origin_source_id), stamped at park time."""
    cid = await create_conversation("1263 origin")
    agent_row = await _agent_for_conv(cid)
    from backend.db.database import add_agent_event
    arrival = await add_agent_event(
        "run_now", f"run_now:{agent_row['id']}:xyz", agent_row["id"], "fire")
    await loop_mod._park_question_row(cid, "q1", {"question": "Q?"})
    row = await get_parked_question(cid, "q1")
    assert row["origin_source_id"] == arrival["source_id"]


@pytest.mark.asyncio
async def test_failed_plan_write_never_reports_a_clean_park(
        fake_model, _clean_park, tmp_path, monkeypatch):
    """Review round 2 fix: _exit_plan carries the SAME failed-write
    discipline as _ask_user - a failed durable plan write is retried
    once, then the run surfaces an error, never a clean park with no
    row to approve (#1263 review round 2, CodeRabbit)."""
    from backend.agent import config as cfgmod

    saved = cfgmod.load_config()
    cfgmod.save_config({"access_mode": "plan"})
    try:
        cid = await create_conversation("1263 planwritefail")
        calls = {"n": 0}

        async def always_fails(conversation_id, call_id, args, **kw):
            calls["n"] += 1
            return None  # both attempts fail

        monkeypatch.setattr(loop_mod, "_park_question_row", always_fails)
        fake_model.append([
            {"type": "content", "text": "Here is the plan."},
            {"type": "tool_calls", "tool_calls": [{
                "id": "p1",
                "type": "function",
                "function": {
                    "name": "exit_plan",
                    "arguments": json.dumps({"plan": "Do the thing."}),
                },
            }]},
            {"type": "finish"},
        ])
        events = []
        async for e in loop_mod.run_agent(cid, "go", str(tmp_path)):
            events.append(json.loads(e))
        assert calls["n"] == 2
        types = [e["type"] for e in events]
        assert "error" in types
        assert not any(e["type"] == "stopped" for e in events)
        rows = await get_parked_questions(cid)
        assert rows == []
    finally:
        cfgmod.save_config(saved)


@pytest.mark.asyncio
async def test_park_origin_is_the_claimed_arrival_not_newest_pending(
        _clean_park):
    """Review round 2 fix: the drain threads its CLAIMED batch into the
    run; the park row's origin_source_id is the actual arrival event
    (oldest claimed id), never a "newest pending" guess - a newer regular
    event claimed in another batch no longer steals the stamp, so the
    answer's resume keeps the one-shot grant a paused agent's drain can
    claim (#1263 review round 2, CodeRabbit)."""
    from backend.agent import config as cfgmod
    from backend.db.database import add_agent_event, get_pending_events

    saved = cfgmod.load_config()
    cfgmod.save_config({"access_mode": "ask"})
    try:
        cid = await create_conversation("1263 originthread")
        agent_row = await _agent_for_conv(cid, enabled=False)
        arrival = await add_agent_event(
            "run_now_oneshot",
            f"run_now_oneshot:{agent_row['id']}:arrival",
            agent_row["id"], "fire")
        # A NEWER regular event lands after the one-shot arrival (both
        # pending - the round-1 newest-pending guess would stamp THIS).
        newer = await add_agent_event(
            "run_now",
            f"run_now:{agent_row['id']}:newer",
            agent_row["id"], "fire")
        row_id = await loop_mod._park_question_row(
            cid, "q1", {"question": "Q?"},
            origin_source_id=arrival["source_id"])
        row = await get_parked_question(cid, "q1")
        assert row["origin_source_id"] == arrival["source_id"]
        assert row["origin_source_id"] != newer["source_id"]
        # The answer's resume inherits the ONE-SHOT grant.
        event = await scheduler_mod.produce_resume_event(
            agent_row["id"], cid, row_id, "q1", "the answer")
        assert event["source_id"] == f"run_now_oneshot:park:{row_id}"
        pending = await get_pending_events(agent_row["id"], 3, oneshot=True)
        assert any(e["id"] == event["id"] for e in pending)
    finally:
        cfgmod.save_config(saved)


@pytest.mark.asyncio
async def test_plan_park_retry_keeps_the_claimed_origin(
        fake_model, _clean_park, tmp_path, monkeypatch):
    """#1288 review round 3 (CodeRabbit, thread 11): the _exit_plan
    failed-write retry carries the SAME origin_source_id (and owner_id)
    as the first attempt - a newer regular event pending no longer
    steals the stamp, so the answer's resume keeps the claimed grant's
    shape. Covers the retry path the direct-helper tests miss."""
    from backend.agent import config as cfgmod
    from backend.db.database import add_agent_event

    saved = cfgmod.load_config()
    cfgmod.save_config({"access_mode": "plan"})
    try:
        cid = await create_conversation("1263 planretry")
        agent_row = await _agent_for_conv(cid, enabled=False)
        arrival = await add_agent_event(
            "run_now_oneshot",
            f"run_now_oneshot:{agent_row['id']}:arrival",
            agent_row["id"], "fire")
        # A NEWER regular event pending: the retry's newest-pending
        # fallback would stamp THIS if the origin is not threaded.
        newer = await add_agent_event(
            "run_now",
            f"run_now:{agent_row['id']}:newer",
            agent_row["id"], "fire")

        calls = {"n": 0}
        seen_origins = []

        async def fail_then_succeed(conversation_id, call_id, args, **kw):
            calls["n"] += 1
            seen_origins.append(kw.get("origin_source_id"))
            if calls["n"] == 1:
                return None  # first write fails -> retry
            # record the durable row manually (the real helper's write)
            from backend.db.database import add_parked_question
            row = await add_parked_question(
                conversation_id, agent_row["id"], call_id,
                json.dumps(args, ensure_ascii=False, default=str),
                origin_source_id=kw.get("origin_source_id"))
            return row["id"]

        monkeypatch.setattr(loop_mod, "_park_question_row", fail_then_succeed)
        fake_model.append([
            {"type": "content", "text": "Here is the plan."},
            {"type": "tool_calls", "tool_calls": [{
                "id": "p1",
                "type": "function",
                "function": {
                    "name": "exit_plan",
                    "arguments": json.dumps({"plan": "Do the thing."}),
                },
            }]},
            {"type": "finish"},
        ])
        events = []
        async for e in loop_mod.run_agent(
                cid, "go", str(tmp_path),
                claimed_source_ids=[arrival["source_id"]]):
            events.append(json.loads(e))
        assert calls["n"] == 2
        # BOTH attempts carry the claimed arrival as the origin.
        assert seen_origins == [arrival["source_id"], arrival["source_id"]]
        row = await get_parked_question(cid, "p1")
        assert row["origin_source_id"] == arrival["source_id"]
        assert row["origin_source_id"] != newer["source_id"]
        assert any(e["type"] == "stopped" for e in events)
    finally:
        cfgmod.save_config(saved)


# ---------------------------------------------------------------------------
# 9. #1295: a scheduled park is a COMPLETION, not an admission refusal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parked_frame_carries_the_park_flag(
        fake_model, _clean_park, tmp_path):
    """#1295: the run's park frame carries "parked": True so a scheduled
    drain can settle the arrival events like a completion instead of
    unclaiming them as an admission refusal. A bare cooperative stop
    keeps no flag (its refusal posture is unchanged)."""
    cid = await create_conversation("1295 parkframe")
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    events = []
    async for e in loop_mod.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))

    stopped = [e for e in events if e["type"] == "stopped"]
    assert len(stopped) == 1
    assert stopped[0]["parked"] is True
    assert "question parked" in stopped[0]["reason"]


@pytest.mark.asyncio
async def test_drain_settles_a_parked_batch_as_drained(monkeypatch):
    """#1295: a scheduled run that parks a question mid-batch EXECUTED
    (real work happened before the ask) - the arrival events retire
    like a success, NOT the refusal posture (pending + uncharged retry).
    The inbox holds the question until the answer's resume event."""
    from backend.db.database import get_agent
    from backend.tests.test_scheduler import queue_event

    agent_row = await _agent_for_conv(
        await create_conversation("1295 drainpark"))
    event = await queue_event(agent_row)

    async def park_run(cid, prompt, workspace, **kw):
        yield json.dumps({"type": "stopped", "parked": True,
                          "reason": "question parked"})

    monkeypatch.setattr(loop_mod, "run_agent", park_run)
    await scheduler_mod.drain_agent(agent_row["id"])

    rows = await get_agent_events(agent_row["id"])
    by_id = {r["id"]: r for r in rows}
    assert by_id[event["id"]]["state"] == "drained", (
        "a parked batch retires like a success - the refusal posture "
        "(pending, uncharged) would let the next scan re-run the batch "
        "the inbox is already holding"
    )
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok", (
        "a park is not a failure - no failure toast"
    )
    # #1298 review: the parked branch settles the run bookkeeping
    # BEFORE its return - last_finished_at must be stamped like the
    # refused branch's, so a stream failure after the park frame can
    # never leave the row stuck on "running" (the startup roll-forward
    # would turn that crash leftover into an error with no requeue).
    assert row["last_finished_at"], (
        "the parked settlement records that the run ended"
    )


@pytest.mark.asyncio
async def test_drain_refusal_posture_unchanged_for_bare_stop(monkeypatch):
    """#1295 (guard): a bare cooperative stop (no "parked" flag) keeps
    its #1261 refusal posture - the events stay pending and the claim
    bump is returned uncharged."""
    from backend.tests.test_scheduler import queue_event

    agent_row = await _agent_for_conv(
        await create_conversation("1295 barestop"))
    event = await queue_event(agent_row)

    async def bare_stop(cid, prompt, workspace, **kw):
        yield json.dumps({"type": "stopped", "reason": "cancelled by user"})

    monkeypatch.setattr(loop_mod, "run_agent", bare_stop)
    await scheduler_mod.drain_agent(agent_row["id"])

    rows = await get_agent_events(agent_row["id"])
    by_id = {r["id"]: r for r in rows}
    assert by_id[event["id"]]["state"] == "pending", (
        "a bare stop never executed the batch - the refusal posture holds"
    )
    assert by_id[event["id"]]["attempts"] == 0, (
        "a refusal is not an attempt"
    )


@pytest.mark.asyncio
async def test_parked_batch_keeps_the_unhandled_later_events(monkeypatch):
    """#1298 review (Major): a park guarantees only ONE question's
    continuation. In a multi-event batch only the OLDEST arrival (the
    parked question's origin) retires 'drained'; the events after it
    were never handled (the run ended at the ask) and stay pending
    behind the spent-budget retry horizon - a new manual press
    re-admits them, no automatic scan double-runs them."""
    from backend.db.database import get_agent
    from backend.tests.test_scheduler import queue_event

    agent_row = await _agent_for_conv(
        await create_conversation("1295 parkbatch"))
    first = await queue_event(agent_row, payload="event one")
    second = await queue_event(agent_row, payload="event two")

    async def park_run(cid, prompt, workspace, **kw):
        yield json.dumps({"type": "stopped", "parked": True,
                          "reason": "question parked"})

    monkeypatch.setattr(loop_mod, "run_agent", park_run)
    await scheduler_mod.drain_agent(agent_row["id"])

    rows = await get_agent_events(agent_row["id"])
    by_id = {r["id"]: r for r in rows}
    assert by_id[first["id"]]["state"] == "drained", (
        "the parked question's origin retires like a success"
    )
    assert by_id[second["id"]]["state"] == "pending", (
        "the unhandled later event is NOT retired - the run ended "
        "before it was handled"
    )
    assert by_id[second["id"]]["retry_after"], (
        "the kept event sits behind the spent-budget retry horizon"
    )


@pytest.mark.asyncio
async def test_post_park_stream_error_settles_the_run_record(monkeypatch):
    """#1298 review (Minor): the park frame lands, THEN the stream
    fails. The settlement must not depend on the failure: the batch
    still retires (the park is the outcome) and the run record still
    settles 'ok' - never a row stuck on "running" (the startup
    roll-forward would turn that crash leftover into an error with no
    requeue)."""
    from backend.db.database import get_agent
    from backend.tests.test_scheduler import queue_event

    agent_row = await _agent_for_conv(
        await create_conversation("1295 parkfail"))
    event = await queue_event(agent_row)

    async def park_then_fail(cid, prompt, workspace, **kw):
        yield json.dumps({"type": "stopped", "parked": True,
                          "reason": "question parked"})
        raise RuntimeError("stream died after the park frame")

    monkeypatch.setattr(loop_mod, "run_agent", park_then_fail)
    await scheduler_mod.drain_agent(agent_row["id"])

    rows = await get_agent_events(agent_row["id"])
    by_id = {r["id"]: r for r in rows}
    assert by_id[event["id"]]["state"] == "drained", (
        "the park frame already settled the batch - a later stream "
        "error cannot retire it again"
    )
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok", (
        "the run record settles ok - a post-park stream failure must "
        "not strand the row on running"
    )
    assert row["last_finished_at"], "the run end is recorded"


@pytest.mark.asyncio
async def test_parked_batch_refunds_the_kept_arrivals_claim_charge(monkeypatch):
    """#1298 review round 2 (Major): the kept arrivals were UNHANDLED -
    the run ended at the ask - so the park must NOT spend their budget.
    Repeated parks used to increment every kept arrival's `attempts`
    until it hit the cap, where the startup reconciliation dead-letters
    it and manual renewal (which clears the retry gates but not
    `attempts`) cannot bring it back. Each park now returns the claim
    charge (the refusal branch's refund shape)."""
    from backend.agent import config as cfgmod
    from backend.db.database import add_agent_event, get_pending_events
    from backend.tests.test_scheduler import queue_event

    saved = cfgmod.load_config()
    cfgmod.save_config({"access_mode": "ask"})
    try:
        agent_row = await _agent_for_conv(
            await create_conversation("1295 parkrefund"))
        first = await queue_event(agent_row, payload="event one")
        second = await queue_event(agent_row, payload="event two")

        async def park_run(cid, prompt, workspace, **kw):
            yield json.dumps({"type": "stopped", "parked": True,
                              "reason": "question parked"})

        monkeypatch.setattr(loop_mod, "run_agent", park_run)
        # THREE parks at the oldest arrival: each drain re-admits the
        # kept event (its refund keeps it under the cap).
        for _ in range(3):
            await scheduler_mod.drain_agent(agent_row["id"])

        rows = await get_agent_events(agent_row["id"])
        by_id = {r["id"]: r for r in rows}
        assert by_id[first["id"]]["state"] == "drained"
        assert by_id[second["id"]]["state"] == "pending", (
            "the kept arrival survives three parks"
        )
        assert by_id[second["id"]]["attempts"] == 0, (
            "the claim charge is refunded - the park never reached it"
        )
        # The startup reconciliation would dead-letter a pending row AT
        # the cap: the refund keeps it clear, forever re-admittable.
        assert by_id[second["id"]]["attempts"] < 3
    finally:
        cfgmod.save_config(saved)


@pytest.mark.asyncio
async def test_parked_oneshot_batch_keeps_the_manual_only_gate(monkeypatch):
    """#1298 review round 2 (Minor): a one-shot arrival retained behind
    a park carries the NON-EXPILING manual_required gate - the same
    shape the one-shot failure path uses. The 1440-minute retry_after
    alone would let the AUTOMATIC scan re-admit the spent grant once
    the horizon passed; the gate never expires, and a manual press
    (clear_events_retry_park) re-admits it."""
    from backend.agent import config as cfgmod
    from backend.db.database import (
        add_agent_event,
        clear_events_retry_park,
        get_pending_events,
    )

    saved = cfgmod.load_config()
    cfgmod.save_config({"access_mode": "ask"})
    try:
        cid = await create_conversation("1295 parkoneshot")
        agent_row = await _agent_for_conv(cid, enabled=False)
        first = await add_agent_event(
            "run_now_oneshot",
            f"run_now_oneshot:{agent_row['id']}:a1",
            agent_row["id"], "fire")
        second = await add_agent_event(
            "run_now_oneshot",
            f"run_now_oneshot:{agent_row['id']}:a2",
            agent_row["id"], "fire")

        async def park_run(cid_, prompt, workspace, **kw):
            yield json.dumps({"type": "stopped", "parked": True,
                              "reason": "question parked"})

        monkeypatch.setattr(loop_mod, "run_agent", park_run)
        await scheduler_mod.drain_agent(agent_row["id"])

        rows = await get_agent_events(agent_row["id"])
        by_id = {r["id"]: r for r in rows}
        assert by_id[first["id"]]["state"] == "drained"
        kept = by_id[second["id"]]
        assert kept["state"] == "pending"
        assert kept["manual_required"] == 1, (
            "a spent one-shot grant never becomes an unattended retry"
        )
        assert kept["retry_after"], "the horizon is still written"
        assert kept["attempts"] == 0, "the claim charge is refunded"

        # The automatic scan NEVER re-admits it, whatever the horizon
        # says - the gate does not expire.
        assert not [e for e in await get_pending_events(
            agent_row["id"], 3, True) if e["id"] == second["id"]]

        # A manual press re-arms it: the gate clears, the automatic
        # scan selects it again.
        await clear_events_retry_park(agent_row["id"], oneshot_only=True)
        assert [e for e in await get_pending_events(
            agent_row["id"], 3, True) if e["id"] == second["id"]]
    finally:
        cfgmod.save_config(saved)


@pytest.mark.asyncio
async def test_mixed_parked_batch_gates_retained_oneshots_per_event(monkeypatch):
    """#1295 review (CodeRabbit round 8): a MIXED batch (regular +
    one-shot arrivals) parks with one_shot_batch False, so the batch-
    shape flag alone would gate NOTHING. The retained one-shot arrival
    must still carry the non-expiring manual_required gate: a pause
    landing after the claim must never let its 1440-minute horizon
    expire into an unattended retry, and a manual rearm re-admits it."""
    from backend.agent import config as cfgmod
    from backend.db.database import (
        add_agent_event,
        clear_events_retry_park,
        get_agent_events,
        get_pending_events,
    )
    from backend.tests.test_scheduler import queue_event

    saved = cfgmod.load_config()
    cfgmod.save_config({"access_mode": "ask"})
    try:
        cid = await create_conversation("1295 mixedpark")
        agent_row = await _agent_for_conv(cid)
        # Oldest arrival is the regular event: the batch shape is
        # mixed (one_shot_batch False). The one-shot arrival is kept.
        first = await queue_event(agent_row, payload="event one")
        oneshot_row = await add_agent_event(
            "run_now_oneshot",
            f"run_now_oneshot:{agent_row['id']}:m1",
            agent_row["id"], "fire")

        async def park_run(cid_, prompt, workspace, **kw):
            yield json.dumps({"type": "stopped", "parked": True,
                              "reason": "question parked"})

        monkeypatch.setattr(loop_mod, "run_agent", park_run)
        await scheduler_mod.drain_agent(agent_row["id"])

        rows = await get_agent_events(agent_row["id"])
        by_id = {r["id"]: r for r in rows}
        assert by_id[first["id"]]["state"] == "drained", (
            "the parked question's origin (oldest arrival) retires"
        )
        kept = by_id[oneshot_row["id"]]
        assert kept["state"] == "pending", "the kept arrival is not retired"
        assert kept["manual_required"] == 1, (
            "a retained one-shot grant is gated per event even in a "
            "MIXED batch - no unattended retry when the horizon passes"
        )
        assert kept["retry_after"], "the horizon is still written"
        assert kept["attempts"] == 0, "the claim charge is refunded"

        # The regular kept arrivals are NOT gated: a manual drain
        # (no oneshot filter) re-admits them, the horizon governs.
        # (This batch's only kept arrival is the one-shot, so the
        # gating assertion above is the per-event check.)

        # Round 9 (CodeRabbit): age the horizon into the PAST before
        # the scan assertion. A fresh 1440-minute retry_after has not
        # expired, so the un-gated scan would exclude the row anyway -
        # the assertion must prove the GATE excludes it, not the
        # unexpired horizon.
        from backend.db.database import open_db

        async with open_db() as db:
            await db.execute(
                "UPDATE agent_events SET retry_after = "
                "datetime('now', '-1 minute') WHERE id = ?",
                (oneshot_row["id"],),
            )
            await db.commit()

        # The automatic one-shot scan NEVER re-admits it, whatever the
        # horizon says - the gate does not expire. (With the horizon
        # now past due, only the manual_required gate can still
        # exclude it.)
        assert not [e for e in await get_pending_events(
            agent_row["id"], 3, True) if e["id"] == oneshot_row["id"]]

        # A manual one-shot rearm re-admits it: clear_events_retry_park
        # clears both the gate and the horizon, and the aged row is
        # selectable again.
        await clear_events_retry_park(agent_row["id"], oneshot_only=True)
        assert [e for e in await get_pending_events(
            agent_row["id"], 3, True) if e["id"] == oneshot_row["id"]]
    finally:
        cfgmod.save_config(saved)


# ---------------------------------------------------------------------------
# #1296: the replay context is bounded by the parked run's identity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_park_row_stamps_the_context_cutoff(_clean_park):
    """#1296 AC 1: the park stamps the conversation's max message id at
    park time on the row (context_cutoff_message_id)."""
    from backend.db.database import add_message

    cid = await create_conversation("1296 stamp")
    await add_message(cid, "user", "first")
    await add_message(cid, "assistant", "second")
    row_id = await loop_mod._park_question_row(cid, "q1", {"question": "Q?"})
    row = await get_parked_question(cid, "q1")
    msgs = await scheduler_mod._parked_run_context(cid, row)
    assert row["context_cutoff_message_id"] is not None
    # The stamp is the max messages.id at park time: a fresh message
    # after the park must NOT move it.
    await add_message(cid, "user", "after the park")
    row2 = await get_parked_question(cid, "q1")
    assert row2["context_cutoff_message_id"] == row["context_cutoff_message_id"]
    assert row_id is not None


@pytest.mark.asyncio
async def test_answer_replay_excludes_post_park_messages(
        fake_model, _clean_park, tmp_path):
    """#1296 AC 2/4: two runs on one conversation - run A parks, run B
    appends messages; the answer path's replayed context excludes run
    B's messages (the parked run's OWN messages only, #1263 ruling 2)."""
    from backend.db.database import add_message

    cid = await create_conversation("1296 boundary")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])
    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "parked"
    cutoff = row["context_cutoff_message_id"]
    assert cutoff is not None

    # Run B fires and completes AFTER the park: its messages land with
    # ids above the cutoff.
    await add_message(cid, "user", "run B question")
    await add_message(cid, "assistant", "run B answer")

    # The answer path's replayed context is bounded by the stamp.
    context = await scheduler_mod._parked_run_context(cid, row)
    assert "run B question" not in context
    assert "run B answer" not in context

    # The full answer path (endpoint -> resume event) carries the same
    # bound: the payload never contains run B's messages.
    r = await _answer_via_endpoint(cid, "q1", "the answer")
    assert r.status_code == 200, r.text
    events = await get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert "run B question" not in resume[0]["payload"]
    assert "run B answer" not in resume[0]["payload"]


@pytest.mark.asyncio
async def test_unstamped_row_falls_back_to_unbounded_tail(_clean_park):
    """#1296 AC 3: a row without a stamp (written before #1296, or a
    failed boundary read) never crashes - the replay falls back to the
    current unbounded tail."""
    from backend.db.database import add_message

    cid = await create_conversation("1296 fallback")
    await add_message(cid, "user", "old message")
    row_id = await loop_mod._park_question_row(cid, "q1", {"question": "Q?"})
    # Simulate a pre-#1296 row: drop the stamp.
    from backend.db.database import open_db
    async with open_db() as db:
        await db.execute(
            "UPDATE parked_questions SET context_cutoff_message_id = NULL"
            " WHERE id = ?", (row_id,))
        await db.commit()
    await add_message(cid, "user", "later message")
    row = await get_parked_question(cid, "q1")
    assert row["context_cutoff_message_id"] is None
    context = await scheduler_mod._parked_run_context(cid, row)
    # Unbounded tail: BOTH messages replay (no crash, no bound).
    assert "old message" in context
    assert "later message" in context


@pytest.mark.asyncio
async def test_snapshot_commit_remaps_the_parked_cutoff(
        fake_model, _clean_park, tmp_path):
    """#1299 review round (CodeRabbit, #1296 finding): a remote turn
    appends messages with `turn-N` string ids; the snapshot commit's id
    reallocation used to orphan the parked cutoff stamp, and the
    answer-time filter dropped the whole original context. The commit
    now remaps the stamp in its transaction: the replay keeps the
    parked run's own messages and excludes the remote turn's."""
    from backend.db.database import (
        _revision_token,
        acquire_remote_edit_lease,
        add_message,
        commit_remote_conversation,
        get_conversation,
        get_messages,
    )

    cid = await create_conversation("1299 remap")
    await add_message(cid, "user", "parked original one")
    await add_message(cid, "assistant", "parked original two")
    row_id = await loop_mod._park_question_row(cid, "q1", {"question": "Q?"})
    row = await get_parked_question(cid, "q1")
    cutoff = row["context_cutoff_message_id"]
    assert cutoff is not None
    assert cutoff == max((m["id"] for m in await get_messages(cid)), default=0)

    # A remote snapshot: the originals carry their ACTUAL host ids (the
    # remote runner retains the host rows verbatim), and the remote turn's
    # new message carries a `turn-N` string id (the reallocation trigger).
    existing = await get_messages(cid)
    conv = await get_conversation(cid)
    lease = await acquire_remote_edit_lease(
        cid, _revision_token(conv["remote_revision_counter"]), "holder")
    result = await commit_remote_conversation(
        cid, lease_token=lease["lease_token"], revision=lease["revision"],
        commit_id="c-1299", conversation={"title": "remote"},
        messages=[
            {"id": m["id"], "role": m["role"], "content": m["content"]}
            for m in existing
        ] + [{"id": "turn-2", "role": "user", "content": "remote turn text"}])
    assert result["ok"]

    row2 = await get_parked_question(cid, "q1")
    msgs = await get_messages(cid)
    by_content = {m["content"]: m["id"] for m in msgs}
    assert "parked original one" in by_content
    # The invariant the fix guarantees: the stamp points at the anchor
    # row's post-commit id, so the answer-time bound never orphans the
    # original context (whatever the allocator happened to hand out -
    # the remap and the insert share one transaction, so a coincidentally
    # equal id is fine too).
    assert row2["context_cutoff_message_id"] == by_content["parked original two"]

    # The answer-time context: originals in, the remote turn's message out.
    context = await scheduler_mod._parked_run_context(cid, row2)
    assert "parked original one" in context
    assert "parked original two" in context
    assert "remote turn text" not in context


@pytest.mark.asyncio
async def test_snapshot_commit_missing_anchor_rebuilds_a_safe_boundary(
        fake_model, _clean_park, tmp_path):
    """#1299 review round 2 (CodeRabbit): a snapshot that reallocated ids
    (a `turn-N` string id present) but OMITS the parked cutoff's anchor
    rows must rebuild a SAFE boundary in the same transaction - never a
    NULL stamp. A NULL drops the answer-time filter and lets the
    post-park snapshot messages (the remote turn's own output) ride into
    the resumed run's context. With no pre-park row surviving, the
    boundary is 0: the parked context is gone and the replay is EMPTY
    (the question + answer still resume the run); post-park messages are
    excluded."""
    from backend.db.database import (
        _revision_token,
        acquire_remote_edit_lease,
        add_message,
        commit_remote_conversation,
        get_conversation,
        get_messages,
    )

    cid = await create_conversation("1299 missing anchor")
    await add_message(cid, "user", "parked original one")
    await add_message(cid, "assistant", "parked original two")
    row_id = await loop_mod._park_question_row(cid, "q1", {"question": "Q?"})
    row = await get_parked_question(cid, "q1")
    cutoff = row["context_cutoff_message_id"]
    assert cutoff is not None
    assert cutoff == max((m["id"] for m in await get_messages(cid)), default=0)

    # The snapshot omits BOTH anchor rows and carries only the remote
    # turn's message (the `turn-N` string id triggers the reallocation).
    conv = await get_conversation(cid)
    lease = await acquire_remote_edit_lease(
        cid, _revision_token(conv["remote_revision_counter"]), "holder")
    result = await commit_remote_conversation(
        cid, lease_token=lease["lease_token"], revision=lease["revision"],
        commit_id="c-1299-missing", conversation={"title": "remote"},
        messages=[{"id": "turn-9", "role": "user", "content": "remote turn text"}])
    assert result["ok"]

    row2 = await get_parked_question(cid, "q1")
    assert row2["context_cutoff_message_id"] == 0, (
        "missing-anchor reallocation must rebuild the boundary to 0, "
        "not NULL (a NULL admits post-park messages into the replay)")

    # The answer-time context: EMPTY - no pre-park row survived, so the
    # parked context is gone; the post-park message is excluded.
    context = await scheduler_mod._parked_run_context(cid, row2)
    assert "remote turn text" not in context, (
        "post-park message rode into the replayed parked context")
    assert "parked original" not in context


@pytest.mark.asyncio
async def test_snapshot_commit_missing_anchor_bounds_at_surviving_prepark(
        fake_model, _clean_park, tmp_path):
    """#1299 review round 2 (CodeRabbit): when a missing-anchor snapshot
    still carries SOME pre-park rows (their original ids <= the old
    cutoff), the rebuilt boundary is the highest surviving pre-park id:
    the replay keeps exactly those rows and excludes the post-park
    message."""
    from backend.db.database import (
        _revision_token,
        acquire_remote_edit_lease,
        add_message,
        commit_remote_conversation,
        get_conversation,
        get_messages,
    )

    cid = await create_conversation("1299 missing anchor, partial survive")
    await add_message(cid, "user", "parked original one")
    await add_message(cid, "assistant", "parked original two")
    row_id = await loop_mod._park_question_row(cid, "q1", {"question": "Q?"})
    row = await get_parked_question(cid, "q1")
    old_cutoff = row["context_cutoff_message_id"]
    msgs = await get_messages(cid)
    first_id = msgs[0]["id"]

    # The snapshot drops the ANCHOR row (the cutoff's row) but keeps the
    # FIRST pre-park row (its integer id is a snapshot key <= the cutoff)
    # and appends the remote turn's `turn-N` message (reallocation).
    conv = await get_conversation(cid)
    lease = await acquire_remote_edit_lease(
        cid, _revision_token(conv["remote_revision_counter"]), "holder")
    result = await commit_remote_conversation(
        cid, lease_token=lease["lease_token"], revision=lease["revision"],
        commit_id="c-1299-partial", conversation={"title": "remote"},
        messages=[
            {"id": first_id, "role": "user", "content": "parked original one"},
            {"id": "turn-9", "role": "user", "content": "remote turn text"},
        ])
    assert result["ok"]

    row2 = await get_parked_question(cid, "q1")
    after = await get_messages(cid)
    by_content = {m["content"]: m["id"] for m in after}
    # The rebuilt boundary points at the surviving pre-park row's id -
    # NOT NULL (unbounded), NOT the stale old cutoff.
    assert row2["context_cutoff_message_id"] == by_content["parked original one"]
    assert row2["context_cutoff_message_id"] != old_cutoff or by_content["parked original one"] == old_cutoff

    context = await scheduler_mod._parked_run_context(cid, row2)
    assert "parked original one" in context
    assert "remote turn text" not in context, (
        "post-park message rode into the replayed parked context")


@pytest.mark.asyncio
async def test_snapshot_commit_refuses_a_reordered_snapshot_with_a_stamp(
        fake_model, _clean_park, tmp_path):
    """#1299 review round 3 (CodeRabbit): the reallocation hands out ids
    in SNAPSHOT order, so a reordered snapshot places a post-park row
    BELOW a pre-park row and the rebuilt boundary admits it into the
    resumed run's replay. While a stamp exists the commit REFUSES the
    misordered shape (snapshot_message_order) instead of corrupting the
    boundary; a conversation without a stamp accepts any order, and the
    runner's append shape stays legal with a stamp."""
    from backend.db.database import (
        RemoteProtocolError,
        _revision_token,
        acquire_remote_edit_lease,
        add_message,
        commit_remote_conversation,
        get_conversation,
        get_messages,
        get_parked_question,
    )

    cid = await create_conversation("1299 reordered snapshot")
    await add_message(cid, "user", "parked original one")
    await add_message(cid, "assistant", "parked original two")
    await loop_mod._park_question_row(cid, "q1", {"question": "Q?"})
    row = await get_parked_question(cid, "q1")
    old_cutoff = row["context_cutoff_message_id"]
    assert old_cutoff is not None

    # The bot's exact shape: the post-park `turn-9` message positioned
    # BEFORE the retained row. Refused, with the stamp untouched.
    conv = await get_conversation(cid)
    lease = await acquire_remote_edit_lease(
        cid, _revision_token(conv["remote_revision_counter"]), "holder")
    with pytest.raises(RemoteProtocolError) as excInfo:
        await commit_remote_conversation(
            cid, lease_token=lease["lease_token"],
            revision=lease["revision"],
            commit_id="c-1299-reordered", conversation={"title": "remote"},
            messages=[
                {"id": "turn-9", "role": "user", "content": "remote turn text"},
                {"id": 1, "role": "user", "content": "parked original one"},
            ])
    assert excInfo.value.code == "snapshot_message_order"

    row2 = await get_parked_question(cid, "q1")
    assert row2["context_cutoff_message_id"] == old_cutoff, (
        "a refused commit must not touch the parked cutoff stamp")

    # A conversation WITHOUT a stamp: the same shape commits untouched -
    # the guard only protects stamps that exist.
    cid2 = await create_conversation("1299 no stamp")
    conv2 = await get_conversation(cid2)
    lease2 = await acquire_remote_edit_lease(
        cid2, _revision_token(conv2["remote_revision_counter"]), "holder")
    result = await commit_remote_conversation(
        cid2, lease_token=lease2["lease_token"],
        revision=lease2["revision"],
        commit_id="c-1299-unstamped", conversation={"title": "remote"},
        messages=[
            {"id": "turn-9", "role": "user", "content": "remote turn text"},
            {"id": 1, "role": "user", "content": "plain message"},
        ])
    assert result["ok"]

    # The append shape stays legal WITH a stamp: retained rows in order,
    # then the turn-N append (the normal remote-runner snapshot).
    cid3 = await create_conversation("1299 append shape legal")
    await add_message(cid3, "user", "parked original one")
    await add_message(cid3, "assistant", "parked original two")
    await loop_mod._park_question_row(cid3, "q1", {"question": "Q?"})
    conv3 = await get_conversation(cid3)
    lease3 = await acquire_remote_edit_lease(
        cid3, _revision_token(conv3["remote_revision_counter"]), "holder")
    result3 = await commit_remote_conversation(
        cid3, lease_token=lease3["lease_token"],
        revision=lease3["revision"],
        commit_id="c-1299-append", conversation={"title": "remote"},
        messages=[
            {"id": 1, "role": "user", "content": "parked original one"},
            {"id": 2, "role": "assistant", "content": "parked original two"},
            {"id": "turn-9", "role": "user", "content": "remote turn text"},
        ])
    assert result3["ok"]
    row3 = await get_parked_question(cid3, "q1")
    by_content = {m["content"]: m["id"] for m in await get_messages(cid3)}
    assert row3["context_cutoff_message_id"] == by_content["parked original two"]
    context3 = await scheduler_mod._parked_run_context(cid3, row3)
    assert "parked original one" in context3
    assert "remote turn text" not in context3

@pytest.mark.asyncio
async def test_snapshot_commit_refuses_an_idless_message_with_a_stamp(
        fake_model, _clean_park, tmp_path):
    """#1299 review round 4 (CodeRabbit): an ID-less message is a
    post-park row by definition - the allocator hands it a FRESH host
    id, so it can never be a retained pre-park row. With a stamped
    cutoff the order guard treats it as post-park and REFUSES it
    positioned before a pre-park row: otherwise `[{id: None}, {id: 1}]`
    with cutoff 2 reallocates to ids 3 and 4, the rebuilt boundary
    (4) admits the post-park ID-less message into the resumed run's
    replay. A conversation WITHOUT a stamp still accepts ID-less rows
    (nothing to preserve)."""
    from backend.db.database import (
        RemoteProtocolError,
        _revision_token,
        acquire_remote_edit_lease,
        add_message,
        commit_remote_conversation,
        get_conversation,
        get_messages,
        get_parked_question,
        release_remote_edit_lease,
    )

    cid = await create_conversation("1299 idless with stamp")
    await add_message(cid, "user", "parked original one")
    await add_message(cid, "assistant", "parked original two")
    await loop_mod._park_question_row(cid, "q1", {"question": "Q?"})
    row = await get_parked_question(cid, "q1")
    old_cutoff = row["context_cutoff_message_id"]
    assert old_cutoff is not None
    assert old_cutoff == max(m["id"] for m in await get_messages(cid))

    existing = await get_messages(cid)
    conv = await get_conversation(cid)
    lease = await acquire_remote_edit_lease(
        cid, _revision_token(conv["remote_revision_counter"]), "holder")
    # The bot's exact shape: an ID-less message BEFORE the pre-park row.
    with pytest.raises(RemoteProtocolError) as excInfo:
        await commit_remote_conversation(
            cid, lease_token=lease["lease_token"],
            revision=lease["revision"],
            commit_id="c-1299-idless", conversation={"title": "remote"},
            messages=[
                {"id": None, "role": "user", "content": "post-park idless"},
                {"id": existing[1]["id"], "role": "user",
                 "content": "parked original one"},
            ])
    assert excInfo.value.code == "snapshot_message_order"

    row2 = await get_parked_question(cid, "q1")
    assert row2["context_cutoff_message_id"] == old_cutoff, (
        "a refused commit must not touch the parked cutoff stamp")

    # The append shape stays legal WITH a stamp: the ID-less row lands
    # AFTER the pre-park rows (the normal append order). The refused
    # commit rolled its transaction back, but the lease was acquired in
    # its own earlier transaction and survives - release it, then
    # re-acquire for the second commit.
    await release_remote_edit_lease(cid, lease["lease_token"])
    conv_fresh = await get_conversation(cid)
    lease_fresh = await acquire_remote_edit_lease(
        cid, _revision_token(conv_fresh["remote_revision_counter"]), "holder")
    result = await commit_remote_conversation(
        cid, lease_token=lease_fresh["lease_token"],
        revision=_revision_token(conv_fresh["remote_revision_counter"]),
        commit_id="c-1299-idless-append", conversation={"title": "remote"},
        messages=[
            {"id": 1, "role": "user", "content": "parked original one"},
            {"id": 2, "role": "assistant", "content": "parked original two"},
            {"id": None, "role": "user", "content": "appended idless"},
        ])
    assert result["ok"]
    row3 = await get_parked_question(cid, "q1")
    by_content = {m["content"]: m["id"] for m in await get_messages(cid)}
    assert row3["context_cutoff_message_id"] == by_content["parked original two"]
    context3 = await scheduler_mod._parked_run_context(cid, row3)
    assert "parked original one" in context3
    assert "appended idless" not in context3, (
        "post-park ID-less message rode into the replayed parked context")

    # A conversation WITHOUT a stamp: ID-less rows commit untouched.
    cid2 = await create_conversation("1299 idless unstamped")
    conv2 = await get_conversation(cid2)
    lease2 = await acquire_remote_edit_lease(
        cid2, _revision_token(conv2["remote_revision_counter"]), "holder")
    result2 = await commit_remote_conversation(
        cid2, lease_token=lease2["lease_token"],
        revision=lease2["revision"],
        commit_id="c-1299-idless-unstamped", conversation={"title": "remote"},
        messages=[
            {"id": None, "role": "user", "content": "plain idless"},
            {"id": 1, "role": "user", "content": "plain message"},
        ])
    assert result2["ok"]


# ---------------------------------------------------------------------------
# #1316: the park-registration window - the presentation lane's grace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_park_keeps_its_registration_through_the_window(
        fake_model, _clean_park, tmp_path):
    """#1316: the park's run-end no longer drops the answer registration
    instantly - the tape-snapshot hydration serves the card only while
    the hydration record stands, and a client whose present-frame
    recovery read lands after the run's end must still see it. The
    registration survives the run's end until the window lapses."""
    cid = await create_conversation("1316 window")
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _e in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    # The run ended mid-question; the durable row is parked.
    rows = await get_parked_questions(cid)
    assert len(rows) == 1
    assert rows[0]["status"] == "parked"
    # The registration window is armed for the conversation. The key
    # rides the caller's own key type (run_agent normalizes to int).
    assert int(cid) in loop_mod._park_registration_windows
    # The snapshot still serves the card through the window.
    snap = scheduler_mod.tape_snapshot(cid)
    assert snap["pending_question"] is not None
    assert snap["pending_question"]["call_id"] == "q1"


@pytest.mark.asyncio
async def test_release_window_keeps_a_still_parked_registration(_clean_park):
    """#1316: the run's lifecycle finally releases the window; a row
    that is STILL `parked` is a real parked question - the release
    re-arms the window and the registration keeps serving the
    presentation lane (the timer's expiry drop owns the eventual
    cleanup)."""
    cid = await create_conversation("1316 release")
    row_id = await loop_mod._park_question_row(cid, "q1", {"question": "Which?"})
    assert row_id is not None
    # The registration the defer keeps is the one _wait_answer/_ask_user
    # made - mirror it here (the park row alone carries no registration).
    loop_mod._pending_answers[f"{cid}:q1"] = asyncio.get_running_loop().create_future()
    loop_mod._pending_answer_owners[f"{cid}:q1"] = None
    loop_mod.note_pending_question(cid, "q1", {"question": "Which?"}, None)
    pq = loop_mod._ParkedQuestion(cid, "q1", row_id)
    loop_mod._defer_park_registration_drop(pq)
    assert int(cid) in loop_mod._park_registration_windows
    assert loop_mod.pending_question_snapshot(cid) is not None

    await loop_mod._release_park_registration_window(cid)
    # Still parked: the window stands (re-armed), the registration stays.
    assert int(cid) in loop_mod._park_registration_windows
    assert loop_mod.pending_question_snapshot(cid) is not None


@pytest.mark.asyncio
async def test_release_window_drops_a_cancelled_registration(
        _clean_park):
    """#1316 mirror: with the row settled to `cancelled`, the release
    drops the registration NOW - nothing left to present."""
    cid = await create_conversation("1316 cancel")
    row_id = await loop_mod._park_question_row(cid, "q1", {"question": "Which?"})
    assert row_id is not None
    loop_mod._pending_answers[f"{cid}:q1"] = asyncio.get_running_loop().create_future()
    loop_mod._pending_answer_owners[f"{cid}:q1"] = None
    loop_mod.note_pending_question(cid, "q1", {"question": "Which?"}, None)
    pq = loop_mod._ParkedQuestion(cid, "q1", row_id)
    loop_mod._defer_park_registration_drop(pq)

    from backend.db.database import settle_parked_question
    await settle_parked_question(row_id, "cancelled")

    await loop_mod._release_park_registration_window(cid)
    assert int(cid) not in loop_mod._park_registration_windows
    assert loop_mod.pending_question_snapshot(cid) is None
