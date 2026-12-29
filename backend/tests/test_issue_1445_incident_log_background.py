"""#1445: the incident log's bounded background writer.

Covers the acceptance criteria:
  1. a slow/blocking incident write cannot delay the calling run or
     block the event loop (the CodeRabbit probe pattern: a held file
     I/O must not stop a concurrent timer)
  2. the queue is bounded; overflow drops the incident with a debug log
  3. the existing sync API keeps working: YAAH_INCIDENTS_DIR redirect,
     the _FULL_MEMO, and drain_incidents() flush semantics
"""
import asyncio
import threading
import time

import pytest

from backend.agent import incidents


@pytest.fixture(autouse=True)
def _clear_full_memo():
    """The full-file memo is process-level; every test starts clean."""
    incidents._FULL_MEMO.clear()
    yield
    incidents._FULL_MEMO.clear()


# ------------------------------------------------------------ AC1: latency


def test_blocking_append_does_not_delay_the_async_caller(
        tmp_path, monkeypatch):
    """The probe pattern: hold the file I/O for 150 ms and show the
    ASYNC caller returns immediately (the sync surface stays inline by
    design - #1445's isolation lives on the async twin)."""
    ws = str(tmp_path / "ws")
    release = threading.Event()
    real_append = incidents._append_sync

    def _slow_append(*args, **kwargs):
        # Hold the writer INSIDE the append: the async caller must
        # never touch this code path.
        release.wait(timeout=5)
        return real_append(*args, **kwargs)

    monkeypatch.setattr(incidents, "_append_sync", _slow_append)

    async def _scenario():
        start = time.monotonic()
        await incidents.log_incident_async(
            ws, "run-1", incidents.EVENT_COLLISION, "slow")
        return time.monotonic() - start

    elapsed = asyncio.run(_scenario())
    release.set()
    # The async caller returned without waiting for the held append.
    assert elapsed < 0.05, f"async caller blocked {elapsed:.3f}s"
    assert incidents.drain_incidents(timeout=5)


def test_blocking_append_does_not_block_the_event_loop(tmp_path, monkeypatch):
    """AC1 on the loop: a held incident append must not stop a
    concurrent timer - the exact probe from the issue."""
    ws = str(tmp_path / "ws")
    release = threading.Event()
    ticks = []
    real_append = incidents._append_sync

    def _slow_append(*args, **kwargs):
        release.wait(timeout=5)
        return real_append(*args, **kwargs)

    monkeypatch.setattr(incidents, "_append_sync", _slow_append)

    async def _scenario():
        # A timer that ticks every 10 ms while the incident write is
        # held open for 150 ms.
        async def _ticker():
            for _ in range(15):
                await asyncio.sleep(0.01)
                ticks.append(time.monotonic())

        t = asyncio.ensure_future(_ticker())
        await incidents.log_incident_async(
            ws, "run-1", incidents.EVENT_COLLISION, "slow")
        await asyncio.sleep(0.15)
        release.set()
        await t

    asyncio.run(_scenario())
    # The timer kept running while the append was held: ~15 ticks.
    assert len(ticks) >= 10
    assert incidents.drain_incidents(timeout=5)


def test_async_twin_never_raises(tmp_path, monkeypatch):
    """The fire-and-forget contract holds through the async twin: a
    poisoned writer swallows everything."""
    ws = str(tmp_path / "ws")

    def _boom(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(incidents, "_append_sync", _boom)

    async def _scenario():
        await incidents.log_incident_async(
            ws, "run-1", incidents.EVENT_COLLISION, "x")

    asyncio.run(_scenario())
    assert incidents.drain_incidents(timeout=5)


# ------------------------------------------------------------ AC2: bound


def test_queue_is_bounded_and_overflow_drops_with_debug_log(
        tmp_path, monkeypatch, caplog):
    """AC2: fill the queue past its max - the overflow incidents never
    reach the file and each drop emits a debug record."""
    ws = str(tmp_path / "ws")
    hold = threading.Event()
    real_append = incidents._append_sync
    entered = threading.Event()

    def _wedged_append(*args, **kwargs):
        # First append blocks the worker; the queue then fills.
        entered.set()
        hold.wait(timeout=10)
        return real_append(*args, **kwargs)

    monkeypatch.setattr(incidents, "_append_sync", _wedged_append)

    async def _scenario():
        await incidents.log_incident_async(
            ws, "run-0", incidents.EVENT_COLLISION, "occupies the worker")
        assert entered.wait(timeout=5)
        # Fill the queue to the cap, then overflow it.
        for i in range(incidents.QUEUE_MAX + 5):
            with caplog.at_level("DEBUG", logger=incidents.log.name):
                await incidents.log_incident_async(
                    ws, f"run-{i}", incidents.EVENT_COLLISION,
                    f"queued {i}")

    asyncio.run(_scenario())
    drops = [r for r in caplog.records
             if r.levelname == "DEBUG" and "queue full" in r.getMessage()]
    assert len(drops) >= 5, "overflow drops must debug-log"
    # Nothing has been written yet: the worker is wedged.
    path = incidents.log_path(ws)
    assert not path.exists() or path.read_text(encoding="utf-8") == ""
    hold.set()
    assert incidents.drain_incidents(timeout=10)
    # The bounded queue kept at most QUEUE_MAX + the occupant; the
    # overflow incidents were DROPPED, so the file holds fewer lines
    # than were submitted.
    text = incidents.log_path(ws).read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    # Submitted: 1 occupant + QUEUE_MAX + 5. Survived: at most the
    # occupant + the queue's cap - the overflow items were dropped.
    assert len(lines) <= incidents.QUEUE_MAX + 1
    assert "queued 0" in text  # the first queued item survived


# --------------------------------------------- AC3: sync API compatibility


def test_drain_incidents_flushes_pending_appends(tmp_path):
    """The drain hook: submit through the async twin, drain, then the
    file holds every line."""
    ws = str(tmp_path / "ws")

    async def _scenario():
        for i in range(10):
            await incidents.log_incident_async(
                ws, f"run-{i}", incidents.EVENT_COLLISION, f"line {i}")

    asyncio.run(_scenario())
    assert incidents.drain_incidents(timeout=5)
    text = incidents.log_path(ws).read_text(encoding="utf-8")
    for i in range(10):
        assert f"line {i}" in text


def test_default_workspace_redirect_still_works(tmp_path, monkeypatch):
    """YAAH_INCIDENTS_DIR keeps redirecting through the worker."""
    monkeypatch.setenv("YAAH_INCIDENTS_DIR", str(tmp_path / "inc"))

    async def _scenario():
        await incidents.log_incident_async(
            "", "run-1", incidents.EVENT_GIT_REFUSAL, "redirected")

    asyncio.run(_scenario())
    assert incidents.drain_incidents(timeout=5)
    assert (tmp_path / "inc" / ".yaah" / "incidents.log").exists()


def test_full_memo_still_suppresses_through_the_worker(tmp_path):
    """The process-level full-file memo keeps its semantics when the
    append moves to the worker."""
    ws = str(tmp_path / "ws")
    path = incidents.log_path(ws)
    path.parent.mkdir(parents=True)
    lines = "".join(
        f"2026-12-28T00:00:00Z | run-1 | git-refusal | line {i}" + "\n"
        for i in range(incidents.MAX_LINES))
    path.write_text(lines, encoding="utf-8")
    incidents.log_incident(ws, "run-1", incidents.EVENT_GIT_REFUSAL,
                           "trigger log-full")
    assert incidents.drain_incidents(timeout=5)
    assert incidents._FULL_MEMO.get(str(path)) is True
    # The memo suppresses: no further lines land.
    incidents.log_incident(ws, "run-2", incidents.EVENT_COLLISION, "x")
    assert incidents.drain_incidents(timeout=5)
    text = path.read_text(encoding="utf-8")
    assert "log-full" in text
    assert "collision" not in text


def test_prompt_block_tail_read_is_capped(tmp_path):
    """#1445: the prompt block reads a rolling window - a 20-line tail
    on a bigger file shows the newest lines and an exact older count,
    without loading the whole file into memory."""
    ws = str(tmp_path / "ws")
    path = incidents.log_path(ws)
    path.parent.mkdir(parents=True)
    total = 500
    path.write_text("".join(
        f"2026-12-28T00:00:00Z | run-1 | git-refusal | line {i}" + "\n"
        for i in range(total)), encoding="utf-8")
    block = incidents.prompt_block(ws, tail_lines=20)
    assert "line 499" in block          # newest visible
    assert "line 0" not in block        # oldest dropped
    assert f"...{total - 20} older line(s) not shown." in block


def test_async_call_sites_use_the_twin():
    """Wiring: the async call sites call log_incident_async, so the
    event loop never runs the blocking append directly."""
    import inspect

    from backend.agent import loop, scheduler, slotcache, tools

    for mod in (loop, scheduler, slotcache, tools):
        src = inspect.getsource(mod)
        assert "log_incident_async" in src, f"{mod.__name__} missing twin"
        # No bare sync call left in the async modules' incident sites.
        for line in src.splitlines():
            stripped = line.strip()
            if stripped.startswith("log_incident(") or \
               stripped.startswith("incidents_mod.log_incident(") or \
               stripped.startswith("_inc.log_incident("):
                raise AssertionError(
                    f"{mod.__name__} still has a sync call site: {stripped}")


def test_sync_surface_stays_inline(tmp_path):
    """AC3: the sync surface keeps its old contract - the file is on
    disk when log_incident returns (the existing tests depend on it)."""
    ws = str(tmp_path / "ws")
    incidents.log_incident(ws, "run-1", incidents.EVENT_COLLISION, "inline")
    assert incidents.log_path(ws).read_text(encoding="utf-8").strip()
