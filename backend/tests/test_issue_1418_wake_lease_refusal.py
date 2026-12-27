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
        assert wake._lease_retries.get(conv) == 1, (
            f"the wake was dropped on a lease refusal "
            f"(retries={wake._lease_retries!r}) - no claim_refused "
            "recovery in wake._drain"
        )
    finally:
        wake._lease_retries.clear()


async def test_retry_lands_once_the_lease_clears(monkeypatch):
    """The retry re-fires _fire_wake: with the refusal gone (lease cleared,
    run_agent healthy) the wake starts a real turn."""
    calls = []

    async def fake_run(cid, prompt, workspace, **kw):
        calls.append((cid, prompt))
        yield '{"type": "done"}'

    monkeypatch.setattr(loop, "run_agent", fake_run)
    monkeypatch.setattr(wake, "LEASE_RETRY_DELAY_SECONDS", 0.05)
    wake._lease_retries.clear()
    conv = await create_conversation("lease target 2", workspace="C:/ws")

    # First fire: refused by a lease. Second fire (the retry): healthy.
    fired = {"n": 0}
    real_fire = wake._fire_wake

    async def flaky_fire(cid, prompt):
        fired["n"] += 1
        if fired["n"] == 1:
            async def refuses(cid2, prompt2, workspace, **kw):
                yield _refusal_line("claim_refused")
            orig = loop.run_agent
            loop.run_agent = refuses
            try:
                return await real_fire(cid, prompt)
            finally:
                loop.run_agent = orig
        return await real_fire(cid, prompt)

    monkeypatch.setattr(wake, "_fire_wake", flaky_fire)
    try:
        outcome = await flaky_fire(conv, "the wake prompt")
        assert outcome == "started"
        for _ in range(400):
            if calls:
                break
            await asyncio.sleep(0.01)
        assert calls == [(conv, "the wake prompt")], (
            f"the retry never landed the wake (calls={calls!r})"
        )
        # The landing pop happens at the retry drain's clean stream end -
        # give that task a moment to finish.
        for _ in range(200):
            if not wake._lease_retries:
                break
            await asyncio.sleep(0.01)
        assert not wake._lease_retries, "the budget entry must clear on landing"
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
