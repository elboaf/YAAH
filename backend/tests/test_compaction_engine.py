"""Compaction engine (issue #852 follow-up, #883).

These tests exercise the side-effecting half of the fold: how the engine
groups the replayed message rows into rounds, where the cut lands, what the
summary call prompt carries, and how load_history replays a folded
conversation. The tests assert the external behaviour at the assembled-prompt
seam, not the internals. The DB is the conftest throwaway (isolated per run);
each test uses its own autoincremented conversation id, so there is no
cross-test contamination.
"""
import asyncio

import pytest

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.agent import loop as loop_mod
from backend.agent import model_client as mc
from backend.db.database import (
    create_conversation,
    get_messages,
    get_conversation,
    set_conversation_usage,
    update_conversation,
)


def _row(mid, role, content):
    return {"id": mid, "conversation_id": 1, "role": role, "content": content}


async def _ensure_watermark_column():
    """Guard against a stale read: under CI's -n 2 (shared agent.db) a second
    process's first connection can SELECT * FROM conversations before the
    compaction_watermark column migration has landed. Wait for it so the test
    never reads a row snapshot taken before the column existed.
    """
    from backend.db import database as dbmod

    for _ in range(20):
        cols = await dbmod._conversation_columns()
        if "compaction_watermark" in cols:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("compaction_watermark column never appeared")


# ------------------------------------------------------------------ rounds


class TestRoundGrouping:
    def test_groups_assistant_and_following_tool(self):
        rows = [
            _row(1, "user", "hi"),
            _row(2, "assistant", "let me think"),
            _row(3, "tool", "result"),
            _row(4, "assistant", "done"),
        ]
        rounds = _engine.group_into_rounds(rows)
        # Leading rows + the first assistant turn form one round; the second
        # assistant turn starts the next. The engine keeps consecutive rows
        # together (the leading user row seeds the first round).
        assert len(rounds) == 2
        assert [r["id"] for r in rounds[0]] == [1, 2, 3]
        assert [r["id"] for r in rounds[1]] == [4]

    def test_leading_rows_seed_first_round(self):
        rows = [_row(1, "user", "first"), _row(2, "user", "again")]
        rounds = _engine.group_into_rounds(rows)
        assert len(rounds) == 1
        assert [r["id"] for r in rounds[0]] == [1, 2]

    def test_empty_rows(self):
        assert _engine.group_into_rounds([]) == []


class TestSelectFold:
    def test_folds_older_rounds_keeps_recent(self):
        # Each round carries ~200 tokens of content. Keep budget of 10 tokens
        # means only the most recent round (2 tokens) fits; the rest fold.
        rows = [
            _row(1, "user", "r1 " * 100),
            _row(2, "assistant", "a1 " * 100),
            _row(3, "tool", "t1 " * 100),
            _row(4, "assistant", "a2 " * 100),
            _row(5, "assistant", "a3"),  # ~2 tokens, fits the keep budget
        ]
        rounds = _engine.group_into_rounds(rows)
        kept, watermark = _engine.select_fold_rows(rows, rounds, keep_budget=10)
        # watermark is the newest folded row id; kept keeps only the newer
        # rows (those after the watermark).
        assert watermark is not None
        assert watermark < max(r["id"] for r in rows)
        assert min(r["id"] for r in kept) > watermark

    def test_no_fold_when_budget_covers_all(self):
        rows = [_row(1, "user", "u"), _row(2, "assistant", "a")]
        rounds = _engine.group_into_rounds(rows)
        kept, watermark = _engine.select_fold_rows(rows, rounds, keep_budget=100000)
        assert watermark is None
        assert len(kept) == len(rows)


# ---------------------------------------------------------------- prompt


class TestSummaryPrompt:
    def test_tool_free_plain_text(self):
        rows = [_row(1, "user", "u"), _row(2, "assistant", "a")]
        prompt = _engine.build_summary_prompt(rows, [])
        # System carries the contract; the user message carries the fold.
        assert len(prompt) == 2
        assert prompt[0]["role"] == "system"
        assert "<analysis>" in prompt[0]["content"]
        assert "<summary>" in prompt[0]["content"]
        assert prompt[1]["role"] == "user"
        # No tools field at all -> tool-free.
        assert "tools" not in prompt[0]
        assert "tools" not in prompt[1]

    def test_security_instructions_copied_verbatim(self):
        rows = [_row(1, "user", "never edit file X")]
        prompt = _engine.build_summary_prompt(rows, ["never edit file X"])
        assert "never edit file X" in prompt[1]["content"]


# ------------------------------------------------------------------- replay


@pytest.mark.asyncio
async def test_load_history_injects_summary_and_skips_watermark():
    cid = await create_conversation("folded")
    # Rows 1-3 are the folded (old) part; rows 4-5 are the recent part.
    for role, content in [
        ("user", "old turn one"),
        ("assistant", "old reply"),
        ("tool", "old tool result"),
        ("user", "new turn"),
        ("assistant", "new reply"),
    ]:
        await loop_mod.add_message(cid, role, content)
    # Set the watermark against the actual row ids (they start at whatever the
    # throwaway DB hands out, not necessarily 1). The first three rows are the
    # folded part; the watermark is the newest of them.
    # Guard against a stale read: under CI's -n 2 (shared agent.db) a second
    # process's migration pass can skip the compaction_watermark ALTER when its
    # schema check runs before the first process has committed it, leaving this
    # connection's reads of the row NULL. Wait for the column to exist first.
    await _ensure_watermark_column()
    persisted = await get_messages(cid)
    old_ids = [r["id"] for r in persisted[:3]]
    watermark = max(old_ids)
    # Apply the fold on the conversation row (immutable).
    await update_conversation(
        cid,
        touch_updated_at=False,
        compaction_summary="SUMMARY OF OLD TURNS",
        compaction_watermark=int(watermark),
    )
    replayed = await loop_mod.load_history(cid)
    # The folded rows are gone; only the recent rows survive in the replay.
    contents = [m["content"] for m in replayed]
    assert "old reply" not in contents
    assert "new reply" in contents
    # The fold summary is injected as the oldest message.
    assert replayed[0]["content"].strip().startswith("<compacted_history>")
    assert "SUMMARY OF OLD TURNS" in replayed[0]["content"]
    # The original message rows are untouched (immutability).
    persisted = await get_messages(cid)
    assert "old reply" in [m["content"] for m in persisted]


@pytest.mark.asyncio
async def test_load_history_without_fold_is_unchanged():
    cid = await create_conversation("not-folded")
    await loop_mod.add_message(cid, "user", "hello")
    await loop_mod.add_message(cid, "assistant", "hi there")
    replayed = await loop_mod.load_history(cid)
    assert [m["content"] for m in replayed] == ["hello", "hi there"]


# ------------------------------------------------------------------- engine


@pytest.mark.asyncio
async def test_run_compaction_nothing_measured_returns_none():
    cid = await create_conversation("unmeasured")
    # No context_tokens set -> nothing to fold.
    summary, watermark = await _engine.run_compaction(
        cid,
        None,
        {},
        "",
        rows=[],
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=None,
    )
    assert summary is None
    assert watermark is None


@pytest.mark.asyncio
async def test_lifecycle_call_id_unique_per_attempt():
    """#1215 review: a failed reactive fold and the escalation that follows
    share conversation AND phase. The old f"compact-{cid}-{phase}" gave
    both attempts the same call_id, and the frontend rejects the second
    tool_start as a duplicate - the successful fold's chip never rendered.
    Every attempt must get a distinct lifecycle id.

    Two attempts on TWO fresh conversations (a second attempt on the same
    conversation would hit the prior-watermark floor and fold nothing -
    the point of the test is the call_id, not the fold window)."""
    ids: list[str] = []

    class _FakeMC:
        async def chat(self, messages, **kwargs):
            return {
                "choices": [{"message": {"content": "<summary>FOLDED</summary>"}}]
            }

    def _emit(e):
        if e.get("type") == "tool_start" and e.get("name") == "compact_history":
            ids.append(e.get("call_id"))

    cfg = {"model_context": {"m": {"context_window": 10000}}}
    for attempt in range(2):
        cid = await create_conversation(f"fold-ids-{attempt}")
        long_content = "x " * 1000
        for mid, role, content in [
            (1, "user", "task one"),
            (2, "assistant", long_content),
            (3, "tool", "tool result one"),
            (4, "assistant", long_content),
            (5, "user", "task two"),
            (6, "assistant", long_content),
        ]:
            await loop_mod.add_message(cid, role, content)
        await set_conversation_usage(cid, 120_000, "m")
        summary, watermark = await _engine.run_compaction(
            cid,
            _FakeMC(),
            cfg,
            "m",
            rows=await get_messages(cid),
            policy=_policy.CompactionPolicy.defaults(),
            circuit_breaker=_policy.CircuitBreaker(),
            last_compacted_tokens=None,
            cancel_ev=None,
            emit_status=_emit,
            # phase="reactive" is the one phase exempt from the monotonic
            # same-size gate (a reactive trigger IS this exact size).
            phase="reactive",
        )
        assert summary == "<summary>FOLDED</summary>"
    assert len(ids) == 2, f"expected two lifecycle starts, got {ids}"
    assert ids[0] != ids[1], "two fold attempts shared one lifecycle id"

@pytest.mark.asyncio
async def test_no_cut_attempts_same_conversation_get_unique_ids():
    """#1216 review round 2 (the CodeRabbit follow-up ask): repeated
    NO-CUT attempts on the SAME conversation and phase must still get
    distinct lifecycle ids. The prior uniqueness test used two fresh
    conversations, so it would pass even if the id were built only from
    conversation + phase. Shape: the trigger fires (measured way over)
    but the prior watermark covers every row, so the cut finds nothing
    to fold - the no-cut path emits its failed tool_start/tool_result
    pair. Two rising measurements, same cid, same phase: the ids must
    differ or the frontend would reject the second start as a
    duplicate."""
    ids: list[str] = []
    results: list[str] = []

    def _emit(e):
        if e.get("name") != "compact_history":
            return
        if e.get("type") == "tool_start":
            ids.append(e.get("call_id"))
        elif e.get("type") == "tool_result":
            results.append(e.get("call_id"))

    class _FakeMC:
        async def chat(self, messages, **kwargs):  # pragma: no cover
            raise AssertionError("the no-cut path must not call the model")

    cfg = {"model_context": {"m": {"context_window": 10000}}}
    cid = await create_conversation("fold-ids-no-cut")
    long_content = "x " * 1000
    for role, content in [
        ("user", "task one"),
        ("assistant", long_content),
        ("tool", "tool result one"),
        ("assistant", long_content),
        ("user", "task two"),
        ("assistant", long_content),
    ]:
        await loop_mod.add_message(cid, role, content)
    # A watermark above every row id: the cut can fold nothing.
    rows = await get_messages(cid)
    top = max(r["id"] for r in rows if r.get("id") is not None)
    await update_conversation(cid, compaction_watermark=top)
    for measured in (120_000, 121_000):
        summary, watermark = await _engine.run_compaction(
            cid,
            _FakeMC(),
            cfg,
            "m",
            rows=await get_messages(cid),
            policy=_policy.CompactionPolicy.defaults(),
            circuit_breaker=_policy.CircuitBreaker(),
            last_compacted_tokens=None,
            cancel_ev=None,
            emit_status=_emit,
            phase="mid_turn",
            measured_tokens=measured,
            # The escalation shape (a failed reactive fold followed by its
            # no-rounds-kept escalation - the exact scenario the finding
            # describes): force_keep_rounds=0 with a watermark covering
            # every row leaves the cut nothing to fold -> the no-cut path.
            force_keep_rounds=0,
        )
        assert summary is None and watermark is None, (
            "the fixture folded or took the covered-repair path - it no "
            "longer exercises the no-cut emit path"
        )
    assert len(ids) == 2, f"expected two no-cut starts, got {ids}"
    assert ids[0] != ids[1], (
        "repeated no-cut attempts on one conversation shared a lifecycle id"
    )
    assert results == ids, "every no-cut start must be settled by a result"


@pytest.mark.asyncio
async def test_run_compaction_over_trigger_folds():
    cid = await create_conversation("fold-me")
    # Seed a long history. The recent rounds carry enough content that the
    # keep budget (see below) cannot cover them, forcing a fold of the older
    # rounds. Each round's content is large enough that the corrected
    # per-round token estimate (a round is counted once, not once per row)
    # still exceeds keep_budget once the newest round is kept.
    long_content = "x " * 1000  # ~500 tokens per round of content
    for mid, role, content in [
        (1, "user", "task one"),
        (2, "assistant", long_content),
        (3, "tool", "tool result one"),
        (4, "assistant", long_content),
        (5, "user", "task two"),
        (6, "assistant", long_content),
    ]:
        await loop_mod.add_message(cid, role, content)
    # Measured prompt size above the trigger for the small window.
    await set_conversation_usage(cid, 120_000, "m")
    # window 10000 -> eff 5392 -> trigger 1296 -> keep ~777. Each round carries
    # ~500 tokens; keeping the newest round (~500) then exceeds keep on the
    # next round, so the older rounds fold.
    cfg = {"model_context": {"m": {"context_window": 10000}}}

    class _FakeMC:
        async def chat(self, messages, **kwargs):
            return {
                "choices": [{"message": {"content": "<summary>FOLDED</summary>"}}]
            }

    emitted = []
    summary, watermark = await _engine.run_compaction(
        cid,
        _FakeMC(),
        cfg,
        "m",
        rows=await get_messages(cid),
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=lambda e: emitted.append(e),
    )
    assert summary == "<summary>FOLDED</summary>"
    assert watermark is not None
    # The conversation row now carries the fold.
    conv = await get_conversation(cid)
    assert conv["compaction_summary"] == "<summary>FOLDED</summary>"
    assert conv["compaction_watermark"] == watermark
    # context_tokens was reset so the next call re-measures.
    assert conv["context_tokens"] == 0
    # A status event was emitted.
    assert any(e.get("type") == "compaction" for e in emitted)
    # Immutability: the original rows are still in the transcript.
    persisted = await get_messages(cid)
    assert len(persisted) == 6


@pytest.mark.asyncio
async def test_run_compaction_monotonic_gate():
    cid = await create_conversation("gated")
    await set_conversation_usage(cid, 100_000, "m")
    cfg = {"model_context": {"m": {"context_window": 1000}}}

    calls = {"n": 0}

    class _FakeMC:
        async def chat(self, messages, **kwargs):
            calls["n"] += 1
            return {
                "choices": [{"message": {"content": "<summary>FOLDED</summary>"}}]
            }

    summary, watermark = await _engine.run_compaction(
        cid,
        _FakeMC(),
        cfg,
        "m",
        rows=[],
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=100_000,  # same as measured -> gate blocks
        cancel_ev=None,
        emit_status=None,
    )
    assert summary is None
    assert watermark is None
    assert calls["n"] == 0


# ------------------------------------------------------- #950 resolution


class _FakeMC:
    """A summarizer that returns a non-empty summary on demand."""

    def __init__(self):
        self.n = 0

    async def chat(self, messages, **kwargs):
        self.n += 1
        return {"choices": [{"message": {"content": "<summary>FOLDED</summary>"}}]}


def _long_rows():
    """Rows sized so the keep budget forces a fold once the trigger fires."""
    long_content = "x " * 1000  # ~500 tokens per round of content
    return [
        _row(1, "user", "task one"),
        _row(2, "assistant", long_content),
        _row(3, "tool", "tool result one"),
        _row(4, "assistant", long_content),
        _row(5, "user", "task two"),
        _row(6, "assistant", long_content),
    ]


@pytest.mark.asyncio
async def test_run_compaction_passes_router_endpoint(monkeypatch):
    # #950 fix 1 (fatal): the compaction path must hand get_context_window the
    # owning provider's api_base/api_key so the Ollama / llama.cpp-router
    # probes actually run, instead of bailing on an empty base and leaving only
    # the built-in table (which returns None for an unknown id -> no fold).
    cid = await create_conversation("endpoint")
    await set_conversation_usage(cid, 120_000, "prov::model")
    captured = {}

    async def fake_window(model, cfg=None, api_base=None, api_key=None):
        captured["model"] = model
        captured["api_base"] = api_base
        captured["api_key"] = api_key
        return 10_000

    monkeypatch.setattr(_engine._cw, "get_context_window", fake_window)
    cfg = {
        "providers": {
            "prov": {"api_base": "http://192.168.1.170:8080/v1", "api_key": "k"}
        }
    }
    rows = _long_rows()
    summary, watermark = await _engine.run_compaction(
        cid,
        _FakeMC(),
        cfg,
        "prov::model",
        rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=None,
    )
    # The probe ran against the OWNING provider's endpoint, with the bare id.
    assert captured["api_base"] == "http://192.168.1.170:8080/v1"
    assert captured["api_key"] == "k"
    assert captured["model"] == "model"  # bare id, provider part stripped
    # ...and a resolvable window produced a fold.
    assert summary == "<summary>FOLDED</summary>"
    assert watermark is not None


@pytest.mark.asyncio
async def test_run_compaction_resolves_context_model(monkeypatch):
    # #950 fix 2: the window is resolved from context_model (the model the
    # prompt size was measured on), not the pinned conv["model"] -- which
    # diverges after the global default moves. The loop's per-turn override
    # still wins.
    cid = await create_conversation("ctx-model")
    await set_conversation_usage(cid, 120_000, "stamped")
    # Pin a DIFFERENT model on the row (the old code read this one).
    await update_conversation(cid, touch_updated_at=False, model="pinned")
    captured = {}

    async def fake_window(model, cfg=None, api_base=None, api_key=None):
        captured["model"] = model
        return 10_000

    monkeypatch.setattr(_engine._cw, "get_context_window", fake_window)
    rows = _long_rows()
    summary, watermark = await _engine.run_compaction(
        cid,
        _FakeMC(),
        {},  # no model key -> the conv row is the source
        "",  # no per-turn override -> conv["context_model"] wins
        rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=None,
    )
    assert captured["model"] == "stamped"
    assert summary == "<summary>FOLDED</summary>"
    assert watermark is not None


@pytest.mark.asyncio
async def test_run_compaction_override_wins_over_context_model(monkeypatch):
    # The loop's per-turn model_override (a model picked this turn) takes
    # precedence over the stamped context_model.
    cid = await create_conversation("override")
    await set_conversation_usage(cid, 120_000, "stamped")
    captured = {}

    async def fake_window(model, cfg=None, api_base=None, api_key=None):
        captured["model"] = model
        return 10_000

    monkeypatch.setattr(_engine._cw, "get_context_window", fake_window)
    rows = _long_rows()
    summary, _ = await _engine.run_compaction(
        cid,
        _FakeMC(),
        {},
        "override",  # bare per-turn model: the source, not the conv row
        rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=None,
    )
    assert captured["model"] == "override"
    assert summary == "<summary>FOLDED</summary>"


@pytest.mark.asyncio
async def test_fold_is_floored_at_the_prior_watermark():
    """#1037: the only guard against re-folding already-summarized rows
    was the in-memory gate seed, which does not survive a restart - and
    the apply's two writes are not atomic. With the seed lost and the
    measurement unchanged, the fold must NOT re-cover rows under the
    prior watermark (no summarizer call on already-folded rows); the row
    is repaired by resetting the measurement instead."""
    from backend.agent import compaction as _policy
    from backend.agent import compaction_engine as _engine
    from backend.agent import loop as loop_mod
    from backend.db.database import (
        create_conversation, get_conversation, set_conversation_usage,
    )

    class FakeMC:
        def __init__(self):
            self.calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            return {"choices": [{"message": {"content": "<summary>FOLDED</summary>"}}]}

    cid = await create_conversation("floor-1037")
    cfg = {"model_context": {"m": {"context_window": 128_000}}}
    rows = []
    mid = 0
    for _ in range(12):
        mid += 1
        rows.append({"id": mid, "role": "user", "content": ("task " * 4000)[:20000]})
        mid += 1
        rows.append({"id": mid, "role": "assistant", "content": ("work " * 4000)[:20000]})

    await set_conversation_usage(cid, 120_000, "m")
    summary, wm = await _engine.run_compaction(
        cid, FakeMC(), cfg, "m", rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None, cancel_ev=None, emit_status=None)
    assert summary is not None and wm is not None

    # The crash window: same measurement, fresh process state (no stamp).
    await set_conversation_usage(cid, 120_000, "m")
    loop_mod._compaction_last_fold_tokens.pop(cid, None)
    mc = FakeMC()
    summary2, _wm2 = await _engine.run_compaction(
        cid, mc, cfg, "m", rows=rows,
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None, cancel_ev=None, emit_status=None)
    assert mc.calls == 0, "already-covered rows reached the summarizer again"
    # The prior summary is carried forward unchanged (the fold did not fire).
    assert summary2 == summary


def test_image_parts_row_contributes_text_and_marker():
    """#1038: _replay_rows turns an image-bearing user row into a parts
    list, and _round_text's old `not isinstance(content, list)` guard
    skipped the whole row - an image round folded away with no trace.
    The parts-list shape now contributes its text parts plus an image
    marker, like every other row shape."""
    from backend.agent import compaction_engine as _engine

    parts = [
        {"type": "text", "text": "PARTS_TEXT_MARKER what is in this photo"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        {"type": "text", "text": "store/rel/img-1.png"},
    ]
    text = _engine._round_text([{"id": 3, "role": "user", "content": parts}])
    assert "PARTS_TEXT_MARKER" in text
    assert "1 image" in text

    plan = _engine.FoldPlan.build([
        {"id": 1, "role": "user", "content": parts},
        {"id": 2, "role": "assistant", "content": "Nice photo."},
    ])
    assert "PARTS_TEXT_MARKER" in plan.render()[-1]["content"]


def test_image_only_parts_row_still_carries_the_marker():
    """#1038: an image-only parts row (no text at all) must still
    contribute its marker - the image's existence is the trace."""
    from backend.agent import compaction_engine as _engine

    parts = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBB"}},
    ]
    text = _engine._round_text([{"id": 4, "role": "user", "content": parts}])
    assert "2 images" in text


# ------------------------------------------------- #1199 review-round fixes


def test_calibrated_cut_measures_with_estimate_messages():
    """#1199 review: the calibrated branch of the legacy budget cut must
    measure each round with the SAME estimator the calibration ratio was
    recorded against (estimate_messages: chars/2 + per-message overhead).
    The old code applied the ratio to the raw chars/4 guess - a mixed-unit
    comparison, the exact defect class #1188 fixed for the trigger."""
    old_round = [_row(1, "user", "x " * 4000)]
    new_round = [_row(2, "assistant", "done")]
    rounds = [old_round, new_round]
    est = _policy.estimate_messages(old_round)
    raw = _engine._estimate_tokens(_engine._round_text(old_round))
    # Sanity: the two estimators differ (that is the point of the fix).
    assert est != raw
    # A budget of exactly the calibrated estimate fits the old round
    # (estimate_messages measures it), so nothing folds - the calibrated
    # branch measures with estimate_messages, not the raw guess.
    # keep_rounds=None selects the legacy budget walk (the branch under
    # fix). The walk folds when a round does not fit AND something was
    # already kept, so the budget must first cover the newest round.
    kept, wm = _engine.select_fold_rows(
        rounds, rounds,
        keep_budget=est + _policy.estimate_messages(new_round),
        keep_rounds=None, calibrate=1.0,
    )
    assert wm is None and len(kept) == 2
    # Same budget against a 2x ratio: the old round's calibrated
    # measurement doubles and no longer fits, so it folds.
    kept2, wm2 = _engine.select_fold_rows(
        rounds, rounds,
        keep_budget=est + _policy.estimate_messages(new_round),
        keep_rounds=None, calibrate=2.0,
    )
    assert wm2 == 1 and kept2 == [_row(2, "assistant", "done")]


def test_round_text_counts_tool_call_args_with_text():
    """#1199 review: an assistant emission with BOTH text and tool calls
    must contribute both to the estimate. The old exclusive branches
    counted only the text, deferring the fold precisely when a large tool
    call grows the prompt."""
    rows = [{
        "id": 1, "role": "assistant", "content": "Updating the file.",
        "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "write_file", "arguments": "Y" * 8000},
        }],
    }]
    text = _engine._round_text(rows)
    assert "Updating the file." in text
    assert "write_file" in text
    assert "Y" * 100 in text
    # The estimate reflects the full contribution, not just the sentence.
    assert _policy.estimate_messages(rows) > 3000
    # The empty-content case keeps its old behavior (tool calls only).
    rows2 = [{
        "id": 2, "role": "assistant", "content": "",
        "tool_calls": rows[0]["tool_calls"],
    }]
    text2 = _engine._round_text(rows2)
    assert "Updating the file." not in text2
    assert "write_file" in text2
# ------------------------------------------------- lifecycle events (#1213)


@pytest.mark.asyncio
async def test_fold_lifecycle_events_are_emitted_and_streamed_live():
    """#1213: the fold's lifecycle goes on the wire as tool-style events
    (name ``compact_history``) so the chat can SHOW the fold instead of
    going silent while the summary runs.

    The ordering is the point: tool_start + the first tool_progress land
    BEFORE the summary call returns (the old shape collected every event
    and yielded it after the fold returned - the UI saw nothing through
    the multi-second summary call). The tool_result with the folded
    headline lands after the fold commits.
    """
    cid = await create_conversation("fold-lifecycle")
    long_content = "x " * 1000
    for role, content in [
        ("user", "task one"),
        ("assistant", long_content),
        ("tool", "tool result one"),
        ("assistant", long_content),
        ("user", "task two"),
        ("assistant", long_content),
    ]:
        await loop_mod.add_message(cid, role, content)
    await set_conversation_usage(cid, 120_000, "m")
    cfg = {"model_context": {"m": {"context_window": 10000}}}

    class _SlowSummaryMC:
        """A summary client that yields to the event loop before answering."""

        async def chat(self, messages, **kwargs):
            await asyncio.sleep(0.05)
            return {
                "choices": [{"message": {"content": "<summary>FOLDED</summary>"}}]
            }

    emitted: list = []

    # Spy the summary call to record the wire state at its start: with the
    # old collect-then-yield shape nothing would be on the wire yet.
    _orig_summary_call = _engine._summary_call
    seen_at_summary_start: list = []

    async def _spying_summary_call(*args, **kwargs):
        seen_at_summary_start.append(list(emitted))
        return await _orig_summary_call(*args, **kwargs)

    _engine._summary_call = _spying_summary_call
    try:
        summary, watermark = await _engine.run_compaction(
            cid,
            _SlowSummaryMC(),
            cfg,
            "m",
            rows=await get_messages(cid),
            policy=_policy.CompactionPolicy.defaults(),
            circuit_breaker=_policy.CircuitBreaker(),
            last_compacted_tokens=None,
            cancel_ev=None,
            emit_status=emitted.append,
        )
    finally:
        _engine._summary_call = _orig_summary_call

    assert summary is not None and watermark is not None
    # The lifecycle chip pair: start -> result, both named compact_history.
    starts = [e for e in emitted if e.get("type") == "tool_start"
              and e.get("name") == "compact_history"]
    results = [e for e in emitted if e.get("type") == "tool_result"
               and e.get("name") == "compact_history"]
    assert len(starts) == 1, emitted
    assert len(results) == 1, emitted
    assert starts[0]["call_id"] == results[0]["call_id"]
    # The result carries the human headline in `output` (the UI renders it
    # verbatim) and the machine fields.
    res = results[0]["result"]
    assert "folded" in res.get("output", "")
    assert "watermark" in res.get("output", "")
    assert res.get("rounds_folding", 0) >= 1
    # The first progress chunk ("summarizing N rounds...") was on the wire
    # BEFORE the summary call started - that is the live-streaming proof.
    pre_summary = seen_at_summary_start[0]
    pre_types = [e.get("type") for e in pre_summary]
    assert "tool_start" in pre_types, pre_summary
    assert any(e.get("type") == "tool_progress" for e in pre_summary), pre_summary
    # No result yet while the summary runs.
    assert not any(e.get("type") == "tool_result" for e in pre_summary)


@pytest.mark.asyncio
async def test_trim_retry_reports_progress_before_each_attempt():
    """#1213: the trim-retry loop inside the summarizer reports through
    on_progress - the chip shows WHY the summary is taking rounds instead
    of going silent through them. A provider that rejects the first
    summary call with a typed overflow produces one progress report (the
    retry) before the next attempt succeeds."""
    cid = await create_conversation("fold-trim-retry")
    for role, content in [
        ("user", "task one"),
        ("assistant", "x " * 1000),
        ("user", "task two"),
        ("assistant", "x " * 1000),
    ]:
        await loop_mod.add_message(cid, role, content)
    await set_conversation_usage(cid, 120_000, "m")
    cfg = {"model_context": {"m": {"context_window": 10000}}}

    class _RejectingOnceMC:
        def __init__(self):
            self.calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise mc.ModelContextExceeded(
                    "request (120000 tokens) exceeds the available context "
                    "size (10000 tokens)",
                    request_tokens=120_000,
                    limit=10_000,
                )
            if kwargs.get("stream"):
                # #1215: the summary call streams; the rejection above is
                # raised at stream START (the real chat raises before the
                # iterator is returned), so the stream path never begins.
                async def _ok_stream():
                    yield {"type": "content", "text": "<summary>FOLDED</summary>"}
                    yield {"type": "finish", "reason": "stop"}
                return _ok_stream()
            return {
                "choices": [{"message": {"content": "<summary>FOLDED</summary>"}}]
            }

    progress_chunks: list = []

    def _emit(e):
        if e.get("type") == "tool_progress":
            progress_chunks.append(e)

    summary, watermark = await _engine.run_compaction(
        cid,
        _RejectingOnceMC(),
        cfg,
        "m",
        rows=await get_messages(cid),
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=_emit,
    )
    assert summary is not None, "the retry should have succeeded"
    # The retry was reported: a trim chunk naming the overflow numbers.
    assert progress_chunks, "no trim-retry progress was reported"
    chunk = progress_chunks[-1].get("chunk", "")
    assert "retry" in chunk and "120000" in chunk, chunk


@pytest.mark.asyncio
async def test_failed_summary_emits_an_error_result_chip():
    """#1213: a failed fold is no longer silent - the chip opens and
    closes as a failed call with an honest headline (result.output),
    while the turn continues with the full history."""
    cid = await create_conversation("fold-fail-chip")
    for role, content in [
        ("user", "task one"),
        ("assistant", "x " * 1000),
        ("user", "task two"),
        ("assistant", "x " * 1000),
    ]:
        await loop_mod.add_message(cid, role, content)
    await set_conversation_usage(cid, 120_000, "m")
    cfg = {"model_context": {"m": {"context_window": 10000}}}

    class _BrokenMC:
        async def chat(self, messages, **kwargs):
            # A non-token failure: the breaker handles it, no fold applies.
            raise mc.ModelError("the summary provider returned garbage")

    emitted: list = []
    summary, watermark = await _engine.run_compaction(
        cid,
        _BrokenMC(),
        cfg,
        "m",
        rows=await get_messages(cid),
        policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=emitted.append,
    )
    assert summary is None and watermark is None
    starts = [e for e in emitted if e.get("type") == "tool_start"
              and e.get("name") == "compact_history"]
    results = [e for e in emitted if e.get("type") == "tool_result"
               and e.get("name") == "compact_history"]
    assert len(starts) == 1 and len(results) == 1, emitted
    res = results[0]["result"]
    assert res.get("error"), res
    # The chip's headline: `output` is present and honest about the failure.
    assert "fold not applied" in res.get("output", ""), res
