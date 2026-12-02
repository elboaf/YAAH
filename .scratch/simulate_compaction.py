"""Simulate one real auto-compaction fold (issue #852 / #883).

Drives the actual backend.agent.compaction_engine.run_compaction end-to-end
through the same path the model-call loop uses, with a fake model client so
no network is needed. Prints the status event the feature would emit.
"""
import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Isolate from the user's real data (mirrors backend/tests/conftest.py):
# redirect DB/config/skills/memory to a throwaway temp dir BEFORE importing
# backend, so this simulation never reads or writes the real store.
_T = tempfile.mkdtemp(prefix="yaah-sim-")
os.environ["YAAH_DB_PATH"] = os.path.join(_T, "agent.db")
os.environ["YAAH_CONFIG_PATH"] = os.path.join(_T, "config.json")
os.environ["YAAH_SKILLS_PATH"] = os.path.join(_T, "skills")
os.environ["YAAH_MEMORY_PATH"] = os.path.join(_T, "memory")
os.environ["YAAH_IMAGES_DIR"] = os.path.join(_T, "images")
os.environ["YAAH_NO_HOSTING"] = "1"

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.agent import loop as loop_mod
from backend.db.database import (
    create_conversation,
    get_messages,
    get_conversation,
    set_conversation_usage,
)


async def main():
    cid = await create_conversation("compaction-sim")

    # Seed a long history: several assistant rounds of big content so the
    # keep budget cannot cover them and the older rounds must fold.
    long_content = "x " * 1000  # ~500 tokens of content per round
    turns = [
        (1, "user", "task one"),
        (2, "assistant", long_content),
        (3, "tool", "tool result one"),
        (4, "assistant", long_content),
        (5, "user", "task two"),
        (6, "assistant", long_content),
        (7, "user", "task three"),
        (8, "assistant", long_content),
    ]
    for _role, role, content in turns:
        await loop_mod.add_message(cid, role, content)

    # Measured prompt size (provider-reported) above the trigger for a small
    # window. window 10000 -> eff 5392 -> trigger 1296 -> keep ~777.
    await set_conversation_usage(cid, 120_000, "m")
    cfg = {"model_context": {"m": {"context_window": 10000}}}

    # Fake summarizer: returns a bounded handoff document.
    class _FakeMC:
        async def chat(self, messages, **kwargs):
            return {"choices": [{"message": {"content": "<summary>FOLDED HANDOFF</summary>"}}]}

    policy = _policy.CompactionPolicy.defaults()
    breaker = _policy.CircuitBreaker()

    # Show what the policy decides before the engine runs.
    from backend.agent import context_window as _cw
    bare, api_base, api_key = _cw.split_model_route("m", cfg)
    window = await _cw.get_context_window(bare, cfg, api_base=api_base, api_key=api_key)
    eff = _policy.effective_context_window(window, policy.output_reserve_tokens, policy.output_safety_margin_tokens)
    trigger = _policy.compaction_trigger(eff, policy.buffer_tokens, policy.threshold_percent)
    keep = _policy.keep_budget(trigger, policy.keep_fraction, eff)
    print("=== policy decision ===")
    print(f"  context window : {window}")
    print(f"  effective window : {eff}")
    print(f"  trigger (fold if prompt > this) : {trigger}")
    print(f"  keep budget (recent history kept) : {keep}")
    print(f"  measured prompt_tokens : 120000  ->  should_compact: {_policy.should_compact(120000, trigger)}")
    print()

    emitted = []
    summary, watermark = await _engine.run_compaction(
        cid,
        _FakeMC(),
        cfg,
        "m",
        rows=await get_messages(cid),
        policy=policy,
        circuit_breaker=breaker,
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=lambda e: emitted.append(e),
    )

    print("=== engine result ===")
    print(f"  summary applied : {summary!r}")
    print(f"  watermark (newest folded row id) : {watermark}")
    conv = await get_conversation(cid)
    print(f"  conv.compaction_summary : {conv.get('compaction_summary')!r}")
    print(f"  conv.compaction_watermark : {conv.get('compaction_watermark')}")
    print(f"  conv.context_tokens (reset) : {conv.get('context_tokens')}")
    print()

    print("=== status event the loop would emit ===")
    for e in emitted:
        print(json.dumps(e, indent=2))
    print()

    print("=== immutability check ===")
    persisted = await get_messages(cid)
    print(f"  original rows still in transcript : {len(persisted)} (expected 8)")


asyncio.run(main())
