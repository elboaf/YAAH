"""Durable agent event inbox (issue #1261) — the acceptance criteria:

- One durable inbox table; scheduler tick, wake bridge, and LAN/API all
  produce into it.
- Events survive a restart and drain at the next tick or on arrival;
  clock-slot skip-missed behavior is unchanged.
- One batched run per agent per drain; dedupe by source ID prevents
  double-processing.
- Wake bridge no longer fires turns directly.
- Run-now on a busy agent queues durably (pending event + `queued` flag)
  — the press is never lost to a 409.
- Crash-restart durability, narrow read preserved, 3-attempt dead-letter
  cap (decisions 4-7 of the grill round).
"""
import asyncio
import json
import uuid
from datetime import datetime, timedelta

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import (
    MAX_EVENT_ATTEMPTS,
    add_agent_event,
    create_agent,
    create_conversation,
    get_agent,
    get_agent_events,
    get_pending_events,
    list_agents,
    update_agent,
)
from backend.tests.test_scheduler import drain_pending, make_agent, queue_event


def _hex():
    return uuid.uuid4().hex[:12]


async def _agent(conv=None, **kw):
    if conv is None:
        conv = await create_conversation("agent chat", chat_type="agent")
    return await create_agent(make_agent(conversation_id=conv, **kw))


# ------------------------------------------------------------- schema + dedupe


@pytest.mark.asyncio
async def test_events_are_durable_rows_with_the_settled_schema():
    """Decision 9: the schema ships with state/attempts/trust and the
    UNIQUE (agent_id, source_id) dedupe key."""
    agent_row = await _agent()
    event = await add_agent_event(
        "run_now", "run_now:x:1", agent_row["id"], "do the thing"
    )
    assert event["state"] == "pending"
    assert event["attempts"] == 0
    assert event["trust"] == "internal"  # ships now, unused until watchers
    # Producer-assigned dedupe: the same (agent_id, source_id) is a no-op.
    again = await add_agent_event(
        "run_now", "run_now:x:1", agent_row["id"], "do the thing"
    )
    assert again["id"] == event["id"]
    rows = await get_agent_events(agent_row["id"])
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_events_survive_a_restart_and_drain_at_the_next_tick(monkeypatch):
    """ADR-0038: inbox events are WORK - they survive a restart (the rows
    outlive the process) and drain at the next tick. Clock slots keep
    #41's skip-missed posture (covered in test_scheduler)."""
    agent_row = await _agent()
    await queue_event(agent_row, payload="survive me")
    # "Restart": the in-memory drain state is gone; the rows are not.
    sched._draining.clear()
    calls = []

    async def fake_run(cid, prompt, workspace, **kw):
        calls.append(prompt)
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    # The next tick's drain pass picks the pending event up.
    await sched._tick()
    await drain_pending()
    assert calls, "the tick's drain never ran"
    assert any("survive me" in c for c in calls)
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "drained"


# ------------------------------------------------------------ batched drain


@pytest.mark.asyncio
async def test_one_batched_run_per_agent_per_drain(monkeypatch):
    """Decision 4: every pending event for an agent folds into ONE run -
    the prompt carries the agent prompt + standing instructions + a
    source-labeled block of payloads in creation order."""
    agent_row = await _agent(prompt="summarize commits")
    from backend.db.database import add_instruction

    await add_instruction(agent_row["id"], "keep it under 10 lines")
    await queue_event(agent_row, source="wake", payload="event one")
    await queue_event(agent_row, source="run_now", payload="event two")

    calls = []

    async def fake_run(cid, prompt, workspace, **kw):
        calls.append((cid, prompt, kw))
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await sched.drain_agent(agent_row["id"])
    await drain_pending()

    assert len(calls) == 1, "one run per agent per drain"
    cid, prompt, kw = calls[0]
    assert prompt.startswith("summarize commits")
    assert "# Standing instructions" in prompt
    assert "- keep it under 10 lines" in prompt
    assert "# Pending inbox events" in prompt
    # Source-labeled blocks in creation order.
    assert prompt.index("event one") < prompt.index("event two")
    assert "(source: wake)" in prompt and "(source: run_now)" in prompt
    # Decision 5: the scheduler's autonomous fire profile.
    assert kw["policy"] == "autonomous"
    assert kw["include_history"] is False
    assert kw["allow_ask_user"] is False
    assert kw["scheduled"] is True
    rows = await get_agent_events(agent_row["id"])
    assert all(r["state"] == "drained" for r in rows)


@pytest.mark.asyncio
async def test_narrow_read_is_preserved(monkeypatch):
    """Decision 4: payloads flow in as explicit prompt text only - the
    fire path keeps its narrow get_conversation_meta read (no widening)."""
    import backend.agent.scheduler as sched_mod

    agent_row = await _agent(workspace="C:/ws")
    await queue_event(agent_row, payload="payload text")

    seen_reads = []
    real_meta = sched_mod.get_conversation_meta

    async def spy_meta(conv_id):
        seen_reads.append(conv_id)
        return await real_meta(conv_id)

    monkeypatch.setattr(sched_mod, "get_conversation_meta", spy_meta)

    async def fake_run(cid, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await sched.drain_agent(agent_row["id"])
    await drain_pending()
    assert seen_reads, "the drain must read the conversation meta (narrow)"


# ---------------------------------------------------------------- tick spine


@pytest.mark.asyncio
async def test_tick_produces_slot_fire_events_and_advances_the_slot(monkeypatch):
    """Decision 2: the tick keeps owning slot evaluation but due slots
    append fire events (source-ID slot:{agent}:{next_fire_at}) like any
    other producer."""
    past = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
    agent_row = await _agent(next_fire_at=past)
    slot = agent_row["next_fire_at"]

    async def fake_run(cid, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await sched._tick()
    await drain_pending()

    rows = await get_agent_events(agent_row["id"])
    assert len(rows) == 1
    assert rows[0]["source"] == "slot"
    assert rows[0]["source_id"] == f"slot:{agent_row['id']}:{slot}"
    # The slot advanced at produce time (skip-missed posture intact).
    row = await get_agent(agent_row["id"])
    assert datetime.fromisoformat(row["next_fire_at"]) > datetime.now()
    assert rows[0]["state"] == "drained"


@pytest.mark.asyncio
async def test_slot_dedupe_prevents_double_processing(monkeypatch):
    """A crashed drain replay must not double-process: the slot's dedupe
    key makes a re-queue a no-op row."""
    past = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
    agent_row = await _agent(next_fire_at=past)
    slot = agent_row["next_fire_at"]
    agent = await get_agent(agent_row["id"])

    first = await sched.produce_slot_fire(agent)
    # The same slot produced again (e.g. a replay after a crash): the
    # UNIQUE (agent_id, source_id) key dedupes it.
    agent2 = dict(agent, next_fire_at=slot)
    second = await sched.produce_slot_fire(agent2)
    assert first["id"] == second["id"]
    rows = await get_agent_events(agent_row["id"])
    assert len(rows) == 1


# ---------------------------------------------------------------- run-now


@pytest.mark.asyncio
async def test_run_now_is_admission_only_and_survives_a_crash(monkeypatch):
    """Decision 10: the POST appends a fire event and returns immediately;
    the fire survives a crash before the tick (the row is durable)."""
    agent_row = await _agent()

    async def fake_run(cid, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    agent = await get_agent(agent_row["id"])
    outcome = await sched.run_now(agent)
    assert outcome["queued"] is False
    rows = await get_agent_events(agent_row["id"])
    assert len(rows) == 1
    assert rows[0]["source"] == "run_now"
    assert rows[0]["state"] == "pending"  # admission-only: not yet run


@pytest.mark.asyncio
async def test_busy_run_now_queues_durably_with_the_queued_flag(monkeypatch):
    """The owner's busy ruling: a mid-turn press appends the pending event
    anyway (durable work) and returns queued=True - the 409 loss posture
    is retired for run-now."""
    agent_row = await _agent()
    conv_id = agent_row["conversation_id"]

    async def fake_run(cid, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: True)

    agent = await get_agent(agent_row["id"])
    outcome = await sched.run_now(agent)
    assert outcome["queued"] is True
    rows = await get_agent_events(agent_row["id"])
    assert len(rows) == 1 and rows[0]["state"] == "pending"

    # The API returns ok + queued (never the 409).
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(f"/api/agents/{agent_row['id']}/run")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["queued"] is True


# ---------------------------------------------------------------- wake bridge


@pytest.mark.asyncio
async def test_wake_bridge_produces_into_the_inbox_and_never_fires(monkeypatch):
    """Decision 8 + AC: the wake bridge appends one event per debounced
    wake; it no longer calls run_agent itself."""
    from backend.agent import wake as wake_mod
    from backend.db.database import get_agent_for_conversation

    conv = await create_conversation("wake target", chat_type="agent")
    agent_row = await _agent(conv=conv)
    # Point the wake config's conversation at the agent's pinned chat.
    monkeypatch.setattr(wake_mod, "read_wake_config", lambda cfg=None: {
        "enabled": True, "path": "C:/nonexistent.jsonl",
        "conversation_id": conv, "debounce_seconds": 0.0,
        "types": None, "prompt": "",
    })

    fired = []

    async def spy_run(cid, prompt, workspace, **kw):
        fired.append(cid)
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", spy_run)

    watcher = wake_mod.WakeFileWatcher(
        "C:/nonexistent.jsonl", conv, debounce_seconds=0.0
    )
    # A missing file is tolerated; drive the producer path directly.
    await wake_mod._produce_wake(conv, "wake prompt text")
    rows = await get_agent_events(agent_row["id"])
    assert len(rows) == 1
    assert rows[0]["source"] == "wake"
    assert rows[0]["payload"] == "wake prompt text"
    assert fired == [], "the wake bridge must not fire turns itself"
    assert await get_agent_for_conversation(conv) is not None


# ------------------------------------------------------------ drained semantics


@pytest.mark.asyncio
async def test_failed_drain_stays_pending_and_retries(monkeypatch):
    """Decision 6: an event leaves pending only when its run completes
    successfully. A failed drain re-drains on the next tick."""
    agent_row = await _agent()
    await queue_event(agent_row)

    calls = {"n": 0}

    async def fail_then_succeed(cid, prompt, workspace, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("provider 502")
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fail_then_succeed)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    await sched.drain_agent(agent_row["id"])
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending"  # still pending after the failure
    assert rows[0]["attempts"] == 1

    await sched.drain_agent(agent_row["id"])  # the re-drain succeeds
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "drained"
    assert rows[0]["attempts"] == 2


@pytest.mark.asyncio
async def test_three_attempt_dead_letter_cap(monkeypatch):
    """Decisions 6-7: 3 total attempts, then state 'dead' - quiet rows
    plus one log line per dead-letter, no UI."""
    agent_row = await _agent()
    await queue_event(agent_row)

    async def always_fail(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    # Global retries exhausted fast so the inbox cap is the binding one.
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (0, 5))

    for _ in range(MAX_EVENT_ATTEMPTS):
        await sched.drain_agent(agent_row["id"])

    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "dead"
    assert rows[0]["attempts"] == MAX_EVENT_ATTEMPTS
    # A dead row is never re-drained.
    pending = await get_pending_events(agent_row["id"], MAX_EVENT_ATTEMPTS)
    assert pending == []
    await sched.drain_agent(agent_row["id"])
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "dead"


@pytest.mark.asyncio
async def test_rate_limit_failure_settles_error_quiet(monkeypatch):
    """Decision 6 (rate-limit-goes-quiet): a 429 failure records
    'error_quiet' - the toast watcher only fires on exact 'error'."""
    agent_row = await _agent()
    await queue_event(agent_row)

    async def rate_limited(cid, prompt, workspace, **kw):
        raise RuntimeError("Model API error 429: quota exhausted")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", rate_limited)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    await sched.drain_agent(agent_row["id"])
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "error_quiet"
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending"  # the retry is still owed


# ---------------------------------------------------------------- one_shot


@pytest.mark.asyncio
async def test_paused_agent_drains_only_its_one_shot_events(monkeypatch):
    """#199 carried into the spine: a paused agent's regular inbox stays
    pending; only a one_shot press drains (and leaves the slot alone)."""
    agent_row = await _agent(enabled=0)
    past = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    await update_agent(agent_row["id"], {"next_fire_at": past})

    async def fake_run(cid, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)

    # A regular event never drains a paused agent.
    await queue_event(agent_row, source="slot")
    await sched.drain_agent(agent_row["id"])
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending"

    # The one_shot press drains - and the stale slot stays stale.
    agent = await get_agent(agent_row["id"])
    await sched.run_now(agent, one_shot=True)
    await sched.drain_agent(agent_row["id"])
    rows = await get_agent_events(agent_row["id"])
    by_source = {r["source"]: r for r in rows}
    assert by_source["slot"]["state"] == "pending"  # never resurrects
    assert by_source["run_now"]["state"] == "drained"  # the one_shot drained
    row = await get_agent(agent_row["id"])
    assert row["enabled"] == 0
    assert datetime.fromisoformat(row["next_fire_at"]) <= datetime.now()