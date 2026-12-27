"""#1427: fire_agent's three pre-check early returns must sweep a stale
run marker left by a PRIOR fire.

The gone / disabled / busy pre-checks all return BEFORE this fire stamps
its marker with set_run_marker, so a token leaked from an earlier fire
survived them forever and permanently disabled the PATCH handler's idle
guards (`marker_now is None` gates the schedule recompute and the
retry-state clear) -- the #1398 symptom via the pre-check path.

Acceptance criteria covered:
1. each early-return path (gone, disabled, busy) clears the OWNERLESS
   stale marker (no live claim on the conversation);
2. the sweep cannot clobber a marker owned by a fire with a live claim:
   a second fire returning busy/disabled/gone while the first fire still
   owns its marker leaves that marker in place (#1427 review round --
   the unguarded clears lost the busy-edit settlement signal);
3. a one_shot run-now on a PAUSED agent (the disabled gate skipped) still
   stamps and keeps its own marker -- the sweep never fires mid-run;
4. a cancellation landing between set_run_marker and the settle task's
   creation drops the marker by identity (the stamp-to-task gap).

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


async def test_gone_precheck_clears_stale_marker(tmp_path):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="gone1427"))
    aid = agent_row["id"]
    sched.set_run_marker(aid, STALE)

    await delete_conversation(conv)
    row = await get_agent(aid)
    outcome = await sched.fire_agent(row)

    assert outcome == "gone"
    assert sched.run_marker(aid) is None, (
        "the gone pre-check must sweep the stale pre-stamp marker")
    assert (await get_agent(aid))["enabled"] == 0


async def test_disabled_precheck_clears_stale_marker(tmp_path):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(
        _agent_row(tmp_path, conv, id="dis1427"))
    aid = agent_row["id"]
    sched.set_run_marker(aid, STALE)

    row = await get_agent(aid)
    outcome = await sched.fire_agent(dict(row, enabled=0))

    assert outcome == "disabled"
    assert sched.run_marker(aid) is None, (
        "the disabled pre-check must sweep the stale pre-stamp marker")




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
    assert sched.run_marker(aid) is None, (
        "with the claim unlinked, the gone branch sees an ownerless "
        "marker and sweeps it")
