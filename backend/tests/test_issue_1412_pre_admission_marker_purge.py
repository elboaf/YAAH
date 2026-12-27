"""#1412 - purge_conversation_state drops the pre-admission stop marker.

cancel_agent's last-resort branch (no cancel event, no reservation, no
driver event - the state an idle chat is in) adds a marker to
`_pre_admission_stops`. Every discard site lives inside a run's
lifecycle, so a purged conversation whose cancel took that branch kept
the marker for the process lifetime; a conversation that reuses the
rowid then reads it at admission (#1222 check) and its first run
self-cancels before the first model call.

The purge must drop the marker with every other per-conversation
registry entry - both delete shapes:

  1. The conversation DELETE route (cancel_live_run=True): a Stop
     landed via cancel_agent's last resort BEFORE the delete leaves a
     marker; the purge discards it.
  2. The agent DELETE route (cancel_live_run=False): same shape.

And the source pin: the purge body itself must reference the set, so a
future refactor that drops the line fails here, not in a rowid-reuse
flake.
"""

import io
import os

import pytest

from backend.agent import loop as loop_mod
from backend.db.database import create_conversation


@pytest.mark.parametrize("cancel_live_run", [True, False])
async def test_purge_drops_the_pre_admission_stop_marker(cancel_live_run):
    cid = await create_conversation("1412-marker-purge")

    # A Stop landing on a chat with NO live run: cancel_agent's
    # last-resort fallback adds the pre-admission marker.
    loop_mod.cancel_agent(cid)
    assert cid in loop_mod._pre_admission_stops

    loop_mod.purge_conversation_state(cid, cancel_live_run=cancel_live_run)

    assert cid not in loop_mod._pre_admission_stops


async def test_purge_body_references_the_pre_admission_set():
    """Source-level pin: the discard lives IN purge_conversation_state,
    not only in a caller's cleanup."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    path = os.path.join(root, "backend", "agent", "loop.py")
    src = io.open(path, encoding="utf-8").read()

    start = src.index("def purge_conversation_state(")
    end = src.index("def enqueue_message(", start)
    body = src[start:end]
    # The discard must sit AFTER the cancel_agent call: the cancel's
    # last-resort branch re-adds the marker, so an earlier discard is
    # undone by the very cancel the purge runs.
    assert body.index("cancel_agent(cid)") < body.index(
        "_pre_admission_stops.discard(cid)"), (
        "the marker discard must follow cancel_agent(cid) - a discard "
        "before the cancel is re-added by the cancel's last-resort "
        "branch (#1412)")
    assert "_pre_admission_stops.discard(cid)" in body, (
        "purge_conversation_state must discard the pre-admission stop "
        "marker - a purged conversation's marker survives for the "
        "process lifetime and a rowid-reused conversation's first run "
        "self-cancels (#1412)")
