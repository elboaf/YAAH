"""#1151: the failed-continuation recovery in ``_handoff_end_items`` must
re-queue only the stamped notices. Plain queued messages are returned to
the caller for the client hand-off (the ``queued_autosend`` wire event);
re-queueing them as well would double-deliver them -- the client sends
them as a fresh turn AND the next run's boundary drain persists the
re-queued copy as ordinary user text.

The pre-existing ``test_split_fallback_requeues_when_continuation_fails``
(#1133) queues only a stamped item, so it passes while the plain+stamped
mix double-delivers. These tests cover the mix.
"""
import pytest

from backend.agent import detached
from backend.agent import loop


@pytest.mark.asyncio
async def test_handoff_fallback_does_not_duplicate_plain_items(monkeypatch):
    """A failed continuation scheduling with a plain+stamped mix: the plain
    item is returned for the hand-off ONCE and never re-queued; the stamped
    notice is re-queued with its stamp kept."""

    def _boom(cid, items, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(detached, "deliver_notices", _boom)

    cid = 9101
    loop._message_queues.pop(cid, None)
    loop._pending_notices.pop(cid, None)
    loop.enqueue_message(cid, "<task-notification> done", run_generation=3)
    loop.enqueue_message(cid, "a plain user message")

    try:
        plain = loop._handoff_end_items(cid, workspace="ws")
        assert [it["text"] for it in plain] == ["a plain user message"]
        queued = loop.queue_items(cid)
        assert [it["text"] for it in queued] == ["<task-notification> done"]
        assert queued[0]["run_generation"] == 3
    finally:
        loop._message_queues.pop(cid, None)
        loop._pending_notices.pop(cid, None)


@pytest.mark.asyncio
async def test_handoff_fallback_requeues_every_plain_item_once(monkeypatch):
    """The full mix in both queue orders: every plain item comes back for
    the hand-off exactly once, and NOTHING plain is left in the queue --
    the recovery path re-queues stamped items only."""

    def _boom(cid, items, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(detached, "deliver_notices", _boom)

    cid = 9102
    loop._message_queues.pop(cid, None)
    loop._pending_notices.pop(cid, None)
    loop.enqueue_message(cid, "first plain")
    loop.enqueue_message(cid, "<task-notification> a", run_generation=5)
    loop.enqueue_message(cid, "second plain")

    try:
        plain = loop._handoff_end_items(cid, workspace="ws")
        assert [it["text"] for it in plain] == ["first plain", "second plain"]
        queued = loop.queue_items(cid)
        assert [it["text"] for it in queued] == ["<task-notification> a"]
        assert queued[0]["run_generation"] == 5
        # No plain item survives anywhere: not returned twice, not re-queued.
        assert all(it.get("run_generation") is not None for it in queued)
    finally:
        loop._message_queues.pop(cid, None)
        loop._pending_notices.pop(cid, None)
