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
    # Long enough that the retry is still sleeping when the stop lands.
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 5.0)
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
        wake.stop_wake_watcher()
        # Past the retry delay: the cancelled timer must not have fired.
        await asyncio.sleep(0.2)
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
