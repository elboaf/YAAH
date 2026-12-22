"""#1205 (epic #1196, ADR-0036 decision 5) - park semantics, end to end.

Acceptance criteria pinned here:

  1. A parked ask_user / access-mode (tool-approval) gate survives a
     client disconnect: the pending-answer future is held, the driver
     task stays alive, the claim stays held - there is NO timeout kill
     and no teardown on subscriber loss (since #1201/#1203 the run has
     no HTTP owner at all; the driver consumes the generator).
  2. The answer endpoint delivers on reconnect and the parked run
     resumes to completion (task done, claim released, transcript and
     tape settled).
  3. Step-budget expiry records the park in the #1056 shape via the
     step-budget end path (placeholder result row + system marker,
     futures cleaned, NO double record with run_agent's finally
     _drain_in_flight); an UNPARKED budget exhaustion stays
     byte-identical (no new rows, error message unchanged).

Shape: the runs are REAL run_agent turns with a scripted model at the
model_client seam (the test_ask_user_roundtrip / test_issue_1056
pattern), driven by the REAL start_server_run driver where the client
contract matters. "Disconnect" is the loss of every hub subscriber
(hub_mod.reset - the exact state a client walk-away leaves: the run has
no attached consumer to cancel). "Reconnect" reads the real tape
snapshot (the /api/agents/tape body) plus a fresh hub cursor. Answers
ride the real resolve_answer / the real POST /answer endpoint.
"""

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import hub as hub_mod
from backend.agent import loop as loop_mod
from backend.agent import scheduler as scheduler_mod
from backend.db.database import create_conversation, get_messages
from backend.main import app


class FakeStream:
    """Async iterator over preset model events (same shape as the
    test_issue_1056 / test_ask_user_roundtrip fixtures)."""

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
    """Drop park/claim/driver/tape/hub state around every test (the
    registries #1205 touches are process-global module state)."""
    def _clear():
        loop_mod._pending_answers.clear()
        loop_mod._pending_answer_owners.clear()
        loop_mod._pending_question_args.clear()
        loop_mod._remote_pending_answers.clear()
        loop_mod._running_convs.clear()
        loop_mod._server_runs.clear()
        loop_mod._run_loops.clear()
        loop_mod._handoff_custody.clear()
        hub_mod.reset()
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers.clear()

    _clear()
    yield
    # Cancel any driver the test leaked BEFORE clearing (a parked driver
    # would otherwise strand the claim past this fixture).
    for entry in list(loop_mod._server_runs.values()):
        task = entry.get("task")
        if task is not None and not task.done():
            task.cancel()
    _clear()


def _ask_call(call_id: str = "q1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "ask_user",
            "arguments": json.dumps({
                "question": "How to test?",
                "options": [{"label": "VM harness"}, {"label": "Myself"}],
            }),
        },
    }


def _bash_call(call_id: str = "b1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "bash",
            "arguments": json.dumps({"command": "echo hi"}),
        },
    }


async def _wait_parked(cid: int, call_id: str, timeout: float = 5.0) -> None:
    """Wait until the run has registered its pending-answer future."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if f"{cid}:{call_id}" in loop_mod._pending_answers:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("run never registered the park")


async def _answer_via_endpoint(cid: int, call_id: str, answer: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as client:
        r = await client.post(
            f"/api/conversations/{cid}/answer",
            json={"call_id": call_id, "answer": answer},
        )
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# 1+2+4. ask_user flavor: park -> disconnect -> reconnect -> answer -> done.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_park_survives_disconnect_answer_on_reconnect_completes(
        fake_model, _clean_park, tmp_path):
    """#1263 park shape: the run ENDS mid-question (the durable row is
    the truth), the row survives a total subscriber loss, and the answer
    on reconnect settles it through the dual-path endpoint. A plain chat
    has no inbox, so the answer records without a resume event."""
    from backend.db.database import get_parked_question, get_parked_questions

    cid = await create_conversation("1205 park repro")
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path)))
    assert isinstance(task, asyncio.Task), task
    await asyncio.wait_for(task, timeout=10)

    # --- AC1: the run ended mid-question; the durable row stands and
    # the snapshot hydrates the card from it.
    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"
    snap = scheduler_mod.tape_snapshot(cid)
    assert snap["running"] is False
    assert cid not in loop_mod._running_convs

    # --- disconnect: every subscriber gone. Nothing may touch the row.
    hub_mod.reset()
    for _ in range(10):
        await asyncio.sleep(0.01)
        assert task.done()
    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"

    # --- reconnect: the tape endpoint hydrates the card from the
    # durable row (the async hydration the endpoint runs).
    snap = await scheduler_mod.hydrate_parked_question(
        scheduler_mod.tape_snapshot(cid), cid)
    assert snap["pending_question"] is not None
    assert snap["pending_question"]["call_id"] == "q1"

    # --- AC2: the answer endpoint delivers; the row settles (dual-path,
    # no live future). The run already ended - nothing resumes for a
    # plain chat.
    await _answer_via_endpoint(cid, "q1", "VM harness")
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"

    # settled: question retired, snapshot truthful.
    assert loop_mod.pending_question_snapshot(cid) is None
    rows = await get_parked_questions(cid)
    assert rows[0]["status"] == "answered"
    # transcript: the question is durable; NO interruption/park rows fired
    # (an answered park is a normal roundtrip, not a teardown).
    messages = await get_messages(cid)
    assert not any("park expired" in (r["content"] or "") for r in messages)


# ---------------------------------------------------------------------------
# 1+2. approval-gate (access-mode) flavor: same cycle, pending_gate lane.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_gate_park_survives_disconnect_approve_completes(
        fake_model, _clean_park, tmp_path):
    from backend.agent import config as cfgmod

    cfgmod.save_config({"access_mode": "ask"})
    cid = await create_conversation("1205 gate repro")
    fake_model.append([
        {"type": "content", "text": "Running a shell command."},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "finish"},
    ])
    fake_model.append([
        {"type": "content", "text": "Echoed it."},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path)))
    assert isinstance(task, asyncio.Task), task
    await _wait_parked(cid, "b1")

    # the gate parks through the SAME future machinery; the snapshot
    # hydrates it on its OWN field (the question lane never serves an
    # approval record, #1229 round 16).
    snap = scheduler_mod.tape_snapshot(cid)
    assert snap["running"] is True
    assert snap["pending_question"] is None
    assert snap["pending_gate"] is not None
    assert snap["pending_gate"]["call_id"] == "b1"

    # disconnect: subscribers gone; the gate hold is untouched.
    hub_mod.reset()
    for _ in range(10):
        await asyncio.sleep(0.01)
        assert not task.done(), "the gated run died with its clients"
    assert not loop_mod._pending_answers[f"{cid}:b1"].done()

    # reconnect + approve through the answer endpoint.
    snap = scheduler_mod.tape_snapshot(cid)
    assert snap["pending_gate"]["call_id"] == "b1"
    await _answer_via_endpoint(cid, "b1", loop_mod._APPROVE)
    await asyncio.wait_for(task, timeout=10)

    assert cid not in loop_mod._running_convs
    assert loop_mod.pending_gate_record(cid) is None
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert any("hi" in (r["content"] or "") for r in tool_rows)
    assistant = "\n".join(r["content"] or "" for r in rows
                          if r["role"] == "assistant")
    assert "Echoed it." in assistant


# ---------------------------------------------------------------------------
# 3. budget expiry with a held park: #1056-shaped rows via the end path.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_budget_expiry_records_the_park_1056_style(
        fake_model, _clean_park, tmp_path):
    from backend.agent import config as cfgmod

    cfgmod.save_config({"max_steps": 2})
    cid = await create_conversation("1205 budget park")

    # Arrange: a pending-answer future + hydration record held with NO
    # client (the shape a torn-down predecessor leaks - _wait_answer's
    # finally never ran for it), plus the #1056 in-flight tracking the
    # real ask_user seam would have left. Then a real turn whose budget
    # exhausts unattended: the end path must sweep the park.
    fut = asyncio.get_running_loop().create_future()
    loop_mod._pending_answers[f"{cid}:q1"] = fut
    loop_mod.note_pending_question(cid, "q1", {"question": "Which?"})
    loop_mod._track_tool_start(cid, {"call_id": "q1", "name": "ask_user"})

    # Each scripted step ends in a harmless TOOL call so the step is
    # CONSUMED (a content-only response terminates the turn as the final
    # answer and the budget tail never fires); with max_steps=2 and two
    # tool steps the exhaustion tail genuinely runs.
    fake_model.append([
        {"type": "content", "text": "a"},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "finish"},
    ])
    fake_model.append([
        {"type": "content", "text": "b"},
        {"type": "tool_calls", "tool_calls": [_bash_call("b2")]},
        {"type": "finish"},
    ])

    events = []
    async for e in loop_mod.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))

    # the run ends with the budget error as today, now carrying the park
    # note (R2: existing error-frame vocabulary, no new frame type).
    errors = [e for e in events if e["type"] == "error"]
    assert len(errors) == 1
    assert "Step budget (2) exhausted" in errors[0]["message"]
    assert "Parked question" in errors[0]["message"]

    rows = await get_messages(cid)
    # (#1056 shape) one placeholder result row for the abandoned call.
    placeholders = [r for r in rows if r["role"] == "tool"
                    and "park expired" in (r["content"] or "")]
    assert len(placeholders) == 1, [r["content"] for r in rows]
    parsed = json.loads(placeholders[0]["content"])
    assert parsed["answer"] is None
    # one system marker describing the park.
    markers = [r for r in rows if r["role"] == "system"
               and "parked question" in (r["content"] or "")]
    assert len(markers) == 1
    # the budget tail's own "turn failed" row still fires, once.
    failed = [r for r in rows if r["role"] == "system"
              and (r["content"] or "").startswith("turn failed:")]
    assert len(failed) == 1
    # NO double record: the finally's drain found nothing (the sweep
    # untracked the call), so no "turn interrupted" row exists.
    assert not any("turn interrupted" in (r["content"] or "")
                   for r in rows)
    # registries cleaned: no leaked future, hydration, or tracking.
    assert fut.cancelled()
    assert f"{cid}:q1" not in loop_mod._pending_answers
    assert loop_mod.pending_question_snapshot(cid) is None
    assert cid not in loop_mod._in_flight_tools


@pytest.mark.asyncio
async def test_budget_park_sweeps_stale_local_while_remote_wait_shares_id(
        fake_model, _clean_park, tmp_path):
    """#1205 review round 1 (CodeRabbit): a stale LOCAL future and a live
    remote-owned wait may share the conversation's numeric id. The sweep
    must close the local park (per-call ownership) while leaving the
    remote wait - and its _remote_pending_answers pair - untouched."""
    from backend.agent import config as cfgmod

    cfgmod.save_config({"max_steps": 2})
    cid = await create_conversation("1205 remote collision")

    # Arrange: a STALE LOCAL park (owner recorded as None) plus a live
    # remote-owned wait under the same numeric conversation id.
    fut = asyncio.get_running_loop().create_future()
    loop_mod._pending_answers[f"{cid}:qLocal"] = fut
    loop_mod._pending_answer_owners[f"{cid}:qLocal"] = None
    loop_mod.note_pending_question(cid, "qLocal", {"question": "Which?"})
    loop_mod._track_tool_start(cid, {"call_id": "qLocal", "name": "ask_user"})

    remote_fut = asyncio.get_running_loop().create_future()
    loop_mod._pending_answers[f"{cid}:qRemote"] = remote_fut
    loop_mod._pending_answer_owners[f"{cid}:qRemote"] = "owner-abc"
    loop_mod._remote_pending_answers.add(("owner-abc", str(cid)))

    # Same tool-consuming scripting as the parked case: with max_steps=2
    # the exhaustion tail genuinely runs.
    fake_model.append([
        {"type": "content", "text": "a"},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "finish"},
    ])
    fake_model.append([
        {"type": "content", "text": "b"},
        {"type": "tool_calls", "tool_calls": [_bash_call("b2")]},
        {"type": "finish"},
    ])

    events = []
    async for e in loop_mod.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))

    # the local park IS recorded: error-frame park note + #1056 rows.
    errors = [e for e in events if e["type"] == "error"]
    assert len(errors) == 1
    assert "Step budget (2) exhausted" in errors[0]["message"]
    assert "Parked question" in errors[0]["message"]
    rows = await get_messages(cid)
    placeholders = [r for r in rows if r["role"] == "tool"
                    and "park expired" in (r["content"] or "")]
    assert len(placeholders) == 1, [r["content"] for r in rows]
    markers = [r for r in rows if r["role"] == "system"
               and "parked question" in (r["content"] or "")]
    assert len(markers) == 1
    # the local future was swept (cancelled + unregistered).
    assert fut.cancelled()
    assert f"{cid}:qLocal" not in loop_mod._pending_answers

    # the remote wait is UNTOUCHED: future held, pair still registered,
    # and no park row was recorded for it.
    assert f"{cid}:qRemote" in loop_mod._pending_answers
    assert not remote_fut.done() and not remote_fut.cancelled()
    assert ("owner-abc", str(cid)) in loop_mod._remote_pending_answers
    remote_fut.cancel()  # test-local teardown; _clean_park clears the rest


@pytest.mark.asyncio
async def test_unparked_budget_exhaustion_is_byte_identical(
        fake_model, _clean_park, tmp_path):
    from backend.agent import config as cfgmod

    cfgmod.save_config({"max_steps": 2})
    cid = await create_conversation("1205 budget plain")
    # Same tool-consuming scripting as the parked case, so the
    # exhaustion tail genuinely fires here too (content-only steps would
    # terminate the turn as a final answer).
    fake_model.append([
        {"type": "content", "text": "a"},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "finish"},
    ])
    fake_model.append([
        {"type": "content", "text": "b"},
        {"type": "tool_calls", "tool_calls": [_bash_call("b2")]},
        {"type": "finish"},
    ])

    events = []
    async for e in loop_mod.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))

    errors = [e for e in events if e["type"] == "error"]
    assert len(errors) == 1
    # byte-identical to today: the budget message verbatim, no park note.
    assert errors[0]["message"] == loop_mod._step_budget_message(2)

    rows = await get_messages(cid)
    assert not any("park expired" in (r["content"] or "") for r in rows)
    assert not any("parked question" in (r["content"] or "") for r in rows)
    failed = [r for r in rows if r["role"] == "system"
              and (r["content"] or "").startswith("turn failed:")]
    assert len(failed) == 1


# ---------------------------------------------------------------------------
# 4. regression guard: losing every subscriber never kills a parked run.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parked_run_survives_total_subscriber_loss(
        fake_model, _clean_park, tmp_path):
    """#1263 park shape: a run that ends mid-question with EVERY
    subscriber gone still settles cleanly - the driver task completes,
    the claim releases, the durable row stands, and the answer settles
    it. Subscriber loss never kills or corrupts the park."""
    from backend.db.database import get_parked_question, get_parked_questions

    cid = await create_conversation("1205 detach guard")
    fake_model.append([
        {"type": "content", "text": "Waiting on you."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path)))

    # Every subscriber gone (the #1201 shape: the run has no HTTP owner;
    # the driver consumes the generator and owes nothing to any client).
    hub_mod.reset()
    await asyncio.wait_for(task, timeout=10)

    # The driver task completed cleanly, the claim released, the durable
    # row stands. (The registry entry is retired by the driver's own
    # teardown once the run ends - the old live-park shape kept it alive;
    # the park shape retires it with the run.)
    assert task.done()
    assert cid not in loop_mod._running_convs
    rows = await get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"

    # The answer settles the row (dual-path; nothing leaks into the next
    # test).
    assert await loop_mod.resolve_answer(cid, "q1", "Myself") is True
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert cid not in loop_mod._running_convs