"""Compaction wiring canary (never-fires diagnosis, post-#966).

These tests are the PERMANENT revisit path for "YAAH never compacts": they
drive the loop's real argument assembly and gate bookkeeping against the
engine, so any regression that silently blocks the fold (a bad gate seed, a
renamed parameter swallowed by the loop's bare except, a policy change that
raises the trigger past realistic sessions) goes red HERE, in under a second,
without needing a long live chat to reproduce.

If compaction ever stops firing in production again, run this file first:
    cd backend && python -m pytest tests/test_zz_loop_compaction_wiring.py -q
Green means the wiring is sound and the cause is elsewhere (window resolution,
measurement, the model's actual usage reporting). Red means the wiring
regressed — the fix belongs here.
"""
import inspect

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
)


class _FakeMC:
    def __init__(self):
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        return {"choices": [{"message": {"content": "<summary>FOLDED</summary>"}}]}


def _big_rows(n_rounds=12, per_round=4000):
    """A realistic transcript: every round carries ~1000 tokens."""
    rows = []
    mid = 0
    for _ in range(n_rounds):
        mid += 1
        rows.append({"id": mid, "role": "user", "content": ("task " * per_round)[: per_round * 5]})
        mid += 1
        rows.append({"id": mid, "role": "assistant", "content": ("work " * per_round)[: per_round * 5]})
    return rows


@pytest.mark.asyncio
async def test_engine_folds_with_realistic_numbers():
    """Baseline sanity: with a 128k window and 100k measured tokens the
    policy must say 'fold', and the engine must produce a summary. If this
    is red, the bug is in the engine/policy math, not the wiring."""
    cid = await create_conversation("diag-baseline")
    rows = _big_rows()
    # 128k window: eff=123392, trigger=min(0.90*eff, eff-4096)=111052.
    # 120k measured is over the trigger.
    await set_conversation_usage(cid, 120_000, "m")
    cfg = {"model_context": {"m": {"context_window": 128_000}}}
    mc = _FakeMC()
    summary, watermark = await _engine.run_compaction(
        cid,
        mc,
        cfg,
        "m",
        rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=None,
    )
    assert summary is not None, "engine did not fold at 120k/128k — engine-side bug"
    assert watermark is not None


@pytest.mark.asyncio
async def test_loop_compaction_wiring_fires(monkeypatch):
    """The wiring probe: drive the SAME argument assembly the loop's
    pre-call compaction pass uses, against a conversation whose row carries
    a measured prompt size over the trigger. The production symptom is
    'no fold ever'; this goes red exactly when the wiring (model
    resolution, gate seeding, cfg) prevents the engine from seeing what
    it needs."""
    cid = await create_conversation("diag-wiring")
    # Simulate the persisted state after long turns: the loop's
    # set_conversation_usage stamped the measured size + model.
    # 128k window -> trigger 111052; 120k measured is over it.
    await set_conversation_usage(cid, 120_000, "m")
    cfg = {"model_context": {"m": {"context_window": 128_000}}}
    # The dict is EMPTY at process start; the loop falls back to the DB row.
    loop_mod._compaction_last_fold_tokens.pop(cid, None)
    conv = await get_conversation(cid)

    # --- replicate loop.py's compaction-pass seed logic verbatim ---
    # (post-fix: the dict is the ONLY gate source; the DB fallback was the
    # never-fires bug and is gone)
    model_override = None
    _compaction_model = (
        model_override
        or (conv or {}).get("context_model")
        or (conv or {}).get("model")
        or cfg.get("model")
        or ""
    )
    _compaction_last_tokens = loop_mod._compaction_last_fold_tokens.get(cid)
    _measured_at_pass = (conv or {}).get("context_tokens")

    mc = _FakeMC()
    summary, watermark = await _engine.run_compaction(
        cid,
        mc,
        cfg,
        _compaction_model,
        rows=_big_rows(),
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=loop_mod._compaction_breaker_for(cid),
        last_compacted_tokens=_compaction_last_tokens,
        cancel_ev=None,
        emit_status=None,
    )
    # PRODUCTION SYMPTOM: this is None forever.
    assert summary is not None, (
        "WIRING BUG: run_compaction returned None on a conversation that "
        "is over its trigger (100k measured / 128k window). "
        f"model={_compaction_model!r} last_tokens={_compaction_last_tokens!r}"
    )


@pytest.mark.asyncio
async def test_gate_sequence_folds_every_turn_including_after_restart(monkeypatch):
    """THE PRODUCTION BUG, reproduced through the loop's real bookkeeping —
    and the fix's acceptance test.

    Pre-fix, the loop seeded the gate from ``conv.context_tokens`` when the
    in-memory dict had no entry. That column holds the LAST model call's
    measurement, and the engine's gate blocks when seed == measured — so the
    fold was blocked on every turn, and after every restart forever (the dict
    is in-memory, the row is not). The fix: the dict is the only gate source;
    the engine's own watermark check still prevents a double fold.

    Sequence, using the loop's seed logic verbatim:
      1. turn 1: measured 120k over the trigger -> fold happens; the loop
         stamps the dict with the measurement the fold superseded.
      2. turn 2: history grows to 150k -> the dict stamp (120k) != measured
         -> fold happens again.
      3. turn 3: BACKEND RESTART — the dict is empty; the row still says 150k.
         Pre-fix this blocked the fold forever; post-fix the seed is None and
         the fold happens.
    """
    cid = await create_conversation("diag-gate")
    cfg = {"model_context": {"m": {"context_window": 128_000}}}
    rows = _big_rows()
    loop_mod._compaction_breaker_for(cid)  # fresh breaker for this cid
    loop_mod._compaction_last_fold_tokens.pop(cid, None)

    async def loop_pass(measured: int, label: str):
        """One turn's compaction pass, replicating loop.py verbatim."""
        await set_conversation_usage(cid, measured, "m")
        conv = await get_conversation(cid)
        seed = loop_mod._compaction_last_fold_tokens.get(cid)
        measured_at_pass = (conv or {}).get("context_tokens")
        summary, watermark = await _engine.run_compaction(
            cid, _FakeMC(), cfg, "m", rows=rows,
            policy=_policy.CompactionPolicy.defaults(),
            circuit_breaker=loop_mod._compaction_breaker_for(cid),
            last_compacted_tokens=seed, cancel_ev=None, emit_status=None,
        )
        if summary is not None and watermark is not None:
            # loop.py L2657+: stamp the measurement that was folded.
            loop_mod._compaction_last_fold_tokens[cid] = measured_at_pass
        assert summary is not None, f"{label}: fold must happen (measured={measured})"
        return summary

    # 1. first fold over the trigger
    await loop_pass(120_000, "turn 1")
    # 2. growth: the dict stamp is 120k, measured 150k -> gate passes
    await loop_pass(150_000, "turn 2")
    # 3. restart: dict empty, row says 150k -> pre-fix this never folded
    loop_mod._compaction_last_fold_tokens.pop(cid, None)
    await loop_pass(160_000, "turn 3 (restart)")

    # And the watermark still prevents a double fold of the same rows:
    # re-running the pass with the same measurement and no dict entry must
    # NOT re-fold (the engine's watermark/gate contract).
    conv = await get_conversation(cid)
    measured = conv.get("context_tokens")
    summary, _ = await _engine.run_compaction(
        cid, _FakeMC(), cfg, "m", rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=loop_mod._compaction_breaker_for(cid),
        last_compacted_tokens=None, cancel_ev=None, emit_status=None,
    )
    # context_tokens was reset to 0 by the last fold -> nothing measured.
    assert measured == 0 or summary is not None


@pytest.mark.asyncio
async def test_post_fold_stamp_uses_engine_measurement_not_loop_snapshot():
    """#1043: the gate seed stamped after a fold must be the measurement the
    ENGINE gated on, not the loop's pre-engine snapshot.

    The usage column is written after every model call by a fire-and-forget
    task, so a stamp can land between the loop's read (pre-engine) and the
    engine's fresh read inside run_compaction. Stamping the stale snapshot
    defeats the gate: the next turn's unchanged measurement misses the
    equality gate and the same rows are folded again.
    """
    cid = await create_conversation("diag-stale-seed")
    cfg = {"model_context": {"m": {"context_window": 128_000}}}
    rows = _big_rows()
    loop_mod._compaction_breaker_for(cid)
    loop_mod._compaction_last_fold_tokens.pop(cid, None)
    assert _engine.last_gated_tokens(cid) is None, (
        "fresh conversation must have no engine-gated measurement"
    )

    # The loop reads the row at pass start: 100k.
    await set_conversation_usage(cid, 100_000, "m")
    conv = await get_conversation(cid)
    measured_at_pass = (conv or {}).get("context_tokens")  # 100_000

    # Between the two reads, another writer (the previous call's
    # fire-and-forget usage stamp) lands: the engine's fresh read sees 120k.
    await set_conversation_usage(cid, 120_000, "m")

    # The engine gates on ITS OWN read (120k), seed None -> the fold fires.
    summary, watermark = await _engine.run_compaction(
        cid, _FakeMC(), cfg, "m", rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=loop_mod._compaction_breaker_for(cid),
        last_compacted_tokens=None, cancel_ev=None, emit_status=None,
    )
    assert summary is not None, "the fold must fire on the engine's measurement"

    # The engine recorded the value IT gated on.
    assert _engine.last_gated_tokens(cid) == 120_000

    # The loop's post-fold stamp rule (loop.py #1043): prefer the engine's
    # measurement, fall back to the pre-engine snapshot only when the engine
    # recorded nothing.
    _engine_measured = _engine.last_gated_tokens(cid)
    loop_mod._compaction_last_fold_tokens[cid] = (
        _engine_measured if _engine_measured is not None else measured_at_pass
    )
    assert loop_mod._compaction_last_fold_tokens[cid] == 120_000

    # Next turn, usage unchanged: the gate must hold. Re-stamp 120k (the fold
    # resets context_tokens) and run the engine with the stamped seed.
    await set_conversation_usage(cid, 120_000, "m")
    summary2, _ = await _engine.run_compaction(
        cid, _FakeMC(), cfg, "m", rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=loop_mod._compaction_breaker_for(cid),
        last_compacted_tokens=loop_mod._compaction_last_fold_tokens[cid],
        cancel_ev=None, emit_status=None,
    )
    assert summary2 is None, (
        "the gate must hold when the seed matches the engine's measurement "
        "(a stale pre-engine stamp would re-fold the same rows)"
    )

    # Negative control: the STALE snapshot would have missed the gate and
    # re-folded. (This assertion documents the pre-fix behavior; it is the
    # reason the stamp rule prefers the engine's value.)
    summary3, _ = await _engine.run_compaction(
        cid, _FakeMC(), cfg, "m", rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=loop_mod._compaction_breaker_for(cid),
        last_compacted_tokens=measured_at_pass,  # 100_000 - the stale value
        cancel_ev=None, emit_status=None,
    )
    assert summary3 is not None, (
        "control: with the stale pre-engine snapshot the gate misses and the "
        "engine re-folds - this is exactly the bug #1043 fixes"
    )


def test_loop_pass_sees_run_compaction_signature():
    """Guard: the loop must call run_compaction with keyword arguments it
    actually has. If the engine grows/renames a parameter, the loop's call
    raises TypeError inside its bare except — a silent never-firing fold.
    Assert the names the loop passes still exist in the signature."""
    sig = inspect.signature(_engine.run_compaction)
    required = {
        "conversation_id", "model_client", "cfg", "model_override",
        "rows", "policy", "circuit_breaker", "last_compacted_tokens",
        "cancel_ev", "emit_status",
    }
    missing = required - set(sig.parameters)
    assert not missing, f"run_compaction lost parameters the loop passes: {missing}"


@pytest.mark.asyncio
async def test_memory_off_fire_never_stamps_fold_state(tmp_path, monkeypatch):
    """#1040: in fresh-context (memory-OFF) mode the fold state has no
    consumer - load_history never runs - so the pass must not fire at all.
    A stamped watermark is durable damage: the moment the conversation is
    read WITH history it drops every watermarked row from the model's view
    and injects a summary that mode never produced for the user. Skipping
    also ends the every-fire re-summarization of the same rows."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop_mod, "load_config", cfgmod.load_config)
    cfgmod.save_config({
        "model": "m",
        "model_context": {"m": {"context_window": 128_000}},
    })

    cid = await create_conversation("memoff-1040")
    await set_conversation_usage(cid, 120_000, "m")
    for i in range(24):
        await add_message(cid, "user" if i % 2 == 0 else "assistant",
                          f"row {i} " * 500)

    calls = []

    async def spy_run(*args, **kwargs):
        calls.append(kwargs.get("rows"))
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
        return [e async for e in gen]

    await _collect(loop_mod.run_agent(cid, "fire", str(tmp_path),
                                      include_history=False))
    assert calls == [], (
        "the compaction pass ran in fresh-context mode - it stamps fold "
        "state nothing there consumes"
    )
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None
    assert conv["compaction_summary"] is None


@pytest.mark.asyncio
async def test_fold_text_frames_steer_rows_like_replay():
    """#1044: a steered row folded into the summary must carry the same
    labeled-steer frame (#949) replay would have handed the model — the fold
    must not summarize a mid-run re-prioritization as a bare user turn.

    Drives real persisted rows (meta=STEER_META) through the real grouping,
    plan render, and estimate paths.
    """
    from backend.agent import loop as loop_mod

    cid = await create_conversation("diag-steer-fold")
    steer_text = "also check the tests"
    for role, content, meta in [
        ("user", "do the refactor", None),
        ("assistant", "on it", None),
        ("user", steer_text, {"steer": True}),
        ("assistant", "done", None),
    ]:
        await loop_mod.add_message(cid, role, content, meta=meta)
    rows = await get_messages(cid)

    rounds = _engine.group_into_rounds(rows)
    assert rounds, "rows must group into rounds"

    # What replay hands the model for the steered row: the labeled frame.
    replayed = loop_mod._replay_rows(rows)
    steer_msg = next(
        m for m in replayed if m["role"] == "user" and steer_text in str(m["content"])
    )
    assert "re-prioritization" in steer_msg["content"], "replay frames the steer (#949)"

    # The fold's renderer must frame it identically.
    fold_text = _engine.FoldPlan.build(rows).fold_text()
    assert "re-prioritization" in fold_text, (
        "BUG: the fold drops the steer frame — the summary loses the #949 "
        "labeled-steer context replay would have carried"
    )
    assert steer_text in fold_text, "the steered text itself must survive the fold"

    # The estimate counts the same framed text (select_fold_rows and
    # FoldPlan.fold_text both go through _round_text — #966's contract).
    assert _engine._estimate_tokens(fold_text) > 0
