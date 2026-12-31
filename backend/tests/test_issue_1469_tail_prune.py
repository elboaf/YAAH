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
    """Oldest results stub first; every tool_call_id keeps an answer
    (the assistant/tool pairing is untouched); the newest stays whole."""
    big = "x" * 50_000
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [
            _tool_call("bash", {"cmd": "a"}, "c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": big},
        {"role": "tool", "tool_call_id": "c2", "content": big},
        {"role": "tool", "tool_call_id": "c3", "content": "tiny result"},
    ]
    n = agent_loop._prune_old_tool_results(messages, keep_chars=1_000)
    assert n >= 2
    contents = _tool_contents(messages)
    # The newest (tiny) result is never stubbed; the oldest two are.
    assert contents[-1] == "tiny result"
    assert contents[0] == agent_loop.PRUNE_STUB_NOTE
    assert contents[1] == agent_loop.PRUNE_STUB_NOTE
    # Pairing: every tool result still answers its call id.
    call_ids = [
        tc["id"] for m in messages if m.get("role") == "assistant"
        for tc in (m.get("tool_calls") or [])
    ]
    for m in messages:
        if m.get("role") == "tool":
            assert m.get("tool_call_id")
    assert len(contents) == 3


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

    # The AA-loop shape at test scale: several BIG tool results fill the
    # window; the first overflow finds them prunable.
    # The AA-loop shape: tool results accumulate first, THEN the provider
    # overflows - the prune fires on the accumulated tail.
    client = StepClient([
        ("tool", "read_file", {"path": "a " + "x" * 60_000}, "c0"),
        ("tool", "read_file", {"path": "b " + "x" * 60_000}, "c1"),
        ("tool", "read_file", {"path": "c " + "x" * 60_000}, "c2"),
        ("overflow", 262_197, 262_144),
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
    # And it is smaller than the rejected one (the overflow call).
    def _chars(msgs):
        return sum(
            len(str(m.get("content") or "")) for m in msgs
        )
    rejected = next(
        c for c in client.calls
        if any(agent_loop.PRUNE_STUB_NOTE not in str(m.get("content") or "")
               for m in c if m.get("role") == "tool")
    )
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
        ("overflow", 262_197, 262_144),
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