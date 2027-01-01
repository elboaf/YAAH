"""Issue #1342: the spend dial - a per-run token budget the agent works
inside (park-and-report at 80%, hard stop at 100%).

Acceptance criteria pinned here (the issue's test list):

  1. 80% park at boundary: a run with a ceiling that crosses 80% parks at
     a step boundary with a budget note naming spent tokens; it never
     aborts a running tool call.
  2. 100% no-call refusal: a run at or past its ceiling makes no further
     model calls and parks with a budget-exhausted reason; the refusal
     is not an access-mode denial.
  3. The three answer paths: 'continue' re-arms with a fresh ceiling and
     the run resumes; 'wrap up' produces exactly one summarizing call and
     an end; 'kill' ends without a call.
  4. Restart persistence: the counter survives (the column is the durable
     record; a fresh run reads it back).
  5. Unset-ceiling no-op: a run with no ceiling behaves exactly as today
     (no counter writes, no parks).
  6. Estimated flag: a usage-less provider marks the run estimated.
  7. A scheduled fire stores its ceiling with the fire definition, and
     every fire of that schedule carries it.

Shape: real run_agent turns with a scripted model at the model_client
seam (the test_issue_1205 pattern), answers through the real
resolve_answer / POST /answer path.
"""

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import hub as hub_mod
from backend.agent import loop as loop_mod
from backend.agent import scheduler as scheduler_mod
from backend.db.database import (
    create_conversation,
    get_conversation_meta,
    get_messages,
    update_conversation,
)
from backend.main import app


class FakeStream:
    """Async iterator over preset model events (the #1205 fixture shape)."""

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
    calls: list[list] = []

    async def fake_chat(messages, tools=None, stream=True):
        calls.append(list(messages))
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop_mod.model_client, "chat", fake_chat)
    return scripts, calls


def _no_verifier(monkeypatch) -> None:
    """The post-turn completion verifier is a real billed model call
    (#844, default on): every scripted turn here would otherwise pay one
    extra fake call. Off for the dial's own accounting - the verifier
    path's dial hookup is pinned separately below."""
    # loop.py imported load_config BY NAME (from ... import): patch the
    # name in loop_mod's own namespace, not the config module's.
    from backend.agent import config as cfg_mod
    monkeypatch.setattr(
        loop_mod, "load_config",
        lambda: {**cfg_mod.DEFAULTS, "completion_verifier": False},
    )


@pytest.fixture
def _clean_park():
    """Drop park/claim/driver/tape/hub state around every test (the
    registries #1342 touches are process-global module state)."""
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
    for entry in list(loop_mod._server_runs.values()):
        task = entry.get("task")
        if task is not None and not task.done():
            task.cancel()
    _clear()


def _usage(prompt: int, completion: int) -> dict:
    return {"prompt_tokens": prompt, "completion_tokens": completion}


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
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if f"{cid}:{call_id}" in loop_mod._pending_answers:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("run never registered the park")


async def _answer_via_endpoint(cid: int, call_id: str, answer: str) -> None:
    # The real endpoint path (the #1205 shape): the owner loop is this
    # test's loop, so the marshal resolves same-loop inline.
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8765") as client:
        r = await client.post(
            f"/api/conversations/{cid}/answer",
            json={"call_id": call_id, "answer": answer},
        )
    assert r.status_code == 200, r.text


async def _set_ceiling(cid: int, ceiling: int, spent: int = 0) -> None:
    await update_conversation(
        cid, touch_updated_at=False, token_ceiling=ceiling
    )
    if spent:
        from backend.db.database import add_conversation_tokens
        await add_conversation_tokens(cid, spent)


# ---------------------------------------------------------------------------
# 1. 80% park at a step boundary, with the budget note.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_80pct_parks_at_boundary_with_budget_note(
        fake_model, _clean_park, tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    scripts, calls = fake_model
    cid = await create_conversation("1342 park repro")
    await _set_ceiling(cid, 1000)
    # Step 1 spends 850 (85%): over the 80% mark. The park must land at
    # the STEP boundary - after this call settled, before the next one.
    scripts.append([
        {"type": "content", "text": "Working."},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "usage", "usage": _usage(800, 50)},
        {"type": "finish"},
    ])
    # Step 2 (only reached if the run continues past the park): finish.
    scripts.append([
        {"type": "content", "text": "Done."},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    assert isinstance(task, asyncio.Task), task
    await _wait_parked(cid, loop_mod.SPEND_PARK_CALL_ID)

    # The park is held; the card carries the spent state.
    snap = scheduler_mod.tape_snapshot(cid)
    assert snap["running"] is True
    pq = snap["pending_question"]
    assert pq is not None
    assert pq["call_id"] == loop_mod.SPEND_PARK_CALL_ID
    assert "850" in pq["args"].get("question", "")
    assert "1000" in pq["args"].get("question", "")
    labels = [o["label"] for o in pq["args"].get("options", [])]
    assert labels == ["continue", "wrap up", "kill"]

    # Answer 'kill': the run ends WITHOUT another model call.
    await _answer_via_endpoint(cid, loop_mod.SPEND_PARK_CALL_ID, "kill")
    await asyncio.wait_for(task, timeout=10)
    assert len(calls) == 1, "kill must not start another model call"

    # The park's rows are in the transcript (#1056 shape): the card's
    # result row + the system marker naming spent/ceiling.
    msgs = await get_messages(cid)
    texts = [m["content"] or "" for m in msgs]
    assert any("Spend budget reached" in t and "850" in t for t in texts)
    # The card's result row: a tool row whose tool_calls carry the park
    # call id (the #1056 shape - the answer rides in the JSON content).
    assert any(
        m.get("role") == "tool"
        and loop_mod.SPEND_PARK_CALL_ID in json.dumps(m.get("tool_calls") or [])
        for m in msgs
    )


# ---------------------------------------------------------------------------
# 2. 100% no-call refusal + hard park (not an access-mode denial).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_100pct_refuses_next_call_and_parks_hard(
        fake_model, _clean_park, tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    scripts, calls = fake_model
    cid = await create_conversation("1342 hard repro")
    # Seed the counter AT the ceiling before the run starts: the first
    # boundary check must refuse the call and park hard.
    await _set_ceiling(cid, 1000, spent=1000)
    scripts.append([
        {"type": "content", "text": "Should never run."},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    await _wait_parked(cid, loop_mod.SPEND_PARK_CALL_ID)

    snap = scheduler_mod.tape_snapshot(cid)
    pq = snap["pending_question"]
    assert pq is not None
    # The hard card offers no 'continue' (the ceiling refuses it) and
    # carries the exhausted state.
    labels = [o["label"] for o in pq["args"].get("options", [])]
    assert labels == ["wrap up", "kill"]
    assert pq["args"].get("hard") is True
    # The hydration question names the spent figure; the exhausted
    # wording rides the card's note_pending_question record.
    assert "1000" in pq["args"].get("question", "")
    rec = loop_mod.pending_question_snapshot(cid)
    assert rec is not None
    assert "exhausted" in rec["args"].get("question", "").lower()

    # 'kill' ends without any model call: the refusal is loop-local and
    # the scripted call never dispatched.
    await _answer_via_endpoint(cid, loop_mod.SPEND_PARK_CALL_ID, "kill")
    await asyncio.wait_for(task, timeout=10)
    assert len(calls) == 0, "a run at its ceiling must make no model call"

    # The refusal is NOT an access-mode denial: no gate frame anywhere.
    tape = scheduler_mod.tape_snapshot(cid)
    assert tape.get("pending_gate") is None


# ---------------------------------------------------------------------------
# 3. The three answer paths: continue / wrap up / kill.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_answer_continue_rearms_fresh_ceiling(
        fake_model, _clean_park, tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    scripts, calls = fake_model
    cid = await create_conversation("1342 continue repro")
    await _set_ceiling(cid, 1000)
    scripts.append([
        {"type": "content", "text": "Part one."},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "usage", "usage": _usage(800, 50)},
        {"type": "finish"},
    ])
    scripts.append([
        {"type": "content", "text": "Part two."},
        {"type": "usage", "usage": _usage(10, 5)},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    await _wait_parked(cid, loop_mod.SPEND_PARK_CALL_ID)
    fut = loop_mod._pending_answers[f"{cid}:{loop_mod.SPEND_PARK_CALL_ID}"]
    fut.set_result("continue")
    await asyncio.wait_for(task, timeout=10)

    # The run resumed: a second model call happened and the turn ended.
    assert len(calls) == 2
    meta = await get_conversation_meta(cid)
    assert meta["token_ceiling"] == 1000
    # The DB keeps the CUMULATIVE record (850 from the parked call + 15
    # from the resumed call); the dial's live box restarted at the re-arm.
    assert meta["tokens_spent"] == 865


@pytest.mark.asyncio
async def test_answer_wrap_up_allows_exactly_one_call_then_ends(
        fake_model, _clean_park, tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    scripts, calls = fake_model
    cid = await create_conversation("1342 wrapup repro")
    await _set_ceiling(cid, 1000)
    scripts.append([
        {"type": "content", "text": "Part one."},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "usage", "usage": _usage(800, 50)},
        {"type": "finish"},
    ])
    # The wrap-up summarizing call - the ONE call allowed past the mark.
    scripts.append([
        {"type": "content", "text": "Wrapping up."},
        {"type": "usage", "usage": _usage(5, 5)},
        {"type": "finish"},
    ])
    # A THIRD script must never be consumed: exactly one wrap-up call.
    scripts.append([
        {"type": "content", "text": "MUST NOT RUN."},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    await _wait_parked(cid, loop_mod.SPEND_PARK_CALL_ID)
    await _answer_via_endpoint(cid, loop_mod.SPEND_PARK_CALL_ID, "wrap up")
    await asyncio.wait_for(task, timeout=10)

    assert len(calls) == 2, "wrap up allows exactly ONE call past the mark"


@pytest.mark.asyncio
async def test_answer_kill_ends_without_a_call(
        fake_model, _clean_park, tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    scripts, calls = fake_model
    cid = await create_conversation("1342 kill repro")
    await _set_ceiling(cid, 1000)
    scripts.append([
        {"type": "content", "text": "Part one."},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "usage", "usage": _usage(800, 50)},
        {"type": "finish"},
    ])
    scripts.append([
        {"type": "content", "text": "MUST NOT RUN."},
        {"type": "finish"},
    ])

    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    await _wait_parked(cid, loop_mod.SPEND_PARK_CALL_ID)
    await _answer_via_endpoint(cid, loop_mod.SPEND_PARK_CALL_ID, "kill")
    await asyncio.wait_for(task, timeout=10)
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 4. Restart persistence of the counter.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_counter_persists_across_runs(fake_model, _clean_park, tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    scripts, calls = fake_model
    cid = await create_conversation("1342 persist repro")
    await _set_ceiling(cid, 1000)
    scripts.append([
        {"type": "content", "text": "First run."},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "usage", "usage": _usage(800, 50)},
        {"type": "finish"},
    ])
    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    await _wait_parked(cid, loop_mod.SPEND_PARK_CALL_ID)
    await _answer_via_endpoint(cid, loop_mod.SPEND_PARK_CALL_ID, "kill")
    await asyncio.wait_for(task, timeout=10)

    # A "restart": a fresh run reads the persisted counter - the spend
    # record survives (the row is the durable spent record).
    meta = await get_conversation_meta(cid)
    # The parked call's 850 tokens are the persisted record (the run was
    # killed at the park - the resumed-call figure only exists in the
    # continue test's run).
    assert meta["tokens_spent"] == 850
    assert meta["token_ceiling"] == 1000

    # The second run starts already over 80%: it parks before its first
    # call, naming the persisted spent figure.
    scripts.append([
        {"type": "content", "text": "Should not run."},
        {"type": "finish"},
    ])
    task2 = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "again", str(tmp_path), policy="autonomous"))
    await _wait_parked(cid, loop_mod.SPEND_PARK_CALL_ID)
    snap = scheduler_mod.tape_snapshot(cid)
    assert "850" in snap["pending_question"]["args"].get("question", "")
    await _answer_via_endpoint(cid, loop_mod.SPEND_PARK_CALL_ID, "kill")
    await asyncio.wait_for(task2, timeout=10)
    assert len(calls) == 1, "the second run parks before its first call"


# ---------------------------------------------------------------------------
# 5. Unset ceiling: byte-identical no-op.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unset_ceiling_is_a_noop(fake_model, _clean_park, tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    scripts, calls = fake_model
    cid = await create_conversation("1342 unset repro")
    # No ceiling set. Spend heavily - nothing may park or count. The
    # tool step's follow-up call is the loop's natural shape; both run.
    scripts.append([
        {"type": "content", "text": "Working."},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "usage", "usage": _usage(9000, 500)},
        {"type": "finish"},
    ])
    scripts.append([
        {"type": "content", "text": "Done."},
        {"type": "usage", "usage": _usage(100, 10)},
        {"type": "finish"},
    ])
    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    await asyncio.wait_for(task, timeout=10)

    assert len(calls) == 2
    meta = await get_conversation_meta(cid)
    assert meta["token_ceiling"] is None
    assert meta["tokens_spent"] is None
    # No park was ever registered.
    assert not [k for k in loop_mod._pending_answers
                if k.endswith(":" + loop_mod.SPEND_PARK_CALL_ID)]


# ---------------------------------------------------------------------------
# 6. Estimated flag on a usage-less provider.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_usage_less_call_marks_estimated(fake_model, _clean_park,
                                               tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    scripts, calls = fake_model
    cid = await create_conversation("1342 estimate repro")
    await _set_ceiling(cid, 100000)
    # No usage event at all: the counter takes the calibrated estimate
    # and the row carries the estimated flag.
    scripts.append([
        {"type": "content", "text": "Working."},
        {"type": "tool_calls", "tool_calls": [_bash_call("b1")]},
        {"type": "finish"},
    ])
    task = loop_mod.start_server_run(
        cid, loop_mod.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    await asyncio.wait_for(task, timeout=10)

    meta = await get_conversation_meta(cid)
    assert meta["tokens_estimated"] == 1
    assert (meta["tokens_spent"] or 0) > 0, (
        "a usage-less call must add the calibrated estimate, never a "
        "silent zero")


# ---------------------------------------------------------------------------
# 7. The fire definition stores the ceiling; every fire carries it.
# ---------------------------------------------------------------------------


def test_fire_stores_ceiling_with_definition():
    """The agents table carries the ceiling column and the API accepts
    it; the create/update paths write it (the durable fire definition)."""
    import sqlite3

    from fastapi.testclient import TestClient

    from backend.db import database as dbmod

    with TestClient(app) as client:
        r = client.post("/api/agents", json={
            "name": "dial fire",
            "prompt": "sweep",
            "schedule_type": "interval",
            "schedule_spec": {"minutes": 60},
            "token_ceiling": 200000,
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["token_ceiling"] == 200000
        agent_id = body["id"]

        # Negative ceilings are rejected at set time: a fire cannot be
        # born dead.
        r2 = client.post("/api/agents", json={
            "name": "dead fire",
            "prompt": "sweep",
            "schedule_type": "interval",
            "schedule_spec": {"minutes": 60},
            "token_ceiling": -5,
        })
        assert r2.status_code == 400, r2.text

        # The column is durable in the table (every fire of the schedule
        # reads it).
        conn = sqlite3.connect(dbmod.DB_PATH)
        try:
            cols = {row[1] for row in
                    conn.execute("PRAGMA table_info(agents)")}
            row = conn.execute(
                "SELECT token_ceiling FROM agents WHERE id = ?",
                (agent_id,),
            ).fetchone()
        finally:
            conn.close()
        assert "token_ceiling" in cols
        assert row[0] == 200000


@pytest.mark.asyncio
async def test_fire_applies_ceiling_to_pinned_chat(
        fake_model, _clean_park, tmp_path, monkeypatch):
    _no_verifier(monkeypatch)
    _no_verifier(monkeypatch)
    """_run_and_settle applies the fire's ceiling to the pinned chat
    before the run - the dial reads the chat row, so the fire carries
    the definition's ceiling."""
    scripts, calls = fake_model
    cid = await create_conversation("1342 fire carry")
    from backend.agent import scheduler as sched_mod

    # A fire with a ceiling on a chat that has none: the apply lands.
    await sched_mod._run_and_settle(
        "agent-x", cid, "sweep", str(tmp_path), "", "",
        token_ceiling=500,
    )
    meta = await get_conversation_meta(cid)
    assert meta["token_ceiling"] == 500