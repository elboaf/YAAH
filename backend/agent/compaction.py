"""Auto-compaction policy for long sessions (issue #852).

The policy is deliberately pure: it takes a conversation's *measured*
prompt size and the model's resolved context window and answers the four
questions the caller must act on:

1. How large is the *effective* input budget? The reply needs room, so the
   effective input window is the model window minus the output reserve and a
   safety margin -- not the full window.
2. Is the conversation over budget? Compaction fires against the measured
   `usage.prompt_tokens` (exact, provider-reported), not a guess.
3. Is the summarizer healthy? A circuit breaker opens after a few
   consecutive failures so a broken summarizer stops looping forever.
4. How far back may the cut go? The keep budget is a fraction of the
   effective trigger, and an absolute trigger must be able to fold down to
   its own keep (the ADR-0004 #588 fault C).

The policy never touches the database or the model. The model-call loop
(`loop.py`) owns the side effects: reading `context_tokens`, running the
summary call, writing the summary + watermark, and emitting the status chip.
This module only decides.

Design notes map directly onto the six ADR-0020 failure modes (the spec's
"ADR-0020 -> zcode mitigation map"):

- *Trigger misses under per-model context settings* -> the trigger is
  computed from the *effective* window using exact measured tokens, and it
  moves with the resolved model each turn (the caller resolves the window
  fresh and passes it in).
- *Summarizer cancellations and churn* -> a single non-streaming summary
  request; the circuit breaker stops repeated attempts after a few
  consecutive failures instead of churning.
- *Regressions in the cut/keep math* -> keep budget is a fraction of the
  effective trigger with the invariant that an absolute trigger must fold
  down to its own keep; the cut is always at a message boundary (rounds).
- *General robustness of the summary* -> graceful degradation is the
  caller's job (retry with progressive trimming); the policy just says how
  far the cut may move.
"""
from __future__ import annotations

from dataclasses import dataclass, field


# Default policy knobs. The caller may override any of these from
# per-model Settings; the defaults reserve a wide output budget and fire
# compaction well before the hard ceiling.
DEFAULT_OUTPUT_RESERVE_TOKENS = 4_096
DEFAULT_OUTPUT_SAFETY_MARGIN_TOKENS = 512
DEFAULT_BUFFER_TOKENS = 4_096
DEFAULT_MIN_FAILURES_TO_OPEN = 3
DEFAULT_KEEP_FRACTION = 0.6
# #1189: an automatic fold keeps only the MOST RECENT round and summarizes
# every older round (the YCode keep rule). The old rule kept whole rounds
# until a token budget of 60% of the trigger was full, and the budget was
# spent in ESTIMATE units while the trigger is in REAL provider tokens -
# so the fold kept ~97% of the rows, freed ~5% of the window, and left the
# prompt still above its own trigger (owner's conversation: 232,980 real
# tokens after the fold against a 231,782 trigger, 29,164 tokens of room).
# One round leaves ~36,550 and frees 225,594.
DEFAULT_KEEP_ROUNDS = 1
# #950: the fold fires at a fraction of the effective window (a progressive
# drip) instead of only at the ceiling. 0.90 gives a real margin before the
# reply budget is exhausted on large windows; 1.0 reproduces the old
# buffer-only trigger.
DEFAULT_THRESHOLD_PERCENT = 0.90

# #1188: ONE unit for every comparison - real provider tokens. The
# trigger fires on the measured usage.prompt_tokens (REAL), so the cut
# must spend a calibrated estimate, never a raw chars/4 guess: the
# owner's dead conversation measured 1.43x low at the raw rate (tool-call
# JSON is denser than prose and per-message template overhead is
# uncounted), and the fold kept ~97% of the rows while "succeeding".
#
# The calibration ratio is real prompt_tokens / the local estimate of the
# same prompt, taken from the most recent provider call that reported
# usage (the loop stamps it). Until one exists, the conservative default
# applies: 2 characters per token OVER-estimates the size, so an
# unmeasured conversation folds early and never late.
DEFAULT_CHARS_PER_TOKEN = 2.0
# #1208 review: the unmeasured fallback multiplier for estimate_messages.
# estimate_messages ALREADY divides characters by DEFAULT_CHARS_PER_TOKEN;
# the old 1/2.0 here applied the conversion a SECOND time (a 4000-char row
# estimated at ~1004 tokens instead of ~2008), so calibrated cuts retained
# history past their budget and incremental checks under-counted growth
# after a restart or model change. A ratio remains model-scoped: the
# unmeasured default is the identity (the local estimate in its own unit).
DEFAULT_RATIO = 1.0
RATIO_MIN = 0.25
RATIO_MAX = 8.0
# Per-message template overhead: the provider spends tokens on every
# message's role/framing template that the raw text does not show (the
# owner's server measured 6.9 tokens for a 1-character message).
PER_MESSAGE_OVERHEAD_TOKENS = 8
# Allowance for the injected summary message when the keep budget
# subtracts the fixed prompt cost.
DEFAULT_SUMMARY_ALLOWANCE_TOKENS = 1_024
# In-memory calibration registry, keyed by str(conversation_id) - the
# same lifetime as the engine's per-conversation fold gate. No schema
# change (the issue's spec): a restart re-establishes the ratio from the
# next provider call that reports usage; until then the conservative
# default applies.
_calibrations: dict[str, tuple[float, str]] = {}


def reset_calibrations() -> None:
    """Drop every stored calibration ratio (test seam; restarts start
    clean anyway)."""
    _calibrations.clear()


def record_ratio(conv_key, measured_prompt_tokens: int, estimate_tokens: int, model) -> None:
    """Store real/estimate for a conversation, clamped to a safe range.

    A ratio below RATIO_MIN would let the cut believe the history is far
    smaller than it is (fold disabled); a ratio above RATIO_MAX would
    make every fold cut maximally. One strange provider response must
    never do either.
    """
    if estimate_tokens <= 0 or measured_prompt_tokens <= 0:
        return
    ratio = max(RATIO_MIN, min(RATIO_MAX, measured_prompt_tokens / estimate_tokens))
    _calibrations[str(conv_key)] = (ratio, model or "")


def get_ratio(conv_key, model=None) -> tuple[float, bool]:
    """The stored calibration ratio for a conversation.

    Returns ``(ratio, measured)``. A stamp recorded for a DIFFERENT model
    is discarded (the tokenizer changed): the conservative default is
    returned instead, so a ratio from another model can never mislead the
    cut (#1188 story 16).
    """
    entry = _calibrations.get(str(conv_key))
    if not entry:
        return DEFAULT_RATIO, False
    ratio, stamped_model = entry
    if model is not None and stamped_model and stamped_model != model:
        return DEFAULT_RATIO, False
    return ratio, True


def estimate_messages(rows) -> int:
    """The LOCAL estimate of what ``rows`` contribute to the prompt.

    One module owns the size measurement (#1188 story 19): the character
    basis is the engine's single round renderer (``_round_text``, #966 -
    tool-call names/arguments serialized, attachment and image markers
    included), divided by the conservative default rate, plus the
    per-message template overhead. Callers multiply by the conversation's
    calibration ratio to get REAL tokens.
    """
    from backend.agent import compaction_engine as _engine

    chars = sum(len(_engine._round_text([r])) for r in rows)
    raw = chars / DEFAULT_CHARS_PER_TOKEN
    return int(raw) + PER_MESSAGE_OVERHEAD_TOKENS * len(rows)


def history_keep_budget(
    trigger: int,
    fixed_prompt_cost: int = 0,
    summary_allowance: int = DEFAULT_SUMMARY_ALLOWANCE_TOKENS,
    keep_fraction: float = 0.0,
) -> int:
    """The REAL-token budget the kept history may use (#1188).

    ``trigger - fixed_prompt_cost - summary_allowance``, optionally spent
    at ``keep_fraction`` (the legacy opt-in knob keeps its meaning; only
    the UNIT of the comparison changed). The fixed prompt cost (system
    prompt, tool schemas, tail messages) is part of every measured prompt,
    so the history may use only what is left. Never negative, never above
    the trigger (the #588 invariant still holds).
    """
    if trigger <= 0:
        return 0
    budget = trigger - max(0, fixed_prompt_cost) - max(0, summary_allowance)
    if budget <= 0:
        return 0
    if keep_fraction and 0.0 < keep_fraction <= 1.0:
        budget = int(budget * keep_fraction)
    return min(budget, trigger)


def _clamp_threshold_percent(pct: float) -> float:
    """Validate a threshold_percent knob into (0, 1]; out-of-range falls back
    to the default so a bad setting can never push the trigger past the edge
    or below zero."""
    if not (0.0 < pct <= 1.0):
        return DEFAULT_THRESHOLD_PERCENT
    return pct


@dataclass(frozen=True)
class CompactionPolicy:
    """The tunable knobs of the compaction policy.

    All token counts are ints; a non-positive value disables the
    corresponding part of the budget.
    """

    output_reserve_tokens: int = DEFAULT_OUTPUT_RESERVE_TOKENS
    output_safety_margin_tokens: int = DEFAULT_OUTPUT_SAFETY_MARGIN_TOKENS
    buffer_tokens: int = DEFAULT_BUFFER_TOKENS
    min_failures_to_open: int = DEFAULT_MIN_FAILURES_TO_OPEN
    # #1189: keep_fraction=0.0 (the default) means "keep the most recent
    # `keep_rounds` rounds" - the YCode rule. A positive keep_fraction is
    # the legacy opt-in: keep whole rounds until that fraction of the
    # trigger is full (a token budget). One knob or the other, never both.
    keep_fraction: float = 0.0
    keep_rounds: int = DEFAULT_KEEP_ROUNDS
    threshold_percent: float = DEFAULT_THRESHOLD_PERCENT

    @classmethod
    def defaults(cls) -> "CompactionPolicy":
        return cls()


def effective_context_window(
    window: int,
    output_reserve: int = DEFAULT_OUTPUT_RESERVE_TOKENS,
    output_safety_margin: int = DEFAULT_OUTPUT_SAFETY_MARGIN_TOKENS,
) -> int:
    """The real input budget for the prompt.

    The reply must have room, so the effective input window is the model
    window minus the output reserve and the safety margin. Never negative:
    a tiny window with a large reserve still leaves a non-empty budget.
    """
    if window <= 0:
        return 0
    reserved = max(0, output_reserve) + max(0, output_safety_margin)
    return max(0, window - reserved)


def compaction_trigger(
    effective_window: int,
    buffer_tokens: int = DEFAULT_BUFFER_TOKENS,
    threshold_percent: float = DEFAULT_THRESHOLD_PERCENT,
) -> int:
    """The token count above which compaction fires.

    Fires at the EARLIER of two guards, so compaction engages progressively
    (a drip) rather than only right at the hard ceiling (#950):

    - a *threshold* fraction of the effective window (the drip); and
    - the effective window minus a buffer (the reply must still fit).

    `min(...)` picks the earlier of the two. At ``threshold_percent=1.0`` the
    threshold guard is ``eff`` (never tighter than the buffer), so the trigger
    degrades to the legacy ``eff - buffer`` cliff. A non-positive window or an
    out-of-range threshold_percent (falls back to the default) never yields a
    negative trigger.
    """
    if effective_window <= 0:
        return 0
    threshold = int(effective_window * _clamp_threshold_percent(threshold_percent))
    buffer_edge = max(0, effective_window - max(0, buffer_tokens))
    return max(0, min(threshold, buffer_edge))


def should_compact(prompt_tokens: int, trigger: int) -> bool:
    """True when the measured prompt size exceeds the trigger."""
    return prompt_tokens > trigger


def rounds_to_keep(policy: "CompactionPolicy", n_rounds: int) -> int | None:
    """#1189: how many of the most recent rounds stay word-for-word, or
    None when the caller must use the legacy token budget instead.

    The default policy keeps exactly ONE round (the newest) however long
    the conversation is - that is what makes a fold free real room. The
    count is clamped so a fold can never be a no-op (keeping every round)
    and never keeps less than one: with N rounds the fold keeps at most
    N-1, so at least one older round is always summarized.
    """
    if policy.keep_fraction and 0.0 < policy.keep_fraction <= 1.0:
        return None  # legacy opt-in: keep up to a token budget
    if n_rounds <= 1:
        return max(1, n_rounds)  # nothing older to fold; the caller reports it
    k = int(policy.keep_rounds or DEFAULT_KEEP_ROUNDS)
    return max(1, min(k, n_rounds - 1))


def keep_budget(
    trigger: int,
    keep_fraction: float = DEFAULT_KEEP_FRACTION,
    effective_window: int | None = None,
) -> int:
    """How far back the cut may move: the number of tokens worth of the
    most recent history to preserve verbatim.

    Expressed as a fraction of the trigger. The load-bearing invariant
    (ADR-0004 #588 fault C): an absolute trigger must be able to fold down
    to its own keep. If the trigger is smaller than the keep fraction would
    allow, clamp the keep so it never exceeds the trigger -- otherwise the
    "preserve verbatim" window would be larger than the whole prompt the
    compaction is meant to shrink.

    #1189: only used when the owner opts in with a positive keep_fraction.
    The default fold uses ``rounds_to_keep`` instead.
    """
    if trigger <= 0:
        return 0
    if not (0.0 < keep_fraction <= 1.0):
        keep_fraction = DEFAULT_KEEP_FRACTION
    keep = int(trigger * keep_fraction)
    if effective_window is not None:
        # The keep can never exceed the effective window: there is nothing
        # newer to preserve beyond the whole budget.
        keep = min(keep, max(0, effective_window))
    return min(keep, trigger)


def max_output_tokens(
    effective_window: int,
    baseline_max_output: int,
    buffer_tokens: int = DEFAULT_BUFFER_TOKENS,
) -> int:
    """Cap the reply so it always fits after the compaction budget.

    `min(baseline_max_output, effective - buffer)`. The reply is bounded so
    the request cannot overflow just because the reply is long.
    """
    if effective_window <= 0:
        return 0
    return min(baseline_max_output, max(0, effective_window - max(0, buffer_tokens)))


@dataclass
class CircuitBreaker:
    """A simple open/close breaker for the summarizer.

    Opens after `min_failures_to_open` consecutive failures; a single
    success closes it again. While open, auto-compaction must not run so a
    broken summarizer cannot wedge the session.
    """

    min_failures_to_open: int = DEFAULT_MIN_FAILURES_TO_OPEN
    _consecutive_failures: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if self.min_failures_to_open < 1:
            self.min_failures_to_open = DEFAULT_MIN_FAILURES_TO_OPEN
        self._consecutive_failures = 0

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def is_open(self) -> bool:
        return self._consecutive_failures >= self.min_failures_to_open

    def record_failure(self) -> None:
        self._consecutive_failures += 1

    def record_success(self) -> None:
        self._consecutive_failures = 0
