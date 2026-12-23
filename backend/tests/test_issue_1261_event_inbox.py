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
    claim_pending_events,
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
async def test_events_survive_a_restart_and_drain(monkeypatch):
    """ADR-0038: inbox events are WORK - they survive a restart (the rows
    outlive the process) and the drain machinery picks them up.

    #1314 re-scope: the AUTOMATIC tick no longer drains created agents
    (they fire directly, and the tick's scan retires their legacy rows);
    the drain MACHINERY itself is untouched and stays the surface #1318's
    attendant worker drives. This test pins the machinery, not the tick."""
    agent_row = await _agent()
    await queue_event(agent_row, payload="survive me")
    # "Restart": the in-memory drain state is gone; the rows are not.
    sched._draining.clear()
    calls = []

    async def fake_run(cid, prompt, workspace, **kw):
        calls.append(prompt)
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    # The drain machinery picks the pending event up.
    await sched.drain_agent(agent_row["id"])
    await drain_pending()
    assert calls, "the drain never ran"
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
async def test_tick_fires_due_agents_directly_and_advances_the_slot(monkeypatch):
    """#1314 re-scope of #1261 decision 2: the tick keeps owning slot
    evaluation, but a due agent FIRES DIRECTLY (fire_agent) - no inbox
    event is produced for a created agent anymore. (The slot-dedupe test
    that rode the retired producer went with it: the direct fire's
    crash posture is the in-memory _retry_state, covered in
    test_scheduler's retry tests.)"""
    past = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
    agent_row = await _agent(next_fire_at=past)

    calls = []

    async def fake_run(cid, prompt, workspace, **kw):
        calls.append(prompt)
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await sched._tick()
    await drain_pending()

    assert calls, "the tick never fired the due agent"
    # No inbox event was produced for the created agent.
    rows = await get_agent_events(agent_row["id"])
    assert rows == []
    # The slot advanced at fire time (skip-missed posture intact).
    row = await get_agent(agent_row["id"])
    assert datetime.fromisoformat(row["next_fire_at"]) > datetime.now()


# ---------------------------------------------------------------- run-now


@pytest.mark.asyncio
async def test_run_now_fires_directly(monkeypatch):
    """#1314 re-scope of #1261 decision 10: run-now is the restored v1
    DIRECT fire again - fire_agent runs the turn now; no inbox event is
    appended for a created agent."""
    agent_row = await _agent()

    calls = []

    async def fake_run(cid, prompt, workspace, **kw):
        calls.append(prompt)
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    agent = await get_agent(agent_row["id"])
    outcome = await sched.fire_agent(agent)
    assert outcome == "started"
    # The direct fire is an asyncio task (fire_agent returns after the
    # spawn): yield the loop so _run_and_settle runs to completion.
    for _ in range(200):
        if calls:
            break
        await asyncio.sleep(0.01)
    assert calls, "the direct fire never ran"
    rows = await get_agent_events(agent_row["id"])
    assert rows == []  # no inbox event for a created agent


@pytest.mark.asyncio
async def test_busy_run_now_postpones_and_answers_queued(monkeypatch):
    """#1314: a mid-turn press busy-POSTPONES the slot (~60s out, the run
    is not lost) and the API answers 200 with queued=True."""
    agent_row = await _agent()

    monkeypatch.setattr(loop, "agent_is_running", lambda cid: True)

    agent = await get_agent(agent_row["id"])
    outcome = await sched.fire_agent(agent)
    assert outcome == "busy"
    row = await get_agent(agent_row["id"])
    assert datetime.fromisoformat(row["next_fire_at"]) > datetime.now()
    rows = await get_agent_events(agent_row["id"])
    assert rows == []  # no inbox event for a created agent

    # #1319 review: a busy ONE-SHOT press keeps the recurring schedule
    # untouched (#199) and stays owed in the pending set instead.
    sched._pending_oneshots.discard(agent_row["id"])
    slot_before = (await get_agent(agent_row["id"]))["next_fire_at"]
    outcome = await sched.fire_agent(await get_agent(agent_row["id"]),
                                     one_shot=True)
    assert outcome == "busy"
    assert agent_row["id"] in sched._pending_oneshots
    row = await get_agent(agent_row["id"])
    assert row["next_fire_at"] == slot_before, (
        "the busy one-shot must leave the recurring schedule untouched")
    sched._pending_oneshots.discard(agent_row["id"])

    # The API returns ok + queued (never the 409), with the paused flag
    # honest (#1319 review: an enabled agent's queued fire is NOT paused).
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(f"/api/agents/{agent_row['id']}/run")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["queued"] is True
        assert body["paused"] is False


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

    # The failure parked the event behind its backoff; the re-drain is
    # the operator's manual pass (an automatic drain honours the park).
    await sched.drain_agent(agent_row["id"], manual=True)  # succeeds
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
        # Manual: the cap test drives every attempt itself; the retry
        # park (written by each failure) gates the AUTOMATIC scan only.
        await sched.drain_agent(agent_row["id"], manual=True)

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
    # #1314: the press fires directly now; the inbox one_shot shape is
    # produced here directly (the machinery's own admission path).
    from backend.db.database import add_agent_event

    await add_agent_event(
        "run_now", f"run_now_oneshot:{agent_row['id']}:t1",
        agent_row["id"], "one-shot work",
    )
    await sched.drain_agent(agent_row["id"])
    rows = await get_agent_events(agent_row["id"])
    by_source = {r["source"]: r for r in rows}
    assert by_source["slot"]["state"] == "pending"  # never resurrects
    assert by_source["run_now"]["state"] == "drained"  # the one_shot drained
    row = await get_agent(agent_row["id"])
    assert row["enabled"] == 0
    assert datetime.fromisoformat(row["next_fire_at"]) <= datetime.now()

# ------------------------------------------------- review-round fixes (#1261)


@pytest.mark.asyncio
async def test_refused_admission_stays_pending_and_uncharged(monkeypatch):
    """Review round: a NON-fatal error (claim_refused / busy) is an
    admission refusal - the run never executed. The events stay pending,
    the claim bump is returned (attempts back to 0), and the agent's
    status settles 'ok' (no false failure toast)."""
    agent_row = await _agent()
    await queue_event(agent_row)

    async def refuse(cid, prompt, workspace, **kw):
        yield json.dumps({
            "type": "error",
            "message": "a turn is already running in this conversation",
            "fatal": False,
            "kind": "busy",
        })

    monkeypatch.setattr(loop, "run_agent", refuse)
    await sched.drain_agent(agent_row["id"])
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending", "a refusal must not retire the event"
    assert rows[0]["attempts"] == 0, "a refusal is not an attempt"
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok", "a refusal must not toast a failure"

    # The retry is still owed: a succeeding run drains it (attempts 1).
    async def succeed(cid, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", succeed)
    await sched.drain_agent(agent_row["id"])
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "drained"
    assert rows[0]["attempts"] == 1


@pytest.mark.asyncio
async def test_dead_letter_cap_is_per_event_not_batch_maximum(monkeypatch):
    """Review round: a batch carrying an exhausted event (attempts=3 after
    claim) and a fresh one (attempts=1) must NOT dead-letter both - the
    exhausted event settles 'dead', the fresh one stays pending with its
    remaining budget."""
    agent_row = await _agent()
    old = await queue_event(agent_row)
    fresh = await queue_event(agent_row)

    async def open_db_write(sql, params):
        from backend.db.database import open_db
        async with open_db() as db:
            await db.execute(sql, params)
            await db.commit()

    # Drive the OLD event to the cap (attempts=3) while the fresh one
    # stays at 0: a failing drain bumps both, then we hand-set the fresh
    # row's attempts back so the next claim sees [3, 1].
    async def always_fail(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (0, 5))
    await sched.drain_agent(agent_row["id"], manual=True)  # attempts=1
    await open_db_write(
        "UPDATE agent_events SET attempts = 2 WHERE id = ?", (old["id"],)
    )
    # Manual: the first failure parked both rows behind the backoff; the
    # park gates the AUTOMATIC scan only, this test drives the cap itself.
    await sched.drain_agent(agent_row["id"], manual=True)  # old=3, fresh=2
    rows = {r["id"]: r for r in await get_agent_events(agent_row["id"])}
    assert rows[old["id"]]["state"] == "dead"
    assert rows[fresh["id"]]["state"] == "pending", (
        "the fresh event keeps its budget - the batch maximum must not "
        "dead-letter it"
    )
    assert rows[fresh["id"]]["attempts"] == 2


@pytest.mark.asyncio
async def test_retry_backoff_gates_the_automatic_scan(monkeypatch):
    """Review round: a failed regular batch writes a per-event retry due
    time; the AUTOMATIC scan (get_pending_events) skips it until the backoff
    is due, while a direct drain (manual/operational) re-arms it."""
    agent_row = await _agent()
    await queue_event(agent_row)

    async def always_fail(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))
    await sched.drain_agent(agent_row["id"])  # fails, parks ~5 min out

    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending"
    assert rows[0]["retry_after"] is not None, "the failure must park the event"

    # The automatic scan is gated: nothing eligible right now.
    assert await get_pending_events(agent_row["id"], MAX_EVENT_ATTEMPTS) == []
    # A MANUAL drain re-arms the park (the park gates the AUTOMATIC scan;
    # an automatic drain must NOT clear it - a fresh arrival would
    # otherwise early-retry the parked event in the same batch).
    async def succeed(cid, prompt, workspace, **kw):
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", succeed)
    await sched.drain_agent(agent_row["id"])  # automatic: park stands
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending", (
        "an automatic drain must not early-retry a parked event"
    )
    await sched.drain_agent(agent_row["id"], manual=True)
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "drained"


@pytest.mark.asyncio
async def test_startup_reconciles_exhausted_pending_events(monkeypatch):
    """Review round: a claim that committed its bump before a process stop
    leaves a row 'pending' AT the cap - neither selection path can pick it
    up again. Startup reconciliation settles it 'dead' with a log line."""
    agent_row = await _agent()
    await queue_event(agent_row)
    from backend.db.database import open_db

    async with open_db() as db:
        await db.execute(
            "UPDATE agent_events SET attempts = ? WHERE agent_id = ?",
            (MAX_EVENT_ATTEMPTS, agent_row["id"]),
        )
        await db.commit()

    async def never(cid, prompt, workspace, **kw):  # pragma: no cover
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", never)
    await sched.startup_roll_forward()
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "dead", (
        "an exhausted pending row is reconciled to dead at startup"
    )
    # And it is never re-drained.
    assert await get_pending_events(agent_row["id"], MAX_EVENT_ATTEMPTS) == []


@pytest.mark.asyncio
async def test_failed_one_shot_is_not_retried_by_the_automatic_scan(monkeypatch):
    """Review round: a failed one-shot stays pending (durable) but the
    AUTOMATIC scan must not re-admit it - a new manual press re-arms it.
    A paused agent's one grant must not become unattended retries."""
    agent_row = await _agent(enabled=0)
    # #1314: the one_shot grant is produced directly (the machinery's own
    # admission path - the API press fires directly now).
    from backend.db.database import add_agent_event

    await add_agent_event(
        "run_now", f"run_now_oneshot:{agent_row['id']}:t1",
        agent_row["id"], "one-shot work",
    )

    async def always_fail(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    await sched.drain_agent(agent_row["id"])  # the one grant fails

    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending", "the one-shot stays durable"
    # The manual-only gate is set (#1261 review): the failed grant is
    # non-expiring manual-only eligibility, not a time-gated park.
    assert rows[0]["manual_required"] == 1
    # The automatic scan is gated: the grant is not re-admitted on its own.
    assert await get_pending_events(
        agent_row["id"], MAX_EVENT_ATTEMPTS, oneshot=True
    ) == []
    # A manual re-press clears the park at the producer (#1261 review):
    # the machinery's clear path re-arms the grant directly.
    from backend.db.database import clear_events_retry_park

    await clear_events_retry_park(agent_row["id"], oneshot_only=True)
    rows = await get_agent_events(agent_row["id"])
    gated = [r for r in rows if r["manual_required"] == 1]
    assert gated == [], "the manual re-press cleared the gate"


@pytest.mark.asyncio
async def test_fresh_arrival_during_backoff_does_not_early_retry_parked(
    monkeypatch,
):
    """Review round (bot): a fresh arrival while a batch is parked must
    not drag the parked event into the automatic claim - the arrival
    claims ONLY its own eligible rows."""
    agent_row = await _agent()
    await queue_event(agent_row)

    async def always_fail(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))
    await sched.drain_agent(agent_row["id"])  # event parks ~5 min out

    fresh = await queue_event(agent_row)  # a new arrival lands mid-park
    claimed = await claim_pending_events(agent_row["id"])
    assert [e["id"] for e in claimed] == [fresh["id"]], (
        "the automatic claim takes the fresh row only - the parked "
        "event stays behind its retry gate"
    )


@pytest.mark.asyncio
async def test_retry_due_becomes_selectable_after_the_backoff(monkeypatch):
    """Review round (bot): once the backoff is due, the AUTOMATIC scan
    re-admits the parked event - and the stored due time is in the
    SQLite-canonical shape (space separator, no offset), the exact
    format datetime('now') compares against."""
    agent_row = await _agent()
    await queue_event(agent_row)

    async def always_fail(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))
    await sched.drain_agent(agent_row["id"])  # fails, parks out

    rows = await get_agent_events(agent_row["id"])
    due = rows[0]["retry_after"]
    # Canonical SQLite shape: 'YYYY-MM-DD HH:MM:SS' (no 'T', no offset) -
    # a T-separated string sorts before any space-separated now, so the
    # park would never expire (and an offset-bearing string shifts the
    # comparison).
    assert "T" not in due and "+" not in due, (
        f"retry_after must be SQLite-canonical, got {due!r}"
    )

    # Backdate the park past due: the automatic scan now selects it.
    from backend.db.database import open_db

    async with open_db() as db:
        await db.execute(
            "UPDATE agent_events SET retry_after = datetime('now', '-1 minute')"
            " WHERE agent_id = ?",
            (agent_row["id"],),
        )
        await db.commit()
    eligible = await get_pending_events(agent_row["id"], MAX_EVENT_ATTEMPTS)
    assert len(eligible) == 1, "a due park is selectable again"


@pytest.mark.asyncio
async def test_expired_one_shot_park_never_re_admits_by_itself(monkeypatch):
    """Review round (bot): the one-shot posture is NON-EXPILING
    manual-only eligibility - even with any park horizon long past, the
    automatic drain through _drain_pass must not retry the failed
    one-shot: the run count and attempt count do not change. Only a
    manual re-press (API rearm) re-admits it."""
    agent_row = await _agent(enabled=0)
    # #1314: the one_shot grant is produced directly (the machinery's own
    # admission path - the API press fires directly now).
    from backend.db.database import add_agent_event

    await add_agent_event(
        "run_now", f"run_now_oneshot:{agent_row['id']}:t1",
        agent_row["id"], "one-shot work",
    )

    calls = []

    async def always_fail(cid, prompt, workspace, **kw):
        calls.append(1)
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    await sched.drain_agent(agent_row["id"])  # the one grant fails
    assert len(calls) == 1

    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["state"] == "pending"
    assert rows[0]["manual_required"] == 1, (
        "the failed one-shot carries the non-expiring manual-only gate"
    )
    attempts_before = rows[0]["attempts"]

    # The bot's expiry scenario: any retry_after horizon passes while
    # the gate stands. The automatic drain pass must not re-admit it.
    from backend.db.database import open_db

    async with open_db() as db:
        await db.execute(
            "UPDATE agent_events SET retry_after = datetime('now', '-1 minute')"
            " WHERE agent_id = ?",
            (agent_row["id"],),
        )
        await db.commit()
    # An explicit automatic drain (the paused agent's one-shot shape)
    # claims NOTHING while the gate stands - no run, no attempt bump.
    await sched.drain_agent(agent_row["id"])
    assert len(calls) == 1, "the automatic drain never re-ran the grant"
    rows = await get_agent_events(agent_row["id"])
    assert rows[0]["attempts"] == attempts_before, (
        "the attempt count does not change without a manual re-press"
    )
    # And the automatic _drain_pass scan selects nothing either.
    assert await get_pending_events(
        agent_row["id"], MAX_EVENT_ATTEMPTS, oneshot=True
    ) == []

    # A manual re-press clears the park at the producer (#1261 review):
    # the machinery's clear path re-arms the grant directly.
    from backend.db.database import clear_events_retry_park

    await clear_events_retry_park(agent_row["id"], oneshot_only=True)
    rows = await get_agent_events(agent_row["id"])
    gated = [r for r in rows if r["manual_required"] == 1]
    assert gated == [], "the manual re-press cleared the manual-only gate"
    eligible = await get_pending_events(
        agent_row["id"], MAX_EVENT_ATTEMPTS, oneshot=True
    )
    # The failed grant is eligible again after the clear.
    assert len(eligible) == 1
