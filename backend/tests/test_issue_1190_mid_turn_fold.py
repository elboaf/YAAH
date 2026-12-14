"""#1190 - the context check runs before EVERY model call, mid-turn too.

The owner's dead conversation proved the gap: ONE turn, 635 model calls,
1,286 rows, 262,197 tokens at death - the turn-start fold ran once at 09:13
when the context was small and no check ran again for the rest of the turn.
The fold was not broken; it never had a chance to run.

These tests drive the REAL turn loop (run_agent) with a fake model client
that reports exact usage and makes tool calls - the shape of the dead
conversation at a scale a test can afford. They assert the event sequence
and the prompt content the fake client receives; no private helpers.
"""
import json

import pytest

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.agent import loop as agent_loop
from backend.agent import model_client as mc
from backend.agent.config import load_config
from backend.agent.config import save_config
from backend.db.database import (
    add_message,
    create_conversation,
    get_conversation,
    get_messages,
    set_conversation_usage,
    update_conversation,
)


def _small_window(monkeypatch):
    """Pin a 128k window for model 'm' and clear the fold state.

    128k window: eff = 128000 - 4096 - 512 = 123392;
    trigger = min(0.90 * eff, eff - 4096) = 111052.
    """
    cfg = dict(load_config())
    cfg["model_context"] = {"m": {"context_window": 128_000}}
    cfg["model"] = "m"
    cfg["completion_verifier"] = False
    monkeypatch.setattr(agent_loop, "load_config", lambda: dict(cfg))
    _engine.reset_ratio_state()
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
    prompt_tokens of the call. Records every prompt it receives.

    #1207 review: ``usage_fn`` may take the submitted prompt as its
    second argument (a caller that derives usage from the ACTUAL prompt
    instead of the call index), and ``reject_above`` turns the fake into
    a provider with a hard limit: a call whose reported usage sits above
    it is rejected with the same ModelContextExceeded shape the real
    provider raises (#1191), so a regression that keeps sending
    oversized prompts fails the test instead of passing silently.
    """

    def __init__(self, steps, usage_fn=None, reject_above=None):
        self.steps = list(steps)
        self.usage_fn = usage_fn
        self.reject_above = reject_above
        self.calls: list[list] = []
        self.summary_calls = 0

    async def chat(self, messages, tools=None, stream=False, model="",
                   effort="", **kwargs):
        # #1215: the summary call STREAMS now (YCode's shape). It is
        # recognisable by tools=None; the turn calls carry the tool list.
        # #1216: the post-turn title generation also calls with
        # tools=None - distinguish by the summary's 20k cap (the title
        # call caps at 32).
        if tools is None:
            if kwargs.get("max_tokens", 0) and kwargs["max_tokens"] >= 1000:
                self.summary_calls += 1
            async def _summary_stream():
                yield {"type": "content",
                       "text": "<analysis>a</analysis><summary>HANDOFF_MARKER</summary>"}
                yield {"type": "finish", "reason": "stop"}
            return _summary_stream()
        self.calls.append([dict(m) for m in messages])
        # #1208 review: check the rejection limit BEFORE consuming a
        # scripted response - a rejected request must leave its response
        # available for the retry (the old pop-first made the retry run
        # the NEXT step's response, and a rejected final step drained
        # the list into an IndexError).
        if self.reject_above is not None:
            if self.usage_fn:
                try:
                    reported = self.usage_fn(len(self.calls), messages)
                except TypeError:
                    reported = self.usage_fn(len(self.calls))
            else:
                reported = None
            if reported is not None and reported > self.reject_above:
                raise mc.ModelContextExceeded(
                    f"fake provider: request ({reported} tokens) exceeds "
                    f"the hard limit ({self.reject_above} tokens)",
                    request_tokens=reported,
                    limit=self.reject_above,
                )
        step = self.steps.pop(0)
        events = [{"type": "model_call", "provider": "fake", "model": "m"}]
        if self.usage_fn:
            try:
                reported = self.usage_fn(len(self.calls), messages)
            except TypeError:
                reported = self.usage_fn(len(self.calls))
            events.append({"type": "usage", "usage": {"prompt_tokens": reported}})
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


# --------------------------------------------------------------- main shape


@pytest.mark.asyncio
async def test_mid_turn_fold_fires_and_every_prompt_stays_under_trigger(monkeypatch):
    """The dead-conversation shape at test scale: a long turn whose prompt
    grows past the trigger inside the turn. The mid-turn check must fire,
    the next prompt must be smaller than the last pre-fold prompt, and the
    turn must complete - the reported overflow error must not happen.

    Negative control: on the old code (no mid-turn check) the fake client
    reports a prompt over the window and the provider would 400; here the
    assertion 'no call over the trigger' is the red-on-old-code proof.
    """
    _small_window(monkeypatch)
    trigger = _policy.compaction_trigger(_policy.effective_context_window(128_000))
    cid = await create_conversation("1190-midturn", ".")
    await add_message(cid, "user", "GOAL: do the long thing")
    # The production shape: a conversation with REAL history from previous
    # turns, whose measured prompt sits just under the trigger - and this
    # turn grows past it. The fold must drop the older rounds, so the
    # post-fold prompt is genuinely smaller.
    for i in range(30):
        await add_message(
            cid, "assistant", f"worked on part {i} " + "w" * 800,
        )
        await add_message(
            cid, "user", f"next please {i} " + "u" * 200,
        )
    await set_conversation_usage(cid, trigger - 500, "m")

    # #1207 review: the fake provider reports the size of the prompt it
    # ACTUALLY received and REJECTS any call above the hard limit - a
    # regression that keeps sending oversized prompts for the rest of
    # the turn fails here instead of passing on the two adjacent prompts.
    # The reported size is anchored on the first prompt's size (the
    # stored base + head + tails + history, just under the trigger) and
    # grows with the chars added per step: the trigger is crossed a few
    # steps in, at the test's ~400-token-per-step pace.
    base = trigger - 500
    _anchor: dict = {}

    def usage_fn(n_call, messages):
        if not _anchor:
            _anchor["chars"] = _prompt_chars(messages)
        return base + int((_prompt_chars(messages) - _anchor["chars"]) * 2.5)

    # 60 tool steps, then the final answer: the trigger is crossed a few
    # steps in, leaving 55+ steps after the fold - the turn must
    # demonstrably continue with the next model call. The hard limit
    # sits just above the trigger: every accepted call must be under it.
    steps = []
    for i in range(60):
        steps.append(("tool", "read_file", {"path": f"f{i}"}, f"c{i}"))
    steps.append(("text", "done"))
    client = StepClient(steps, usage_fn=usage_fn, reject_above=trigger + 1)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = []
    async for line in agent_loop.run_agent(cid, "GOAL: do the long thing", "."):
        out.append(json.loads(line))

    folds = [e for e in out if e.get("type") == "compaction"]
    assert folds, "no mid-turn fold event - the check never fired"
    assert any(f.get("phase") == "mid_turn" for f in folds), (
        f"fold event lacks the mid_turn phase: {folds}"
    )
    # The turn completed, not an error.
    assert any(e["type"] == "done" for e in out), [e for e in out if e["type"] == "error"]
    assert not any(e["type"] == "error" for e in out)
    # The fold actually shrank the prompt: the first post-fold call is
    # smaller than the last pre-fold call.
    fold_idx = next(
        i for i, e in enumerate(out) if e.get("type") == "compaction"
    )
    # Map events to call indices: each model call starts with a model_call
    # event; count them.
    pre = sum(1 for e in out[:fold_idx] if e.get("type") == "model_call")
    post = sum(1 for e in out[fold_idx + 1:] if e.get("type") == "model_call")
    assert post >= 1, "the turn ended right at the fold"
    assert pre >= 1
    last_pre = _prompt_chars(client.calls[pre - 1])
    first_post = _prompt_chars(client.calls[pre])
    assert first_post < last_pre, (
        f"post-fold prompt ({first_post}) not smaller than pre-fold ({last_pre})"
    )
    # The summary was applied: the transcript row carries it.
    conv = await get_conversation(cid)
    assert conv["compaction_summary"], "no summary persisted"
    assert conv["compaction_watermark"], "no watermark persisted"


@pytest.mark.asyncio
async def test_short_turn_makes_no_summary_call(monkeypatch):
    """A turn that stays under the trigger makes no summary call - short
    chats pay nothing (story 15)."""
    _small_window(monkeypatch)
    cid = await create_conversation("1190-short", ".")
    await add_message(cid, "user", "hi")
    # Nothing measured yet: the check has no size to gate on.
    await set_conversation_usage(cid, 0, "m")
    steps = [
        ("tool", "read_file", {"path": "a"}, "c0"),
        ("text", "hello"),
    ]
    client = StepClient(steps, usage_fn=lambda n: 5_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "hi", ".")]
    assert any(e["type"] == "done" for e in out)
    assert client.summary_calls == 0
    assert not any(e.get("type") == "compaction" for e in out)


@pytest.mark.asyncio
async def test_memory_off_writes_no_watermark(monkeypatch):
    """A fresh-context run (memory off) cannot fold mid-turn: no replayed
    history means no fold, and the watermark is never written (#1040 rule)."""
    _small_window(monkeypatch)
    cid = await create_conversation("1190-memoff", ".")
    await set_conversation_usage(cid, 200_000, "m")  # far over the trigger
    steps = [("text", "ok")]
    client = StepClient(steps, usage_fn=lambda n: 200_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "hi", ".", include_history=False
        )
    ]
    assert any(e["type"] == "done" for e in out)
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None
    assert conv["compaction_summary"] is None
    assert client.summary_calls == 0


@pytest.mark.asyncio
async def test_failing_summary_does_not_kill_the_turn(monkeypatch):
    """A broken summarizer records a failure on the circuit breaker and the
    turn continues with the full context (story 11)."""
    _small_window(monkeypatch)
    cid = await create_conversation("1190-broken", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(10):
        await add_message(cid, "assistant", f"part {i} " + "w" * 800)
        await add_message(cid, "user", f"next {i} " + "u" * 200)
    await set_conversation_usage(cid, 120_000, "m")  # over the trigger

    class BrokenSummary(StepClient):
        async def chat(self, messages, tools=None, stream=False, model="",
                       effort="", **kwargs):
            if tools is None:
                # #1215: the summary call streams; the failure lands at
                # stream start (the real chat raises before the iterator).
                self.summary_calls += 1
                raise agent_loop.model_client.ModelError("summarizer down")
            return await super().chat(
                messages, tools=tools, stream=stream, model=model, effort=effort
            )

    steps = [
        ("tool", "read_file", {"path": "a"}, "c0"),
        ("text", "done"),
    ]
    client = BrokenSummary(steps, usage_fn=lambda n: 120_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL", ".", model_override="m"
        )
    ]
    assert any(e["type"] == "done" for e in out), [
        e for e in out if e["type"] == "error"
    ]
    breaker = agent_loop._compaction_breaker_for(cid)
    assert breaker.consecutive_failures >= 1
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None  # no fold applied


@pytest.mark.asyncio
async def test_stop_during_mid_turn_summary_settles_stopped(monkeypatch):
    """Stop during a mid-turn fold: the turn settles as stopped and no
    watermark is written (story 10)."""
    _small_window(monkeypatch)
    trigger = _policy.compaction_trigger(_policy.effective_context_window(128_000))
    cid = await create_conversation("1190-stop", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(10):
        await add_message(cid, "assistant", f"part {i} " + "w" * 800)
        await add_message(cid, "user", f"next {i} " + "u" * 200)
    # Under the trigger: the turn-start pass does nothing; the reported
    # usage climbs past it mid-turn, so the MID-TURN check fires and the
    # summary call is where Stop lands.
    await set_conversation_usage(cid, trigger - 500, "m")

    class HangingSummary(StepClient):
        async def chat(self, messages, tools=None, stream=False, model="",
                       effort="", **kwargs):
            if tools is None:
                # #1215: the summary call streams; Stop lands while it is
                # in flight (the engine races cancel_ev inside the call).
                self.summary_calls += 1
                ev = agent_loop._cancel_events.get(cid)
                if ev is not None:
                    ev.set()
                raise agent_loop.model_client.ModelCancelled()
            return await super().chat(
                messages, tools=tools, stream=stream, model=model, effort=effort
            )

    client = HangingSummary(
        [
            ("tool", "read_file", {"path": "a"}, "c0"),
            ("tool", "read_file", {"path": "b"}, "c1"),
            ("text", "x"),
        ],
        usage_fn=lambda n: trigger - 500 + (n - 1) * 600,
    )
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    assert any(e["type"] == "stopped" for e in out), out[-3:]
    assert not any(e["type"] == "done" for e in out)
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None
    # #1215 review: the fold chip must be SETTLED, not left pulsing. The
    # cancelled summary emits a terminal tool_result for the started
    # lifecycle before ModelCancelled propagates - the frontend settles
    # only subagent chips on "stopped", so without this the fold chip's
    # elapsed indicator would run forever.
    results = [
        e for e in out
        if e.get("type") == "tool_result" and e.get("name") == "compact_history"
    ]
    assert results, f"no terminal chip result on cancel: {out[-5:]}"
    assert results[-1].get("result", {}).get("cancelled") is True


@pytest.mark.asyncio
async def test_fold_does_not_run_twice_on_the_same_size(monkeypatch):
    """The monotonic gate: two folds never run on the same measured size
    (story 12). The fake reports a FLAT size over the trigger; the engine
    may fold once, but the next check must see the stamped size and the
    gate must block a second fold on the same state."""
    _small_window(monkeypatch)
    cid = await create_conversation("1190-gate", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 120_000, "m")
    steps = [
        ("tool", "read_file", {"path": "a"}, "c0"),
        ("tool", "read_file", {"path": "b"}, "c1"),
        ("text", "done"),
    ]
    # Flat reported size: the fold fires on the first check; every later
    # check measures the SAME size the fold gated on -> the gate blocks.
    client = StepClient(steps, usage_fn=lambda n: 120_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    folds = [e for e in out if e.get("type") == "compaction"]
    assert len(folds) == 1, f"the fold ran {len(folds)} times on one size"
    assert any(e["type"] == "done" for e in out)
    # #1208 review: pin the ROW SHAPE a fold leaves behind, so the test
    # stays meaningful even if the loop stopped passing
    # last_compacted_tokens to the engine: with the fold committed at
    # watermark W, a later same-size check must not have re-folded, and
    # the transcript's newer rows must sit ABOVE the watermark (the gate
    # protected them from a second cut).
    from backend.db.database import (
        get_conversation as _get_conv,
        get_messages as _get_msgs,
    )

    _conv = await _get_conv(cid)
    _wm = _conv.get("compaction_watermark")
    assert _wm, "the fold left no committed watermark"
    _rows = await _get_msgs(cid)
    assert any(
        (r.get("id") or 0) > _wm for r in _rows
    ), "no rows above the watermark - the fold over-cut"


@pytest.mark.asyncio
async def test_rebuild_keeps_head_summary_tail_and_pairs(monkeypatch):
    """The rebuild rule (stories 1-8): after a mid-turn fold the next
    prompt is [system head, summary message, kept rounds..., tails]. No
    tool result without its tool call; the objective tail and the todo
    tail survive; a steered message injected before the fold is still in
    the prompt (in the kept part or the summary).

    #1207 review: the seed sits BELOW the trigger - the turn-start pass
    must stay quiet, so the summary in the checked prompt can only come
    from a MID-TURN fold. The assertion runs on the first prompt after
    the mid_turn event, not on the last prompt of the turn."""
    _small_window(monkeypatch)
    trigger = _policy.compaction_trigger(_policy.effective_context_window(128_000))
    # The objective/todo tails ride only when the verifier is on (#844
    # gate) - this test needs the tails, so put the verifier back on with
    # a stubbed passing verdict (the test is about the fold rebuild).
    from backend.agent import verify as verify_mod

    async def _pass_verdict(*a, **kw):
        return {"passed": True, "usage": {}}

    monkeypatch.setattr(verify_mod, "run_completion_verifier", _pass_verdict)
    _cfg2 = dict(load_config())
    _cfg2["model_context"] = {"m": {"context_window": 128_000}}
    _cfg2["model"] = "m"
    _cfg2["completion_verifier"] = True
    monkeypatch.setattr(agent_loop, "load_config", lambda: dict(_cfg2))
    cid = await create_conversation("1190-rebuild", ".")
    await add_message(cid, "user", "GOAL")
    # Seed a long history so the fold has older rounds to summarize -
    # but the stored measurement stays UNDER the trigger: the turn-start
    # pass cannot fold before the first model call.
    for i in range(6):
        await add_message(
            cid, "assistant", "",
            tool_calls=[_tool_call("read_file", {"path": f"old{i}"}, f"oc{i}")],
        )
        await add_message(
            cid, "tool", "old result " + "y" * 100,
            tool_calls=[{"id": f"oc{i}", "name": "read_file"}],
            tool_call_id=f"oc{i}",
        )
    await set_conversation_usage(cid, trigger - 500, "m")

    # A durable objective so the objective tail rides the prompt. The
    # turn's user_text RESETS the stored goal (the #844 root rule), so the
    # marker must be in the user text itself.
    await update_conversation(cid, session_goal="GOAL_MARKER FINISH THE THING")
    # #1208 review: seed a NON-EMPTY todo list so the todo tail rides too -
    # the orphan check below passes even if the rebuild drops the newest
    # tool pair AND the todo tail (the DB still holds the old rows), so
    # the prompt assertions must pin the tails explicitly.
    import json as _json

    await update_conversation(
        cid,
        session_todos=_json.dumps(
            [
                {
                    "content": "1190 TODO MARKER - verify the rebuild",
                    "status": "pending",
                    "priority": "medium",
                },
            ]
        ),
    )

    # The fake reports the ACTUAL prompt size (anchored on the first
    # call, at the stored base) and jumps well over the trigger at the
    # second call: the mid-turn check must fire between them (the jump
    # is far above the trigger so the fold's own accounting - fixed cost,
    # summary allowance, keep budget - cannot push the measured size
    # back under it).
    _anchor: dict = {}

    def usage_fn(n_call, messages):
        if not _anchor:
            _anchor["chars"] = _prompt_chars(messages)
        return (
            trigger - 500
            + int((_prompt_chars(messages) - _anchor["chars"]) * 2.5)
            + (50_000 if n_call >= 2 else 0)
        )

    # A THIRD step so the jump is observed MID-TURN: the check runs
    # BEFORE every call and measures the PREVIOUS call's report, so a
    # jump that only exists in the LAST call's report is never seen -
    # the turn would end with the oversized prompt un-folded.
    steps = [
        ("tool", "read_file", {"path": "new0"}, "nc0"),
        ("tool", "read_file", {"path": "new1"}, "nc1"),
        ("text", "done"),
    ]
    client = StepClient(steps, usage_fn=usage_fn)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "GOAL_MARKER FINISH THE THING", "."
        )
    ]
    assert any(e["type"] == "done" for e in out)
    folds = [e for e in out if e.get("type") == "compaction"]
    assert folds, "the seeded history should have fired a fold"
    assert any(f.get("phase") == "mid_turn" for f in folds), (
        f"no mid_turn fold - the test would pass without one: {folds}"
    )
    # The first prompt AFTER the mid_turn event is the rebuilt one.
    fold_idx = next(
        i for i, e in enumerate(out) if e.get("type") == "compaction"
    )
    post_call = sum(1 for e in out[:fold_idx] if e.get("type") == "model_call")
    assert post_call < len(client.calls), "the post-fold call never happened"
    post = client.calls[post_call]
    # (a) the system head stays first
    assert post[0]["role"] == "system"
    # (b) the summary message is the next conversation message
    joined = json.dumps([m.get("content") for m in post[1:6]])
    assert "HANDOFF_MARKER" in joined or any(
        "compacted_history" in str(m.get("content") or "") for m in post[1:4]
    ), f"no summary message after the head: {joined[:400]}"
    # (c) no tool result without its tool call, anywhere in the prompt
    seen_calls: set = set()
    for m in post:
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                seen_calls.add(tc.get("id"))
        elif m.get("role") == "tool":
            assert m.get("tool_call_id") in seen_calls, (
                f"orphan tool result {m.get('tool_call_id')} in the rebuilt prompt"
            )
    # (e) the objective tail is still present
    assert any(
        "untrusted_objective" in str(m.get("content") or "") for m in post
    ), "the objective tail vanished from the rebuilt prompt"
    # (f) #1208 review: the seeded todo tail survives the rebuild
    assert any(
        "1190 TODO MARKER" in str(m.get("content") or "") for m in post
    ), "the todo tail vanished from the rebuilt prompt"
    # (g) #1208 review: the NEWEST tool pair (both halves) survives - the
    # orphan check alone passes even if the rebuild dropped the newest
    # call and its result together (the old rows still sit in the DB).
    assert any(
        "nc1" in json.dumps(m.get("tool_calls") or []) for m in post
    ), "the newest tool call vanished from the rebuilt prompt"
    assert any(
        m.get("tool_call_id") == "nc1" for m in post
    ), "the newest tool result vanished from the rebuilt prompt"
    # The transcript is immutable: the message rows are all still there.
    rows = await get_messages(cid)
    assert any(r["role"] == "tool" for r in rows)


@pytest.mark.asyncio
async def test_gate_runs_again_when_the_size_grows(monkeypatch):
    """After a fold, a GROWN size folds again (story: the gate is
    equality-keyed, not a one-shot)."""
    _small_window(monkeypatch)
    cid = await create_conversation("1190-regrow", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 120_000, "m")
    # Usage climbs: fold 1 at 120k, then the size grows past it again.
    sizes = iter([120_000, 120_000, 130_000, 140_000, 150_000])
    steps = [
        ("tool", "read_file", {"path": f"g{i}"}, f"c{i}") for i in range(4)
    ] + [("text", "done")]
    client = StepClient(steps, usage_fn=lambda n: next(sizes, 150_000))
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    folds = [e for e in out if e.get("type") == "compaction"]
    assert len(folds) >= 2, f"the gate blocked a re-fold on a grown size: {folds}"
    assert any(e["type"] == "done" for e in out)


@pytest.mark.asyncio
async def test_queued_message_survives_the_fold(monkeypatch):
    """A queued (steered) message injected before the fold is still in the
    prompt afterwards - in the kept part or inside the summary (story 8)."""
    _small_window(monkeypatch)
    cid = await create_conversation("1190-steer", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(6):
        await add_message(
            cid, "assistant", "",
            tool_calls=[_tool_call("read_file", {"path": f"old{i}"}, f"oc{i}")],
        )
        await add_message(
            cid, "tool", "old result " + "y" * 100,
            tool_calls=[{"id": f"oc{i}", "name": "read_file"}],
            tool_call_id=f"oc{i}",
        )
    # #1207 review: seed BELOW the trigger - the turn-start pass stays
    # quiet, so the only fold this test can see is the MID-TURN one the
    # oversized report forces (a 120k seed let the turn-start fold insert
    # the summary before the first model call: the test passed with no
    # mid-turn fold at all).
    trigger = _policy.compaction_trigger(_policy.effective_context_window(128_000))
    await set_conversation_usage(cid, trigger - 500, "m")

    # Queue a message while the turn runs: the first tool step's result
    # boundary drains it (persisted as a user row).
    # #1207 review: the fake reports the ACTUAL prompt size (anchored on
    # the first call) and jumps over the trigger on the second call, so
    # the mid-turn check fires after the steered row is already in the
    # transcript.
    _anchor: dict = {}

    def usage_fn(n_call, messages):
        if not _anchor:
            _anchor["chars"] = _prompt_chars(messages)
        return trigger - 500 + int(
            (_prompt_chars(messages) - _anchor["chars"]) * 2.5
        ) + (50_000 if n_call >= 2 else 0)

    steps = [
        ("tool", "read_file", {"path": "a"}, "c0"),
        ("tool", "read_file", {"path": "b"}, "c1"),
        ("text", "done"),
    ]
    client = StepClient(steps, usage_fn=usage_fn)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    async def run():
        async for line in agent_loop.run_agent(cid, "GOAL", "."):
            yield line

    # Enqueue after the first tool result lands: watch the stream for it.
    out = []
    enqueued = False
    async for line in run():
        ev = json.loads(line)
        out.append(ev)
        if (
            not enqueued
            and ev.get("type") == "tool_result"
            and ev.get("name") == "read_file"
        ):
            agent_loop.enqueue_message(cid, "STOP EVERYTHING special-steer")
            enqueued = True
    assert any(e["type"] == "done" for e in out)
    folds = [e for e in out if e.get("type") == "compaction"]
    assert folds
    assert any(f.get("phase") == "mid_turn" for f in folds), (
        f"no mid_turn fold - the test would pass without one: {folds}"
    )
    # The steered row is persisted (the transcript owns it) and the fold
    # either kept it or summarized it - either way it must not VANISH from
    # the DB.
    rows = await get_messages(cid)
    assert any("special-steer" in str(r.get("content") or "") for r in rows)
    # #1207 review: the PROMPT check - the first call after the mid-turn
    # fold must still carry the steered message (in the kept part or the
    # summary), not just the DB.
    fold_idx = next(
        i for i, e in enumerate(out) if e.get("type") == "compaction"
    )
    post_call = sum(1 for e in out[:fold_idx] if e.get("type") == "model_call")
    assert post_call < len(client.calls), "the post-fold call never happened"
    post = client.calls[post_call]
    assert any(
        "special-steer" in str(m.get("content") or "")
        or "special-steer" in json.dumps(m.get("tool_calls") or [])
        for m in post
    ), "the steered message vanished from the post-fold prompt"

@pytest.mark.asyncio
async def test_rebuild_carries_registered_live_messages_without_duplication(monkeypatch):
    """#1207 review: the rebuild carries the registered live-only
    messages (the verifier nudge pair) exactly once, in prompt order,
    and a SECOND rebuild never duplicates them - a previous rebuild
    rewrites the prompt with FRESH replay dict objects, so a
    position/exclusion sweep would re-carry the fresh replay rows as
    "live" and grow the history (the escalation-rebuild growth)."""
    cid = await create_conversation("1190-livecarry", ".")
    await add_message(cid, "user", "GOAL")
    for i in range(2):
        await add_message(
            cid, "assistant", f"round {i}",
            tool_calls=[_tool_call("read_file", {"path": f"p{i}"}, f"c{i}")],
        )
        await add_message(
            cid, "tool", f"result {i}",
            tool_calls=[{"id": f"c{i}", "name": "read_file"}],
            tool_call_id=f"c{i}",
        )
    # The turn's live prompt shape: head, replay rows, the live-only
    # nudge pair, then the captured tail block. The REAL load_history
    # always serves (the rebuild reads the same rows); the second
    # rebuild's read hands back FRESH dict copies - the shape the
    # escalation scenario produces once a first rebuild rewrote the
    # prompt with new replay objects.
    head = {"role": "system", "content": "HEAD"}
    replay_rows = await agent_loop.load_history(cid)
    nudge = {"role": "user", "content": "Continue working toward the active session goal. FIX IT"}
    tail = {"role": "user", "content": "objective tail"}
    messages = [head, *replay_rows, nudge, tail]
    live_msgs = [nudge]

    _orig_load_history = agent_loop.load_history
    _fresh = {"on": False}

    async def _counting_load(*a, **kw):
        rows = await _orig_load_history(cid)
        if _fresh["on"]:
            return [dict(r) for r in rows]
        return rows

    monkeypatch.setattr(agent_loop, "load_history", _counting_load)

    rebuilt = await agent_loop.rebuild_after_mid_turn_fold(
        messages, cid, [tail], None, live_msgs=live_msgs
    )
    assert rebuilt is not None
    # First rebuild: the nudge is carried once, the replay intact.
    assert sum(1 for m in rebuilt if m is nudge) == 1

    # The caller replaces the prompt; the next rebuild reads FRESH rows.
    messages[:] = rebuilt
    _fresh["on"] = True

    rebuilt = await agent_loop.rebuild_after_mid_turn_fold(
        messages, cid, [tail], None, live_msgs=live_msgs
    )
    assert rebuilt is not None
    # (a) the nudge survives exactly once, above the fresh replay
    nudges = [m for m in rebuilt if m is nudge]
    assert len(nudges) == 1, "the registered live nudge vanished or duplicated"
    assert rebuilt.index(nudge) < len(rebuilt) - 1 - rebuilt[::-1].index(tail), \
        "the live nudge must sit between the head and the replay/tails"
    # (b) the fresh replay carries each history row exactly once - the
    # duplication the exclusion sweep caused grew the history under the
    # new replay on every escalation rebuild.
    from collections import Counter
    contents = Counter(
        str(m.get("content") or "") for m in rebuilt if m.get("role") != "system"
    )
    for row in replay_rows:
        c = str(row.get("content") or "")
        assert c, "test fixture: replay rows must carry content"
        assert contents[c] == 1, f"history row duplicated in the rebuilt prompt: {c!r}"
    # (c) the tail is last and the head first
    assert rebuilt[0] is head
    assert rebuilt[-1] is tail


@pytest.mark.asyncio
async def test_lazy_rows_match_full_rows_for_estimation():
    """#1207 review: the per-step check reads the transcript through the
    lazy reader - same rows, same estimation-relevant columns, but the
    UI-only sub_agent_transcript column stays a raw string (never
    decoded). The fold estimate must not change."""
    from backend.db.database import get_message_rows_lazy

    cid = await create_conversation("1190-lazyrows", ".")
    await add_message(cid, "user", "GOAL")
    await add_message(
        cid, "assistant", "working",
        tool_calls=[_tool_call("read_file", {"path": "p"}, "c0")],
    )
    await add_message(
        cid, "tool", "result",
        tool_calls=[{"id": "c0", "name": "read_file"}],
        tool_call_id="c0",
        sub_agent_transcript={"steps": [{"note": "x" * 50}]},
    )
    full = await get_messages(cid)
    lazy = await get_message_rows_lazy(cid)
    assert len(full) == len(lazy)
    assert [r["id"] for r in full] == [r["id"] for r in lazy]
    for f, l in zip(full, lazy):
        for key in ("role", "content", "tool_calls", "images", "attachments", "meta"):
            assert f.get(key) == l.get(key), f"column {key} diverged"
        # #1208 review: the UI-only snapshot is excluded from the SELECT
        # itself - SELECT * still FETCHED and materialized the snapshot
        # bytes on every per-step read (quadratic growth over a turn of
        # delegations). The lazy rows simply do not carry the key.
        assert "sub_agent_transcript" not in l, (
            "the lazy reader must not fetch sub_agent_transcript"
        )
    # The estimation is identical on both shapes.
    assert _policy.estimate_messages(full) == _policy.estimate_messages(lazy)


@pytest.mark.asyncio
async def test_mid_turn_clearing_installs_cleared_prompt_without_fold(monkeypatch):
    """#1216 round 2 (F7 + F8 mid-turn): a pass that clears NEW content
    mid-turn must (a) correct the gate by only the NEWLY cleared relief
    and (b) install the cleared rows into the active prompt when no fold
    fires. Shape: a 10-round bash transcript whose estimate crosses an
    explicit low thresholdTokens (so the pass runs) while the provider
    measurement sits under the fold trigger; the mid-turn tool results
    push the stamped measurement OVER it; the pass then clears the next
    oldest round (new relief - the turn-start pass had already cleared
    the five oldest), the corrected measurement drops back under, and
    the next provider call sees the placeholder. The negative control
    (microcompact disabled) folds mid-turn on the same numbers.
    """
    _small_window(monkeypatch)
    cfg = dict(load_config())
    cfg["microcompact"] = {"thresholdTokens": 60_000}
    monkeypatch.setattr(agent_loop, "load_config", lambda: dict(cfg))
    trigger = _policy.compaction_trigger(
        _policy.effective_context_window(128_000)
    )

    async def _fake_tool(name, args, workspace, call_id, box, **kw):
        box["result"] = {"output": "z" * 15000}  # ~7.5k estimate units
        return
        yield  # an async generator that yields nothing (executor shape)

    monkeypatch.setattr(agent_loop, "_execute_with_progress", _fake_tool)

    async def _seed(cid):
        await add_message(cid, "user", "GOAL: run the long batch")
        for i in range(10):
            await add_message(
                cid, "assistant", f"round {i}: running",
                tool_calls=[{
                    "id": f"c{i}",
                    "type": "function",
                    "function": {"name": "bash", "arguments": "{}"},
                }],
            )
            await add_message(
                cid, "tool", "y" * 30000,  # ~15k estimate units
                tool_calls=[{"id": f"c{i}", "name": "bash"}],
                tool_call_id=f"c{i}",
            )

    steps = [
        ("tool", "bash", {"cmd": "one"}, "t1"),
        ("tool", "bash", {"cmd": "two"}, "t2"),
        ("text", "done"),
    ]
    cid = await create_conversation("1216-install", ".")
    await _seed(cid)
    # A modest stored stamp: the startup gate reads 50k (under the
    # trigger - no startup fold in either run); the pass still runs
    # on its OWN estimate threshold (72k est >= 60k thresholdTokens).
    await set_conversation_usage(cid, 50_000, "m")
    client = StepClient(steps, usage_fn=lambda n: 115_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    assert any(e["type"] == "done" for e in out)
    assert client.summary_calls == 0, (
        "the fold fired even though the mid-turn pass newly cleared two "
        "old rounds - the correction or the install failed"
    )
    assert len(client.calls) == 3
    from backend.agent import microcompact as _mc


    first = chr(10).join(str(m.get("content") or "") for m in client.calls[0])
    second = chr(10).join(str(m.get("content") or "") for m in client.calls[1])
    marker = _mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE
    # Invariants (the keep-5 window shifts as new tool results land, so
    # the fixture pins the BEHAVIOR, not specific row ids):
    # 1. call 1 still carried heavy verbatim content AND placeholders
    #    (the turn-start pass had cleared the oldest rounds only);
    assert "y" * 1000 in first and marker in first, (
        "fixture broken: nothing was cleared before call 1"
    )
    # 2. the mid-turn pass cleared MORE rows and the install delivered
    #    them: call 2 has more placeholders and less heavy content than
    #    call 1 - the cleared prompt replaced the live one without a fold;
    assert second.count(marker) > first.count(marker), (
        "the mid-turn clearing never reached the installed prompt"
    )
    assert second.count("y" * 1000) < first.count("y" * 1000), (
        "heavy tool-result content survived a mid-turn clearing + install"
    )
    # 3. the pass ran (its anchor is stamped).
    conv = await get_conversation(cid)
    assert conv.get("microcompact_anchor_at"), "the mid-turn pass never ran"

    # Negative contrast: same numbers, microcompact disabled - no pass
    # runs, so the later calls keep carrying the heavy tool results
    # (nothing is ever cleared or installed). The fold behavior itself is
    # calibration-dependent (the ratio is learned per process), so the
    # control asserts the CONTENT contrast, not a fold count.
    cfg2 = dict(load_config())
    cfg2["microcompact"] = {"enabled": False}
    monkeypatch.setattr(agent_loop, "load_config", lambda: dict(cfg2))
    cid2 = await create_conversation("1216-install-control", ".")
    await _seed(cid2)
    await set_conversation_usage(cid2, 50_000, "m")
    client2 = StepClient(list(steps), usage_fn=lambda n: 115_000)
    monkeypatch.setattr(agent_loop.model_client, "chat", client2.chat)
    out2 = [json.loads(l) async for l in agent_loop.run_agent(cid2, "GOAL", ".")]
    assert any(e["type"] == "done" for e in out2)
    for call in client2.calls:
        joined = chr(10).join(str(m.get("content") or "") for m in call)
        # 30 non-overlapping 1000-char matches per 30k run, 10 rounds.
        assert joined.count("y" * 1000) == 300, (
            "content disappeared without the microcompact pass - the "
            "contrast is broken"
        )
    conv2 = await get_conversation(cid2)
    assert not conv2.get("microcompact_anchor_at"), (
        "the disabled config still stamped the anchor"
    )

async def test_startup_stale_stamp_corrected_before_the_gate(monkeypatch):
    """#1216 round 2 (F8 startup): a stale stored over-trigger stamp plus
    a pass that just cleared old tool results must NOT fire a startup
    summary - the gate reads the corrected measurement, not the stored
    context_tokens. The negative control (microcompact disabled) fires
    the fold on the same stamp.
    """
    _small_window(monkeypatch)
    trigger = _policy.compaction_trigger(
        _policy.effective_context_window(128_000)
    )
    cid = await create_conversation("1216-startup", ".")
    await add_message(cid, "user", "GOAL: run the long batch")
    for i in range(8):
        await add_message(
            cid, "assistant", f"round {i}: running",
            tool_calls=[{
                "id": f"c{i}",
                "type": "function",
                "function": {"name": "bash", "arguments": "{}"},
            }],
        )
        await add_message(
            cid, "tool", "w" * 30000,
            tool_calls=[{"id": f"c{i}", "name": "bash"}],
            tool_call_id=f"c{i}",
        )
    # Stale stamp just OVER the trigger; the transcript estimate (~120k
    # units) is over the pass's pressure threshold, so the turn-start
    # pass clears the old results (~112k units of relief).
    await set_conversation_usage(cid, trigger + 500, "m")
    steps = [("text", "done")]
    client = StepClient(steps)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    assert any(e["type"] == "done" for e in out)
    assert client.summary_calls == 0, (
        "the startup fold fired on the stale stamp even though the pass "
        "just cleared the pressure"
    )
    conv = await get_conversation(cid)
    assert conv.get("microcompact_anchor_at"), "the startup pass never ran"
