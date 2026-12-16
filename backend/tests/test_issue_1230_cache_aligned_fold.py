"""#1230: the cache-aligned compaction fold.

YAAH's summary request used to be a standalone two-message document — a
different system message at slot 0 and the transcript embedded as text inside
a differently formatted user message — so it shared ZERO prefix with the live
run's prompt and every fold re-prefilled the whole conversation on
prefix-caching providers (llama.cpp: cache_prompt default on, strict-prefix
match, kv cache rm [n_past, end)). The gold standard (YCode,
buildCompactSummaryRequestMessages) appends the fold instruction to the REAL
conversation entries instead, and keeps the runtime tools on the request, so
the provider's prompt cache absorbs the resent prefix.

Review-round contracts (CodeRabbit on PR #1231, all six Majors):
- The aligned contract message embeds NO rounds — the prefix carries the
  conversation once; the contract carries the instructions + residual #966
  blocks (double-carry made an uncached fold ~2x the standalone cost).
- The prefix rows are copied whole (tool_calls / tool_call_id survive) —
  a role/content-only copy broke prefix identity and tool protocol.
- The aligned shape still sends the compaction instructions (the standalone
  system message), re-framed for "the conversation above".
- Aligned overflow shrinks the PREFIX (oldest whole groups first, down to a
  contract-only request) — plan trimming cannot shrink a prefix.
- The turn-start pass gets its tool schemas BEFORE the pass runs (the old
  position read an unbound name the pass's bare except swallowed).
- Mid-turn rebuilds report their new tail boundary, so the aligned prefix
  slice never splits an assistant/tool group.
"""
import asyncio
import json

import pytest

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.agent import loop as loop_mod
from backend.db.database import (
    add_message,
    create_conversation,
    get_conversation,
    get_messages,
    set_conversation_usage,
    update_conversation,
)


def _row(role: str, content: str, id: int | None = None) -> dict:
    r = {"role": role, "content": content}
    if id is not None:
        r["id"] = id
    return r


def _plan() -> "_engine.FoldPlan":
    return _engine.FoldPlan.build([
        _row("user", "task one", 1),
        _row("assistant", "worked on task one " * 20, 2),
        _row("user", "task two", 3),
        _row("assistant", "worked on task two " * 20, 4),
    ])


# ------------------------------------------------------------------- render


def test_render_none_keeps_legacy_standalone_document():
    """None (no live prompt to align with) is byte-identical to the
    pre-#1230 render: system contract + embedded transcript. The turn-start
    fold - and every pre-#1230 test of the render shape - depends on it."""
    plan = _plan().with_prior_summary("PRIOR SUMMARY")
    legacy = plan.render()
    assert [m["role"] for m in legacy] == ["system", "user"]
    assert legacy[0]["content"].startswith("You are a conversation compactor.")
    assert "Transcript to compress:" in legacy[1]["content"]
    assert "PRIOR SUMMARY" in legacy[1]["content"]
    assert "worked on task one" in legacy[1]["content"]


def test_render_aligned_appends_one_user_turn_to_prefix():
    """YCode's shape: the prefix rows replay as THEMSELVES (every field
    intact) and ONE user turn is appended. The contract message embeds NO
    rounds - the prefix already carries the conversation (double-carry made
    an uncached aligned fold ~2x the standalone cost)."""
    prefix = [
        {"role": "system", "content": "HEAD"},
        {"role": "user", "content": "task one"},
        {"role": "assistant", "content": "worked on task one"},
    ]
    prompt = _plan().with_prior_summary("PRIOR SUMMARY").render(prefix)
    assert len(prompt) == len(prefix) + 1
    for got, want in zip(prompt[: len(prefix)], prefix):
        assert got == want  # byte-identical prefix: the cache-reuse contract
    tail = prompt[-1]
    assert tail["role"] == "user"
    # The instructions live in the contract message (the aligned shape has
    # no system message of its own).
    assert "The ENTIRE conversation above is the transcript" in tail["content"]
    assert "<summary>" in tail["content"]
    assert "INTENT" in tail["content"]
    # Residual undroppable blocks ride in the contract message (#966).
    assert "PRIOR SUMMARY" in tail["content"]
    # THE FIX: the folded rounds are NOT embedded a second time.
    assert "worked on task one" not in tail["content"]
    assert "worked on task two" not in tail["content"]


def test_render_aligned_empty_prefix_still_appends_contract():
    """An explicit (possibly empty) list is the aligned shape, not the
    legacy document - the caller decided there is nothing to resend (the
    end state of an aligned overflow trim)."""
    prompt = _plan().render([])
    assert len(prompt) == 1
    assert prompt[0]["role"] == "user"
    assert "The ENTIRE conversation above is the transcript" in prompt[0]["content"]


def test_render_security_lines_survive_in_contract_message():
    plan = _engine.FoldPlan.build([
        _row("user", "never edit file X. task one", 1),
        _row("assistant", "ok " * 30, 2),
    ])
    prompt = plan.render([{"role": "system", "content": "HEAD"}])
    assert "never edit file X" in prompt[-1]["content"]
    assert "SECURITY-RELEVANT INSTRUCTIONS" in prompt[-1]["content"]


def test_render_aligned_preserves_tool_protocol_fields():
    """The prefix copy keeps EVERY field: dropping tool_calls / tool_call_id
    broke prefix identity AND produced tool messages strict providers
    reject."""
    prefix = [
        {"role": "system", "content": "HEAD"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "c1",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "file body"},
    ]
    prompt = _plan().render(prefix)
    assert prompt[:3] == prefix
    assert prompt[3]["role"] == "user"


# --------------------------------------------------------- tools threading


@pytest.mark.asyncio
async def test_summary_call_sends_live_tools():
    """R2: the summary request carries the live turn's schemas - the chat
    template renders the tools block at the HEAD of the prompt, so a
    tools-less fold diverges at token ~0 and re-prefills everything
    (slotcache ROUND-6: 0/1448 tokens matched with a mismatched head)."""

    class _SpyMC:
        def __init__(self):
            self.tools_seen = "unset"

        async def chat(self, messages, **kwargs):
            self.tools_seen = kwargs.get("tools")
            return {"choices": [{"message": {"content": "<summary>S</summary>"}}]}

    mc = _SpyMC()
    await _engine._summary_call(
        mc,
        [{"role": "user", "content": "fold this"}],
        None,
        None,
        tools=[{"type": "function", "function": {"name": "run_bash"}}],
    )
    assert mc.tools_seen == [{"type": "function", "function": {"name": "run_bash"}}]


@pytest.mark.asyncio
async def test_summary_call_default_stays_toolless():
    """Legacy callers (and the standalone turn-start alignment) send no
    tools unless the caller passes them."""

    class _SpyMC:
        def __init__(self):
            self.tools_seen = "unset"

        async def chat(self, messages, **kwargs):
            self.tools_seen = kwargs.get("tools")
            return {"choices": [{"message": {"content": "<summary>S</summary>"}}]}

    mc = _SpyMC()
    await _engine._summary_call(mc, [{"role": "user", "content": "x"}], None, None)
    assert mc.tools_seen is None


@pytest.mark.asyncio
async def test_run_compaction_over_100_tools_sends_none():
    """YCode's COMPACT_TOOL_KEEP_MAX_COUNT (=100): a tools block that size
    would blow the very window the fold is trying to free - the escape
    hatch sends no tools."""
    cid = await create_conversation("over-100-tools")
    await set_conversation_usage(cid, 120_000, "m")
    for mid, role, content in [
        (1, "user", "task one"),
        (2, "assistant", "work " * 500),
        (3, "user", "task two"),
        (4, "assistant", "more work " * 500),
    ]:
        await add_message(cid, role, content)
    cfg = {"model_context": {"m": {"context_window": 10000}}}

    class _SpyMC:
        def __init__(self):
            self.tools_seen = "unset"

        async def chat(self, messages, **kwargs):
            self.tools_seen = kwargs.get("tools")
            return {"choices": [{"message": {"content": "<summary>F</summary>"}}]}

    mc = _SpyMC()
    big_tools = [
        {"type": "function", "function": {"name": f"tool_{i}", "description": "x"}}
        for i in range(101)
    ]
    prefix = [{"role": "system", "content": "HEAD"}, {"role": "user", "content": "go"}]
    summary, watermark = await _engine.run_compaction(
        cid,
        mc,
        cfg,
        "m",
        rows=await get_messages(cid),
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=None,
        live_tools=big_tools,
        live_prompt_prefix=prefix,
    )
    assert summary is not None and watermark is not None
    assert mc.tools_seen is None


# --------------------------------------------------- aligned run_compaction


@pytest.mark.asyncio
async def test_run_compaction_aligned_render_reaches_the_model():
    """The prefix rows the caller handed in reach the summary call as
    themselves (every field intact), followed by exactly one contract
    message that embeds NO rounds."""
    cid = await create_conversation("aligned-reach")
    await set_conversation_usage(cid, 120_000, "m")
    for role, content in [
        ("user", "task one"),
        ("assistant", "work " * 500),
        ("user", "task two"),
        ("assistant", "more work " * 500),
    ]:
        await add_message(cid, role, content)
    cfg = {"model_context": {"m": {"context_window": 10000}}}

    class _SpyMC:
        def __init__(self):
            self.prompts = []

        async def chat(self, messages, **kwargs):
            self.prompts.append(json.loads(json.dumps(messages)))
            return {"choices": [{"message": {"content": "<summary>F</summary>"}}]}

    mc = _SpyMC()
    prefix = [
        {"role": "system", "content": "FROZEN HEAD"},
        {"role": "user", "content": "task one"},
    ]
    summary, watermark = await _engine.run_compaction(
        cid,
        mc,
        cfg,
        "m",
        rows=await get_messages(cid),
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=None,
        live_tools=[{"type": "function", "function": {"name": "run_bash"}}],
        live_prompt_prefix=prefix,
    )
    assert summary is not None and watermark is not None
    sent = mc.prompts[0]
    assert sent[:2] == prefix
    assert len(sent) == 3
    assert sent[-1]["role"] == "user"
    assert "The ENTIRE conversation above is the transcript" in sent[-1]["content"]
    # No double-carry: the folded rounds ride ONLY in the prefix.
    assert "work work" not in sent[-1]["content"]


# ------------------------------------------------------ aligned trim (#1230)


@pytest.mark.asyncio
async def test_aligned_overflow_shrinks_prefix_and_never_the_plan():
    """Aligned overflow shrinks the PREFIX (oldest whole groups first,
    ending at a contract-only request) - plan trimming cannot shrink a
    prefix, and the plan's rounds must survive (the watermark is cut from
    them, not just the prompt). The #966 blocks stay in the contract
    message on every attempt."""
    plan = _engine.FoldPlan.build([
        _row("assistant", "round one " * 100, 1),
        _row("user", "never edit file X. task two", 2),
        _row("assistant", "round two " * 100, 3),
        _row("user", "task three", 4),
        _row("assistant", "round three " * 100, 5),
    ]).with_prior_summary("PRIOR SUMMARY")
    big = "x" * 8000  # ~4000 estimated tokens per big row (2 chars/token)
    prefix = [
        {"role": "system", "content": "H" * 8000},
        {"role": "user", "content": "g" * 200},
        {"role": "assistant", "content": big},
        {"role": "tool", "tool_call_id": "c1", "content": big},
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": big},
    ]

    attempts: list[list[dict]] = []

    class _OverflowUntilFitsMC:
        """Size-aware overflow: rejects while the request's estimated size
        exceeds the ceiling (2 chars/token), succeeds once it fits."""

        async def chat(self, messages, **kwargs):
            attempts.append(json.loads(json.dumps(messages)))
            est = sum(len(str(m.get("content") or "")) for m in messages) // 2
            if est > 750:
                raise _engine.ModelError(
                    "prompt too large: maximum of 750 tokens allowed in request"
                )
            return {"choices": [{"message": {"content": "<summary>T</summary>"}}]}

    summary = await _engine._summarize_with_degradation(
        _OverflowUntilFitsMC(), plan, None, None,
        tools=[{"type": "function", "function": {"name": "run_bash"}}],
        prefix_rows=prefix,
        prefix_history_from=2,
    )
    assert summary == "<summary>T</summary>"
    assert len(attempts) >= 2
    # Attempt 1 is the intact aligned shape.
    assert attempts[0][:6] == prefix
    # Each retry's prefix is a SHORTEVER head of the original (oldest
    # whole groups dropped first, head rows last), never a tail-broken one.
    for prev, curr in zip(attempts, attempts[1:]):
        n_prev = len(prev) - 1
        n_curr = len(curr) - 1
        assert n_curr < n_prev
        assert curr[:n_curr] == prev[:n_curr]
    # The end state is contract-only and still carries the #966 blocks.
    final = attempts[-1]
    assert len(final) == 1
    assert final[0]["role"] == "user"
    assert "PRIOR SUMMARY" in final[0]["content"]
    assert "never edit file X" in final[0]["content"]
    # The plan itself kept its rounds (only the prefix shrank).
    assert plan.transcript_rounds == 3


# ----------------------------------------------------- loop wiring (review)


@pytest.mark.asyncio
async def test_turn_start_pass_receives_live_tools(tmp_path, monkeypatch):
    """Review finding: the turn-start pass read `tools` before its
    assignment - an UnboundLocalError the pass's bare except swallowed,
    silently killing EVERY turn-start fold. The schemas must initialize
    before the pass. This test drives the loop's real argument assembly:
    on the old code the spy never fires at all."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop_mod, "load_config", cfgmod.load_config)
    cfgmod.save_config({
        "model": "m",
        "model_context": {"m": {"context_window": 10_000}},
    })

    cid = await create_conversation("tools-before-pass-1230")
    await set_conversation_usage(cid, 120_000, "m")
    for i in range(6):
        await add_message(cid, "user" if i % 2 == 0 else "assistant",
                          f"row {i} " * 200)

    calls: list[dict] = []

    async def spy_run(*args, **kwargs):
        calls.append(kwargs)
        return None, None

    monkeypatch.setattr(_engine, "run_compaction", spy_run)

    async def spy_chat(messages, tools=None, stream=True, model="", effort=""):
        class S:
            def __init__(self):
                self.events = iter([{"type": "finish"}])

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.events)
                except StopIteration:
                    raise StopAsyncIteration

        return S()

    monkeypatch.setattr(loop_mod.model_client, "chat", spy_chat)
    loop_mod._compaction_last_fold_tokens.pop(cid, None)

    async def _collect(gen):
        out = []
        async for line in gen:
            out.append(line)
        return out

    await _collect(loop_mod.run_agent(cid, "go", "."))

    assert len(calls) >= 1, "the turn-start fold pass never ran (the old "
    "UnboundLocalError path)"
    live_tools = calls[0].get("live_tools")
    assert isinstance(live_tools, list) and live_tools, (
        "live_tools must carry the turn's schemas"
    )


@pytest.mark.asyncio
async def test_rebuild_reports_new_tail_boundary():
    """Review finding: a rebuild replaces `messages` wholesale, so the
    captured `_fold_tails_from` goes stale and the next aligned fold's
    prefix slice can split an assistant/tool group. The rebuild now
    reports its new boundary; the refreshed slice must keep groups whole."""
    cid = await create_conversation("boundary-1230")
    for role, content in [
        ("user", "task one"),
        ("assistant", "work " * 300),
        ("user", "task two"),
        ("assistant", "more " * 300),
        ("user", "task three"),
        ("assistant", "final " * 300),
    ]:
        await add_message(cid, role, content)
    # Commit a real fold (strict_fold replay REQUIRES the metadata) that
    # folds rows 1-4: the replay becomes [compacted_history, row5, row6].
    # The watermark is the ROW ID of the newest folded row - ids are global
    # autoincrement, so read the 4th row's real id instead of guessing 4.
    all_rows = await get_messages(cid)
    await update_conversation(
        cid,
        touch_updated_at=False,
        compaction_summary="FOLD SUMMARY",
        compaction_watermark=all_rows[3]["id"],
    )
    head = [{"role": "system", "content": "H"}]
    replay = await loop_mod.load_history(cid, strict_fold=True)
    assert len(replay) == 3
    tails = [
        {"role": "user", "content": "objective tail"},
        {"role": "user", "content": "todo tail"},
    ]
    messages = head + replay + tails

    box: dict = {}
    rebuilt = await loop_mod.rebuild_after_mid_turn_fold(
        messages,
        cid,
        tails,
        asyncio.Event(),
        boundary_out=box,
    )
    assert rebuilt is not None
    assert box["value"] == 1 + len(replay)
    prefix = rebuilt[: box["value"]]
    # Groups are whole: no tool row without its assistant call (this
    # replay has none, and the boundary must never cut one mid-pair).
    roles = [m["role"] for m in prefix]
    assert roles == ["system", "user", "user", "assistant"]
