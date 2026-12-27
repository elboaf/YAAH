"""#1420 - purging a LIVE tape buffer must settle it, not just pop it.

`purge_conversation_tape` (#1361's tape half) popped the conversation's
catch-up buffer with a bare `_tape_buffers.pop`. When the buffer was
LIVE (a run mid-flight) and the delete route's cancel is cooperative,
the pop destroyed the tape layer's only running flag while the run's own
finally had not unwound yet: `_tape_snapshot_locked` then answered
`running: True` off the live claim set for a conversation whose row was
already gone - a phantom running run on the run-status surface for the
whole cooperative-unwind window (bounded by the run's current step).

Pinned behaviors (the validation note's acceptance criteria):

  1. `purge_conversation_tape` retires a live, unsettled buffer under
     `_tape_lock` before popping it (running False + settled True - the
     #1182 retirement shape);
  2. the issue's repro, inverted to green: after delete + purge, the
     snapshot across the cooperative-unwind window reads running False
     - driven through the REAL producer (run_agent claims the
     conversation and arms the tape itself; only the claimed body is
     stubbed to block on a gate);
  3. the claim-set side stays owned by the run's own finally - the tape
     layer must not touch it: the purge leaves the claim alone, and the
     run's own unwind releases it (no leak).
"""

import asyncio

import pytest

from backend.agent import loop as loop_mod
from backend.agent import scheduler as scheduler_mod
from backend.db.database import create_conversation, delete_conversation


async def _consume(gen):
    async for _ in gen:
        pass


async def test_purge_settles_a_live_tape_buffer(monkeypatch):
    """Criterion 1, directly: a live unsettled buffer is retired before
    the pop, and the buffer is gone from the map after the purge."""
    cid = await create_conversation("1420-settle-live")

    live = {"seq": 3, "running": True, "events": [], "owner": "interactive"}
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers[cid] = live

    scheduler_mod.purge_conversation_tape(cid)

    # The retirement landed on the buffer object itself.
    assert live["running"] is False
    assert live["settled"] is True
    # And the buffer is dropped: the id-reuse defense still holds.
    with scheduler_mod._tape_lock:
        assert cid not in scheduler_mod._tape_buffers
    # PR #1437 review round: the purge tombstones the id so the public
    # snapshot suppresses the claim fallback during the unwind window.
    assert cid in scheduler_mod._tape_purged


async def test_settled_or_idle_buffers_are_left_alone(monkeypatch):
    """The settle is a no-op for the other buffer shapes: an already
    settled buffer stays settled, and a non-running buffer is not
    touched - the purge only ever retires a live run's flag."""
    cid = await create_conversation("1420-settle-idle")

    settled = {"seq": 1, "running": False, "settled": True,
               "events": [], "owner": "settled"}
    idle = {"seq": 2, "running": False, "events": [], "owner": "interactive"}
    # _tape_lock is NOT reentrant: purge takes the lock itself, so each
    # arm-and-purge pair is two separate locked steps (the arm mirrors
    # what rearm_interactive_tape / the fire stamp leave behind).
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers[cid] = settled
    scheduler_mod.purge_conversation_tape(cid)
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers[cid] = idle
    scheduler_mod.purge_conversation_tape(cid)

    assert settled["running"] is False and settled["settled"] is True
    assert idle["running"] is False and "settled" not in idle
    with scheduler_mod._tape_lock:
        assert cid not in scheduler_mod._tape_buffers
    assert cid in scheduler_mod._tape_purged


async def test_purge_of_a_live_run_clears_the_running_flag(monkeypatch):
    """Criterion 2: the issue's repro inverted to green. The real
    producer arms the tape (running True, claim held); the delete +
    purge runs while the claimed body blocks on a gate; the snapshot in
    that window must read running False."""
    cid = await create_conversation("1420-repro-inverted")

    release = asyncio.Event()
    arrived = asyncio.Event()

    async def fake_claimed(conversation_id, user_text, *a, **kw):
        arrived.set()
        await release.wait()
        if False:  # never yields; the generator body ends here
            yield "{}"

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", fake_claimed)

    run = asyncio.create_task(
        _consume(loop_mod.run_agent(cid, "hello", "", scheduled=True))
    )
    await asyncio.wait_for(arrived.wait(), timeout=5)

    # Real state now: run_agent claimed the conversation and armed the
    # tape with running=True - all production code.
    assert loop_mod.agent_is_running(cid)
    snap_live = scheduler_mod.tape_snapshot(cid)
    assert snap_live["running"] is True  # sanity: the run reads as live
    # The live buffer, captured by identity before the purge: the state
    # the purge must RETIRE (its flags), even though the purge also
    # pops the map entry - a retired buffer object that is no longer in
    # the map can never be misread, and the pop keeps the id-reuse
    # defense (#1361).
    with scheduler_mod._tape_lock:
        buf_live = scheduler_mod._tape_buffers.get(cid)
    assert buf_live is not None and buf_live["running"] is True

    # The delete route's purge (#1361): drops the buffer, cancels the run.
    assert await delete_conversation(cid) is True
    loop_mod.purge_conversation_state(cid, cancel_live_run=True)

    # The conversation row is gone; the run has NOT unwound yet (the
    # claimed body is still blocked on the gate). The tape layer must
    # answer honestly for the window: its own buffer is RETIRED (the
    # #1182 shape - running False, settled True), so a buffer read can
    # never report a live run for the deleted conversation.
    #
    # The claim set legitimately still holds the id here: the run's own
    # finally releases it at its next step boundary, and criterion 3
    # keeps that ownership with the run - the tape layer must not touch
    # it, only never contradict it.
    # The map entry is gone (the id-reuse defense): nothing in the tape
    # map can answer for the deleted conversation.
    with scheduler_mod._tape_lock:
        assert cid not in scheduler_mod._tape_buffers
    # And the buffer the run owned was retired, not left live: its own
    # running flag is False and it carries the #1182 settled shape.
    assert buf_live["running"] is False, (
        f"phantom running run: the purged buffer for {cid} still "
        f"reports running=True after the purge of a DELETED conversation"
    )
    assert buf_live.get("settled") is True, (
        "the purged buffer was not retired into the #1182 settled shape"
    )

    # PR #1437 review round (finding "Assert the public snapshot during
    # cooperative unwind"): the assertions above inspect the REMOVED
    # buffer object; criterion 2 is about the PUBLIC snapshot. The claim
    # set still holds the id here (the run has not unwound), so this is
    # the exact window the tombstone covers: the snapshot must read
    # running False even though agent_is_running(cid) is still True.
    assert loop_mod.agent_is_running(cid), (
        "sanity: the run's own finally has not released the claim yet"
    )
    snap_purged = scheduler_mod.tape_snapshot(cid)
    assert snap_purged["running"] is False, (
        f"phantom running run: tape_snapshot({cid}) reports "
        f"running={snap_purged['running']!r} for a DELETED conversation "
        f"whose run has not unwound yet"
    )

    release.set()
    await asyncio.wait_for(run, timeout=5)

    # Criterion 3: the claim set is the run's own lifecycle - its finally
    # released it, and the tape layer's purge never touched it.
    assert not loop_mod.agent_is_running(cid)
    with scheduler_mod._tape_lock:
        assert cid not in scheduler_mod._tape_buffers
    # The unwind is over: the tombstone is dropped on the next snapshot
    # read (the set stays bounded to ids whose runs are still finishing).
    scheduler_mod.tape_snapshot(cid)
    assert cid not in scheduler_mod._tape_purged


async def test_purged_id_reused_by_a_new_run_reads_as_running(monkeypatch):
    """PR #1437 review round (id-reuse safety of the tombstone): a purged
    id whose row was DELETED and then REUSED by a new conversation must
    never be suppressed - the new run arms the tape, arming clears the
    tombstone, and the snapshot reads running True again."""
    cid = await create_conversation("1420-tombstone-reuse")
    scheduler_mod.purge_conversation_tape(cid)
    assert cid in scheduler_mod._tape_purged

    # The new run on the reused id claims + arms (production code path).
    armed = scheduler_mod.rearm_interactive_tape(cid)
    assert cid not in scheduler_mod._tape_purged
    loop_mod.try_begin_run(cid)
    try:
        snap = scheduler_mod.tape_snapshot(cid)
        assert snap["running"] is True, (
            "a reused rowid's new run was suppressed by the old purge's "
            "tombstone - the id reads as not running forever"
        )
        # And its events land in its own buffer normally.
        assert scheduler_mod._tape_append(
            cid, {"type": "text", "text": "new run"}, expected=armed)
        snap = scheduler_mod.tape_snapshot(cid)
        assert [ev["type"] for ev in snap["events"]] == ["text"]
    finally:
        scheduler_mod.settle_interactive_tape(cid, expected=armed)
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers.pop(cid, None)
            scheduler_mod._tape_purged.pop(cid, None)


async def test_purged_tombstone_drops_at_claim_release_without_a_snapshot(monkeypatch):
    """PR #1437 review round (bot correction, bounded tombstone): the
    tombstone must NOT depend on a later snapshot or id reuse to be
    cleaned up. A purged conversation whose run unwinds - claim
    released - and is then never snapshotted and never reused leaves
    the tombstone behind forever under the old shape (the set grew by
    one entry per deleted chat). The run's claim-release point reports
    the release to the tape layer, which drops the tombstone at the
    release itself. The suppression safety is unchanged: while the run
    is still claimed, the tombstone holds."""
    cid = await create_conversation("1420-tombstone-bounded")

    # Claim the conversation, then purge it (the delete route's shape:
    # cooperative cancel - the run is still claimed at purge time).
    assert loop_mod.try_begin_run(cid)
    scheduler_mod.purge_conversation_tape(cid)
    assert cid in scheduler_mod._tape_purged
    # The tombstone HOLDS while the run is still claimed: the snapshot
    # reads not-running (the suppression the tombstone exists for).
    snap = scheduler_mod.tape_snapshot(cid)
    assert snap["running"] is False
    # Simulate the run's own finally: claim released, reported to the
    # tape layer at the release point WITH the generation the claim was
    # taken under (the production finally pops _run_gen and passes it) -
    # with NO later snapshot and NO rowid reuse.
    gen = loop_mod.current_run_generation(cid)
    loop_mod._run_gen.pop(cid, None)
    loop_mod._running_convs.discard(cid)
    scheduler_mod._tape_note_claim_released(cid, gen)
    assert cid not in scheduler_mod._tape_purged, (
        "the purged id's tombstone survived its run's claim release - "
        "the set grows one entry per deleted conversation"
    )
    # A snapshot AFTER the release reads the plain truth: no buffer, no
    # claim - not running, and nothing tombstoned to suppress.
    snap = scheduler_mod.tape_snapshot(cid)
    assert snap["running"] is False
    assert cid not in scheduler_mod._tape_purged


async def test_claim_release_hook_never_suppresses_a_live_run(monkeypatch):
    """The release hook fires only for purged ids: an id that was never
    purged keeps its (nonexistent) tombstone untouched, and the hook
    cannot suppress anything - the snapshot of a live claimed run still
    reads running True after another conversation's release hook runs.
    """
    cid = await create_conversation("1420-hook-live-safety")
    scheduler_mod.rearm_interactive_tape(cid)
    assert loop_mod.try_begin_run(cid)
    try:
        other = await create_conversation("1420-hook-other")
        # A release hook for an unrelated id: no tombstone was ever
        # set, so nothing changes for the live run.
        scheduler_mod._tape_note_claim_released(other)
        snap = scheduler_mod.tape_snapshot(cid)
        assert snap["running"] is True, (
            "a release hook for another id suppressed a live run"
        )
    finally:
        gen = loop_mod.current_run_generation(cid)
        loop_mod._run_gen.pop(cid, None)
        loop_mod._running_convs.discard(cid)
        scheduler_mod._tape_note_claim_released(cid, gen)
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers.pop(cid, None)
            scheduler_mod._tape_purged.pop(cid, None)


async def test_late_append_after_purge_recreates_no_buffer(monkeypatch):
    """PR #1437 review round (finding "Late appends from the purged run
    recreate an empty tape buffer"): a cancelled run's LAST event can land
    after the purge. The identity-guarded append must drop it WITHOUT
    going through setdefault - a purged conversation's key never
    re-enters the buffer map."""
    cid = await create_conversation("1420-late-append")

    armed = scheduler_mod.rearm_interactive_tape(cid)
    scheduler_mod.purge_conversation_tape(cid)
    assert cid in scheduler_mod._tape_purged

    # The late event from the run that owned `armed`: its buffer was
    # popped, so the identity check must reject the write before ANY
    # entry is created.
    landed = scheduler_mod._tape_append(
        cid, {"type": "text", "text": "late"}, expected=armed)
    assert landed is False
    with scheduler_mod._tape_lock:
        assert cid not in scheduler_mod._tape_buffers, (
            "a late append recreated an empty buffer for a purged id - "
            "one leaked dict per deleted conversation"
        )
    # Cleanup: rearm leaves the key claimed-free; drop the map entry.
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers.pop(cid, None)


async def test_idle_purge_drops_the_tombstone_without_a_snapshot(monkeypatch):
    """PR #1437 review round (bot correction, idle case): a purge on a
    conversation that was ALREADY idle - no claim at purge time, so no
    release hook will ever fire for it - must not strand its tombstone.
    The purge stamps the tombstone None (unclaimed) and drops it itself:
    no later snapshot and no rowid reuse needed. The claimed-at-purge
    case keeps the opposite shape (the bounded-tombstone test above):
    the tombstone holds while the claim is held and drops at the run's
    own release point."""
    cid = await create_conversation("1420-tombstone-idle-purge")
    assert not loop_mod.agent_is_running(cid)

    # The DELETE ROUTE's purge shape: the route passes
    # cancel_live_run=True even when the conversation is idle, so the
    # idle tombstone drop must run independently of the cancel branch
    # (PR #1437 round 3 correction - an elif behind the cancel branch
    # never fired for this route).
    assert await delete_conversation(cid) is True
    loop_mod.purge_conversation_state(cid, cancel_live_run=True)

    assert cid not in scheduler_mod._tape_purged, (
        "an idle conversation's purge tombstone was never dropped - "
        "no release hook fires for an id with no claim, and no "
        "snapshot or reuse is guaranteed to follow"
    )


async def test_purge_during_a_run_keeps_suppression_until_the_release(monkeypatch):
    """PR #1437 review round (bot correction, suppression preserved):
    the gen stamp must NOT shorten a live run's suppression window. A
    purge landing DURING a run stamps the run's claim generation; a
    snapshot mid-unwind still reads not-running, and only the run's own
    release (reporting that generation) drops the tombstone - a release
    of a DIFFERENT generation never drops it."""
    cid = await create_conversation("1420-tombstone-during-run")
    assert loop_mod.try_begin_run(cid)
    try:
        gen = loop_mod.current_run_generation(cid)
        scheduler_mod.purge_conversation_tape(cid)
        assert scheduler_mod._tape_purged[cid] == gen
        # Mid-unwind: claimed + purged -> suppressed.
        snap = scheduler_mod.tape_snapshot(cid)
        assert snap["running"] is False
        assert cid in scheduler_mod._tape_purged
        # A release of a FOREIGN generation must not drop it.
        scheduler_mod._tape_note_claim_released(cid, gen + 999)
        assert cid in scheduler_mod._tape_purged
        # The run's own release (its generation) drops it.
        scheduler_mod._tape_note_claim_released(cid, gen)
        assert cid not in scheduler_mod._tape_purged
    finally:
        loop_mod._run_gen.pop(cid, None)
        loop_mod._running_convs.discard(cid)
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_purged.pop(cid, None)


async def test_claim_released_before_purge_is_dropped_by_the_purge(monkeypatch):
    """PR #1437 review round (bot correction, the released-before-purge
    case): the claim is taken and RELEASED, and only then the purge
    lands. The purge stamps the tombstone None (the claim is gone) and
    its own idle branch drops it - no snapshot, no reuse, no hook can
    ever see this id again."""
    cid = await create_conversation("1420-tombstone-released-first")
    assert loop_mod.try_begin_run(cid)
    gen = loop_mod.current_run_generation(cid)
    loop_mod._run_gen.pop(cid, None)
    loop_mod._running_convs.discard(cid)
    scheduler_mod._tape_note_claim_released(cid, gen)

    assert await delete_conversation(cid) is True
    # The delete-route shape: cancel_live_run=True, idle at purge time.
    loop_mod.purge_conversation_state(cid, cancel_live_run=True)

    assert cid not in scheduler_mod._tape_purged, (
        "a purge landing after the claim's release stranded its "
        "tombstone - no release hook will ever fire for an unclaimed id"
    )


async def test_delete_route_purge_under_a_claim_keeps_suppression(monkeypatch):
    """PR #1437 review round (bot correction, round 3, suppression side):
    the delete route passes cancel_live_run=True. When the conversation
    is CLAIMED at purge time, the idle drop must NOT fire - the run's
    own release (reporting its generation) owns the tombstone's removal,
    and the suppression window covers the whole cooperative unwind."""
    cid = await create_conversation("1420-delete-route-under-claim")
    assert loop_mod.try_begin_run(cid)
    try:
        gen = loop_mod.current_run_generation(cid)
        assert await delete_conversation(cid) is True
        loop_mod.purge_conversation_state(cid, cancel_live_run=True)
        # Claimed at purge time: the tombstone holds (gen-stamped) and
        # the public snapshot stays suppressed through the unwind window.
        assert scheduler_mod._tape_purged[cid] == gen
        assert scheduler_mod.tape_snapshot(cid)["running"] is False
        # The run's own release drops it - the idle drop did not.
        scheduler_mod._tape_note_claim_released(cid, gen)
        assert cid not in scheduler_mod._tape_purged
    finally:
        loop_mod._run_gen.pop(cid, None)
        loop_mod._running_convs.discard(cid)
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_purged.pop(cid, None)


async def test_delete_then_recreate_on_a_reused_rowid_is_unsuppressed(monkeypatch):
    """PR #1437 review round (the real reuse race): delete an idle
    conversation (purge tombstones the id, idle branch drops it), then
    create the NEXT conversation - SQLite reuses the rowid. The new
    conversation is never suppressed: its first run reads running True
    from its very first snapshot. The old shape (tombstone held for an
    idle id) would have made the new chat read as not running until its
    own rearm landed."""
    old_cid = await create_conversation("1420-reuse-idle")
    assert await delete_conversation(old_cid) is True
    loop_mod.purge_conversation_state(old_cid)
    assert old_cid not in scheduler_mod._tape_purged

    new_cid = await create_conversation("1420-reuse-idle-new")
    if new_cid == old_cid:
        # The reuse actually happened: the new chat is unsuppressed.
        assert loop_mod.try_begin_run(new_cid)
        try:
            snap = scheduler_mod.tape_snapshot(new_cid)
            assert snap["running"] is True
        finally:
            loop_mod._run_gen.pop(new_cid, None)
            loop_mod._running_convs.discard(new_cid)
    assert old_cid not in scheduler_mod._tape_purged
