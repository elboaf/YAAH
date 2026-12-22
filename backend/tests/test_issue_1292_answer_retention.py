"""Answer-text retention on the parked row (#1292, split out of PR #1288).

The `parked_questions` schema (#1263 settled decision 7) had no answer
column: when a parked row flipped to `answered`, only `answered_at` and
the resume-event id were stamped, and the answer text lived only inside
the resume event's prompt payload. #1292 adds the `answer` column and
stamps it on the settle flip - the durable row is then the record of
question AND answer.

Pinned here:

  1. db-level: settle_parked_question(answer=...) stamps the text on an
     `answered` flip; a `cancelled` flip leaves it NULL; the old
     positional call shape still works.
  2. endpoint-level: an answer through the real answer endpoint lands
     the typed text on the row (agent path - resume event enqueued).
  3. review round (CodeRabbit): the fresh SCHEMA itself creates the
     answer column (the missing comma made SQLite swallow it into
     origin_source_id's declared type), and the row is CLAIMED before
     the resume event is produced - a concurrent answer loses the
     claim and its text never lands beside the winner's event payload.
"""
import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import hub as hub_mod
from backend.agent import loop as loop_mod
from backend.agent import scheduler as scheduler_mod
from backend.db import database as dbmod
from backend.db.database import (
    create_conversation,
    get_parked_question,
)
from backend.main import app

from backend.tests.test_issue_1263_parked_questions import (
    _agent_for_conv,
    _answer_via_endpoint,
    _ask_call,
    fake_model,
    _clean_park,
)


@pytest.fixture(autouse=True)
def _reuse_park_fixtures():
    """The 1263 fixture module's fixtures are re-exported above; this
    marker keeps pytest's plugin resolution happy for the shared
    _clean_park autouse chain."""


@pytest.mark.asyncio
async def test_settle_stamps_answer_text_on_answered_flip():
    cid = await create_conversation("1292 retention")
    row = await dbmod.add_parked_question(
        cid, None, "q1", '{"question": "How?"}')
    assert row["answer"] is None

    ok = await dbmod.settle_parked_question(
        row["id"], "answered", resume_event_id=123, answer="Myself")
    assert ok is True
    settled = await get_parked_question(cid, "q1")
    assert settled["status"] == "answered"
    assert settled["answer"] == "Myself"
    assert settled["resume_event_id"] == 123


@pytest.mark.asyncio
async def test_cancel_flip_leaves_answer_null():
    cid = await create_conversation("1292 cancel")
    row = await dbmod.add_parked_question(
        cid, None, "q2", '{"question": "How?"}')
    ok = await dbmod.settle_parked_question(row["id"], "cancelled")
    assert ok is True
    settled = await get_parked_question(cid, "q2")
    assert settled["status"] == "cancelled"
    assert settled["answer"] is None


@pytest.mark.asyncio
async def test_answer_endpoint_lands_text_on_the_row(fake_model, _clean_park, tmp_path):
    """The real endpoint path (agent-backed conversation): the typed
    answer is durably on the row after the flip, not only inside the
    resume event's payload."""
    cid = await create_conversation("1292 endpoint")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    rows = await dbmod.get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"
    assert rows[0]["answer"] is None

    r = await _answer_via_endpoint(cid, "q1", "Myself")
    assert r.status_code == 200, r.text

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "Myself"
    assert agent_row["id"] is not None


@pytest.mark.asyncio
async def test_fresh_schema_creates_the_answer_column():
    """Review round (CodeRabbit): SCHEMA itself must create `answer` as
    its own column. The comma-less origin_source_id declaration made
    SQLite swallow `answer TEXT` into origin_source_id's declared type;
    the boot migration masked it, but the fresh schema is wrong."""
    import aiosqlite

    import backend.db.database as database

    async with aiosqlite.connect(":memory:") as db:
        await db.executescript(database.SCHEMA)
        cur = await db.execute("PRAGMA table_info(parked_questions)")
        cols = {r[1]: r[2] for r in await cur.fetchall()}
    assert cols.get("answer") == "TEXT"
    assert cols.get("origin_source_id") == "TEXT"


@pytest.mark.asyncio
async def test_claim_before_produce_keeps_row_and_event_consistent(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round (CodeRabbit): the row is claimed BEFORE the resume
    event is produced, so the retained answer text and the event
    payload always come from the SAME submission. A concurrent answer
    that arrives while the winner is producing its event loses the
    claim - it returns False and stamps nothing."""
    cid = await create_conversation("1292 race")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    rows = await dbmod.get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"
    row_id = rows[0]["id"]

    # Interleave: the winner claims the row, and only THEN the rival
    # answer arrives - it must lose the claim and never reach the
    # producer (no second event, no stamped text of its own).
    real_produce = scheduler_mod.produce_resume_event
    rival_fired = [False]

    async def _produce_then_rival(*args, **kwargs):
        if not rival_fired[0]:
            rival_fired[0] = True
            assert await loop_mod._answer_parked_row(cid, "q1", "RIVAL") is False
        return await real_produce(*args, **kwargs)

    monkeypatch.setattr(scheduler_mod, "produce_resume_event", _produce_then_rival)

    assert await loop_mod._answer_parked_row(cid, "q1", "WINNER") is True

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "WINNER"
    # The retained text agrees with the event the row points at.
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["id"] == row["resume_event_id"]
    assert "## Answer\nWINNER" in resume[0]["payload"]
    assert "RIVAL" not in resume[0]["payload"]


@pytest.mark.asyncio
async def test_claim_lost_to_concurrent_cancel_returns_false(
    fake_model, _clean_park, tmp_path
):
    """Review round (CodeRabbit): a cancellation that wins AFTER the
    read but BEFORE the claim makes the answer return False - the
    rival's text is never produced or stamped, and the cancelled row
    stays cancelled with a NULL answer."""
    cid = await create_conversation("1292 cancel-race")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    rows = await dbmod.get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"

    # Interleave: the answer path reads the still-parked row, and only
    # then a concurrent cancellation settles it - the claim loses.
    real_get = dbmod.get_parked_question
    interleaved = [False]

    async def _cancel_after_read(conversation_id, call_id):
        row = await real_get(conversation_id, call_id)
        if row is not None and not interleaved[0]:
            interleaved[0] = True
            assert await dbmod.settle_parked_question(row["id"], "cancelled") is True
        return row

    # Patch get_parked_question where _answer_parked_row imports it:
    # it imports from backend.db.database inside the function, so the
    # module attribute is the seam.
    import backend.db.database as db_pkg
    saved = db_pkg.get_parked_question
    db_pkg.get_parked_question = _cancel_after_read
    try:
        assert await loop_mod._answer_parked_row(cid, "q1", "late answer") is False
    finally:
        db_pkg.get_parked_question = saved

    assert interleaved[0] is True
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "cancelled"
    assert row["answer"] is None
    events = await dbmod.get_agent_events(agent_row["id"])
    assert not [e for e in events if e["source"] == "ask_answer"]


@pytest.mark.asyncio
async def test_claim_stamps_answer_and_recovery_reproduces_the_event(
    fake_model, _clean_park, tmp_path
):
    """Review round 2 (CodeRabbit): an interruption BETWEEN the claim
    commit and the settle flip leaves a stranded `claimed` row. The
    claim stamps the answer text in the SAME statement, so the boot
    recovery can re-produce the resume event from it and settle the
    row - the stranded park is no longer a dead end."""
    cid = await create_conversation("1292 stranded")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    rows = await dbmod.get_parked_questions(cid)
    assert len(rows) == 1 and rows[0]["status"] == "parked"
    row_id = rows[0]["id"]

    # Simulate the interruption: the claim lands WITH the answer text,
    # then the process dies before the settle flip (no event produced).
    claimed = await dbmod.claim_parked_row(row_id, answer="SURVIVOR")
    assert claimed is not None and claimed["answer"] == "SURVIVOR"
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "claimed" and row["answer"] == "SURVIVOR"
    events = await dbmod.get_agent_events(agent_row["id"])
    assert not [e for e in events if e["source"] == "ask_answer"]

    # The boot recovery re-produces the event from the stamped text.
    recovered = await loop_mod.recover_stranded_claims()
    assert recovered == 1

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "SURVIVOR"
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["id"] == row["resume_event_id"]
    assert "## Answer\nSURVIVOR" in resume[0]["payload"]

    # A second sweep is a no-op: the row is no longer claimed.
    assert await loop_mod.recover_stranded_claims() == 0


@pytest.mark.asyncio
async def test_cancel_after_claim_settles_the_claimed_row(
    fake_model, _clean_park
):
    """Review round 2 (CodeRabbit): a cancellation landing AFTER the
    claim retires the row.

    Review round 5 (CodeRabbit): the retirement path moved. The
    cancel sweep now reads the CURRENT row state and retires STILL-
    PARKED rows only - a claimed row's answer belongs to the claim
    path, and the plain cancelled settle no longer matches `claimed`
    rows at all (it would erase the claim-stamped answer). A cancel
    that lands mid-flight leaves the row claimed with its stamped
    text; the recovery sweep (boot or tick) re-drives it."""
    cid = await create_conversation("1292 cancel-claimed")
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", "/tmp"):
        pass

    rows = await dbmod.get_parked_questions(cid)
    assert rows[0]["status"] == "parked"
    assert await dbmod.claim_parked_row(rows[0]["id"], answer="x") is not None

    # The cancel sweep's settle loop, verbatim (round 5 shape): the
    # current-state read skips the claimed row - the sweep never
    # reaches it.
    for r in await dbmod.get_parked_questions(cid):
        fresh = await dbmod.get_parked_row_by_id(r["id"])
        if fresh is not None and fresh["status"] == "parked":
            assert await dbmod.settle_parked_question(r["id"], "cancelled") is True

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "claimed"
    assert row["answer"] == "x"
    # The recovery sweep re-drives the stranded claim.
    assert await loop_mod.recover_stranded_claims() == 1
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "x"
@pytest.mark.asyncio
async def test_interruption_after_claim_settles_without_stranding(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 2 (CodeRabbit): a cancellation that fires BETWEEN
    the claim and the settle flip does not strand the row.

    Review round 3 (CodeRabbit): the rival cancel is gated on the
    answer's OWN settle attempt - the previous shape gated on
    `answer == "RIVAL"` while the test submitted "ANSWER", so the
    cancel branch never ran and the assertions described a race that
    never happened.

    Review round 5 (CodeRabbit): the rival cancel no longer WINS the
    row - the cancelled settle matches still-parked rows only, so it
    matches nothing on a claimed row and the answer's settle lands:
    the row retires `answered` WITH the stamped text, and no recovery
    sweep is owed."""
    cid = await create_conversation("1292 interrupted")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    real_settle = dbmod.settle_parked_question
    fired = [False]

    async def _cancel_between_claim_and_settle(row_id, status, **kw):
        # The rival cancel races in at the answer's settle attempt -
        # the row is already `claimed`. Round 5: the cancelled settle
        # matches still-parked rows only, so the rival matches NOTHING
        # here; the answer's settle lands on the next line.
        if status == "answered" and not fired[0]:
            fired[0] = True
            assert await real_settle(row_id, "cancelled") is False
        return await real_settle(row_id, status, **kw)

    monkeypatch.setattr(dbmod, "settle_parked_question",
                        _cancel_between_claim_and_settle)

    # The answer path claims (stamping its text); the rival cancel
    # matches nothing on the claimed row, so the answer's settle wins.
    result = await loop_mod._answer_parked_row(cid, "q1", "ANSWER")
    assert fired[0] is True
    assert result is True

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "ANSWER"
    # No stranded claim: a later sweep has nothing to recover.
    assert await loop_mod.recover_stranded_claims() == 0


@pytest.mark.asyncio
async def test_cancel_between_claim_and_produce_never_resumes(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 3 (CodeRabbit): a cancellation that wins AFTER the
    claim but before/during event production must not resume the
    cancelled question. Two layers, pinned here:

      1. the answer's settle loses to the rival cancel (the row stays
         `cancelled`, its answer NULL), and
      2. the drain guard retires the produced `ask_answer` event `dead`
         - the cancelled row's payload never reaches a run.

    Review round 5 (CodeRabbit): the cancelled settle matches STILL-
    PARKED rows only, so the rival cancel must land BEFORE the claim -
    the answer's claim then loses (the row is no longer `parked`), no
    event is ever produced, and the drain guard retires nothing because
    there is no event. The never-resume guarantee holds by the claim
    guard now, not by a post-claim cancel flip."""
    cid = await create_conversation("1292 cancel-produce")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    rows = await dbmod.get_parked_questions(cid)
    assert rows[0]["status"] == "parked"
    row_id = rows[0]["id"]

    # Interleave: the rival cancel settles the row while it is still
    # `parked` (the round-5 cancel path), BEFORE the answer's claim -
    # pinned by wrapping the claim so the cancel lands at the claim's
    # gate. The claim then matches nothing.
    real_claim = dbmod.claim_parked_row
    real_settle = dbmod.settle_parked_question
    state = {"cancelled": False}

    async def _cancel_then_claim(row_id_, answer=None):
        if not state["cancelled"]:
            state["cancelled"] = True
            assert await real_settle(row_id_, "cancelled") is True
        return await real_claim(row_id_, answer=answer)

    monkeypatch.setattr(dbmod, "claim_parked_row", _cancel_then_claim)

    produced = [False]
    real_produce = scheduler_mod.produce_resume_event

    async def _track_produce(*args, **kwargs):
        produced[0] = True
        return await real_produce(*args, **kwargs)

    monkeypatch.setattr(scheduler_mod, "produce_resume_event",
                        _track_produce)

    assert await loop_mod._answer_parked_row(cid, "q1", "RIVAL-WINNER") is False
    assert state["cancelled"] is True
    assert produced[0] is False  # the claim lost: production never ran

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "cancelled"
    assert row["answer"] is None
    assert await loop_mod.recover_stranded_claims() == 0

    # No event was ever produced, so the drain has nothing to retire -
    # and even had one existed, the cancelled row's guard would retire
    # it `dead`. The cancelled row's payload never reaches a run.
    await scheduler_mod.drain_agent(agent_row["id"])
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert resume == []


@pytest.mark.asyncio
async def test_cancelled_answer_task_settles_the_claim_without_restart(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 3 (CodeRabbit): a cancellation of the answer task
    mid-flight (server stays running) must not strand the claim until
    a cancel sweep or boot recovery. The cleanup settles the row
    `answered` with the stamped text, and a later recovery sweep finds
    nothing."""
    cid = await create_conversation("1292 task-cancel")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    real_produce = scheduler_mod.produce_resume_event
    fired = [False]

    async def _produce_then_die(*args, **kwargs):
        if not fired[0]:
            fired[0] = True
            raise asyncio.CancelledError()
        return await real_produce(*args, **kwargs)

    monkeypatch.setattr(scheduler_mod, "produce_resume_event",
                        _produce_then_die)

    task = asyncio.create_task(
        loop_mod._answer_parked_row(cid, "q1", "SURVIVOR"))
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fired[0] is True
    row = await get_parked_question(cid, "q1")
    # Round 4 (CodeRabbit): the cleanup no longer settles `answered`
    # without an event - that shape is invisible to the boot recovery.
    # The row stays CLAIMED with the stamped answer, and the recovery
    # re-produces the resume event from it (the EVENT outcome is the
    # assertion, not only the row status).
    #
    # Round 5 (CodeRabbit): the cancelled answer task's own cleanup no
    # longer cancels the row at all - the claim-stamped answer is the
    # recoverable shape; the sweep (boot or tick) re-drives it.
    assert row["status"] == "claimed"
    assert row["answer"] == "SURVIVOR"
    assert row["resume_event_id"] is None
    assert row["id"] not in loop_mod._LIVE_ANSWER_ROWS
    assert await loop_mod.recover_stranded_claims() == 1
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "SURVIVOR"
    assert row["resume_event_id"] is not None
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["id"] == row["resume_event_id"]


@pytest.mark.asyncio
async def test_cancel_racing_drain_settle_preserves_the_answer(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 4 (CodeRabbit): a cancel can land AFTER the drain's
    guard re-read but BEFORE the answer's settlement.

    Review round 5 (CodeRabbit): the sweep is now CURRENT-STATE aware -
    a claimed row whose answer is mid-flight is SKIPPED, not cancelled
    and not preserved-by-sweep: the answer path owns the row, and the
    drained event proves the resume ran. The EVENT outcome - not only
    the row status - is asserted."""
    cid = await create_conversation("1292 cancel-races-drain")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]

    # The answer task claims the row (the answer is stamped) and
    # produces the resume event - the event is pending, the row claimed.
    assert await dbmod.claim_parked_row(row_id, answer="RACE-WINNER") is not None
    await scheduler_mod.produce_resume_event(
        agent_row["id"], cid, row_id, "q1", "RACE-WINNER")

    # The drain's guard re-reads the row (still `claimed`: the event is
    # kept), THEN the rival cancel lands - pinned by wrapping the guard
    # so the cancel sweeps exactly between the re-read and the run's
    # settlement.
    real_retire = scheduler_mod._retire_cancelled_resume_events

    async def _guard_then_cancel(claimed_events):
        kept, retired = await real_retire(claimed_events)
        loop_mod._schedule_parked_cancel(cid)
        return kept, retired

    monkeypatch.setattr(scheduler_mod, "_retire_cancelled_resume_events",
                        _guard_then_cancel)

    # The resumed run itself is stubbed (the drain's settlement is what
    # this test pins, not the model round-trip).
    async def _fake_run(cid_, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run)
    scheduler_mod._draining.clear()

    await scheduler_mod.drain_agent(agent_row["id"])

    # Let the scheduled cancel sweep run to completion.
    await asyncio.sleep(0.1)

    # Round 5 (CodeRabbit): the cancel sweep reads the CURRENT row state
    # - the row is `claimed`, the answer is mid-flight (the drain's own
    # run is executing right now), so the sweep SKIPS it. The answer is
    # never erased and the event is never retired: the row keeps its
    # stamped answer and the event stays pending for the run.
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "claimed"
    assert row["answer"] == "RACE-WINNER"

    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["state"] == "drained"
    assert "RACE-WINNER" in resume[0]["payload"]
    # The answer's own settlement path owns the row from here; the
    # drain's guard already proved the cancel cannot strand it.
    # Settle the row (the test claimed it directly, outside the answer
    # task) so the shared suite DB carries no stranded claim into the
    # next test's recovery assertions.
    assert await dbmod.settle_parked_row_answered(
        row_id, resume[0]["id"], "RACE-WINNER") is True


@pytest.mark.asyncio
async def test_task_cancel_before_production_leaves_recoverable_claim(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 4 (CodeRabbit): a cancellation BEFORE the event
    insertion must not settle the row `answered` without an event -
    that shape is invisible to the boot recovery (it selects `claimed`
    rows only). The row stays CLAIMED with the stamped answer, and the
    boot recovery re-produces the resume event and settles it. The EVENT
    outcome is asserted, not only the row status."""
    cid = await create_conversation("1292 task-cancel-pre-produce")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    real_produce = scheduler_mod.produce_resume_event
    fired = [False]

    async def _produce_then_die(*args, **kwargs):
        if not fired[0]:
            fired[0] = True
            raise asyncio.CancelledError()
        return await real_produce(*args, **kwargs)

    monkeypatch.setattr(scheduler_mod, "produce_resume_event",
                        _produce_then_die)

    task = asyncio.create_task(
        loop_mod._answer_parked_row(cid, "q1", "PRE-PRODUCE"))
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fired[0] is True
    row = await get_parked_question(cid, "q1")
    # The row is CLAIMED with the stamped answer - recoverable.
    assert row["status"] == "claimed"
    assert row["answer"] == "PRE-PRODUCE"
    assert row["resume_event_id"] is None

    # Boot recovery re-produces the event from the stamped text.
    assert await loop_mod.recover_stranded_claims() == 1
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "PRE-PRODUCE"
    assert row["resume_event_id"] is not None

    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["state"] == "pending"
    assert resume[0]["id"] == row["resume_event_id"]


@pytest.mark.asyncio
async def test_cancel_after_snapshot_read_skips_a_landed_claim(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 5 (CodeRabbit): the cancel sweep's snapshot reads a
    `parked` row, then the answer claims it - the sweep must decide on
    the CURRENT row state and skip the claimed row. The old shape
    cancelled it anyway (its UPDATE matched `claimed` too), erasing the
    claim-stamped answer while the drain had already passed its guard:
    the event could still run against a cancelled, answer-less row.
    Pinned here: the claim survives the sweep with its stamped text,
    and the recovery sweep re-drives it."""
    cid = await create_conversation("1292 snapshot-claim-race")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]

    # Interleave: the sweep's snapshot reads the still-`parked` row,
    # and ONLY then the answer claims it - pinned by wrapping the
    # sweep's row reader so the claim lands between the snapshot and
    # the sweep's per-row current-state re-read.
    real_rows = dbmod.get_parked_questions

    async def _snapshot_then_claim(conversation_id):
        rows = await real_rows(conversation_id)
        assert await dbmod.claim_parked_row(row_id, answer="SNAPSHOT-RIVAL") \
            is not None
        return rows

    monkeypatch.setattr(dbmod, "get_parked_questions", _snapshot_then_claim)
    loop_mod._schedule_parked_cancel(cid)

    # Let the scheduled sweep run to completion.
    for _ in range(50):
        row = await get_parked_question(cid, "q1")
        if row["status"] != "parked":
            break
        await asyncio.sleep(0.02)

    # The sweep skipped the claimed row: the stamped answer survives.
    assert row["status"] == "claimed"
    assert row["answer"] == "SNAPSHOT-RIVAL"
    events = await dbmod.get_agent_events(agent_row["id"])
    assert not [e for e in events if e["source"] == "ask_answer"]

    # The recovery sweep (boot or tick) re-drives the stranded claim.
    assert await loop_mod.recover_stranded_claims() == 1
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "SNAPSHOT-RIVAL"
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["id"] == row["resume_event_id"]
    assert "SNAPSHOT-RIVAL" in resume[0]["payload"]


@pytest.mark.asyncio
async def test_tick_recovers_a_stranded_claim_without_a_restart(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 5 (CodeRabbit): recovery is not a restart-only
    path. A claim stranded by a cancelled answer task (before event
    insertion) is re-driven by the scheduler's tick while the server
    stays running - no manual sweep, no boot. Pinned at the tick's own
    recovery pass (`_recover_parked_claims`), the same call the tick
    makes every TICK_SECONDS."""
    cid = await create_conversation("1292 tick-recovery")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]

    # The stranded shape: the claim landed WITH the stamped answer and
    # the task died before event insertion (no event, no settle).
    assert await dbmod.claim_parked_row(row_id, answer="TICK-SURVIVOR") \
        is not None
    assert await dbmod.get_claimed_parked_questions() != []

    # Age the CLAIM past the grace window (round 6: the window measures
    # from claim_at, not the park time) - simulating the passage of time
    # without waiting for it.
    async with dbmod.open_db() as db:
        await db.execute(
            "UPDATE parked_questions SET claim_at = datetime('now', '-5 "
            "minutes') WHERE id = ?", (row_id,))
        await db.commit()

    aged = await dbmod.get_claimed_parked_questions(
        older_than_seconds=scheduler_mod.RECOVERY_GRACE_SECONDS)
    assert any(r["id"] == row_id for r in aged)

    # The tick's recovery pass re-drives the stranded claim - no boot,
    # no manual sweep.
    assert await scheduler_mod._recover_parked_claims() == 1
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "TICK-SURVIVOR"
    assert row["resume_event_id"] is not None
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["id"] == row["resume_event_id"]
    assert resume[0]["state"] == "pending"
    assert "TICK-SURVIVOR" in resume[0]["payload"]

    # A second pass is a no-op: the row is no longer claimed.
    assert await scheduler_mod._recover_parked_claims() == 0


@pytest.mark.asyncio
async def test_recovery_skips_rows_with_a_live_answer_task(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 5 (CodeRabbit): the recovery sweep must not re-drive
    a claim whose answer task is LIVE in this process - the task's own
    settle owns the row. Pinned via the live-task registry: an aged
    claimed row registered in `_LIVE_ANSWER_ROWS` is skipped even past
    the grace window."""
    cid = await create_conversation("1292 live-task-skip")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]
    assert await dbmod.claim_parked_row(row_id, answer="LIVE-OWNER") \
        is not None

    # Age past the grace window, then register the live task.
    async with dbmod.open_db() as db:
        await db.execute(
            "UPDATE parked_questions SET claim_at = datetime('now', '-5 "
            "minutes') WHERE id = ?", (row_id,))
        await db.commit()
    loop_mod._LIVE_ANSWER_ROWS[row_id] = (
        loop_mod._LIVE_ANSWER_ROWS.get(row_id, 0) + 1)
    try:
        assert await scheduler_mod._recover_parked_claims() == 0
        row = await get_parked_question(cid, "q1")
        assert row["status"] == "claimed"
        assert row["resume_event_id"] is None
        events = await dbmod.get_agent_events(agent_row["id"])
        assert not [e for e in events if e["source"] == "ask_answer"]
    finally:
        remaining = loop_mod._LIVE_ANSWER_ROWS.get(row_id, 0) - 1
        if remaining > 0:
            loop_mod._LIVE_ANSWER_ROWS[row_id] = remaining
        else:
            loop_mod._LIVE_ANSWER_ROWS.pop(row_id, None)

    # Unregistered (the task ended), the same row recovers.
    assert await scheduler_mod._recover_parked_claims() == 1


@pytest.mark.asyncio
async def test_claim_grace_window_outranks_park_age(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 6 (CodeRabbit): the recovery grace window measures
    from the CLAIM timestamp, not the park time. A question parked long
    ago whose claim committed moments ago belongs to a LIVE answer task
    (the registry skip alone cannot cover the claim-to-registration
    interval) - the aged-claim filter must leave it alone."""
    cid = await create_conversation("1292 claim-grace")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]

    # Park the row long ago (the question is OLD), claim it NOW with a
    # live answer task already registered.
    async with dbmod.open_db() as db:
        await db.execute(
            "UPDATE parked_questions SET created_at = datetime('now', "
            "'-5 minutes') WHERE id = ?", (row_id,))
        await db.commit()
    loop_mod._LIVE_ANSWER_ROWS[row_id] = (
        loop_mod._LIVE_ANSWER_ROWS.get(row_id, 0) + 1)
    try:
        assert await dbmod.claim_parked_row(row_id, answer="LIVE-CLAIM") \
            is not None

        # The park age alone would qualify the row for recovery - the
        # claim timestamp must veto it.
        aged = await dbmod.get_claimed_parked_questions(
            older_than_seconds=scheduler_mod.RECOVERY_GRACE_SECONDS)
        assert not any(r["id"] == row_id for r in aged)
        assert await scheduler_mod._recover_parked_claims() == 0
        row = await get_parked_question(cid, "q1")
        assert row["status"] == "claimed"
        events = await dbmod.get_agent_events(agent_row["id"])
        assert not [e for e in events if e["source"] == "ask_answer"]
    finally:
        remaining = loop_mod._LIVE_ANSWER_ROWS.get(row_id, 0) - 1
        if remaining > 0:
            loop_mod._LIVE_ANSWER_ROWS[row_id] = remaining
        else:
            loop_mod._LIVE_ANSWER_ROWS.pop(row_id, None)

    # Age the CLAIM past the window (task ended, nothing settled): the
    # same row is now recoverable - the stamped answer re-drives it.
    async with dbmod.open_db() as db:
        await db.execute(
            "UPDATE parked_questions SET claim_at = datetime('now', "
            "'-5 minutes') WHERE id = ?", (row_id,))
        await db.commit()
    assert await scheduler_mod._recover_parked_claims() == 1
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "LIVE-CLAIM"
    assert row["resume_event_id"] is not None


@pytest.mark.asyncio
async def test_producer_failure_keeps_a_recoverable_claim(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 6 (CodeRabbit): a resume-event producer failure
    must NOT settle the row `answered` with a NULL event pointer - that
    shape is invisible to recovery (it selects `claimed` rows only) and
    the resume event is lost forever. The row stays CLAIMED with its
    stamped answer, the answer still lands for the caller, and the tick
    recovery re-produces the event from the stamped text."""
    cid = await create_conversation("1292 producer-fail")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]

    async def _boom(*args, **kwargs):
        raise RuntimeError("producer down")

    monkeypatch.setattr(scheduler_mod, "produce_resume_event", _boom)
    result = await loop_mod._answer_parked_row(cid, "q1", "PRODUCER-FAIL")
    assert result is True  # the answer lands; recovery owns the event

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "claimed"  # recoverable, not a dead settle
    assert row["answer"] == "PRODUCER-FAIL"
    assert row["resume_event_id"] is None
    events = await dbmod.get_agent_events(agent_row["id"])
    assert not [e for e in events if e["source"] == "ask_answer"]

    # The recovery re-produces the event from the stamped answer (the
    # claim is aged past the grace window - the sweep's own semantics).
    monkeypatch.undo()  # restore the real producer before the sweep
    async with dbmod.open_db() as db:
        await db.execute(
            "UPDATE parked_questions SET claim_at = datetime('now', '-5 "
            "minutes') WHERE id = ?", (row_id,))
        await db.commit()
    assert await scheduler_mod._recover_parked_claims() == 1
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "PRODUCER-FAIL"
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["id"] == row["resume_event_id"]
    assert "PRODUCER-FAIL" in resume[0]["payload"]

@pytest.mark.asyncio
async def test_delayed_claim_return_is_never_recovered_behind_the_task(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 7 (CodeRabbit): the claim-to-registration race.
    `claim_parked_row` commits the row `claimed`, then still awaits its
    row re-read - a loop stall past the grace window in that interval
    used to let the recovery sweep re-drive the row behind the live
    task's back (the task's own guarded settle then matched nothing and
    the answer reported False though it landed). The registration now
    happens BEFORE the claim, so the claimed-but-unregistered interval
    is empty: a delayed claim return never loses the race, and the test
    exercises exactly that interval - the real `_answer_parked_row`,
    the real registry, a claim whose return is delayed past the window.
    """
    cid = await create_conversation("1292 delayed-claim")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]

    # Park the row long ago: the PARK age alone would qualify it for
    # recovery the moment the claim commits (round 6 anchors on
    # claim_at; this exercises the interval AFTER that anchor lands).
    async with dbmod.open_db() as db:
        await db.execute(
            "UPDATE parked_questions SET created_at = datetime('now', "
            "'-5 minutes') WHERE id = ?", (row_id,))
        await db.commit()

    real_claim = dbmod.claim_parked_row
    delayed = False
    release = asyncio.Event()

    async def _slow_return_claim(row_id_, answer=None):
        """The delayed-return shape: the guarded claim COMMITS, then the
        call's own awaits stall (the claim-to-registration interval,
        now empty) until the test releases it."""
        nonlocal delayed
        r = await real_claim(row_id_, answer=answer)
        delayed = True
        await release.wait()
        return r

    monkeypatch.setattr(dbmod, "claim_parked_row", _slow_return_claim)
    task = asyncio.create_task(
        loop_mod._answer_parked_row(cid, "q1", "DELAYED-CLAIM"))

    # Wait until the underlying claim has committed in the DB (the row
    # is `claimed`) while the call has not returned yet.
    for _ in range(200):
        row = await get_parked_question(cid, "q1")
        if row["status"] == "claimed":
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("the underlying claim never committed")
    assert not task.done()  # the claim call has NOT returned yet

    # The recovery sweep runs while the claim is still in flight: the
    # row is claimed and its claim timestamp is fresh, and the registry
    # already carries it - it must NOT be re-driven behind the task.
    assert row_id in loop_mod._LIVE_ANSWER_ROWS  # >= 1 live attempt
    assert await loop_mod.recover_stranded_claims(
        grace_seconds=scheduler_mod.RECOVERY_GRACE_SECONDS) == 0
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "claimed"
    events = await dbmod.get_agent_events(agent_row["id"])
    assert not [e for e in events if e["source"] == "ask_answer"]

    # The claim finally returns: the answer lands through the task's
    # own guarded settle - True, never a False from a stolen row. The
    # producer's insert is stubbed (the event's CONTENTS are pinned by
    # the sibling tests; this one pins the race outcome).
    async def _stub_event(agent_id, conversation_id, row_id_, call_id, answer):
        return {"id": 1}

    monkeypatch.setattr(scheduler_mod, "produce_resume_event", _stub_event)
    release.set()  # the stalled claim call finally returns
    result = await asyncio.wait_for(task, timeout=30)
    assert delayed
    assert result is True
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "DELAYED-CLAIM"
    assert row_id not in loop_mod._LIVE_ANSWER_ROWS


@pytest.mark.asyncio
async def test_competing_answer_losing_does_not_drop_the_winner_registration(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 8 (CodeRabbit): two attempts read the row as parked
    and both run the guarded claim. The loser's cleanup must NOT remove
    the winner's still-live registration (the registry is a per-row
    attempt count, not set membership): a plain-set `discard` on the
    loser used to un-register the winner, and a recovery sweep past
    the grace window could then settle the winner's claim behind its
    back - the answer would report False though it landed. Pinned with
    the real `_answer_parked_row`, the real registry, and the real
    event producer: the answer result and the actual event outcome."""
    cid = await create_conversation("1292 competing-registration")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]

    # Interleave (round 9 - the REPORTED race): BOTH attempts read
    # the row as `parked` before either claim runs. The rival's
    # read is staged on an event the winner fires after its own
    # read, so the ordering is pinned, not hoped: winner reads ->
    # rival reads -> winner claims (commits, then stalls INSIDE the
    # claim call) -> rival claims (loses the guarded flip) -> the
    # real recovery sweep runs against the aged row -> the winner
    # is released. The sweep must find the winner's registration
    # standing and skip it; the lock-serialised registration
    # updates cannot lose a count to an interleaved read-modify-
    # write (the round-9 thread-safety gap).
    real_get = dbmod.get_parked_question
    real_claim = dbmod.claim_parked_row

    rival_go = asyncio.Event()
    rival_read_done = asyncio.Event()
    rival_read_status = [None]
    attempt_reads = [0]
    rival_task = [None]  # armed right after the rival task is created

    async def _gated_get(conversation_id, call_id):
        row = await real_get(conversation_id, call_id)
        attempt_reads[0] += 1
        if rival_task[0] is not None and asyncio.current_task() is rival_task[0]:
            # The rival's read - IDENTITY-gated (round 12): the read
            # COUNT cannot tell the attempts apart. Both tasks race
            # their real_get, and under load the rival's read can
            # resolve FIRST - then "read #2" is the WINNER's read, and
            # gating it stalls the winner INSIDE the read on rival_go,
            # which only the winner's own claim commit releases: a
            # deadlock the 30s barrier timeout reports as a flake. The
            # task identity pins the gate to the rival's read whichever
            # resolves first; the barrier ordering is unchanged (the
            # winner's claim waits for rival_read_done, which the
            # rival's read sets before it stalls here). Record what the
            # rival saw, confirm it at the barrier, then stall until
            # the winner's claim commits - the rival can never read
            # `claimed` and bail at the status check before it
            # registers.
            rival_read_status[0] = row["status"] if row else None
            rival_read_done.set()
            await rival_go.wait()
        # Every other read (the winner's, and the producer's row
        # re-read inside the winner's claim-to-produce window) passes
        # through ungated.
        return row

    # The patch seam is the database module's attribute: the
    # attempt path resolves its getter from it at call time, so
    # the gate sees the attempts' reads.
    monkeypatch.setattr(dbmod, "get_parked_question", _gated_get)

    claim_committed = asyncio.Event()
    claim_released = asyncio.Event()
    sweep_recovered = [None]

    async def _stalling_claim(row_id_, answer=None):
        if answer == "WINNER":
            # BARRIER: the rival's read completed BEFORE the winner's
            # claim runs - both attempts read the row as `parked`
            # (asserted below), then both run the guarded claim.
            await asyncio.wait_for(rival_read_done.wait(), timeout=30)
            assert rival_read_status[0] == "parked"
        r = await real_claim(row_id_, answer=answer)
        if answer == "WINNER" and r is not None:
            # The winner's claim committed - release the rival now
            # (it heads for its losing claim) and stall the call
            # there. The rival loses the guarded claim (returns
            # None) and must NOT stall: stalling on both sides
            # deadlocks the pair.
            claim_committed.set()
            rival_go.set()
            await claim_released.wait()
        return r

    async def _release_then_sweep():
        # Once the rival's attempt has ended, age the winner's
        # claim past the grace window (the sweep is then
        # recovery-ELIGIBLE: the only thing that can skip the row
        # is the winner's still-live registration) and run the
        # REAL sweep against it.
        async with dbmod.open_db() as db:
            await db.execute(
                "UPDATE parked_questions SET claim_at = "
                "datetime('now', '-5 minutes') WHERE id = ?",
                (row_id,))
            await db.commit()
        sweep_recovered[0] = await loop_mod.recover_stranded_claims(
            grace_seconds=scheduler_mod.RECOVERY_GRACE_SECONDS)
        claim_released.set()  # the stalled claim call returns

    monkeypatch.setattr(dbmod, "claim_parked_row", _stalling_claim)

    winner = asyncio.create_task(
        loop_mod._answer_parked_row(cid, "q1", "WINNER"))
    rival = asyncio.create_task(
        loop_mod._answer_parked_row(cid, "q1", "RIVAL"))
    # Synchronous assignment BEFORE the test's first await: neither
    # task's coroutine has run yet (create_task only schedules), so
    # the identity gate is armed before either read starts.
    rival_task[0] = rival

    # Mid-flight shape, pinned BEFORE the pair resolves: the
    # winner's claim committed and stalls inside the claim call,
    # its registration stands, and the rival has read the row and
    # is heading for its own (losing) claim. The rival's read is
    # gated on rival_go (fired by the winner's claim entry), so at
    # the commit point its second read may still be in flight -
    # wait for it before pinning the both-reads shape.
    await asyncio.wait_for(claim_committed.wait(), timeout=30)
    # The barrier already guaranteed both reads returned `parked`
    # before the winner's claim ran - re-confirm the shape here.
    assert attempt_reads[0] >= 2  # both attempts read the row
    assert rival_read_status[0] == "parked"
    assert loop_mod._LIVE_ANSWER_ROWS.get(row_id, 0) >= 1
    assert not winner.done()

    # The rival loses the guarded claim (the winner's claim
    # committed first) and its loser-path exit decrements ONLY
    # its own count - the winner's registration survives.
    assert await asyncio.wait_for(rival, timeout=30) is False
    mid = await real_get(cid, "q1")
    assert mid["status"] == "claimed"
    assert not winner.done()

    # The real recovery sweep runs while the winner is stalled:
    # the aged row is eligible but registered - the sweep must
    # skip it, not settle the winner's claim behind its back.
    sweep = asyncio.create_task(_release_then_sweep())
    await asyncio.wait_for(sweep, timeout=30)
    assert sweep_recovered[0] == 0
    # The winner's own attempt: it owns the row end to end - the
    # answer result is True, never a False from a stolen row.
    assert await asyncio.wait_for(winner, timeout=30) is True

    # The winner's own attempt ended: nothing owns the row.
    assert row_id not in loop_mod._LIVE_ANSWER_ROWS

    row = await real_get(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "WINNER"
    # The actual event outcome: exactly one resume event, carrying
    # the winner's answer (the loser never reached the producer;
    # the sweep produced nothing).
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["id"] == row["resume_event_id"]
    assert "## Answer\nWINNER" in resume[0]["payload"]
    assert "RIVAL" not in resume[0]["payload"]


@pytest.mark.asyncio
async def test_cancel_inside_the_claim_call_cleans_up_and_recovers(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 8 (CodeRabbit): a cancellation landing INSIDE the
    claim call used to leave a stale registry entry - the claim await
    sat outside the finally block, so recovery skipped the row until
    restart. The claim is now wrapped in try/except: the entry is
    dropped on the exception path, and the aged row is recoverable.
    Pinned with the real `_answer_parked_row`, the real registry, the
    real event producer, and the real recovery sweep: the answer
    result (CancelledError) and the event outcome (one event, recovered
    from the stamped answer)."""
    cid = await create_conversation("1292 cancel-in-claim")
    agent_row = await _agent_for_conv(cid)
    fake_model.append([
        {"type": "content", "text": "Need your call."},
        {"type": "tool_calls", "tool_calls": [_ask_call("q1")]},
        {"type": "finish"},
    ])

    async for _ in loop_mod.run_agent(cid, "go", str(tmp_path)):
        pass

    row_id = (await dbmod.get_parked_questions(cid))[0]["id"]

    real_claim = dbmod.claim_parked_row
    committed = asyncio.Event()

    async def _claim_then_cancel(row_id_, answer=None):
        # The guarded claim COMMITS, then the cancellation lands before
        # the call returns - the stale-registration window.
        r = await real_claim(row_id_, answer=answer)
        committed.set()
        raise asyncio.CancelledError()

    monkeypatch.setattr(dbmod, "claim_parked_row", _claim_then_cancel)

    task = asyncio.create_task(
        loop_mod._answer_parked_row(cid, "q1", "CANCEL-IN-CLAIM"))
    await asyncio.wait_for(committed.wait(), timeout=30)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=30)

    # The cleanup ran: no stale entry blocks the recovery sweep.
    assert row_id not in loop_mod._LIVE_ANSWER_ROWS
    row = await get_parked_question(cid, "q1")
    assert row["status"] == "claimed"
    assert row["answer"] == "CANCEL-IN-CLAIM"

    # Age the claim past the grace window (the sweep's own semantics)
    # and let the real sweep + real producer re-drive the row.
    async with dbmod.open_db() as db:
        await db.execute(
            "UPDATE parked_questions SET claim_at = datetime('now', '-5 "
            "minutes') WHERE id = ?", (row_id,))
        await db.commit()
    assert await scheduler_mod._recover_parked_claims() == 1

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "answered"
    assert row["answer"] == "CANCEL-IN-CLAIM"
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["id"] == row["resume_event_id"]
    assert "CANCEL-IN-CLAIM" in resume[0]["payload"]
