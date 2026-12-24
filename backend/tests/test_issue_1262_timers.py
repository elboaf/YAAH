"""Follow-up timers (issue #1262) - the nine acceptance criteria settled in
the grill round.

#1314 re-scope: the CREATED agent surface no longer drains an inbox, so
the timer->inbox fire path is retired for created agents (a due timer
cancels with the creator's note). The fire ADMIT machinery
(fire_timer_event + the dormant admission branch in produce_timer_fires)
stays for #1318's attendant surface; the tests below pin the NEW
posture, and the dormant machinery's own depth/dedupe contracts stay
covered through the producer helpers directly.

- cap enforcement (11th refused, run continues)
- min-interval refusal
- busy-postpone (fire pushed +60s, fires on next free tick)
- restart durability (timer row + pending event survive)
- depth guard (depth-5 refused; depth carries row -> event)
- cross-agent targeting (event in target's inbox, source agent recorded,
  creator's cap charged)
- depth-carry through dispatched runs
- cancel/list (own pending only)
- target-death cancel (timer cancelled with creator note when the target
  conversation is deleted)
"""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from backend.agent import scheduler as sched
from backend.agent.scheduler import timer_source_id
from backend.agent.scheduler import (
    timer_fire_payload,
    timer_event_meta,
)
from backend.db.database import fire_timer_event
from backend.agent.tools import (
    CANCEL_TIMER_TOOL,
    LIST_TIMERS_TOOL,
    SET_FOLLOWUP_TOOL,
    execute_tool,
)
from backend.db.database import (
    TIMER_MAX_DEPTH,
    TIMER_PENDING_CAP,
    add_agent_event,
    add_timer,
    cancel_timers_for_agents,
    cancel_timers_for_target_conversation,
    count_pending_timers,
    create_agent,
    create_conversation,
    get_agent,
    get_agent_events,
    get_due_timers,
    get_messages,
    get_timer,
    list_pending_timers,
    settle_timer,
)
from backend.tests.test_scheduler import make_agent


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


async def _agent(conv=None, **kw):
    if conv is None:
        conv = await create_conversation("agent chat", chat_type="agent")
    return await create_agent(make_agent(conversation_id=conv, **kw))


async def _set_followup(conversation_id, timer_depth=0, **arguments):
    """Call set_followup through the real dispatch funnel (the injection
    point the loop uses). timer_depth mirrors what drain_agent injects:
    the dispatched run's advanced chain depth."""
    return await execute_tool(
        SET_FOLLOWUP_TOOL, arguments, "C:/ws",
        conversation_id=conversation_id, timer_depth=timer_depth,
    )


# ------------------------------------------------------------- cap + bounds


@pytest.mark.asyncio
async def test_cap_enforcement_eleventh_refused_and_run_continues():
    """AC: cap of 10 pending timers per agent; the 11th is refused with a
    clear note and the run continues (the refusal is a tool result, not an
    exception)."""
    agent_row = await _agent()
    for i in range(TIMER_PENDING_CAP):
        res = await _set_followup(
            agent_row["conversation_id"], minutes=10, note=f"timer {i}"
        )
        assert "timer_id" in res, res
    # The cap is charged to the CREATOR.
    assert await count_pending_timers(agent_row["id"]) == TIMER_PENDING_CAP
    res = await _set_followup(
        agent_row["conversation_id"], minutes=10, note="one too many"
    )
    assert "error" in res
    assert "Cap reached" in res["error"]
    # Still exactly the cap - nothing slipped through.
    assert await count_pending_timers(agent_row["id"]) == TIMER_PENDING_CAP


@pytest.mark.asyncio
async def test_min_interval_refusal():
    """AC: minimum 5 minutes (the scheduler's MIN_INTERVAL_MINUTES); below
    it the timer is refused with a clear note."""
    agent_row = await _agent()
    res = await _set_followup(
        agent_row["conversation_id"], minutes=1, note="too soon"
    )
    assert "error" in res
    assert "Minimum follow-up interval" in res["error"]
    assert await count_pending_timers(agent_row["id"]) == 0
    # Exactly the minimum is accepted.
    res = await _set_followup(
        agent_row["conversation_id"], minutes=5, note="just enough"
    )
    assert "timer_id" in res


@pytest.mark.asyncio
async def test_note_required_and_capped():
    """Decision 7: note required, verbatim, capped ~2000 chars."""
    agent_row = await _agent()
    res = await _set_followup(agent_row["conversation_id"], minutes=10, note="  ")
    assert "error" in res
    long_note = "x" * 2500
    res = await _set_followup(
        agent_row["conversation_id"], minutes=10, note=long_note
    )
    assert "timer_id" in res
    row = await get_timer(res["timer_id"])
    assert row["note"] == "x" * 2000  # capped at TIMER_NOTE_MAX_CHARS


@pytest.mark.asyncio
async def test_non_agent_chat_has_no_timer_surface():
    """Timers are the agent's surface: an interactive chat's conversation
    has no pinned agent, so set_followup refuses with a clear note."""
    conv = await create_conversation("interactive", chat_type="chat")
    res = await _set_followup(conv, minutes=10, note="nope")
    assert "error" in res
    assert "agent tool" in res["error"]


# ------------------------------------------------------------------- firing


@pytest.mark.asyncio
async def test_due_timer_cancels_with_the_creator_note():
    """#1314 re-scope: a created agent has no inbox, so a due timer does
    NOT fire an event - it cancels and the creator gets the note (the
    dead-target posture). The timer row flips to 'cancelled'."""
    agent_row = await _agent()
    res = await _set_followup(
        agent_row["conversation_id"], minutes=5, note="come back to this"
    )
    timer_id = res["timer_id"]
    # Not due yet: nothing happens.
    assert await get_due_timers(_now_utc()) == []
    # Force due: the fire pass reads fire_at <= now.
    from backend.db import database

    async with database.open_db() as db:
        await db.execute(
            "UPDATE timers SET fire_at = ? WHERE id = ?",
            (("2000-01-01 00:00:00"), timer_id),
        )
        await db.commit()
    fired = await sched.produce_timer_fires()
    assert fired == 0  # nothing fires into a created agent's inbox
    row = await get_timer(timer_id)
    assert row["state"] == "cancelled"
    events = [
        e for e in await get_agent_events(agent_row["id"])
        if e["source"] == "timer"
    ]
    assert events == []  # no inbox event for a created agent
    # The creator's transcript carries the note.
    messages = await get_messages(agent_row["conversation_id"])
    assert any("v1 direct-fire path" in (m.get("content") or "")
               for m in messages)
    # #1319 review: the retirement note never claims the target
    # conversation is gone - the agent's chat is alive (v1 direct fire).
    assert not any("conversation is gone" in (m.get("content") or "")
                   for m in messages)


@pytest.mark.asyncio
async def test_due_timer_cancels_even_when_the_target_is_busy(monkeypatch):
    """#1314 re-scope: the busy-postpone posture rode the inbox fire - a
    created agent's due timer cancels regardless of busyness (nothing
    would ever drain the event anyway)."""
    agent_row = await _agent()
    res = await _set_followup(
        agent_row["conversation_id"], minutes=5, note="while busy"
    )
    timer_id = res["timer_id"]
    from backend.db import database

    async with database.open_db() as db:
        await db.execute(
            "UPDATE timers SET fire_at = ? WHERE id = ?",
            (("2000-01-01 00:00:00"), timer_id),
        )
        await db.commit()
    # Even with the target busy, the due timer cancels - no postpone
    # (the busy branch of the producer pass is dormant machinery now).
    monkeypatch.setattr(
        "backend.agent.loop.agent_is_running", lambda cid: True
    )
    fired = await sched.produce_timer_fires()
    assert fired == 0
    row = await get_timer(timer_id)
    assert row["state"] == "cancelled"
    events = [
        e for e in await get_agent_events(agent_row["id"])
        if e["source"] == "timer"
    ]
    assert events == []


@pytest.mark.asyncio
async def test_restart_durability_timer_row_and_pending_event_survive():
    """AC: restart durability - the timer row and a pending fire event are
    durable rows; a 'restart' (in-memory state gone) leaves both readable
    and the event still drains."""
    agent_row = await _agent()
    timer = await add_timer(
        agent_row["id"], agent_row["id"],
        (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
        "survive the restart",
    )
    event = await add_agent_event(
        "timer", f"timer:{timer['id']}", agent_row["id"], "fire payload"
    )
    # "Restart": every in-memory structure is gone; the rows are not.
    sched._draining.clear()
    row = await get_timer(timer["id"])
    assert row is not None and row["state"] == "pending"
    events = await get_agent_events(agent_row["id"])
    assert any(e["id"] == event["id"] and e["state"] == "pending" for e in events)


# --------------------------------------------------------------- depth guard


@pytest.mark.asyncio
async def test_depth_guard_depth_5_refused():
    """AC: depth-5 refused with a clear note; the run continues (a tool
    result, not an exception)."""
    agent_row = await _agent()
    res = await execute_tool(
        SET_FOLLOWUP_TOOL,
        {"minutes": 10, "note": "too deep"},
        "C:/ws",
        conversation_id=agent_row["conversation_id"],
        timer_depth=TIMER_MAX_DEPTH,
    )
    assert "error" in res
    assert "chain depth" in res["error"]
    assert await count_pending_timers(agent_row["id"]) == 0
    # Depth 4 (one below the cap) is accepted.
    res = await execute_tool(
        SET_FOLLOWUP_TOOL,
        {"minutes": 10, "note": "deep enough"},
        "C:/ws",
        conversation_id=agent_row["conversation_id"],
        timer_depth=TIMER_MAX_DEPTH - 1,
    )
    assert "timer_id" in res
    row = await get_timer(res["timer_id"])
    assert row["depth"] == TIMER_MAX_DEPTH - 1


@pytest.mark.asyncio
async def test_depth_carries_row_to_event_and_through_dispatched_run():
    """AC: depth carries row -> event, and a timer-dispatched run creates
    depth+1 timers (the batch depth rides into run_agent and back into
    set_followup)."""
    agent_row = await _agent()
    timer = await add_timer(
        agent_row["id"], agent_row["id"],
        (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
        "deep timer", depth=2,
    )
    # Row -> event: the fire payload carries the depth. #1314: the tick
    # cancels a created agent's timer, so the event is produced through
    # the dormant admission machinery directly (the contract #1318 will
    # reuse) - fire_timer_event + the payload/meta helpers.
    event = await fire_timer_event(
        timer["id"], timer_source_id(timer["id"]), agent_row["id"],
        timer_fire_payload(timer, agent_row),
        meta=timer_event_meta(timer),
    )
    assert event is not None
    events = [event]
    assert "depth 2" in events[0]["payload"]
    # Event -> batch depth: the drain's batch resolver reads the RAW carry
    # back; the +1 hop advance happens in drain_agent, not in the resolver.
    assert sched._batch_timer_depth(events) == 2
    # Mixed batch: the maximum wins (the chain can only grow).
    slot_like = {"source": "slot", "payload": "no depth here"}
    assert sched._batch_timer_depth([slot_like, events[0]]) == 2
    assert sched._batch_timer_depth([slot_like]) == 0


def test_drain_hop_advances_depth_exactly_once(monkeypatch):
    """Review round finding: the depth must advance ONCE per timer hop.
    The advance lives in drain_agent: a batch carrying a depth-N timer
    event runs at N+1; a batch with no timer event stays at 0. A chain
    starting at 0 therefore climbs 0->1->2... and the depth-5 guard in
    set_followup can stop it."""
    import inspect

    monkeypatch  # unused hook kept for call-signature stability
    src = inspect.getsource(sched.drain_agent)
    # The hop boundary is the single place the advance happens: a batch
    # holding ANY timer event runs at max(carry) + 1 (presence, not a
    # nonzero carry - a depth-0 event carries 0 and must still advance).
    assert '_batch_timer_depth(claimed) + 1' in src
    assert 'if any(e.get("source") == "timer" for e in claimed)' in src
    # The advanced depth is what the dispatched run receives.
    assert "timer_depth=turn_timer_depth" in src
    # Depth math itself: raw carry + 1 for timer batches, 0 without.
    timer_event = {"source": "timer", "meta": '{"timer_depth": 2}'}
    raw = sched._batch_timer_depth([timer_event])
    assert raw == 2
    has_timer = any(e.get("source") == "timer" for e in [timer_event])
    assert (raw + 1 if has_timer else 0) == 3
    zero_event = {"source": "timer", "meta": '{"timer_depth": 0}'}
    raw_z = sched._batch_timer_depth([zero_event])
    assert raw_z == 0
    assert (raw_z + 1 if any(e.get("source") == "timer" for e in [zero_event]) else 0) == 1
    slot_batch = [{"source": "slot", "payload": "x"}]
    assert not any(e.get("source") == "timer" for e in slot_batch)


@pytest.mark.asyncio
async def test_depth_chain_terminates_at_max_depth():
    """Review round finding: a self-sustaining chain starting at depth 0
    terminates. Simulate the full row -> event -> batch-depth ->
    set_followup loop until the guard fires."""
    agent_row = await _agent()
    # The FIRST hop: a human-initiated run (depth 0) creates the first
    # depth-0 timer. Each later hop's run depth comes from the drain's
    # hop math below.
    run_depth = 0
    for _ in range(20):
        res = await _set_followup(
            agent_row["conversation_id"], timer_depth=run_depth,
            minutes=10, note=f"hop {run_depth}",
        )
        if "error" in res:
            # The guard fires when the RUN's depth is at the maximum.
            assert f"Timer chain depth {run_depth} is at the maximum" in res["error"]
            break
        timer = await get_timer(res["timer_id"])
        # Row stores the run's depth verbatim (the advance happened at the
        # drain boundary before this run started).
        assert timer["depth"] == run_depth, (run_depth, res, dict(timer))
        # Fire -> event -> batch carry.
        from backend.db import database

        async with database.open_db() as db:
            await db.execute(
                "UPDATE timers SET fire_at = ? WHERE id = ?",
                (("2000-01-01 00:00:00"), timer["id"]),
            )
            await db.commit()
        # #1314: the hop's fire goes through the dormant admission
        # machinery directly (the tick cancels a created agent's timer;
        # the machinery contract is what the chain pins).
        event = await fire_timer_event(
            timer["id"], timer_source_id(timer["id"]), agent_row["id"],
            timer_fire_payload(timer, agent_row),
            meta=timer_event_meta(timer),
        )
        assert event is not None, "fire event must exist for the hop"
        pending = [event]
        raw = sched._batch_timer_depth(pending[-1:])
        # The drain's hop math (drain_agent): a batch holding a timer
        # event dispatches its run at carry + 1 (presence-based: a
        # depth-0 event still advances). The chain reads 0 -> 1 -> 2 ...
        # and set_followup refuses once the run depth hits 5.
        run_depth = raw + 1 if pending else 0
    else:
        pytest.fail("depth chain never hit the guard")
    assert run_depth == TIMER_MAX_DEPTH


# --------------------------------------------------------- cross-agent timer


@pytest.mark.asyncio
async def test_cross_agent_targeting_event_in_target_inbox_creator_cap_charged():
    """AC: an agent may target another agent's conversation; the fire event
    lands in the TARGET's inbox, the source agent is recorded on the timer,
    and the creator's cap is charged."""
    suffix = uuid.uuid4().hex[:6]
    creator = await _agent(name=f"creator-{suffix}")
    target = await _agent(name=f"target-{suffix}")
    res = await _set_followup(
        creator["conversation_id"],
        minutes=10,
        note="ping the target",
        target_agent=target["name"],
    )
    assert "timer_id" in res, res
    row = await get_timer(res["timer_id"])
    assert row["creator_agent_id"] == creator["id"]
    assert row["target_agent_id"] == target["id"]
    # Decision 8: the creator's cap is charged - the tool caller owns the
    # timer, however aimed.
    assert await count_pending_timers(creator["id"]) == 1
    assert await count_pending_timers(target["id"]) == 0
    # Fire: the event lands in the TARGET's inbox.
    from backend.db import database

    async with database.open_db() as db:
        await db.execute(
            "UPDATE timers SET fire_at = ? WHERE id = ?",
            (("2000-01-01 00:00:00"), row["id"]),
        )
        await db.commit()
    # #1314: the fire goes through the dormant admission machinery
    # directly (the tick cancels a created agent's timer).
    event = await fire_timer_event(
        row["id"], timer_source_id(row["id"]), target["id"],
        timer_fire_payload(row, creator),
        meta=timer_event_meta(row),
    )
    assert event is not None
    target_events = [event]
    assert "ping the target" in target_events[0]["payload"]
    # The source agent is recorded in the payload (decision 7).
    assert creator["name"] in target_events[0]["payload"]


@pytest.mark.asyncio
async def test_interactive_chat_target_refused():
    """Decision 2: interactive-chat targets are refused with a clear note
    until the outbox exists."""
    agent_row = await _agent()
    chat_conv = await create_conversation("human chat", chat_type="chat")
    res = await _set_followup(
        agent_row["conversation_id"],
        minutes=10,
        note="aim at a human chat",
        target_agent=str(chat_conv),
    )
    # A bare conversation id is not an agent name/id: unknown target.
    assert "error" in res


# ------------------------------------------------------------- cancel / list


@pytest.mark.asyncio
async def test_cancel_and_list_own_pending_only():
    """AC: cancel_timer works only on the caller's own pending timers;
    list_timers shows the caller's own pending timers (id, fire_at, note
    preview, depth), including cross-agent ones the caller created."""
    suffix = uuid.uuid4().hex[:6]
    creator = await _agent(name=f"creator-{suffix}")
    other = await _agent(name=f"other-{suffix}")
    res_a = await _set_followup(
        creator["conversation_id"], minutes=10, note="mine a"
    )
    res_b = await _set_followup(
        creator["conversation_id"], minutes=20, note="mine b"
    )
    res_c = await _set_followup(other["conversation_id"], minutes=30, note="theirs")
    # list: the creator sees its OWN two (incl. any cross-agent ones it
    # created), never the other agent's.
    listed = await execute_tool(
        LIST_TIMERS_TOOL, {}, "C:/ws",
        conversation_id=creator["conversation_id"],
    )
    ids = {t["id"] for t in listed["timers"]}
    assert ids == {res_a["timer_id"], res_b["timer_id"]}
    t = listed["timers"][0]
    assert set(t) >= {"id", "fire_at", "note_preview", "depth"}
    # cancel: the caller's own pending timer cancels.
    res = await execute_tool(
        CANCEL_TIMER_TOOL, {"id": res_a["timer_id"]}, "C:/ws",
        conversation_id=creator["conversation_id"],
    )
    assert res.get("cancelled") == res_a["timer_id"]
    # cancel: a FOREIGN timer is refused (the other agent's).
    res = await execute_tool(
        CANCEL_TIMER_TOOL, {"id": res_c["timer_id"]}, "C:/ws",
        conversation_id=creator["conversation_id"],
    )
    assert "error" in res
    assert (await get_timer(res_c["timer_id"]))["state"] == "pending"
    # cancel: an already-cancelled timer is refused the second time.
    res = await execute_tool(
        CANCEL_TIMER_TOOL, {"id": res_a["timer_id"]}, "C:/ws",
        conversation_id=creator["conversation_id"],
    )
    assert "error" in res


@pytest.mark.asyncio
async def test_goal_mode_cancellation_hook():
    """Decision 11: the cancellation hook goal mode calls cancels the
    agent's pending timers (creator-side accounting)."""
    agent_row = await _agent()
    await _set_followup(agent_row["conversation_id"], minutes=10, note="doomed")
    await _set_followup(agent_row["conversation_id"], minutes=20, note="doomed 2")
    assert await count_pending_timers(agent_row["id"]) == 2
    flipped = await cancel_timers_for_agents([agent_row["id"]])
    assert flipped == 2
    assert await count_pending_timers(agent_row["id"]) == 0
    rows = await list_pending_timers(agent_row["id"])
    assert rows == []


# ------------------------------------------------------------- target death


@pytest.mark.asyncio
async def test_target_death_cancels_with_creator_note():
    """AC: when the target conversation is deleted before a pending timer
    fires, the timer flips to 'cancelled' with a note on the creator's
    transcript - never silently FK-cascaded, never delivered."""
    # Unique names: the shared suite DB keeps earlier tests' agents, and
    # _resolve_timer_target matches by name first.
    suffix = uuid.uuid4().hex[:6]
    creator = await _agent(name=f"creator-{suffix}")
    target = await _agent(name=f"target-{suffix}")
    res = await _set_followup(
        creator["conversation_id"],
        minutes=10,
        note="will never fire",
        target_agent=target["name"],
    )
    timer_id = res["timer_id"]
    # The delete path: cancel first, then note (same order as the endpoint).
    doomed = await cancel_timers_for_target_conversation(
        target["conversation_id"]
    )
    assert [t["id"] for t in doomed] == [timer_id]
    row = await get_timer(timer_id)
    assert row["state"] == "cancelled"
    await sched._note_target_gone(row, "target conversation deleted")
    # The note landed on the CREATOR's transcript.
    messages = await get_messages(creator["conversation_id"])
    notes = [m for m in messages if "cancelled" in (m.get("content") or "")]
    assert notes, "creator transcript carries the target-death note"
    assert "target conversation deleted" in notes[-1]["content"]
    # And the fire pass never delivers it.
    from backend.db import database

    async with database.open_db() as db:
        await db.execute(
            "UPDATE timers SET fire_at = ? WHERE id = ?",
            (("2000-01-01 00:00:00"), timer_id),
        )
        await db.commit()
    fired = await sched.produce_timer_fires()
    assert fired == 0
    assert not [
        e for e in await get_agent_events(target["id"])
        if e["source"] == "timer"
    ]


# ------------------------------------------- dispatch-path forwarding (review)


@pytest.mark.asyncio
async def test_wrapper_forwards_conversation_id_for_all_timer_tools(monkeypatch):
    """Review finding: the loop wrapper (_execute_with_progress) must
    forward the chat id for EVERY timer tool, not just set_followup -
    list_timers/cancel_timer resolve the creator from the same pinned
    agent. The existing timer tests call execute_tool directly and would
    bypass a wrapper-level regression."""
    import asyncio

    from backend.agent import loop as loop_mod

    agent_row = await _agent()
    seen: dict = {}

    async def fake_execute(name, arguments, workspace, **kwargs):
        seen[name] = kwargs
        return {"ok": True}

    monkeypatch.setattr(loop_mod, "execute_tool", fake_execute)
    for tool in (SET_FOLLOWUP_TOOL, LIST_TIMERS_TOOL, CANCEL_TIMER_TOOL):
        box: dict = {}
        async for _ in loop_mod._execute_with_progress(
            tool, {}, "C:/ws", "call-1", box,
            conversation_id=agent_row["conversation_id"], timer_depth=3,
        ):
            pass
        assert box.get("result") == {"ok": True}
        assert seen[tool].get("conversation_id") == agent_row["conversation_id"], tool
        # timer_depth rides ONLY set_followup (decision 4).
        if tool == SET_FOLLOWUP_TOOL:
            assert seen[tool].get("timer_depth") == 3
        else:
            assert "timer_depth" not in seen[tool]


@pytest.mark.asyncio
async def test_sub_agent_timer_calls_carry_parent_depth(monkeypatch, tmp_path):
    """#1262 built the delegated timer leg: the parent's chain depth rode
    spawn_batch -> run_sub_agent -> the child's execute_tool, so a
    delegated set_followup could not reset the chain to depth 0.

    #1321 round-2 review (issue ruling 5) withdrew that surface: the
    delegated schema set never carries the timer tools, and the #188
    execution-time allowlist refuses a scripted or replayed call BEFORE
    execute_tool - a delegated timer call can never execute, so it can
    never mint a timer on the parent's forwarded conversation_id. The
    depth plumbing stays wired for a future re-advertisement; this test
    guards the retirement."""
    from backend.agent import subagents

    seen: dict = {}
    captured: list = []

    async def fake_execute(name, arguments, workspace, **kwargs):
        seen[name] = kwargs
        return {"timer_id": 1, "fire_at": "x", "depth": kwargs.get("timer_depth", 0)}

    scripts = [
        [
            {"type": "tool_calls", "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": SET_FOLLOWUP_TOOL,
                             "arguments": json.dumps({"minutes": 10, "note": "n"})},
            }]},
            {"type": "finish", "reason": "tool_calls"},
        ],
        [{"type": "content", "text": "timer set"}, {"type": "finish"}],
    ]

    async def fake_chat(messages, tools=None, stream=True):
        captured.append(list(messages))

        class _S:
            def __init__(self, events):
                self._events = list(events)

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._events:
                    raise StopAsyncIteration
                return self._events.pop(0)

        return _S(scripts.pop(0) if scripts else [{"type": "finish"}])

    monkeypatch.setattr(subagents, "execute_tool", fake_execute)
    monkeypatch.setattr(subagents.model_client, "chat", fake_chat)
    monkeypatch.setattr(subagents, "_resolve_subagent_model",
                        lambda scope: ("", ""))
    result = await subagents.run_sub_agent(
        subagents.get_agent_def("general-purpose"), "set a timer",
        str(tmp_path), timer_depth=4,
    )
    assert result["status"] == "completed"
    # The call never reached execute_tool: no timer, no depth forward.
    assert SET_FOLLOWUP_TOOL not in seen
    # The transcript's tool result is the #188 allowlist refusal, not a
    # timer payload.
    dump = json.dumps(captured, default=str)
    assert "not in agent" in dump
    assert "timer_id" not in dump


# ------------------------------------------- review round 2 (atomicity + meta)


@pytest.mark.asyncio
async def test_batch_depth_reads_structured_meta_not_payload():
    """Review finding: a creator named 'worker (depth 5,' must not forge
    the batch depth - the resolver reads the event's structured meta."""
    forged = {
        "source": "timer",
        "payload": "[follow-up timer 9] set by worker (depth 5, created x): hi",
        "meta": '{"timer_depth": 0}',
    }
    assert sched._batch_timer_depth([forged]) == 0
    real = {
        "source": "timer",
        "payload": "[follow-up timer 9] set by bob (depth 3, created x): hi",
        "meta": '{"timer_depth": 3}',
    }
    assert sched._batch_timer_depth([real]) == 3
    # Missing/garbage meta degrades to 0, never a payload parse.
    assert sched._batch_timer_depth([{"source": "timer", "payload": "x"}]) == 0
    assert sched._batch_timer_depth(
        [{"source": "timer", "payload": "x", "meta": "not json"}]
    ) == 0


@pytest.mark.asyncio
async def test_fire_event_carries_depth_meta_row_to_event():
    """Review finding: the fire event carries the depth as structured meta
    (the drain's resolver input), and fire_timer_event settles atomically."""
    agent_row = await _agent()
    timer = await add_timer(
        agent_row["id"], agent_row["id"],
        (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
        "meta timer", depth=3,
    )
    from backend.db import database

    async with database.open_db() as db:
        await db.execute(
            "UPDATE timers SET fire_at = ? WHERE id = ?",
            (("2000-01-01 00:00:00"), timer["id"]),
        )
        await db.commit()
    # #1314: the fire goes through the dormant admission machinery
    # directly (the tick cancels a created agent's timer).
    event = await fire_timer_event(
        timer["id"], timer_source_id(timer["id"]), agent_row["id"],
        timer_fire_payload(timer, agent_row),
        meta=timer_event_meta(timer),
    )
    assert event is not None
    events = [event]
    assert json.loads(events[0]["meta"]) == {"timer_depth": 3}
    assert sched._batch_timer_depth(events) == 3
    row = await get_timer(timer["id"])
    # fire_timer_event admits and settles atomically (decision 5).
    assert row["state"] == "done"


@pytest.mark.asyncio
async def test_cancelled_between_scan_and_admission_queues_nothing(monkeypatch):
    """Review finding: a cancellation that commits after the due scan's
    snapshot must prevent admission - fire_timer_event re-checks pending
    inside the write transaction and refuses."""
    from backend.db import database

    agent_row = await _agent()
    timer = await add_timer(
        agent_row["id"], agent_row["id"], _now_utc(), "race timer", depth=0
    )
    # Simulate the race: cancel commits after get_due_timers fetched the
    # snapshot but before the producer admits the fire.
    assert await database.settle_timer(timer["id"], "cancelled") is True
    event = await database.fire_timer_event(
        timer["id"], sched.timer_source_id(timer["id"]), agent_row["id"],
        "payload", meta=sched.timer_event_meta(timer),
    )
    assert event is None
    assert not [
        e for e in await get_agent_events(agent_row["id"])
        if e["source"] == "timer"
    ]


@pytest.mark.asyncio
async def test_dead_conversation_target_cancels_with_note(monkeypatch):
    """Review finding: a timer whose target conversation was deleted (the
    agent row survives with conversation_id NULL) must cancel with the
    creator note - never queue an event the drain would discard."""
    from backend.db import database

    suffix = uuid.uuid4().hex[:6]
    creator = await _agent(name=f"creator-{suffix}")
    target = await _agent(name=f"target-{suffix}")
    res = await _set_followup(
        creator["conversation_id"],
        minutes=10, note="dead conv", target_agent=target["name"],
    )
    timer_id = res["timer_id"]
    # Delete the conversation only (the agent row survives, conv NULL-ed -
    # the ON DELETE SET NULL shape), then make the timer due.
    async with database.open_db() as db:
        await db.execute(
            "UPDATE agents SET conversation_id = NULL WHERE id = ?",
            (target["id"],),
        )
        await db.execute("DELETE FROM conversations WHERE id = ?",
                         (target["conversation_id"],))
        await db.execute(
            "UPDATE timers SET fire_at = ? WHERE id = ?",
            (("2000-01-01 00:00:00"), timer_id),
        )
        await db.commit()
    fired = await sched.produce_timer_fires()
    assert fired == 0
    row = await get_timer(timer_id)
    assert row["state"] == "cancelled"
    assert not [
        e for e in await get_agent_events(target["id"])
        if e["source"] == "timer"
    ]
    # The creator got the note (best-effort transcript line).
    messages = await get_messages(creator["conversation_id"])
    assert any(
        "target conversation deleted" in (m.get("content") or "")
        for m in messages
    )


@pytest.mark.asyncio
async def test_cap_admission_is_atomic_under_concurrency():
    """Review finding: two concurrent set_followup admissions for the same
    creator cannot both pass the cap - count + insert share one write
    transaction (BEGIN IMMEDIATE serialises them)."""
    from backend.db import database

    agent_row = await _agent()
    # Fill to cap - 1 via the raw insert (the test helper path).
    for i in range(database.TIMER_PENDING_CAP - 1):
        await add_timer(agent_row["id"], agent_row["id"], _now_utc(), f"t{i}")
    # Two concurrent atomic admissions: at most ONE may land (the other
    # sees the cap inside its write transaction).
    results = await asyncio.gather(
        database.add_timer_with_cap(agent_row["id"], agent_row["id"], _now_utc(), "a"),
        database.add_timer_with_cap(agent_row["id"], agent_row["id"], _now_utc(), "b"),
    )
    landed = [r for r in results if r is not None]
    assert len(landed) == 1
    assert await count_pending_timers(agent_row["id"]) == database.TIMER_PENDING_CAP
    # And the next one is refused.
    assert await database.add_timer_with_cap(
        agent_row["id"], agent_row["id"], _now_utc(), "c"
    ) is None


# ------------------------------------------- review round 2 (delete flows)


@pytest.mark.asyncio
async def test_lease_refusal_keeps_timers_pending_and_unnoted():
    """Review finding (main.py:1453): the conversation-delete endpoint's
    lease check + timer cancel + delete are ONE transaction - a held lease
    refuses everything, so timers are never cancelled-but-un-noted."""
    from backend.db import database

    suffix = uuid.uuid4().hex[:6]
    creator = await _agent(name=f"creator-{suffix}")
    target = await _agent(name=f"target-{suffix}")
    res = await _set_followup(
        creator["conversation_id"],
        minutes=10, note="lease-protected", target_agent=target["name"],
    )
    timer_id = res["timer_id"]
    # Hold a lease on the target conversation (counter 1 = the create-time
    # baseline; the acquire succeeds and is what protects the conversation).
    from backend.db.database import RemoteProtocolError, acquire_remote_edit_lease

    await acquire_remote_edit_lease(
        target["conversation_id"],
        database._revision_token(1),
        "tester",
    )
    # The atomic delete refuses with lease_held and rolls back.
    with pytest.raises(RemoteProtocolError) as exc:
        await database.delete_target_with_timer_cancel(target["conversation_id"])
    assert exc.value.code == "lease_held"
    row = await get_timer(timer_id)
    assert row["state"] == "pending"
    # And the conversation + agent survived.
    assert await get_agent(target["id"]) is not None


@pytest.mark.asyncio
async def test_agent_remove_notes_creators_even_when_conv_cleanup_fails(monkeypatch):
    """Review finding (main.py:3146): a conversation-cleanup failure must
    not skip the creators' cancellation notes - the atomic removal commits
    the agent delete + timer cancel and reports the cleanup failure, and
    the notes are sent after the successful removal either way."""
    from backend.db import database

    suffix = uuid.uuid4().hex[:6]
    creator = await _agent(name=f"creator-{suffix}")
    target = await _agent(name=f"target-{suffix}")
    res = await _set_followup(
        creator["conversation_id"],
        minutes=10, note="doomed target", target_agent=target["name"],
    )
    timer_id = res["timer_id"]
    # Simulate a cleanup failure: the conversation DELETE raises inside
    # the transaction; the agent delete + timer cancel still commit.
    real_open_db = database.open_db

    def broken_open_db():
        ctx = real_open_db()

        class _Ctx:
            async def __aenter__(self):
                db = await ctx.__aenter__()

                class _Conn:
                    async def execute(self, sql, params=()):
                        if sql.strip().upper().startswith("DELETE FROM CONVERSATIONS"):
                            raise RuntimeError("cleanup exploded")
                        return await db.execute(sql, params)

                    async def commit(self):
                        return await db.commit()

                    async def rollback(self):
                        return await db.rollback()

                    @property
                    def in_transaction(self):
                        return db.in_transaction

                    def __getattr__(self, name):
                        return getattr(db, name)

                return _Conn()

            async def __aexit__(self, *exc):
                return await ctx.__aexit__(*exc)

        return _Ctx()

    monkeypatch.setattr(database, "open_db", broken_open_db)

    deleted, doomed, conv_failed = await database.delete_agent_with_conv_cleanup(
        target["id"]
    )
    assert deleted is True
    assert conv_failed is True
    assert [t["id"] for t in doomed] == [timer_id]
    # Agent gone (its timer rows cascade with it - the rows the function
    # captured pre-delete are the cancellation record), and the creator
    # gets the note anyway.
    assert await get_agent(target["id"]) is None
    assert await get_timer(timer_id) is None
    from backend.agent.scheduler import _note_target_gone

    for timer in doomed:
        await _note_target_gone(timer, "target agent deleted")
    messages = await get_messages(creator["conversation_id"])
    assert any(
        "target agent deleted" in (m.get("content") or "") for m in messages
    )
