"""#1191 - reactive compact: recover from a server context-overflow error.

The transcript held the owner's overflow error in 43 conversations, one of
them 7 times: each new turn sent the same oversized prompt and failed the
same way. The pre-call check cannot cover every case by construction (a
wrong estimate for one step, an unknown window, one tool result larger
than the free space), so the error itself is the recovery trigger: the
harness folds the history, then retries the request (the YCode reactive
compact).

Slices:
  1. unit: the detector (classify_context_overflow) - the llama.cpp body,
     the OpenAI shape, the Anthropic shape, the generic message, and the
     negative controls (bad tool call, 500, image rejection, rate limit).
  2. the learned limit: the server's limit feeds the next window resolution.
  3. end-to-end (loop-level): the real turn loop with a fake client that
     rejects the first request with an overflow error and accepts the next.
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
    """Pin a context window for model 'm' and clear the fold state.

    Default 128k window: eff = 128000 - 4096 - 512 = 123392;
    trigger = min(0.90 * eff, eff - 4096) = 111052.

    The recovery tests pass 256_000 (trigger ~225k): the stored usage of
    200k then sits UNDER the trigger, so the turn-start pass stays quiet
    and the SERVER's rejection is the only fold trigger - the reactive
    path is exercised, not the pre-call check.
    """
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
    """Scripted model client: each entry is one model call's event list.

    Entries starting with ("tool", ...) make a tool call; ("text", ...)
    finishes with content. A ("usage", n) entry stamps the reported
    prompt_tokens of the call. ("overflow", req, limit) rejects the call
    with a ModelContextExceeded carrying the provider's numbers. Records
    every prompt it receives.
    """

    def __init__(self, steps, usage_fn=None):
        self.steps = list(steps)
        self.usage_fn = usage_fn
        self.calls: list[list] = []
        self.summary_calls = 0

    async def chat(self, messages, tools=None, stream=False, model="",
                   effort="", **kwargs):
        # #1215: the summary call STREAMS now (YCode's shape). It is
        # recognisable by tools=None; the turn calls carry the tool list.
        if tools is None:
            self.summary_calls += 1
            async def _summary_stream():
                yield {"type": "content",
                       "text": "<analysis>a</analysis><summary>HANDOFF_MARKER</summary>"}
                yield {"type": "finish", "reason": "stop"}
            return _summary_stream()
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
        if self.usage_fn:
            events.append({"type": "usage", "usage": {"prompt_tokens": self.usage_fn(len(self.calls))}})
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


def _prompt_chars(messages):
    total = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            total += len(c)
        elif isinstance(c, list):
            total += sum(len(str(p.get("text") or "")) for p in c if isinstance(p, dict))
        total += len(json.dumps(m.get("tool_calls") or []))
    return total


# --------------------------------------------------------- slice 1: detector


def test_detector_llamacpp_body():
    body = json.dumps({
        "code": 400,
        "message": ("request (262197 tokens) exceeds the available context "
                    "size (262144 tokens), try increasing it"),
        "type": "exceed_context_size_error",
        "n_prompt_tokens": 262197,
        "n_ctx": 262144,
    })
    assert mc.classify_context_overflow(400, body) == {
        "request_tokens": 262197, "limit": 262144,
    }


def test_detector_openai_shape():
    body = json.dumps({
        "error": {
            "code": "context_length_exceeded",
            "message": ("This model's maximum context length is 8192 tokens. "
                        "However, your messages resulted in 9000 tokens."),
        }
    })
    assert mc.classify_context_overflow(400, body) == {
        "request_tokens": None, "limit": 8192,
    }


def test_detector_anthropic_shape():
    body = "prompt is too long: 250000 tokens > 200000 maximum"
    assert mc.classify_context_overflow(400, body) == {
        "request_tokens": 250000, "limit": 200000,
    }


def test_detector_generic_message():
    assert mc.classify_context_overflow(
        400, "maximum context length is 8192 tokens"
    ) == {"request_tokens": None, "limit": 8192}


def test_detector_comma_separators():
    body = ("request (262,197 tokens) exceeds the available context size "
            "(262,144 tokens)")
    assert mc.classify_context_overflow(400, body) == {
        "request_tokens": 262197, "limit": 262144,
    }


def test_detector_negative_controls():
    # A 400 for a bad tool call is NOT an overflow (story 10).
    assert mc.classify_context_overflow(
        400, json.dumps({"error": {"message": "Failed to parse tool call arguments"}})
    ) is None
    # A 500 server error is NOT an overflow.
    assert mc.classify_context_overflow(500, "internal server error") is None
    # An image rejection is NOT an overflow (the #428 path owns it).
    assert mc.classify_context_overflow(
        400, "image input is not supported - hint: provide the mmproj"
    ) is None
    # A rate limit is NOT an overflow.
    assert mc.classify_context_overflow(429, "rate limit exceeded") is None
    # A 200 never is.
    assert mc.classify_context_overflow(200, "anything") is None
    # #1207 review: an error CODE embedded in the message text is not an
    # overflow - the marker must not match as a substring of a longer token.
    assert mc.classify_context_overflow(
        400, json.dumps({"error": {"code": "tool_use_failed",
                                   "message": "Failed to call tool "
                                              "not_context_length_exceeded"}})
    ) is None


# ------------------------------------------------- slice 2: the learned limit


@pytest.mark.asyncio
async def test_learned_limit_feeds_the_window_resolution():
    """The server's limit is remembered: the next window resolution uses
    it when no probe reports anything and no override is set (story 17)."""
    _cw.reset_learned_windows()
    # Unknown model, no probes (a fake base answers nothing): the table
    # has no entry either - before the lesson the window is None.
    cfg = {"api_base": "http://nothing.test/v1", "api_key": ""}
    assert await _cw.get_context_window("mystery-model", cfg) is None
    _cw.learn_context_window("http://nothing.test/v1", "mystery-model", 32_768)
    assert await _cw.get_context_window("mystery-model", cfg) == 32_768
    # An explicit Settings override still wins over the learned value.
    cfg2 = dict(cfg)
    cfg2["model_context"] = {"mystery-model": {"context_window": 99_999}}
    assert await _cw.get_context_window("mystery-model", cfg2) == 99_999


# ------------------------------------------------- slice 3: the real turn loop


@pytest.mark.asyncio
async def test_overflow_recovers_with_a_fold_and_retry(monkeypatch):
    """THE user scenario at scale: the provider rejects the first request
    with the owner's overflow shape, the harness folds, retries, and the
    turn completes. The retry prompt is smaller than the rejected one.

    Negative control: on the old code the same script ends with a
    `turn failed` and no retry - the error class did not exist.
    """
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1191-recover", ".")
    await add_message(cid, "user", "GOAL: do the thing")
    # Real history from previous turns: enough rounds to fold.
    for i in range(6):
        await add_message(cid, "assistant", f"worked on part {i} " + "w" * 800)
        await add_message(cid, "user", f"next please {i} " + "u" * 200)
    # The measured size sits over the trigger: the turn-start fold would
    # fire, but here the SERVER rejects the request first - the reactive
    # path is the safety net below the check (the check's window guess
    # may be wrong; the server's number is the truth).
    await set_conversation_usage(cid, 200_000, "m")

    # The provider rejects the first call with the owner's numbers, then
    # accepts everything. The rejection carries the server's limit.
    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("tool", "read_file", {"path": "a"}, "c0"),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL: do the thing", ".")]

    # The turn survived and completed.
    assert not any(e["type"] == "error" for e in out), [e for e in out if e["type"] == "error"]
    assert any(e["type"] == "done" for e in out)
    # The reactive fold ran: a compaction event with the reactive phase.
    folds = [e for e in out if e.get("type") == "compaction"]
    assert folds, "no reactive fold event"
    assert any(f.get("phase") == "reactive" for f in folds), folds
    # The note event says the request was over the limit (story 13).
    notes = [e for e in out if e.get("type") == "note"]
    assert notes and "context" in notes[0].get("text", "").lower(), notes
    # The retry sent a SMALLER prompt than the rejected one (story 3).
    assert len(client.calls) >= 2, "no retry happened"
    assert _prompt_chars(client.calls[1]) < _prompt_chars(client.calls[0]), (
        f"retry prompt ({_prompt_chars(client.calls[1])}) not smaller than "
        f"the rejected one ({_prompt_chars(client.calls[0])})"
    )
    # The fold persisted: the summary + watermark are on the row.
    conv = await get_conversation(cid)
    assert conv["compaction_summary"], "no summary persisted"
    assert conv["compaction_watermark"], "no watermark persisted"
    # The server's limit was learned for the next pre-call check.
    # #1207 review: resolve the expected (endpoint, model) the same way
    # the loop stamps it - the loop's model chain is
    # model_override > conv.context_model > conv.model > cfg model, and
    # the learned cache is keyed by (api_base, bare model). Assert the
    # value without `or True` (the old assertion passed vacuously when
    # nothing was learned).
    _conv_row = await get_conversation(cid) or {}
    _cfg_resolved = mc._resolve_call_cfg(dict(load_config()), "", "")
    _model_chain = (
        ""
        or _conv_row.get("context_model")
        or _conv_row.get("model")
        or _cfg_resolved.get("model")
        or ""
    )
    _bare, _abase, _ = _cw.split_model_route(_model_chain, _cfg_resolved)
    assert _cw.learned_context_window(_abase, _bare) == 262_144, (
        "the server's limit was never learned for the resolved route"
    )


@pytest.mark.asyncio
async def test_escalation_fold_keeps_no_round(monkeypatch):
    """When a fold's retry overflows again, the escalation fold keeps NO
    round: every row goes into the summary (the stronger cut, story 7).

    #1207 review: the escalation now runs IMMEDIATELY after a fold that
    cannot free space (the old flow resent the byte-identical rejected
    prompt and waited for the next overflow to escalate). The script
    matches that flow: the first call overflows, the first reactive fold
    runs, the retry overflows again, and the escalation fold (no round
    kept) runs right away - its retry is the call that succeeds."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1191-escalate", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(6):
        await add_message(cid, "assistant", f"worked on part {i} " + "w" * 800)
        await add_message(cid, "user", f"next please {i} " + "u" * 200)
    await set_conversation_usage(cid, 200_000, "m")

    # Reject twice (the first fold's retry), then accept: the second fold
    # is the escalation (no round kept).
    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    assert any(e["type"] == "done" for e in out), [e for e in out if e["type"] == "error"]
    folds = [e for e in out if e.get("type") == "compaction"]
    # Two compaction events: the first reactive fold and the escalation
    # fold. The escalation fold's watermark is the newest row.
    assert len(folds) >= 2, f"expected two reactive folds, got {folds}"
    assert folds[-1]["watermark"] >= folds[0]["watermark"]
    # The escalation fold's prompt carries the summary only: the last
    # call's prompt is smaller than the first retry's.
    assert len(client.calls) >= 3
    assert _prompt_chars(client.calls[2]) < _prompt_chars(client.calls[1]), (
        "the escalation fold did not shrink the prompt"
    )


@pytest.mark.asyncio
async def test_retry_bound_stops_with_a_clear_message(monkeypatch):
    """A provider that rejects forever: the reactive folds are bounded
    (2 per step, 3 per turn) and the turn stops with the clear message
    (story 8). The number of model calls equals the bound plus one."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1191-bound", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(6):
        await add_message(cid, "assistant", f"worked on part {i} " + "w" * 800)
        await add_message(cid, "user", f"next please {i} " + "u" * 200)
    await set_conversation_usage(cid, 200_000, "m")

    # Every call overflows forever.
    client = StepClient([("overflow", 262_197, 262_144)] * 20)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    errors = [e for e in out if e["type"] == "error"]
    assert errors, "the bound stop never fired"
    assert "context window" in errors[0]["message"].lower(), errors[0]
    assert not any(e["type"] == "done" for e in out)
    # The bound: at most 3 reactive folds per turn. The turn makes the
    # first call + the folds' retries; the summary calls are bounded too.
    assert client.summary_calls <= 3, f"unbounded summary calls: {client.summary_calls}"


@pytest.mark.asyncio
async def test_memory_off_overflow_stops_with_a_clear_message(monkeypatch):
    """A fresh-context run (memory off) cannot fold: an overflow error
    stops the turn with the clear message and writes NO watermark
    (story 16, the #1040 rule)."""
    _small_window(monkeypatch)
    cid = await create_conversation("1191-memoff", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")

    client = StepClient([("overflow", 262_197, 262_144), ("text", "x")])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", include_history=False
        )
    ]
    errors = [e for e in out if e["type"] == "error"]
    assert errors and "context window" in errors[0]["message"].lower(), errors
    assert not any(e["type"] == "done" for e in out)
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None
    assert conv["compaction_summary"] is None
    assert client.summary_calls == 0


@pytest.mark.asyncio
async def test_not_enough_history_stops_with_a_clear_message(monkeypatch):
    """A conversation with one round has nothing to fold: the turn stops
    with the clear message (the YCode hasEnoughMessagesToCompact rule)."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1191-short", ".")
    # One user message, no assistant rows: a single round at most.
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")

    client = StepClient([("overflow", 262_197, 262_144), ("text", "x")])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    errors = [e for e in out if e["type"] == "error"]
    assert errors and "context window" in errors[0]["message"].lower(), errors
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None


@pytest.mark.asyncio
async def test_stop_during_reactive_summary_settles_stopped(monkeypatch):
    """Stop during the reactive summary call settles the turn as stopped
    (story 11): no fold applied, no watermark written."""
    # #1207 review: 256k window (as the other reactive tests) - with the
    # default 128k the stored usage of 200k sits over the trigger, so the
    # PRE-REQUEST fold invokes HangingSummary before the scripted overflow
    # and the assertions pass without ever reaching the reactive path.
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1191-stop", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(6):
        await add_message(cid, "assistant", f"worked on part {i} " + "w" * 800)
        await add_message(cid, "user", f"next please {i} " + "u" * 200)
    await set_conversation_usage(cid, 200_000, "m")

    class HangingSummary(StepClient):
        async def chat(self, messages, tools=None, stream=False, model="",
                       effort="", **kwargs):
            if tools is None:
                # #1215: the summary call streams; the Stop lands while it
                # is in flight (the engine races cancel_ev inside the call).
                self.summary_calls += 1
                ev = agent_loop._cancel_events.get(cid)
                if ev is not None:
                    ev.set()
                raise mc.ModelCancelled()
            return await super().chat(
                messages, tools=tools, stream=stream, model=model, effort=effort
            )

    client = HangingSummary([("overflow", 262_197, 262_144), ("text", "x")])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    assert any(e["type"] == "stopped" for e in out), out[-3:]
    assert not any(e["type"] == "done" for e in out)
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None
    # #1207 review: the test must actually REACH the reactive summary -
    # with the default 128k window and stored usage 200k the pre-request
    # fold invokes HangingSummary before the scripted overflow ever runs.
    # The 256k window (as the other reactive tests use) keeps the stored
    # usage under the trigger, so the overflow step is consumed first.
    assert client.calls, "the overflow step was never consumed - the run ended before the reactive path"


@pytest.mark.asyncio
async def test_original_rows_are_never_edited(monkeypatch):
    """The immutability rule: the fold writes the summary + watermark on
    the conversation row; the message rows are never edited or deleted
    (the transcript keeps every original row, story 18)."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1191-immutable", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(6):
        await add_message(cid, "assistant", f"worked on part {i} " + "w" * 800)
        await add_message(cid, "user", f"next please {i} " + "u" * 200)
    await set_conversation_usage(cid, 200_000, "m")
    rows_before = await get_messages(cid)

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    assert any(e["type"] == "done" for e in out)
    rows_after = await get_messages(cid)
    # Every original row is still there, byte-identical.
    by_id = {r["id"]: r for r in rows_after}
    for r in rows_before:
        assert r["id"] in by_id, f"row {r['id']} deleted"
        assert by_id[r["id"]]["content"] == r["content"]
        assert by_id[r["id"]]["role"] == r["role"]
    # The turn's own rows were added (assistant + the failed call left none).
    assert len(rows_after) >= len(rows_before)


@pytest.mark.asyncio
async def test_gate_updates_after_the_reactive_fold(monkeypatch):
    """The reactive fold updates the per-conversation gate: the stamp
    records what was folded, so the mid-turn check does not re-fold the
    same size (the gate tests of the mid-turn spec apply to the reactive
    path too)."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1191-gate", ".")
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
    assert any(e["type"] == "done" for e in out)
    # The gate stamp exists and equals what the engine gated on.
    gated = _engine.last_gated_tokens(cid)
    assert gated is not None
    assert agent_loop._compaction_last_fold_tokens.get(cid) == gated
    # The measured size was dropped (the next call re-stamps).
    assert _engine.current_measured_size(cid) is None


@pytest.mark.asyncio
async def test_rebuild_failure_stops_instead_of_resending(monkeypatch):
    """#1207 review: a fold that COMMITTED (summary + watermark) whose
    replay read then fails must never resend the byte-identical rejected
    prompt and claim a folded retry. The bounded rebuild retry (two
    attempts) fails here, and the turn stops with the accurate state."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1191-rebuildfail", ".")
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

    _orig_load = agent_loop.load_history
    _calls = {"n": 0}

    async def _flaky_load(*a, **kw):
        # Fail only the REBUILD's read (the turn-start build happens
        # before the overflow; the rebuild happens after it).
        if len(client.calls) >= 1:
            _calls["n"] += 1
            raise RuntimeError("db read gone")
        return await _orig_load(*a, **kw)

    monkeypatch.setattr(agent_loop, "load_history", _flaky_load)
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]

    # The bounded retry ran (two attempts), then the turn STOPPED.
    assert _calls["n"] == 2, f"expected 2 bounded rebuild attempts, got {_calls['n']}"
    errors = [e for e in out if e["type"] == "error"]
    assert errors, "the turn did not stop with an error"
    assert "folded history" in errors[0].get("message", "").lower(), errors
    # The rejected prompt was NOT resent: only the first call happened.
    assert len(client.calls) == 1, "the rejected prompt was resent"
    # No note claims a folded retry.
    assert not [e for e in out if e.get("type") == "note"], "an inaccurate retry note was emitted"
    # The fold DID commit: the summary + watermark are on the row.
    conv = await get_conversation(cid)
    assert conv["compaction_summary"], "the fold did not commit"
    assert conv["compaction_watermark"], "the watermark did not commit"


@pytest.mark.asyncio
async def test_fold_lifecycle_events_reach_the_wire_during_the_summary(monkeypatch):
    """#1213: the reactive fold's lifecycle events (the compact_history
    chip pair) stream LIVE through the run's event stream - the summary
    call is multi-second in production and the UI must see the fold
    happening, not a silent window.

    The proof is the ordering: while the fake's summary call is in flight
    (it yields to the loop), the compact_history tool_start must already
    be in the collected output. With the old collect-then-yield shape the
    events only appeared after run_compaction returned.
    """
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1213-live-events", ".")
    await add_message(cid, "user", "GOAL: do the thing")
    for i in range(6):
        await add_message(cid, "assistant", f"worked on part {i} " + "w" * 800)
        await add_message(cid, "user", f"next please {i} " + "u" * 200)
    await set_conversation_usage(cid, 200_000, "m")

    class _SlowSummaryStepClient(StepClient):
        """StepClient whose summary call yields to the event loop first."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.events_seen_during_summary: list = []

        async def chat(self, messages, tools=None, stream=False, model="",
                       effort="", **kwargs):
            if tools is None:
                # #1215: the summary call streams. The snapshot runs while
                # the summary is IN FLIGHT: the call yields to the loop
                # first (the drain task needs real loop time to move the
                # queued tool_start through the queue and the consumer into
                # the collected list - sleep(0) is not enough because the
                # drain's queue.get() is itself a future), then snapshots,
                # then streams.
                import asyncio as _asyncio
                await _asyncio.sleep(0.05)
                self.events_seen_during_summary.append(
                    list(_collected_out)
                )
                async def _summary_stream():
                    yield {"type": "content", "text": "<summary>HANDOFF_MARKER</summary>"}
                    yield {"type": "finish", "reason": "stop"}
                return _summary_stream()
            return await super().chat(
                messages, tools=tools, stream=stream, model=model,
                effort=effort, **kwargs,
            )

    client = _SlowSummaryStepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    _collected_out: list = []
    async for line in agent_loop.run_agent(cid, "GOAL: do the thing", "."):
        _collected_out.append(json.loads(line))

    # The turn completed with the fold applied.
    assert not any(e["type"] == "error" for e in _collected_out), [
        e for e in _collected_out if e["type"] == "error"
    ]
    assert any(e["type"] == "done" for e in _collected_out)
    # The chip pair is on the wire.
    starts = [e for e in _collected_out
              if e.get("type") == "tool_start"
              and e.get("name") == "compact_history"]
    results = [e for e in _collected_out
               if e.get("type") == "tool_result"
               and e.get("name") == "compact_history"]
    assert len(starts) == 1, _collected_out
    assert len(results) == 1, _collected_out
    assert starts[0]["call_id"] == results[0]["call_id"]
    # THE ordering proof: while the summary call was in flight, the
    # tool_start was ALREADY on the wire.
    during = client.events_seen_during_summary[0]
    assert any(e.get("type") == "tool_start"
               and e.get("name") == "compact_history" for e in during), (
        "the fold's tool_start was not on the wire while the summary ran "
        "(collect-then-yield regression)"
    )
    # And the result had NOT landed yet at that point.
    assert not any(e.get("type") == "tool_result"
                   and e.get("name") == "compact_history" for e in during)
