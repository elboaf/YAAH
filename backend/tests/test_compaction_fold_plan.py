"""Issue #966 regression pins — the compaction fold must not lose content.

Three defects, each pinned by a test that fails on the pre-#966 code:

1. The fold text filter (``if r.get("content")``) dropped exactly the rows
   ``_round_text`` was written to render: empty-content assistant tool-call
   rows and attachment-only user rows. The FoldPlan's single renderer has no
   caller-side filter, so those rows contribute their text.
2. The overflow-retry trim re-parsed the rendered prompt string
   (``split('\"\"\"')[1]``) and grabbed the wrong block — with a prior
   summary the "body" was the security header; without one the line-popping
   trim ate the header and returned None. The plan trims whole oldest rounds;
   the header and prior summary are structurally undroppable.
3. The trim loop's popped-line accounting credited the successor line
   (off-by-one). The round-granularity trim has no line accounting at all.
"""
import pytest

from backend.agent import compaction_engine as _engine


def _tool_call_row(mid):
    return {
        "id": mid,
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"function": {"name": "run_bash", "arguments": '{"command":"date"}'}}
        ],
    }


def _attachment_row(mid):
    return {
        "id": mid,
        "role": "user",
        "content": "",
        "attachments": [{"name": "notes.txt", "content": "ATTACHMENT_MARKER"}],
    }


class TestDefect1FoldTextKeepsEveryRowShape:
    """#966 bug 1: tool-call and attachment-only rows must reach the fold."""

    def test_tool_call_rows_contribute_to_fold_text(self):
        rows = [
            {"id": 1, "role": "user", "content": "tell me the time"},
            _tool_call_row(2),
            {"id": 3, "role": "tool", "content": "2026-12-03"},
        ]
        plan = _engine.FoldPlan.build(rows)
        assert "[tool call: run_bash(" in plan.fold_text()
        # ...and in the rendered prompt the model actually receives.
        assert "[tool call: run_bash(" in plan.render()[-1]["content"]

    def test_attachment_only_row_contributes(self):
        rows = [_attachment_row(1)]
        plan = _engine.FoldPlan.build(rows)
        # _round_text re-inlines attachments at fold time (#142 parity).
        assert "ATTACHMENT_MARKER" in plan.fold_text()

    def test_estimator_and_fold_text_agree(self):
        """The token budget (select_fold_rows) and the fold text are the same
        renderer — the estimate can never include text the fold omits."""
        rows = [
            {"id": 1, "role": "user", "content": "hello"},
            _tool_call_row(2),
            {"id": 3, "role": "tool", "content": "result"},
            _attachment_row(4),
        ]
        plan = _engine.FoldPlan.build(rows)
        # Per-row contributions, exactly as select_fold_rows counts them
        # (one round = the rows between assistant starts; here every row is
        # its own round because none is assistant-started except row 2 —
        # sum the per-row render, which is what the budget sums per round).
        estimated = sum(
            _engine._estimate_tokens(_engine._round_text([r])) for r in rows
        )
        rendered = _engine._estimate_tokens(plan.fold_text())
        # Every row's contribution is counted on both sides (join separators
        # aside, the rendered text contains every row's part).
        assert rendered >= estimated - len(rows)


class TestDefect2TrimKeepsHeaderAndPrior:
    """#966 bug 2: the overflow retry must never drop the security header
    or the prior summary, and must never give up on a recoverable prompt."""

    def test_trim_drops_rounds_not_the_header(self):
        rows = [
            {"id": 1, "role": "user", "content": "never delete the workspace folder"},
            {"id": 2, "role": "assistant", "content": "ok " * 5000},
            {"id": 3, "role": "assistant", "content": "more " * 5000},
        ]
        plan = _engine.FoldPlan.build(rows)
        assert plan.security, "precondition: the guard-rail line was extracted"
        # The plan holds 3 rounds; one drop keeps the header. #1039: dropping
        # the LAST round is allowed - it yields the empty-transcript plan
        # (header + prior summary only, ~300 tokens), the fitting plan the
        # overflow trim needs; only n > len(rounds) is None.
        trimmed = plan.drop_oldest_rounds(1)
        assert trimmed is not None
        rendered = trimmed.render()[-1]["content"]
        assert "never delete the workspace folder" in rendered
        assert "- never delete the workspace folder" in rendered
        empty = plan.drop_oldest_rounds(plan.transcript_rounds)
        assert empty is not None
        assert empty.transcript_rounds == 0
        assert plan.drop_oldest_rounds(plan.transcript_rounds + 1) is None

    def test_trim_with_prior_summary_keeps_both_blocks(self):
        rows = [
            {"id": 1, "role": "user", "content": "task"},
            {"id": 2, "role": "assistant", "content": "x " * 8000},
            {"id": 3, "role": "assistant", "content": "y " * 8000},
        ]
        plan = (
            _engine.FoldPlan.build(rows)
            .with_prior_summary("PRIOR_SUMMARY_MARKER")
        )
        trimmed = plan.drop_oldest_rounds(1)
        assert trimmed is not None
        rendered = trimmed.render()[-1]["content"]
        assert "PRIOR_SUMMARY_MARKER" in rendered

    def test_trim_drops_whole_oldest_rounds_only(self):
        rows = [
            {"id": 1, "role": "user", "content": "OLDEST_ROUND"},
            {"id": 2, "role": "assistant", "content": "a " * 5000},
            {"id": 3, "role": "assistant", "content": "b " * 5000},
        ]
        plan = _engine.FoldPlan.build(rows)
        trimmed = plan.drop_oldest_rounds(1)
        assert trimmed is not None
        text = trimmed.fold_text()
        assert "OLDEST_ROUND" not in text
        assert "b " in text  # the newest round survives

    def test_drop_all_rounds_returns_none(self):
        # #1039: dropping the last round yields the empty-transcript plan
        # (the fitting plan the trim needs), NOT None; only asking for more
        # rounds than the plan has is None.
        rows = [{"id": 1, "role": "user", "content": "only round"}]
        plan = _engine.FoldPlan.build(rows)
        empty = plan.drop_oldest_rounds(1)
        assert empty is not None and empty.transcript_rounds == 0
        assert plan.drop_oldest_rounds(2) is None
        # The trim reaches the empty plan instead of giving up while it
        # still exists: a large gap trims to the minimal plan, not None.
        trimmed = _engine._plan_trimmed_by(plan, 10_000)
        assert trimmed is not None and trimmed.transcript_rounds == 0


class TestDefect3NoLineAccounting:
    """#966 bug 3 (off-by-one popped-line credit) is unrepresentable: the
    trim has no line accounting. Pinned structurally — the trim's shrink is
    monotonic and at least one round per step."""

    def test_trim_shrink_is_monotonic(self):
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


class TestRenderContractUnchanged:
    """The FoldPlan render must stay byte-identical to the pre-#966 prompt
    for the shapes the old build_summary_prompt handled (the summarizer's
    contract is unchanged; existing prompt tests keep passing)."""

    def test_plain_rounds_match_old_format(self):
        rows = [
            {"id": 1, "role": "user", "content": "u"},
            {"id": 2, "role": "assistant", "content": "a"},
        ]
        prompt = _engine.build_summary_prompt(rows, [])
        assert prompt[-1]["content"] == (
            'Transcript to compress:\n\n"""\nu\n\na\n"""'
        )

    def test_security_and_prior_block_order(self):
        rows = [{"id": 1, "role": "user", "content": "never edit X"}]
        prompt = _engine.build_summary_prompt(rows, ["never edit X"], "PRIOR")
        content = prompt[-1]["content"]
        # Old order: security header, then prior-summary block, then transcript.
        # Compare on the block LABELS (the transcript may repeat a guard-rail
        # line verbatim, so index() on the line itself is ambiguous).
        assert content.index("SECURITY-RELEVANT") < content.index("PREVIOUSLY")
        assert content.index("PRIOR\n") < content.rindex("never edit X")

class TestIssue1039TrimReachesFittingPlans:
    """#1039: the overflow trim gave up on the FIRST provider error while
    fitting plans were still reachable - drop_oldest_rounds defined the
    last round's drop as failure, so a giant tool result straddling the
    fold watermark ended the trim with 1..n-1 smaller plans untried. The
    trim now reaches the empty-transcript plan (header + prior summary,
    ~300 tokens) and gives up only when nothing is left."""

    def test_trim_reaches_the_empty_plan_instead_of_giving_up(self):
        rows = [{"id": 1, "role": "user", "content": "only round"}]
        plan = _engine.FoldPlan.build(rows)
        # A gap larger than the whole plan trims to the minimal plan,
        # not None (the old shape returned None with the empty plan
        # one drop away).
        trimmed = _engine._plan_trimmed_by(plan, 10_000)
        assert trimmed is not None
        assert trimmed.transcript_rounds == 0
        # Only an ALREADY-empty plan is None.
        assert _engine._plan_trimmed_by(trimmed, 10) is None

    def test_giant_round_straddling_the_watermark_still_trims(self):
        """The issue's shape: 30 normal rounds plus a newest round whose
        giant tool results straddle the fold watermark. The trim must
        reach a fitting plan instead of reporting 'could not shrink'."""
        rows, mid = [], 0
        for i in range(30):
            mid += 1
            rows.append({"id": mid, "role": "user", "content": f"task {i} " * 800})
            mid += 1
            rows.append({"id": mid, "role": "assistant", "content": f"answer {i} " * 800})
        mid += 1
        rows.append({"id": mid, "role": "user", "content": "final task"})
        mid += 1
        rows.append({"id": mid, "role": "assistant", "content": "",
                     "tool_calls": [{"id": "c1", "function": {"name": "bash",
                                                              "arguments": "{}"}}]})
        mid += 1
        rows.append({"id": mid, "role": "tool", "tool_call_id": "c1",
                     "content": "x" * 400_000})
        mid += 1
        rows.append({"id": mid, "role": "tool", "tool_call_id": "c1",
                     "content": "y" * 400_000})
        plan = _engine.FoldPlan.build(rows)
        rendered = plan.render()
        excess = _engine._excess_tokens(rendered, 1000)
        trimmed = _engine._plan_trimmed_by(plan, excess)
        assert trimmed is not None, "the trim gave up while fitting plans remained"
        size = sum(_engine._estimate_tokens(str(r.get("content") or ""))
                   for r in trimmed.render())
        assert size <= 1000
