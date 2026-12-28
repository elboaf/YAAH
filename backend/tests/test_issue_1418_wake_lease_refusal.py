"""Issue #1418 - the wake bridge must not silently drop a wake when the
claim refuses it with kind=claim_refused (a remote edit lease holds the
conversation). The recovery is a bounded delayed retry past the lease
window (the lease TTL is 120s), so the wake lands when the lease clears;
past the retry budget the loss is logged, never silent.
"""
import asyncio
import json

import pytest

from backend.agent import loop, wake
from backend.db.database import (
    acquire_remote_edit_lease,
    create_conversation,
    get_remote_conversation_snapshot,
)


def _refusal_line(kind: str) -> str:
    return json.dumps({
        "type": "error",
        "message": "a remote edit lease is active in this conversation",
        "fatal": False,
        "kind": kind,
    })


def _install_lease_refusal(monkeypatch, conv_id):
    """Mirror run_agent's real lease-refusal shape verbatim."""

    async def refuses_as_lease_held(cid, prompt, workspace, **kw):
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses_as_lease_held)


async def test_lease_refusal_schedules_a_retry_not_a_drop(monkeypatch):
    """A lease refusal re-fires the wake after the lease window instead of
    consuming the prompt with no log line and no re-queue."""
    _install_lease_refusal(monkeypatch, 0)
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.05)
    wake._lease_retries.clear()
    conv = await create_conversation("lease target", workspace="C:/ws")
    # A real, active remote edit lease on the target - the exact scenario.
    snapshot = await get_remote_conversation_snapshot(conv)
    lease = await acquire_remote_edit_lease(
        conv, snapshot["revision"], "phone-1")
    assert lease is not None
    try:
        outcome = await wake._fire_wake(conv, "the wake prompt")
        assert outcome == "started"
        for _ in range(200):
            if wake._lease_retries.get(conv):
                break
            await asyncio.sleep(0.01)
        state = wake._lease_retries.get(conv)
        assert state is not None and state["attempts"] == 1, (
            f"the wake was dropped on a lease refusal "
            f"(retries={wake._lease_retries!r}) - no claim_refused "
            "recovery in wake._drain"
        )
    finally:
        wake._lease_retries.clear()


async def test_retry_lands_once_the_lease_clears(monkeypatch):
    """The retry re-fires _fire_wake: with the refusal gone (lease cleared,
    run_agent healthy) the wake starts a real turn.

    One stub for the WHOLE test (review of #1418): its first call yields the
    claim_refused line, its second call completes - and the stub is never
    restored underneath the drain. The old shape restored run_agent in a
    finally before the drain task ran, so the first drain read the healthy
    stub and the test passed without any refusal ever reaching the recovery.
    """
    calls = []

    async def flaky_run(cid, prompt, workspace, **kw):
        calls.append((cid, prompt))
        if len(calls) == 1:
            yield _refusal_line("claim_refused")
            return
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", flaky_run)
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.05)
    wake._lease_retries.clear()
    conv = await create_conversation("lease target 2", workspace="C:/ws")

    try:
        outcome = await wake._fire_wake(conv, "the wake prompt")
        assert outcome == "started"
        # The first drain must consume the refusal and schedule the retry.
        for _ in range(400):
            state = wake._lease_retries.get(conv)
            if state is not None:
                break
            await asyncio.sleep(0.01)
        state = wake._lease_retries.get(conv)
        assert state is not None and state["attempts"] == 1, (
            f"the refusal never reached the retry budget "
            f"(retries={wake._lease_retries!r})",
        )
        # The retry lands: the second (healthy) call runs and the budget
        # clears at the retry drain's clean stream end.
        for _ in range(400):
            if len(calls) == 2 and not wake._lease_retries:
                break
            await asyncio.sleep(0.01)
        assert calls == [(conv, "the wake prompt"), (conv, "the wake prompt")], (
            f"the retry never landed the wake (calls={calls!r})"
        )
        assert not wake._lease_retries, "the budget entry must clear on landing"
    finally:
        wake._lease_retries.clear()


async def test_stop_wake_watcher_cancels_a_pending_retry(monkeypatch):
    """A pending lease-retry timer must not outlive the bridge (#1418
    review): after stop_wake_watcher() (wake block disabled or target
    reconfigured) the retry must NOT fire - it could otherwise start a turn
    for a disabled watcher or a re-pointed target."""
    calls = []

    async def refuses(cid, prompt, workspace, **kw):
        calls.append((cid, prompt))
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    # Short enough that the retry WOULD have fired within the wait below
    # if the stop had not cancelled it (review of PR #1439: a wait shorter
    # than the delay proves nothing - a still-sleeping timer also shows no
    # call).
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.1)
    wake._lease_retries.clear()
    conv = await create_conversation("lease target stop", workspace="C:/ws")
    try:
        outcome = await wake._fire_wake(conv, "the wake prompt")
        assert outcome == "started"
        for _ in range(200):
            if wake._lease_retries.get(conv):
                break
            await asyncio.sleep(0.01)
        assert wake._lease_retries.get(conv)["attempts"] == 1
        pending = wake._lease_retries.get(conv)["task"]
        wake.stop_wake_watcher()
        # The stop cancelled the pending timer itself.
        for _ in range(200):
            if pending.done():
                break
            await asyncio.sleep(0.01)
        assert pending.cancelled(), (
            f"stop_wake_watcher left the pending retry uncanceled "
            f"(done={pending.done()}, cancelled={pending.cancelled()})"
        )
        # AND past the retry delay: the cancelled retry never fired.
        await asyncio.sleep(0.3)
        assert calls == [(conv, "the wake prompt")], (
            f"the retry fired after the watcher stopped (calls={calls!r})"
        )
    finally:
        wake.stop_wake_watcher()
        wake._lease_retries.clear()


async def test_retry_fire_failure_clears_the_budget_and_logs(monkeypatch, caplog):
    """A retry re-fire that raises before any drain exists (meta read /
    scope resolution) must not leave an unhandled task exception or a
    retained retry count (#1418 review): the failure is contained, the
    chain's budget cleared, and the loss logged with the conversation id.
    """
    async def refuses(cid, prompt, workspace, **kw):
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.01)
    wake._lease_retries.clear()
    conv = await create_conversation("lease target firefail", workspace="C:/ws")
    real_fire = wake._fire_wake
    fired = {"n": 0}

    async def exploding_fire(cid, prompt):
        fired["n"] += 1
        if fired["n"] == 1:
            return await real_fire(cid, prompt)
        raise RuntimeError("meta read exploded")

    monkeypatch.setattr(wake, "_fire_wake", exploding_fire)
    try:
        with caplog.at_level("ERROR", logger="yaah.wake"):
            await wake._fire_wake(conv, "the wake prompt")
            # Wait for BOTH the budget clear AND the failure log: the
            # retry timer pops the budget and logs in the same handler,
            # but the pop lands first.
            for _ in range(400):
                if (not wake._lease_retries
                        and any("wake retry fire" in r.getMessage()
                                for r in caplog.records)):
                    break
                await asyncio.sleep(0.01)
        assert not wake._lease_retries, (
            f"the failed retry left its budget stored "
            f"(retries={wake._lease_retries!r})",
        )
        assert any("wake retry fire" in r.getMessage() and str(conv) in r.getMessage()
                   for r in caplog.records), (
            f"the retry failure was not logged with the conversation id "
            f"(records={[r.getMessage() for r in caplog.records]})",
        )
    finally:
        wake._lease_retries.clear()


async def test_persistent_lease_logs_the_loss_after_the_budget(monkeypatch, caplog):
    """A lease held past the retry budget ends in a log line naming the
    loss - the #1403-class honesty, never a silent drop."""
    _install_lease_refusal(monkeypatch, 0)
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(wake, "LEASE_RETRY_MAX_ATTEMPTS", 2)
    wake._lease_retries.clear()
    conv = await create_conversation("lease target 3", workspace="C:/ws")
    try:
        with caplog.at_level("WARNING", logger="yaah.wake"):
            await wake._fire_wake(conv, "the wake prompt")
            for _ in range(1000):
                if any("the wake is lost" in r.getMessage()
                       for r in caplog.records):
                    break
                await asyncio.sleep(0.01)
        assert any("the wake is lost" in r.getMessage()
                   and str(conv) in r.getMessage()
                   for r in caplog.records), (
            f"the exhaustion was silent: {[r.getMessage() for r in caplog.records]}"
        )
        assert not wake._lease_retries
    finally:
        wake._lease_retries.clear()


def test_lease_refusal_requires_top_level_fields():
    """The parsed check must not fire on model-supplied args that merely
    contain the substring (the #1403 review discipline, generalized)."""
    decoy = json.dumps({
        "type": "tool_start",
        "name": "x",
        "args": {"note": _refusal_line("claim_refused")},
    })
    assert not wake._lease_refusal(decoy)
    assert wake._lease_refusal(_refusal_line("claim_refused"))
    assert not wake._lease_refusal(_refusal_line("busy"))
    assert wake._gone_refusal(_refusal_line("conversation_gone"))
    assert not wake._gone_refusal(_refusal_line("claim_refused"))


async def test_overlapping_wakes_keep_their_chain_budgets(monkeypatch, caplog):
    """Overlapping wakes each hold their own retry chain (review of PR
    #1439): a late pop from one chain never erases another chain's
    budget, and exhaustion cancels the conversation's pending retry
    timers instead of leaving them to reset a fresh chain's count.

    The timers are kept asleep (a long delay) so every state transition
    below is observed deterministically - the race this guards is a
    scheduling race, not a timing one."""
    refusals = []

    async def refuses(cid, prompt, workspace, **kw):
        refusals.append((cid, prompt))
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    # Long enough that no scheduled timer fires mid-test; the drain
    # refusals themselves happen immediately.
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 30.0)
    monkeypatch.setattr(wake, "LEASE_RETRY_MAX_ATTEMPTS", 1)
    wake._lease_retries.clear()
    conv = await create_conversation("lease overlap", workspace="C:/ws")
    try:
        # Fire 1: its refusal schedules chain A at attempts=1, with a
        # pending (still sleeping) timer.
        assert await wake._fire_wake(conv, "wake one") == "started"
        for _ in range(200):
            state = wake._lease_retries.get(conv)
            if state and state["attempts"] >= 1:
                break
            await asyncio.sleep(0.01)
        state_a = wake._lease_retries.get(conv)
        assert state_a is not None
        chain_a = state_a["chain"]
        task_a = state_a["task"]
        assert not task_a.done()

        # Fire 2 (overlapping): its refusal schedules chain B at
        # attempts=1, replacing the entry. Chain A's pending timer is
        # still out there.
        assert await wake._fire_wake(conv, "wake two") == "started"
        for _ in range(200):
            state = wake._lease_retries.get(conv)
            if state and state["chain"] != chain_a:
                break
            await asyncio.sleep(0.01)
        state_b = wake._lease_retries.get(conv)
        assert state_b is not None and state_b["chain"] != chain_a
        chain_b = state_b["chain"]

        # A LATE pop from chain A (its drain's clean end arriving after
        # chain B took over) must NOT erase chain B's budget.
        wake._retire_lease_retry_chain(conv, chain_a)
        assert wake._lease_retries.get(conv) is state_b, (
            f"a late pop from chain {chain_a} erased chain "
            f"{chain_b}'s budget (retries={wake._lease_retries!r})"
        )

        # Chain B exhausts on its next refusal: the loss is logged, the
        # entry is dropped, and EVERY pending retry timer for the
        # conversation - chain A's included - is cancelled, so no
        # pending timer can fire past the exhausted budget or meet a
        # fresh chain and reset the count.
        with caplog.at_level("WARNING", logger="yaah.wake"):
            wake._schedule_lease_retry(conv, "wake two", chain_b)
        assert any("the wake is lost" in r.getMessage()
                   and str(conv) in r.getMessage()
                   for r in caplog.records), (
            f"chain {chain_b}'s exhaustion was silent: "
            f"{[r.getMessage() for r in caplog.records]}"
        )
        assert not wake._lease_retries, (
            f"the exhausted entry survived (retries={wake._lease_retries!r})"
        )
        # Chain A's timer was still sleeping, so exhaustion must have
        # CANCELLED it outright (the cancel needs a loop cycle to land).
        for _ in range(200):
            if task_a.done():
                break
            await asyncio.sleep(0.01)
        assert task_a.cancelled(), (
            "exhaustion left chain A's pending retry timer alive - it "
            "could fire past the exhausted budget and meet a fresh chain"
        )
    finally:
        wake.stop_wake_watcher()
        wake._lease_retries.clear()


async def test_delayed_refusal_after_timer_finish_keeps_the_budget(monkeypatch, caplog):
    """The retry timer finishing does NOT retire the chain's budget
    (review of PR #1439, second round): _fire_wake returns right after
    spawning the drain task, so a refusal that lands AFTER the timer
    finished must still increment the SAME chain's count - the old
    shape popped the budget in the timer's done callback and let the
    delayed refusal start a fresh chain, bypassing the bound forever.
    """
    refusals = []

    async def refuses(cid, prompt, workspace, **kw):
        refusals.append((cid, prompt))
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    # Long enough that the first timer is still out when we inspect, then
    # short enough for the retry to fire inside the test.
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.1)
    monkeypatch.setattr(wake, "LEASE_RETRY_MAX_ATTEMPTS", 3)
    wake._lease_retries.clear()
    wake._lease_chains.clear()
    conv = await create_conversation("lease delayed", workspace="C:/ws")
    try:
        assert await wake._fire_wake(conv, "the wake prompt") == "started"
        # The first refusal schedules chain A at attempts=1.
        for _ in range(400):
            state = wake._lease_retries.get(conv)
            if state and state["attempts"] >= 1:
                break
            await asyncio.sleep(0.01)
        state_a = wake._lease_retries.get(conv)
        assert state_a is not None
        chain_a = state_a["chain"]
        # Cancel the timer's sleep by letting it fire: wait until the
        # retry has re-fired and refused a SECOND time. The delay is
        # 0.1s; the second refusal re-enters the SAME chain.
        for _ in range(400):
            state = wake._lease_chains.get(chain_a)
            if state is not None and state["attempts"] >= 2:
                break
            await asyncio.sleep(0.01)
        state_a = wake._lease_chains.get(chain_a)
        assert state_a is not None and state_a["attempts"] == 2, (
            f"the delayed refusal did not increment chain {chain_a}'s own "
            f"budget (chains={wake._lease_chains!r}, "
            f"retries={wake._lease_retries!r})"
        )
        # Let it run to exhaustion: with MAX_ATTEMPTS=3 the loss must be
        # logged and every entry dropped.
        with caplog.at_level("WARNING", logger="yaah.wake"):
            for _ in range(1000):
                if any("the wake is lost" in r.getMessage()
                       for r in caplog.records):
                    break
                await asyncio.sleep(0.01)
        assert any("the wake is lost" in r.getMessage()
                   and str(conv) in r.getMessage()
                   for r in caplog.records), (
            f"exhaustion was silent: {[r.getMessage() for r in caplog.records]}"
        )
        assert not wake._lease_chains, (
            f"chain entries survived exhaustion (chains={wake._lease_chains!r})"
        )
        assert not wake._lease_retries
        # Four refusals total: first + three retries (attempts 1,2,3 then
        # the fourth exceeds the budget).
        assert len(refusals) == 4, (
            f"the retry count was wrong (refusals={len(refusals)}) - the "
            "budget was reset somewhere"
        )
    finally:
        wake.stop_wake_watcher()
        wake._lease_retries.clear()
        wake._lease_chains.clear()


async def test_overlapping_chain_retry_increments_its_own_budget(monkeypatch):
    """A retry fired from an OLDER chain increments ITS OWN chain's
    budget, not the newer chain's (review of PR #1439, second round):
    the chain entry is keyed by chain id, so a newer chain replacing the
    conversation's pointer cannot steal the older chain's count - and
    the older chain's refusals cannot inflate the newer chain's count
    either.
    """
    refusals = []

    async def refuses(cid, prompt, workspace, **kw):
        refusals.append((cid, prompt))
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(wake, "LEASE_RETRY_MAX_ATTEMPTS", 5)
    wake._lease_retries.clear()
    wake._lease_chains.clear()
    conv = await create_conversation("lease two chains", workspace="C:/ws")
    try:
        # Chain A: first fire refuses, schedules A's retry timer.
        assert await wake._fire_wake(conv, "wake A") == "started"
        for _ in range(400):
            state = wake._lease_retries.get(conv)
            if state and state["attempts"] >= 1:
                break
            await asyncio.sleep(0.01)
        state_a = wake._lease_retries.get(conv)
        assert state_a is not None
        chain_a = state_a["chain"]
        # Chain B: a second overlapping fire refuses and REPLACES the
        # conversation's pointer with chain B.
        assert await wake._fire_wake(conv, "wake B") == "started"
        for _ in range(400):
            state = wake._lease_retries.get(conv)
            if state and state["chain"] != chain_a:
                break
            await asyncio.sleep(0.01)
        state_b = wake._lease_retries.get(conv)
        assert state_b is not None and state_b["chain"] != chain_a
        chain_b = state_b["chain"]
        # Chain A's retry timer fires: it carries chain A, so its next
        # refusal must increment chain A's OWN entry - not chain B's.
        for _ in range(400):
            state_a = wake._lease_chains.get(chain_a)
            if state_a is not None and state_a["attempts"] >= 2:
                break
            await asyncio.sleep(0.01)
        state_a = wake._lease_chains.get(chain_a)
        state_b = wake._lease_chains.get(chain_b)
        assert state_a is not None and state_a["attempts"] >= 2, (
            f"chain A's retry did not increment its own budget "
            f"(chains={wake._lease_chains!r})"
        )
        assert state_b is not None and state_b["attempts"] == 1, (
            f"chain B's budget was inflated by chain A's retry "
            f"(chains={wake._lease_chains!r})"
        )
        # Both chains' attempts are independent: A climbed to 2 while B
        # stayed at 1.
    finally:
        wake.stop_wake_watcher()
        wake._lease_retries.clear()
        wake._lease_chains.clear()


async def test_exhaustion_invalidates_a_held_drain_no_fresh_budget(
        monkeypatch, caplog):
    """Exhaustion must not let an overlapping fire's held drain start a
    FRESH budget (review of PR #1439, third round): chain B's drain is
    suspended before its refusal is reported while chain A runs to
    exhaustion. The old shape popped every chain entry at exhaustion, so
    B's later refusal met no chain and claimed a fresh one - bypassing
    the bound forever. With the fire watermark the refusal of a fire in
    flight at exhaustion starts NO budget: the refusal count stays at
    the bound (A's first fire + 3 retries + B's held refusal = 5).

    The interleaving is staged with two holds: A's first refusal parks
    before reporting (its chain is claimed only after the hold
    releases), B is fired and parks before reporting too, then both
    holds release - A's chain climbs to exhaustion while B's drain is
    suspended, and B's chain-claim call lands only AFTER the exhaustion
    raised the conversation's fire watermark.
    """
    refusals = []
    b_seen = asyncio.Event()
    a_hold = asyncio.Event()
    release = asyncio.Event()
    queued = []

    async def refuses(cid, prompt, workspace, **kw):
        refusals.append(prompt)
        if prompt == "wake A":
            # A's first refusal parks BEFORE reporting: the chain
            # claim (attempts=1) and the retry timer only start once
            # the hold releases.
            await a_hold.wait()
        elif prompt == "wake B":
            # B's drain parks before its refusal is reported: the
            # chain-claim call that follows is what the test gates -
            # it must land only after A exhausted.
            b_seen.set()
            await release.wait()
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    # A queued prompt is parked, not consumed: count it instead of
    # letting the queue's persistence path touch the test DB.
    monkeypatch.setattr(loop, "enqueue_message",
                        lambda cid, text, **kw: queued.append((cid, text)))
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(wake, "LEASE_RETRY_MAX_ATTEMPTS", 3)
    wake._lease_retries.clear()
    wake._lease_chains.clear()
    conv = await create_conversation("lease held drain", workspace="C:/ws")
    try:
        # Fire A (parks) and fire B (parks before reporting).
        assert await wake._fire_wake(conv, "wake A") == "started"
        assert await wake._fire_wake(conv, "wake B") == "started"
        for _ in range(400):
            if b_seen.is_set():
                break
            await asyncio.sleep(0.01)
        assert b_seen.is_set(), "B's drain never reached its hold"
        # Release A: its refusal reports, its chain claims attempts=1,
        # and its retry timer starts. B stays held.
        a_hold.set()
        for _ in range(400):
            state = wake._lease_retries.get(conv)
            if state and state["attempts"] >= 1:
                break
            await asyncio.sleep(0.01)
        state_a = wake._lease_retries.get(conv)
        assert state_a is not None
        chain_a = state_a["chain"]
        # Run A to exhaustion while B's drain is held: A's chain climbs
        # 2, 3 (each re-fire refuses and re-enters its OWN chain), the
        # 4th refusal exhausts, cancels the pending timers and raises
        # the conversation's fire watermark.
        with caplog.at_level("WARNING", logger="yaah.wake"):
            for _ in range(2000):
                if any("the wake is lost" in r.getMessage()
                       for r in caplog.records):
                    break
                await asyncio.sleep(0.01)
        assert any("the wake is lost" in r.getMessage()
                   and str(conv) in r.getMessage()
                   for r in caplog.records), (
            f"exhaustion was silent: "
            f"{[r.getMessage() for r in caplog.records]}"
        )
        # Now release B: its refusal reports AFTER the exhaustion and
        # its chain-claim call must start NO fresh budget.
        release.set()
        # Give any fresh-chain scheduling a chance to happen (it must
        # not): the refusal count is frozen at the bound.
        for _ in range(600):
            await asyncio.sleep(0.01)
        assert len(refusals) == 5, (
            f"the bound was bypassed: refusals={refusals!r} - a held "
            "drain's delayed refusal started a fresh budget after "
            "exhaustion"
        )
        # No chain beyond A and B was ever created: the delayed refusal
        # claimed nothing.
        assert len(wake._lease_chains) <= 2, (
            f"a fresh chain was created after exhaustion "
            f"(chains={wake._lease_chains!r})"
        )
    finally:
        a_hold.set()
        release.set()
        wake.stop_wake_watcher()
        wake._lease_retries.clear()
        wake._lease_chains.clear()


async def test_exhaustion_bars_a_held_chained_drain_no_fresh_budget(
        monkeypatch, caplog):
    """A retry drain HELD while another chain exhausts may not claim a
    fresh budget (review of PR #1439, fourth round): the third round's
    watermark only gated a chain-LESS refusal (`chain is None`), but a
    retry drain carries its chain - and exhaustion DROPS the chain
    entries, so the held drain's later refusal met no entry and walked
    straight into a fresh budget, bypassing the bound. The watermark
    now gates every fresh claim, and a fire issued before the
    exhaustion can never claim one even while carrying a chain.

    Staged: A's refusal parks before reporting (its chain is claimed
    only after the hold releases); B fires and refuses (chain B,
    attempts=1); A is released and climbs to exhaustion while B's
    RETRY is held before its re-fire; releasing B's retry makes its
    refusal land AFTER the exhaustion - it must start NO budget.
    """
    refusals = []
    b_retry_seen = asyncio.Event()
    a_hold = asyncio.Event()
    b_retry_hold = asyncio.Event()
    queued = []

    async def refuses(cid, prompt, workspace, **kw):
        refusals.append(prompt)
        if prompt == "wake A":
            # A's first refusal parks BEFORE reporting: the chain
            # claim (attempts=1) and the retry timer only start once
            # the hold releases.
            await a_hold.wait()
        elif prompt == "wake B":
            # B's first refusal reports normally (chain B, attempts=1);
            # B's retry's refusal parks before reporting so B's drain
            # is still in flight, holding chain B, when A exhausts.
            if len([q for q in refusals if q == "wake B"]) >= 2:
                b_retry_seen.set()
                await b_retry_hold.wait()
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    # A queued prompt is parked, not consumed: count it instead of
    # letting the queue's persistence path touch the test DB.
    monkeypatch.setattr(loop, "enqueue_message",
                        lambda cid, text, **kw: queued.append((cid, text)))
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(wake, "LEASE_RETRY_MAX_ATTEMPTS", 3)
    wake._lease_retries.clear()
    wake._lease_chains.clear()
    wake._exhausted_fire_watermark.clear()
    conv = await create_conversation("lease held chained drain",
                                     workspace="C:/ws")
    try:
        # Fire A (parks before reporting) and fire B (reports: claims
        # chain B at attempts=1, schedules B's retry timer).
        assert await wake._fire_wake(conv, "wake A") == "started"
        assert await wake._fire_wake(conv, "wake B") == "started"
        for _ in range(400):
            state = wake._lease_retries.get(conv)
            if state is not None and state["attempts"] >= 1:
                break
            await asyncio.sleep(0.01)
        state_b = wake._lease_retries.get(conv)
        assert state_b is not None
        chain_b = state_b["chain"]
        # B's retry re-fires and PARKS before reporting (b_retry_seen):
        # B's drain is in flight, still holding chain B, while A runs.
        for _ in range(400):
            if b_retry_seen.is_set():
                break
            await asyncio.sleep(0.01)
        assert b_retry_seen.is_set(), "B's retry drain never parked"
        # Release A: its refusal reports, its chain claims attempts=1,
        # and its retries climb to exhaustion while B stays held.
        a_hold.set()
        with caplog.at_level("WARNING", logger="yaah.wake"):
            for _ in range(2000):
                if any("the wake is lost" in r.getMessage()
                       for r in caplog.records):
                    break
                await asyncio.sleep(0.01)
        assert any("the wake is lost" in r.getMessage()
                   and str(conv) in r.getMessage()
                   for r in caplog.records), (
            f"exhaustion was silent: "
            f"{[r.getMessage() for r in caplog.records]}"
        )
        # A's exhaustion dropped B's chain entry while B's drain was
        # held. Release B: its refusal's chain claim carries chain B,
        # which no longer exists - it must start NO fresh budget.
        b_retry_hold.set()
        for _ in range(600):
            await asyncio.sleep(0.01)
        assert len(refusals) == 6, (
            f"the bound was bypassed: refusals={refusals!r} - a held "
            "chained drain started a fresh budget after exhaustion"
        )
        # No chain survives: exhaustion dropped B's entry and the
        # delayed refusal recreated nothing.
        assert not wake._lease_chains, (
            f"a fresh chain was created after exhaustion "
            f"(chains={wake._lease_chains!r})"
        )
        assert not wake._lease_retries
    finally:
        a_hold.set()
        b_retry_hold.set()
        wake.stop_wake_watcher()
        wake._lease_retries.clear()
        wake._lease_chains.clear()
        wake._exhausted_fire_watermark.clear()


async def test_exhaustion_watermark_bars_a_later_started_fire(
        monkeypatch, caplog):
    """The exhaustion watermark is the highest fire id ISSUED so far,
    not the exhausting fire's own id (review of PR #1439, fourth
    round): a fire stamped AFTER A's chain began but BEFORE the
    exhaustion carries a HIGHER id, and recording only the exhausting
    fire's id let that in-flight drain claim a fresh budget. B's drain
    here parks before reporting, so its chain-claim call lands after
    the exhaustion - under the old watermark (A's own fire id) B's id
    slipped past the gate.
    """
    refusals = []
    b_seen = asyncio.Event()
    a_hold = asyncio.Event()
    release = asyncio.Event()
    queued = []

    async def refuses(cid, prompt, workspace, **kw):
        refusals.append(prompt)
        if prompt == "wake A":
            await a_hold.wait()
        elif prompt == "wake B":
            b_seen.set()
            await release.wait()
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    monkeypatch.setattr(loop, "enqueue_message",
                        lambda cid, text, **kw: queued.append((cid, text)))
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(wake, "LEASE_RETRY_MAX_ATTEMPTS", 3)
    wake._lease_retries.clear()
    wake._lease_chains.clear()
    wake._exhausted_fire_watermark.clear()
    conv = await create_conversation("lease later fire", workspace="C:/ws")
    try:
        # Fire A: its refusal parks BEFORE reporting, so A holds NO
        # chain while B starts - B's fire id is stamped while A is
        # still held, and A's chain (and every retry fire) is claimed
        # only after B is already in flight. B's id must therefore be
        # <= the watermark the exhaustion records, or B's later
        # refusal slips past the gate.
        assert await wake._fire_wake(conv, "wake A") == "started"
        # Give A's drain time to reach its hold (a_hold) before B is
        # fired: B's fire id is stamped while A is still held - no
        # chain has been claimed yet - so every id A's chain later
        # consumes belongs to fires issued AFTER B.
        await asyncio.sleep(0.2)
        assert await wake._fire_wake(conv, "wake B") == "started"
        for _ in range(400):
            if b_seen.is_set():
                break
            await asyncio.sleep(0.01)
        assert b_seen.is_set(), "B's drain never reached its hold"
        # Release A: its chain climbs 1, 2, 3 and exhausts while B is
        # held. The watermark must cover B's id (issued BEFORE the
        # exhaustion), not just A's.
        a_hold.set()
        with caplog.at_level("WARNING", logger="yaah.wake"):
            for _ in range(2000):
                if any("the wake is lost" in r.getMessage()
                       for r in caplog.records):
                    break
                await asyncio.sleep(0.01)
        assert any("the wake is lost" in r.getMessage()
                   and str(conv) in r.getMessage()
                   for r in caplog.records), (
            f"exhaustion was silent: "
            f"{[r.getMessage() for r in caplog.records]}"
        )
        # Release B: its fire id is <= the issued-max watermark, so its
        # refusal starts NO fresh chain.
        release.set()
        for _ in range(600):
            await asyncio.sleep(0.01)
        assert len(refusals) == 5, (
            f"the bound was bypassed: refusals={refusals!r} - a fire "
            "issued before the exhaustion claimed a fresh budget"
        )
        assert len(wake._lease_chains) <= 1, (
            f"a fresh chain was created after exhaustion "
            f"(chains={wake._lease_chains!r})"
        )
    finally:
        a_hold.set()
        release.set()
        wake.stop_wake_watcher()
        wake._lease_retries.clear()
        wake._lease_chains.clear()
        wake._exhausted_fire_watermark.clear()


async def test_exhaustion_watermark_bars_a_later_started_retry_drain(
        monkeypatch, caplog):
    """A fire started AFTER the exhausting fire's first fire but whose
    drain is STILL in flight when the exhaustion lands may never claim
    a fresh budget (review of PR #1439, fifth round): hold A's final
    retry drain, start B, let A exhaust, then release B. B's fire id
    was issued before the exhaustion, so the issued-max watermark
    covers B even though B started after A's chain began - the old
    watermark (A's own fire id) let B's delayed refusal slip past.

    The two drains park on SEPARATE events (review of PR #1439, sixth
    round): A's retry drain holds on ``a_retry_hold``, B's drain holds
    on ``b_hold``. The test waits for A's exhaustion log, THEN releases
    B, and ``b_done`` marks B's refusal actually processed - the
    ordering never depends on the two drains' scheduling order.
    """
    refusals = []
    b_seen = asyncio.Event()
    b_hold = asyncio.Event()
    b_done = asyncio.Event()
    a_retry_seen = asyncio.Event()
    a_retry_hold = asyncio.Event()
    queued = []

    async def refuses(cid, prompt, workspace, **kw):
        refusals.append(prompt)
        if prompt == "wake A":
            # A's retry re-fires (second refusal of "wake A"): park
            # BEFORE reporting so A's drain stays in flight, holding
            # its chain, while the exhaustion is triggered.
            if len([q for q in refusals if q == "wake A"]) >= 2:
                a_retry_seen.set()
                await a_retry_hold.wait()
        elif prompt == "wake B":
            # B starts after A's chain began; B's drain parks on its
            # OWN event so its chain-claim call lands only after the
            # test has seen A's exhaustion - released explicitly, not
            # by A's release racing B's scheduler order.
            b_seen.set()
            await b_hold.wait()
            b_done.set()
        yield _refusal_line("claim_refused")

    monkeypatch.setattr(loop, "run_agent", refuses)
    monkeypatch.setattr(loop, "enqueue_message",
                        lambda cid, text, **kw: queued.append((cid, text)))
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(wake, "LEASE_RETRY_MAX_ATTEMPTS", 1)
    wake._lease_retries.clear()
    wake._lease_chains.clear()
    wake._exhausted_fire_watermark.clear()
    conv = await create_conversation("lease later retry drain",
                                     workspace="C:/ws")
    try:
        # Fire A: first refusal reports, schedules A's retry timer.
        assert await wake._fire_wake(conv, "wake A") == "started"
        for _ in range(400):
            state = wake._lease_retries.get(conv)
            if state is not None and state["attempts"] >= 1:
                break
            await asyncio.sleep(0.01)
        state_a = wake._lease_retries.get(conv)
        assert state_a is not None
        chain_a = state_a["chain"]
        # A's retry re-fires and PARKS before reporting (a_retry_seen):
        # A's drain is in flight, holding chain A, when the exhaustion
        # lands.
        for _ in range(400):
            if a_retry_seen.is_set():
                break
            await asyncio.sleep(0.01)
        assert a_retry_seen.is_set(), "A's retry drain never parked"
        # Fire B AFTER A's chain began: B's fire id is stamped before
        # the exhaustion lands, so the issued-max watermark must cover
        # B even though B started after A's chain.
        assert await wake._fire_wake(conv, "wake B") == "started"
        for _ in range(400):
            if b_seen.is_set():
                break
            await asyncio.sleep(0.01)
        assert b_seen.is_set(), "B's drain never reached its hold"
        # Release A: its chain attempts=1 and exhausts while B is held
        # on its OWN event (b_hold) - B's drain cannot be released by
        # A's release, so the ordering below is explicit, not a race.
        a_retry_hold.set()
        with caplog.at_level("WARNING", logger="yaah.wake"):
            for _ in range(2000):
                if any("the wake is lost" in r.getMessage()
                       for r in caplog.records):
                    break
                await asyncio.sleep(0.01)
        assert any("the wake is lost" in r.getMessage()
                   and str(conv) in r.getMessage()
                   for r in caplog.records), (
            f"exhaustion was silent: "
            f"{[r.getMessage() for r in caplog.records]}"
        )
        # A's exhaustion is observed. NOW release B: its delayed
        # refusal must start NO fresh chain - its fire id is <= the
        # issued-max watermark. b_done marks the refusal processed.
        b_hold.set()
        for _ in range(600):
            if b_done.is_set():
                break
            await asyncio.sleep(0.01)
        assert b_done.is_set(), "B's delayed refusal was never processed"
        assert len(refusals) == 3, (
            f"the bound was bypassed: refusals={refusals!r} - a fire "
            "started before the exhaustion claimed a fresh budget"
        )
        assert not wake._lease_chains, (
            f"a fresh chain was created after exhaustion "
            f"(chains={wake._lease_chains!r})"
        )
        assert not wake._lease_retries
    finally:
        a_retry_hold.set()
        b_hold.set()
        wake.stop_wake_watcher()
        wake._lease_retries.clear()
        wake._lease_chains.clear()
        wake._exhausted_fire_watermark.clear()
