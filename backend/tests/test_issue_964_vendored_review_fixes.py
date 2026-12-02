"""Issue #964 review round: fixes to the vendored windows_mcp service.

Same import discipline as test_issue_962 (the vendored copy drags
mss/dxcam into sys.modules, tripping the #339 guard elsewhere): the
fixture scopes imports per-test and scrubs sys.modules afterwards. The
module is skipif'd off non-Windows: the vendored import chain pulls
fastmcp/mcp at module scope, which the Linux CI runners do not
install, so collection would error before any test ran.

Findings fixed here (each verified live on the #964 squash):

- the worker measured health freshness from after the SLOWEST probe,
  so a visual probe that succeeded before a slow desktop read renewed
  suppression for evidence older than the 250 ms window
  (control_worker.refresh_deadline now takes the observation time);
- refresh_deadline failed the coordinator open on ONE contended cycle
  even while the suppression deadline still had time left;
- a status() reader could observe a stale _emergency and undo the
  worker's just-committed recovery, blocking fresh input with nobody
  left to recover (control.py status now validates under the lock);
- a stalled call's expired timer leaked into the next call's
  generation, and a stale call's end_call cleared the new generation's
  clock (control.py begin/end_call now track the generation);
- an overlay capture whose resume missed its ack RESTORED the
  suspension counter, re-arming a suspension nobody owned
  (control_overlay.change timeout path keeps the decrement);
- consent cancellation left the dialog process running and released
  the gate before the worker's cleanup (cancel_current + a wait);
- the async WaitFor loop used blocking time.sleep, stalling every
  concurrent MCP request for the interval (tools/input.py);
- the region string "null" decoded to None and silently widened to a
  full-desktop capture (tools/_snapshot_helpers).
"""

import asyncio
import platform
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

VENDOR = Path(__file__).resolve().parents[1] / "bundled_toolkit" / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

# The import chain is NOT platform-neutral: control_ledger imports
# fastmcp and tools/input imports fastmcp + mcp at module scope (both
# vendored-only requirements), and the first of these to load raises
# ModuleNotFoundError on the Linux CI runners before any test can run.
# The logic under test only executes inside the Windows sandbox VM, so
# follow test_issue_962 and skip the whole module off-Windows.
pytestmark = pytest.mark.skipif(
    platform.system() != "Windows",
    reason="vendored windows_mcp import chain needs fastmcp/mcp "
    "(windows-mcp-requirements.txt), not installed off-Windows",
)


@pytest.fixture()
def windows_mcp_modules():
    """Import the vendored modules lazily and scrub sys.modules after.

    The vendored import chain pulls mss/dxcam into sys.modules, which
    trips test_issue_339's "no hook libraries loaded" guard elsewhere in
    the suite (the #962 lesson): import inside the fixture, remove every
    module the import added before the next test runs.
    """
    before = set(sys.modules)
    try:
        from windows_mcp.desktop import control, control_consent, control_worker
        from windows_mcp.tools import _snapshot_helpers, control_notifications

        return {
            "control": control,
            "control_consent": control_consent,
            "control_worker": control_worker,
            "snapshot_helpers": _snapshot_helpers,
            "notifications": control_notifications,
        }
    finally:
        for name in list(sys.modules):
            if name not in before:
                sys.modules.pop(name, None)


# ---------------------------------------------------------------- worker freshness


def _ai_coordinator(mods):
    """A coordinator parked mid-AI-ownership, suppression armed."""
    c = mods["control"].ControlCoordinator()
    c._state = "ai"
    c._suppress = True
    c._visual_armed = True
    c._deadline = time.monotonic() + 1.0
    return c


def test_refresh_deadline_uses_oldest_observation(windows_mcp_modules):
    """The 250 ms freshness window is measured from the OLDEST probe in
    the combined result: a visual probe sampled 400 ms before the
    refresh ran must NOT re-arm suppression; a fresh one still renews."""
    mods = windows_mcp_modules
    worker = mods["control_worker"]

    owner = _ai_coordinator(mods)
    real_time = worker.time
    worker.time = mock.MagicMock()
    worker.time.monotonic = lambda: 100.4
    try:
        # The visual probe ran at t=100.0; the refresh runs at t=100.4 —
        # the observation is already outside the 250 ms window.
        worker.refresh_deadline(owner, now=100.4, sampled_at=100.0)
        assert owner._suppress is False
    finally:
        worker.time = real_time

    owner2 = _ai_coordinator(mods)
    worker.time = mock.MagicMock()
    worker.time.monotonic = lambda: 100.05
    try:
        worker.refresh_deadline(owner2, now=100.05, sampled_at=100.05)
        assert owner2._suppress is True
        assert owner2._deadline == pytest.approx(101.05)
    finally:
        worker.time = real_time


def test_refresh_deadline_survives_one_contended_cycle(windows_mcp_modules):
    """A status() reader holding the lock must not fail the coordinator
    open while the suppression deadline still has time; past the
    deadline the fail-open stays."""
    mods = windows_mcp_modules
    worker = mods["control_worker"]

    owner = _ai_coordinator(mods)
    assert owner._lock.acquire(blocking=False)
    try:
        worker.refresh_deadline(owner, now=owner._deadline - 0.5)
    finally:
        owner._lock.release()
    assert owner._suppress is True  # lease untouched
    assert owner._emergency is False

    owner3 = _ai_coordinator(mods)
    assert owner3._lock.acquire(blocking=False)
    try:
        worker.refresh_deadline(owner3, now=owner3._deadline + 0.5)
    finally:
        owner3._lock.release()
    assert owner3._emergency is True  # expired deadline still fails open


# ---------------------------------------------------------------- stale emergency


def test_status_does_not_undo_a_committed_recovery(windows_mcp_modules):
    """A recovery that commits WHILE the fault reader is mid-cleanup
    must stand. The OLD shape read _emergency pre-lock and ran its
    cleanup afterwards, so a worker recovery landing inside that window
    got clobbered — the session ended 'unavailable' with the ledger
    shut and nobody left to recover it. The fixed shape validates the
    flag under the same lock the recovery uses."""
    mods = windows_mcp_modules
    control = mods["control"]
    c = control.ControlCoordinator()
    c.enabled = True
    c._state = "ready"
    c.input_ledger.enable()

    real_block_new = c.input_ledger.block_new

    def slow_block_new():
        real_block_new()
        # The reader is mid-cleanup here: exactly when a worker recovery
        # commits in production (the lock is not held during this hook).
        time.sleep(0.1)

    c.input_ledger.block_new = slow_block_new

    def commit_recovery():
        # Mirrors _recover_after_rehook's commit: under the lock, then
        # re-enable input.
        time.sleep(0.05)  # land inside the reader's block_new window
        with c._lock:
            c._emergency = False
            c._state = "user"
            c._last_user = time.monotonic()
        c.input_ledger.enable()

    t = threading.Thread(target=commit_recovery, daemon=True)
    t.start()
    c._emergency = True  # the reader's (stale) observation
    c.status()
    t.join(timeout=5)

    # The recovery stands: the stale fault verdict did not win.
    assert c._emergency is False
    assert c._state == "user"
    assert c.input_ledger._blocked is False


# ---------------------------------------------------------------- call lease


def test_stalled_call_timer_does_not_leak_into_next_generation(
    windows_mcp_modules,
):
    """Call A stalls past its lease; the tick ends A's AI period and a
    new generation opens. Call B must get a fresh stall timer, and A's
    late end_call must not clear B's clock."""
    mods = windows_mcp_modules
    c = mods["control"].ControlCoordinator()
    c.enabled = True
    c.input_ledger.enable()
    c._state = "ready"
    c._generation = 5
    c.call_lease_timeout_seconds = 30.0

    token_a = c.begin_call("A")
    assert c._state == "ai"
    assert c._active_call_generation == c._generation

    # A has stalled well past its lease.
    c._active_call_since = time.monotonic() - 31.0
    with c._lock:
        assert c._tick_locked(time.monotonic() + 1.0) is True  # ai -> ready
    gen_after_a = c._generation

    # B begins a call in the new generation: it must NOT inherit A's
    # expired timestamp.
    c.input_ledger.enable()  # the tick blocked new input; reopen for B
    token_b = c.begin_call("B")
    fresh_start = c._active_call_since
    assert fresh_start is not None
    assert time.monotonic() - fresh_start < 1.0, (
        "B inherited A's expired stalled-call timer"
    )
    assert c._generation > gen_after_a

    # A's late completion must not clear B's timer...
    c.end_call(token_a)
    assert c._active_call_since is not None
    # ...and B's own completion does.
    c.end_call(token_b)
    assert c._active_call_since is None
    assert c._active_call_generation is None


# ---------------------------------------------------------------- consent gate


def test_consent_cancellation_waits_for_dialog_cleanup(windows_mcp_modules):
    """Cancelling the request must kill the dialog process and WAIT for
    the worker's cleanup before close_consent releases the gate: the old
    path released first and left the dialog visible."""
    mods = windows_mcp_modules
    gate_cls = mods["notifications"].ControlToolGate
    consent_mod = mods["control_consent"]

    controller = mock.MagicMock()
    controller.open_consent.return_value = True
    controller.consent_countdown_seconds = 10

    order: list[str] = []
    killed = threading.Event()

    def fake_ask(seconds):
        killed.wait(timeout=5)
        order.append("cleanup")  # the worker's overlay-consent cleanup
        return "deny"

    def fake_cancel_current():
        killed.set()

    gate = gate_cls(controller, mock.MagicMock(), ask_consent=fake_ask)

    async def scenario():
        with mock.patch.object(consent_mod, "cancel_current", fake_cancel_current):
            controller.close_consent.side_effect = (
                lambda *a: order.append("close")
            )
            task = asyncio.ensure_future(gate._request_consent())
            await asyncio.sleep(0.05)  # let the worker thread start
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    assert order == ["cleanup", "close"], (
        "the gate released before the dialog worker finished cleanup"
    )
    # close_consent ran exactly once, with the killed dialog's answer.
    controller.close_consent.assert_called_once_with("deny")


# ---------------------------------------------------------------- region parsing


def test_region_string_null_is_rejected(windows_mcp_modules):
    mods = windows_mcp_modules
    with pytest.raises(ValueError):
        mods["snapshot_helpers"]._as_region("null")


def test_region_string_valid_inputs_still_parse(windows_mcp_modules):
    mods = windows_mcp_modules
    assert mods["snapshot_helpers"]._as_region(None) is None  # omitted stays valid
    assert mods["snapshot_helpers"]._as_region([0, 0, 10, 10]) == [0, 0, 10, 10]
    assert mods["snapshot_helpers"]._as_region("[1,2,3,4]") == [1, 2, 3, 4]
    with pytest.raises(ValueError):
        mods["snapshot_helpers"]._as_region("5")  # non-array decode rejects


def test_region_string_error_names_the_expected_shape(windows_mcp_modules):
    mods = windows_mcp_modules
    with pytest.raises(ValueError, match="array of integers"):
        mods["snapshot_helpers"]._as_region("null")


# ---------------------------------------------------------------- overlay timeout


def test_overlay_timeout_keeps_suspension_decrement(windows_mcp_modules):
    """A capture that hid the indicator but missed its resume ack must
    KEEP the suspension decrement: restoring the counter re-armed a
    suspension the owner no longer holds. Visible-state fields still
    roll back, with a version bump for the redraw."""
    from windows_mcp.desktop import control_overlay

    ind = control_overlay._Indicator()
    ind.thread = mock.MagicMock()
    ind.thread.is_alive.return_value = True
    ind.applied = 0  # never acks
    ind.suspended = 1  # the hide is in effect
    ind.active = True
    ind.pending = False
    ind.consent = False
    ind.generation = 1
    ind.version = 0

    with mock.patch.object(control_overlay, "_ACK_TIMEOUT_SECONDS", 0.05):
        with pytest.raises(RuntimeError, match="did not acknowledge"):
            ind.change(suspended=-1, active=False, generation=2)

    # The decrement was KEPT; the counter did NOT snap back to 1.
    assert ind.suspended == 0
    assert ind.active is True  # visible state rolled back
    assert ind.missed_ack is True
    assert ind.version == 2  # request bump + rollback bump


# ---------------------------------------------------------------- async WaitFor


def test_waitfor_polls_without_blocking_the_loop(windows_mcp_modules):
    """wait_for_tool is async and runs on the event loop: its poll sleep
    must be an await, or every concurrent MCP request stalls for the
    interval."""
    from windows_mcp.tools import input as input_mod

    source = Path(input_mod.__file__).read_text(encoding="utf-8")
    seg = source[source.index("async def wait_for_tool"):]
    for terminator in ("\n    async def ", "\n    def "):
        if terminator in seg:
            seg = seg[: seg.index(terminator)]
            break
    assert "time.sleep(" not in seg, (
        "blocking time.sleep inside the async WaitFor loop stalls the "
        "whole event loop for the interval"
    )
    assert "await asyncio.sleep(min(interval, remaining))" in seg


# ---------------------------------------------------------------- hook rotation


def test_rotation_failure_retries_inside_the_running_pump(windows_mcp_modules):
    """A failed hook rotation must retry inside the running pump (bounded,
    with backoff) instead of escaping to the outer handler and killing
    the monitor thread. Shape check on the rotation block."""
    from windows_mcp.desktop import control_win32

    source = Path(control_win32.__file__).read_text(encoding="utf-8")
    body = source[source.index("if owner._rotate or time.monotonic()"):]
    body = body[: body.index("# Block until there is something to pump")]
    assert "for attempt in range(3):" in body
    assert "time.sleep(0.2 * (attempt + 1))" in body
    # Only the FINAL attempt re-raises onto the startup error path.
    assert body.index("if attempt == 2:") < body.index("raise")
