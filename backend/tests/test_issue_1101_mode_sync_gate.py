#1101 review round 2 (CodeRabbit, thread on backend/main.py): a mode saved
# from a paired phone takes effect at the tool gate on the next call of a
# running turn, while every client's indicator can still show the old mode.
# The fix: the save opens a pending-change record; the gate holds each
# gated call until every connected client's tape poll acknowledged the new
# mode (or the 5 s hold lapsed, so a dead client cannot wedge the loop).
#
# These tests pin the gate-side contract:
#   - a pending change holds a gate whose mode differs from the pending one
#   - the saving client's own mode (== pending) is never held
#   - every connected client acking releases the hold immediately
#   - a poll with a stale mode does not ack
#   - the hold lapses after the timeout (bounded worst case)
#   - PUT /api/config opens the record; the tape endpoint acks and reports
# Run: python -m pytest backend/tests/test_issue_1101_mode_sync_gate.py -v
import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import loop, scheduler as sched
from backend.agent.config import load_config, save_config
from backend.main import app

DESKTOP = ("127.0.0.1", 51000)


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    saved = load_config()
    monkeypatch.setattr(loop, "_pending_mode_changes", {})
    loop._in_flight_tools.clear()
    yield
    loop._in_flight_tools.clear()
    save_config(saved)


def _register_client(conv_id: int):
    """A connected client: an in-flight tool call in conv_id's stream."""
    loop._track_tool_start(conv_id, {"call_id": f"c{conv_id}", "name": "bash"})


# ------------------------------------------------------------- gate unit


@pytest.mark.asyncio
async def test_pending_change_holds_every_gate_reader():
    """The review's shape (round 3, corrected): the phone saved `full`; a
    gate reading the new `full` while a client still shows `ask` must NOT
    run unsandboxed immediately - reading the pending value is no longer a
    pass-through, so BOTH readers hold until the clients ack."""
    loop.note_access_mode_change("full")
    _register_client(101)
    assert loop._gate_mode_wait("full") == loop._ACCESS_MODE_CHANGE_TIMEOUT
    assert loop._gate_mode_wait("ask") == loop._ACCESS_MODE_CHANGE_TIMEOUT


@pytest.mark.asyncio
async def test_all_clients_acking_releases_the_hold():
    loop.note_access_mode_change("full")
    _register_client(101)
    _register_client(102)
    assert not loop.ack_access_mode(101, "full")
    assert loop.ack_access_mode(102, "full")
    # Settled: the next gate reads no hold - for either reader - and the
    # record is gone.
    assert loop._gate_mode_wait("full") == 0.0
    assert loop._gate_mode_wait("ask") == 0.0
    assert loop._pending_mode_changes == {}


@pytest.mark.asyncio
async def test_one_of_two_clients_acking_does_not_settle():
    """Round 3 coverage ask: multiple connected clients - one ack alone
    must NOT settle the record while the other still shows the old mode."""
    loop.note_access_mode_change("full")
    _register_client(101)
    _register_client(102)
    assert not loop.ack_access_mode(101, "full")
    assert loop._gate_mode_wait("ask") == loop._ACCESS_MODE_CHANGE_TIMEOUT
    assert loop._gate_mode_wait("full") == loop._ACCESS_MODE_CHANGE_TIMEOUT
    assert loop._pending_mode_changes  # still pending: 102 has not acked
    assert loop.ack_access_mode(102, "full")
    assert loop._gate_mode_wait("full") == 0.0
    assert loop._pending_mode_changes == {}


@pytest.mark.asyncio
async def test_two_clients_one_conversation_share_one_ack_slot():
    """Round 3 (CodeRabbit), the shared-conversation corner, pinned as
    DOCUMENTED BEHAVIOR: acks key by conversation, not by client - a
    phone and the desktop viewing the same conversation settle the record
    with ONE ack, even while the desktop's chip still shows the old mode.
    The bounded hold timeout bounds the gate's WAIT, not the indicator's
    staleness (one ack releases immediately; the stale chip self-heals on
    the client's next SUCCESSFUL config re-read - best-effort, failed
    reads are ignored); closing the corner needs a
    per-client identity protocol (out of this PR's scope)."""
    loop.note_access_mode_change("full")
    _register_client(5)  # one conversation, two viewers
    # Phone acks; the desktop (same conv) has not polled with the new
    # mode yet - but there is only ONE ack slot, and the phone filled it.
    assert loop.ack_access_mode(5, "full")
    assert loop._pending_mode_changes == {}
    assert loop._gate_mode_wait("full") == 0.0


@pytest.mark.asyncio
async def test_stale_mode_poll_does_not_ack():
    """A client whose chip still shows the OLD mode has not seen the
    change - its poll must not settle the record."""
    loop.note_access_mode_change("full")
    _register_client(101)
    assert not loop.ack_access_mode(101, "ask")
    assert loop._gate_mode_wait("ask") == loop._ACCESS_MODE_CHANGE_TIMEOUT


@pytest.mark.asyncio
async def test_no_connected_client_is_vacuously_acked():
    """No interactive stream anywhere: nothing is watching, the change
    applies at once (a headless/scheduled run must not wedge)."""
    loop.note_access_mode_change("full")
    assert loop._gate_mode_wait("ask") == 0.0


@pytest.mark.asyncio
async def test_hold_is_bounded(monkeypatch):
    """The timeout path (round 3 coverage ask): a client that NEVER acks
    cannot wedge the loop - the hold lapses after the bounded timeout and
    the gate proceeds with the re-read mode. The bounded wait is the
    dead-client backstop; the ack path is the normal one."""
    monkeypatch.setattr(loop, "_ACCESS_MODE_CHANGE_TIMEOUT", 0.05)
    # Pin the ambient mode: the re-read after the hold must see `ask`,
    # never a leaked `full` from another test file.
    save_config({"access_mode": "ask"})
    loop.note_access_mode_change("full")
    _register_client(101)  # never polls
    cancel = asyncio.Event()
    task = asyncio.create_task(
        loop.run_gate("bash", {"command": "echo hi"}, "c1", 1, cancel, mode="ask")
    )
    # The gate holds ~50 ms, then re-reads (still ask in config) and
    # blocks on the approval future - it did NOT silently run.
    done, _ = await asyncio.wait([task], timeout=0.4)
    assert not done
    assert "1:c1" in loop._pending_answers
    await loop.resolve_answer(1, "c1", "deny")
    result = await task
    assert result is not None and "denied" in json.dumps(result)


@pytest.mark.asyncio
async def test_run_gate_holds_then_uses_the_acked_mode():
    """End-to-end gate shape: a pending change to `full` holds an `ask`
    gate; once every client acks, the re-read lets the tool through."""
    from backend.agent import config as cfgmod

    saved_path = cfgmod.CONFIG_PATH
    try:
        cfgmod.CONFIG_PATH = saved_path.with_name("cfg-1101-gate.json")
        cfgmod.CONFIG_PATH.write_text(json.dumps({"access_mode": "full"}))
        loop.note_access_mode_change("full")
        _register_client(101)
        cancel = asyncio.Event()
        # Round 3: mode="full" - the gate reads the PENDING value itself
        # (the review's shape: the phone's save is already in config when
        # the gate reads). Before round 3 this read passed the hold; now
        # it holds until the client acks, then the re-read lets it through.
        task = asyncio.create_task(
            loop.run_gate("bash", {"command": "echo hi"}, "c9", 1, cancel, mode="full")
        )
        # Let the gate enter its hold FIRST (it polls every 50 ms);
        # acking before the gate ever looks would settle the record
        # before the hold exists and the gate would never re-read.
        await asyncio.sleep(0.1)
        for _ in range(50):
            if loop.ack_access_mode(101, "full"):
                break
            await asyncio.sleep(0.01)
        result = await asyncio.wait_for(task, timeout=2)
        assert result is None  # full mode: the tool ran without asking
    finally:
        cfgmod.CONFIG_PATH = saved_path
        if cfgmod.CONFIG_PATH.exists():
            cfgmod.CONFIG_PATH.unlink()


@pytest.mark.asyncio
async def test_gate_reading_the_pending_value_holds_end_to_end(monkeypatch):
    """Round 3's exact shape, end to end: the phone saved `full` (config
    already says `full`); the desktop chip still shows `ask` and its client
    has an in-flight stream; a gate reading `full` must NOT run the tool
    until that client acks. Before the round-3 fix the pending-value
    short-circuit let this tool run unsandboxed immediately."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(loop, "_ACCESS_MODE_CHANGE_TIMEOUT", 0.5)
    saved_path = cfgmod.CONFIG_PATH
    try:
        cfgmod.CONFIG_PATH = saved_path.with_name("cfg-1101-e2e.json")
        cfgmod.CONFIG_PATH.write_text(json.dumps({"access_mode": "full"}))
        loop.note_access_mode_change("full")
        _register_client(101)  # desktop: in-flight stream, chip still 'ask'
        cancel = asyncio.Event()
        task = asyncio.create_task(
            loop.run_gate("bash", {"command": "echo hi"}, "cE", 101, cancel, mode="full")
        )
        # The gate reads `full` == the pending value; it must still hold
        # (no approval future, no completion) until the client acks.
        await asyncio.sleep(0.1)
        assert not task.done()
        assert "101:cE" not in loop._pending_answers
        for _ in range(50):
            if loop.ack_access_mode(101, "full"):
                break
            await asyncio.sleep(0.01)
        result = await asyncio.wait_for(task, timeout=2)
        assert result is None  # acked -> re-read `full` -> ran unsandboxed
    finally:
        cfgmod.CONFIG_PATH = saved_path
        if cfgmod.CONFIG_PATH.exists():
            cfgmod.CONFIG_PATH.unlink()


# ------------------------------------------------------------- endpoints


@pytest.mark.asyncio
async def test_config_save_opens_the_record_and_tape_acks():
    """PUT /api/config records the pending change; the tape poll carries
    the ack and reports pendingMode until settled."""
    async with AsyncClient(
        transport=ASGITransport(app=app, client=DESKTOP),
        base_url="http://127.0.0.1:8765",
    ) as c:
        res = await c.put("/api/config", json={"access_mode": "full"})
        assert res.status_code == 200, res.text
        assert loop._pending_mode_changes.get(0, {}).get("mode") == "full"

        # A client with an in-flight stream polls with its shown mode.
        _register_client(7)
        snap = await c.get("/api/agents/tape",
                           params={"conversation_id": 7, "access_mode": "ask"})
        assert snap.json().get("pending_mode") == "full"
        # Round 3: the frontend reads `pendingMode` - assert the key the
        # tape actually ships, not just the documented spelling.
        assert snap.json().get("pendingMode") == "full"
        assert loop._pending_mode_changes  # stale poll: still pending
        mode = await c.get("/api/agents/tape", params={
            "conversation_id": 7, "access_mode": "ask", "mode_only": True,
        })
        assert mode.json()["pendingMode"] == "full"
        assert "events" not in mode.json()

        snap = await c.get("/api/agents/tape",
                           params={"conversation_id": 7, "access_mode": "full"})
        assert "pending_mode" not in snap.json()
        assert "pendingMode" not in snap.json()
        assert loop._pending_mode_changes == {}

        # Reset for the next test.
        loop._pending_mode_changes.clear()
