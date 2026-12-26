"""Issue #1403 — the wake bridge (and the detached-process hand-off paths)
must not silently lose a wake/notice when the claim refuses it with
kind=conversation_gone (the #1361 refusal: the conversation row is deleted
between the fire's read and the claim). A re-queue is pointless for a
deleted id (its queue is purged), so the honest shape is a log line naming
the loss — mirroring the meta-read "is gone" warning.
"""
import asyncio
import json

import pytest

from backend.agent import loop, wake
from backend.db.database import create_conversation


def _gone_line() -> str:
    return json.dumps({
        "type": "error", "message": "conversation not found",
        "fatal": False, "kind": "conversation_gone",
    })


# ---------------------------------------------------------------- wake bridge

@pytest.mark.asyncio
async def test_wake_gone_refusal_logs_the_loss(monkeypatch, caplog):
    """The claim refuses the wake with kind=conversation_gone: the loss is
    logged (naming the conversation), and nothing is re-queued (a deleted
    id's queue is purged — re-queueing would vanish anyway)."""
    conv = await create_conversation("wake target", chat_type="chat")

    async def gone_run(cid, prompt, workspace, **kw):
        yield _gone_line()

    monkeypatch.setattr(loop, "run_agent", gone_run)

    with caplog.at_level("WARNING", logger="yaah.wake"):
        outcome = await wake._fire_wake(conv, "[wake] 2 new event(s)")
    assert outcome == "started"
    # Let the drain task hit the refusal and log it.
    for _ in range(200):
        if not wake._run_tasks:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    assert any("was deleted mid-fire" in rec.getMessage()
               and str(conv) in rec.getMessage()
               for rec in caplog.records), \
        f"the gone refusal vanished without a log line: {[r.getMessage() for r in caplog.records]}"


# ------------------------------------------------------- detached notification

@pytest.mark.asyncio
async def test_deliver_gone_refusal_logs_the_loss(monkeypatch, caplog):
    """The conversation is deleted after the delivery read but before the
    claim: the notice's loss is logged, not swallowed."""
    import backend.agent.detached as detached
    import backend.db.database as dbmod
    import backend.main as main_mod

    async def fake_get_conversation(cid):
        return {"workspace": ""}

    async def gone_run(cid, text, *a, **kw):
        yield _gone_line()

    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    monkeypatch.setattr(loop, "run_agent", gone_run)
    monkeypatch.setattr(dbmod, "get_conversation", fake_get_conversation)
    monkeypatch.setattr(
        main_mod, "_resolve_turn_scope", lambda conv: ("", None, ""),
    )

    with caplog.at_level("WARNING", logger="yaah.detached"):
        outcome = await detached._deliver(7, "notification text", None)
    assert outcome == "started"
    # Let the _drain task hit the refusal and log it.
    for _ in range(200):
        if not detached._run_tasks:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    assert any("was deleted mid-fire" in rec.getMessage()
               for rec in caplog.records), \
        f"the gone refusal vanished without a log line: {[r.getMessage() for r in caplog.records]}"


# ------------------------------------------------------- detached hand-off fire

@pytest.mark.asyncio
async def test_followup_fire_gone_refusal_logs_the_loss(monkeypatch, caplog):
    """A hand-off follow-up turn whose claim refuses with
    kind=conversation_gone logs the items as lost instead of vanishing."""
    import backend.agent.detached as detached

    async def gone_run(cid, text, *a, **kw):
        yield _gone_line()

    monkeypatch.setattr(loop, "run_agent", gone_run)

    with caplog.at_level("WARNING", logger="yaah.detached"):
        await detached._followup_turn(
            7, [{"id": 1, "text": "queued mid-turn"}],
            workspace="", model="", effort=None, subagent_scope="",
        )
    # Let the _fire task hit the refusal and log it.
    for _ in range(200):
        if not detached._run_tasks:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    assert any("was deleted mid-fire" in rec.getMessage()
               for rec in caplog.records), \
        f"the gone refusal vanished without a log line: {[r.getMessage() for r in caplog.records]}"