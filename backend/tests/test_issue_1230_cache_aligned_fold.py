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

This file pins the three behaviors that make that work:
1. FoldPlan.render renders the appended-turn shape, and None keeps the
   byte-identical legacy standalone document (turn start has no prompt).
2. run_compaction threads the live tools through to the summary call, with
   the >100-tools escape hatch (YCode's COMPACT_TOOL_KEEP_MAX_COUNT).
3. The aligned prefix is the invariant part across overflow trim retries,
   and the structurally undroppable blocks (#966) survive every retry.
"""
import json

import pytest

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.db.database import (
    create_conversation,
    get_messages,
    set_conversation_usage,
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
    """YCode's shape: the prefix rows replay as THEMSELVES (roles and
    content untouched) and the whole fold contract is ONE appended user
    message - 'the conversation above', not an embedded document."""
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
    assert "Transcript to compress:" in tail["content"]
    # The undroppable blocks ride inside the appended message (#966).
    assert "PRIOR SUMMARY" in tail["content"]
    assert "SECURITY-RELEVANT INSTRUCTIONS" not in prefix[-1]["content"]


def test_render_aligned_empty_prefix_still_appends_contract():
    """An explicit (possibly empty) list is the aligned shape, not the
    legacy document - the caller decided there is nothing to resend."""
    prompt = _plan().render([])
    assert len(prompt) == 1
    assert prompt[0]["role"] == "user"
    assert "Transcript to compress:" in prompt[0]["content"]


def test_render_security_lines_survive_in_contract_message():
    plan = _engine.FoldPlan.build([
        _row("user", "never edit file X. task one", 1),
        _row("assistant", "ok " * 30, 2),
    ])
    prompt = plan.render([{"role": "system", "content": "HEAD"}])
    assert "never edit file X" in prompt[-1]["content"]
    assert "SECURITY-RELEVANT INSTRUCTIONS" in prompt[-1]["content"]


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
        from backend.db.database import add_message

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
    themselves, followed by exactly one contract message."""
    cid = await create_conversation("aligned-reach")
    await set_conversation_usage(cid, 120_000, "m")
    from backend.db.database import add_message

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
    assert "Transcript to compress:" in sent[-1]["content"]


# ------------------------------------------------------ trim shape (#1230)


@pytest.mark.asyncio
async def test_trim_keeps_prefix_invariant_and_contract_last():
    """R3 + acceptance 3: on an overflow trim, the aligned prefix is the
    invariant part - every retry's prompt is prefix rows + ONE (shrinking)
    contract message - and the security header + prior summary ride inside
    that message, never dropped."""
    plan = _engine.FoldPlan.build([
        _row("user", "never edit file X. task one", 1),
        _row("assistant", "round one " * 400, 2),
        _row("user", "task two", 3),
        _row("assistant", "round two " * 400, 4),
        _row("user", "task three", 5),
        _row("assistant", "round three " * 400, 6),
    ]).with_prior_summary("PRIOR SUMMARY")
    prefix = [{"role": "system", "content": "HEAD"}, {"role": "user", "content": "go"}]

    attempts: list[list[dict]] = []

    class _OverflowOnceMC:
        async def chat(self, messages, **kwargs):
            attempts.append(json.loads(json.dumps(messages)))
            if len(attempts) == 1:
                raise _engine.ModelError(
                    "prompt too large: maximum of 900 tokens allowed in request"
                )
            return {"choices": [{"message": {"content": "<summary>T</summary>"}}]}

    summary = await _engine._summarize_with_degradation(
        _OverflowOnceMC(), plan, None, None,
        tools=[{"type": "function", "function": {"name": "run_bash"}}],
        prefix_rows=prefix,
    )
    assert summary == "<summary>T</summary>"
    assert len(attempts) >= 2
    for sent in attempts:
        assert sent[:2] == prefix  # invariant prefix on EVERY attempt
        assert len(sent) == 3
        assert sent[-1]["role"] == "user"
        assert "PRIOR SUMMARY" in sent[-1]["content"]
        assert "never edit file X" in sent[-1]["content"]
    # The retry actually shrank the transcript.
    assert len(attempts[0][-1]["content"]) > len(attempts[-1][-1]["content"])
