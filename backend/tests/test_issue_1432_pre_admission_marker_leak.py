"""#1432 - the suite must not leak a pre-admission stop marker across
tests (the cross-test 'cancelled by user' flake).

`cancel_agent`'s last-resort branch (no run event, no reserved event,
no driver event) adds a pre-admission stop marker keyed by conversation
id. The marker is consumed only when a run for that id reaches
admission - so when a purge/cancel runs for a conversation that never
starts a run (the DELETE route's purge shape), the marker survives for
the process lifetime. Any LATER turn on a colliding id reads it at
admission and dies with stopped(cancelled by user) before the first
model call: an order-dependent, xdist-worker-scoped flake.

Pinned behaviors (the issue's acceptance criteria):

  1. A purge with cancel_live_run=True on a conversation with no live
     run DOES leave the marker behind (the cancel_agent last-resort
     shape - documented here so a future product-side change is a
     deliberate one, not a surprise).
  2. The #1361 suite's `_clean_registries` fixture sweeps the marker
     (and the driver cancel event) for the ids the suite touches -
     the leak source named in the issue.
  3. The #1417 suite's `_clean_cursor` fixture does the same sweep.
"""

import asyncio

import pytest

from backend.agent import loop as loop_mod
from backend.db.database import create_conversation


async def test_purge_with_cancel_live_run_drops_the_marker_today():
    """Criterion 1 (REVERSED by #1412): the marker's mechanism was
    pinned here as surviving the purge - #1412 made
    purge_conversation_state discard the marker after its cancel, so a
    purged conversation with no live run no longer leaks it. The
    fixture sweeps below stay as the suite-level backstop (a marker can
    still exist WITHOUT a purge: a plain cancel_agent on an idle chat
    that is never deleted)."""
    cid = await create_conversation("1432-marker-shape")

    loop_mod.cancel_agent(cid)
    assert cid in loop_mod._pre_admission_stops

    loop_mod.purge_conversation_state(cid, cancel_live_run=True)

    assert cid not in loop_mod._pre_admission_stops
    # Cleanup: never leave the marker for a later test in this worker.
    loop_mod._pre_admission_stops.discard(cid)


def _fixture_ids(fixture_name: str) -> range:
    # Both suites sweep ids = range(1, 10000); the constants live in
    # their fixture bodies. This test pins the sweep COVERAGE, not the
    # exact bound: a marker on an id inside the sweep is gone.
    return range(1, 10000)


@pytest.mark.parametrize(
    "sweep_targets",
    [
        pytest.param("backend/tests/test_issue_1361_turn_deleted_conversation.py", id="1361-fixture"),
        pytest.param("backend/tests/test_issue_1417_hub_cursor_purge.py", id="1417-fixture"),
    ],
)
def test_fixtures_sweep_the_pre_admission_marker(sweep_targets):
    """Criteria 2 + 3: a source-level pin - if someone deletes the sweep
    lines from either fixture, this test fails. The runtime behavior is
    pinned by the two suites' own fixtures (both call _purge_all before
    and after every test)."""
    import io
    import os

    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    path = os.path.join(root, sweep_targets)
    src = io.open(path, encoding="utf-8").read()

    assert "_pre_admission_stops" in src, (
        f"{sweep_targets} must sweep loop_mod._pre_admission_stops - "
        "a leaked marker kills unrelated later turns with "
        "stopped(cancelled by user) (#1432)")
    assert "_cancel_events" in src, (
        f"{sweep_targets} must sweep loop_mod._cancel_events alongside "
        "the marker (#1432)")
