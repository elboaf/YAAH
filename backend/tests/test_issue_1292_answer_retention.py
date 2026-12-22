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
"""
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
