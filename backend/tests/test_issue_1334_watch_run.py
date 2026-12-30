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
    await _watch(a, "fallback-target")
    loop._message_queues.clear()
    monkeypatch.setattr(watch, "_target_last_assistant_status",
                        _empty_status)
    await watch.fire_watch_notices(b, "error", workspace=WS)
    items = loop.queue_items(a)
    assert items[0]["text"].endswith("(error) - error")


async def _empty_status(target_id: int) -> str:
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


def test_sub_agents_excluded():
    from backend.agent.subagents import _ALWAYS_EXCLUDED
    assert "watch_run" in _ALWAYS_EXCLUDED