"""#1188: one unit for every comparison - real provider tokens.

The fold's trigger fires on the measured ``usage.prompt_tokens`` (REAL
provider tokens) while its keep cut spent a chars/4 local ESTIMATE against
that budget. On the owner's dead conversation the estimate was 1.43x low
(real rate ~2.9-3.5 chars/token, tool-call JSON denser, per-message
template overhead uncounted), so the cut kept ~97% of the rows and the
fold "succeeded" while leaving the prompt above its own trigger - the
production no-op that killed 43 chats.

The fix (#1189) already removed the token arithmetic from the DEFAULT cut
(keep the newest round). This file pins the pieces #1188 still owns:

- the calibrated estimator (one module owns the size measurement):
  per-message template overhead, tool-call arguments counted, image
  markers, calibration ratio computed / clamped / defaulted,
- the REAL-token keep budget (fixed prompt cost subtracted, summary
  allowance, never negative, never above the trigger) and its wiring into
  the legacy keep_fraction cut,
- the reportable "nothing to fold" state (a fold that cannot be a silent
  no-op),
- the MAIN regression test: the owner's dead-conversation shape (empty
  assistant rows with large tool-call JSON, many small tool rows, one
  leading user message, measured prompt above the trigger, a local
  estimate far below the measured size) with the default policy - which
  must fold and watermark, and which on the pre-#1188 engine (chars/4
  estimate cut, no calibration) returned NO watermark. The negative
  control is recorded in the PR body.
"""
import pytest

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.db.database import (
    add_message,
    create_conversation,
    get_conversation,
    get_messages,
    set_conversation_usage,
)


class _FakeMC:
    """A summarizer that always succeeds."""

    def __init__(self, text="<summary>FOLDED</summary>"):
        self.calls = 0
        self.text = text

    async def chat(self, messages, **kwargs):
        self.calls += 1
        return {"choices": [{"message": {"content": self.text}}]}


CFG = {"model_context": {"m": {"context_window": 128_000}}}


async def _run(cid, rows, policy, mc=None, cfg=None):
    return await _engine.run_compaction(
        cid,
        mc or _FakeMC(),
        cfg or CFG,
        "m",
        rows=rows,
        policy=policy,
        circuit_breaker=_policy.CircuitBreaker(),
        last_compacted_tokens=None,
        cancel_ev=None,
        emit_status=None,
    )


# ------------------------------------------------------------- calibration


def test_ratio_default_when_unmeasured():
    """An unmeasured conversation uses the conservative default (2 chars
    per token): it must fold early and never late."""
    assert _policy.DEFAULT_CHARS_PER_TOKEN == 2.0
    assert _engine.calibration_ratio("conv") == _policy.DEFAULT_RATIO


def test_ratio_computed_from_provider_usage():
    """real prompt_tokens / local estimate of the same prompt."""
    est = _policy.estimate_messages([{"role": "user", "content": "x" * 1000}])
    assert est > 0
    _policy.record_ratio("conv", 2900, est, "m")
    assert _engine.calibration_ratio("conv") == pytest.approx(2900 / est)


def test_ratio_clamped():
    """One strange provider response cannot disable the fold (ratio too
    low) or make it fold constantly (ratio too high)."""
    _policy.record_ratio("conv-lo", 1, 100_000, "m")  # absurdly low
    _policy.record_ratio("conv-hi", 10**9, 1, "m")    # absurdly high
    assert _policy.RATIO_MIN <= _engine.calibration_ratio("conv-lo") <= _policy.RATIO_MAX
    assert _policy.RATIO_MIN <= _engine.calibration_ratio("conv-hi") <= _policy.RATIO_MAX


def test_ratio_discarded_on_model_change():
    """A ratio from a different tokenizer must not mislead the cut: when
    the conversation's model moves, the stamp recorded for the OLD model
    is discarded and the conservative default applies until the new model
    reports usage (#1188 story 16)."""
    _policy.record_ratio("conv-mc", 2000, 1000, "model-a")
    assert _engine.calibration_ratio("conv-mc") == pytest.approx(2.0)
    # The conversation now runs model-b: the model-a stamp is stale.
    ratio, measured = _policy.get_ratio("conv-mc", model="model-b")
    assert ratio == _policy.DEFAULT_RATIO and not measured
    # A fresh measurement under the new model re-establishes the ratio.
    _policy.record_ratio("conv-mc", 4000, 1000, "model-b")
    assert _engine.calibration_ratio("conv-mc") == pytest.approx(4.0)


def test_engine_ratio_scoped_to_effective_route():
    """#1207 review: the ENGINE-level ratio is scoped to the effective
    route - a stamp recorded for model A must not drive model B's cut
    (the per-turn override or the chat's context_model), and the fallback
    applies until model B reports usage."""
    _engine.record_usage("conv-route", 2000, 1000, "model-a")
    assert _engine.calibration_ratio("conv-route", "model-a") == pytest.approx(2.0)
    # Model B now runs the conversation: the model-a stamp is stale for
    # this route, the conservative default applies.
    assert _engine.calibration_ratio("conv-route", "model-b") == _policy.DEFAULT_RATIO
    # An unscoped read keeps the old behavior (tests of the raw stamp).
    assert _engine.calibration_ratio("conv-route") == pytest.approx(2.0)


def test_ratio_reset_between_conversations():
    """The ratio is per conversation, like the fold gate."""
    _policy.record_ratio("conv-a", 4000, 2000, "m")
    assert _engine.calibration_ratio("conv-b") == _policy.DEFAULT_RATIO


# -------------------------------------------------------------- estimate


def test_estimate_counts_tool_call_arguments():
    """Tool-call JSON is REAL prompt payload: it must be counted, not
    hidden behind the empty content."""
    row = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"function": {"name": "write_file", "arguments": '{"path": "x", "body": "' + "y" * 4000 + '"}'}}
        ],
    }
    est = _policy.estimate_messages([row])
    assert est > 800  # 4000 chars alone would be 2000 at 2 c/t; well above


def test_estimate_counts_per_message_overhead():
    """Every message carries template overhead the provider spends but the
    raw text does not show (the server measured 6.9 tokens per 1-char
    message)."""
    one = _policy.estimate_messages([{"role": "user", "content": "x"}])
    many = _policy.estimate_messages(
        [{"role": "user", "content": "x"} for _ in range(100)]
    )
    assert many - one >= 99 * _policy.PER_MESSAGE_OVERHEAD_TOKENS


def test_estimate_image_parts_contribute_marker():
    """An image row is not free: it contributes a marker (the estimator
    renders rows through the engine's one renderer, #966/#1038)."""
    row = {
        "role": "user",
        "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        ],
    }
    text = _engine._round_text([row])
    assert "image" in text and "what is this?" in text
    assert _policy.estimate_messages([row]) > 0


def test_estimate_history_matches_engine_round_renderer():
    """The estimator must agree with the engine's fold text: same rows in,
    same character basis (the #966 one-renderer rule)."""
    rows = [
        {"id": 1, "role": "user", "content": "do the thing"},
        {"id": 2, "role": "assistant", "content": "ok " * 50},
    ]
    est = _policy.estimate_messages(rows)
    chars = len(_engine._round_text(rows))
    assert est >= chars // int(_policy.DEFAULT_CHARS_PER_TOKEN)


# -------------------------------------------------------------- budget


def test_budget_subtracts_fixed_prompt_cost():
    """The fixed prompt cost (system prompt + tool schemas + tail) is part
    of the measured prompt; the history may use only what is left."""
    budget = _policy.history_keep_budget(
        trigger=10_000, fixed_prompt_cost=4_000, summary_allowance=500
    )
    assert budget == 5_500


def test_budget_never_negative():
    assert _policy.history_keep_budget(
        trigger=1_000, fixed_prompt_cost=90_000, summary_allowance=500
    ) >= 0


def test_budget_never_above_trigger():
    budget = _policy.history_keep_budget(
        trigger=1_000, fixed_prompt_cost=0, summary_allowance=0
    )
    assert budget <= 1_000


def test_budget_with_keep_fraction():
    """The legacy keep_fraction opt-in spends the SAME real-token budget
    (the unit mismatch is fixed, the knob keeps its meaning)."""
    full = _policy.history_keep_budget(trigger=10_000, fixed_prompt_cost=0, summary_allowance=0)
    frac = _policy.history_keep_budget(
        trigger=10_000, fixed_prompt_cost=0, summary_allowance=0, keep_fraction=0.6
    )
    assert frac == pytest.approx(0.6 * full)



# ---------------------------------------------------- nothing-to-fold report


@pytest.mark.asyncio
async def test_nothing_to_fold_is_reportable():
    """When the keep budget covers everything, the trigger fired but the
    fold found nothing to cut: the engine must return the DISTINCT
    'nothing to fold' outcome, not the same None/None it returns when it
    did not run - a silent no-op is exactly the failure this issue is
    about."""
    cid = await create_conversation("1188-notrigger")
    rows = [
        {"id": 1, "role": "user", "content": "hi"},
        {"id": 2, "role": "assistant", "content": "hello"},
    ]
    await set_conversation_usage(cid, 120_000, "m")
    summary, watermark = await _run(cid, rows, _policy.CompactionPolicy.defaults())
    assert summary is None and watermark is None
    outcome = _engine.last_no_fold_outcome(cid)
    assert outcome is not None, (
        "the fold fired but cut nothing and reported nothing - the "
        "silent no-op #1188 removes"
    )
    assert outcome["reason"] == "nothing_to_fold"
    assert outcome["prompt_tokens"] == 120_000


@pytest.mark.asyncio
async def test_legacy_budget_cut_is_calibrated():
    """The legacy keep_fraction cut compares CALIBRATED estimates with the
    REAL-token keep budget. The calibration is built so the raw estimate
    fits the budget but the calibrated estimate exceeds it: a history the
    raw cut would have kept whole must still fold. (Pre-fix the raw
    chars/4 estimate was compared with the trigger-fraction budget in
    mixed units - the #1188 unit mismatch.)"""
    cid = await create_conversation("1188-legacy")
    # Size the rounds so the CALIBRATED estimate (ratio 8.0, the clamp
    # ceiling) exceeds the raw keep budget (0.6 x trigger) while the raw
    # estimate fits it - the exact band the pre-fix unit mismatch hid in.
    eff = _policy.effective_context_window(128_000)
    trigger = _policy.compaction_trigger(eff)
    raw_budget = int(trigger * 0.6)
    target = (raw_budget * 3 // 2) // 8

    def _rows(n_rounds: int) -> list[dict]:
        out = []
        mid = 0
        for i in range(n_rounds):
            mid += 1
            out.append({"id": mid, "role": "user", "content": f"q{i} " * 20})
            mid += 1
            out.append({"id": mid, "role": "assistant", "content": f"a{i} " * 160})
        return out

    n = 1
    while _policy.estimate_messages(_rows(n)) < target:
        n *= 2
    rows = _rows(n)
    _engine.reset_ratio_state()
    raw_est = _policy.estimate_messages(rows)
    assert 8.0 * raw_est > raw_budget > raw_est, "test calibration is off"
    # Measured prompt above the trigger with a small fixed prompt cost:
    # the real-token keep budget is ~0.6 x trigger.
    measured = max(trigger + 1_000, int(8.0 * raw_est) + 5_000)
    assert measured > trigger, "test must sit above the trigger"
    _policy.record_ratio(str(cid), measured, raw_est, "m")
    await set_conversation_usage(cid, measured, "m")
    policy = _policy.CompactionPolicy(keep_fraction=0.6)  # legacy opt-in
    summary, watermark = await _run(cid, rows, policy)
    assert watermark is not None, (
        "calibrated estimate ignored: the calibrated history exceeds the "
        "real-token budget but nothing was cut"
    )
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] == int(watermark)
    _engine.reset_ratio_state()


# --------------------------------------------------- main regression test


def _dead_conversation_shape(n_assistant=300, n_tool=600, json_len=600):
    """The owner's dead conversation, scaled down: ONE user message, then
    assistant rows with empty content and large tool-call JSON, and many
    small tool rows. The JSON runs at a denser rate than prose and the
    per-message overhead is real, so the local raw estimate is far below
    the measured size."""
    rows = [{"id": 1, "role": "user", "content": "keep going until it is done"}]
    mid = 1
    for i in range(n_assistant):
        mid += 1
        rows.append(
            {
                "id": mid,
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "bash",
                            "arguments": '{"command": "' + ("ls -la " * (json_len // 8)) + f'{i}"',
                        }
                    }
                ],
            }
        )
        mid += 1
        rows.append({"id": mid, "role": "tool", "content": f"out{i} " * 30})
    return rows


@pytest.mark.asyncio
async def test_dead_conversation_shape_folds_and_watermarks():
    """THE regression test: production data shape, measured prompt above
    the trigger, local estimate far below the measured size. The engine
    must fold and watermark. On the pre-#1188 engine (chars/4 estimate
    cut against a trigger-fraction budget, no calibration) this returned
    NO watermark - recorded as the negative control in the PR."""
    cid = await create_conversation("1188-dead-shape")
    rows = _dead_conversation_shape()
    # 128k window: eff=123392, trigger=min(0.90*eff, eff-4096)=111052.
    # Calibrated at the owner's measured 1.43x: the local estimate runs
    # low, so the measured prompt sits above the trigger while the raw
    # estimate does not - the exact production condition.
    raw_est = _policy.estimate_messages(rows)
    measured = 20_000 + int(1.43 * raw_est)
    await set_conversation_usage(cid, measured, "m")
    _engine.reset_ratio_state()
    _policy.record_ratio(str(cid), measured, raw_est, "m")
    summary, watermark = await _run(cid, rows, _policy.CompactionPolicy.defaults())
    assert summary is not None, "the fold never ran on the production shape"
    assert watermark is not None
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] == int(watermark)
    # The newest round survives verbatim; older rows are folded, never
    # deleted (#1189 rule under the calibrated budget).
    kept_ids = [r["id"] for r in rows if r["id"] > int(watermark)]
    assert kept_ids, "the fold kept nothing at all"


@pytest.mark.asyncio
async def test_fold_frees_real_tokens_on_dead_shape_legacy_budget():
    """Same production shape, legacy keep_fraction budget: after the
    calibrated cut the kept rows must fit the REAL-token keep budget -
    trigger minus the fixed prompt cost minus the summary allowance.
    Pre-fix the kept rows' raw estimate was compared with the trigger-
    fraction budget in mixed units and stayed above - the silent no-op.

    #1207 review: the stamp records the INTENDED history ratio
    (raw_est / int_est, the engine's own units) instead of the full
    measured prompt - a stamp that absorbed the 80k fixed cost into the
    ratio would hide the history's true size from the cut - and the
    final assertion checks the kept rows against the keep budget, not
    against the full measured prompt."""
    cid = await create_conversation("1188-frees")
    # The production shape at a scale that fits a 128k window.
    rows = _dead_conversation_shape(n_assistant=80, n_tool=80, json_len=900)
    _engine.reset_ratio_state()
    raw_est = _policy.estimate_messages(rows)
    # The engine's estimate of the SAME span (it estimates the rows it is
    # handed; here that is the whole history - the fixed prompt cost is
    # measured, not estimated).
    int_est = _policy.estimate_messages(rows)
    assert int_est == raw_est
    # Calibrate at the owner's measured 1.43x, with a fixed prompt cost of
    # 80k: the engine MEASURES the fixed cost (measured minus the
    # calibrated history estimate) and subtracted it from the budget.
    measured = 80_000 + int(1.43 * raw_est)
    eff = _policy.effective_context_window(128_000)
    trigger = _policy.compaction_trigger(eff)
    assert measured > trigger, "test must sit above the trigger"
    await set_conversation_usage(cid, measured, "m")
    # Stamp the INTENDED history ratio: the engine measures fixed cost as
    # measured - ratio x history_estimate, so the history must be
    # recovered at 1.43x for the fixed cost to come out at 80k.
    _policy.record_ratio(str(cid), int(1.43 * int_est), int_est, "m")
    policy = _policy.CompactionPolicy(keep_fraction=0.6)
    summary, watermark = await _run(cid, rows, policy)
    assert watermark is not None, (
        "the calibrated cut did not fire on a 1.43x-underestimated "
        "history - the unit mismatch is back"
    )
    # The fold freed real space: the kept set is a strict subset of the
    # history, and the kept rows' calibrated size fits the keep budget -
    # trigger minus the measured fixed cost minus the summary allowance.
    kept = [r for r in rows if r.get("id") is not None and r["id"] > int(watermark)]
    assert len(kept) < len(rows), "the fold kept everything - a no-op"
    ratio = _engine.calibration_ratio(str(cid))
    assert ratio == pytest.approx(1.43, rel=0.01), (
        f"the stamped ratio {ratio} drifted from the intended 1.43"
    )
    fixed_prompt_cost = max(0, measured - int(ratio * raw_est))
    keep_budget = _policy.history_keep_budget(
        trigger,
        fixed_prompt_cost=fixed_prompt_cost,
        keep_fraction=policy.keep_fraction,
    )
    kept_calibrated = ratio * _policy.estimate_messages(kept)
    assert kept_calibrated <= keep_budget + 1, (
        f"kept rows calibrate to {kept_calibrated} real tokens - above "
        f"the {keep_budget}-token keep budget"
    )
    _engine.reset_ratio_state()


# --------------------------------------------------------- loop plumbing


@pytest.mark.asyncio
async def test_usage_stamp_feeds_the_fold_calibration(monkeypatch):
    """The loop's usage stamp must feed the fold its calibration: given
    the real prompt_tokens and the local estimate of the replayed
    history, the engine's ratio for the conversation reflects it - and
    the fold's cut then reads that same ratio."""
    cid = await create_conversation("1188-loop-ratio")
    await add_message(cid, "user", "hello there")
    _engine.reset_ratio_state()
    rows = await get_messages(cid)
    est = _policy.estimate_messages(rows)
    # The same call the loop's usage-stamp path makes (#1188): a measured
    # prompt inside the clamp range stamps the exact ratio.
    measured = int(1.43 * est)
    _engine.record_usage(str(cid), measured, est, "m")
    assert _engine.calibration_ratio(str(cid)) == pytest.approx(
        measured / est, rel=0.01
    )
    _engine.reset_ratio_state()
