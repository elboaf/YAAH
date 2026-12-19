"""#1204 (epic #1196, ADR-0036) - the reattach client flow, proven end to end.

Acceptance criterion: a client disconnects mid-run, reconnects, and
reconstructs the FULL outcome with no lost events, driven by backend
truth. This suite pins the backend half of that contract on the real
machinery (the real /ws route, the real /api/agents/tape endpoint, the
real tape buffers and hub cursors); the run body itself is stubbed at
the INNER seam (_run_agent_claimed + the claim path), the same seam the
#1182/#1201/#1203 suites use - no model, no network.

Shape note: the run driver lives on a BACKGROUND thread with its own
event loop. The hub delivers socket frames on the loop that OWNS the
session (the TestClient portal loop) via run_coroutine_threadsafe, and
the real run_agent tap publishes from the driver's loop - a driver on
the test loop would starve the TestClient portal (whose blocking calls
wedge that same loop). Disconnect is EXPLICIT (ws.close() + a polled
hub-drop wait): the TestClient portal's context exit does not reliably
close the socket before the test continues (observed: the session
stayed registered). Every socket is opened through _socket() below,
which closes it (and waits for the route task) on EVERY exit path - an
un-closed session intermittently wedges TestClient.__exit__ on the
portal join.

Pinned behaviors, mapped to the acceptance lines:

  1. RUNNING reattach (test_reattach_during_run_reconstructs_the_exact_
     sequence): a client subscribes mid-run, records the ack cursor,
     disconnects; the run keeps going and appends more events; on
     reconnect the catch-up poll (after=<the client's own cursor>) plus
     the subsequent live frames reconstruct the exact event sequence -
     contiguous tape_seq values, no gaps, no duplicates - and the
     snapshot truthfully reports running==true.
  2. ENDED reattach (test_reattach_after_run_ended_reports_settled_
     truth_and_outcome): the run settles while the client is
     disconnected; the reconnect snapshot reports running==false, the
     outcome event is in the window served after the stale cursor (and
     in the snapshot's `outcome` field), and the catch-up tail is
     exactly the missed tail.
  3. Sequence continuity (test_tape_sequence_is_contiguous_across_runs):
     the cumulative counter does NOT reset between runs - a client
     resuming with the old cursor gets the next run's events, strictly
     contiguous, no replay from 0.
  4. Tape-window cap (test_tape_catch_up_after_cap_respects_the_window):
     the tape is the LIVE TAIL (ADR-0036: the DB transcript is the
     durable record). With TAPE_EVENT_CAP small, catch-up after a long
     disconnect returns only the surviving window; the server stays
     truthful about the trim (offset == the last served seq, the window
     starts exactly where the cap says, the outcome survives the trim,
     resuming from the hub cursor re-fetches nothing).
  5. Epoch pin (test_epoch_change_is_surfaced_to_a_reconnecting_client):
     a backend restart resets tape sequences; stamped frames and the
     ack/snapshot carry the epoch, so a client whose epoch changed
     between disconnect and reconnect sees the new one on the reconnect's
     ack AND snapshot (the client's cursor-reset signal).

Event reading follows the #1201 convention: events are read from the hub
(the live tail) and the tape (catch-up), never a response body.
"""

import asyncio
import contextlib
import json
import threading
import time

import pytest
from starlette.testclient import TestClient

from backend.agent import hub as hub_mod
from backend.agent import loop as loop_mod
from backend.agent import scheduler as scheduler_mod
from backend.main import app

CONV = 4255  # distinct from the #1182 suite's CONV (4242)

# Every started _RunDriver, so the _clean_runs fixture can stop+join
# drivers the test leaked (an assertion failure between driver start and
# the drain would otherwise park the thread on a gate forever).
_ACTIVE_DRIVERS = []


def _seqs(events):
    return [ev["tape_seq"] for ev in events]


def _wait_until(pred, timeout=10.0):
    """Poll `pred` until True (thread-safe observations only)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _tape_offset(cid):
    with scheduler_mod._tape_lock:
        buf = scheduler_mod._tape_buffers.get(cid)
        return buf["seq"] if buf else 0


@contextlib.contextmanager
def _socket(client, url):
    """A websocket that CANNOT outlive the TestClient portal.

    starlette's WebSocketTestSession exits via ``fut.result`` + cancel
    and its portal thread only winds down once the route coroutine ends
    - an un-closed session can wedge TestClient.__exit__ on the portal
    join (observed intermittently). This helper closes the socket and
    waits for the ASGI task to finish INSIDE the ``with TestClient``
    block, on every path including assertion failures.

    Yields the raw WebSocketTestSession: ``ws.close()`` sends the
    disconnect frame and waits for the route's finally; the helper then
    runs the session's own __exit__ (cancel + portal join) so no session
    portal can outlive the block. Both are safe to repeat.
    """
    ws = client.websocket_connect(url).__enter__()
    try:
        yield ws
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001 - teardown best effort
            pass
        try:
            ws.__exit__(None, None, None)
        except Exception:  # noqa: BLE001 - teardown best effort
            pass


@pytest.fixture
def _clean_runs(monkeypatch):
    """Drop hub/claim/driver/tape state so tape sequences start at 0.

    Depends on `monkeypatch` (CodeRabbit round 2): the dependency forces
    pytest to set monkeypatch up BEFORE this fixture and tear it down
    AFTER it, so the driver drain below runs while the patches that keep
    drivers off the real agent loop are still armed. Without it, a
    still-running driver could observe restored production functions
    mid-teardown.
    """
    from backend.agent.loop import _handoff_custody

    hub_mod.reset()
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    _handoff_custody.clear()
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers.clear()
    yield
    # Stop every driver the test leaked BEFORE the state clears: a parked
    # driver would otherwise strand the run claim in _running_convs, keep
    # a stale _run_loops entry, and let a late gate release resurrect the
    # tape buffer we are about to drop. Individual failures are swallowed
    # (reported) so one wedged driver cannot skip the rest.
    for driver in list(_ACTIVE_DRIVERS):
        try:
            driver.shutdown()
        except Exception as exc:  # noqa: BLE001 - teardown best effort
            print(f"[1204] driver shutdown failed for cid={driver.cid}: "
                  f"{exc!r}")
    # Report (not assert) the survivors BEFORE clearing: a driver that
    # outlived shutdown() means teardown state may be stale - visible,
    # but never masking the test's own failure.
    for driver in list(_ACTIVE_DRIVERS):
        if driver._thread.is_alive():
            print(f"[1204] WARNING: driver cid={driver.cid} survived "
                  f"shutdown; teardown state may be stale")
    _ACTIVE_DRIVERS.clear()
    hub_mod.reset()
    loop_mod._running_convs.clear()
    loop_mod._server_runs.clear()
    loop_mod._reserved_cancel_events.clear()
    _handoff_custody.clear()
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers.clear()


class _RunDriver:
    """A controlled run body on a background thread/loop.

    Construction starts the run and parks it on a PRE-gate BEFORE the
    first event - so the caller can subscribe first and see every event
    live. ``start()`` releases the pre-gate: step 0 is appended to the
    tape and fanned out, then the run parks on step 0's gate. Each
    ``release()`` advances exactly one step; ``release_all()`` drains
    the run to its terminal event. ``finished`` fires when the generator
    ends (the real run_agent finally ran: tape settle + claim release).

    Gates are asyncio.Event objects owned by the driver loop; they are
    only ever set via call_soon_threadsafe (never a cross-thread set()).
    """

    def __init__(self, monkeypatch, cid, lines):
        self.cid = cid
        self.lines = list(lines)
        self.finished = threading.Event()
        self._pre = asyncio.Event()
        self._gates = [asyncio.Event() for _ in lines]
        self._parked = threading.Event()
        self._next = 0
        self._loop = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        # The claim + body stubs are installed BEFORE construction so the
        # driver thread's first run_agent call sees them (the same seam
        # the #1182/#1201/#1203 suites stub).
        async def _always_claim(conversation_id):
            # Match the real claim's observable state: the endpoint's
            # verdict read checks _running_convs, and the tape snapshot's
            # live-claim answer reads agent_is_running.
            loop_mod._running_convs.add(conversation_id)
            return True

        async def _body(conversation_id, user_text, workspace="", **kwargs):
            await self._pre.wait()
            for i, line in enumerate(self.lines):
                yield line
                await self._gates[i].wait()

        monkeypatch.setattr(loop_mod, "_run_agent_claimed", _body)
        monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                            _always_claim)
        self._task = None
        self._thread.start()
        _ACTIVE_DRIVERS.append(self)
        self._parked.wait(timeout=10)

    def _serve(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            self._task = loop.create_task(self._run())
            # Signal readiness only AFTER the task exists: a shutdown()
            # arriving from here on always finds a task to cancel
            # (CodeRabbit round 2 - the old pre-task signal left a
            # window where shutdown skipped cancellation entirely and
            # the driver parked past the fixture join).
            self._parked.set()
            loop.run_until_complete(self._task)
        finally:
            # Also covers the shutdown-cancel path: the cancellation is
            # delivered inside _run(), which swallows BaseException, so
            # run_until_complete returns and this finally still fires.
            self.finished.set()

    async def _run(self):
        try:
            async for _ in loop_mod.run_agent(
                    self.cid, "go", "", persist_user=False):
                pass
        except BaseException:  # noqa: BLE001 - teardown best effort
            pass

    # -- thread-safe controls ------------------------------------------------

    def start(self):
        """Begin the run: step 0 lands on the tape + hub, then parks."""
        self._loop.call_soon_threadsafe(self._pre.set)

    def release(self):
        """Advance the run one step."""
        assert self._next < len(self.lines), "run already drained"
        gate = self._gates[self._next]
        self._next += 1
        self._loop.call_soon_threadsafe(gate.set)

    def release_all(self):
        """Advance the run through every remaining step (drain)."""
        while self._next < len(self.lines):
            self.release()

    def wait_finished(self, timeout=10):
        done = self.finished.wait(timeout)
        assert done, "the driver never finished"
        return True

    def shutdown(self, timeout=10):
        """Unconditional, idempotent teardown of this driver.

        Safe to call on a finished or half-dead driver; never raises.
        Removes itself from _ACTIVE_DRIVERS up front, so the
        _clean_runs fixture never double-stops it.
        """
        try:
            _ACTIVE_DRIVERS.remove(self)
        except (ValueError, TypeError):
            pass
        loop = self._loop
        if loop is not None and not loop.is_closed():
            # Gate on is_closed(), not is_running(): a not-yet-started
            # loop is not running but WILL run, and a callback queued via
            # call_soon_threadsafe on it executes the moment the loop
            # spins up (CodeRabbit round 2 - the is_running gate skipped
            # cancellation in exactly that window). Never task.cancel()
            # cross-thread; the cancellation is delivered inside _run(),
            # which swallows BaseException, so the driver settles itself.
            def _cancel_run():
                task = self._task
                if task is not None and not task.done():
                    task.cancel()
            try:
                loop.call_soon_threadsafe(_cancel_run)
            except RuntimeError:
                pass  # the loop closed mid-call - nothing to cancel
            if self._task is None:
                # The task does not exist yet: belt-and-braces stop, so
                # a loop that then starts runs only the queued callback
                # and exits instead of spinning a parked coroutine.
                def _stop_soon():
                    loop.stop()
                try:
                    loop.call_soon_threadsafe(_stop_soon)
                except RuntimeError:
                    pass
        try:
            self._thread.join(timeout)
        except RuntimeError:
            pass  # join on our own thread - ignore
        try:
            if loop is not None and not loop.is_closed():
                loop.close()
        except RuntimeError:
            pass  # best-effort close


# ---------------------------------------------------------------------------
# 1. RUNNING reattach: disconnect mid-run, reconnect while it still runs.
# ---------------------------------------------------------------------------

def test_reattach_during_run_reconstructs_the_exact_sequence(
        _clean_runs, monkeypatch):
    """AC line 1: mid-run disconnect + reconnect reconstructs the full
    outcome with no gaps, no duplicates, running==true.

    Scenario on the real surfaces:
      - client A subscribes BEFORE the run starts (ack cursor 0);
      - the run emits A1 live to A; A records it (tape_seq 1);
      - client A disconnects (socket closed -> hub drop_session);
      - the run advances (A2, A3) while nobody listens;
      - client B reconnects mid-run: subscribe (ack cursor = backend
        truth, 3), GET tape after=<A's own last-delivered seq, 1>;
      - the run finishes (A4 + done); client B receives the tail live;
      - B's reconstruction = A's live frame + catch-up + tail: seqs
        [1,2,3,4,5], strictly contiguous, no duplicates, terminal
        'done' present; the mid-run snapshot reports running==true.
    """
    with TestClient(app) as client:
        # DISCONNECT is explicit (ws.close() + a polled hub-drop wait):
        # the portal's context exit does not reliably close the socket.
        # _socket guarantees the close even on an assertion-failure path
        # (an un-closed session wedges TestClient.__exit__ on the join).
        with _socket(client, "/ws") as ws1:
            ws1.send_text(json.dumps(
                {"type": "subscribe", "conversation_id": CONV}))
            ack1 = json.loads(ws1.receive_text())
            # Nothing recorded yet: the ack cursor is the backend's truth.
            assert ack1 == {"type": "subscribed", "conversation_id": CONV,
                            "tape_cursor": 0,
                            "epoch": hub_mod.BACKEND_EPOCH}

            driver = _RunDriver(monkeypatch, CONV, [
                loop_mod._ndjson({"type": "text", "text": "step-1"}),
                loop_mod._ndjson({"type": "text", "text": "step-2"}),
                loop_mod._ndjson({"type": "text", "text": "step-3"}),
                loop_mod._ndjson({"type": "text", "text": "step-4"}),
                loop_mod._ndjson({"type": "done"}),
            ])
            driver.start()
            assert _wait_until(lambda: _tape_offset(CONV) >= 1)
            # A1 arrives live on the socket, stamped by the backend.
            frame_a1 = json.loads(ws1.receive_text())
            assert frame_a1["type"] == "run_event"
            assert frame_a1["event"] == {"type": "text", "text": "step-1"}
            assert frame_a1["tape_seq"] == 1
            assert frame_a1["epoch"] == hub_mod.BACKEND_EPOCH

            # DISCONNECT mid-run: the socket closes; the route's finally
            # drops the session socket-wide.
            ws1.close()
            driver.release()  # -> A2
            driver.release()  # -> A3
            assert _wait_until(
                lambda: hub_mod.subscriber_count(CONV) == 0), \
                "the dropped session was never removed from the hub"

        # The run advanced while nobody was listening.
        assert _wait_until(lambda: _tape_offset(CONV) >= 3), \
            "A2/A3 never landed on the tape"

        # The truth mid-run: claimed AND buffer-armed; the events
        # appended while the client was gone are all on the tape.
        snap_mid = client.get(
            f"/api/agents/tape?conversation_id={CONV}&after=0").json()
        assert snap_mid["running"] is True
        assert _seqs(snap_mid["events"]) == [1, 2, 3]

        # RECONNECT: fresh socket, subscribe, ack, catch-up after the
        # DISCONNECTED client's own cursor (1) - not the new ack's
        # cursor (3): the reattaching client resumes where IT stopped.
        with _socket(client, "/ws") as ws2:
            ws2.send_text(json.dumps(
                {"type": "subscribe", "conversation_id": CONV}))
            ack2 = json.loads(ws2.receive_text())
            # Backend truth: A2, A3 landed while nobody was listening.
            assert ack2["tape_cursor"] == 3

            snap = client.get(
                f"/api/agents/tape?conversation_id={CONV}&after=1").json()
            assert snap["running"] is True
            assert _seqs(snap["events"]) == [2, 3]

            # The run finishes while the client is attached again:
            # release A4 and the terminal done.
            driver.release()
            driver.release()
            # The 5th release drains the FINAL gate (the body awaits one
            # gate AFTER the terminal done line): without it the run
            # generator parks there forever and its finally - the claim
            # release - never runs. (T3/T4 use release_all(); T1 releases
            # one step at a time to stage the live tail.)
            driver.release()
            tail = [json.loads(ws2.receive_text()) for _ in range(2)]
            assert [f["event"]["type"] for f in tail] == ["text", "done"]
            assert [f["tape_seq"] for f in tail] == [4, 5]

        # ---- RECONSTRUCTION: pre-disconnect live frame + catch-up
        # + post-reconnect tail. No gaps, no duplicates.
        reconstructed = (
            [frame_a1]
            + [{"type": "run_event", "event": ev,
                "tape_seq": ev["tape_seq"]} for ev in snap["events"]]
            + tail
        )
        seqs = [r["tape_seq"] for r in reconstructed]
        assert seqs == [1, 2, 3, 4, 5]           # strictly contiguous
        assert len(set(seqs)) == len(seqs)        # no duplicates
        assert [r["event"]["type"] for r in reconstructed] == \
            ["text", "text", "text", "text", "done"]
        # The outcome is IN the reconstruction: the terminal event.
        # (The hub POPS tape_seq from the event onto the frame - the
        # live tail's event dict carries the type only; the frame's
        # own tape_seq was pinned above.)
        assert reconstructed[-1]["event"] == {"type": "done"}
        assert reconstructed[-1]["tape_seq"] == 5

        # Settled truth: resume from the cursor re-fetches nothing
        # and the run reads as ended. (The snapshot poll comes FIRST:
        # the claim release rides the run generator's finally on the
        # driver loop, which can lag the tape settle by a few ms -
        # wait_finished afterwards waits for the generator to end.)
        assert _wait_until(
            lambda: client.get(
                f"/api/agents/tape?conversation_id={CONV}&after=5"
            ).json()["running"] is False, timeout=10), \
            "the tape endpoint never reported running==false"
        snap_end = client.get(
            f"/api/agents/tape?conversation_id={CONV}&after=5").json()
        assert snap_end["events"] == []
        assert driver.wait_finished(timeout=10)


# ---------------------------------------------------------------------------
# 2. ENDED reattach: the run settles while the client is disconnected.
# ---------------------------------------------------------------------------

def test_reattach_after_run_ended_reports_settled_truth_and_outcome(
        _clean_runs, monkeypatch):
    """AC line 2: the run settles during the disconnect; on reconnect the
    snapshot reports running==false, the outcome is in the window served
    after the stale cursor, and the tail is exactly what was missed."""
    with TestClient(app) as client:
        # _socket guarantees the close even on an assertion-failure path
        # (an un-closed session wedges TestClient.__exit__ on the join).
        with _socket(client, "/ws") as ws1:
            ws1.send_text(json.dumps(
                {"type": "subscribe", "conversation_id": CONV}))
            ack = json.loads(ws1.receive_text())
            assert ack["tape_cursor"] == 0  # nothing recorded yet

            driver = _RunDriver(monkeypatch, CONV, [
                loop_mod._ndjson({"type": "text", "text": "working"}),
                loop_mod._ndjson({"type": "done"}),
            ])
            driver.start()
            assert _wait_until(lambda: _tape_offset(CONV) >= 1)
            frame = json.loads(ws1.receive_text())
            assert frame["event"] == {"type": "text", "text": "working"}
            assert frame["tape_seq"] == 1

            # DISCONNECT: the client is gone for the whole run.
            ws1.close()
            driver.release()
            assert _wait_until(
                lambda: hub_mod.subscriber_count(CONV) == 0), \
                "the dropped session was never removed from the hub"

        # The run settles ENTIRELY while nobody is listening.
        driver.release_all()
        assert driver.wait_finished(timeout=10)

        # RECONNECT after the run ended.
        with _socket(client, "/ws") as ws2:
            ws2.send_text(json.dumps(
                {"type": "subscribe", "conversation_id": CONV}))
            ack2 = json.loads(ws2.receive_text())
            # The ack cursor names the run's end: backend truth.
            assert ack2["tape_cursor"] == 2

            # Catch-up from the STALE cursor (the last seq the
            # disconnected client actually saw): the missed tail,
            # INCLUDING the terminal outcome event.
            snap = client.get(
                f"/api/agents/tape?conversation_id={CONV}&after=1").json()
            assert snap["running"] is False      # settled truth
            assert _seqs(snap["events"]) == [2]
            assert snap["events"][0] == {"type": "done", "tape_seq": 2}
            # The outcome is carried as a first-class snapshot field.
            assert snap["outcome"] == {"type": "done", "tape_seq": 2}
            # Full history from 0 is also served (page-reload shape).
            full = client.get(
                f"/api/agents/tape?conversation_id={CONV}&after=0").json()
            assert _seqs(full["events"]) == [1, 2]
            assert full["offset"] == 2
            assert full["running"] is False


# ---------------------------------------------------------------------------
# 3. Sequence continuity across the reconnect boundary / across runs.
# ---------------------------------------------------------------------------

def test_tape_sequence_is_contiguous_across_runs(_clean_runs, monkeypatch):
    """AC line 3: the sequence counter does NOT reset per run - a client
    holding the old cursor gets the next run's events, strictly
    contiguous, no replay from 0."""
    # Run A through the real tap.
    driver_a = _RunDriver(monkeypatch, CONV, [
        loop_mod._ndjson({"type": "text", "text": "run-a"}),
        loop_mod._ndjson({"type": "done"}),
    ])
    driver_a.start()
    driver_a.release_all()
    assert driver_a.wait_finished(timeout=10)
    snap_a = scheduler_mod.tape_snapshot(CONV)
    assert _seqs(snap_a["events"]) == [1, 2]
    assert snap_a["offset"] == 2

    # Run B in the SAME conversation: the fresh buffer CONTINUES the
    # cumulative sequence (rearm_interactive_tape).
    driver_b = _RunDriver(monkeypatch, CONV, [
        loop_mod._ndjson({"type": "text", "text": "run-b-1"}),
        loop_mod._ndjson({"type": "text", "text": "run-b-2"}),
        loop_mod._ndjson({"type": "done"}),
    ])
    driver_b.start()
    driver_b.release_all()
    assert driver_b.wait_finished(timeout=10)
    snap_b = scheduler_mod.tape_snapshot(CONV)
    assert snap_b["offset"] == 5
    assert _seqs(snap_b["events"]) == [3, 4, 5]

    # The reconnect-boundary shape: a reconciler holding run A's offset
    # (2) resumes and gets run B's events - never nothing, never a replay
    # from 0. Strictly contiguous across the boundary.
    resume = scheduler_mod.tape_snapshot(CONV, after=2)
    assert _seqs(resume["events"]) == [3, 4, 5]
    assert resume["offset"] == 5


# ---------------------------------------------------------------------------
# 4. Tape-window cap: catch-up after a long disconnect returns only the
#    surviving window, and the server stays truthful about the trim.
# ---------------------------------------------------------------------------

def test_tape_catch_up_after_cap_respects_the_window(_clean_runs,
                                                      monkeypatch):
    """AC line 4 (ADR-0036): the tape is the LIVE TAIL, the DB
    transcript is the durable record. With TAPE_EVENT_CAP small, a
    catch-up poll after a long disconnect returns only the surviving
    window - but the response stays CONSISTENT: offset is the true last
    seq, the window starts exactly where the cap says, the outcome
    survives the trim, and resuming from the hub cursor re-fetches
    nothing (no double-delivery on reconnect)."""
    monkeypatch.setattr(scheduler_mod, "TAPE_EVENT_CAP", 5)
    driver = _RunDriver(monkeypatch, CONV, [
        loop_mod._ndjson({"type": "text", "text": f"chunk-{i}"})
        for i in range(12)
    ] + [loop_mod._ndjson({"type": "done"})])

    try:
        driver.start()
        driver.release_all()
        assert driver.wait_finished(timeout=10)

        snap = scheduler_mod.tape_snapshot(CONV, after=0)
        # 13 events appended; the window holds the last 5.
        assert snap["offset"] == 13
        assert _seqs(snap["events"]) == [9, 10, 11, 12, 13]
        # Truthful cursor semantics: the window starts exactly one cap
        # before the offset, and the last served seq IS the offset.
        assert snap["events"][-1]["tape_seq"] == snap["offset"]
        assert snap["events"][0]["tape_seq"] == \
            snap["offset"] - len(snap["events"]) + 1
        # The terminal outcome SURVIVES the trim (kept per-buffer).
        assert snap["outcome"] == {"type": "done", "tape_seq": 13}
        assert snap["running"] is False
        # The hub cursor names the true end: a resume re-fetches nothing.
        assert hub_mod.tape_cursor(CONV) == 13
        assert scheduler_mod.tape_snapshot(CONV, after=13)["events"] == []
    finally:
        try:
            driver.release_all()
        except Exception:  # noqa: BLE001 - drain is best-effort teardown;
            pass          # an over-release assert must not mask the
                          # original failure (the fixture shuts the
                          # driver down unconditionally anyway)


# ---------------------------------------------------------------------------
# 5. Epoch pin: a change between disconnect and reconnect is surfaced.
# ---------------------------------------------------------------------------

def test_epoch_change_is_surfaced_to_a_reconnecting_client(_clean_runs,
                                                            monkeypatch):
    """AC line 5: a backend restart (new epoch) resets tape sequences;
    the client detects it via the ack/snapshot epoch and resets its
    cursors (the BACKEND_EPOCH contract, hub.py). Pin: a stamped frame
    delivered BEFORE the change carries the OLD epoch; the reconnect's
    ack AND snapshot carry the NEW one - the epoch delta is visible on
    the reconnect surface, which is the client's cursor-reset signal."""
    epoch1 = hub_mod.BACKEND_EPOCH
    epoch2 = "epoch-two-test-seam"

    # A stamped tape event + hub frame while epoch-1 is live: the real
    # _tape_append stamps, the real fanout_line carries the epoch on the
    # stamped frame. The fan-out is published on a background loop so the
    # hub's create_task delivery actually runs (no running loop on this
    # thread otherwise).
    scheduler_mod._tape_append(CONV, {"type": "text", "text": "before"})
    frames = []

    async def send(payload):
        frames.append(json.loads(payload))

    async def publish():
        hub_mod.fanout_line(
            CONV, {"type": "text", "text": "before", "tape_seq": 1})

    loop = asyncio.new_event_loop()
    try:
        hub_mod.subscribe(CONV, {"send": send, "loop": None})
        loop.run_until_complete(publish())
        loop.run_until_complete(asyncio.sleep(0.05))
    finally:
        loop.close()
    assert frames, "the stamped frame must have fanned out"
    assert frames[0]["epoch"] == epoch1
    assert frames[0]["tape_seq"] == 1

    # The backend "restarts": new epoch (the documented test seam, hub.py's
    # YAAH_BACKEND_EPOCH). The reconnect surface must carry it.
    monkeypatch.setattr(hub_mod, "BACKEND_EPOCH", epoch2)

    with TestClient(app) as client:
        with _socket(client, "/ws") as ws:
            ws.send_text(json.dumps(
                {"type": "subscribe", "conversation_id": CONV}))
            ack = json.loads(ws.receive_text())
            assert ack["epoch"] == epoch2
            assert ack["epoch"] != epoch1
            snap = client.get(
                f"/api/agents/tape?conversation_id={CONV}&after=0").json()
            assert snap["epoch"] == epoch2
            # And the stale-cursor catch-up still serves the window
            # truthfully under the new epoch (sequences kept counting).
            assert _seqs(snap["events"]) == [1]