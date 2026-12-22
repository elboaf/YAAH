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
    claim retires the row - the cancel sweep matches `claimed` rows
    too, so a mid-flight cancel is no longer skipped."""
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

    # The cancel sweep's settle loop, verbatim: claimed rows cancel.
    for r in await dbmod.get_parked_questions(cid):
        if r["status"] in ("parked", "claimed"):
            assert await dbmod.settle_parked_question(r["id"], "cancelled") is True

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "cancelled"
    assert row["answer"] is None
@pytest.mark.asyncio
async def test_interruption_after_claim_settles_without_stranding(
    fake_model, _clean_park, tmp_path, monkeypatch
):
    """Review round 2 (CodeRabbit): a cancellation that fires BETWEEN
    the claim and the settle flip does not strand the row - the rival
    cancel wins the guarded flip, the answer's settle loses, and the
    row retires `cancelled` with a NULL answer. A later recovery sweep
    finds nothing.

    Review round 3 (CodeRabbit): the rival cancel is gated on the
    answer's OWN settle attempt - the previous shape gated on
    `answer == "RIVAL"` while the test submitted "ANSWER", so the
    cancel branch never ran and the assertions described a race that
    never happened."""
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
        # the row is already `claimed`, and the flip guard admits both,
        # so whoever reaches the flip first wins it. The cancel gets
        # there first.
        if status == "answered" and not fired[0]:
            fired[0] = True
            assert await real_settle(row_id, "cancelled") is True
        return await real_settle(row_id, status, **kw)

    monkeypatch.setattr(dbmod, "settle_parked_question",
                        _cancel_between_claim_and_settle)

    # The answer path claims (stamping its text); the rival cancel
    # flips the row to `cancelled` first, so the answer's settle loses.
    result = await loop_mod._answer_parked_row(cid, "q1", "ANSWER")
    assert fired[0] is True
    assert result is False

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "cancelled"
    assert row["answer"] is None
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
         - the cancelled row's payload never reaches a run."""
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

    # Interleave: the answer claims the row; the rival cancel lands
    # mid-production (the event already exists by then, and the row is
    # `cancelled` before the answer's settle runs).
    real_produce = scheduler_mod.produce_resume_event
    real_settle = dbmod.settle_parked_question
    state = {"cancelled": False}

    async def _produce_then_cancel(*args, **kwargs):
        ev = await real_produce(*args, **kwargs)
        if not state["cancelled"]:
            state["cancelled"] = True
            assert await real_settle(row_id, "cancelled") is True
        return ev

    async def _settle_then_rival(row_id_, status, **kw):
        if status == "answered" and not state["cancelled"]:
            # Cancel wins the settle race even without production.
            state["cancelled"] = True
            assert await real_settle(row_id_, "cancelled") is True
        return await real_settle(row_id_, status, **kw)

    monkeypatch.setattr(scheduler_mod, "produce_resume_event",
                        _produce_then_cancel)
    monkeypatch.setattr(dbmod, "settle_parked_question",
                        _settle_then_rival)

    assert await loop_mod._answer_parked_row(cid, "q1", "RIVAL-WINNER") is False
    assert state["cancelled"] is True

    row = await get_parked_question(cid, "q1")
    assert row["status"] == "cancelled"
    assert row["answer"] is None
    assert await loop_mod.recover_stranded_claims() == 0

    # The produced event is pending, but the drain retires it: the
    # cancelled row's payload never runs.
    await scheduler_mod.drain_agent(agent_row["id"])
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert resume[0]["state"] == "dead"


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
    assert row["status"] == "claimed"
    assert row["answer"] == "SURVIVOR"
    assert row["resume_event_id"] is None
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
    """Review round 4 (CodeRabbit): a cancel can win the row update
    AFTER the drain's guard re-read but BEFORE the answer task settles.
    The plain `cancelled` settle erased the claim-stamped answer and the
    drained event left nothing to re-drive. The cancel sweep now
    PRESERVES a claimed row's answer: it re-produces the resume event
    from the stamped text and settles the row `answered` atomically.
    The EVENT outcome - not only the row status - is asserted."""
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
    # kept), THEN the rival cancel wins the row update - pinned by
    # wrapping the guard so the cancel lands exactly between the re-read
    # and the run's settlement.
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

    # Let the cancel sweep's preservation task finish.
    for _ in range(50):
        row = await get_parked_question(cid, "q1")
        if row["status"] == "answered":
            break
        await asyncio.sleep(0.02)

    assert row["status"] == "answered"
    assert row["answer"] == "RACE-WINNER"

    # The EVENT outcome: the preservation re-produced the resume event
    # - the dedupe key (`park:{row_id}`) makes that a no-op returning the
    # ORIGINAL event, and the row points at it: the answer's event and
    # the row's record are the SAME event carrying the same answer text.
    # No second event, no stranded pointer.
    events = await dbmod.get_agent_events(agent_row["id"])
    resume = [e for e in events if e["source"] == "ask_answer"]
    assert len(resume) == 1
    assert row["resume_event_id"] == resume[0]["id"]
    assert "RACE-WINNER" in resume[0]["payload"]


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
