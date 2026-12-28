"""Issue #1105: detached-process completion notifications.

The keystone: when a ``spawn_detached`` process exits, the OWNING
conversation is told (a ``<task-notification>`` with the log tail) instead
of the model having to poll. Delivered through the same queue/start-or-fire
posture the wake bridge (#688) settled. Plus:

- claimed once: a second sweep never re-notifies the same exit;
- superseded runs: a spawn whose run generation has moved on is claimed and
  dropped, never fired at a later turn;
- stop_process suppression: a caller-requested stop is not a completion;
- the list read's prune hands exits to the watcher instead of eating them;
- schema/get_help prompting tells the model to detach and continue.

The delivery half is driven through a patched ``_deliver`` (like the wake
bridge tests patch ``_fire_wake``), except the busy-queue and gone-target
tests which let the real ``_deliver`` run against stubbed modules.
"""
import asyncio
import builtins
import json
import os
import subprocess
import sys
import threading
import time

import pytest

import backend.agent.detached as detached
from backend.db.database import create_conversation


# Real child processes the tests spawned themselves: the ONLY pids the
# teardown is allowed to kill (review #1112: the old teardown killed every
# pid left in the registry -- including synthetic rows whose fixed pid can
# belong to a real, unrelated process on the test machine).
_test_procs: list = []

_real_alive = detached._alive
_real_create_time = detached._create_time


# Pids _spawn recorded as SYNTHETIC registry rows (the fixed 42xx values):
# they never touch the real process table. A pid the tests registered as a
# real Popen child (_test_procs) always defers to the real probe, and a pid
# neither marked nor registered (an execute_tool-spawned child) also defers
# to the real probe -- it IS a real child. The old <10000 threshold
# misclassified a real child whose pid landed below it (review #1112 round
# 5): selection is by test context now, not by a pid range.
_SYNTHETIC_PIDS: set = set()


def _stub_alive(pid) -> bool:
    """Synthetic registry pids are never probed against the real process
    table -- they report dead so a sweep sees the exit. Real pids (the
    tests' own Popen children) defer to the real probe: their liveness IS
    the test's subject."""
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p in _SYNTHETIC_PIDS and p not in {int(x.pid) for x in _test_procs}:
        return False
    return _real_alive(p)


def _stub_create_time(pid):
    """Synthetic pids never reach psutil: a creation-time read for a pid
    that may belong to a real, unrelated process is both a probe of that
    process and a source of flakiness. Real children keep the real read
    (their identity IS the test's subject)."""
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return None
    if p in _SYNTHETIC_PIDS and p not in {int(x.pid) for x in _test_procs}:
        return None
    return _real_create_time(p)


@pytest.fixture(autouse=True)
def _isolate_registry(monkeypatch):
    """Every test starts from a clean watcher state and never leaves a
    registry row, a pending exit, or a spawned process behind.

    Synthetic registry rows (fixed pids like 4242) never touch the OS:
    ``_alive`` reports them dead without probing the real process table,
    and the teardown only ever kills the ``Popen`` children this
    fixture's tests created."""
    detached._REGISTRY.clear()
    detached._convs.clear()
    detached._notified.clear()
    detached._pending.clear()
    _test_procs.clear()
    _SYNTHETIC_PIDS.clear()
    monkeypatch.setattr(detached, "_alive", _stub_alive)
    monkeypatch.setattr(detached, "_create_time", _stub_create_time)
    yield
    for proc in _test_procs:
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
    detached._REGISTRY.clear()
    detached._convs.clear()
    detached._notified.clear()
    detached._pending.clear()


@pytest.fixture
def deliver_spy(monkeypatch):
    """Capture every ``_deliver`` call instead of running a turn."""
    calls: list[tuple[int, str]] = []

    async def _spy(conversation_id: int, text: str,
                   run_generation: int | None = None,
                   unattended_stamp: bool = False) -> str:
        calls.append((conversation_id, text))
        return "started"

    monkeypatch.setattr(detached, "_deliver", _spy)
    return calls


def _spawn(pid: int, conv_id, *, gen: int, command: str = "node server.js",
           log_path: str = "") -> dict:
    """Record a registry row as if spawn_detached had run it. Direct _record
    keeps the tests clock-free; the real spawn path is covered by the
    end-to-end test below. The pid is marked SYNTHETIC (never probed
    against the real process table) unless the test registered it as a
    real Popen child in _test_procs."""
    try:
        _SYNTHETIC_PIDS.add(int(pid))
    except (TypeError, ValueError):
        pass
    return detached._record(
        pid, command=command, cwd=".", log_path=log_path or f"detached-{pid}.log",
        conversation_id=conv_id, run_generation=gen,
    )


# ---------------------------------------------------------------- delivery

@pytest.mark.asyncio
async def test_exit_notifies_owning_conversation_with_log_tail(deliver_spy, tmp_path):
    """The keystone: a registered process that exited produces ONE
    <task-notification> into the owning conversation, carrying the task id,
    the log path, and the log tail."""
    log = tmp_path / "srv.log"
    log.write_text("server up\nlistening on 8080\nbye\n")
    detached.note_run_started(7)
    _spawn(4242, 7, gen=detached._generation_of(7), log_path=str(log))

    delivered = await detached._sweep_once()

    assert len(delivered) == 1
    assert delivered[0]["pid"] == 4242
    assert delivered[0]["conversation_id"] == 7
    assert len(deliver_spy) == 1
    conv_id, text = deliver_spy[0]
    assert conv_id == 7
    assert "<task-notification>" in text
    assert "pid 4242" in text
    assert str(log) in text
    assert "bye" in text  # the log tail rides along
    # The row is gone from the registry: the exit was claimed.
    assert 4242 not in detached._REGISTRY


@pytest.mark.asyncio
async def test_notification_claimed_once(deliver_spy):
    """No double-react: a second sweep never re-notifies the same exit."""
    detached.note_run_started(7)
    _spawn(4243, 7, gen=detached._generation_of(7))

    first = await detached._sweep_once()
    second = await detached._sweep_once()

    assert len(first) == 1
    assert second == []
    assert len(deliver_spy) == 1


@pytest.mark.asyncio
async def test_superseded_run_drops_notification(deliver_spy):
    """A spawn whose run generation has moved on (the run that asked for it
    ended) is claimed and dropped -- never fired at a later turn."""
    detached.note_run_started(7)
    _spawn(4244, 7, gen=detached._generation_of(7))
    detached.note_run_started(7)  # the conversation starts a NEWER run

    delivered = await detached._sweep_once()

    assert delivered == []
    assert deliver_spy == []
    # Claimed: even a generation rollback cannot resurrect it.
    assert any(k[0] == 7 and k[1] == 4244 for k in detached._notified)


@pytest.mark.asyncio
async def test_spawnless_row_never_notifies(deliver_spy):
    """A registry row without a conversation id (a test's direct _record,
    an API-only spawn) has nobody to notify: dropped silently."""
    _spawn(4245, None, gen=0)

    delivered = await detached._sweep_once()

    assert delivered == []
    assert deliver_spy == []


@pytest.mark.asyncio
async def test_busy_target_queues_instead_of_second_stream(monkeypatch):
    """The real _deliver posture: a conversation mid-turn gets the
    notification through the queue (#7), never a second concurrent stream."""
    from backend.agent import loop as loop_mod

    queued: list[tuple[int, str]] = []
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: True)
    monkeypatch.setattr(
        loop_mod, "enqueue_message",
        lambda cid, text, **kw: queued.append((cid, text)) or {"id": 1},
    )

    detached.note_run_started(7)
    _spawn(4246, 7, gen=detached._generation_of(7))
    delivered = await detached._sweep_once()

    assert delivered == [{"pid": 4246, "conversation_id": 7, "outcome": "queued"}]
    assert len(queued) == 1
    assert queued[0][0] == 7
    assert "<task-notification>" in queued[0][1]


@pytest.mark.asyncio
async def test_gone_target_is_dropped_not_fired(monkeypatch):
    """A deleted conversation swallows the notification: no turn is started
    and nothing raises."""
    from backend.agent import loop as loop_mod

    async def _fake_get_conversation(cid):
        return None

    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: False)
    # _deliver imports get_conversation from backend.db.database at call
    # time; patch it there so the real _deliver sees the gone conversation.
    import backend.db.database as dbmod

    monkeypatch.setattr(dbmod, "get_conversation", _fake_get_conversation)

    detached.note_run_started(999)
    _spawn(4247, 999, gen=detached._generation_of(999))
    delivered = await detached._sweep_once()

    assert delivered == [{"pid": 4247, "conversation_id": 999, "outcome": "gone"}]


# ------------------------------------------------------- prune / stop paths

@pytest.mark.asyncio
async def test_list_prune_hands_the_exit_to_the_watcher(deliver_spy):
    """A list read prunes dead rows to keep the listing honest -- but the
    pruned exit must reach the watcher, not be eaten by the prune."""
    detached.note_run_started(7)
    _spawn(4248, 7, gen=detached._generation_of(7))

    rows = detached.list_processes()  # prunes the dead row
    assert rows == []

    delivered = await detached._sweep_once()

    assert [d["pid"] for d in delivered] == [4248]
    assert len(deliver_spy) == 1


@pytest.mark.asyncio
async def test_stop_process_suppresses_the_notification(deliver_spy):
    """A caller-requested stop is not a completion: after stop_process the
    row is marked stopped and the watcher never notifies."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    _test_procs.append(proc)
    try:
        detached.note_run_started(7)
        _spawn(proc.pid, 7, gen=detached._generation_of(7))
        result = await detached.stop_process("", proc.pid)
        assert result.get("stopped") is True, result

        delivered = await detached._sweep_once()

        assert delivered == []
        assert deliver_spy == []
    finally:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.asyncio
async def test_reused_pid_row_is_not_a_completion(deliver_spy, monkeypatch):
    """A row whose PID was reused by a stranger is stale, not an exit of OUR
    process: dropped, never notified (the listing's identity check applies
    to the notification path too)."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    _test_procs.append(proc)
    try:
        detached.note_run_started(7)
        _spawn(proc.pid, 7, gen=detached._generation_of(7))
        # Pretend the recorded creation time belongs to another process --
        # exactly what a reused PID looks like: alive, not ours. The live
        # creation time is stubbed (no psutil needed, no real probe).
        monkeypatch.setattr(detached, "_create_time", lambda pid: 1.0)
        detached._REGISTRY[proc.pid]["create_time"] = 3601.0

        delivered = await detached._sweep_once()

        # Not OURS anymore: no completion. (The row is dropped either way.)
        assert delivered == []
        assert deliver_spy == []
    finally:
        proc.kill()
        proc.wait(timeout=5)


# ------------------------------------------------------------ watcher task

@pytest.mark.asyncio
async def test_watcher_sweeps_and_stops_cleanly():
    """start/stop manage the lifespan task; start is idempotent."""
    assert detached.start_process_watcher() is True
    assert detached.start_process_watcher() is True  # idempotent
    task = detached._task
    assert task is not None and not task.done()

    detached.stop_process_watcher()
    assert detached._task is None
    # The cancel is delivered on the next loop turn; let it settle.
    await asyncio.sleep(0)
    assert task.done()


@pytest.mark.asyncio
async def test_sweep_failure_is_contained(monkeypatch):
    """One bad row (a text-render blowup) must not stall the sweep: the
    failure is contained and the other rows still deliver."""
    calls: list[tuple[int, str]] = []

    async def _spy(cid, text, run_generation=None, unattended_stamp=False):
        calls.append((cid, text))
        return "started"

    orig = detached._notification_text

    def _maybe_boom(entry):
        if entry.get("pid") == 4249:
            raise RuntimeError("text exploded")
        return orig(entry)

    monkeypatch.setattr(detached, "_notification_text", _maybe_boom)
    monkeypatch.setattr(detached, "_deliver", _spy)

    detached.note_run_started(7)
    gen = detached._generation_of(7)
    _spawn(4249, 7, gen=gen)
    _spawn(4250, 7, gen=gen)

    delivered = await detached._sweep_once()

    assert [d["pid"] for d in delivered] == [4250]
    assert len(calls) == 1


# ------------------------------------------------------------------- prompt

@pytest.mark.skipif(os.name != "nt", reason="spawn_detached schema is Windows-only")
def test_schema_tells_the_model_to_detach_and_continue():
    """Acceptance criterion 3: the spawn_detached schema text tells the
    model a completion notification arrives -- detach and continue, not
    detach and forget."""
    from backend.agent.tools import get_schemas

    schema = next(
        s for s in get_schemas() if s["function"]["name"] == "spawn_detached"
    )
    desc = schema["function"]["description"]
    assert "task-notification" in desc
    assert "continue" in desc


@pytest.mark.skipif(os.name != "nt", reason="spawn_detached schema is Windows-only")
def test_get_help_agrees_with_the_schema():
    """The get_help copy carries the same notification promise."""
    from backend.agent import tools

    res = asyncio.run(tools.execute_tool("get_help", {}, workspace=""))
    line = next(
        (ln for ln in res["tools"].splitlines() if ln.startswith("- spawn_detached")),
        "",
    )
    assert "task-notification" in line


# ------------------------------------------------------------- end-to-end

@pytest.mark.skipif(os.name != "nt", reason="detached spawn is Windows-only")
@pytest.mark.asyncio
async def test_real_spawn_exit_notifies_the_conversation(deliver_spy):
    """The full path on a real child: spawn_detached records the row with
    the conversation id and run generation; when the child exits, the sweep
    delivers one notification and claims the exit."""
    from backend.agent.tools import execute_tool

    cmd = f'"{sys.executable}" -c "pass"'
    detached.note_run_started(7)
    r = await execute_tool(
        "spawn_detached", {"command": cmd}, "", conversation_id=7,
    )
    assert r.get("started") is True, r
    pid = r["pid"]

    # Generation stamped at spawn time: this run owns the completion.
    assert detached._REGISTRY[pid]["run_generation"] == detached._generation_of(7)

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and detached._still_ours(pid, None):
        await asyncio.sleep(0.1)

    delivered = await detached._sweep_once()

    assert [d["pid"] for d in delivered] == [pid]
    assert len(deliver_spy) == 1
    assert deliver_spy[0][0] == 7
    assert f"pid {pid}" in deliver_spy[0][1]
    # Claimed once: a second sweep is quiet.
    assert await detached._sweep_once() == []


@pytest.mark.asyncio
async def test_generation_stamp_advances_per_run():
    """note_run_started is the run-generation counter: each claimed run of
    a conversation bumps it, and an untracked conversation reads 0."""
    detached._convs.clear()
    detached.note_run_started(7)
    g1 = detached._generation_of(7)
    detached.note_run_started(7)
    g2 = detached._generation_of(7)
    assert g2 == g1 + 1
    assert detached._generation_of(12345) == 0
    # A None conversation id never creates an entry.
    before = dict(detached._convs)
    detached.note_run_started(None)
    assert detached._convs == before


@pytest.mark.asyncio
async def test_run_agent_stamps_the_generation(monkeypatch):
    """The loop stamps a run generation at claim time: every run that starts
    supersedes the generation its conversation's spawns were recorded with,
    so their pending completions are claimed and dropped instead of firing
    at this (or any later) turn."""
    from backend.agent import loop as loop_mod

    delivered_spy: list = []

    async def _spy(cid, text, run_generation=None, unattended_stamp=False):
        delivered_spy.append((cid, text))
        return "started"

    monkeypatch.setattr(detached, "_deliver", _spy)

    detached.note_run_started(7)
    _spawn(4252, 7, gen=detached._generation_of(7))

    # Stub the claim machinery so run_agent reaches the stamp and stops at
    # the first (empty) event of the claimed body.
    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        return
        yield  # pragma: no cover - makes this an async generator

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption", _noop)

    [ev async for ev in loop_mod.run_agent(7, "hi", "")]

    # The stamp advanced: the spawn's generation is now stale, and the
    # sweep claims-and-drops its completion instead of delivering it.
    delivered = await detached._sweep_once()
    assert delivered == []
    assert delivered_spy == []
    assert any(k[0] == 7 and k[1] == 4252 for k in detached._notified)


# ------------------------------------------------------------ review fixes

# ------------------------------------------------------ scheduled fire (#1421)

@pytest.mark.asyncio
async def test_scheduled_fire_does_not_supersede_sibling_spawn(monkeypatch):
    """#1421: a scheduled fire is a continuation of its own pinned chat,
    not a superseding run. A stamp from the fire would advance the
    generation and claim-and-drop every sibling spawn's completion as
    'superseded' - the fire's own spawns would never notify. The sweep
    must still deliver the sibling spawn's exit."""
    from backend.agent import loop as loop_mod
    from backend.agent import scheduler as sched_mod
    from backend.db.database import create_agent, create_conversation

    delivered_spy: list = []

    async def _spy(cid, text, run_generation=None, unattended_stamp=False):
        delivered_spy.append((cid, text))
        return "started"

    monkeypatch.setattr(detached, "_deliver", _spy)

    conv = await create_conversation("agent chat", chat_type="agent")

    # 1. An interactive run claims the conversation: the real run_agent
    #    stamp lives in run_agent, so drive it once with the claim
    #    machinery stubbed (the same stubs the stamp test above uses).
    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption",
                        lambda cid, *a, **k: None)
    [ev async for ev in loop_mod.run_agent(conv, "hi", "")]
    gen_after_interactive = detached._generation_of(conv)
    assert gen_after_interactive >= 1

    # 2. The run spawns a detached process stamped with that generation;
    #    the process has already exited.
    _spawn(4242, conv, gen=gen_after_interactive)
    monkeypatch.setattr(detached, "_still_ours", lambda pid, ct: False)

    # 3. A scheduled fire claims the same conversation through the REAL
    #    run_agent (the generation stamp under test lives in run_agent
    #    itself): the claim machinery stays stubbed from step 1, so the
    #    fire reaches the stamp guard with scheduled=True.
    row = await create_agent({
        "id": "genfire1", "workspace": ".", "name": "nightly",
        "prompt": "do work", "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 30}),
        "approval_policy": "sandbox-only", "enabled": 1,
        "memory_enabled": 0, "conversation_id": conv,
    })
    from backend.db.database import get_agent
    agent = await get_agent(row["id"])
    outcome = await sched_mod.fire_agent(agent)
    assert outcome == "started"
    for _ in range(200):
        if not sched_mod._fire_tasks:
            break
        await asyncio.sleep(0.01)

    # The fire must NOT have advanced the generation.
    assert detached._generation_of(conv) == gen_after_interactive

    # 4. The sweep must still deliver the sibling spawn's exit.
    delivered = await detached._sweep_once()
    assert delivered == [{"pid": 4242, "conversation_id": conv,
                          "outcome": "started"}]
    assert len(delivered_spy) == 1


@pytest.mark.asyncio
async def test_reused_pid_notifies_for_the_new_spawn(deliver_spy):
    """The claim key names the spawn, not just the pid: when the OS reuses
    the pid of an exited spawn for a new one in the same conversation, the
    new spawn's completion still notifies (review #1112: the old
    (conv, pid) key suppressed it forever)."""
    detached.note_run_started(7)
    first = _spawn(4244, 7, gen=detached._generation_of(7))
    detached._notified.add(
        (7, 4244, int(first["spawn_id"]))
    )  # the first spawn's exit was already claimed
    _spawn(4244, 7, gen=detached._generation_of(7))  # pid reused by a new spawn

    delivered = await detached._sweep_once()

    assert [d["pid"] for d in delivered] == [4244]
    assert len(deliver_spy) == 1


@pytest.mark.asyncio
async def test_watch_loop_sweeps_pending_when_registry_empty(monkeypatch):
    """A list read that prunes the LAST dead row into _pending must not
    strand the completion: the watch loop sweeps on _pending alone
    (review #1112: the registry-empty guard skipped every sweep)."""
    sweeps = []

    async def _fake_sweep():
        sweeps.append(True)
        return []

    monkeypatch.setattr(detached, "_sweep_once", _fake_sweep)
    monkeypatch.setattr(detached, "WATCHER_TICK_SECONDS", 0.01)
    detached._pending.append({"pid": 4244, "conversation_id": 7})

    task = asyncio.create_task(detached._watch_loop())
    try:
        deadline = time.monotonic() + 5
        while not sweeps and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert sweeps, "watch loop never swept with only _pending rows"
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def test_log_tail_is_byte_bounded(tmp_path):
    """A log larger than the read bound still tails correctly, and a
    notification-sized cap holds: only the last lines / last 8 KiB of text
    come back (review #1112)."""
    path = tmp_path / "big.log"
    filler = "x" * 4096
    with open(path, "w") as fh:
        fh.write((filler + chr(10)) * 200)  # ~820 KB
        fh.write("final-line" + chr(10))

    tail = detached._log_tail_sync(str(path), 3)

    assert tail.endswith("final-line")
    assert len(tail) <= detached._TAIL_TEXT_CAP + 4  # cap + the ellipsis line
    assert tail.count(chr(10)) < 50


@pytest.mark.asyncio
async def test_deliver_drops_when_generation_moves_during_the_read(monkeypatch):
    """The generation is rechecked after the delivery read: a run that
    starts while _deliver awaits the DB read supersedes the completion
    (review #1112)."""
    from backend.agent import loop as loop_mod

    async def _slow_get_conversation(cid):
        detached.note_run_started(cid)  # a newer run starts during the read
        return {"workspace": ""}

    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: False)
    import backend.db.database as db_mod

    async def _get(cid):
        return await _slow_get_conversation(cid)

    monkeypatch.setattr(db_mod, "get_conversation", _get)

    outcome = await detached._deliver(7, "text", 0)

    assert outcome == "superseded"


@pytest.mark.asyncio
async def test_failed_kill_restores_notification_eligibility():
    """A kill that fails and leaves the process alive must not leave the
    stop-in-progress mark on: the row survives, unmarked, so a later real
    exit is still a completion (review #1112)."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    _test_procs.append(proc)
    try:
        detached.note_run_started(7)
        entry = _spawn(proc.pid, 7, gen=detached._generation_of(7))
        real_kill = detached._kill_tree
        try:
            detached._kill_tree = lambda pid, **kw: False
            result = await detached.stop_process("", proc.pid)
        finally:
            detached._kill_tree = real_kill

        assert result.get("stopped") is False
        assert entry.get("stopped") is False
        assert detached._recorded(proc.pid) is entry
    finally:
        proc.kill()
        proc.wait(timeout=5)



# ------------------------------------------------- review group 2 (#1112)

async def _truthy_claim(cid, *a, **k):
    """A _try_begin_run_excluding_remote_lease stand-in that claims."""
    return True


async def _empty_claimed(*a, **k):
    """A _run_agent_claimed stand-in: one event, then done."""
    yield '{}'


@pytest.mark.asyncio
async def test_notification_turn_does_not_stamp_the_generation(monkeypatch):
    """A notification turn is a continuation, not a superseding user
    run: run_agent must not stamp the generation, or the sibling
    spawns' completions die (review #1112, loop.py)."""
    from backend.agent import loop as loop_mod

    monkeypatch.setattr(loop_mod, '_try_begin_run_excluding_remote_lease',
                        _truthy_claim)
    monkeypatch.setattr(loop_mod, 'register_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, 'unregister_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, '_run_agent_claimed', _empty_claimed)
    monkeypatch.setattr(loop_mod, '_drain_in_flight', lambda cid: [])

    detached.note_run_started(7)
    gen = detached._generation_of(7)

    [ev async for ev in loop_mod.run_agent(
        7, 'notification', '', is_notification=True)]

    assert detached._generation_of(7) == gen


@pytest.mark.asyncio
async def test_user_run_still_stamps_the_generation(monkeypatch):
    """The superseding half stays intact: a genuine user run advances
    the generation exactly as before (review #1112 regression guard)."""
    from backend.agent import loop as loop_mod

    monkeypatch.setattr(loop_mod, '_try_begin_run_excluding_remote_lease',
                        _truthy_claim)
    monkeypatch.setattr(loop_mod, 'register_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, 'unregister_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, '_run_agent_claimed', _empty_claimed)
    monkeypatch.setattr(loop_mod, '_drain_in_flight', lambda cid: [])

    detached.note_run_started(7)
    gen = detached._generation_of(7)

    [ev async for ev in loop_mod.run_agent(7, 'user message', '')]

    assert detached._generation_of(7) == gen + 1


@pytest.mark.asyncio
async def test_wake_fired_turn_does_not_stamp(monkeypatch):
    """Same continuation posture for the wake bridge: is_wake runs
    leave the generation alone (review #1112, loop.py)."""
    from backend.agent import loop as loop_mod

    monkeypatch.setattr(loop_mod, '_try_begin_run_excluding_remote_lease',
                        _truthy_claim)
    monkeypatch.setattr(loop_mod, 'register_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, 'unregister_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, '_run_agent_claimed', _empty_claimed)
    monkeypatch.setattr(loop_mod, '_drain_in_flight', lambda cid: [])

    detached.note_run_started(7)
    gen = detached._generation_of(7)

    [ev async for ev in loop_mod.run_agent(
        7, 'wake prompt', '', is_wake=True)]

    assert detached._generation_of(7) == gen


@pytest.mark.asyncio
async def test_deliver_reruns_queued_autosend_items(monkeypatch):
    """A queued_autosend hand-off from the notification turn is DELIVERED
    as a follow-up turn, not parked in the queue: the user's message
    queued during the final model call runs without an unrelated turn
    starting, with text, images, attachments and skills preserved
    (review #1112)."""
    import json as _json

    from backend.agent import loop as loop_mod

    items = [{'id': 1, 'text': 'queued mid-turn', 'images': ['a.png'],
              'attachments': [{'name': 'f.txt'}], 'skills': ['/x']}]
    events = [
        '{"type": "queued_autosend", "items": ' + _json.dumps(items) + '}',
    ]

    fired: list = []
    running = {'busy': False}

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append({'cid': cid, 'text': text, 'kw': k})
        if len(fired) == 1:
            # The notification turn: hand the queued item back.
            for line in events:
                yield line

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running',
                        lambda cid: running['busy'])

    async def _fake_get_conversation(cid):
        return {'workspace': ''}

    import backend.db.database as db_mod

    monkeypatch.setattr(db_mod, 'get_conversation', _fake_get_conversation)
    import backend.main as main_mod

    monkeypatch.setattr(
        main_mod, '_resolve_turn_scope', lambda conv: ('', None, ''),
    )

    outcome = await detached._deliver(7, 'notification text', None)

    assert outcome == 'started'
    # Let the notification turn AND its follow-up task finish.
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    # Two turns fired: the notification, then the hand-off -- the queued
    # item was DELIVERED, not left waiting for an unrelated turn.
    assert len(fired) == 2
    follow = fired[1]
    assert follow['cid'] == 7
    assert follow['text'] == 'queued mid-turn'
    assert follow['kw'].get('image_paths') == ['a.png']
    assert follow['kw'].get('attachments') == [{'name': 'f.txt'}]
    assert follow['kw'].get('skill_names') == ['/x']


@pytest.mark.asyncio
async def test_autosend_handoff_fires_even_when_queue_would_wait(monkeypatch):
    """Regression for the round-2 finding: a re-queue alone parks the
    items until an UNRELATED turn happens to drain them (and loses them
    on a backend restart). The follow-up turn must fire on its own
    (review #1112)."""
    import json as _json

    from backend.agent import loop as loop_mod

    items = [{'id': 1, 'text': 'queued mid-turn'}]
    events = [
        '{"type": "queued_autosend", "items": ' + _json.dumps(items) + '}',
    ]

    fired: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        if len(fired) == 1:
            for line in events:
                yield line

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    monkeypatch.setattr(loop_mod, 'enqueue_message',
                        lambda cid, text, **kw: pytest.fail(
                            'items parked in the queue instead of fired'))

    async def _fake_get_conversation(cid):
        return {'workspace': ''}

    import backend.db.database as db_mod

    monkeypatch.setattr(db_mod, 'get_conversation', _fake_get_conversation)
    import backend.main as main_mod

    monkeypatch.setattr(
        main_mod, '_resolve_turn_scope', lambda conv: ('', None, ''),
    )

    await detached._deliver(7, 'notification text', None)
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    assert fired == ['notification text', 'queued mid-turn']


# ------------------------------------------- review round 2 (#1112)

def test_log_tail_keeps_a_long_final_line(tmp_path):
    """A log whose last line is longer than the whole read window still
    reports its END: the old seek-and-discard-first-line dropped the
    entire tail and notified an empty log (review #1112)."""
    path = tmp_path / "longline.log"
    with open(path, "w") as fh:
        fh.write("first-line" + chr(10))
        fh.write("y" * (detached._TAIL_READ_BYTES + 4096) + chr(10))

    tail = detached._log_tail_sync(str(path), 3)

    assert tail, 'the long final line was discarded: empty tail'
    assert tail.endswith("y" * 100)
    assert len(tail) <= detached._TAIL_TEXT_CAP + 4
    assert set(tail) <= {"y", ".", chr(10)}  # the tail's own bytes only


def test_log_tail_read_is_fixed_size_on_a_growing_log(tmp_path):
    """The tail reads exactly _TAIL_READ_BYTES from the end: a log that
    grows while the read runs cannot push the read past the bound
    (review #1112). Observed through the real reader: the read is one
    fixed-size os.read call from a position computed once."""
    path = tmp_path / "growing.log"
    with open(path, "wb") as fh:
        fh.write(b"x" * (detached._TAIL_READ_BYTES + 1024))

    sizes: list = []

    class _Handle:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._fh.close()

        def seek(self, *a):
            return self._fh.seek(*a)

        def read(self, n=-1):
            sizes.append(n)
            return self._fh.read(n)

    import builtins

    real_open = builtins.open

    def _spy_open(p, mode="r", *a, **k):
        fh = real_open(p, mode, *a, **k)
        return _Handle(fh) if mode == "rb" else fh

    mp = pytest.MonkeyPatch()
    mp.setattr(builtins, "open", _spy_open)
    try:
        tail = detached._log_tail_sync(str(path), 3)
    finally:
        mp.undo()

    assert tail.endswith("x" * 10)
    assert sizes == [detached._TAIL_READ_BYTES]


@pytest.mark.asyncio
async def test_sweep_retains_a_row_while_its_kill_is_in_flight(monkeypatch):
    """A sweep must not drop a row stop_process is still killing: the
    outcome (kill failed, process alive) has to find the row and restore
    it -- a mid-kill prune loses the row AND its future notification
    (review #1112)."""
    from backend.agent import loop as loop_mod

    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    detached.note_run_started(7)
    entry = _spawn(4242, 7, gen=detached._generation_of(7))
    # Liveness by phase: alive while the kill is in flight (the failed
    # kill's "still alive?" restore check needs it), then DEAD for the
    # prune pass -- a prune that sees the row dead MUST still retain it
    # because the stopping mark is set (review #1112 round 5: with the
    # row alive throughout, _prune_dead never selected it and the
    # stopping guard was never exercised).
    state = {"alive": True}
    monkeypatch.setattr(detached, "_alive", lambda pid: state["alive"])

    started = threading.Event()
    release = threading.Event()
    real_kill = detached._kill_tree

    def _slow_kill(pid, **kw):
        started.set()
        release.wait(timeout=5)
        return False  # the kill fails; the process is still alive

    detached._kill_tree = _slow_kill
    stop_task = asyncio.create_task(detached.stop_process("", 4242))
    try:
        # Yield until the event loop hands the coroutine to the kill's
        # worker thread (a bare Event.wait here blocks the only thread the
        # task could run on -- it never starts).
        while not started.is_set():
            await asyncio.sleep(0.05)
        # A full sweep runs while the kill is in flight: the row survives.
        await detached._sweep_once()
        # The prune pass: the row now reports DEAD, so _prune_dead
        # selects it -- and the stopping mark must retain it.
        state["alive"] = False
        detached._prune_dead()
        assert detached._recorded(4242) is entry
        # Restore live status before releasing the failing worker: the
        # failed-kill restore check still sees a live process.
        state["alive"] = True
        release.set()
        result = await stop_task
    finally:
        detached._kill_tree = real_kill

    assert result.get("stopped") is False
    # The failed kill restored the row: unmarked, eligible to notify.
    assert entry.get("stopped") is False
    assert entry.get("stopping") is False


@pytest.mark.asyncio
async def test_pending_handler_honors_the_stopped_mark(monkeypatch, deliver_spy):
    """A claimed (stopped) row that reached the pending list anyway is
    dropped by the sweep, never delivered (review #1112). The row carries
    the CURRENT generation, so the stopped mark -- not a generation
    mismatch -- is the reason it is suppressed (review #1112 round 5:
    with a stale generation the generation check alone dropped the row
    and the test passed even with the filter removed). The same row
    WITHOUT the mark delivers, proving the mark is the difference."""
    detached.note_run_started(7)
    gen = detached._generation_of(7)

    # The marked row: suppressed by the stopped mark.
    entry = _spawn(4242, 7, gen=gen)
    entry["stopped"] = True
    detached._pending.append(entry)

    delivered = await detached._sweep_once()

    assert delivered == []
    assert deliver_spy == []

    # The SAME row without the mark: delivered (the generation matches,
    # so the only thing that suppressed the first was the mark).
    entry2 = _spawn(4243, 7, gen=gen)
    detached._pending.append(entry2)

    delivered2 = await detached._sweep_once()

    assert [d["pid"] for d in delivered2] == [4243]
    assert len(deliver_spy) == 1


@pytest.mark.skipif(os.name != 'nt', reason='remote Windows schemas are Windows-only')
def test_remote_target_drops_the_notification_promise(monkeypatch):
    """Review #1112: a remote Windows spawn reaches the host without a
    conversation owner, so the watcher can never deliver there. The
    schema guidance for a remote target must not promise a
    task-notification -- it must carry the completion-check workflow
    instead."""
    from backend.agent import remote as remote_mod
    from backend.agent.tools import get_schemas

    stub = remote_mod.RemoteSession(
        'http://host:8765', 'p',
        {'windows': True, 'hostname': 'stub', 'host_id': 'stub-host'},
    )
    remote_mod.register_remote(stub)
    try:
        schemas = get_schemas(workspace='remote:stub-host:C:/repo')
        by_name = {s['function']['name']: s['function']['description']
                   for s in schemas}
        assert 'spawn_detached' in by_name
        spawn_desc = by_name['spawn_detached']
        assert 'task-notification' not in spawn_desc
        assert 'list_processes' in spawn_desc
        for name in ('bash', 'powershell'):
            if name in by_name:
                assert 'task-notification' not in by_name[name]
                assert 'list_processes' in by_name[name]
        # The LOCAL target keeps the promise (regression guard).
        local = {s['function']['name']: s['function']['description']
                 for s in get_schemas()}
        assert 'task-notification' in local['spawn_detached']
    finally:
        remote_mod.clear_remote('stub-host')


@pytest.mark.skipif(os.name != 'nt', reason='remote Windows schemas are Windows-only')
def test_remote_help_text_drops_the_notification_promise():
    """Review #1112 (round 2): get_help resolves its schemas for the CALL's
    workspace, and the HELP_DOCS copy goes through the same swapper -- a
    remote session's help must not promise a task-notification either."""
    from backend.agent import remote as remote_mod
    from backend.agent.tools import get_help

    stub = remote_mod.RemoteSession(
        'http://host:8765', 'p',
        {'windows': True, 'hostname': 'stub', 'host_id': 'stub-host-2'},
    )
    remote_mod.register_remote(stub)
    try:
        res = asyncio.run(get_help(
            workspace='remote:stub-host-2:C:/repo', tool_name='spawn_detached',
        ))
        notes = res.get('notes', '')
        assert 'task-notification' not in notes
        assert 'list_processes' in notes
    finally:
        remote_mod.clear_remote('stub-host-2')


@pytest.mark.asyncio
async def test_legacy_remote_forward_result_is_swapped(monkeypatch):
    """Review #1112 (round 2): the LEGACY connected mode forwards remote
    too (execute_tool's namespaced-is-None branch), so a forwarded result
    carrying the promise gets the completion-check workflow on the way
    back -- both remote paths, not just the namespaced one."""
    from backend.agent import remote as remote_mod
    from backend.agent import tools as tools_mod

    promised = ('Start long-running servers with the spawn_detached tool '
                'instead ' + chr(0x2014) + ' it detaches and keeps the turn '
                'moving, and this conversation gets a task-notification '
                'when the process exits.')
    assert tools_mod._drop_notify_promise(promised, False) == promised

    stub = remote_mod.RemoteSession(
        'http://host:8765', 'p',
        {'windows': True, 'hostname': 'stub', 'host_id': 'stub-host-3'},
    )
    remote_mod.set_remote(stub)

    async def _fake_exec(name, args, workspace=''):
        return promised

    monkeypatch.setattr(stub, 'exec_tool', _fake_exec)
    try:
        # Legacy path: no namespace in the workspace, active host set.
        # list_processes is in REMOTE_TOOLS and forwards; its (stubbed)
        # string result carries the promise and must come back swapped.
        res = await tools_mod.execute_tool('list_processes', {}, '')
        assert 'task-notification' not in res
        assert tools_mod._SPAWN_NOTIFY_REMOTE in res
    finally:
        remote_mod.clear_remote()


@pytest.mark.asyncio
async def test_legacy_connection_model_facing_surfaces_are_swapped():
    """Review #1112 (round 2), model-facing surfaces: with a LEGACY
    connection active (no namespace in the workspace), both surfaces the
    model reads -- the offered schemas and get_help's notes -- must carry
    the completion-check workflow, not the task-notification promise."""
    from backend.agent import remote as remote_mod
    from backend.agent.tools import get_schemas, get_help

    stub = remote_mod.RemoteSession(
        'http://host:8765', 'p',
        {'windows': True, 'hostname': 'stub', 'host_id': 'stub-host-4'},
    )
    remote_mod.set_remote(stub)
    try:
        # Empty workspace = the legacy path (get_remote() fallback).
        by_name = {s['function']['name']: s['function']['description']
                   for s in get_schemas(workspace='')}
        assert 'spawn_detached' in by_name
        assert 'task-notification' not in by_name['spawn_detached']
        assert 'list_processes' in by_name['spawn_detached']
        for name in ('bash', 'powershell'):
            if name in by_name:
                assert 'task-notification' not in by_name[name]

        res = await get_help(workspace='', tool_name='spawn_detached')
        notes = res.get('notes', '')
        assert 'task-notification' not in notes
        assert 'list_processes' in notes
    finally:
        remote_mod.clear_remote()


# ------------------------------------------- review round 5 (#1112)

async def test_claim_refused_requeues_the_notification(monkeypatch):
    """A remote edit lease refusal (kind=claim_refused) is a PRE-START
    refusal: the run never started and the input was not persisted, but
    the exit was already claimed. The notice is re-queued so a later
    turn -- after the lease clears -- still delivers it instead of the
    completion being silently lost (review #1112 round 5)."""
    from backend.agent import loop as loop_mod

    queued: list = []
    fired: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield '{"type": "error", "kind": "claim_refused", "fatal": false}'

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    monkeypatch.setattr(loop_mod, 'enqueue_message',
                        lambda cid, text, **kw: queued.append(text))

    async def _fake_get_conversation(cid):
        return {'workspace': ''}

    import backend.db.database as db_mod

    monkeypatch.setattr(db_mod, 'get_conversation', _fake_get_conversation)
    import backend.main as main_mod

    monkeypatch.setattr(
        main_mod, '_resolve_turn_scope', lambda conv: ('', None, ''),
    )

    outcome = await detached._deliver(7, 'notification text', None)

    assert outcome == 'started'
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    assert queued == ['notification text']
    assert fired == ['notification text']


@pytest.mark.asyncio
async def test_followup_turn_handles_its_own_autosend(monkeypatch):
    """A message the user queues during the FOLLOW-UP turn's final model
    call rides home as its own queued_autosend hand-off: the follow-up
    consumer collects it and fires it as the next follow-up, instead of
    the message being lost when the queue was already drained (review
    #1112 round 5 -- the follow-up is itself a full run)."""
    import json as _json

    from backend.agent import loop as loop_mod

    items_a = [{'id': 1, 'text': 'queued during notification turn'}]
    items_b = [{'id': 2, 'text': 'queued during follow-up turn'}]
    fired: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        if len(fired) == 1:
            # The follow-up turn (delivering item A) has a message the
            # user queued during ITS final model call: item B rides home
            # as its own hand-off.
            yield ('{"type": "queued_autosend", "items": '
                   + _json.dumps(items_b) + '}')
        # The second follow-up (delivering item B) fires clean.

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)

    await detached._followup_turn(
        7, items_a, workspace='', model='', effort=None, subagent_scope='',
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    # Two turns: the follow-up delivering item A, then the follow-up
    # delivering item B -- the second hand-off was collected, not lost.
    assert fired == [
        'queued during notification turn',
        'queued during follow-up turn',
    ]


@pytest.mark.asyncio
async def test_failed_fire_after_acceptance_does_not_requeue(monkeypatch):
    """run_agent persists the user row BEFORE its later setup reads. When
    the stream raises AFTER acceptance, re-queueing the items would make
    a later turn persist the same content a second time: the stored row
    is the recovery record (review #1112 round 5)."""
    from backend.agent import loop as loop_mod

    queued: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        yield '{}'  # the stream started: the input was accepted
        raise RuntimeError('setup read failed after the persist')

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    monkeypatch.setattr(loop_mod, 'enqueue_message',
                        lambda cid, text, **kw: queued.append(text))

    await detached._followup_turn(
        7, [{'id': 1, 'text': 'the message'}],
        workspace='', model='', effort=None, subagent_scope='',
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    assert queued == []


@pytest.mark.asyncio
async def test_pre_acceptance_failure_still_requeues(monkeypatch):
    """The mirror: a failure BEFORE the stream produces any event (the
    input never reached run_agent) must re-queue, so a later turn still
    reaches the user (review #1112 round 5)."""
    from backend.agent import loop as loop_mod

    queued: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        raise RuntimeError('claim failed before the persist')
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    monkeypatch.setattr(loop_mod, 'enqueue_message',
                        lambda cid, text, **kw: queued.append(text))

    await detached._followup_turn(
        7, [{'id': 1, 'text': 'the message'}],
        workspace='', model='', effort=None, subagent_scope='',
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    assert queued == ['the message']


@pytest.mark.asyncio
async def test_busy_fallback_rechecks_the_generation(monkeypatch):
    """The _drain busy fallback queues the notice without its own
    generation recheck: when the conversation's generation moved on
    between the sweep check and the refusal event, the superseded notice
    must be dropped, not queued into the newer run (review #1112 round
    5)."""
    from backend.agent import loop as loop_mod

    queued: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        # The conversation's generation moves on DURING the notification
        # turn (a newer run claimed it), and run_agent refuses busy.
        detached.note_run_started(7)
        yield '{"type": "error", "kind": "busy", "fatal": false}'

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    monkeypatch.setattr(loop_mod, 'enqueue_message',
                        lambda cid, text, **kw: queued.append(text))

    async def _fake_get_conversation(cid):
        return {'workspace': ''}

    import backend.db.database as db_mod

    monkeypatch.setattr(db_mod, 'get_conversation', _fake_get_conversation)
    import backend.main as main_mod

    monkeypatch.setattr(
        main_mod, '_resolve_turn_scope', lambda conv: ('', None, ''),
    )

    detached.note_run_started(7)
    # The spawn carried generation 1; the fake run_agent above advances
    # the conversation to generation 2 before the busy refusal lands, so
    # the busy fallback's recheck must drop the stale notice.
    outcome = await detached._deliver(7, 'stale notice', 1)

    assert outcome == 'started'
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    assert queued == []


@pytest.mark.asyncio
async def test_queued_notice_rescued_after_finalization(monkeypatch):
    """A notice queued during the finalization window (the run ended
    after its last queue drain) must not strand: once the conversation
    is idle again and OUR item is still queued, the rescue claims it
    back and delivers it as a turn (review #1112 round 5)."""
    from backend.agent import loop as loop_mod

    item = {'id': 42, 'text': 'stranded notice'}
    fired: list = []
    # Busy at delivery time (the notice queues), idle afterward (the
    # run finalized without draining -- the rescue's window).
    state = {'running': True}

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield '{}'

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running',
                        lambda cid: state['running'])
    monkeypatch.setattr(loop_mod, 'enqueue_message',
                        lambda cid, text, **kw: item)

    # Seed the queue with our item: the running turn queued it but will
    # finalize WITHOUT draining (the finalization window).
    loop_mod._message_queues[7] = [item]

    async def _fake_get_conversation(cid):
        return {'workspace': ''}

    import backend.db.database as db_mod

    monkeypatch.setattr(db_mod, 'get_conversation', _fake_get_conversation)
    import backend.main as main_mod

    monkeypatch.setattr(
        main_mod, '_resolve_turn_scope', lambda conv: ('', None, ''),
    )
    monkeypatch.setattr(detached, '_RESCUE_POLL_SECONDS', 0.01)

    outcome = await detached._deliver(7, 'stranded notice', None)

    # The run finalized: the conversation is idle, the item still queued.
    state['running'] = False
    assert outcome == 'queued'
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    # The rescue claimed the item back out of the queue and fired it.
    assert fired == ['stranded notice']
    assert loop_mod.queue_items(7) == []
    loop_mod._message_queues.pop(7, None)


@pytest.mark.asyncio
async def test_rescue_stays_quiet_when_a_turn_drains(monkeypatch):
    """The rescue must not double-deliver: when a running turn drains
    the queue before the rescue's re-check, remove_queued returns False
    and the rescue stays silent (review #1112 round 5)."""
    from backend.agent import loop as loop_mod

    fired: list = []
    # The conversation goes idle WITH the item already drained (a turn
    # took it at its boundary). Round 6: the flip matters -- with a
    # constant True the rescue never reaches the drained-item check and
    # the test cannot catch a rescue that delivers anyway.
    state = {'running': True}

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield '{}'

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running',
                        lambda cid: state['running'])
    monkeypatch.setattr(loop_mod, 'enqueue_message',
                        lambda cid, text, **kw: {'id': 43, 'text': text})

    async def _fake_get_conversation(cid):
        return {'workspace': ''}

    import backend.db.database as db_mod

    monkeypatch.setattr(db_mod, 'get_conversation', _fake_get_conversation)
    import backend.main as main_mod

    monkeypatch.setattr(
        main_mod, '_resolve_turn_scope', lambda conv: ('', None, ''),
    )
    monkeypatch.setattr(detached, '_RESCUE_POLL_SECONDS', 0.01)

    # The queue holds the item; the conversation stays busy the whole
    # time, then goes idle with the item ALREADY drained (a turn took
    # it at its boundary).
    loop_mod._message_queues[7] = [{'id': 43, 'text': 'drained in time'}]
    outcome = await detached._deliver(7, 'a notice', None)
    loop_mod._message_queues.pop(7, None)  # simulate the turn draining it
    state['running'] = False  # the run finalized with the item drained:
                              # the rescue now reaches the drained check

    assert outcome == 'queued'
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        # Let the done-callbacks (which discard finished tasks from
        # _run_tasks) run: gather of already-done tasks does not yield
        # to the loop, and a chain that ends with done tasks would
        # spin here forever (review #1112 round 5).
        await asyncio.sleep(0)

    # The rescue saw the item gone and stayed quiet: no extra turn.
    assert fired == []


@pytest.mark.asyncio
async def test_continuation_turn_keeps_the_stored_session_goal(monkeypatch):
    """A notification/wake continuation turn carries synthetic user_text
    (the <task-notification> payload): it must NOT replace the durable
    session goal -- the user's own objective, which the completion
    verifier audits against (review #1112 round 5, loop.py). A genuine
    user run still writes the goal."""
    from backend.agent import loop as loop_mod

    writes: list = []
    reached_model: list = []

    async def _noop(cid, *a, **k):
        return None

    # Round 6: the stub parks on THIS shared event (a fresh one per
    # drive) -- `reached` is not a bare list flag: the driver watches the
    # list AND the event, so a stub that raises before setting the event
    # cannot pass silently.
    parked: list = []

    async def _fake_chat(messages, *a, **kw):
        # Round 6: a DETERMINISTIC model boundary. The real chat() reads
        # its config inside model_client, so patching loop_mod.load_config
        # did not stop a configured machine from sending the prompt to the
        # provider; this stub records the call, then parks on its OWN
        # event until the drive settles it (the drive asserts the turn
        # reached exactly this boundary -- no provider, no timeout race).
        reached_model.append(True)
        parked[-1].set()
        await asyncio.Event().wait()

    async def _fake_update(cid, **kw):
        writes.append(kw)
        return None

    async def _fake_get_conversation(cid):
        return {'session_goal': "the user's real objective"}

    async def _fake_get_messages(cid, **kw):
        return []

    monkeypatch.setattr(loop_mod, '_try_begin_run_excluding_remote_lease',
                        _truthy_claim)
    monkeypatch.setattr(loop_mod, 'register_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, 'unregister_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, '_drain_in_flight', lambda cid: [])
    monkeypatch.setattr(loop_mod, 'add_message', _noop)
    monkeypatch.setattr(loop_mod, 'update_conversation', _fake_update)
    monkeypatch.setattr(loop_mod, 'get_conversation', _fake_get_conversation)
    monkeypatch.setattr(loop_mod, 'get_messages', _fake_get_messages)
    monkeypatch.setattr(loop_mod, 'load_config',
                        lambda: {'completion_verifier': False})
    from backend.agent import model_client
    from backend.agent import slotcache

    # The slot-cache turn-start probe does real provider work before the
    # model call; stub it to a no-op so the drive reaches the boundary.
    async def _no_gate(*a, **k):
        return None

    monkeypatch.setattr(slotcache, 'gate', _no_gate)
    monkeypatch.setattr(model_client, 'chat', _fake_chat)

    async def _drive(continuation: bool) -> None:
        # Round 6: drive to the DETERMINISTIC model boundary instead of
        # timing out against the real provider. The session-goal block
        # runs BEFORE the model call, so the writes list is settled by
        # the time the stub parks. The stub parks on its own event; the
        # turn's cancel event (the Stop path) settles it -- ModelCancelled
        # exits the retry loop without re-calling -- then aclose unwinds
        # the run. A setup failure BEFORE the boundary now fails the
        # assert below instead of passing silently (the old broad
        # except did).
        ev_holder: list = [asyncio.Event()]
        parked.append(ev_holder[0])
        gen = loop_mod._run_agent_claimed(
            7, '<task-notification>pid 42 exited</task-notification>', '',
            include_history=False, continuation=continuation,
        )
        drive_err: list = []

        async def _pump() -> None:
            # Drain the generator concurrently: the turn parks INSIDE
            # the model race (the stub call is a task there), so a
            # sequential __anext__ loop can never observe the park.
            # Any setup failure BEFORE the boundary lands here and
            # fails the test loudly (the old broad except passed
            # silently).
            try:
                async for _ in gen:
                    pass
            except Exception as exc:  # noqa: BLE001 - surfaced below
                drive_err.append(exc)

        pump = asyncio.create_task(_pump())
        try:
            # Wait for the turn to park at the STUBBED model call, and
            # fail fast if the pump died first.
            deadline = asyncio.get_running_loop().time() + 5
            while not parked[-1].is_set():
                if pump.done():
                    if drive_err:
                        raise drive_err[0]
                    pytest.fail(
                        'the generator ended before reaching the model '
                        f'boundary (reached_model={reached_model})')
                if asyncio.get_running_loop().time() > deadline:
                    pytest.fail(
                        'the turn never reached the model boundary '
                        f'(reached_model={reached_model})')
                await asyncio.sleep(0.01)
            # Settle the parked call the way Stop does: the cancel event
            # makes the race tear the stub down (ModelCancelled exits the
            # retry loop without re-calling), and the turn ends.
            ev = loop_mod._cancel_events.get(7)
            assert ev is not None, 'the turn registered no cancel event'
            ev.set()
            await asyncio.wait_for(asyncio.shield(pump), timeout=5)
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
            await gen.aclose()

    reached_model.clear()
    await _drive(continuation=True)
    assert reached_model == [True]
    goal_writes = [w for w in writes if 'session_goal' in w]
    assert goal_writes == [], 'a continuation turn wrote the session goal'

    writes.clear()
    reached_model.clear()
    await _drive(continuation=False)
    assert reached_model == [True]
    goal_writes = [w for w in writes if 'session_goal' in w]
    assert goal_writes, 'a genuine user run stopped writing the session goal'
    assert goal_writes[0]['session_goal'] ==         '<task-notification>pid 42 exited</task-notification>'


@pytest.mark.asyncio
async def test_cancelled_stop_still_settles_the_marks(monkeypatch):
    """A stop whose caller task is CANCELLED mid-kill (the turn's Stop
    action, a client disconnect) must still settle the registry: the kill
    worker finishes, and the outcome is applied by a task that survives
    the cancellation -- the marks are not stranded, and a failed kill's
    later real exit is still reported (review #1112 round 5)."""
    import threading

    from backend.agent import loop as loop_mod

    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    detached.note_run_started(7)
    entry = _spawn(4242, 7, gen=detached._generation_of(7))
    monkeypatch.setattr(detached, "_alive", lambda pid: True)

    started = threading.Event()
    release = threading.Event()
    real_kill = detached._kill_tree

    def _slow_kill(pid, **kw):
        started.set()
        release.wait(timeout=5)
        return False  # the kill fails; the process is still alive

    detached._kill_tree = _slow_kill
    stop_task = asyncio.create_task(detached.stop_process("", 4242))
    try:
        while not started.is_set():
            await asyncio.sleep(0.05)
        # Cancel the CALLER while the kill is in flight.
        stop_task.cancel()
        try:
            await stop_task
        except asyncio.CancelledError:
            pass
        # The settle task awaits the kill worker; let it finish.
        release.set()
        # Drain the settle task.
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)
    finally:
        detached._kill_tree = real_kill

    # The marks settled: the failed kill restored the row, unmarked and
    # notification-eligible -- no stranded 'stopping' row.
    assert entry.get("stopped") is False
    assert entry.get("stopping") is False
    assert detached._recorded(4242) is entry


@pytest.mark.asyncio
async def test_overlapping_stops_do_not_notify_a_stopped_process(monkeypatch):
    """Two stops for the same PID share the row. The first kill FAILS
    while the second is still in flight: clearing the marks there would
    let the sweep see an unmarked dead row and deliver a normal-exit
    notification for a process the caller asked to stop. The failed kill
    clears the marks only when no other stop is outstanding (review
    #1112 round 5).

    The test drives the actual window: the first stop's kill fails and
    tries to clear the marks WHILE the second stop is mid-kill, and a
    sweep runs in that window. On the unfixed code the sweep sees an
    unmarked dead row and delivers; with the refcount the row stays
    suppressed until the second stop settles."""
    import threading

    from backend.agent import loop as loop_mod

    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    detached.note_run_started(7)
    entry = _spawn(4242, 7, gen=detached._generation_of(7))
    # Liveness flips per phase: alive while the first stop's kill runs
    # (so the failed-kill branch is the one under test), then dead for
    # the sweep window (a sweep that sees the row unmarked would
    # deliver -- that is the bug being tested against).
    state = {"alive": True}
    monkeypatch.setattr(detached, "_alive", lambda pid: state["alive"])

    first_started = threading.Event()
    first_release = threading.Event()
    second_started = threading.Event()
    second_release = threading.Event()
    real_kill = detached._kill_tree
    calls = {"n": 0}

    def _slow_kill(pid, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            # The FIRST stop: fail while the second is mid-kill.
            first_started.set()
            first_release.wait(timeout=5)
            return False
        # The SECOND stop: hold until the sweep window has run.
        second_started.set()
        second_release.wait(timeout=5)
        return True

    detached._kill_tree = _slow_kill
    first = asyncio.create_task(detached.stop_process("", 4242))
    try:
        while not first_started.is_set():
            await asyncio.sleep(0.05)
        second = asyncio.create_task(detached.stop_process("", 4242))
        while not second_started.is_set():
            await asyncio.sleep(0.05)
        # The window: the first stop's kill is about to fail and clear
        # (or, unfixed, ALREADY cleared) the marks while the second is
        # in flight and the row is dead.
        first_release.set()
        r1 = await first
        # The process is gone now: the sweep window.
        state["alive"] = False
        # A sweep NOW: on the unfixed code the first stop cleared the
        # marks, the row is dead and unmarked -> a normal-exit delivery
        # for a process the caller asked to stop. With the refcount the
        # second stop is still outstanding -> the row stays suppressed.
        delivered = await detached._sweep_once()
        second_release.set()
        r2 = await second
    finally:
        detached._kill_tree = real_kill

    assert r1.get("stopped") is False
    assert r2.get("stopped") is True
    # The stopped process never notified: the sweep in the window stayed
    # quiet because the second stop was still outstanding.
    assert delivered == [], (
        "a stopped process reported as a normal exit: " + str(delivered))


# ------------------------------------------------- review group round 6

@pytest.mark.asyncio
async def test_hard_stop_marks_the_generation_for_the_rescue(monkeypatch):
    """The hard-Stop path records the generation mark the rescue gates
    on (review #1112 round 6): a cancelled model call ends the turn as
    `stopped` AND marks the conversation's generation, so the
    finalization-window rescue holds the queue instead of restarting the
    conversation."""
    from backend.agent import loop as loop_mod
    from backend.agent import model_client

    async def _noop(cid, *a, **k):
        return None

    async def _raise_cancel(messages, *a, **kw):
        raise model_client.ModelCancelled("cancelled by user")

    async def _no_gate(*a, **k):
        return None

    monkeypatch.setattr(loop_mod, '_try_begin_run_excluding_remote_lease',
                        _truthy_claim)
    monkeypatch.setattr(loop_mod, 'register_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, 'unregister_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, '_drain_in_flight', lambda cid: [])
    monkeypatch.setattr(loop_mod, 'add_message', _noop)
    monkeypatch.setattr(loop_mod, 'update_conversation', _noop)
    monkeypatch.setattr(loop_mod, 'get_conversation', _noop)
    monkeypatch.setattr(loop_mod, 'get_messages', _noop)
    monkeypatch.setattr(loop_mod, 'load_config',
                        lambda: {'completion_verifier': False})
    monkeypatch.setattr(loop_mod, 'touch_updated_at', _noop)
    from backend.agent import model_client as mc
    from backend.agent import slotcache

    monkeypatch.setattr(slotcache, 'gate', _no_gate)
    monkeypatch.setattr(mc, 'chat', _raise_cancel)
    loop_mod._stopped_generations.pop(7, None)

    detached.note_run_started(7)
    gen = detached._generation_of(7)

    events = [ev async for ev in loop_mod._run_agent_claimed(
        7, 'go', '', include_history=False)]

    types = [json.loads(ev).get('type') for ev in events]
    assert 'stopped' in types, types
    assert loop_mod.hold_after_stop(7, gen), (
        'the hard Stop did not mark the generation for the rescue')
    loop_mod._stopped_generations.pop(7, None)


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['top', 'post-call', 'tool-loop'])
async def test_every_stopped_exit_marks_the_generation(monkeypatch,
                                                        boundary):
    """ALL stop exits mark the generation (review #1112 round 8): a Stop
    that ends the turn through a boundary check -- not just the
    ModelCancelled path -- must leave the same hold behind, or the
    finalization-window rescue can restart the conversation after Stop.

    Each case fires the cancel at a point ONLY its boundary check can
    catch, and asserts the per-case signature so removing that boundary's
    mark (or guard) fails the case instead of passing vacuously
    (review #1112 round 9 precision):

    - top: cancel during the FIRST step's tool execution -- the next
      step's top-of-step check is the only exit left; assert exactly ONE
      model dispatch (no second call happened).
    - post-call: cancel AFTER a clean dispatch -- the post-call check
      ends the step BEFORE any tool runs; assert zero executions and no
      second dispatch.
    - tool-loop: cancel inside a MUTATING tool call -- two read calls
      would batch concurrently (#1088) and the batch's own cancel path
      would mask the boundary; a mutating call runs serially, so the
      SECOND call's pre-execution check is the only exit left. Assert
      the first call executed and the second did not."""
    from backend.agent import loop as loop_mod

    calls = {'n': 0}
    executed: list = []

    async def _noop(cid, *a, **k):
        return None

    def _call(n, i, name='get_help'):
        return {'id': f'call_{n}_{i}', 'type': 'function',
                'function': {'name': name, 'arguments': '{}'}}

    async def _stream_body(n, two):
        yield {'type': 'content', 'text': 'ok'}
        # tool-loop: a read followed by a MUTATING call -- the read runs
        # alone (a contiguous read-only run of one is not batched with a
        # non-read sibling), and the mutating call takes the serial path,
        # so its pre-execution boundary check is reachable.
        yield {'type': 'tool_calls',
               'tool_calls': ([_call(n, 0), _call(n, 1, 'write_file')]
                              if two else [_call(n, 0)])}
        yield {'type': 'finish', 'finish_reason': 'tool_calls'}

    async def _fake_execute(name, args, workspace, call_id, box,
                            cancel_ev=None, **kw):
        executed.append(call_id)
        if boundary in ('top', 'tool-loop') and call_id == 'call_1_0':
            # Cancel INSIDE the first tool execution: the execution
            # itself is the cancel point -- the cancel is set before the
            # next boundary check runs.
            cancel_ev.set()
        box['result'] = {'ok': True}
        yield {'type': 'tool_progress', 'text': ''}

    async def _chat(messages, *a, **kw):
        # The registry entry the run just made IS this turn's cancel
        # event -- reach it the way cancel_agent does, never a second one.
        ev = loop_mod._cancel_events.get(7)
        calls['n'] += 1
        n = calls['n']
        two = boundary == 'tool-loop'
        if boundary == 'post-call':
            # Cancel AFTER a clean dispatch: the post-call boundary check
            # ends the step. The races are stubbed below, so the cancel
            # only ever rides the boundary checks.
            async def _clean_then_cancel():
                async for chunk in _stream_body(n, two):
                    yield chunk
                ev.set()
            return _clean_then_cancel()

        async def _stream():
            async for chunk in _stream_body(n, two):
                yield chunk

        return _stream()

    async def _no_gate(*a, **k):
        return None

    monkeypatch.setattr(loop_mod, '_try_begin_run_excluding_remote_lease',
                        _truthy_claim)
    monkeypatch.setattr(loop_mod, 'register_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, 'unregister_run_loop', lambda cid: None)
    monkeypatch.setattr(loop_mod, '_drain_in_flight', lambda cid: [])
    monkeypatch.setattr(loop_mod, 'add_message', _noop)
    monkeypatch.setattr(loop_mod, 'update_conversation', _noop)
    monkeypatch.setattr(loop_mod, 'get_conversation', _noop)
    monkeypatch.setattr(loop_mod, 'get_messages', _noop)
    monkeypatch.setattr(loop_mod, 'load_config',
                        lambda: {'completion_verifier': False})
    monkeypatch.setattr(loop_mod, 'touch_updated_at', _noop)
    from backend.agent import model_client as mc
    from backend.agent import slotcache

    monkeypatch.setattr(slotcache, 'gate', _no_gate)
    monkeypatch.setattr(mc, 'chat', _chat)
    monkeypatch.setattr(loop_mod, '_execute_with_progress', _fake_execute)

    # Neutralize the cancel RACES for the boundary cases: this test drives
    # the BOUNDARY checks (top-of-step, post-call, tool-loop), and the
    # races would turn an in-flight cancel into ModelCancelled first.
    async def _pass_call(call, ev):
        return await call

    async def _pass_iter(stream, ev):
        async for chunk in stream:
            yield chunk

    monkeypatch.setattr(loop_mod, '_race_model_call', _pass_call)
    monkeypatch.setattr(loop_mod, '_race_stream_iter', _pass_iter)
    loop_mod._stopped_generations.pop(7, None)

    detached.note_run_started(7)
    gen = detached._generation_of(7)

    collected: list = []

    async def _pump():
        async for ev in loop_mod._run_agent_claimed(
                7, 'go', '', include_history=False):
            collected.append(ev)

    pump = asyncio.ensure_future(_pump())
    # The stub boundaries can settle the whole turn before the pump
    # yields: await it first (bounded), then assert on the events.
    done, _ = await asyncio.wait({pump}, timeout=30)
    assert done, f'{boundary}: the run never ended after the stub fired'

    events = [json.loads(ev) if isinstance(ev, str) else ev
              for ev in collected]
    types = [ev.get('type') for ev in events]
    assert 'stopped' in types, f'{boundary}: {types[:12]}'
    assert loop_mod.hold_after_stop(7, gen), (
        f'{boundary}: the stop did not mark the generation for the rescue')
    if boundary == 'post-call':
        # The post-call check runs BEFORE the tool loop: the cancel
        # landed after a clean dispatch, so NO tool executed and there
        # was no second model call.
        assert calls['n'] == 1, f'{boundary}: {calls["n"]} dispatches'
        assert executed == [], f'{boundary}: {executed}'
    elif boundary == 'top':
        # The cancel fired during step one's tool execution: exactly ONE
        # model dispatch, and that one call executed before the cancel.
        assert calls['n'] == 1, f'{boundary}: {calls["n"]} dispatches'
        assert executed == ['call_1_0'], f'{boundary}: {executed}'
    else:
        # Two tool calls in step one: the FIRST executed, the second
        # never reached execution (its pre-execution check ended the
        # turn), and no second model dispatch happened.
        assert executed == ['call_1_0'], f'{boundary}: {executed}'
        assert calls['n'] == 1, f'{boundary}: {calls["n"]} dispatches'
    loop_mod._stopped_generations.pop(7, None)


@pytest.mark.asyncio
async def test_queued_notice_carries_its_generation(monkeypatch):
    """The busy-queued notice CARRIES its generation (review #1112 round
    6): the queue is consumer-visible, and a newer run's drain must be
    able to tell a stale notice from the user's own queued text."""
    from backend.agent import loop as loop_mod

    fired: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield '{}'

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: True)

    detached.note_run_started(7)
    gen = detached._generation_of(7)
    loop_mod._message_queues[7] = []

    outcome = await detached._deliver(7, 'a notice', gen)
    assert outcome == 'queued'
    items = loop_mod.queue_items(7)
    assert len(items) == 1
    assert items[0].get('run_generation') == gen

    # A newer run claimed the conversation: the drain drops the stale
    # notice instead of handing it to the new run as ordinary user text.
    detached.note_run_started(7)
    assert loop_mod._drain_queue(7) == []
    loop_mod._message_queues.pop(7, None)


@pytest.mark.asyncio
async def test_rescue_holds_the_queue_after_a_hard_stop(monkeypatch):
    """A hard Stop holds the queue on purpose, and the finalization-window
    rescue must not undo it (review #1112 round 6): the notice STAYS
    queued -- no extra turn -- while the stop's generation is current.
    Any newer run moves the generation and the hold lifts on its own."""
    from backend.agent import loop as loop_mod

    fired: list = []
    running = {'on': True}

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield '{}'

    async def _fake_get_conversation(cid):
        return {'workspace': ''}

    import backend.db.database as db_mod

    monkeypatch.setattr(db_mod, 'get_conversation', _fake_get_conversation)
    import backend.main as main_mod

    monkeypatch.setattr(
        main_mod, '_resolve_turn_scope', lambda conv: ('', None, ''),
    )
    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running',
                        lambda cid: running['on'])
    monkeypatch.setattr(loop_mod, 'enqueue_message',
                        lambda cid, text, **kw: {'id': 51, 'text': text})
    monkeypatch.setattr(detached, '_RESCUE_POLL_SECONDS', 0.01)

    detached.note_run_started(7)
    gen = detached._generation_of(7)
    loop_mod._message_queues[7] = [{'id': 51, 'text': 'a notice'}]

    # The stopped run's generation is marked: the rescue must stay quiet
    # even though the conversation is idle with the notice still queued.
    loop_mod.note_run_stopped(7, gen)
    # Queue while the conversation is BUSY (the notice rides the queue),
    # then go idle BEFORE the first rescue poll: with the stub busy for
    # every poll the hold would never be consulted and the test would
    # pass without it (review #1112 round 9).
    loop_mod._message_queues[7] = [{'id': 51, 'text': 'a notice'}]
    outcome = await detached._deliver(7, 'a notice', gen)
    assert outcome == 'queued'
    running['on'] = False  # idle before the polls: the hold is the only thing left
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    assert fired == [], 'the rescue restarted a conversation after a hard Stop'
    assert loop_mod.queue_items(7), 'the hold must KEEP the notice queued'

    # A newer run claimed the conversation: the hold lifts on its own and
    # the rescue can fire again for a same-generation notice. Queue while
    # busy, go idle before the polls -- the unheld notice FIRES.
    detached.note_run_started(7)
    running['on'] = True
    loop_mod._message_queues[7] = [{'id': 51, 'text': 'a notice'}]
    await detached._deliver(7, 'a notice', detached._generation_of(7))
    running['on'] = False
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    assert fired == ['a notice']
    loop_mod._message_queues.pop(7, None)
    loop_mod._stopped_generations.pop(7, None)


@pytest.mark.asyncio
async def test_stop_settle_keeps_a_replacement_row(monkeypatch):
    """The stop settle removes ONLY the row it captured (review #1112
    round 6): a cancelled stop can settle long after the kill, and a new
    spawn may have re-registered the same pid by then. Popping by pid
    alone would delete the replacement row -- it would vanish from the
    listing and never notify its completion."""
    import threading

    from backend.agent import loop as loop_mod

    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)
    detached.note_run_started(7)
    entry = _spawn(4242, 7, gen=detached._generation_of(7))
    monkeypatch.setattr(detached, "_alive", lambda pid: True)

    started = threading.Event()
    release = threading.Event()
    real_kill = detached._kill_tree

    def _slow_kill(pid, **kw):
        started.set()
        release.wait(timeout=5)
        return True

    detached._kill_tree = _slow_kill
    stop_task = asyncio.create_task(detached.stop_process("", 4242))
    try:
        while not started.is_set():
            await asyncio.sleep(0.05)
        stop_task.cancel()
        try:
            await stop_task
        except asyncio.CancelledError:
            pass
        # The cancelled stop's settle is pending; meanwhile a NEW spawn
        # re-registered the same pid (the OS reused it).
        replacement = _spawn(4242, 7, gen=detached._generation_of(7))
        assert replacement is not entry
        release.set()
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)
    finally:
        detached._kill_tree = real_kill

    # The replacement row survived the settle: the pid slot still holds
    # the NEW spawn, not nothing.
    assert detached._recorded(4242) is replacement
    assert replacement not in detached._pending


@pytest.mark.asyncio
async def test_requeue_keeps_the_generation_stamp(monkeypatch):
    """A re-queued hand-off item KEEPS its generation stamp (review
    #1112 round 9): hand-off items are drained queue items and can carry
    one; dropping the stamp would let a superseded run's notice ride a
    newer run's boundary as ordinary user text. Untagged items stay
    untagged (the drain's filter only sees stamped items)."""
    from backend.agent import loop as loop_mod

    loop_mod._message_queues.pop(7, None)
    items = [
        {'id': 1, 'text': 'a notice', 'run_generation': 3},
        {'id': 2, 'text': 'plain user text'},
    ]
    detached._requeue_items(7, items)
    try:
        queued = loop_mod.queue_items(7)
        assert len(queued) == 2
        stamped = [it for it in queued if 'run_generation' in it]
        assert len(stamped) == 1, queued
        assert stamped[0]['run_generation'] == 3
        assert stamped[0]['text'] == 'a notice'
    finally:
        loop_mod._message_queues.pop(7, None)


@pytest.mark.asyncio
async def test_followup_turn_drops_stale_tagged_items(monkeypatch):
    """A hand-off item whose generation has moved on is DROPPED before
    the follow-up fires (review #1112 round 9): the joined text would
    otherwise persist a superseded run's notice as ordinary user text.
    Untagged items and same-generation items pass through."""
    from backend.agent import loop as loop_mod

    fired: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield '{}'

    monkeypatch.setattr(loop_mod, 'run_agent', _fake_run_agent)
    monkeypatch.setattr(loop_mod, 'agent_is_running', lambda cid: False)

    detached.note_run_started(7)
    gen = detached._generation_of(7)
    items = [
        {'id': 1, 'text': 'current notice', 'run_generation': gen},
        {'id': 2, 'text': 'stale notice', 'run_generation': gen - 1},
        {'id': 3, 'text': 'plain user text'},
    ]
    await detached._followup_turn(
        7, items, workspace='', model='', effort=None, subagent_scope='',
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)

    assert fired == ['current notice\n\nplain user text'], fired

    # All-stale: nothing fires at all.
    fired.clear()
    await detached._followup_turn(
        7, [{'id': 4, 'text': 'stale only', 'run_generation': gen - 1}],
        workspace='', model='', effort=None, subagent_scope='',
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    assert fired == [], fired


@pytest.mark.asyncio
async def test_scheduled_fire_lifts_the_earlier_stop_hold(monkeypatch):
    """#1421 review: the generation-keyed Stop hold protects the stopped
    run's finalization window, but a scheduled fire keeps the generation
    (the exemption this PR added) - without a lift at claim time, the
    fire's OWN queued completions would match the earlier Stop's hold and
    the rescue would strand them (the next user run then stamps past the
    generation and drops them as stale). The fire must lift the hold; a
    NEW hard Stop during the fire still re-stamps and holds."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(conv)
    gen = detached._generation_of(conv)

    # The earlier interactive run ended in a hard Stop at generation g.
    loop_mod.note_run_stopped(conv, gen)
    assert loop_mod.hold_after_stop(conv, gen) is True

    # Stub the claim machinery so run_agent reaches the stamp guard and
    # stops at the first (empty) event of the claimed body.
    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption",
                        lambda cid, *a, **k: None)

    # The scheduled fire claims the same conversation through the REAL
    # run_agent with scheduled=True (the hold lift lives in run_agent).
    [ev async for ev in loop_mod.run_agent(conv, "hi", "", scheduled=True)]

    # The earlier Stop's hold is lifted for the fire's completions.
    assert loop_mod.hold_after_stop(conv, gen) is False
    # ...and the generation did NOT move (the #1421 exemption holds).
    assert detached._generation_of(conv) == gen

    # A NEW hard Stop during the fire re-establishes the hold on its own.
    loop_mod.note_run_stopped(conv, gen)
    assert loop_mod.hold_after_stop(conv, gen) is True
    loop_mod._stopped_generations.pop(conv, None)


@pytest.mark.asyncio
async def test_scheduled_fire_retires_the_stale_handoff_batch(monkeypatch):
    """#1421 review: claim-time handoff retirement was carried by
    note_run_started (a new claim supersedes any retained queued_autosend
    batch). A scheduled fire skips the stamp, so it must retire the batch
    itself: a recovering client must not be handed a batch that belongs
    to an earlier run and submit it as fresh input."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")

    # The previous run drained a plain handoff batch the client never
    # accepted; the tape snapshot advertises it until a claim retires it.
    loop_mod.retain_handoff_items(conv, [{"id": 1, "text": "old batch"}])
    assert loop_mod.handoff_custody_snapshot(conv) == [
        {"id": 1, "text": "old batch"}]

    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption",
                        lambda cid, *a, **k: None)

    # The fire's own reserved buffer rides into the claim (#1441 grill
    # ruling Q1/Q3): the retirement is scoped to a run that RESERVED its
    # tape before claiming -- a real user-facing claim.
    from backend.agent import scheduler as scheduler_mod
    own_buf = {"seq": 0, "running": True, "events": [], "owner": "scheduled"}
    scheduler_mod._tape_buffers[conv] = own_buf
    try:
        [ev async for ev in loop_mod.run_agent(conv, "hi", "", scheduled=True,
                                               tape_reserved=own_buf)]
    finally:
        scheduler_mod._tape_buffers.pop(conv, None)

    assert loop_mod.handoff_custody_snapshot(conv) == []


@pytest.mark.asyncio
async def test_scheduled_fire_holds_the_earlier_stops_queued_notices(
        monkeypatch):
    """#1421 review round 2: the claim-time Stop-hold lift is scoped to
    the fire's OWN generation. An earlier Stop's held notices (stamped
    with a DIFFERENT, superseded generation) must survive the scheduled
    fire's end drain: the drain puts them back instead of delivering them
    through the post-release continuation. A new hard Stop during the
    fire re-stamps the fire's generation, and the fire's own completions
    are held by the same guard."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(conv)
    gen = detached._generation_of(conv)

    # An earlier run at generation gen-1 ended in a hard Stop; its queued
    # notice (stamped gen-1) is held. The fire keeps the generation
    # (#1421 exemption), so the hold stamp is gen-1 != gen: the lift does
    # NOT fire and the notice must stay held.
    loop_mod.note_run_stopped(conv, gen - 1)
    earlier = loop_mod.enqueue_message(conv, "earlier held notice",
                                       run_generation=gen - 1)
    assert loop_mod.hold_after_stop(conv, gen - 1) is True

    delivered: list = []
    monkeypatch.setattr(detached, "deliver_notices",
                        lambda cid, items, **kw: delivered.extend(items))

    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        # The fire's natural-completion end drain: the earlier Stop's
        # held notice must stay in the queue, NOT ride the hand-off.
        # Round 3: the drain carries the fire's claim-time origin -- the
        # earlier notice is stamped gen-1, so the generation match holds
        # it regardless of the origin.
        remaining = loop_mod._handoff_end_items(
            conv, workspace="", fire_after_release=True,
            hold_notices=True,
            hold_notices_origin=detached._generation_of(conv))
        assert remaining == [], remaining
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption",
                        lambda cid, *a, **k: None)

    [ev async for ev in loop_mod.run_agent(conv, "hi", "", scheduled=True)]

    # The earlier notice is STILL queued (stamps kept) and was never
    # handed to the post-release continuation.
    assert loop_mod.queue_items(conv) == [earlier], loop_mod.queue_items(conv)
    assert delivered == [], delivered
    # The hold is untouched by the fire's claim (the lift did not fire:
    # the hold stamp is gen-1, the fire's generation is gen).
    assert loop_mod.hold_after_stop(conv, gen - 1) is True
    loop_mod._message_queues.pop(conv, None)
    loop_mod._stopped_generations.pop(conv, None)


@pytest.mark.asyncio
async def test_scheduled_fire_holds_its_own_completion_after_a_new_stop(
        monkeypatch):
    """#1421 review round 2 (coverage the bot asked for): a NEW hard Stop
    during the scheduled fire re-stamps the fire's generation; the fire's
    OWN queued completions (stamped with that generation) are held by the
    end drain instead of being delivered after the claim release."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(conv)
    gen = detached._generation_of(conv)

    # No earlier hold: the fire claims clean.
    loop_mod._stopped_generations.pop(conv, None)

    delivered: list = []
    monkeypatch.setattr(detached, "deliver_notices",
                        lambda cid, items, **kw: delivered.extend(items))

    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        # A hard Stop lands DURING the fire (the real stop path stamps
        # through note_run_stopped with the current generation).
        loop_mod.note_run_stopped(conv, gen)
        # The fire's own completion queued after the stop must stay held.
        own = loop_mod.enqueue_message(conv, "fire's own completion",
                                       run_generation=gen)
        remaining = loop_mod._handoff_end_items(
            conv, workspace="", fire_after_release=True,
            hold_notices=True)
        assert remaining == [], remaining
        assert loop_mod.queue_items(conv) == [own], loop_mod.queue_items(conv)
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption",
                        lambda cid, *a, **k: None)

    [ev async for ev in loop_mod.run_agent(conv, "hi", "", scheduled=True)]

    assert delivered == [], delivered
    assert loop_mod.hold_after_stop(conv, gen) is True
    loop_mod._message_queues.pop(conv, None)
    loop_mod._stopped_generations.pop(conv, None)


@pytest.mark.asyncio
async def test_boundary_drain_holds_the_earlier_stops_notice(monkeypatch):
    """#1421 review round 2: the continuation's BOUNDARY drain (step
    injections) holds the earlier Stop's queued notice too -- it is put
    back instead of being persisted into the continuation's transcript."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(conv)
    gen = detached._generation_of(conv)

    loop_mod.note_run_stopped(conv, gen - 1)
    earlier = loop_mod.enqueue_message(conv, "earlier held notice",
                                       run_generation=gen - 1)
    plain = loop_mod.enqueue_message(conv, "plain user text")

    persisted: list = []

    async def _fake_add(cid, role, text, **kw):
        persisted.append(text)

    monkeypatch.setattr(loop_mod, "add_message", _fake_add)

    items = await loop_mod._take_injections(conv, held_stop=True)

    assert [it["text"] for it in items] == ["plain user text"], items
    assert persisted == ["plain user text"], persisted
    assert loop_mod.queue_items(conv) == [earlier], loop_mod.queue_items(conv)
    loop_mod._message_queues.pop(conv, None)
    loop_mod._stopped_generations.pop(conv, None)


@pytest.mark.asyncio
async def test_scheduled_fire_separates_same_generation_notices(monkeypatch):
    """#1421 review round 3 (the coverage the bot asked for): an earlier
    held notice AND the fire's OWN completion both stamped with the SAME
    generation ``g``, without advancing the generation. The
    generation-keyed hold alone cannot tell them apart; the continuation's
    origin stamp does. The earlier notice must stay held through the
    fire's end drain, the fire's own completion must ride the
    post-release flush, and a NEW Stop during a continuation must hold
    the fire's completions too."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(conv)
    gen = detached._generation_of(conv)

    # An earlier run at the SAME generation g ended in a hard Stop; its
    # queued notice (queued BEFORE the fire claims, so it carries no
    # origin) is held. The fire keeps the generation (#1421), so the
    # fire's completions will carry the SAME stamp g.
    loop_mod.note_run_stopped(conv, gen)
    earlier = loop_mod.enqueue_message(conv, "earlier held notice",
                                       run_generation=gen)
    assert earlier.get("origin") is None, earlier

    flushed: list = []
    monkeypatch.setattr(loop_mod, "_flush_pending_notices",
                        lambda cid, **kw: flushed.extend(
                            loop_mod._pending_notices.pop(cid, None) or []))
    delivered: list = []
    monkeypatch.setattr(detached, "deliver_notices",
                        lambda cid, items, **kw: delivered.extend(items))

    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        # The fire's OWN spawn completion lands mid-run, stamped g: the
        # auto-origin marker (the fire claimed g as its continuation
        # origin) tags it as the fire's own. The earlier notice carries
        # no origin: it belongs to the stopped run.
        own = loop_mod.enqueue_message(conv, "fire's own completion",
                                       run_generation=gen)
        assert own.get("origin") == gen, own
        assert earlier.get("origin") is None, earlier
        # The fire's natural-completion end drain: the fire's own
        # completion rides the pending-notices hold; the earlier notice
        # stays in the queue.
        remaining = loop_mod._handoff_end_items(
            conv, workspace="", fire_after_release=True,
            hold_notices=True, hold_notices_origin=gen)
        assert remaining == [], remaining
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption",
                        lambda cid, *a, **k: None)

    [ev async for ev in loop_mod.run_agent(conv, "hi", "", scheduled=True)]

    # The earlier notice is STILL queued; the fire's own completion left
    # the queue and rode the post-release flush (the run ended naturally:
    # no Stop hold sits on the fire's generation, so the flush runs).
    assert loop_mod.queue_items(conv) == [earlier], loop_mod.queue_items(conv)
    assert [it["text"] for it in flushed] == ["fire's own completion"], flushed
    assert delivered == [], delivered

    # A NEW hard Stop during a continuation re-stamps the generation and
    # kills the origin marker: the continuation's OWN same-generation
    # completions are now held like any other notice (nothing auto-fires
    # after Stop).
    loop_mod.note_run_stopped(conv, gen)
    assert conv not in loop_mod._continuation_origins
    later = loop_mod.enqueue_message(conv, "held by a new stop",
                                     run_generation=gen)
    assert later.get("origin") is None, later
    items = await loop_mod._take_injections(conv, held_stop=True,
                                            held_stop_origin=gen)
    assert items == [], items
    assert loop_mod.queue_items(conv) == [earlier, later]
    loop_mod._message_queues.pop(conv, None)
    loop_mod._stopped_generations.pop(conv, None)


@pytest.mark.asyncio
async def test_rescue_delivers_after_scheduled_fire_lifts_the_hold(monkeypatch):
    """#1421 review round 3 (the bot's rescue-path coverage): an earlier
    run's hard-Stop hold is lifted by a scheduled fire's claim-time lift
    (loop.py's hold_after_stop + pop -- the fire is a continuation that
    does NOT advance the generation). After the fire releases, the
    rescue sees no hold and delivers the earlier notice. This is correct
    by design: the scheduled fire is a new run that claims the row; the
    hold is a temporary finalization-window guard, not a permanent block.
    The generation stays the same (the fire is a continuation), so the
    rescue's _deliver generation recheck passes and the notice fires."""
    from backend.agent import loop as loop_mod

    fired: list = []
    running = {"on": True}

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield "{}"

    async def _fake_get_conversation(cid):
        return {"workspace": ""}

    import backend.db.database as db_mod

    monkeypatch.setattr(db_mod, "get_conversation", _fake_get_conversation)
    import backend.main as main_mod

    monkeypatch.setattr(
        main_mod, "_resolve_turn_scope", lambda conv: ("", None, ""),
    )
    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running",
                        lambda cid: running["on"])
    monkeypatch.setattr(loop_mod, "enqueue_message",
                        lambda cid, text, **kw: {"id": 61, "text": text})
    monkeypatch.setattr(detached, "_RESCUE_POLL_SECONDS", 0.01)

    detached.note_run_started(7)
    gen = detached._generation_of(7)
    # The earlier run hard-Stopped: its generation is marked, the hold
    # is active. The notice is queued (the spawn completed before the
    # Stop, or during the finalization window).
    loop_mod.note_run_stopped(7, gen)
    loop_mod._message_queues[7] = [{"id": 61, "text": "earlier notice"}]

    # Queue while busy, go idle before the polls: with the hold up the
    # rescue stays quiet (the hold is the only thing left).
    outcome = await detached._deliver(7, "earlier notice", gen)
    assert outcome == "queued"
    running["on"] = False  # idle: the hold is active, the rescue must hold
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    assert fired == [], "the hold must keep the notice queued while active"
    assert loop_mod.queue_items(7), "the hold must KEEP the notice queued"

    # A scheduled fire (continuation) claims: the claim-time lift pops
    # the hold WITHOUT advancing the generation (the fire is a
    # continuation -- #1421's whole point). This is the lift at
    # loop.py's hold_after_stop + _stopped_generations.pop site.
    assert loop_mod.hold_after_stop(7, gen), "premise: the hold is active"
    loop_mod._stopped_generations.pop(7, None)
    assert not loop_mod.hold_after_stop(7, gen), "the hold is lifted"
    # The generation is UNCHANGED (the fire is a continuation).
    assert detached._generation_of(7) == gen, (
        "the fire's claim must NOT advance the generation (#1421)")

    # The fire runs and finishes. Now the rescue can poll: the hold is
    # gone, the generation is unchanged, the notice is still queued.
    running["on"] = True  # fire is running (rescue waits)
    loop_mod._message_queues[7] = [{"id": 61, "text": "earlier notice"}]
    await detached._deliver(7, "earlier notice", gen)
    running["on"] = False  # fire released: the rescue can deliver
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    assert fired == ["earlier notice"], (
        "after the fire's claim-time lift, the rescue must deliver the "
        "earlier notice (the hold is gone, the generation is unchanged)")
    assert loop_mod.queue_items(7) == [], (
        "the rescue claimed the notice out of the queue")
    loop_mod._message_queues.pop(7, None)
    loop_mod._stopped_generations.pop(7, None)


@pytest.mark.asyncio
async def test_tool_boundary_drain_rides_completion_queued_before_stop():
    """#1421 review round 3 (the bot's tool-boundary-drain coverage): a
    fire's spawn completion is queued BEFORE a Stop during a tool call.
    At queue time, no Stop hold exists, so the completion's origin is
    auto-stamped (the continuation's own). The tool-boundary drain runs
    BEFORE the Stop is recorded (the drain at loop.py's tool-boundary
    site runs before the stopped-exit path's note_run_stopped). The
    completion rides the drain (persisted) because its origin matches
    the continuation's origin. This is correct: the completion was
    queued legitimately (no hold at queue time), and the drain is a
    natural boundary. The Stop lands after, but the completion is
    already in the transcript -- it was never 'auto-fired after Stop',
    it was queued before the Stop and drained at a legitimate boundary."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(conv)
    gen = detached._generation_of(conv)
    # Simulate the fire's claim-time continuation-origin marker (the
    # real run_agent sets this at claim; the test drives the drain
    # guards directly, so the marker is set here).
    loop_mod._note_continuation_origin(conv)

    # The fire (continuation) is running. Its spawn's completion is
    # queued BEFORE any Stop: the origin is auto-stamped (the
    # continuation's origin marker is set, no hold exists).
    own = loop_mod.enqueue_message(conv, "fire's spawn completion",
                                   run_generation=gen)
    assert own.get("origin") == gen, (
        f"the completion must be auto-stamped with the continuation's "
        f"origin (no hold at queue time), got {own}")
    assert loop_mod.queue_items(conv) == [own], loop_mod.queue_items(conv)

    # The tool-boundary drain runs BEFORE note_run_stopped (the drain
    # at the tool boundary runs before the stopped-exit path records
    # the Stop). No hold exists at drain time: held_stop=True (the
    # continuation's posture) but _stopped_generations is empty.
    items = await loop_mod._take_injections(conv, held_stop=True,
                                            held_stop_origin=gen)
    assert items == [own], (
        f"the completion must ride the drain (origin matches, no hold "
        f"at drain time), got {items}")
    assert loop_mod.queue_items(conv) == [], (
        "the drain claimed the completion out of the queue")

    # NOW the Stop is recorded (note_run_stopped). The completion is
    # already persisted (it rode the drain). A LATER same-generation
    # notice (queued AFTER the Stop) is held like any other.
    loop_mod.note_run_stopped(conv, gen)
    later = loop_mod.enqueue_message(conv, "held by a new stop",
                                     run_generation=gen)
    assert later.get("origin") is None, later
    items2 = await loop_mod._take_injections(conv, held_stop=True,
                                             held_stop_origin=gen)
    assert items2 == [], (
        f"a notice queued AFTER the Stop must be held, got {items2}")
    assert loop_mod.queue_items(conv) == [later], loop_mod.queue_items(conv)

    loop_mod._message_queues.pop(conv, None)
    loop_mod._stopped_generations.pop(conv, None)
    loop_mod._continuation_origins.pop(conv, None)
# ------------------------------------------------------ unattended stamp (#1441)

@pytest.mark.asyncio
async def test_scheduled_spawn_records_the_unattended_stamp(monkeypatch):
    """#1441: a spawn made BY a scheduled fire records the unattended
    stamp on its registry row (the dispatch funnel carries the posture),
    so the watcher's notice for it carries the stamp too."""
    from backend.agent import loop as loop_mod

    cid = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(cid)
    gen = detached._generation_of(cid)

    result = await detached.spawn_detached(
        ".", command=f"{sys.executable} -c \"import time; time.sleep(30)\"",
        log_path="detached-1441-spawn.log",
        conversation_id=cid, scheduled=True,
    )
    assert result.get("pid"), result
    pid = int(result["pid"])
    try:
        entry = detached._recorded(pid)
        assert entry is not None
        assert entry["unattended_stamp"] is True, (
            "scheduled spawn's registry row lost the unattended stamp")
        assert entry["run_generation"] == gen
    finally:
        # PR review (minor): kill the SPAWNED child by its pid. The
        # detached ``sleep 30`` outlives the tool call by design, and
        # spawn_detached does not return a Popen handle -- without this
        # the child keeps running after the test returns.
        try:
            import psutil

            psutil.Process(pid).kill()
        except Exception:
            pass
        with detached._lock:
            detached._REGISTRY.pop(pid, None)


@pytest.mark.asyncio
async def test_execute_with_progress_forwards_the_scheduled_posture(monkeypatch):
    """#1441 (PR review, tools.py:4020 finding): the REAL dispatch path
    reaches execute_tool only through ``_execute_with_progress``. The
    scheduled posture must ride that path for SCHEDULED_TOOLS too --
    otherwise a spawn made BY a scheduled fire records the interactive
    posture on its registry row and its completion notice launders into
    a later fire's drain (the direct ``spawn_detached`` call the stamp
    test above makes never exercises this path)."""
    from backend.agent import loop as loop_mod

    seen: dict = {}

    async def _fake_execute_tool(name, arguments, workspace, **kw):
        seen["kw"] = kw
        return {"ok": True}

    monkeypatch.setattr(loop_mod, "execute_tool", _fake_execute_tool)

    box: dict = {}
    async for _ in loop_mod._execute_with_progress(
        "spawn_detached", {}, ".", "tc1", box,
        conversation_id=7, scheduled=True,
    ):
        pass
    assert seen["kw"].get("scheduled") is True, seen

    # Control: an interactive run forwards False (the default posture).
    seen.clear()
    box = {}
    async for _ in loop_mod._execute_with_progress(
        "spawn_detached", {}, ".", "tc2", box,
        conversation_id=7, scheduled=False,
    ):
        pass
    assert seen["kw"].get("scheduled") is False, seen


@pytest.mark.asyncio
async def test_scheduled_drain_refuses_an_unattended_notice(monkeypatch):
    """#1441 AC1: a notice that carries the unattended stamp is NOT
    persisted as model input by a LATER scheduled fire's boundary drain.
    The generation filter alone cannot hold it (the fire keeps the
    generation under the #1421 exemption), so the stamp is the filter."""
    from backend.agent import loop as loop_mod

    cid = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(cid)
    gen = detached._generation_of(cid)

    # An unattended-spawn's notice, queued while a turn runs (the busy
    # path) -- the stamp rides the queue item.
    loop_mod.enqueue_message(cid, "<task-notification>unattended</task-notification>",
                             run_generation=gen, unattended_stamp=True)

    # A scheduled fire's boundary drain: the notice is refused...
    items = loop_mod._drain_queue(cid, scheduled=True)
    assert items == [], "scheduled drain persisted an unattended notice"
    # ...and the notice is RE-QUEUED (stamp kept) for the next
    # interactive/wake consumer -- the drain must not lose it.
    held = loop_mod.queue_items(cid)
    assert len(held) == 1 and held[0]["unattended_stamp"] is True, held
    assert held[0]["text"] == "<task-notification>unattended</task-notification>"

    # An interactive drain (scheduled=False) persists it: the user is owed
    # the completion.
    items = loop_mod._drain_queue(cid, scheduled=False)
    assert len(items) == 1 and items[0]["unattended_stamp"] is True


@pytest.mark.asyncio
async def test_interactive_drain_still_persists_an_unattended_notice():
    """#1441 AC2/AC3 control: an interactive drain (scheduled=False) is
    unchanged -- the notice rides into the interactive turn (the user's
    own chat sees the completion), and a plain user message (no stamp, no
    generation) is untouched by either posture."""
    from backend.agent import loop as loop_mod

    cid = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(cid)
    gen = detached._generation_of(cid)

    loop_mod.enqueue_message(cid, "<task-notification>unattended</task-notification>",
                             run_generation=gen, unattended_stamp=True)
    loop_mod.enqueue_message(cid, "the user's own queued message")

    items = loop_mod._drain_queue(cid, scheduled=False)
    assert len(items) == 2, items
    texts = [it["text"] for it in items]
    assert "<task-notification>unattended</task-notification>" in texts
    assert "the user's own queued message" in texts


@pytest.mark.asyncio
async def test_scheduled_followup_turn_refuses_unattended_notices(monkeypatch):
    """#1441 AC1 (fire-side twin): a scheduled fire's notice-delivery
    follow-up never persists ANOTHER unattended run's notice as its
    model input -- the items are re-queued (stamp kept) for the next
    interactive/wake consumer instead of vanishing."""
    from backend.agent import loop as loop_mod

    cid = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(cid)
    gen = detached._generation_of(cid)

    fired: list = []

    async def _fake_run_agent(cid_, text, workspace, **kw):
        fired.append((cid_, text, kw))
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)

    items = [{"id": 1, "text": "<task-notification>unattended</task-notification>",
              "run_generation": gen, "unattended_stamp": True}]
    await detached._followup_turn(cid, items, workspace=".", model="m",
                                  effort=None, subagent_scope="",
                                  scheduled=True)
    assert fired == [], "scheduled follow-up fired with an unattended notice"
    # The notice is re-queued (stamp kept) -- never lost.
    held = loop_mod.queue_items(cid)
    assert len(held) == 1 and held[0]["unattended_stamp"] is True, held

    # Control: an interactive follow-up (scheduled=False) fires it. The
    # fire is scheduled as a TASK (asyncio.create_task inside
    # _followup_turn): yield the loop until the fake run_agent records
    # the fire.
    fired.clear()
    loop_mod._message_queues.pop(cid, None)  # drop the re-queued notice
    await detached._followup_turn(cid, items, workspace=".", model="m",
                                  effort=None, subagent_scope="",
                                  scheduled=False)
    for _ in range(50):
        if fired:
            break
        await asyncio.sleep(0.02)
    assert len(fired) == 1, fired
    assert fired[0][1] == "<task-notification>unattended</task-notification>"


# ---------------------------------------------------------------------------
# #1441 grill rulings (owner, 2026-12-28): Q1 custody scoping, Q2 rescue
# re-arm, Q3 tape identity, Q6 plain-item refusal.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_scheduled_continuation_does_not_retire_handoff_custody(
        monkeypatch):
    """#1441 grill ruling Q1 (CodeRabbit's major finding): a scheduled
    notice-continuation (no reserved tape buffer) is NOT a new user-facing
    claim -- it must not retire the client's retained handoff batch. Only
    a run that RESERVED its own tape buffer before claiming (the real
    scheduled fire) retires it."""
    from backend.agent import loop as loop_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    loop_mod.retain_handoff_items(conv, [{"id": 7, "text": "user batch"}])

    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption",
                        lambda cid, *a, **k: None)

    # A scheduled continuation: scheduled=True, tape_reserved=None (the
    # notice-delivery follow-up shape).
    [ev async for ev in loop_mod.run_agent(conv, "notice", "",
                                           scheduled=True)]

    assert loop_mod.handoff_custody_snapshot(conv) == [
        {"id": 7, "text": "user batch"}], "continuation retired custody"


@pytest.mark.asyncio
async def test_scheduled_fire_with_reserved_tape_still_retires_custody(
        monkeypatch):
    """#1441 grill ruling Q1 (control): the REAL scheduled fire -- the run
    that reserved its tape buffer before claiming -- keeps retiring the
    stale handoff batch (the #1421 review behavior is preserved)."""
    from backend.agent import loop as loop_mod
    from backend.agent import scheduler as scheduler_mod

    conv = await create_conversation("agent chat", chat_type="agent")
    loop_mod.retain_handoff_items(conv, [{"id": 8, "text": "old batch"}])

    async def _fake_claim(cid):
        return True

    async def _fake_claimed(*a, **k):
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(loop_mod, "_try_begin_run_excluding_remote_lease",
                        _fake_claim)
    monkeypatch.setattr(loop_mod, "register_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "unregister_run_loop", lambda cid: None)
    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    monkeypatch.setattr(loop_mod, "_drain_in_flight", lambda cid: [])
    monkeypatch.setattr(loop_mod, "_persist_interruption",
                        lambda cid, *a, **k: None)

    own_buf = {"seq": 0, "running": True, "events": [], "owner": "scheduled"}
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers[conv] = own_buf
    try:
        [ev async for ev in loop_mod.run_agent(conv, "hi", "",
                                               scheduled=True,
                                               tape_reserved=own_buf)]
    finally:
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers.pop(conv, None)

    assert loop_mod.handoff_custody_snapshot(conv) == []


def test_rearm_gives_a_fire_only_its_reserved_buffer():
    """#1441 grill ruling Q3: rearm_interactive_tape returns a scheduled
    caller's RESERVED buffer only. A live buffer the caller never stamped
    (a refused fire's unsettled stamp) is never adopted -- the caller arms
    a fresh buffer instead, continuing the sequence."""
    from backend.agent import scheduler as scheduler_mod

    conv = 991441
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers.pop(conv, None)
    try:
        # A competing fire's live buffer, unsettled.
        rival = {"seq": 3, "running": True, "events": [],
                 "owner": "scheduled"}
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers[conv] = rival

        # Our fire reserved its OWN buffer before claiming -- the map now
        # holds the rival's (it re-stamped over ours), so the identity
        # check must refuse to adopt the rival.
        mine = {"seq": 3, "running": True, "events": [],
                "owner": "scheduled"}
        armed = scheduler_mod.rearm_interactive_tape(
            conv, scheduled=True, reserved=mine)
        assert armed is not rival
        assert armed["seq"] == 3  # sequence continues, no gap
        with scheduler_mod._tape_lock:
            assert scheduler_mod._tape_buffers[conv] is armed

        # Control: a fire whose reserved buffer IS the live map buffer gets
        # it back (the normal successful-fire path).
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers[conv] = mine
        armed2 = scheduler_mod.rearm_interactive_tape(
            conv, scheduled=True, reserved=mine)
        assert armed2 is mine
    finally:
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers.pop(conv, None)


def test_rearm_without_reserved_never_adopts_a_live_buffer():
    """#1441 grill ruling Q3 (continuation shape): a scheduled caller with
    NO reserved buffer (the notice-delivery follow-up) never adopts a live
    buffer -- it may belong to a refused fire that has not settled yet. A
    fresh buffer is armed instead."""
    from backend.agent import scheduler as scheduler_mod

    conv = 991442
    with scheduler_mod._tape_lock:
        scheduler_mod._tape_buffers.pop(conv, None)
    try:
        rival = {"seq": 5, "running": True, "events": [],
                 "owner": "scheduled"}
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers[conv] = rival

        armed = scheduler_mod.rearm_interactive_tape(
            conv, scheduled=True, reserved=None)
        assert armed is not rival
        assert armed["seq"] == 5
        # The rival is untouched (still live in the map? No -- the fresh
        # buffer replaced it, but the rival object itself was never
        # settled by the continuation: it stays as the caller's snapshot
        # problem, not ours. The key point: we did not APPEND into it.)
        with scheduler_mod._tape_lock:
            assert scheduler_mod._tape_buffers[conv] is armed
    finally:
        with scheduler_mod._tape_lock:
            scheduler_mod._tape_buffers.pop(conv, None)


@pytest.mark.asyncio
async def test_scheduled_boundary_drain_refuses_plain_user_messages(
        monkeypatch):
    """#1441 grill ruling Q6: one clean rule -- an unattended run never
    consumes user-authored text as model input. A scheduled boundary drain
    with plain_unattended re-queues PLAIN user messages for the next
    interactive consumer instead of persisting them. The end-drain path
    (_handoff_end_items) does not set the flag: its plain items ride the
    client hand-off."""
    from backend.agent import loop as loop_mod

    cid = await create_conversation("agent chat", chat_type="agent")
    loop_mod.enqueue_message(cid, "the user's own queued message")

    # Scheduled boundary drain: the plain message is refused...
    items = loop_mod._drain_queue(cid, scheduled=True, plain_unattended=True)
    assert items == [], "scheduled boundary drain consumed user text"
    # ...and re-queued for the next interactive consumer (id kept).
    held = loop_mod.queue_items(cid)
    assert len(held) == 1
    assert held[0]["text"] == "the user's own queued message"

    # Control: an interactive drain persists it.
    items = loop_mod._drain_queue(cid, scheduled=False)
    assert len(items) == 1

    # Control 2: a scheduled drain WITHOUT plain_unattended (the
    # end-drain shape) leaves plain items to the caller's hand-off.
    loop_mod.enqueue_message(cid, "end-drain batch")
    items = loop_mod._drain_queue(cid, scheduled=True)
    assert len(items) == 1
    assert items[0]["text"] == "end-drain batch"


@pytest.mark.asyncio
async def test_requeued_unattended_notice_rearms_the_rescue(monkeypatch):
    """#1441 grill ruling Q2: a re-queued UNATTENDED notice re-arms the
    rescue window. Without it, a notice re-queued by a busy drain and
    again by the run-end follow-up outlives the original rescue window
    and a later interactive run drops it as stale -- the user never learns
    the process finished."""
    from backend.agent import loop as loop_mod

    cid = await create_conversation("agent chat", chat_type="agent")
    detached.note_run_started(cid)
    gen = detached._generation_of(cid)

    armed: list = []

    def _fake_schedule(conversation_id, item_id, text, run_generation,
                       unattended_stamp=False):
        armed.append((conversation_id, item_id, text, run_generation,
                      unattended_stamp))

    monkeypatch.setattr(detached, "_schedule_queue_rescue", _fake_schedule)

    item = {"id": 42, "text": "<task-notification>done</task-notification>",
            "run_generation": gen, "unattended_stamp": True}
    detached._requeue_items(cid, [item])

    assert armed == [(cid, 42,
                      "<task-notification>done</task-notification>", gen,
                      True)], armed
    # The re-queued item keeps its stable id.
    held = loop_mod.queue_items(cid)
    assert len(held) == 1 and held[0]["id"] == 42

    # Control: a PLAIN item's re-queue does NOT arm a rescue.
    armed.clear()
    loop_mod._message_queues.pop(cid, None)
    detached._requeue_items(cid, [{"id": 43, "text": "plain user note"}])
    assert armed == []
