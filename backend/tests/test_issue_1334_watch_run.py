"""Run-end watches (issue #1334): watch_run.

A chat subscribes to another conversation's next run-end; when that run
settles (done / error / cancelled - ALL end states fire, the owner's
2026-12-30 ruling) the subscriber gets exactly one labeled notice: the
target's name, the end state, and a one-line status derived from the
target's final assistant message (ZERO extra model calls). The
subscription is a durable row (``run_watches``); the notice rides #1333's
delivery paths (queue at a step boundary for a live subscriber, the
detached follow-up turn for an idle one).

Covered acceptance criteria (the body's nine checkboxes):
- subscribe -> run end -> notice row -> boundary drain (protocol test);
- all end states fire; zero model calls in the watched conversation;
- the idle shortcut fires immediately and retires;
- replace-on-duplicate (one notice ever fires);
- cancel / expired never fire, expired is visible in the list;
- delete-either-side cascades (no notice for a deleted target);
- restart durability (the row survives; a run ending after a fresh
  process boots still fires the notice);
- the second protocol test drives subscribe -> restart -> run end ->
  follow-up-turn delivery.
"""

import asyncio
import json

import pytest

from backend.agent import detached, loop, tools, watch
from backend.db import database
from backend.db.database import (
    add_message,
    create_conversation,
    delete_conversation,
    get_messages,
    get_message_rows,
)

WS = "C:\\ws\\watch"


@pytest.fixture(autouse=True)
def _clean_watch_state(monkeypatch):
    """Fresh schema + empty queues per test. ``_migrated`` is cleared so
    the SCHEMA (with the run_watches table) applies to the shared test
    DB on the first open of each test - the same fresh-boot discipline
    test_fts5_search uses."""
    monkeypatch.setattr(database, "_migrated", set())
    loop._message_queues.clear()
    loop._stopped_generations.clear()
    watch._WATCH_RESCUE_POLLS = 0  # neuter the finalization-window rescue
    yield
    loop._message_queues.clear()
    loop._stopped_generations.clear()
    watch._WATCH_RESCUE_POLLS = 450


@pytest.fixture(autouse=True)
async def _drain_detached_fires():
    """Every test's leaves may include detached fire tasks (an idle
    subscriber's follow-up hand) - drain them inside this test's loop so
    no aiosqlite thread outlives it."""
    yield
    tasks = [t for t in detached._run_tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _mark_running(cid: int) -> None:
    """The subscriber/target looks live to the delivery branch."""
    loop._running_convs.add(cid)


@pytest.fixture(autouse=True)
def _clean_running_convs():
    """The running-claim set is process-lifetime state: every test starts
    from 'nothing is running' (the delivery branches read it)."""
    loop._running_convs.clear()
    yield
    loop._running_convs.clear()


# ------------------------------------------------------------- helpers

async def _watch(subscriber: int, target: str, **kw) -> dict:
    return await watch.watch_run(WS, target=target,
                                 conversation_id=subscriber, **kw)


async def _list(subscriber: int) -> dict:
    return await watch.watch_run(WS, conversation_id=subscriber)


def _notice_rows(rows: list[dict]) -> list[dict]:
    return [r for r in rows if isinstance(r.get("meta"), dict)
            and isinstance(r["meta"].get("watch_notice"), dict)]


# ------------------------------------------------- refusals + validation

@pytest.mark.asyncio
async def test_watch_refuses_self():
    a = await create_conversation("self-watch", workspace=WS)
    res = await _watch(a, "self-watch")
    assert "error" in res and "itself" in res["error"]


@pytest.mark.asyncio
async def test_watch_refuses_cross_workspace():
    a = await create_conversation("watcher", workspace=WS)
    b = await create_conversation("far-away", workspace="C:\\ws\\other")
    res = await _watch(a, "far-away")
    assert "error" in res and "workspace" in res["error"]


@pytest.mark.asyncio
async def test_watch_refuses_unknown_target():
    a = await create_conversation("watcher2", workspace=WS)
    res = await _watch(a, "no-such-chat")
    assert "error" in res and "unknown target" in res["error"]


@pytest.mark.asyncio
async def test_watch_refuses_bad_timeout():
    a = await create_conversation("watcher3", workspace=WS)
    b = await create_conversation("target-t", workspace=WS)
    res = await _watch(a, "target-t", timeout_hours=999)
    assert "error" in res and "timeout_hours" in res["error"]


# ------------------------------------------------- the idle shortcut

@pytest.mark.asyncio
async def test_idle_target_fires_immediately(monkeypatch):
    """Watching an already-idle conversation fires immediately with its
    last state and retires (the Claude Code shortcut)."""
    fires: list[tuple] = []
    orig = loop.run_agent

    def _fake_run_agent(conv_id, text, workspace, **kw):
        fires.append((conv_id, text, kw.get("user_meta")))

        async def _gen():
            yield {"type": "done"}

        return _gen()

    monkeypatch.setattr(loop, "run_agent", _fake_run_agent)
    a = await create_conversation("idle-watcher", workspace=WS)
    b = await create_conversation("idle-target", workspace=WS)
    await add_message(b, "assistant", "Release cut finished cleanly.")
    res = await _watch(a, "idle-target")
    assert res.get("fired_immediately") is True
    assert res["end_state"] == "done"
    tasks = [t for t in detached._run_tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    assert fires, "the follow-up turn must carry the notice"
    conv_id, text, meta = fires[0]
    assert conv_id == a
    assert "idle-target" in text and "done" in text
    assert isinstance(meta, dict) and "watch_notice" in meta
    # The row retired as fired - the watch is done, nothing waits.
    listing = await _list(a)
    assert listing["watches"][0]["state"] == "fired"


# ------------------------------------------------- queued delivery

@pytest.mark.asyncio
async def test_live_subscriber_queues_one_notice(monkeypatch):
    """A RUNNING subscriber gets one queue item; the boundary drain
    persists the labeled row and frames it (the protocol test's first
    half)."""
    a = await create_conversation("live-watcher", workspace=WS)
    b = await create_conversation("live-target", workspace=WS)
    _mark_running(a)
    _mark_running(b)  # the target's run is live: the watch waits
    res = await _watch(a, "live-target")
    assert res.get("watching") is True
    # The target's run ends: the settle claims the watch and queues the
    # notice at the RUNNING subscriber (its next step boundary).
    await watch.fire_watch_notices(b, "done", workspace=WS)
    items = loop.queue_items(a)
    assert len(items) == 1
    item = items[0]
    assert "live-target" in item["text"]
    assert item["watch_notice"]["target_name"] == "live-target"
    # The persisted shape: the drain's ONE builder stamps the meta.
    meta = watch.watch_notice_meta(b, "live-target", "done")
    assert meta["watch_notice"]["target_conv_id"] == b
    # The frame says system event, never owner instruction.
    framed = loop._injection_frame(item, steered=False)
    assert "watched run ended" in framed
    assert "not the owner's words" in framed
    # The wire event carries the stamp.
    ev = loop._injection_event(item, steered=False)
    assert ev["watch_notice"]["target_name"] == "live-target"


@pytest.mark.asyncio
async def test_idle_subscriber_gets_followup(monkeypatch):
    """An IDLE subscriber gets the detached follow-up turn carrying the
    notice (the proven #1333 path; no new transport)."""
    fires: list[tuple] = []
    orig = loop.run_agent

    def _fake_run_agent(conv_id, text, workspace, **kw):
        fires.append((conv_id, text, kw.get("user_meta")))

        async def _gen():
            yield {"type": "done"}

        return _gen()

    monkeypatch.setattr(loop, "run_agent", _fake_run_agent)
    a = await create_conversation("idle-sub", workspace=WS)
    b = await create_conversation("settling-target", workspace=WS)
    _mark_running(b)  # the target's run is live: the watch waits
    res = await _watch(a, "settling-target")
    assert res.get("watching") is True
    n = await watch.fire_watch_notices(b, "done", workspace=WS)
    assert n == 1
    tasks = [t for t in detached._run_tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    assert fires and fires[0][0] == a
    assert "settling-target" in fires[0][1]
    assert isinstance(fires[0][2], dict)
    assert "watch_notice" in fires[0][2]


@pytest.mark.asyncio
async def test_all_end_states_fire():
    """done, error and cancelled all fire (the owner's 2026-12-30
    ruling) - each carries its own state word in the notice."""
    a = await create_conversation("states-sub", workspace=WS)
    b = await create_conversation("states-target", workspace=WS)
    states = {"done": "finished", "error": "failed",
              "cancelled": "was stopped"}
    for state, word in states.items():
        c = await create_conversation(f"st-{state}", workspace=WS)
        _mark_running(a)
        # The target reads as LIVE: this test pins the SETTLE delivery,
        # not the subscribe-time idle shortcut.
        _mark_running(c)
        await _watch(a, f"st-{state}")
        loop._message_queues.clear()
        await watch.fire_watch_notices(c, state, workspace=WS)
        items = loop.queue_items(a)
        assert len(items) == 1, state
        assert word in items[0]["text"], state
        assert items[0]["watch_notice"]["end_state"] == state


# ------------------------------------------------- status derivation

@pytest.mark.asyncio
async def test_status_is_first_sentence_of_final_assistant_message():
    a = await create_conversation("status-sub", workspace=WS)
    b = await create_conversation("status-target", workspace=WS)
    await add_message(b, "assistant",
                      "Refactored the payment service. Three files "
                      "changed. All tests pass.")
    _mark_running(a)
    # The target reads as LIVE: this test pins the SETTLE delivery, not
    # the subscribe-time idle shortcut.
    _mark_running(b)
    await _watch(a, "status-target")
    loop._message_queues.clear()
    await watch.fire_watch_notices(b, "done", workspace=WS)
    items = loop.queue_items(a)
    assert items[0]["text"] == (
        "Watch: chat 'status-target' finished (done) - "
        "Refactored the payment service.")


@pytest.mark.asyncio
async def test_status_falls_back_to_end_state(monkeypatch):
    """No assistant message: the notice still fires with the end-state
    word (a missing message never blocks the notice)."""
    a = await create_conversation("fallback-sub", workspace=WS)
    b = await create_conversation("fallback-target", workspace=WS)
    _mark_running(a)
    # The target reads as LIVE: this test pins the SETTLE delivery, not
    # the subscribe-time idle shortcut.
    _mark_running(b)
    await _watch(a, "fallback-target")
    loop._message_queues.clear()
    monkeypatch.setattr(watch, "_target_last_assistant_status",
                        _empty_status)
    await watch.fire_watch_notices(b, "error", workspace=WS)
    items = loop.queue_items(a)
    assert items[0]["text"].endswith("(error) - error")


async def _empty_status(target_id: int, since_id: int | None = None) -> str:
    return ""


@pytest.mark.asyncio
async def test_notice_costs_zero_model_calls(monkeypatch):
    """The watched conversation makes NO extra model calls to produce the
    status: the fire path reads persisted rows only."""
    calls: list = []
    import backend.agent.model_client as mc

    async def _boom(messages, tools=None, stream=False, **kw):
        calls.append(1)
        raise AssertionError("the watched conversation must not call the model")

    monkeypatch.setattr(mc, "chat", _boom)
    a = await create_conversation("zero-sub", workspace=WS)
    b = await create_conversation("zero-target", workspace=WS)
    await add_message(b, "assistant", "Done and dusted.")
    _mark_running(a)
    # The target reads as LIVE: a settle-time test pins the WAIT path,
    # not the subscribe-time idle shortcut (which fires immediately).
    _mark_running(b)
    await _watch(a, "zero-target")
    loop._message_queues.clear()
    await watch.fire_watch_notices(b, "done", workspace=WS)
    items = loop.queue_items(a)
    assert items[0]["watch_notice"]["end_state"] == "done"
    assert not calls


# ------------------------------------------------- replace + cancel

@pytest.mark.asyncio
async def test_second_watch_replaces_first_one_fires():
    """A second watch on the same pair REPLACES the first; only ONE
    notice ever fires."""
    a = await create_conversation("replace-sub", workspace=WS)
    b = await create_conversation("replace-target", workspace=WS)
    _mark_running(a)
    # #1334 review (CodeRabbit): the TARGET must read as live - an idle
    # target takes the immediate-fire shortcut (the row retires as
    # 'fired'), which is not the active-row replace this test pins.
    _mark_running(b)
    await _watch(a, "replace-target")
    await _watch(a, "replace-target", timeout_hours=2)
    listing = await _list(a)
    assert listing["count"] == 1
    assert listing["watches"][0]["state"] == "active"
    n = await watch.fire_watch_notices(b, "done", workspace=WS)
    assert n == 1
    assert len(loop.queue_items(a)) == 1


@pytest.mark.asyncio
async def test_cancel_never_fires():
    a = await create_conversation("cancel-sub", workspace=WS)
    b = await create_conversation("cancel-target", workspace=WS)
    _mark_running(a)
    _mark_running(b)
    await _watch(a, "cancel-target")
    res = await watch.watch_run(WS, target="cancel-target", cancel=True,
                                conversation_id=a)
    assert res.get("cancelled") is True
    listing = await _list(a)
    assert listing["watches"][0]["state"] == "cancelled"
    n = await watch.fire_watch_notices(b, "done", workspace=WS)
    assert n == 0
    assert not loop.queue_items(a)


@pytest.mark.asyncio
async def test_cancel_without_watch_errors():
    a = await create_conversation("cancel-noop", workspace=WS)
    b = await create_conversation("cancel-noop-target", workspace=WS)
    res = await watch.watch_run(WS, target="cancel-noop-target",
                                cancel=True, conversation_id=a)
    assert "error" in res and "no active watch" in res["error"]


@pytest.mark.asyncio
async def test_expired_never_fires_and_lists_as_expired():
    a = await create_conversation("expire-sub", workspace=WS)
    b = await create_conversation("expire-target", workspace=WS)
    _mark_running(a)
    _mark_running(b)
    await _watch(a, "expire-target", timeout_hours=0.000001)
    await asyncio.sleep(0.05)
    n = await watch.fire_watch_notices(b, "done", workspace=WS)
    assert n == 0
    assert not loop.queue_items(a)
    listing = await _list(a)
    assert listing["watches"][0]["state"] == "expired"


# ------------------------------------------------- delete cascade

@pytest.mark.asyncio
async def test_delete_target_cascades_watch():
    a = await create_conversation("cascade-sub", workspace=WS)
    b = await create_conversation("cascade-target", workspace=WS)
    _mark_running(a)
    _mark_running(b)
    await _watch(a, "cascade-target")
    await delete_conversation(b)
    listing = await _list(a)
    assert listing["count"] == 0
    # A settle on the deleted target's id finds nothing (the row is gone).
    assert await watch.fire_watch_notices(b, "done", workspace=WS) == 0


@pytest.mark.asyncio
async def test_delete_subscriber_cascades_watch():
    a = await create_conversation("cascade-sub2", workspace=WS)
    b = await create_conversation("cascade-target2", workspace=WS)
    _mark_running(a)
    _mark_running(b)
    await _watch(a, "cascade-target2")
    await delete_conversation(a)
    # The watch row died by cascade with the subscriber: the settle
    # finds nothing to claim and no notice fires (never a delivery into
    # a deleted chat).
    assert await watch.fire_watch_notices(b, "done", workspace=WS) == 0
    assert not loop.queue_items(b)


# ------------------------------------------------- restart durability

@pytest.mark.asyncio
async def test_row_survives_restart_and_fires_after_fresh_boot(monkeypatch):
    """The subscription row is a plain table row: a fresh process (the
    _migrated set cleared = a fresh boot against the same DB) still
    claims it, and the run ending after the restart fires the notice
    through the follow-up path."""
    fires: list[tuple] = []
    orig = loop.run_agent

    def _fake_run_agent(conv_id, text, workspace, **kw):
        fires.append((conv_id, text, kw.get("user_meta")))

        async def _gen():
            yield {"type": "done"}

        return _gen()

    monkeypatch.setattr(loop, "run_agent", _fake_run_agent)
    a = await create_conversation("restart-sub", workspace=WS)
    b = await create_conversation("restart-target", workspace=WS)
    await add_message(b, "assistant", "Restart-safe run finished.")
    # The target's run is LIVE at subscribe time: the watch waits (no
    # idle shortcut). The run then ends AFTER the restart below.
    _mark_running(b)
    await _watch(a, "restart-target")
    loop._running_convs.discard(b)  # the run ended with the restart
    # --- the "restart": a fresh boot against the SAME database file.
    database._migrated.clear()
    loop._message_queues.clear()
    detached._convs.clear()
    # The row survived the restart.
    listing = await _list(a)
    assert listing["watches"][0]["state"] == "active"
    # The run ends after the restart: the settle claims the row and the
    # idle subscriber gets the follow-up-turn delivery.
    n = await watch.fire_watch_notices(b, "done", workspace=WS)
    assert n == 1
    tasks = [t for t in detached._run_tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    assert fires and fires[0][0] == a
    assert "restart-target" in fires[0][1]
    assert "Restart-safe run finished." in fires[0][1]


# ------------------------------------------------- protocol: boundary drain

@pytest.mark.asyncio
async def test_boundary_drain_persists_labeled_row():
    """The full protocol shape without a model: subscribe -> the notice
    is queued -> the subscriber's boundary drain (the same call the loop
    makes) persists ONE labeled user row with the watch meta, and the
    replay frame matches the live frame byte-identically."""
    a = await create_conversation("drain-sub", workspace=WS)
    b = await create_conversation("drain-target", workspace=WS)
    _mark_running(a)
    await _watch(a, "drain-target")
    await watch.fire_watch_notices(b, "done", workspace=WS)
    items = await loop._take_injections(a, steered=False)
    assert len(items) == 1
    rows = await get_messages(a)
    notices = _notice_rows(rows)
    assert len(notices) == 1
    row = notices[0]
    assert row["role"] == "user"
    assert loop.is_watch_notice_row(row)
    wn = loop.watch_notice_row_meta(row)
    assert wn["target_conv_id"] == b
    assert wn["end_state"] == "done"
    # The replay frame is the live frame (byte-identical shapes).
    from backend.agent.loop import _replay_rows
    replayed = _replay_rows([row])
    assert "watched run ended" in replayed[0]["content"]


@pytest.mark.asyncio
async def test_queued_notice_at_run_end_rides_the_server_split():
    """A watch notice queued at the subscriber's run end joins the
    server-side continuation split (never the client hand-off): the item
    is metadata, not the owner's words."""
    a = await create_conversation("handoff-sub", workspace=WS)
    b = await create_conversation("handoff-target", workspace=WS)
    _mark_running(a)
    _mark_running(b)
    await _watch(a, "handoff-target")
    fired = await watch.fire_watch_notices(b, "done", workspace=WS)
    assert fired == 1
    # The item is in the queue; the run-end split routes it server-side.
    items = loop.queue_items(a)
    assert items and items[0]["watch_notice"]
    loop._message_queues[a] = []
    batch = loop._server_batch_user_meta(items)
    assert isinstance(batch, dict)
    assert "watch_notice" in batch


# ------------------------------------------------- tool surface

@pytest.mark.asyncio
async def test_schema_offered_to_interactive_local_chats(monkeypatch):
    names = {s["function"]["name"]
             for s in tools.get_schemas(workspace=WS)}
    assert "watch_run" in names
    sched = {s["function"]["name"]
             for s in tools.get_schemas(workspace=WS, scheduled=True)}
    assert "watch_run" not in sched


@pytest.mark.asyncio
async def test_watch_run_list_via_tool_result():
    a = await create_conversation("list-sub", workspace=WS)
    b = await create_conversation("list-target", workspace=WS)
    _mark_running(b)
    await _watch(a, "list-target")
    res = await tools.execute_tool("watch_run", {}, WS,
                                   conversation_id=a)
    assert res.get("count") == 1
    assert res["watches"][0]["target_name"] == "list-target"
    assert res["watches"][0]["state"] == "active"


@pytest.mark.asyncio
async def test_watch_run_in_mutating_tools():
    """The access-mode classification: watch_run mutates state (a durable
    row), gated like a file write - and it never EXECUTES anything."""
    from backend.agent import tools as tools_mod
    assert "watch_run" in tools_mod._MUTATING_TOOLS
    assert "watch_run" not in tools_mod._READ_TOOLS
    assert "watch_run" not in tools_mod._SHELL_TOOLS


# --------------------------------------------- streaming dispatch path
# #1334 review (CodeRabbit, MAJOR, tools.py:5262): the REAL parent
# dispatch reaches execute_tool only through ``_execute_with_progress`` -
# create / list / cancel must work through it, not only through a direct
# execute_tool call (the #1462/#1333 twin: without the kwargs injection
# there, every real dispatch sent conversation_id=None and watch_run
# refused with "needs a calling conversation").

class _FakeStream:
    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


class _WatchToolClient:
    """Step 1 emits the three watch_run calls; step 2 answers."""

    def __init__(self, tool_args_list):
        self.calls = 0
        self.tool_args_list = tool_args_list

    async def chat(self, messages, tools=None, stream=False, **kw):
        self.calls += 1
        if self.calls == 1:
            calls = [{
                "id": f"w{i}",
                "type": "function",
                "function": {
                    "name": "watch_run",
                    "arguments": json.dumps(args),
                },
            } for i, args in enumerate(self.tool_args_list)]
            return _FakeStream(
                [{"type": "tool_calls", "tool_calls": calls},
                 {"type": "finish"}])
        return _FakeStream(
            [{"type": "content", "text": "done"}, {"type": "finish"}])


@pytest.fixture()
def patch_model(monkeypatch):
    import backend.agent.model_client as mc

    def _install(client):
        async def fake_chat(messages, tools=None, stream=False,
                            model="", effort=""):
            return await client.chat(messages, tools=tools, stream=stream)

        monkeypatch.setattr(mc, "chat", fake_chat)

    return _install


async def _collect(gen):
    out = []
    async for line in gen:
        out.append(json.loads(line))
    return out


@pytest.mark.asyncio
async def test_dispatch_watch_create_list_cancel_through_streaming(
        patch_model):
    """create -> list -> cancel through the streaming dispatch: each
    call carries the calling conversation (the injection
    _execute_with_progress must make), and the durable row lands in
    between."""
    import backend.agent.loop as loop_mod

    sub = await create_conversation("disp-sub", workspace=WS)
    tgt = await create_conversation("disp-target", workspace=WS)
    _mark_running(tgt)
    patch_model(_WatchToolClient([
        {"target": "disp-target"},
        {},
        {"target": "disp-target", "cancel": True},
    ]))
    events = await _collect(loop_mod.run_agent(sub, "go", WS))
    results = [e for e in events
               if e["type"] == "tool_result" and e["name"] == "watch_run"]
    assert len(results) == 3, results
    create, listing, cancel = (r["result"] for r in results)
    assert create.get("watching") is True, create
    assert listing.get("count") == 1, listing
    assert cancel.get("cancelled") is True, cancel


@pytest.mark.asyncio
async def test_watch_dispatch_injects_caller_and_posture(monkeypatch):
    """The kwargs contract of the dispatch injection, pinned directly:
    conversation_id AND scheduled ride _execute_with_progress for the
    watch tools (the #1441 scheduled-posture twin)."""
    from backend.agent import loop as loop_mod

    seen: dict = {}

    async def _fake_execute_tool(name, arguments, workspace, **kw):
        seen["kw"] = kw
        return {"ok": True}

    monkeypatch.setattr(loop_mod, "execute_tool", _fake_execute_tool)

    box: dict = {}
    async for _ in loop_mod._execute_with_progress(
        "watch_run", {}, ".", "tc1", box,
        conversation_id=7, scheduled=False,
    ):
        pass
    assert seen["kw"].get("conversation_id") == 7, seen
    assert seen["kw"].get("scheduled") is False, seen

    seen.clear()
    box = {}
    async for _ in loop_mod._execute_with_progress(
        "watch_run", {}, ".", "tc2", box,
        conversation_id=7, scheduled=True,
    ):
        pass
    assert seen["kw"].get("conversation_id") == 7, seen
    assert seen["kw"].get("scheduled") is True, seen


def test_watch_check_sits_outside_the_stop_hold_guard():
    """#1334 review (CodeRabbit, MAJOR, loop.py:5190) structural pin:
    the run-end watch check is dedented OUT of the Stop-hold guard - the
    guard body sits one indent level deeper than the check, so a
    re-indent back inside the guard fails here."""
    import inspect
    import textwrap

    from backend.agent import loop as loop_mod

    src = textwrap.dedent(inspect.getsource(loop_mod.run_agent))
    guard = "if not (_is_cont and _held_gen is not None"
    assert guard in src, "the Stop-hold guard shape changed"
    tail = src.split(guard, 1)[1]
    check_line = next((ln for ln in tail.splitlines()
                       if "fire_watch_notices(" in ln), None)
    assert check_line is not None, "no run-end watch check in run_agent"
    check_indent = len(check_line) - len(check_line.lstrip())
    guard_body_indent = next(
        (len(ln) - len(ln.lstrip()) for ln in tail.splitlines()[1:]
         if ln.strip()), None)
    assert guard_body_indent is not None
    assert check_indent < guard_body_indent, (
        "the watch check sits inside the Stop-hold guard again")


@pytest.mark.asyncio
async def test_stopped_run_still_fires_its_watches():
    """#1334 review (CodeRabbit, MAJOR, loop.py:5190) behavior twin: a
    hard-stopped run's settle still fires its watches with 'cancelled'
    (every end state fires); the hold only guards this run's OWN queued
    notices."""
    a = await create_conversation("stopped-sub", workspace=WS)
    b = await create_conversation("stopped-target", workspace=WS)
    _mark_running(a)
    _mark_running(b)
    await _watch(a, "stopped-target")
    loop.note_run_stopped(b, 0)  # the run hard-stops on generation 0
    n = await watch.fire_watch_notices(b, "cancelled", workspace=WS)
    assert n == 1
    items = loop.queue_items(a)
    assert items[0]["watch_notice"]["end_state"] == "cancelled"


@pytest.mark.asyncio
async def test_running_subscriber_idle_target_fires_immediately():
    """#1334 review (CodeRabbit, MAJOR, watch.py:397): a RUNNING
    subscriber watching an already-IDLE target still takes the
    immediate-fire path (the notice queues at its next boundary) - the
    idle decision reads the target's state only."""
    a = await create_conversation("rs-sub", workspace=WS)
    b = await create_conversation("rs-target", workspace=WS)
    await add_message(b, "assistant", "All done there.")
    _mark_running(a)  # the SUBSCRIBER runs; the target is idle
    res = await _watch(a, "rs-target")
    assert res.get("fired_immediately") is True, res
    items = loop.queue_items(a)
    assert items and items[0]["watch_notice"]["end_state"] == "done"
    listing = await _list(a)
    # The fired row retires the moment the notice is delivered.
    assert listing["watches"][0]["state"] == "fired"


def test_sub_agents_excluded():
    from backend.agent.subagents import _ALWAYS_EXCLUDED
    assert "watch_run" in _ALWAYS_EXCLUDED
# ------------------------------------- review round 2: bounded idle scan

@pytest.mark.asyncio
async def test_idle_shortcut_bounded_scan_never_reports_earlier_run(
        monkeypatch):
    """#1334 review round 2 (CodeRabbit, watch.py:453): the idle
    shortcut's status scan is bounded to the target's LAST RUN - the
    boundary is the max id of a non-assistant row (the failed run's
    trigger row). A target whose last run FAILED (its old success text
    sits BELOW the boundary) never reports that earlier text; the notice
    falls back to the end-state word."""
    fired: list[str] = []

    def _fake_run_agent(conv_id, text, workspace, **kw):
        fired.append(text)

        async def _gen():
            yield {"type": "done"}

        return _gen()

    monkeypatch.setattr(loop, "run_agent", _fake_run_agent)
    a = await create_conversation("bs-sub", workspace=WS)
    b = await create_conversation("bs-target", workspace=WS)
    # Run 1 succeeded with assistant text...
    await add_message(b, "user", "first ask")
    await add_message(b, "assistant", "Run one succeeded fully.")
    # ...run 2 failed: its trigger row (non-assistant) persists and no
    # assistant row follows - the boundary lands at the trigger row.
    await add_message(b, "system", "model error: the run never produced text")
    res = await _watch(a, "bs-target")
    assert res.get("fired_immediately") is True, res
    tasks = [t for t in detached._run_tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    assert fired, "the follow-up turn must carry the notice"
    assert "Run one succeeded" not in fired[-1]
    assert "Run one succeeded" not in fired[-1] and "(done)" in fired[-1]


@pytest.mark.asyncio
async def test_idle_shortcut_keeps_same_run_assistant_rows(monkeypatch):
    """The bounded window keeps this run's OWN rows: rows above the
    boundary still supply the status, so a bounded scan never leaks an
    EARLIER run's text while this run's assistant text remains readable."""
    captured: list[str] = []

    def _fake_run_agent(conv_id, text, workspace, **kw):
        captured.append(text)

        async def _gen():
            yield {"type": "done"}

        return _gen()

    monkeypatch.setattr(loop, "run_agent", _fake_run_agent)
    a = await create_conversation("ew-sub", workspace=WS)
    b = await create_conversation("ew-target", workspace=WS)
    # The target's last run: a trigger row, then its assistant text -
    # both at/above the boundary.
    await add_message(b, "user", "the ask")
    await add_message(b, "assistant", "The real status of this run.")
    res = await _watch(a, "ew-target")
    assert res.get("fired_immediately") is True, res
    tasks = [t for t in detached._run_tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    assert captured, "the follow-up turn must carry the notice"
    assert "The real status of this run." in captured[-1]


# ------------------------------------- review round 2: watch_rows split

@pytest.mark.asyncio
async def test_mixed_watch_batch_splits_per_target(monkeypatch):
    """#1334 review round 2 (CodeRabbit, loop.py:2621): a batch of watch
    notices from DIFFERENT targets never joins into one unlabeled row.
    _server_batch_user_meta flags the batch (watch_rows) and
    _followup_turn fires each notice as its OWN labeled follow-up."""
    from backend.agent import loop as loop_mod

    fired: list = []

    def _fake_run_agent(cid, text, *a, **k):
        fired.append((text, k.get("user_meta")))

        async def _gen():
            yield '{"type": "done"}'

        return _gen()

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: False)
    w1 = {"target_conversation_id": 101, "target_name": "alpha"}
    w2 = {"target_conversation_id": 202, "target_name": "beta"}
    items = [
        {"id": 1, "text": "notice one", "watch_notice": w1},
        {"id": 2, "text": "notice two", "watch_notice": w2},
    ]
    meta = loop._server_batch_user_meta(items)
    assert isinstance(meta, dict) and isinstance(meta.get("watch_rows"), list)
    await detached._followup_turn(
        7, items, workspace="", model="", effort=None, subagent_scope="",
        user_meta=meta,
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    # Two fires, each its own labeled row - never one joined row.
    assert len(fired) == 2, fired
    metas = [m for _, m in fired]
    names = {m["watch_notice"]["target_name"] for m in metas}
    assert names == {"alpha", "beta"}


@pytest.mark.asyncio
async def test_uniform_watch_batch_joins_one_labeled_row():
    """A batch of ONE watch's notices (same target) keeps the joined
    single-row shape: the watch identity rides one labeled row."""
    w = {"target_conversation_id": 101, "target_name": "alpha"}
    items = [
        {"id": 1, "text": "notice one", "watch_notice": w},
        {"id": 2, "text": "notice two", "watch_notice": w},
    ]
    assert loop._server_batch_user_meta(items) == {"watch_notice": w}


@pytest.mark.asyncio
async def test_watch_batch_beside_plain_item_splits(monkeypatch):
    """A watch notice beside a PLAIN item: the watch fires as its own
    labeled follow-up and the plain item rides one unlabeled follow-up
    (the peer_rows twin)."""
    from backend.agent import loop as loop_mod

    fired: list = []

    def _fake_run_agent(cid, text, *a, **k):
        fired.append((text, k.get("user_meta")))

        async def _gen():
            yield '{"type": "done"}'

        return _gen()

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: False)
    w = {"target_conversation_id": 101, "target_name": "alpha"}
    items = [
        {"id": 1, "text": "the plain item"},
        {"id": 2, "text": "the watch notice", "watch_notice": w},
    ]
    meta = loop._server_batch_user_meta(items)
    assert isinstance(meta, dict) and isinstance(meta.get("watch_rows"), list)
    await detached._followup_turn(
        7, items, workspace="", model="", effort=None, subagent_scope="",
        user_meta=meta,
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    assert len(fired) == 2, fired
    labeled = [m for _, m in fired if isinstance(m, dict)
               and "watch_notice" in m]
    plain = [m for _, m in fired if not (isinstance(m, dict)
                                         and "watch_notice" in m)]
    assert len(labeled) == 1 and len(plain) == 1


# ------------------------------------- review round 2: settled-state stamp

def _agent_pinned(chat_id: int, **kw) -> dict:
    """A minimal scheduled-agent row pinned to an existing chat."""
    import uuid

    fields = {
        "id": str(uuid.uuid4()),
        "workspace": WS,
        "name": "pinned-agent",
        "prompt": "do the thing",
        "schedule_type": "interval",
        "schedule_spec": '{"minutes": 30}',
        "approval_policy": "sandbox-only",
        "enabled": 1,
        "memory_enabled": 1,
        "conversation_id": chat_id,
    }
    fields.update(kw)
    return fields


@pytest.mark.asyncio
async def test_idle_shortcut_reads_settled_state_ordinary_chat():
    """#1334 review round 2 (CodeRabbit, watch.py:451): an ORDINARY chat
    has no agents row - last_status can never establish its last run
    state. The run wrapper's settle stamp (last_settled_state) is the
    source: a target whose last settled run ended 'error' reads error."""
    a = await create_conversation("ss-sub", workspace=WS)
    b = await create_conversation("ss-target", workspace=WS)
    await database.stamp_conversation_settled(b, "error")
    assert await watch._last_end_state(b) == "error"


@pytest.mark.asyncio
async def test_idle_shortcut_settled_state_wins_over_agent_status():
    """The stamp is the run wrapper's own record: when both the stamp and
    an agents-row last_status exist, the stamp wins (it is the exact end
    state; the agents row is a projection)."""
    a = await create_conversation("sw-sub", workspace=WS)
    b = await create_conversation("sw-target", workspace=WS)
    agent = await database.create_agent(
        _agent_pinned(b, last_status="running"))
    await database.stamp_conversation_settled(b, "cancelled")
    assert await watch._last_end_state(b) == "cancelled"
    assert agent["id"]  # the pinned row exists


@pytest.mark.asyncio
async def test_idle_shortcut_falls_back_to_agent_status():
    """No stamp (a conversation whose settle predates the column): the
    agent-pinned last_status fallback still answers."""
    a = await create_conversation("sf-sub", workspace=WS)
    b = await create_conversation("sf-target", workspace=WS)
    await database.create_agent(
        _agent_pinned(b, last_status="error_quiet"))
    assert await watch._last_end_state(b) == "error"


@pytest.mark.asyncio
async def test_idle_shortcut_no_stamp_no_agent_reads_done():
    """Nothing ever settled and no agents row: a completed conversation
    reads 'done' (the old default)."""
    a = await create_conversation("sn-sub", workspace=WS)
    b = await create_conversation("sn-target", workspace=WS)
    assert await watch._last_end_state(b) == "done"


# --------------------------------- review round 3: cross-kind batch mix

@pytest.mark.asyncio
async def test_peer_note_beside_watch_notice_keeps_watch_meta(monkeypatch):
    """#1334 review round 3 (CodeRabbit, loop.py:2645): a batch carrying
    a peer note AND a watch notice gets the mixed_rows flag - the peer
    split alone would pass the watch item without its metadata (a single
    watch item never triggers the watch split), persisting the notice as
    an unlabeled row. The split fires each stamped item as its own
    labeled follow-up."""
    from backend.agent import loop as loop_mod

    fired: list = []

    def _fake_run_agent(cid, text, *a, **k):
        fired.append((text, k.get("user_meta")))

        async def _gen():
            yield '{"type": "done"}'

        return _gen()

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: False)
    peer = {"sender_conversation_id": 55, "sender_name": "gamma"}
    w = {"target_conversation_id": 101, "target_name": "alpha"}
    items = [
        {"id": 1, "text": "the peer note", "peer_note": peer},
        {"id": 2, "text": "the watch notice", "watch_notice": w},
    ]
    meta = loop._server_batch_user_meta(items)
    assert isinstance(meta, dict)
    assert isinstance(meta.get("mixed_rows"), list), meta
    await detached._followup_turn(
        7, items, workspace="", model="", effort=None, subagent_scope="",
        user_meta=meta,
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    # Two fires: each stamped item keeps its OWN label - the watch
    # notice never rides the peer split without its metadata.
    assert len(fired) == 2, fired
    metas = [m for _, m in fired]
    assert any(isinstance(m, dict) and "peer_note" in m for m in metas)
    assert any(isinstance(m, dict) and "watch_notice" in m for m in metas)


@pytest.mark.asyncio
async def test_peer_note_beside_plain_and_watch_splits(monkeypatch):
    """The cross-kind mix beside a PLAIN item: the two stamped items
    fire as their own labeled follow-ups, the plain item rides one
    unlabeled follow-up."""
    from backend.agent import loop as loop_mod

    fired: list = []

    def _fake_run_agent(cid, text, *a, **k):
        fired.append((text, k.get("user_meta")))

        async def _gen():
            yield '{"type": "done"}'

        return _gen()

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: False)
    peer = {"sender_conversation_id": 55, "sender_name": "gamma"}
    w = {"target_conversation_id": 101, "target_name": "alpha"}
    items = [
        {"id": 1, "text": "the plain item"},
        {"id": 2, "text": "the peer note", "peer_note": peer},
        {"id": 3, "text": "the watch notice", "watch_notice": w},
    ]
    meta = loop._server_batch_user_meta(items)
    assert isinstance(meta, dict)
    assert isinstance(meta.get("mixed_rows"), list), meta
    await detached._followup_turn(
        7, items, workspace="", model="", effort=None, subagent_scope="",
        user_meta=meta,
    )
    while detached._run_tasks:
        await asyncio.gather(*list(detached._run_tasks),
                             return_exceptions=True)
        await asyncio.sleep(0)
    assert len(fired) == 3, fired
    labeled = [m for _, m in fired
               if isinstance(m, dict)
               and ("peer_note" in m or "watch_notice" in m)]
    plain = [m for _, m in fired if not isinstance(m, dict)
             or ("peer_note" not in m and "watch_notice" not in m)]
    assert len(labeled) == 2 and len(plain) == 1


# ------------------------------- review round 3: status never crosses

def test_stamped_boundary_covers_final_assistant_after_system_row():
    """#1334 review round 3 (CodeRabbit, watch.py:129): the settling run
    persists its OWN captured boundary with the stamp - the file-change
    summary is a SYSTEM row persisted AFTER the final assistant message;
    the get_last_run_boundary heuristic lands on it and excludes the
    run's own status, but the STAMPED boundary (captured before the body
    ran) keeps every row of the run inside the bounded window."""
    import asyncio as _a

    async def _run():
        b = await create_conversation("bd-target", workspace=WS)
        await add_message(b, "user", "the ask")
        # The wrapper captures the boundary BEFORE the body runs.
        boundary = await database.get_max_message_id(b)
        await add_message(b, "assistant", "The run's real status.")
        # The file-change summary: a SYSTEM row AFTER the final
        # assistant message.
        await add_message(b, "system", '{"file_changes": {"files": []}}')
        await database.stamp_conversation_settled(
            b, "done", status="The run's real status.", boundary=boundary)
        meta = await database.get_conversation_meta(b)
        assert meta["last_settled_boundary"] == boundary, meta
        # The bounded scan at the STAMPED boundary keeps the run's own
        # status; the heuristic boundary would have dropped it.
        rows = await get_message_rows(b, limit=200)
        window = [r for r in rows
                  if int(r["id"]) > int(meta["last_settled_boundary"])]
        assert any(r["role"] == "assistant"
                   and "real status" in (r.get("content") or "")
                   for r in window), window
        heur = await database.get_last_run_boundary(b)
        hwindow = [r for r in rows if int(r["id"]) > heur]
        assert not any(r["role"] == "assistant"
                       and "real status" in (r.get("content") or "")
                       for r in hwindow), hwindow

    _a.run(_run())


@pytest.mark.asyncio
async def test_idle_shortcut_reads_persisted_status(monkeypatch):
    """Round 3 (CodeRabbit, watch.py:129): the settled run persists its
    final assistant status with its state stamp; the idle shortcut reads
    it - no backward scan. An EMPTY final message (NULL/'' status) falls
    back to the end-state word, never an earlier message."""
    fired: list[str] = []

    def _fake_run_agent(conv_id, text, workspace, **kw):
        fired.append(text)

        async def _gen():
            yield {"type": "done"}

        return _gen()

    monkeypatch.setattr(loop, "run_agent", _fake_run_agent)
    a = await create_conversation("ps-sub", workspace=WS)
    b = await create_conversation("ps-target", workspace=WS)
    await database.stamp_conversation_settled(
        b, "done", status="The captured final status.")
    res = await _watch(a, "ps-target")
    assert res.get("fired_immediately") is True, res
    tasks = [t for t in detached._run_tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    assert fired and "The captured final status." in fired[-1]

    # Empty status: the notice falls back to the end-state word.
    fired.clear()
    c = await create_conversation("pe-sub", workspace=WS)
    d = await create_conversation("pe-target", workspace=WS)
    await add_message(d, "user", "old ask")
    await add_message(d, "assistant", "An earlier run's text.")
    await database.stamp_conversation_settled(d, "error", status="")
    res = await _watch(c, "pe-target")
    assert res.get("fired_immediately") is True, res
    tasks = [t for t in detached._run_tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    assert fired, "the follow-up turn must carry the notice"
    assert "An earlier run's text." not in fired[-1]
    assert "failed" in fired[-1]


def test_scan_never_crosses_the_run_boundary():
    """Round 3 (CodeRabbit, watch.py:129): the bounded status scan never
    crosses the boundary - an empty assistant row at the boundary does
    not backward-scan to an earlier run's text; '' falls back to the
    end-state word."""
    import asyncio as _a

    async def _run():
        b = await create_conversation("xb-target", workspace=WS)
        await add_message(b, "user", "run one ask")
        await add_message(b, "assistant", "Run one's success text.")
        await add_message(b, "user", "run two ask")
        await add_message(b, "assistant", "")  # empty final message
        boundary = await database.get_last_run_boundary(b)
        status = await watch._target_last_assistant_status(
            b, since_id=boundary)
        assert status == "", status

    _a.run(_run())


# ---------------------------- review round 3: generation-keyed stamp

@pytest.mark.asyncio
async def test_settled_stamp_generation_keyed():
    """#1334 review round 3 (CodeRabbit, loop.py:5166): the claim
    releases before the stamp lands, so a later run can settle first -
    a STALE run's stamp (older generation) is refused; it never
    overwrites the newer run's state. A newer stamp always wins."""
    b = await create_conversation("gk-target", workspace=WS)
    await database.stamp_conversation_settled(b, "done", gen=5)
    await database.stamp_conversation_settled(b, "error", gen=3)  # stale
    meta = await database.get_conversation_meta(b)
    assert meta["last_settled_state"] == "done", meta
    await database.stamp_conversation_settled(b, "cancelled", gen=7)
    meta = await database.get_conversation_meta(b)
    assert meta["last_settled_state"] == "cancelled", meta
    assert meta["last_settled_gen"] == 7, meta

# ------------------- review round 4: release window, concurrency,
# ------------------- restart, empty-final status, split deltas

@pytest.mark.asyncio
async def test_settled_stamp_lands_before_claim_release(monkeypatch):
    """Round 4 (CodeRabbit, loop.py:5218): the run wrapper stamps
    the settled state BEFORE the claim releases - the release window
    the round-3 order left (an idle watch reading the PREVIOUS state
    while the stamp was still in flight) no longer exists. Driven
    through the real wrapper: the stamp lands while the claim is
    still held."""
    import backend.agent.loop as loop_mod

    seen: dict = {}
    real_stamp = database.stamp_conversation_settled

    async def _spy_stamp(cid, state, **kw):
        seen["running_at_stamp"] = loop_mod.agent_is_running(cid)
        await real_stamp(cid, state, **kw)

    orig = loop_mod.run_agent

    async def _fake_claimed(*a, **kw):
        yield json.dumps({"type": "text", "text": "wrapper ran."})
        yield json.dumps({"type": "done"})

    database.stamp_conversation_settled = _spy_stamp
    try:
        b = await create_conversation("release-window", workspace=WS)
        with monkeypatch.context() as mp:
            mp.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
            events = await _collect(orig(b, "go", WS))
        assert events[-1]["type"] == "done"
    finally:
        database.stamp_conversation_settled = real_stamp
    assert seen, "the wrapper must stamp the settled state"
    # The stamp landed while the claim was still held.
    assert seen["running_at_stamp"] is True, seen


@pytest.mark.asyncio
async def test_concurrent_stamps_newest_generation_wins():
    """Round 4 (CodeRabbit, loop.py:5322): two stamps racing - the
    generation check and the write are ONE locked statement (the
    stored generation rides the WHERE), so an older stamp can never
    overwrite a newer one even when both run concurrently. The
    interleaving the old SELECT-then-UPDATE shape lost: the newer
    generation's state survives."""
    b = await create_conversation("race-target", workspace=WS)
    await asyncio.gather(
        database.stamp_conversation_settled(
            b, "done", status="newer run", gen=9),
        database.stamp_conversation_settled(
            b, "error", status="older run", gen=4),
    )
    meta = await database.get_conversation_meta(b)
    assert meta["last_settled_state"] == "done", meta
    assert meta["last_settled_status"] == "newer run", meta
    assert meta["last_settled_gen"] == 9, meta

@pytest.mark.asyncio
async def test_stamp_after_restart_is_not_refused(monkeypatch):
    """Round 4 (CodeRabbit, loop.py:5218): the generation counter
    survives a restart - the claim seeds it from the persisted
    maximum (get_max_settled_generation), so a post-restart run's
    stamp is never refused by a stored generation above the
    counter. The old shape reset the counter to 0 and refused
    every new stamp until it climbed back past the stored value.
    """
    import backend.agent.loop as loop_mod

    b = await create_conversation("restart-gen", workspace=WS)
    await database.stamp_conversation_settled(b, "done", gen=50)
    # --- the "restart": the in-memory counters reset, the DB persists.
    loop_mod._run_gen_next = 0
    loop_mod._run_gen.clear()
    monkeypatch.setattr(database, "_migrated", set())
    # The production claim path seeds from the persisted maximum.
    claimed = await loop_mod._try_begin_run_excluding_remote_lease(b)
    assert claimed is True
    gen = loop_mod._run_gen[b]
    assert gen > 50, gen
    loop_mod._running_convs.discard(b)
    loop_mod._run_gen.pop(b, None)
    # The post-restart run's stamp LANDS (the guard no longer refuses).
    await database.stamp_conversation_settled(b, "error", gen=gen)
    meta = await database.get_conversation_meta(b)
    assert meta["last_settled_state"] == "error", meta
    assert meta["last_settled_gen"] == gen, meta

@pytest.mark.asyncio
async def test_live_path_empty_final_message_falls_back():
    """Round 4 (CodeRabbit, watch.py:137): the live path's scan
    stops at the newest assistant row - an empty final message
    yields '' (the notice falls back to the end-state word), never
    an earlier same-run message's text via a backward scan."""
    b = await create_conversation("empty-final", workspace=WS)
    await add_message(b, "user", "the ask")
    # Round 5 (CodeRabbit): the boundary is captured BEFORE the run's
    # rows persist (the production claim captures the max id before the
    # claimed body runs) - the window holds BOTH assistant rows, so the
    # assertion actually tests the stop-at-newest-row behavior.
    boundary = await database.get_max_message_id(b)
    await add_message(b, "assistant", "Earlier text of the same run.")
    await add_message(b, "assistant", "")  # empty final message
    # The window holds both assistant rows; the scan stops at the
    # newest (empty) one and never surfaces the earlier row.
    status = await watch._target_last_assistant_status(b, since_id=boundary)
    assert status == "", status

@pytest.mark.asyncio
async def test_idle_path_status_is_last_emission_not_latest_delta(monkeypatch):
    """Round 4 (CodeRabbit, loop.py:5127): the wrapper's capture
    accumulates each emission's deltas and resets at every non-text
    frame - the settled status carries the LAST emission's whole
    text (a message split across deltas stays whole; an earlier
    message's text never survives). Driven through the real wrapper
    with a scripted event stream."""
    import backend.agent.loop as loop_mod

    b = await create_conversation("split-deltas", workspace=WS)
    orig = loop_mod.run_agent

    async def _fake_claimed(*a, **kw):
        # One emission split across deltas, then a tool frame,
        # then the FINAL emission split across deltas.
        for line in (
                {"type": "text", "text": "Final an"},
                {"type": "text", "text": "swer here."},
                {"type": "tool_start", "name": "x",
                 "call_id": "c1"},
                {"type": "tool_result", "name": "x",
                 "call_id": "c1", "result": "ok"},
                {"type": "text", "text": "The last "},
                {"type": "text", "text": "message."},
                {"type": "done"},
        ):
            yield json.dumps(line)

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    events = await _collect(orig(b, "go", WS))
    assert events[-1]["type"] == "done"
    meta = await database.get_conversation_meta(b)
    # The stamp carries the LAST emission's whole text - not the
    # latest delta fragment, not the earlier emission's text.
    assert meta["last_settled_status"] == "The last message.", meta

@pytest.mark.asyncio
async def test_idle_path_empty_final_emission_resets_status(monkeypatch):
    """Round 4 (CodeRabbit, loop.py:5127): a run whose FINAL
    message is empty stamps '' - the earlier message's text does
    NOT survive into the settled status (the notice falls back to
    the end-state word). The old keep-the-latest-non-empty-delta
    shape kept the earlier text; the emission-reset shape drops it.
    """
    import backend.agent.loop as loop_mod

    b = await create_conversation("empty-final-emission", workspace=WS)
    orig = loop_mod.run_agent

    async def _fake_claimed(*a, **kw):
        for line in (
                {"type": "text", "text": "Earlier message."},
                {"type": "tool_start", "name": "x",
                 "call_id": "c1"},
                {"type": "tool_result", "name": "x",
                 "call_id": "c1", "result": "ok"},
                {"type": "done"},  # final emission: no text
        ):
            yield json.dumps(line)

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    events = await _collect(orig(b, "go", WS))
    assert events[-1]["type"] == "done"
    meta = await database.get_conversation_meta(b)
    assert meta["last_settled_status"] == "", meta


@pytest.mark.asyncio
async def test_idle_path_say_title_after_text_keeps_status(monkeypatch):
    """Round 5 (CodeRabbit, loop.py:5174): a real run emits ``say`` and
    ``title`` AFTER the final assistant message. Those frames carry no
    emission text - the old shape let each one reset the captured status
    to '', so the idle notice fell back to the end-state word even
    though the run authored a real final message. The status survives."""
    import backend.agent.loop as loop_mod

    b = await create_conversation("say-title-status", workspace=WS)
    orig = loop_mod.run_agent

    async def _fake_claimed(*a, **kw):
        # The final assistant message, then the post-text frames.
        for line in (
                {"type": "text", "text": "The final message."},
                {"type": "say", "text": "spoken briefing."},
                {"type": "title", "title": "A title"},
                {"type": "done"},
        ):
            yield json.dumps(line)

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    events = await _collect(orig(b, "go", WS))
    assert events[-1]["type"] == "done"
    meta = await database.get_conversation_meta(b)
    # The say/title frames did NOT reset the captured status.
    assert meta["last_settled_status"] == "The final message.", meta


@pytest.mark.asyncio
async def test_idle_path_text_say_file_changes_keeps_status(monkeypatch):
    """Round 5 (CodeRabbit, loop.py:5265): a run emits ``file_changes``
    AFTER the final text - say/title already closed the emission. The
    file_changes frame is NOT a text emission: it must neither reset the
    captured status to '' nor fold an empty emission over it, so the
    idle notice still carries the final message. The sequence
    text -> say -> file_changes -> done keeps the status."""
    import backend.agent.loop as loop_mod

    b = await create_conversation("say-filechanges-status", workspace=WS)
    orig = loop_mod.run_agent

    async def _fake_claimed(*a, **kw):
        # The final assistant message, the say trailer, then the
        # file-changes chip the run emits after the final text.
        for line in (
                {"type": "text", "text": "The final message."},
                {"type": "say", "text": "spoken briefing."},
                {"type": "file_changes", "summary": "1 file changed"},
                {"type": "done"},
        ):
            yield json.dumps(line)

    monkeypatch.setattr(loop_mod, "_run_agent_claimed", _fake_claimed)
    events = await _collect(orig(b, "go", WS))
    assert events[-1]["type"] == "done"
    meta = await database.get_conversation_meta(b)
    # The file_changes frame did NOT reset the captured status.
    assert meta["last_settled_status"] == "The final message.", meta


def test_wrapper_orders_stamp_after_claim_release_with_gen_guard():
    """Round 3 (CodeRabbit, loop.py:5166), retargeted round 4: the run
    wrapper stamps the settled state BEFORE the claim release (the
    release window the round-3 order left no longer exists) AND the
    stamp carries the run's claim generation - a stale stamp is refused
    by the generation guard, so an earlier run that settles late never
    overwrites a newer run's state."""
    import asyncio as _a
    import inspect

    src = inspect.getsource(loop.run_agent)
    # Round 4 (CodeRabbit, loop.py:5218): the stamp lands BEFORE the
    # claim release - the release window no longer exists (an idle watch
    # can never read the previous state while this run's stamp is in
    # flight). The generation guard makes the new order safe: a stale
    # stamp is refused. The watch fire follows the release.
    i_stamp = src.index("stamp_conversation_settled(")
    i_release = src.index("gen = _run_gen.pop(conversation_id, None)")
    i_watch = src.index("fire_watch_notices(")
    assert i_stamp < i_release < i_watch
    assert "gen=_watch_gen" in src[i_stamp:], src[i_stamp:i_stamp + 400]

    async def _run():
        b = await create_conversation("wo-target", workspace=WS)
        # Claim: run 1 takes generation N.
        loop._running_convs.add(b)
        loop._run_gen_next += 1
        loop._run_gen[b] = loop._run_gen_next
        gen1 = loop._run_gen[b]
        # Run 2 claims a NEWER generation, settles, and stamps first.
        loop._run_gen_next += 1
        loop._run_gen[b] = loop._run_gen_next
        await database.stamp_conversation_settled(
            b, "done", status="run two", gen=loop._run_gen[b])
        # Run 1's finally now lands: the claim releases, then the STALE
        # stamp is refused by the generation guard - run two's state
        # survives.
        loop._running_convs.discard(b)
        loop._run_gen.pop(b, None)
        await database.stamp_conversation_settled(
            b, "error", status="run one (late)", gen=gen1)
        meta = await database.get_conversation_meta(b)
        assert meta["last_settled_state"] == "done", meta
        assert meta["last_settled_status"] == "run two", meta

    _a.run(_run())
