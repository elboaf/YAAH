"""#1469 - keep the agent alive: the live-tail prune on context overflow.

The owner's two death screenshots:

1. A chat at ~262k died with "the automatic folds could not free enough
   space" - the tail-dominant shape: this turn's own tool results fill
   the window, so folding HISTORY cannot help.
2. The AA loop (scheduled fires run memory-off, include_history=False)
   died repeatedly with "this run has no history to fold (memory off)"
   after ~99 tool calls - no history exists at all, folds are moot, and
   the turn gave up with no recovery action.

The fix: on a ModelContextExceeded, stub the OLDEST live tool results in
place (full results stay persisted in the database), charge the same
bounded counters the folds use, and retry the request. The assistant/
tool pairing is untouched (only content shrinks), the newest results stay
whole, and every existing give-up path still settles when nothing is
prunable.

Slices:
  1. unit: _prune_old_tool_results - oldest-first, pairing intact,
     newest kept whole, no-op under target, images dropped with stub.
  2. end-to-end (memory off): the AA-loop death shape - overflow after
     tool results accumulated, prune retries, turn completes.
  3. end-to-end (history on, < 2 rounds): nothing to fold, but the tail
     is prunable - the turn survives instead of dying.
  4. bound: a prune that frees nothing still settles with the clear
     message (no infinite loop).
"""
import json

import pytest

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.agent import context_window as _cw
from backend.agent import loop as agent_loop
from backend.agent import model_client as mc
from backend.agent.config import load_config
from backend.db.database import (
    add_message,
    create_conversation,
    get_conversation,
    get_messages,
    set_conversation_usage,
)


def _small_window(monkeypatch, window: int = 128_000):
    cfg = dict(load_config())
    cfg["model_context"] = {"m": {"context_window": window}}
    cfg["model"] = "m"
    cfg["completion_verifier"] = False
    monkeypatch.setattr(agent_loop, "load_config", lambda: dict(cfg))
    _engine.reset_ratio_state()
    _cw.reset_learned_windows()
    agent_loop._compaction_last_fold_tokens.clear()
    agent_loop._compaction_breakers.clear()


def _tool_call(name, args, call_id):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def sse_stream(*events):
    async def it():
        for e in events:
            yield e

    return it()


class StepClient:
    """Scripted model client (same shape as the #1191 suite). Records
    every prompt it receives."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls: list[list] = []
        self.summary_calls = 0

    async def chat(self, messages, tools=None, stream=False, model="",
                   effort="", **kwargs):
        if not stream:
            self.summary_calls += 1
            return {
                "choices": [
                    {"message": {"content": "<summary>PRUNED_MARKER</summary>"}}
                ]
            }
        self.calls.append([dict(m) for m in messages])
        step = self.steps.pop(0)
        if step[0] == "overflow":
            _, req, limit = step
            raise mc.ModelContextExceeded(
                f"Model API error 400: request ({req} tokens) exceeds the "
                f"available context size ({limit} tokens)",
                request_tokens=req,
                limit=limit,
            )
        events = [{"type": "model_call", "provider": "fake", "model": "m"}]
        kind = step[0]
        if kind == "tool":
            _, name, args, call_id = step
            events.append({"type": "tool_calls", "tool_calls": [_tool_call(name, args, call_id)]})
            events.append({"type": "finish", "reason": "tool_calls"})
        else:
            _, text = step
            events.append({"type": "content", "text": text})
            events.append({"type": "finish", "reason": "stop"})
        return sse_stream(*events)

    def has_image_parts(self, messages):
        return False


def _tool_contents(messages):
    return [
        m.get("content")
        for m in messages
        if m.get("role") == "tool"
    ]


# --------------------------------------------------- slice 1: the pruner


def test_prune_stubs_oldest_first_and_keeps_pairing():
    """Oldest results stub first; the newest round (oversized results
    included) stays whole; the ordered result ids exactly match the
    original assistant calls (review #1470: the fixture is validly
    paired across rounds, and the assertion is an exact match - not a
    nonempty check)."""
    big = "x" * 50_000
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "go"},
        # Round 1: two big results, both prunable.
        {"role": "assistant", "content": None, "tool_calls": [
            _tool_call("bash", {"cmd": "a"}, "c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": big},
        {"role": "assistant", "content": None, "tool_calls": [
            _tool_call("bash", {"cmd": "b"}, "c2")]},
        {"role": "tool", "tool_call_id": "c2", "content": big},
        # Round 2 (the newest): parallel calls, OVERSIZED results - the
        # size guard alone would stub them; only the newest-round rule
        # keeps them whole.
        {"role": "assistant", "content": None, "tool_calls": [
            _tool_call("bash", {"cmd": "c"}, "c3"),
            _tool_call("bash", {"cmd": "d"}, "c4")]},
        {"role": "tool", "tool_call_id": "c3", "content": big},
        {"role": "tool", "tool_call_id": "c4", "content": "tiny result"},
    ]
    n = agent_loop._prune_old_tool_results(messages, keep_chars=1_000)
    assert n == 2
    contents = _tool_contents(messages)
    # The oldest two are stubbed; the newest round is untouched.
    assert contents[0] == agent_loop.PRUNE_STUB_NOTE
    assert contents[1] == agent_loop.PRUNE_STUB_NOTE
    assert contents[2] == big
    assert contents[3] == "tiny result"
    # Pairing: the ordered result ids exactly match the assistant calls.
    call_ids = [
        tc["id"] for m in messages if m.get("role") == "assistant"
        for tc in (m.get("tool_calls") or [])
    ]
    result_ids = [
        m.get("tool_call_id") for m in messages if m.get("role") == "tool"
    ]
    assert result_ids == call_ids
    assert len(contents) == 4


def test_prune_noop_under_target():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "content": "small"},
    ]
    assert agent_loop._prune_old_tool_results(messages, keep_chars=10_000) == 0
    assert messages[0]["content"] == "small"


def test_prune_drops_image_parts_with_the_stub():
    big = [{"type": "text", "text": "y" * 50_000},
           {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]
    messages = [
        {"role": "tool", "tool_call_id": "c1", "content": big},
        {"role": "tool", "tool_call_id": "c2", "content": "keep me"},
    ]
    n = agent_loop._prune_old_tool_results(messages, keep_chars=100)
    assert n == 1
    assert messages[0]["content"] == agent_loop.PRUNE_STUB_NOTE
    assert messages[1]["content"] == "keep me"


def test_prune_leaves_small_results_alone():
    """A result already at or under the target is never stubbed."""
    messages = [
        {"role": "tool", "tool_call_id": "c1", "content": "z" * 100},
        {"role": "tool", "tool_call_id": "c2", "content": "z" * 100},
    ]
    # keep_chars forces pruning to run, but both results are under the
    # per-result target: nothing may change.
    n = agent_loop._prune_old_tool_results(
        messages, keep_chars=10,
    )
    assert n == 0
    assert messages[0]["content"] == "z" * 100


# --------------------------------------- slice 2: memory off (AA loop)


@pytest.mark.asyncio
async def test_memory_off_overflow_prunes_tail_and_completes(monkeypatch):
    """THE AA-loop death shape: memory off, the turn makes tool calls,
    the provider overflows, the tail is pruned, and the turn completes -
    instead of dying with 'no history to fold'."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1469-memoff", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")

    # The AA-loop shape: tool results accumulate over TWO rounds, then
    # the provider overflows on the third call - the first round's
    # results are older-round candidates, the newest round stays whole.
    client = StepClient([
        ("tool", "read_file", {"path": "a " + "x" * 60_000}, "c0"),
        ("tool", "read_file", {"path": "b " + "x" * 60_000}, "c1"),
        ("overflow", 262_197, 50_000),
        ("text", "done"),
    ])
    # The scripted window resolves to a derived target; pin the fixed
    # one so this slice tests the prune mechanics, not the derivation
    # (the derivation gets its own test below). The scripted overflow's
    # reported limit is arbitrary test data: 50k tokens derives a
    # 90k-char target, under this prompt's ~140k size, so the prune
    # path runs (a barely-over-limit overflow would legitimately
    # derive a target the prompt already fits under).
    monkeypatch.setattr(agent_loop, "TOOL_RESULT_PRUNE_TARGET_CHARS", 4_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    assert any(e["type"] == "done" for e in out), [
        e for e in out if e["type"] == "error"
    ]
    assert not any(e["type"] == "error" for e in out)
    # The note announces the prune.
    notes = [e for e in out if e.get("type") == "note"]
    assert any("pruned" in n.get("text", "").lower() for n in notes), notes
    # The retry prompt (the call AFTER the overflow) carries the stub:
    # the pruned tool results are stubs, not the full 60k-char bodies.
    retry = client.calls[-1]
    assert any(
        agent_loop.PRUNE_STUB_NOTE in str(m.get("content") or "")
        for m in retry if m.get("role") == "tool"
    ), "the retry prompt kept the full tool results"
    # And the STUBBED round-1 result shrank: the rejected prompt held
    # the full 60k body, the retry holds the stub in its place.
    def _chars(msgs):
        return sum(
            len(str(m.get("content") or "")) for m in msgs
        )
    rejected = client.calls[2]  # the call the overflow fired on
    assert _chars(retry) < _chars(rejected)
    # #1040 holds: memory off never writes a watermark, and no summary
    # call ran (the prune is free - no LLM involved).
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None
    assert client.summary_calls == 0


# --------------------------------- slice 3: history on, nothing to fold


@pytest.mark.asyncio
async def test_history_path_unchanged_fold_still_runs(monkeypatch):
    """Negative control for the prune's scope: with history on and enough
    rounds, the reactive fold path is UNCHANGED by #1469 - the fold runs,
    commits, and the retry completes. The prune only fires when there is
    nothing to fold (memory off) or the tail dominates a folded prompt;
    it must never pre-empt a working fold."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1469-foldpath", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(6):
        await add_message(cid, "assistant", f"worked on part {i} " + "w" * 800)
        await add_message(cid, "user", f"next please {i} " + "u" * 200)
    await set_conversation_usage(cid, 200_000, "m")

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    assert any(e["type"] == "done" for e in out), [
        e for e in out if e["type"] == "error"
    ]
    folds = [e for e in out if e.get("type") == "compaction"]
    assert folds, "the reactive fold never ran"
    # The fold path, not the prune: no prune note.
    notes = [e for e in out if e.get("type") == "note"]
    assert not any("pruned" in n.get("text", "").lower() for n in notes), notes


# ---------------------------------------------------- slice 4: the bound


@pytest.mark.asyncio
async def test_prune_bound_stops_with_a_clear_message(monkeypatch):
    """A provider that overflows forever and a tail with nothing left to
    prune: the turn still settles with the clear message (no infinite
    loop). One tool result, already small - the prune is a no-op, so the
    settle paths run."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1469-bound", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")

    client = StepClient([("overflow", 262_197, 262_144)] * 20)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    errors = [e for e in out if e["type"] == "error"]
    assert errors and "context window" in errors[0]["message"].lower()
    assert not any(e["type"] == "done" for e in out)
    # Bounded: the memory-off path makes at most the initial call plus
    # one prune retry before settling (nothing prunable -> immediate
    # settle after the first overflow).
    assert len(client.calls) <= 3


@pytest.mark.asyncio
async def test_full_results_stay_persisted(monkeypatch):
    """The prune is context-only: the database keeps the full tool
    results (review/export untouched)."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1469-persist", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")

    # The AA-loop shape: tool results accumulate first, THEN the provider
    # overflows - the prune fires on the accumulated tail.
    client = StepClient([
        ("tool", "read_file", {"path": "a " + "x" * 60_000}, "c0"),
        ("tool", "read_file", {"path": "b " + "x" * 60_000}, "c1"),
        ("tool", "read_file", {"path": "c " + "x" * 60_000}, "c2"),
        ("overflow", 262_197, 50_000),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    assert any(e["type"] == "done" for e in out)
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r.get("role") == "tool"]
    assert tool_rows, "no tool row persisted"
    for r in tool_rows:
        assert agent_loop.PRUNE_STUB_NOTE not in str(r.get("content") or ""), (
            "the pruned stub leaked into the persisted row"
        )

# ------------------------------- slice 1b: review #1470 round additions


def test_prune_newest_round_oversized_stays_whole():
    """Review #1470 (the Major finding): a prompt that overflows before
    any tool output must NOT stub the newest round. An 8k system prompt
    plus one round of 20k results: the prune returns 0 and both newest
    results keep their full content."""
    messages = [
        {"role": "system", "content": "s" * 8_000},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [
            _tool_call("read_file", {"path": "a"}, "c1"),
            _tool_call("read_file", {"path": "b"}, "c2")]},
        {"role": "tool", "tool_call_id": "c1", "content": "x" * 20_000},
        {"role": "tool", "tool_call_id": "c2", "content": "y" * 20_000},
    ]
    n = agent_loop._prune_old_tool_results(messages)
    assert n == 0
    assert messages[3]["content"] == "x" * 20_000
    assert messages[4]["content"] == "y" * 20_000


def test_prune_image_bearing_result_is_a_candidate():
    """Review #1470 (Minor): a view_image result (short text + a large
    image_url part) is prunable even though its TEXT is under the
    target - and the image counts in the estimate, so pruning it is
    progress the stop condition sees."""
    img = [{"type": "text", "text": "look"},
           {"type": "image_url",
            "image_url": {"url": "data:image/png;base64," + "A" * 200_000}}]
    messages = [
        {"role": "tool", "tool_call_id": "c1", "content": img},
        {"role": "assistant", "content": None, "tool_calls": [
            _tool_call("read_file", {"path": "b"}, "c2")]},
        {"role": "tool", "tool_call_id": "c2", "content": "newest"},
    ]
    n = agent_loop._prune_old_tool_results(messages)
    assert n == 1
    assert messages[0]["content"] == agent_loop.PRUNE_STUB_NOTE
    assert messages[2]["content"] == "newest"


def test_prune_skips_existing_stubs():
    """Review #1470: a result already stubbed is never re-stubbed (its
    saved chars would go negative and inflate the progress estimate)."""
    messages = [
        {"role": "tool", "tool_call_id": "c1",
         "content": agent_loop.PRUNE_STUB_NOTE},
        {"role": "assistant", "content": None, "tool_calls": [
            _tool_call("read_file", {"path": "b"}, "c2")]},
        {"role": "tool", "tool_call_id": "c2", "content": "q" * 50_000},
    ]
    n = agent_loop._prune_old_tool_results(messages)
    assert n == 0  # only the newest (untouchable) result is over target


def test_prune_relaxed_target_stubs_moderate_accumulation():
    """Review #1470 (re-check, Moderate shape): the bot's isolated run -
    99 results of 3,900 chars, newest round protected - pruned NOTHING
    under the fixed 4k per-result cutoff. With the overflow caller's
    relaxed per-result target (the stub note's length) every older
    moderate result becomes a candidate and the prune stops as soon as
    the derived prompt target is met."""
    messages = [{"role": "system", "content": "sys"}]
    for i in range(99):
        messages.append({
            "role": "tool", "tool_call_id": f"c{i}",
            "content": "x" * 3_900,
        })
    messages.append({"role": "assistant", "content": None, "tool_calls": [
        _tool_call("read_file", {"path": "new"}, "cnew")]})
    messages.append({
        "role": "tool", "tool_call_id": "cnew", "content": "newest result"})
    n = agent_loop._prune_old_tool_results(
        messages, keep_chars=100_000,
        per_result_target=len(agent_loop.PRUNE_STUB_NOTE),
    )
    assert n > 0  # the fixed-cutoff shape pruned zero here
    # Oldest-first: the first result is stubbed, the newest is untouched.
    assert messages[1]["content"] == agent_loop.PRUNE_STUB_NOTE
    assert messages[-1]["content"] == "newest result"


@pytest.mark.asyncio
async def test_rejection_derived_target_exceeds_fixed_floor(monkeypatch):
    """Review #1470 (re-check, the target finding): a big-window prompt
    that barely overflowed must NOT stub every eligible older result -
    the rejection-reported limit drives the target above the fixed 4k,
    so ONE stub frees enough and the retry completes."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1470-derived", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")

    # One old round (60k result), then the newest round, then the
    # provider rejects the ~15k-token prompt against a 15,500-token
    # limit: the rejection-derived target is 15,500 * 2.0 * 0.9 =
    # 27,900 chars - far above the 4k fixed floor. One 60k stub gets
    # the retry prompt under the target.
    client = StepClient([
        ("tool", "read_file", {"path": "a " + "x" * 60_000}, "c0"),
        ("tool", "read_file", {"path": "b " + "x" * 6_000}, "c1"),
        ("overflow", 15_000, 15_500),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    assert any(e["type"] == "done" for e in out), [
        e for e in out if e["type"] == "error"
    ]
    # Limited pruning: exactly the ONE older over-floor result was
    # stubbed; the newest round (both results) stayed whole.
    retry = client.calls[-1]
    stubs = [
        m for m in retry
        if m.get("role") == "tool"
        and m.get("content") == agent_loop.PRUNE_STUB_NOTE
    ]
    assert len(stubs) == 1, [m.get("content") for m in retry if m.get("role") == "tool"]
    newest = [
        str(m.get("content")) for m in retry if m.get("role") == "tool"
    ]
    assert "x" * 60_000 not in newest
    assert any("b " + "x" * 6_000 in c for c in newest), newest


@pytest.mark.asyncio
async def test_memory_off_budget_exhausted_reports_prune_not_folds(monkeypatch):
    """Review #1470 (Minor): after three prune recoveries the outer
    bound guard fires - with memory off it must report the PRUNE budget
    exhausted, never 'the automatic folds could not free enough space'
    (memory off never folds)."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1469-memoff-msg", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")

    # The bound-guard shape: two big rounds accumulate, then every
    # call overflows while fresh results keep arriving - the prune keeps
    # succeeding (each retry's newest round is protected, the round
    # before it is stubbed), the turn counters reach the bound, and the
    # outer guard settles. With memory off it must report the PRUNE
    # budget (memory off never folds; the old code reported 'folds could
    # not free space').
    client = StepClient([
        ("tool", "read_file", {"path": "a " + "x" * 60_000}, "c0"),
        ("tool", "read_file", {"path": "b " + "x" * 60_000}, "c1"),
        ("overflow", 262_197, 50_000),   # prune 1 (stub c0; c1 protected)
        ("tool", "read_file", {"path": "c " + "x" * 60_000}, "c2"),
        ("overflow", 262_197, 50_000),   # prune 2 (stub c1; c2 protected)
        ("tool", "read_file", {"path": "d " + "x" * 60_000}, "c3"),
        ("overflow", 262_197, 50_000),   # prune 3 (stub c2) - turn bound
        ("tool", "read_file", {"path": "e " + "x" * 60_000}, "c4"),
        ("overflow", 262_197, 50_000),   # bound guard fires (turn = 3)
    ])
    # Pin the fixed target: the derived ceiling (window * rate) sits
    # ABOVE the scripted prompt's char size, so the derivation's
    # early-out would mask the bound path this slice exists to test.
    monkeypatch.setattr(agent_loop, "TOOL_RESULT_PRUNE_TARGET_CHARS", 4_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    errors = [e for e in out if e["type"] == "error"]
    assert errors, "the turn never settled"
    msg = errors[0]["message"].lower()
    assert "pruning" in msg or "prune" in msg, (
        f"the settle reported folds, not the prune budget: {msg}"
    )
    assert "folds" not in msg, msg


@pytest.mark.asyncio
async def test_missing_rejection_limit_still_prunes_limited(monkeypatch):
    """Review #1470 (re-check): when the provider omits the limit, the
    target derives from the RESOLVED window (capped by the fixed 4k only
    when the window itself is unknown) - a large window prompt is NOT
    stubbed wholesale. Two eligible older results with SHORT arguments:
    pruning stops after the first stub (the target is exceeded before
    the second is reached), and the retry prompt still carries the
    second result's text."""
    _small_window(monkeypatch, window=64_000)
    cid = await create_conversation("1470-no-limit", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")

    # Two eligible older rounds (each result 6k chars, well over the
    # 4k floor - the relaxed per-result pass makes them candidates),
    # then a limit-omitting overflow (request 10k tokens, limit None).
    # With the fixed floor pinned, stubbing a alone drops the prompt
    # under the target: the loop STOPS and b survives - pruning is
    # limited, never "stub every eligible older result".
    client = StepClient([
        ("tool", "read_file", {"path": "a " + "x" * 6_000}, "c0"),
        ("tool", "read_file", {"path": "b " + "x" * 6_000}, "c1"),
        ("overflow", 10_000, None),   # limit omitted -> window-derived
        ("text", "done"),
    ])
    # Pin the fixed floor: the derived target (64k window -> ~107k
    # chars) sits ABOVE this prompt's size, so the pruner's total
    # <= keep_chars early-out would stub nothing and mask the shape
    # this slice tests. The floor is what an unknown-window provider
    # leaves behind - and the finding's ask: even at the floor, the
    # newest-round guard plus the stop-early loop keep the test below.
    monkeypatch.setattr(agent_loop, "TOOL_RESULT_PRUNE_TARGET_CHARS", 4_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    assert any(e["type"] == "done" for e in out), [
        e for e in out if e["type"] == "error"
    ]
    retry = client.calls[-1]
    stubs = [
        m for m in retry
        if m.get("role") == "tool"
        and m.get("content") == agent_loop.PRUNE_STUB_NOTE
    ]
    # LIMITED pruning: exactly ONE of the TWO older results was stubbed -
    # the loop stops the moment the target is met, so the second older
    # result (b) survives. The newest round never gets stubbed at all.
    assert len(stubs) == 1, [
        m.get("content") for m in retry if m.get("role") == "tool"
    ]
    tool_texts = [str(m.get("content")) for m in retry if m.get("role") == "tool"]
    assert any("b " + "x" * 6_000 in c for c in tool_texts), tool_texts


@pytest.mark.asyncio
async def test_window_capped_target_stubs_wholesale_when_fixed_prompt_exceeds(monkeypatch):
    """Review #1470 (re-check, bot's correction 1): when the provider
    omits the limit AND the window resolves, the derived target is
    capped at the fixed 4k - capacity, not the rejected prompt's size.
    A fixed prompt over that cap stubs EVERY eligible older result.
    Pinned here with FOUR eligible results (60k each): all four stub,
    the newest round stays whole, the turn completes. This is the
    documented shape of the floor - the test exists so the behavior
    cannot drift silently."""
    _small_window(monkeypatch, window=64_000)
    cid = await create_conversation("1470-wholesale", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")
    steps = []
    for i in range(4):
        steps.append(("tool", "read_file", {"path": f"r{i} " + "x" * 60_000}, f"c{i}"))
    steps.append(("tool", "read_file", {"path": "newest " + "x" * 6_000}, "cn"))
    steps.append(("overflow", 10_000, None))   # limit omitted -> window path
    steps.append(("text", "done"))
    client = StepClient(steps)
    monkeypatch.setattr(agent_loop, "TOOL_RESULT_PRUNE_TARGET_CHARS", 4_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    assert any(e["type"] == "done" for e in out), [
        e for e in out if e["type"] == "error"
    ]
    retry = client.calls[-1]
    stubs = sum(
        1 for m in retry
        if m.get("role") == "tool" and m.get("content") == agent_loop.PRUNE_STUB_NOTE
    )
    assert stubs == 4, f"wholesale shape: expected 4 stubs, got {stubs}"
    tool_texts = [str(m.get("content")) for m in retry if m.get("role") == "tool"]
    assert any("newest " + "x" * 6_000 in c for c in tool_texts), (
        "the newest round must stay whole", tool_texts
    )


@pytest.mark.asyncio
async def test_stop_early_proof_two_eligible_older_one_protected(monkeypatch):
    """Review #1470 (re-check, the bot's demand on the limited-prune
    test): a genuine stop-early proof needs TWO eligible older results
    AND a protected newest round, with a target the estimated prompt
    reaches after ONE stub. The rejection-derived target does exactly
    that: the provider names a 205k-token limit (2.0 chars/token * 0.9
    -> a 369,000-char target) that the measured ~378k-char prompt
    barely overflowed. One stub of the oldest result (clipped to
    MAX_TOOL_RESULT_CHARS, saves ~19.8k chars) lands the estimate
    under the target and the loop STOPS - b (an eligible older result,
    NOT the newest round) survives. The pinned 4k floor cannot show
    this shape: the system prompt alone exceeds it, so the floor
    stubs every eligible result regardless of early stopping."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1470-stopearly", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")
    client = StepClient([
        ("tool", "read_file", {"path": "a " + "x" * 100_000}, "c0"),
        ("tool", "read_file", {"path": "b " + "x" * 100_000}, "c1"),
        ("tool", "read_file", {"path": "newest " + "x" * 100_000}, "cn"),
        # Tool results clip at MAX_TOOL_RESULT_CHARS (20k), so one stub
        # saves ~19.8k chars. The limit is tuned to the measured prompt
        # (~378k chars under the redirected test config): the estimate
        # sits 9.2k ABOVE the derived 369k-char target before the retry
        # and under it after ONE stub - the early stop is the proof the
        # loop is limited, not wholesale. The second eligible older
        # result (b) is never reached.
        ("overflow", 400_000, 205_000),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    assert any(e["type"] == "done" for e in out), [
        e for e in out if e["type"] == "error"
    ]
    retry = client.calls[-1]
    stubs = [
        m for m in retry
        if m.get("role") == "tool"
        and m.get("content") == agent_loop.PRUNE_STUB_NOTE
    ]
    # LIMITED pruning: exactly ONE of the older results was stubbed -
    # the loop stops the moment the target is met.
    assert len(stubs) == 1, [
        (m.get("tool_call_id"), str(m.get("content"))[:60])
        for m in retry if m.get("role") == "tool"
    ]
    by_id = {
        m.get("tool_call_id"): str(m.get("content"))
        for m in retry if m.get("role") == "tool"
    }
    # The stubbed one is the OLDEST (a); b survives with its full
    # clipped body - its survival is the early stop, and the newest
    # round (cn) is a separate, protected round.
    assert by_id["c0"] == agent_loop.PRUNE_STUB_NOTE, by_id
    assert by_id["c1"] != agent_loop.PRUNE_STUB_NOTE
    # The surviving body is a clipped "File not found: b ..." on
    # Windows/Linux, but on Linux a ~200k-char path overflows the
    # 255-byte name limit and read_file's exists() check raises
    # ENAMETOOLONG instead ({"error": "OSError: [Errno 36] ..."}),
    # carrying the FULL workspace path (/srv/home/herp/b xxxx...).
    # The stored result is clipped at MAX_TOOL_RESULT_CHARS (20k), so
    # the full argument never survives either platform - but the
    # argument's own head does: assert the result is an error body
    # carrying the "b " + x-run argument right after the path prefix,
    # in whatever error shape the platform produced.
    import re
    assert re.search(r'"error": "(File not found|OSError).*b (x+)', by_id["c1"]), by_id["c1"][:200]
    assert by_id["cn"] != agent_loop.PRUNE_STUB_NOTE
    assert re.search(r'"error": "(File not found|OSError).*newest (x+)', by_id["cn"]), by_id["cn"][:200]
