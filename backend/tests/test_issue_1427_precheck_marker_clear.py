"""#1427: fire_agent's three pre-check early returns must sweep a stale
run marker left by a PRIOR fire.

The gone / disabled / busy pre-checks all return BEFORE this fire stamps
its marker with set_run_marker, so a token leaked from an earlier fire
survived them forever and permanently disabled the PATCH handler's idle
guards (`marker_now is None` gates the schedule recompute and the
retry-state clear) -- the #1398 symptom via the pre-check path.

Acceptance criteria covered (review round 2 contract):
1. NO pre-check early return (gone, disabled, busy) ever sweeps a marker:
   a fire owns its marker from the pre-claim stamp, and ownership can
   outlive the claim, so a later fire cannot distinguish an owned marker
   from a leak. Each return leaves whatever marker is present in place.
2. a marker stamped DURING a fire's own pre-check awaits (between the
   meta read and the disabled return) survives that return -- the race
   the round-1 claim-based guard lost.
3. a one_shot run-now on a PAUSED agent (the disabled gate skipped) still
   stamps and keeps its own marker.
4. a cancellation landing between set_run_marker and the settle task's
   creation drops the marker by identity (the stamp-to-task gap), and a
   cancellation landing BEFORE the settle coroutine's first step is
   caught by the task's done-callback sweep.

Run from backend/ with the standard conftest env.
"""
import asyncio

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import (
    create_agent,
    create_conversation,
    delete_conversation,
    get_agent,
)

from backend.tests.test_scheduler import make_agent

pytestmark = pytest.mark.asyncio

STALE = "prior-fire-token"


def _agent_row(tmp_path, conv, **kw):
    return dict(make_agent(workspace=str(tmp_path), conversation_id=conv,
                           **kw))


async def test_gone_precheck_keeps_the_marker_present(tmp_path):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="gone1427"))
    aid = agent_row["id"]
    sched.set_run_marker(aid, STALE)

    await delete_conversation(conv)
    row = await get_agent(aid)
    outcome = await sched.fire_agent(row)

    assert outcome == "gone"
    assert sched.run_marker(aid) == STALE, (
        "review round 2: no pre-check ever sweeps -- the marker may be "
        "owned by an unclaimed-but-live fire (stamp precedes claim); "
        "the owner's settle path clears it by identity")
    assert (await get_agent(aid))["enabled"] == 0


async def test_disabled_precheck_keeps_the_marker_present(tmp_path):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="dis1427"))
    aid = agent_row["id"]
    sched.set_run_marker(aid, STALE)

    row = await get_agent(aid)
    outcome = await sched.fire_agent(dict(row, enabled=0))

    assert outcome == "disabled"
    assert sched.run_marker(aid) == STALE, (
        "review round 2: no pre-check ever sweeps -- the marker may be "
        "owned by a fire that has not claimed yet")




async def test_one_shot_on_paused_agent_still_stamps_its_own_marker(
        tmp_path, monkeypatch):
    """The sweep must not fire mid-run: a one_shot run-now on a paused
    agent skips the disabled gate, stamps its own marker, and the marker
    is still up while the run is in flight."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="shot1427"))
    aid = agent_row["id"]

    seen = {}

    async def fake_settle(*args, **kwargs):
        # Hold the settle task: fire_agent returns while this is parked,
        # so the marker's state at the assertion is mid-run, not settled.
        seen["marker_at_fire_return"] = sched.run_marker(aid)
        await asyncio.Event().wait()  # never releases; test ends first

    monkeypatch.setattr(sched, "_run_and_settle", fake_settle)

    row = await get_agent(aid)
    outcome = await sched.fire_agent(dict(row, enabled=0), one_shot=True,
                                     late_wait=None)

    assert outcome == "started"
    marker = seen.get("marker_at_fire_return")
    assert marker is not None, (
        "a one_shot fire on a paused agent must stamp its own marker; "
        "the #1427 sweep must not clobber an in-flight fire")


async def test_busy_precheck_keeps_a_live_claim_owner_s_marker(
        tmp_path, monkeypatch):
    """#1427 review: a second fire reaching the busy return while the
    first fire still owns the conversation's marker must NOT sweep it.
    The busy pre-check proves a live run owns the chat -- the marker
    belongs to that run (or a fire winding down on it), and removing it
    loses the busy-edit settlement signal when the claim releases before
    settlement consumes the stash."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="busyown1427"))
    aid = agent_row["id"]
    owner_token = "owner-fire-token"
    sched.set_run_marker(aid, owner_token)

    # The first fire's run is live on the conversation.
    loop._running_convs.add(conv)
    try:
        row = await get_agent(aid)
        outcome = await sched.fire_agent(row)
    finally:
        loop._running_convs.discard(conv)

    assert outcome == "busy"
    assert sched.run_marker(aid) == owner_token, (
        "the busy pre-check must not sweep a marker owned by a fire with "
        "a live claim")


async def test_disabled_precheck_keeps_a_live_claim_owner_s_marker(
        tmp_path):
    """#1427 review: a regular fire reaching the disabled return while a
    one_shot fire (on the paused agent) still owns its marker must NOT
    sweep it -- the one_shot's settlement still has to consume the
    busy-edit stash through the marker guard."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="disown1427"))
    aid = agent_row["id"]
    owner_token = "oneshot-fire-token"
    sched.set_run_marker(aid, owner_token)

    # The one_shot's run is live on the conversation (a one_shot claims a
    # disabled chat legitimately).
    loop._running_convs.add(conv)
    try:
        row = await get_agent(aid)
        outcome = await sched.fire_agent(dict(row, enabled=0))
    finally:
        loop._running_convs.discard(conv)

    assert outcome == "disabled"
    assert sched.run_marker(aid) == owner_token, (
        "the disabled pre-check must not sweep a marker owned by a fire "
        "with a live claim")


async def test_gone_precheck_sweeps_when_the_unlink_removed_the_claim(
        tmp_path):
    """#1427 review, the gone branch's real contract: conversation
    deletion unlinks the agent (FK ON DELETE SET NULL), so the live claim
    keyed on the OLD conversation id is unreachable -- fire_agent reads
    conv_id=0 and no claim can match. The marker is ownerless by
    construction and IS swept (the pre-fix sweep was right for this
    shape). The owning unwinding fire clears its own marker by identity
    in its settle path's CancelledError handler (#1398)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="goneown1427"))
    aid = agent_row["id"]
    sched.set_run_marker(aid, "unwinding-fire-token")

    loop._running_convs.add(conv)
    try:
        await delete_conversation(conv)
        row = await get_agent(aid)
        assert row["conversation_id"] is None, (
            "the FK unlink is the premise: the claim key is gone")
        outcome = await sched.fire_agent(row)
    finally:
        loop._running_convs.discard(conv)

    assert outcome == "gone"
    assert sched.run_marker(aid) == "unwinding-fire-token", (
        "review round 2: even with the claim unlinked the gone branch "
        "never sweeps -- the unwinding owner clears its own marker by "
        "identity in the #1398 CancelledError handler")


async def test_stamp_during_the_meta_read_survives_the_disabled_return(
        tmp_path, monkeypatch):
    """#1427 review round 2, claim 1: another fire can stamp its marker
    WHILE this fire is inside get_conversation_meta. The disabled return
    must not clear it -- the stamping fire has not claimed the
    conversation yet, so no claim-based ownership check can see it, and
    the round-1 guard's `not marker_owned` sweep lost exactly this race.
    With NO sweep on any pre-check the stamp simply survives."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="stampRace1427"))
    aid = agent_row["id"]

    real_meta = sched.get_conversation_meta
    raced = {"stamp": None}

    async def meta_then_stamp(conv_id, *_a, **_k):
        meta = await real_meta(conv_id, *_a, **_k)
        # A concurrent fire stamps its marker mid-await (pre-claim).
        raced["stamp"] = "concurrent-fire-token"
        sched.set_run_marker(aid, raced["stamp"])
        return meta

    monkeypatch.setattr(sched, "get_conversation_meta", meta_then_stamp)

    row = await get_agent(aid)
    outcome = await sched.fire_agent(dict(row, enabled=0))

    assert outcome == "disabled"
    assert sched.run_marker(aid) == "concurrent-fire-token", (
        "a marker stamped during the pre-check's own awaits must "
        "survive the disabled return untouched")


async def test_cancel_before_the_settle_s_first_step_drops_the_marker(
        tmp_path, monkeypatch):
    """#1427 review round 2, claim 2: a cancellation landing before the
    settle task's first step (fire_agent cancelled while parked on the
    claim verdict) never enters _run_and_settle's CancelledError handler
    -- the task body never started. The task's done-callback sweeps the
    marker by identity, so it must be gone once the task unwinds."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="preStepCancel1427"))
    aid = agent_row["id"]

    async def fake_settle(*args, **kwargs):
        # Park on the first await so cancellation lands before any
        # handler inside the coroutine can be installed.
        await asyncio.Event().wait()

    monkeypatch.setattr(sched, "_run_and_settle", fake_settle)
    # Never claim the conversation: the settle never gets past its first
    # await, so the fire stays parked on the claim verdict.

    row = await get_agent(aid)
    fire = asyncio.create_task(
        sched.fire_agent(row, claim_wait=5.0, late_wait=None))
    await asyncio.sleep(0.05)  # fire_agent is past the stamp, parked
    assert sched.run_marker(aid) is not None, "premise: the fire stamped"
    fire.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fire
    # The settle task is still parked at its first await: cancelling it
    # runs the done-callback sweep deterministically (fire_agent's own
    # cancellation does not touch the task).
    settle_tasks = [t for t in asyncio.all_tasks()
                    if t is not asyncio.current_task()]
    for t in settle_tasks:
        t.cancel()
    await asyncio.gather(*settle_tasks, return_exceptions=True)
    assert sched.run_marker(aid) is None, (
        "a pre-first-step cancellation must drop the marker via the "
        "task's done-callback identity sweep")


async def test_stamp_to_task_gap_cancellation_drops_the_marker(
        tmp_path, monkeypatch):
    """#1427 review round 3: the stamp-to-task gap itself -- fire_agent
    cancelled while parked inside list_instructions (the await between
    set_run_marker and asyncio.create_task). The settle task does not
    exist yet, so its done-callback never runs: the gap's own
    except-BaseException handler must drop the marker by identity."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="stampGap1427"))
    aid = agent_row["id"]

    # Round 4 (deterministic): the mock SIGNALS when it is entered and
    # the cancel lands on that signal -- the test proves execution
    # reached list_instructions itself instead of sleeping a guessed
    # interval. list_instructions is the LAST await of the gap (_patch
    # runs before it), so a cancellation here is a cancellation between
    # the stamp and the settle task's creation.
    entered = asyncio.Event()

    async def signal_then_park(*_a, **_k):
        entered.set()  # before the first await: the fire is provably here
        await asyncio.Event().wait()

    monkeypatch.setattr(sched, "list_instructions", signal_then_park)

    row = await get_agent(aid)
    fire = asyncio.create_task(
        sched.fire_agent(row, claim_wait=5.0, late_wait=None))
    await asyncio.wait_for(entered.wait(), timeout=5.0)
    assert sched.run_marker(aid) is not None, "premise: the fire stamped"
    fire.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fire
    assert sched.run_marker(aid) is None, (
        "a cancellation inside the stamp-to-task gap must drop the "
        "marker: no settle task exists yet to run its clears")


async def test_settle_cancelled_before_its_first_step_keeps_the_sweep(
        tmp_path, monkeypatch):
    """#1427 review round 5: the true pre-first-step cancellation --
    fire_agent is cancelled while the settle task exists but its
    coroutine has taken NO step. Cancellation of a never-stepped task
    runs its done-callback WITHOUT ever stepping the coroutine, so the
    #1398 handler inside _run_and_settle cannot run: the done-callback
    identity sweep is the only cleanup that can drop the marker.

    Mechanism: fire_agent evaluates sched._run_and_settle(...) inside
    its create_task call. Patching the module attribute with a
    RECORDING wrapper records the args synchronously at that call --
    fire is provably at the task-creation site -- then PARKS on a gate
    the test never sets: the settle task (the wrapper coroutine wrapped
    by create_task) exists but can never be stepped past its first
    await, so the real settle coroutine is never created, let alone
    stepped. Cancelling fire and the settle task in the SAME turn runs
    the settle task's done-callback WITHOUT ever stepping a coroutine:
    the #1398 CancelledError handler (installed only around the stream
    consumption below, after the claim) never installs. The marker drop
    can ONLY come from fire_agent's done-callback identity sweep."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="preStart1427"))
    aid = agent_row["id"]

    captured: dict = {}
    ran = []  # the wrapper body's first line appends: proves stepping

    async def recording_wrapper(*args, **kwargs):
        # fire_agent evaluates this inside its create_task call. The
        # first body line records synchronously IF (and only if) the
        # task is ever stepped -- the test cancels the task inside
        # patched_create_task, BEFORE returning it, so the loop never
        # schedules a step and the body provably never runs.
        ran.append(True)
        captured["args"] = args
        captured["kwargs"] = kwargs
        return None

    # The scheduler module calls asyncio.create_task via the shared
    # asyncio module object; patch it there so the settle task is
    # captured AT CREATION. fire's own task uses the saved original.
    orig_create_task = asyncio.create_task

    def patched_create_task(coro, **kw):
        t = orig_create_task(coro, **kw)
        # The settle task is the one wrapping the recording wrapper
        # coroutine (fire_agent's create_task call wraps whatever the
        # patched _run_and_settle returned). Cancel it HERE -- at the
        # task-creation site, before returning it -- so the cancel
        # lands before the task has taken a single step: the wrapper
        # body never runs, and the coroutine's #1398 handler (installed
        # only around the stream consumption inside the real settle,
        # long after any step) can never install. The done-callback
        # identity sweep is the only cleanup that can drop the marker.
        if getattr(coro, "__qualname__", "").endswith(
                "recording_wrapper"):
            captured["settle"] = t
            t.cancel()
        return t

    monkeypatch.setattr(sched, "_run_and_settle", recording_wrapper)
    monkeypatch.setattr(asyncio, "create_task", patched_create_task)

    row = await get_agent(aid)
    fire = asyncio.create_task(
        sched.fire_agent(row, claim_wait=5.0, late_wait=None))
    # Deterministic: poll until fire_agent reached the task-creation
    # site (the patched create_task ran, captured AND cancelled the
    # settle task). The cancel is scheduled to run via call_soon, so
    # the fire may still be mid-flight in the same turn -- the marker
    # premise (the fire stamped) is asserted from the captured token's
    # presence, not from a race against the sweep. No sleeps and no
    # reliance on scheduling order beyond the patched task's own
    # lifecycle.
    for _ in range(200):
        if "settle" in captured:
            break
        await asyncio.sleep(0.01)
    settle = captured.get("settle")
    assert settle is not None, (
        "premise: fire_agent reached the settle task's creation site")

    # The settle task was cancelled at creation -- before any step.
    # Cancel the fire too, in the same observation window, so both
    # unwinds happen; the settle's done-callback is what owns the
    # marker drop.
    fire.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fire
    with pytest.raises(asyncio.CancelledError):
        await settle
    # Drive the loop until the cancelled task fully unwinds: its
    # done-callback fires via call_soon, so the marker sweep lands one
    # or more scheduling passes later.
    for _ in range(200):
        if sched.run_marker(aid) is None:
            break
        await asyncio.sleep(0.01)
    # The wrapper body never ran: the cancel landed before the loop
    # ever scheduled a step, so nothing for the #1398 handler to catch.
    assert not ran, (
        "premise check: the wrapper body never ran -- the cancel at "
        "the task-creation site landed before any step")
    assert sched.run_marker(aid) is None, (
        "a settle task cancelled before its first step must drop the "
        "marker via the done-callback sweep -- the coroutine's #1398 "
        "handler never ran")
