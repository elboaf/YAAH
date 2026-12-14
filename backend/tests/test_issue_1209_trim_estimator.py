"""#1209 - the summary-overflow trim loop measured with the WRONG estimator.

The live death (conversation 1793, a 364-round history on a 262,144-token
per-slot window): the fold trigger fired correctly, the escalation fold ran,
and every summary call overflowed - the trim loop used a 4-chars/token guess
(``_estimate_tokens``) while the fold budget used 2 chars/token
(``DEFAULT_CHARS_PER_TOKEN``). The guess read a 961k-char summary prompt as
240k tokens - "under" the 262k ceiling - so the excess came out negative and
the loop fell to its ceiling//10 fallback: four trims of ~26k against a
~218k real gap. The summary overflowed every time, the fold was recorded as
a failure, and the turn died with "the automatic folds could not free enough
space" while a fitting plan was one trim away.

Three pins, each failing on the pre-#1209 code:

1. One estimator: ``_estimate_tokens`` must agree with the fold budget's
   measure (chars / DEFAULT_CHARS_PER_TOKEN), so a prompt that overflows for
   real measures over the ceiling here too.
2. Trim convergence on the real death shape: the computed excess matches the
   real excess, and ONE trim lands the plan under the ceiling.
3. Provider truth wins: a typed overflow's ``request_tokens``/``limit`` pair
   sizes the trim even when no local estimate exists.
"""
import pytest

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.agent.model_client import ModelContextExceeded, ModelError


def _row(mid, role, content):
    return {"id": mid, "role": role, "content": content}


def _plan_with_rounds(n_rounds: int, chars: int) -> _engine.FoldPlan:
    rows = []
    mid = 1
    for i in range(n_rounds):
        rows.append(_row(mid, "user", f"task {i} " + "w" * chars))
        mid += 1
        rows.append(_row(mid, "assistant", f"done {i} " + "z" * chars))
        mid += 1
    return _engine.FoldPlan.build(rows)


def _rendered_chars(prompt) -> int:
    return sum(len(str(m.get("content") or "")) for m in prompt)


class TestOneEstimator:
    """Pin 1: the trim's ruler must be the fold budget's ruler."""

    def test_estimate_tokens_matches_the_policy_divisor(self):
        """The two measures must not disagree by a factor - the defect class
        #1209 is exactly that disagreement (4 vs 2 chars/token)."""
        text = "w" * 10_000
        assert _engine._estimate_tokens(text) == int(
            len(text) / _policy.DEFAULT_CHARS_PER_TOKEN
        )

    def test_overflowing_prompt_measures_over_the_ceiling(self):
        """THE negative-excess hole: a prompt that overflows for real (at the
        policy's unit) must measure over the ceiling at the trim's unit too.
        Pre-#1209: 961k chars measured 240k at 4 chars/token - under a 262k
        ceiling - and the excess came out negative."""
        # 600k chars: 300k tokens at 2 chars/token (over a 262,144 ceiling),
        # 150k at the old 4 chars/token (under it - the hole).
        plan = _plan_with_rounds(60, 10_000)
        ceiling = 262_144
        chars = _rendered_chars(plan.render())
        assert chars // 2 > ceiling, "fixture must overflow at the policy unit"
        excess = _engine._excess_tokens(plan.render(), ceiling)
        assert excess > 0, (
            "the trim measured the overflowing prompt as fitting - the "
            "estimators disagree (the #1209 defect)"
        )


class TestTrimConvergence:
    """Pin 2: on the real death shape, the computed excess is the REAL
    excess and one trim lands the plan under the ceiling."""

    def test_one_trim_lands_under_the_ceiling(self):
        """The conv-1793 shape at test scale: a plan whose rendered prompt
        overflows the ceiling by ~2x at the policy unit. Pre-#1209 the
        computed excess was the ceiling//10 fallback (~26k) and four trims
        still left the plan over; now the computed excess IS the real excess
        and a single trim converges."""
        ceiling = 262_144
        # 100 rounds x ~10k chars = ~1M chars -> ~500k tokens at 2 c/t,
        # ~238k over the ceiling.
        plan = _plan_with_rounds(100, 10_000)
        rendered = plan.render()
        excess = _engine._excess_tokens(rendered, ceiling)
        real_excess = _rendered_chars(rendered) // 2 - ceiling
        # The computed excess must be within one round's worth of the real
        # excess (round granularity), NOT the ceiling//10 fallback.
        assert abs(excess - real_excess) < 20_000, (
            f"computed excess {excess} vs real {real_excess} - the trim is "
            "still measuring with a different ruler"
        )
        trimmed = _engine._plan_trimmed_by(plan, excess)
        assert trimmed is not None
        after = _rendered_chars(trimmed.render()) // 2
        assert after <= ceiling, (
            f"one trim left the plan at ~{after} tokens, over the {ceiling} "
            "ceiling - the trim did not converge"
        )

    def test_trim_shrink_is_still_monotonic(self):
        """The estimator change must not break the #966 monotonicity pin."""
        rows = [
            {"id": i, "role": "assistant", "content": f"round {i} " * 2000}
            for i in range(1, 9)
        ]
        plan = _engine.FoldPlan.build(rows)
        sizes = []
        current = plan
        while current is not None and current.transcript_rounds > 0:
            sizes.append(_engine._estimate_tokens(current.fold_text()))
            current = _engine._plan_trimmed_by(current, max(1, sizes[-1] // 2))
        assert sizes == sorted(sizes, reverse=True), f"non-monotonic: {sizes}"
        assert len(sizes) >= 2


class TestProviderTruthExcess:
    """Pin 3: a typed overflow's own numbers size the trim."""

    @pytest.mark.asyncio
    async def test_typed_overflow_request_tokens_drive_the_trim(self, monkeypatch):
        """The provider rejected the summary at 480k against a 262k ceiling.
        The trim must cut by (request_tokens - limit) - provider truth -
        not by any local estimate, so the retry fits on the FIRST attempt
        even when the local estimator would have disagreed."""
        ceiling = 262_144
        requested = 480_000

        class Provider:
            def __init__(self):
                self.calls = 0
                self.sizes: list[int] = []

            async def chat(self, prompt, **kwargs):
                self.calls += 1
                self.sizes.append(_rendered_chars(prompt) // 2)
                if kwargs.get("stream"):
                    # #1215: the summary call streams now - the overflow
                    # must be raised FROM the stream (a mid-stream ModelError
                    # is the real provider shape for a streamed request).
                    # Only an OVERSIZED request is rejected, exactly like the
                    # real provider: a fitting retry returns content.
                    if self.sizes[-1] > ceiling:
                        async def _overflow_stream():
                            raise ModelContextExceeded(
                                f"request ({requested} tokens) exceeds the available "
                                f"context size ({ceiling} tokens)",
                                request_tokens=requested,
                                limit=ceiling,
                            )
                            yield  # pragma: no cover - makes this an async generator
                        return _overflow_stream()

                    async def _ok_stream():
                        yield {"type": "content", "text": "<summary>ok</summary>"}
                    return _ok_stream()
                if self.sizes[-1] > ceiling:
                    raise ModelContextExceeded(
                        f"request ({requested} tokens) exceeds the available "
                        f"context size ({ceiling} tokens)",
                        request_tokens=requested,
                        limit=ceiling,
                    )
                return {"choices": [{"message": {"content": "<summary>ok</summary>"}}]}

        provider = Provider()
        # The fixture must overflow at the provider's count (480k) while the
        # local estimate lands close enough that ONE provider-truth trim
        # converges. 50 rounds x ~9.6k chars = ~480k tokens at 2 c/t.
        plan = _plan_with_rounds(50, 9_600)
        # The local estimator is the SAME unit as the provider's numbers
        # post-#1209; stub it to a wildly wrong value to prove the trim
        # ignores local estimates entirely when the typed pair is present.
        monkeypatch.setattr(
            _engine, "_excess_tokens", lambda prompt, ceiling: 1
        )
        summary = await _engine._summarize_with_degradation(
            provider, plan, "m", None
        )
        assert summary is not None, "the trim never converged to a fitting plan"
        # The first rejected request was the full plan; the retry (sized by
        # provider truth, NOT the stubbed local estimate) must already fit.
        # Pre-#1209 the trim would have cut by the stub's 1 token and kept
        # resending the full plan.
        assert provider.calls == 2, (
            f"expected exactly one trimmed retry, got {provider.calls} calls "
            f"(sizes: {provider.sizes})"
        )
        assert provider.sizes[-1] <= ceiling

    @pytest.mark.asyncio
    async def test_non_overflow_error_still_returns_none(self):
        """The estimator change must not widen the failure surface: a plain
        ModelError with no ceiling still lets the breaker handle it."""

        class Broken:
            async def chat(self, prompt, **kwargs):
                raise ModelError("500 internal")

        plan = _plan_with_rounds(5, 1_000)
        summary = await _engine._summarize_with_degradation(
            Broken(), plan, "m", None
        )
        assert summary is None