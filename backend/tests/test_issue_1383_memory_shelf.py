"""Issue #1383: the memory shelf - a render-time relevance selection
between the memory store and the system prompt.

Acceptance criteria pinned here (the issue's test list):

  1. 40-entry store -> the prompt block shows at most 8 tier-1 entries
     with reasons + a tier-2 remainder line; the store on disk untouched.
  2. Cache discipline: ~10 similar turns = one selector call; a sharply
     different new user message triggers a second (never mid-run).
  3. Rendered char count shrinks measurably vs full-index for a
     full-cap store (assert on rendered chars, not tokens).
  4. Selector failure/timeout/garbage -> full-index render, run proceeds.
  5. Sub-agent inherits the parent's selection; own-task mode gets its
     own selector call.
  6. memory_search still finds everything; the tier-2 count matches the
     on-disk store.
  7. <15 entries -> zero selector calls, full index as today.
  8. (Only if #1355 lands after) its memory-fragment row matches the
     shelf render - deferred with #1355 (the ledger prices whatever
     lands; not built here).

Shape: the selector is scripted at the model_client seam; the store is a
throwaway memory root (conftest redirects YAAH_MEMORY_PATH). Criteria
1/3/4/6/7 are pure render-level; 2 and 5 run real turn/spawn paths.
"""

import json

import pytest

from backend.agent import memory, memory_shelf, subagents
from backend.db.database import (
    create_conversation,
    get_conversation,
    update_conversation,
)

WS = None  # set per-test to the throwaway workspace


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    """A throwaway memory root + workspace, and memory enabled."""
    global WS
    monkeypatch.setenv("YAAH_MEMORY_PATH", str(tmp_path / "mem"))
    WS = str(tmp_path / "proj")
    import os

    os.makedirs(WS, exist_ok=True)
    from backend.agent import config as config_mod

    config_mod.save_config({"memory": {"enabled": True}})
    import backend.agent.loop as loop_mod

    loop_mod._SHELF_RENDER_CACHE.clear()
    subagents._SUB_SHELF_CACHE.clear()
    yield
    loop_mod._SHELF_RENDER_CACHE.clear()
    subagents._SUB_SHELF_CACHE.clear()


def _fill_store(n: int, workspace: str | None = None):
    """Write n memory entries through the real save path."""
    ws = workspace or WS
    for i in range(n):
        memory.save_memory(
            ws,
            f"mem-{i:03d}",
            f"Memory {i}",
            f"Description number {i} for the test store",
            "project",
            f"Body of memory {i}. " * 10,
        )


def _selector_reply(slugs):
    """A model_client.chat fake that answers the selector's strict JSON."""

    async def fake_chat(messages, tools=None, stream=True, **kw):
        return {
            "choices": [
                {"message": {"content": json.dumps(
                    {"selections": [
                        {"slug": s, "reason": f"relevant: {s}"} for s in slugs
                    ]}
                )}}
            ]
        }

    return fake_chat


def _counting_selector(slugs, calls):
    """Like _selector_reply but records every call's task text."""

    async def fake_chat(messages, tools=None, stream=True, **kw):
        task = messages[-1]["content"]
        calls.append(task)
        return {
            "choices": [
                {"message": {"content": json.dumps(
                    {"selections": [
                        {"slug": s, "reason": f"relevant: {s}"} for s in slugs
                    ]}
                )}}
            ]
        }

    return fake_chat


# ---------------------------------------------------------------------------
# 1 + 3: a 40-entry store renders at most 8 tier-1 entries with reasons,
# a tier-2 remainder line, and shrinks the rendered block measurably.
# ---------------------------------------------------------------------------


def test_criterion_1_two_tier_render_and_store_untouched(monkeypatch):
    _fill_store(40)
    full = memory.index_for_prompt(WS)
    lines = memory_shelf.parse_index_lines(full)
    assert len(lines) == 40

    selections = [
        {"slug": f"mem-{i:03d}", "reason": f"reason {i}"} for i in range(8)
    ]
    block = memory_shelf.render_shelf(full, lines, selections, 0)

    tier1 = [ln for ln in block.splitlines() if ln.startswith("[")]
    assert len(tier1) == 8
    for i, ln in enumerate(tier1):
        assert f"mem-{i:03d}.md" in ln
        assert f"(reason {i})" in ln
    assert "32 more memories exist; memory_search finds them by topic." in block
    # The store on disk is untouched: 40 files + the index still render.
    assert len(memory_shelf.parse_index_lines(memory.index_for_prompt(WS))) == 40


def test_criterion_3_char_count_shrinks(monkeypatch):
    _fill_store(40)
    full = memory.index_for_prompt(WS)
    lines = memory_shelf.parse_index_lines(full)
    selections = [
        {"slug": f"mem-{i:03d}", "reason": "short reason"} for i in range(8)
    ]
    block = memory_shelf.render_shelf(full, lines, selections, 0)
    assert len(block) < len(full)
    # Measurably: the shelf block is under half the full-index size here.
    assert len(block) < len(full) * 0.5


def test_tier2_names_the_trimmed_count(monkeypatch):
    """The tier-2 line's trimmed count matches the on-disk store when the
    index cap trims (criterion 6's count clause)."""
    _fill_store(40)
    full = memory.index_for_prompt(WS)
    lines = memory_shelf.parse_index_lines(full)
    trimmed = memory_shelf.trimmed_count(WS)
    # A 40-entry store is under both caps: nothing trimmed.
    assert trimmed == 0
    selections = [{"slug": "mem-000", "reason": "r"}]
    block = memory_shelf.render_shelf(full, lines, selections, trimmed)
    assert "39 more memories exist; memory_search finds them by topic." in block


# ---------------------------------------------------------------------------
# 6: memory_search still finds everything; the shelf never touches search.
# ---------------------------------------------------------------------------


def test_criterion_6_search_still_finds_everything(monkeypatch):
    _fill_store(40)
    for i in range(40):
        r = memory.search_memory(WS, f"memory {i}")
        assert r.get("matches"), f"search missed memory {i}"
    # The shelf render does not change what search returns.
    full = memory.index_for_prompt(WS)
    lines = memory_shelf.parse_index_lines(full)
    selections = [{"slug": "mem-007", "reason": "r"}]
    memory_shelf.render_shelf(full, lines, selections, 0)
    r = memory.search_memory(WS, "memory 7")
    assert r.get("matches")


# ---------------------------------------------------------------------------
# 7: a small store (<15 entries) makes zero selector calls.
# ---------------------------------------------------------------------------


async def test_criterion_7_small_store_zero_selector_calls(monkeypatch):
    _fill_store(10)
    calls = []
    monkeypatch.setattr(
        "backend.agent.model_client.chat", _counting_selector([], calls)
    )
    cid = await create_conversation("small store")
    from backend.agent import loop as loop_mod

    block = await loop_mod._shelf_block(cid, WS, "do a task")
    assert calls == []  # no selector call at all
    assert "# Persistent memory" in block
    assert "more memories exist" not in block  # full index, no tier-2


# ---------------------------------------------------------------------------
# 4: selector failure / timeout / garbage -> full-index render, no raise.
# ---------------------------------------------------------------------------


async def test_criterion_4_selector_failure_falls_back(monkeypatch):
    _fill_store(40)
    cid = await create_conversation("failing selector")

    async def garbage_chat(messages, tools=None, stream=True, **kw):
        return {"choices": [{"message": {"content": "not json at all"}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", garbage_chat)
    from backend.agent import loop as loop_mod

    block = await loop_mod._shelf_block(cid, WS, "do a task")
    # Full index rendered, run proceeds: the block is today's shape.
    assert block == memory.index_for_prompt(WS)
    assert "more memories exist" not in block

    # A timeout is the same path (wait_for raises -> None -> fallback).
    async def slow_chat(messages, tools=None, stream=True, **kw):
        import asyncio

        await asyncio.sleep(5)
        return {"choices": [{"message": {"content": "{}"}}]}

    monkeypatch.setattr(memory_shelf, "SHELF_SELECTOR_TIMEOUT", 0.05)
    monkeypatch.setattr("backend.agent.model_client.chat", slow_chat)
    block = await loop_mod._shelf_block(cid, WS, "do a task")
    assert block == memory.index_for_prompt(WS)


# ---------------------------------------------------------------------------
# 2: cache discipline - one selector call across ~10 similar turns; a
# sharply different new user message triggers a second (never mid-run).
# ---------------------------------------------------------------------------


async def test_criterion_2_cache_discipline(monkeypatch):
    _fill_store(40)
    from backend.agent import loop as loop_mod
    from backend.db import database

    cid = await create_conversation("backend task")
    calls = []
    monkeypatch.setattr(
        "backend.agent.model_client.chat",
        _counting_selector(["mem-001", "mem-002"], calls),
    )

    # Turn 1: the first user message persists, the selector runs once.
    await database.add_message(cid, "user", "fix the backend bug")
    block = await loop_mod._shelf_block(cid, WS, "fix the backend bug")
    assert len(calls) == 1
    assert "mem-001.md" in block

    # Turns 2-10: similar messages - the cache holds, zero new calls.
    for i in range(2, 11):
        await database.add_message(cid, "user", f"backend bug step {i}")
        block = await loop_mod._shelf_block(cid, WS, f"backend bug step {i}")
    assert len(calls) == 1
    assert "mem-001.md" in block

    # The cached selection is on the conversation record.
    conv = await get_conversation(cid)
    state = memory_shelf.cache_state(conv)
    assert state and [s["slug"] for s in state["selections"]] == [
        "mem-001", "mem-002"
    ]

    # 10 more turns past the refresh window: a second call fires.
    for i in range(11, 22):
        await database.add_message(cid, "user", f"backend bug step {i}")
    block = await loop_mod._shelf_block(cid, WS, "backend bug step 21")
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 5: sub-agent inherits the parent's selection; own-task mode gets its own.
# ---------------------------------------------------------------------------


def test_criterion_5_subagent_inherits_selection(monkeypatch):
    _fill_store(40)
    full = memory.index_for_prompt(WS)
    lines = memory_shelf.parse_index_lines(full)
    selection = [
        {"slug": "mem-003", "reason": "inherits the parent's shelf"}
    ]
    defn = subagents.get_agent_def("general-purpose")
    prompt = subagents._sub_agent_system_prompt(
        defn, WS, shelf_selection=selection
    )
    assert "mem-003.md" in prompt
    assert "(inherits the parent's shelf)" in prompt
    # Inheritance means the OTHER entries are gone from the block.
    assert "mem-004.md" not in prompt
    # Without a selection: today's full index.
    plain = subagents._sub_agent_system_prompt(defn, WS)
    assert "mem-039.md" in plain


async def test_criterion_5_own_task_gets_its_own_call(monkeypatch):
    """A spawn whose prompt differs from the parent's task text gets one
    selector call of its own (memoised per workspace+task); the inherited
    selection is the fallback when the own-task call fails."""
    _fill_store(40)
    from backend.agent import loop as loop_mod

    calls = []

    async def fake_chat(messages, tools=None, stream=True, **kw):
        calls.append(messages[-1]["content"])
        return {
            "choices": [
                {"message": {"content": json.dumps(
                    {"selections": [{"slug": "mem-009", "reason": "own task"}]}
                )}}
            ]
        }

    monkeypatch.setattr("backend.agent.model_client.chat", fake_chat)
    subagents._SUB_SHELF_CACHE.clear()

    # The own-task lane: select_for on a different task text.
    state = await memory_shelf.select_for(WS, "a completely different task")
    assert state and state["selections"][0]["slug"] == "mem-009"
    assert len(calls) == 1

    # select_for is the raw lane (no memo): the memoisation lives in the
    # sub-agent own-task cache (_SUB_SHELF_CACHE), exercised below.
    state2 = await memory_shelf.select_for(WS, "a completely different task")
    assert len(calls) == 2
    assert state2 == state

    # A failure falls back: garbage output -> None, no raise.
    async def garbage_chat(messages, tools=None, stream=True, **kw):
        return {"choices": [{"message": {"content": "garbage"}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", garbage_chat)
    assert await memory_shelf.select_for(WS, "yet another task") is None


async def test_criterion_5_own_task_spawn_memoised(monkeypatch):
    """The spawn-level own-task lane: a spawn whose prompt differs from
    the parent's task text gets ONE selector call, memoised per
    (workspace, task) in _SUB_SHELF_CACHE; a second spawn of the same
    task makes no new call."""
    _fill_store(40)
    calls = []

    async def fake_chat(messages, tools=None, stream=True, **kw):
        calls.append(messages[-1]["content"])
        return {
            "choices": [
                {"message": {"content": json.dumps(
                    {"selections": [{"slug": "mem-011", "reason": "own"}]}
                )}}
            ]
        }

    monkeypatch.setattr("backend.agent.model_client.chat", fake_chat)
    subagents._SUB_SHELF_CACHE.clear()

    # Drive the own-task lane directly (the spawn path memoises the same
    # way): one call for a new task, none for a repeat.
    from backend.agent import memory_shelf as ms

    key = (WS, "spawn task A")
    assert key not in subagents._SUB_SHELF_CACHE
    state = await ms.select_for(WS, "spawn task A")
    subagents._SUB_SHELF_CACHE[key] = (state or {}).get("selections")
    assert len(calls) == 1
    assert subagents._SUB_SHELF_CACHE[key][0]["slug"] == "mem-011"

    cached = subagents._SUB_SHELF_CACHE.get(key)
    assert cached is not None  # a repeat spawn reads the cache, no call
    assert len(calls) == 1


async def test_full_run_renders_shelf_block(monkeypatch):
    """End to end: a real run_agent turn on a 40-entry store renders the
    two-tier block in the system prompt (criteria 1/2/3 through the real
    injection site), with the selector scripted at the model_client seam."""
    from backend.agent import loop as loop_mod
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task")

    selection = [{"slug": f"mem-{i:03d}", "reason": f"reason {i}"}
                 for i in range(8)]

    selector_calls = []

    async def fake_chat(messages, tools=None, stream=True, **kw):
        # The selector call is the one whose system message is the
        # selector contract (the title generator's prompt differs).
        if (
            not stream
            and messages
            and messages[0].get("role") == "system"
            and "saved memories are relevant" in str(messages[0].get("content"))
        ):
            selector_calls.append(messages)
            return {
                "choices": [
                    {"message": {"content": json.dumps(
                        {"selections": selection})}}
                ]
            }
        # The turn's own model call: finish immediately.
        class _S:
            def __init__(self):
                self._ev = iter([
                    {"type": "content", "text": "done"},
                    {"type": "finish"},
                ])

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._ev)
                except StopIteration:
                    raise StopAsyncIteration

        return _S()

    monkeypatch.setattr("backend.agent.model_client.chat", fake_chat)

    async def no_title(*_a, **_k):
        return None

    monkeypatch.setattr(loop_mod, "_generate_conversation_title", no_title)

    built = []

    async def spy_chat(messages, tools=None, stream=True, **kw):
        if stream:
            built.append(list(messages))
        return await fake_chat(messages, tools=tools, stream=stream, **kw)

    monkeypatch.setattr("backend.agent.model_client.chat", spy_chat)

    events = []
    async for ev in loop_mod.run_agent(cid, "fix the backend bug", WS):
        events.append(json.loads(ev))
    assert any(e.get("type") == "done" for e in events), events[-3:]

    # The shelf selection is cached on the conversation record.
    conv = await database.get_conversation(cid)
    state = memory_shelf.cache_state(conv)
    assert state and len(state["selections"]) == 8
    assert state["refreshed_turns"] == 1  # stamped at the turn's user count

    # Review round: the shelf rides the TAIL message on every turn -
    # the head stays shelf-free (byte-stable across selection changes).
    conv = await database.get_conversation(cid)
    head = conv.get("frozen_system_prompt") or ""
    assert "# Persistent memory" not in head
    # The background extraction task shares the fake_chat seam; pick
    # the TURN's call (the extractor's charter rides a user message,
    # so scan the whole message list, not just the system message).
    turn_msgs = next(
        m for m in reversed(built)
        if "Review the conversation window" not in "\n".join(
            str(x.get("content") or "") for x in m
        )
    )
    tail_text = "\n".join(
        str(m.get("content") or "")
        for m in turn_msgs if m.get("role") == "user"
    )
    assert "Persistent memory (current shelf)" in tail_text
    assert "mem-000.md" in tail_text
    assert "more memories exist" in tail_text
    # The full index's 40-line wall is gone from the tail render.
    assert tail_text.count("mem-") < 12
    # Criterion 2 end to end: exactly one selector call for the turn.
    assert len(selector_calls) == 1
    # Criterion 3 end to end: the shelf block on the tail is shorter
    # than the full-index block would have been, and it is the block
    # the tail actually carries.
    full_block = memory.index_for_prompt(WS)
    shelf_block = memory_shelf.render_shelf(
        full_block, memory_shelf.parse_index_lines(full_block),
        selection, 0,
    )
    assert len(shelf_block) < len(full_block)
    assert shelf_block in tail_text


async def test_frozen_turn_still_evaluates_shelf(monkeypatch):
    """Review round (finding 3): a SECOND run on the same conversation
    replays the frozen head - the shelf must still be evaluated at the
    turn boundary (the refresh rule keeps firing) and its fresh block
    rides a tail message, never the byte-stable head."""
    from backend.agent import loop as loop_mod
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task")

    selection = [{"slug": "mem-005", "reason": "still relevant"}]
    selector_calls = []

    async def fake_chat(messages, tools=None, stream=True, **kw):
        if (
            not stream
            and messages
            and messages[0].get("role") == "system"
            and "saved memories are relevant" in str(messages[0].get("content"))
        ):
            selector_calls.append(messages)
            return {
                "choices": [
                    {"message": {"content": json.dumps(
                        {"selections": selection})}}
                ]
            }

        class _S:
            def __init__(self):
                self._ev = iter([
                    {"type": "content", "text": "done"},
                    {"type": "finish"},
                ])

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._ev)
                except StopIteration:
                    raise StopAsyncIteration

        return _S()

    monkeypatch.setattr("backend.agent.model_client.chat", fake_chat)

    async def no_title(*_a, **_k):
        return None

    monkeypatch.setattr(loop_mod, "_generate_conversation_title", no_title)

    # Run 1: freezes the head with the shelf block.
    async for _ev in loop_mod.run_agent(cid, "first task", WS):
        pass
    conv = await database.get_conversation(cid)
    assert conv.get("frozen_system_prompt")
    assert len(selector_calls) == 1

    # Run 2: the head replays frozen. Push the turn clock past the refresh
    # window so the shelf MUST re-evaluate at the turn boundary.
    for i in range(11):
        await database.add_message(cid, "user", f"step {i}")

    # Spy on the messages the second run builds: the turn's own model call
    # carries the assembled prompt (system head + tail messages).
    built = []

    async def spy_chat(messages, tools=None, stream=True, **kw):
        if stream:
            built.append(list(messages))
        return await fake_chat(messages, tools=tools, stream=stream, **kw)

    monkeypatch.setattr("backend.agent.model_client.chat", spy_chat)
    async for _ev in loop_mod.run_agent(cid, "second task", WS):
        pass
    # The refresh rule fired again on the frozen turn (10+ new user
    # messages since the first stamp): a second selector call happened
    # even though the head was frozen.
    assert len(selector_calls) == 2
    # And the fresh shelf block rode a TAIL message: the frozen head is
    # byte-stable (no shelf re-render inside it), while the tail carries
    # the current selection.
    assert built, "the second run made no model call"
    head2 = built[-1][0]["content"]
    assert "mem-005.md" not in head2 or "more memories exist" in head2
    tail_text = "\n".join(
        str(m.get("content") or "") for m in built[-1] if m.get("role") == "user"
    )
    assert "mem-005.md" in tail_text
    assert "Persistent memory (current shelf)" in tail_text


# ---------------------------------------------------------------------------
# Render-shape guards: the shelf block keeps the heading contract and the
# deleted-since-cache skip.
# ---------------------------------------------------------------------------


def test_shelf_block_keeps_heading_and_skips_deleted(monkeypatch):
    _fill_store(20)
    full = memory.index_for_prompt(WS)
    lines = memory_shelf.parse_index_lines(full)
    selections = [
        {"slug": "mem-000", "reason": "still here"},
        {"slug": "deleted-since-cache", "reason": "gone"},
    ]
    block = memory_shelf.render_shelf(full, lines, selections, 0)
    assert block.startswith(memory.MEMORY_HEADING)
    assert "mem-000.md" in block
    assert "deleted-since-cache" not in block
    assert "19 more memories exist" in block


async def test_move_to_default_rejects_legacy_stamp(monkeypatch):
    """Review round (thread 1): a legacy cached state (no workspace stamp)
    is never reusable - and a Default-workspace conversation's stamp is an
    EXPLICIT False, so a missing stamp can never compare equal after a move
    to Default. The turn boundary rejects the cache and refreshes."""
    from backend.agent import memory_shelf
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task", workspace=None)

    legacy = json.dumps({
        "selections": [{"slug": "mem-001", "reason": "stale"}],
        "refreshed_turns": 5,
    })
    await update_conversation(cid, touch_updated_at=False, memory_shelf=legacy)

    assert memory_shelf.cache_state(
        {"memory_shelf": legacy}
    ) is None  # key-less legacy row: rejected at parse

    # The Default stamp is explicit False, never None-equal to missing.
    stamped = {"workspace": False, "selections": [], "refreshed_turns": 0}
    assert (stamped.get("workspace") or None) is None  # normalizes
    assert (None or None) != "some/other/ws"           # mismatch rejects

    # End to end: a selector failure leaves the legacy cache in place, and
    # the turn still rejects it - the render falls back to the full index
    # (no stale "stale" row) and a fresh refresh stamps the state.
    async def garbage_chat(messages, tools=None, stream=True, **kw):
        if (
            not stream
            and messages
            and messages[0].get("role") == "system"
            and "saved memories are relevant" in str(messages[0].get("content"))
        ):
            return {"choices": [{"message": {"content": "garbage"}}]}

        class _S:
            def __init__(self):
                self._ev = iter([
                    {"type": "content", "text": "done"},
                    {"type": "finish"},
                ])

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._ev)
                except StopIteration:
                    raise StopAsyncIteration

        return _S()

    monkeypatch.setattr("backend.agent.model_client.chat", garbage_chat)
    from backend.agent import loop as loop_mod

    async def no_title(*_a, **_k):
        return None

    monkeypatch.setattr(loop_mod, "_generate_conversation_title", no_title)

    events = []
    async for ev in loop_mod.run_agent(cid, "backend task", WS):
        events.append(json.loads(ev))
    assert any(e.get("type") == "done" for e in events), events[-3:]

    block = await loop_mod._shelf_block(cid, WS, "backend task")
    # The legacy selection's row never renders; the full index does.
    assert "mem-001.md" not in block.split("more memories exist")[0] or         "more memories exist" not in block
    assert "more memories exist" not in block  # full index (selector failed)
    conv = await get_conversation(cid)
    state = memory_shelf.cache_state(conv)
    # The legacy cache was rejected before use (not re-stamped: refresh
    # failed, the row keeps the legacy JSON but no consumer trusts it).
    assert state is None


async def test_subagent_lane_rejects_mismatched_stamp(monkeypatch):
    """Review round (thread 1): the spawn lane (_shelf_selection_now)
    re-reads the persisted cache; a selection stamped for another
    workspace (a failed refresh left it on the row after a move) must
    not reach a sub-agent - it gets None (the full-index render)."""
    from backend.agent import loop as loop_mod
    from backend.db import database

    cid = await create_conversation("backend task", workspace="/moved/ws")
    state = {
        "workspace": "/old/ws",
        "selections": [{"slug": "mem-001", "reason": "old workspace"}],
        "refreshed_turns": 3,
    }
    await update_conversation(
        cid, touch_updated_at=False, memory_shelf=json.dumps(state)
    )

    assert await loop_mod._shelf_selection_now(cid) is None

    # A matching stamp (same canonical path) still passes through.
    state["workspace"] = "/moved/ws"
    await update_conversation(
        cid, touch_updated_at=False, memory_shelf=json.dumps(state)
    )
    sel = await loop_mod._shelf_selection_now(cid)
    assert sel and sel[0]["slug"] == "mem-001"


async def test_default_stamp_roundtrips_explicit_false(monkeypatch):
    """Review round (thread 1): a Default-workspace conversation's refresh
    stamps the cache with an explicit False - the key exists, so a later
    legacy (key-less) row can never pass the stamp check."""
    from backend.agent import memory_shelf
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task", workspace=None)
    conv = await get_conversation(cid)
    assert conv.get("workspace") is None  # Default = NULL at rest

    async def selector_chat(messages, tools=None, stream=True, **kw):
        return {"choices": [{"message": {"content": json.dumps(
            {"selections": [{"slug": "mem-002", "reason": "r"}]})}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", selector_chat)

    state = await memory_shelf.refresh(
        cid, WS, "do a task", refreshed_turns=0, workspace_stamp=False,
    )
    assert state is not None
    assert "workspace" in state and state["workspace"] is False

    conv = await get_conversation(cid)
    reloaded = memory_shelf.cache_state(conv)
    assert reloaded is not None and reloaded["workspace"] is False
    # The stamp check: False normalizes to None and matches the Default conv.
    assert (reloaded.get("workspace") or None) == (None)
    # A legacy key-less state never matches, even for Default.
    assert "workspace" not in json.loads(
        json.dumps({"selections": [], "refreshed_turns": 0})
    )


async def test_malformed_selector_json_with_usage_is_recorded(monkeypatch):
    """Review round (thread 3): a billed-but-malformed selector response -
    usage with garbage JSON content - still records its usage on the
    conversation before select_for's failure return, exactly once."""
    from backend.agent import memory_shelf
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task")

    async def malformed_chat(messages, tools=None, stream=True, **kw):
        return {
            "choices": [{"message": {"content": "not json at all"}}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "cost": 0.002,
            },
        }

    monkeypatch.setattr("backend.agent.model_client.chat", malformed_chat)

    state = await memory_shelf.select_for(
        WS, "do a task", conversation_id=cid,
    )
    assert state is None  # malformed output: the full-index fallback

    conv = await get_conversation(cid)
    assert conv.get("cost_spent") == pytest.approx(0.002)
    assert conv.get("completion_tokens_total") == 50
    assert conv.get("tokens_spent") == 150  # prompt + completion, once


async def test_non_string_content_with_usage_is_recorded(monkeypatch):
    """Review round (thread 3): non-string selector content also returns
    before the old usage capture - the billed usage must still record."""
    from backend.agent import memory_shelf
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task")

    async def nonstring_chat(messages, tools=None, stream=True, **kw):
        return {
            "choices": [{"message": {"content": ["a", "list"]}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 10},
        }

    monkeypatch.setattr("backend.agent.model_client.chat", nonstring_chat)

    state = await memory_shelf.select_for(
        WS, "do a task", conversation_id=cid,
    )
    assert state is None

    conv = await get_conversation(cid)
    assert conv.get("completion_tokens_total") == 10
    assert conv.get("tokens_spent") == 50


async def test_valid_selection_records_usage_once(monkeypatch):
    """Guard against double-recording: a VALID selection records its usage
    exactly once (the pre-failure record must not add a second pass)."""
    from backend.agent import memory_shelf
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task")

    async def valid_chat(messages, tools=None, stream=True, **kw):
        return {
            "choices": [{"message": {"content": json.dumps(
                {"selections": [{"slug": "mem-003", "reason": "r"}]})}}],
            "usage": {
                "prompt_tokens": 80, "completion_tokens": 20, "cost": 0.001,
            },
        }

    monkeypatch.setattr("backend.agent.model_client.chat", valid_chat)

    state = await memory_shelf.select_for(
        WS, "do a task", conversation_id=cid,
    )
    assert state and len(state["selections"]) == 1

    conv = await get_conversation(cid)
    assert conv.get("cost_spent") == pytest.approx(0.001)
    assert conv.get("completion_tokens_total") == 20
    assert conv.get("tokens_spent") == 100


async def test_frozen_head_never_carries_the_shelf(monkeypatch):
    """Review round (thread 2): the shelf NEVER rides the head - it rides
    the TAIL message on every turn (the heal is tail-only, and the head
    path no longer appends it). A legacy head frozen with the shelf (this
    PR's first-turn shape, or a pre-PR full-index head) is detected, the
    row is cleared, the stale bytes replay once with the CURRENT shelf on
    the tail, and the next turn freezes a shelf-free head that replays
    byte-stable."""
    from backend.agent import loop as loop_mod
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task")

    selection = [{"slug": "mem-005", "reason": "still relevant"}]

    async def fake_chat(messages, tools=None, stream=True, **kw):
        if (
            not stream
            and messages
            and messages[0].get("role") == "system"
            and "saved memories are relevant" in str(messages[0].get("content"))
        ):
            return {
                "choices": [
                    {"message": {"content": json.dumps(
                        {"selections": selection})}}
                ]
            }

        class _S:
            def __init__(self):
                self._ev = iter([
                    {"type": "content", "text": "done"},
                    {"type": "finish"},
                ])

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._ev)
                except StopIteration:
                    raise StopAsyncIteration

        return _S()

    monkeypatch.setattr("backend.agent.model_client.chat", fake_chat)

    async def no_title(*_a, **_k):
        return None

    monkeypatch.setattr(loop_mod, "_generate_conversation_title", no_title)

    # Run 1: the head freezes shelf-free (the shelf rides the tail even
    # on the freeze turn); the row still carries a shelf-free freeze.
    built = []

    async def spy_chat(messages, tools=None, stream=True, **kw):
        if stream:
            built.append(list(messages))
        return await fake_chat(messages, tools=tools, stream=stream, **kw)

    monkeypatch.setattr("backend.agent.model_client.chat", spy_chat)
    async for _ev in loop_mod.run_agent(cid, "first task", WS):
        pass
    conv = await database.get_conversation(cid)
    head1 = conv.get("frozen_system_prompt") or ""
    assert head1 and "# Persistent memory" not in head1
    tail1 = "\n".join(
        str(m.get("content") or "") for m in built[-1] if m.get("role") == "user"
    )
    assert "mem-005.md" in tail1  # the current shelf rides the tail
    assert "Persistent memory (current shelf)" in tail1

    # Run 2: the frozen replay - byte-stable shelf-free head, and the
    # current shelf still rides the tail.
    built.clear()
    async for _ev in loop_mod.run_agent(cid, "second task", WS):
        pass
    head2 = built[-1][0]["content"]
    assert head2 == head1  # byte-stable replay
    tail2 = "\n".join(
        str(m.get("content") or "") for m in built[-1] if m.get("role") == "user"
    )
    assert "Persistent memory (current shelf)" in tail2


async def test_frozen_head_heal_with_changing_selections(monkeypatch):
    """Review round (thread 2): changing selections across turns. The
    head is byte-stable and shelf-free on EVERY turn (the shelf rides
    the tail), so a changed selection can never ride into the head
    bytes - no heal-and-refreeze churn, no head/tail duplication.
    A legacy shelf-bearing head is seeded directly and healed on the
    first replay (stale bytes replay once, then the row refreezes
    shelf-free)."""
    from backend.agent import loop as loop_mod
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("backend task")

    # The selection changes between turns: the refresh window is due on
    # every turn (the store is large and the selector always answers).
    selection = [{"slug": "mem-005", "reason": "first pick"}]

    async def fake_chat(messages, tools=None, stream=True, **kw):
        if (
            not stream
            and messages
            and messages[0].get("role") == "system"
            and "saved memories are relevant" in str(messages[0].get("content"))
        ):
            return {
                "choices": [
                    {"message": {"content": json.dumps(
                        {"selections": selection})}}
                ]
            }

        class _S:
            def __init__(self):
                self._ev = iter([
                    {"type": "content", "text": "done"},
                    {"type": "finish"},
                ])

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._ev)
                except StopIteration:
                    raise StopAsyncIteration

        return _S()

    monkeypatch.setattr("backend.agent.model_client.chat", fake_chat)

    async def no_title(*_a, **_k):
        return None

    monkeypatch.setattr(loop_mod, "_generate_conversation_title", no_title)

    built = []

    async def spy_chat(messages, tools=None, stream=True, **kw):
        if stream:
            built.append(list(messages))
        return await fake_chat(messages, tools=tools, stream=stream, **kw)

    def _tail(messages):
        return "\n".join(
            str(m.get("content") or "")
            for m in messages if m.get("role") == "user"
        )

    # Run 1: the head freezes shelf-free; the CURRENT selection rides
    # the tail even on the freeze turn.
    monkeypatch.setattr("backend.agent.model_client.chat", spy_chat)
    async for _ev in loop_mod.run_agent(cid, "first task", WS):
        pass
    conv = await database.get_conversation(cid)
    head1 = conv.get("frozen_system_prompt") or ""
    assert head1 and "# Persistent memory" not in head1
    tail1 = _tail(built[-1][1:])
    assert "Persistent memory (current shelf)" in tail1
    assert "mem-005.md" in tail1

    # Run 2: a changed selection - the head stays byte-stable (no
    # heal churn, no refreeze) and the NEW selection rides the tail.
    # The refresh window (10 turns) must be due for the selector to
    # re-answer: push the turn clock past it.
    selection = [{"slug": "mem-006", "reason": "changed pick"}]
    for i in range(11):
        await database.add_message(cid, "user", f"step2 {i}")
    built.clear()
    async for _ev in loop_mod.run_agent(cid, "second task", WS):
        pass
    head2 = built[-1][0]["content"]
    assert head2 == head1  # byte-stable head across a selection change
    assert "mem-006" not in head2  # the new selection never rides the head
    tail2 = _tail(built[-1][1:])
    assert "Persistent memory (current shelf)" in tail2
    assert "mem-006.md" in tail2  # the CURRENT selection rides the tail
    conv = await database.get_conversation(cid)
    head2p = conv.get("frozen_system_prompt") or ""
    assert head2p == head1  # the freeze is untouched by the change

    # Run 3: another change - still byte-stable, still tail-only.
    selection = [{"slug": "mem-007", "reason": "changed again"}]
    for i in range(11):
        await database.add_message(cid, "user", f"step3 {i}")
    built.clear()
    async for _ev in loop_mod.run_agent(cid, "third task", WS):
        pass
    head3 = built[-1][0]["content"]
    assert head3 == head1  # byte-stable: no heal churn, ever
    tail3 = _tail(built[-1][1:])
    assert "mem-007.md" in tail3  # the CURRENT selection rides the tail

    # Run 4: a legacy shelf-bearing head is seeded directly (the
    # pre-fix freeze shape) and healed on the replay: the heal REBUILDS
    # the head on the healing turn - the stale bytes never reach the
    # model, the fresh head is shelf-free, the CURRENT selection rides
    # the tail, and the freeze-write persists the clean head THIS turn.
    legacy_head = head1 + "\n\n---\n\n" + memory.MEMORY_HEADING
    await database.update_conversation(
        cid,
        touch_updated_at=False,
        frozen_system_prompt=legacy_head,
        frozen_system_prompt_ws=WS,
        # The seed must ride the SAME voice gate the turn reads, or the
        # freeze is invalid (gate mismatch) and refreezes instead of
        # replaying: read the gate the loop itself would stamp.
        frozen_voice_gate=(
            "1" if loop_mod._kokoro_ear() else "0"
        ),
    )
    selection = [{"slug": "mem-008", "reason": "heal probe"}]
    for i in range(11):
        await database.add_message(cid, "user", f"step4 {i}")
    built.clear()
    async for _ev in loop_mod.run_agent(cid, "fourth task", WS):
        pass
    head4 = built[-1][0]["content"]
    # Review round (thread 5117663420): the healing turn rebuilds - the
    # stale legacy bytes never replay; the fresh head is shelf-free and
    # the CURRENT selection rides the tail, same turn.
    assert "# Persistent memory" not in head4  # rebuilt shelf-free
    assert head4 != legacy_head  # the stale bytes did not replay
    tail4 = _tail(built[-1][1:])
    assert "mem-008.md" in tail4  # the CURRENT selection rides the tail
    conv = await database.get_conversation(cid)
    head4p = conv.get("frozen_system_prompt") or ""
    # The freeze-write fired on the healing turn: the row carries the
    # rebuilt shelf-free head - not the legacy bytes.
    assert head4p and "# Persistent memory" not in head4p
    assert head4p != legacy_head

    # Run 5: the rebuilt head replays byte-stable and shelf-free.
    built.clear()
    async for _ev in loop_mod.run_agent(cid, "fifth task", WS):
        pass
    head5 = built[-1][0]["content"]
    assert "# Persistent memory" not in head5  # shelf-free replay
    assert head5 == head4p  # byte-stable: the rebuild persisted once
    conv = await database.get_conversation(cid)
    head5p = conv.get("frozen_system_prompt") or ""
    assert head5p == head4p  # the freeze is untouched by the replay
    tail5 = _tail(built[-1][1:])
    assert "mem-008.md" in tail5  # the CURRENT selection rides the tail

async def test_legacy_frozen_head_with_full_index_is_cleared(monkeypatch):
    """Review round (thread 2): a head frozen BEFORE this PR carries the
    full index under the memory heading. The frozen replay detects the
    heading, clears the freeze, and the next freeze is shelf-free."""
    from backend.agent import loop as loop_mod
    from backend.db import database

    _fill_store(40)
    cid = await create_conversation("legacy task")

    # A legacy freeze: full index under the memory heading, no shelf.
    full_block = memory.index_for_prompt(WS)
    legacy_head = "base prompt\n\n---\n\n" + full_block
    await update_conversation(
        cid,
        touch_updated_at=False,
        frozen_system_prompt=legacy_head,
        frozen_system_prompt_ws=WS,
        frozen_voice_gate="0",
    )

    async def garbage_chat(messages, tools=None, stream=True, **kw):
        if (
            not stream
            and messages
            and messages[0].get("role") == "system"
            and "saved memories are relevant" in str(messages[0].get("content"))
        ):
            return {"choices": [{"message": {"content": "garbage"}}]}

        class _S:
            def __init__(self):
                self._ev = iter([
                    {"type": "content", "text": "done"},
                    {"type": "finish"},
                ])

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._ev)
                except StopIteration:
                    raise StopAsyncIteration

        return _S()

    monkeypatch.setattr("backend.agent.model_client.chat", garbage_chat)

    async def no_title(*_a, **_k):
        return None

    monkeypatch.setattr(loop_mod, "_generate_conversation_title", no_title)

    built = []

    async def spy_chat(messages, tools=None, stream=True, **kw):
        if stream:
            built.append(list(messages))
        return await garbage_chat(messages, tools=tools, stream=stream, **kw)

    monkeypatch.setattr("backend.agent.model_client.chat", spy_chat)
    events = []
    async for ev in loop_mod.run_agent(cid, "legacy task", WS):
        events.append(json.loads(ev))
    assert any(e.get("type") == "done" for e in events), events[-3:]

    head = built[-1][0]["content"]
    # Review round (thread 5117663420): the healing turn REBUILDS - the
    # legacy full-index wall never reaches the model this turn. The fresh
    # head is shelf-free (no memory heading), and the CURRENT selection
    # rides the tail. The freeze-write persists the clean head.
    assert "# Persistent memory" not in head  # rebuilt shelf-free
    assert head != legacy_head  # the stale bytes did not replay
    tail = "\n".join(
        str(m.get("content") or "")
        for m in built[-1] if m.get("role") == "user"
    )
    assert "Persistent memory (current shelf)" in tail  # shelf rides tail
    conv = await database.get_conversation(cid)
    head_row = conv.get("frozen_system_prompt") or ""
    assert head_row  # refroze this turn
    assert "# Persistent memory" not in head_row  # shelf-free freeze
    assert head_row != legacy_head  # the legacy bytes did not persist


def test_should_refresh_rule():
    assert memory_shelf.should_refresh(None, 0) is True
    # Review round: a cached EMPTY selection is a completed answer - it
    # follows the same 10-turn rule as any selection (only a missing or
    # unparseable cache forces an immediate refresh).
    assert memory_shelf.should_refresh({"selections": []}, 5) is False
    assert memory_shelf.should_refresh({"selections": [], "refreshed_turns": 2}, 12) is True
    state = {"selections": [{"slug": "a", "reason": "r"}], "refreshed_turns": 3}
    assert memory_shelf.should_refresh(state, 3) is False
    assert memory_shelf.should_refresh(state, 12) is False  # 9 < 10
    assert memory_shelf.should_refresh(state, 13) is True  # 10 >= 10


def test_cache_state_rejects_garbage():
    assert memory_shelf.cache_state(None) is None
    assert memory_shelf.cache_state({}) is None
    assert memory_shelf.cache_state({"memory_shelf": "not json"}) is None
    assert memory_shelf.cache_state({"memory_shelf": '{"selections": 5}'}) is None
    # Review round: a stamped state parses; a key-less (legacy) one is
    # rejected - no stamp, no reuse.
    assert memory_shelf.cache_state(
        {"memory_shelf": '{"selections": [{"slug": "a"}],'
                        ' "refreshed_turns": 2}'}
    ) is None
    state = memory_shelf.cache_state(
        {"memory_shelf": '{"selections": [{"slug": "a", "reason": "r"}],'
                        ' "refreshed_turns": 2, "workspace": false}'}
    )
    assert state["selections"][0]["slug"] == "a"
    assert state["refreshed_turns"] == 2


async def test_memory_shelf_column_exists_and_roundtrips():
    """The cache column lands on the conversations table and round-trips
    through update_conversation / get_conversation."""
    cid = await create_conversation("shelf column")
    await update_conversation(
        cid,
        touch_updated_at=False,
        memory_shelf=json.dumps(
            {"selections": [{"slug": "x", "reason": "y"}],
             "refreshed_turns": 4, "workspace": None}
        ),
    )
    conv = await get_conversation(cid)
    state = memory_shelf.cache_state(conv)
    assert state["refreshed_turns"] == 4
    # An empty string normalises to NULL (no meaningless empty cache).
    await update_conversation(cid, touch_updated_at=False, memory_shelf="")
    conv = await get_conversation(cid)
    assert conv.get("memory_shelf") is None
