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


@pytest.fixture
def _clean_registries():
    """The per-conversation registries are process-global; this suite's
    ids start and end clean (the same discipline test_issue_1361 keeps).
    The fixture yields a purge function the test calls with its cid - the
    teardown re-purges every cid seen."""
    seen: list[int] = []

    def _purge(cid):
        if cid not in seen:
            seen.append(cid)
        for reg in (loop_mod._message_queues, loop_mod._steer_flags,
                    loop_mod._stopped_generations, loop_mod._pending_notices,
                    loop_mod._reserved_cancel_events, loop_mod._cancel_events,
                    loop_mod._handoff_custody, loop_mod._server_runs):
            reg.pop(cid, None)
        loop_mod._pre_admission_stops.discard(cid)
        loop_mod._running_convs.discard(cid)

    yield _purge
    for cid in list(seen):
        _purge(cid)


async def test_purge_keeps_the_marker_for_a_claimed_run(_clean_registries):
    """#1412 race (CI red on test_issue_1398's delete-while-busy):
    a run that has CLAIMED the conversation but not yet registered its
    cancel event is exactly the state where cancel_agent's last-resort
    branch fires - the marker it adds is THAT run's stop signal, read at
    its registration (#1222 check). The purge's discard must be
    claim-guarded: eating the marker here lets the run sail on past the
    deletion's cancel and hang on its model call. A claimed run cleans
    the marker itself, so the guard leaks nothing."""
    cid = await create_conversation("1412-claimed-run-marker")
    _clean_registries(cid)  # registers it for teardown cleanup
    loop_mod._running_convs.add(cid)
    try:
        # The delete route's cancel lands on the claimed-but-unregistered
        # run: last-resort branch adds the marker.
        loop_mod.cancel_agent(cid)
        assert cid in loop_mod._pre_admission_stops

        loop_mod.purge_conversation_state(cid, cancel_live_run=True)

        # The marker SURVIVES for the claimed run: its registration reads
        # it and stops the run.
        assert cid in loop_mod._pre_admission_stops
    finally:
        loop_mod._running_convs.discard(cid)
        loop_mod._pre_admission_stops.discard(cid)
