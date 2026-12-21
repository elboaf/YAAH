"""Review-round regression test (#1261): a prompt-setup failure AFTER the
claim bump must not strand the event - the reservation's try/finally keeps
committed pending rows retryable."""
import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import (
    MAX_EVENT_ATTEMPTS,
    get_agent_events,
    get_pending_events,
    open_db,
)
from backend.tests.test_issue_1261_event_inbox import _agent
from backend.tests.test_scheduler import queue_event


@pytest.mark.asyncio
async def test_setup_failure_keeps_pending_rows_retryable(monkeypatch):
    """An event at two attempts whose setup fails stays pending and drains
    on a later pass (the retry park it writes is a manual/action path
    concern; the drain's park-clearing re-admits it)."""
    agent_row = await _agent()
    await queue_event(agent_row)

    async def boom(*a, **kw):
        raise RuntimeError("prompt setup exploded")

    monkeypatch.setattr(sched, "_drain_prompt", boom)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    # The retry budget is NOT yet spent (spent-1 < retry_count) - the
    # event survives the setup failure with retries owed.
    async with open_db() as db:
        await db.execute(
            "UPDATE agent_events SET attempts = 1 WHERE agent_id = ?",
            (agent_row["id"],),
        )
        await db.commit()

    # The claim bumps attempts to 2; setup fails inside the
    # reservation's try/finally. The reservation must be cleared and the
    # row must stay pending (never dead, never stuck draining).
    # The setup failure propagates (it happens BEFORE the run's own
    # try/except); the contract is the cleanup: the reservation is
    # released and the row stays pending.
    with pytest.raises(RuntimeError, match="prompt setup exploded"):
        await sched.drain_agent(agent_row["id"])
    assert agent_row["id"] not in sched._draining
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending"

    # A later tick drains it: swap in a working setup and a successful run.
    async def ok_prompt(agent, events):
        return "do the thing"

    async def ok_run(cid, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(sched, "_drain_prompt", ok_prompt)
    monkeypatch.setattr(loop, "run_agent", ok_run)
    # The setup failure happened BEFORE any run, so no retry park was
    # written: the event stays eligible and the next automatic drain
    # picks it up (the reservation is cleared, the row retryable).
    await sched.drain_agent(agent_row["id"])
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "drained", "setup failure stranded the retry"
    pending = await get_pending_events(agent_row["id"], MAX_EVENT_ATTEMPTS)
    assert pending == []
