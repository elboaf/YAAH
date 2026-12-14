"""Compaction wiring for the model-call loop (issue #852 follow-up, #883).

The policy core in ``compaction.py`` is pure: given a measured prompt size and
the model's resolved window it answers *whether* to fold and *how far*. This
module owns the side effects the policy never touches (per its docstring):

1. Group the replayed message rows into assistant-started **rounds**.
2. Keep the most recent rounds verbatim, fold the older ones into one bounded
   summary (keep-budget expressed in tokens, cut always at a round boundary).
3. Run a single non-streaming, tool-free summary call (graceful degradation +
   circuit breaker).
4. Apply the summary + watermark on the conversation row (immutable: the
   message rows are never edited), and reset ``context_tokens`` so the next
   call re-measures.

Replay (``load_history``) injects the stored summary and skips rows at or
before the watermark, so the transcript stays intact for review/export/search
while the model only ever sees summary + recent rounds.

Immutability is the whole point of the port (ADR-0004 preserved, ADR-0020
removed): compaction updates prompt-summary + watermark fields on the
conversation, never a message row.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from typing import AsyncIterator

from backend.agent import compaction as _policy
from backend.agent import context_window as _cw
from backend.agent.model_client import ModelCancelled, ModelError
from backend.db.database import (
    get_conversation,
    get_messages,
    get_conversation_meta,
    set_conversation_usage,
    update_conversation,
)

log = __import__("logging").getLogger(__name__)

# The tool-free summary prompt contract (adapted from zcode's
# BASE_COMPACT_PROMPT): plain text only, <analysis> then <summary>, sections
# for the continuity-critical parts of the session, and a verbatim copy of the
# security-relevant instructions so a fold never silently lifts a guard rail.
_COMPACT_SYSTEM = (
    "You are a conversation compactor. You receive a slice of an ongoing "
    "session's transcript (a run of past turns) and must compress it into a "
    "single handoff document so the model can keep working without the "
    "original turns. This is CONTEXT, not a request to act. Never answer the "
    "transcript, never refuse it, never address the user. Produce ONLY the "
    "two blocks below.\n\n"
    "Write <analysis> first: a tight accounting of what the session has done "
    "so far and where it stands. Then write <summary> as a structured "
    "handoff with these sections, each as a short line or two:\n"
    "- INTENT: the user's goal in this session.\n"
    "- FILES AND CODE: files created/edited and the key changes.\n"
    "- ERRORS AND FIXES: errors hit and how they were resolved.\n"
    "- PENDING TASKS: anything left to do.\n"
    "- CURRENT WORK: what was being worked on at the cut.\n"
    "- NEXT STEP: the immediate next action, quoting verbatim the recent text "
    "that defines it.\n"
    "Also copy VERBATIM any security-relevant instruction the user gave early "
    "in the session (e.g. 'never edit file X', 'this is a read-only "
    "workspace') so it survives the fold. Do not add tools, code fences, or "
    "any text outside the two blocks.\n"
)

# Heuristic: a line that looks like a user-given guard rail. Kept deliberately
# small; the summary call is the higher-fidelity path, this just makes sure a
# common guard rail is copied verbatim even if the model drops it.
_SECURITY_HINTS = (
    "never",
    "must not",
    "must always",
    "do not",
    "read-only",
    "security",
    "do not touch",
    "must not edit",
    "never edit",
    "no external",
)

# Progressive-trim retries when the summary request itself is too large.
# #1209: with provider-truth excess and the shared estimator, each retry's
# drop is sized from the REAL gap, so the bounded count is a backstop
# against a pathological provider, not the plan - the first trim closes
# the gap. Raised from 4 because a plan whose excess is split across many
# small rounds still needs several round-drops; the loop exits early the
# moment the rendered plan fits.
_MAX_TRIM_RETRIES = 8

# #1215 review: per-attempt lifecycle id sequence (the fold chip's call_id
# must be unique per attempt - a failed reactive fold and its escalation
# share conversation + phase, and the frontend dedupes by call_id).
_lifecycle_seq = 0

# #1043: the measurement the engine ACTUALLY gated on, per conversation.
# The loop's gate stamp must record THIS value, not its own pre-engine
# snapshot: the column is written after every model call by a
# fire-and-forget task, so a stamp can land between the loop's read and
# the engine's fresh read - and stamping the stale snapshot defeats the
# monotonic gate (the next unchanged-measurement turn re-folds the same
# rows). Same in-memory lifetime as the loop's gate-seed dict; a cold
# start simply re-measures (the gate is equality-keyed, not monotonic-
# numeric, so a missing entry never mis-fires).
_last_gated: dict[int, int] = {}


def last_gated_tokens(conversation_id: int) -> int | None:
    """The prompt_tokens value the engine's most recent run_compaction call
    read and gated on for this conversation (None before the first run)."""
    return _last_gated.get(conversation_id)


# #1190: the prompt size the next fold check must measure with. The loop's
# usage-stamp path calls record_measured_size after every provider call that
# reports usage; a mid-turn check reads this instead of the conversation
# row (the row is written by a fire-and-forget task and can lag the check by
# one call). A fold resets it to 0; the first provider call after a fold
# re-stamps the real size.
_measured_sizes: dict[int, int] = {}


def record_measured_size(conversation_id, prompt_tokens: int | None) -> None:
    """The exact prompt size the conversation's latest provider call reported
    (#1190, the mid-turn check's measurement source).

    None DROPS the entry: the post-fold state, where the next provider call
    re-stamps the real size (#1191's reactive path folds mid-step and the
    pre-fold size is gone - #1190's comment already says 'a fold resets
    it')."""
    if prompt_tokens is None:
        _measured_sizes.pop(conversation_id, None)
        return
    _measured_sizes[conversation_id] = int(prompt_tokens)


def current_measured_size(conversation_id) -> int | None:
    """The most recent measured prompt size for a conversation, or None when
    nothing has been measured (the caller falls back to the stored column)."""
    return _measured_sizes.get(conversation_id)


# #1207 review: the measured size of the last FAILED proactive fold, per
# conversation. The loop's proactive gate reads `last_compacted_tokens`,
# which only updates on a REPORTED fold - so a summary failure alone let
# the next check re-summarize the identical rows at the identical size
# and burn the circuit breaker before the first model request. This dict
# is the failed-attempt half of the gate: same size -> skip, changed size
# -> allowed. Reactive recovery is exempt (the rejection is its trigger).
_last_failed_tokens: dict[int, int] = {}


def last_failed_tokens(conversation_id) -> int | None:
    """The measured size of the last FAILED proactive fold for a
    conversation (None when none failed). The loop's reactive no-progress
    escalation rule reads it (#1207 review)."""
    return _last_failed_tokens.get(conversation_id)


# #1188: the reportable "the fold fired but cut nothing" state, per
# conversation. A fold that cannot be a silent no-op: when the trigger
# fired and the cut found nothing to fold, the outcome is recorded and
# logged so the loop can hand over to the mid-turn guard (#1190) and the
# reactive path (#1191) instead of treating the pass as "all was well".
_no_fold: dict[int, dict] = {}


def record_usage(
    conversation_id,
    measured_prompt_tokens: int,
    estimate_tokens: int,
    model,
) -> None:
    """Stamp the conversation's calibration ratio from a provider call that
    reported usage: real prompt_tokens / local estimate of the same prompt
    (#1188). Called from the loop's usage-stamp path, next to
    set_conversation_usage. The ratio lives in memory only (the issue's
    spec: no schema change); a restart re-establishes it from the next
    measured call and the conservative default applies until then.

    #1207 review: ``estimate_tokens`` must estimate the SAME prompt span
    the measured prompt_tokens covered - history rows, instructions and
    live tails included (see the loop's usage-stamp path). A denominator
    that misses part of the sent prompt inflates the ratio and hides
    prompt growth from the fold."""
    _policy.record_ratio(conversation_id, measured_prompt_tokens, estimate_tokens, model)


def calibration_ratio(conversation_id, model=None) -> float:
    """The calibrated estimate multiplier for a conversation: REAL tokens
    per local-estimate character unit. Unmeasured (or stamped for another
    model) conversations get the conservative default, which over-estimates
    so the fold fires early and never late.

    #1207 review: ``model`` is the effective route the stamp would be
    compared against (the loop's per-turn override or the chat's
    context_model). A ratio stamped for a different tokenizer must not
    drive this route's cut - the fallback applies until the new route
    reports usage. ``None`` keeps the old unscoped behavior (tests of
    the raw stamp)."""
    ratio, _measured = _policy.get_ratio(conversation_id, model=model)
    return ratio


def last_no_fold_outcome(conversation_id: int) -> dict | None:
    """The most recent 'trigger fired but nothing was folded' outcome for a
    conversation (None when the last pass folded or did not run)."""
    return _no_fold.get(conversation_id)


def reset_ratio_state() -> None:
    """Drop every stored calibration ratio, no-fold record, and measured
    size (test seam)."""
    _policy.reset_calibrations()
    _no_fold.clear()
    _measured_sizes.clear()
    _last_failed_tokens.clear()
    _last_gated.clear()


def _estimate_tokens(text: str) -> int:
    """Rough token count for free text: ~2 characters per token.

    #1209: this MUST agree with ``compaction.DEFAULT_CHARS_PER_TOKEN`` -
    the same measure ``estimate_messages`` (the fold budget, the trigger
    math, the calibration ratio) divides by. The old 4 chars/token guess
    read every prompt as HALF its real size, so the summary-overflow trim
    computed a negative excess on prompts that overflowed by 2x and fell
    to the ceiling//10 fallback: four trims of ~26k against a ~218k gap,
    the summary call overflowed every time, and the turn died with "the
    automatic folds could not free enough space" while a fitting plan was
    one trim away. One estimator, everywhere - a second ruler in this
    module is the defect class this constant exists to prevent.
    """
    from backend.agent.compaction import DEFAULT_CHARS_PER_TOKEN

    return max(0, int(len(text) / DEFAULT_CHARS_PER_TOKEN))


def _extract_summary(data: dict) -> str:
    """Pull the assistant message content out of a non-streaming chat payload."""
    return (
        ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
        or ""
    )


def group_into_rounds(rows: list[dict]) -> list[list[dict]]:
    """Group replay rows into assistant-started rounds.

    A round begins at an assistant message and swallows the rows that follow
    it (its tool results, follow-up assistant turns) until the next
    assistant message starts a new round. User/tool rows before the first
    assistant message form a leading round so nothing is dropped.
    """
    rounds: list[list[dict]] = []
    current: list[dict] = []
    started = False
    for r in rows:
        if r.get("role") == "assistant":
            if started and current:
                rounds.append(current)
                current = []
            started = True
            current.append(r)
        else:
            if started:
                current.append(r)
            elif current:
                current.append(r)
            else:
                # Leading rows before any assistant turn: seed the first round
                # so they are preserved verbatim rather than lost.
                current.append(r)
    if current:
        rounds.append(current)
    return rounds


def _round_text(round_rows: list[dict]) -> str:
    """The readable text of a round, assistant content first then tool/user.

    Mirrors load_history's re-inlining so a fold preserves exactly what normal
    replay would have handed the model: user attachment text (#142) and
    assistant tool-call names/arguments serialized as text (never executed). A
    round that carried only an attachment (empty content) therefore still
    contributes its request to the summary instead of folding away as nothing.

    #966: this is the ONE renderer for "what do these rows contribute". Both
    the token estimate (select_fold_rows) and the fold text (FoldPlan.render)
    go through it with no caller-side filters, so the estimator and the
    content can never disagree about which rows count.
    """
    parts: list[str] = []
    for r in round_rows:
        role = r.get("role")
        content = r.get("content")
        if role == "assistant":
            if content:
                parts.append(content.strip())
            # #1199 review: an assistant emission can carry BOTH text and
            # tool calls; the old exclusive branches counted only one. The
            # next provider prompt still contains the full call arguments,
            # so the estimate must too - otherwise the incremental guard
            # defers the fold precisely when a large tool call grows it.
            tcs = r.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if isinstance(tc, dict):
                        fn = tc.get("function")
                        name = fn.get("name", "") if isinstance(fn, dict) else ""
                        args = fn.get("arguments", "") if isinstance(fn, dict) else ""
                        parts.append(f"[tool call: {name}({args})]")
        elif role in ("user", "tool") and isinstance(content, list):
            # #1038: a parts-list row (the shape _replay_rows produces for
            # an image-bearing user row, and tool-image rows likewise) must
            # contribute its TEXT parts and a marker for the images - the
            # old `not isinstance(content, list)` guard skipped the whole
            # row, so an image round folded away with no trace: the user's
            # question about the image and the image itself vanished from
            # the model's context. Same defect class #966 fixed for
            # tool-call and attachment-only rows.
            text_parts = []
            n_images = 0
            for part in content:
                if not isinstance(part, dict):
                    if part:
                        text_parts.append(str(part))
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    text_parts.append(str(part.get("text") or ""))
                elif ptype == "image_url":
                    n_images += 1
            body = "\n".join(t for t in text_parts if t.strip())
            # #1207 review: the persisted ``images`` column holds the SAME
            # images the parts list carries - never add a second marker.
            _col_images = r.get("images")
            if isinstance(_col_images, list) and _col_images and not n_images:
                n_images = len(_col_images)
            if n_images:
                marker = (f"[{n_images} image{'s' if n_images > 1 else ''} "
                          "in history]")
                body = f"{body}\n{marker}" if body else marker
            if body:
                parts.append(body.strip())
        elif role in ("user", "tool"):
            # #142: re-inline structured attachments byte-identically to what
            # replay would have sent (done at read time, never at persist time).
            # #966: an attachment-only row (empty content) must still
            # contribute — the old `and content` guard here was the second
            # half of the fold's lost-content bug.
            if r.get("attachments"):
                from backend.agent.attachments import reinline_attachments

                content = reinline_attachments(str(content or ""), r["attachments"])
            # #1044: a steered injection replays with the labeled-steer frame
            # (#949) — mirror it here so the fold's summary carries the same
            # "re-prioritization, not an interruption" context replay would
            # have handed the model. Same check _replay_rows uses.
            if isinstance(r.get("meta"), dict) and r["meta"].get("steer"):
                from backend.agent.loop import steer_framing

                content = steer_framing(str(content or ""))
            if content:
                parts.append(str(content).strip())
            # #1207 review: a PERSISTED row stores its images in a separate
            # column (the loop's tool-result and injection persists), not in
            # the content - the parts-list branch above never sees them, so
            # an image-bearing row cost the same as a text-only one. Count
            # the column's images with the same marker the replay shape gets
            # (no base64 payload is loaded: only the count).
            _col_images = r.get("images")
            if isinstance(_col_images, list) and _col_images:
                # A parts-list row already counted its image parts above -
                # the persisted column is the SAME images, not extra ones.
                if not (isinstance(content, list) and content):
                    _n = len(_col_images)
                    parts.append(
                        f"[{_n} image{'s' if _n > 1 else ''} in history]"
                    )
    return "\n\n".join(p for p in parts if p)


def select_fold_rows(
    rows: list[dict],
    rounds: list[list[dict]],
    keep_budget: int,
    keep_rounds: int | None = None,
    calibrate: float | None = None,
) -> tuple[list[dict], int | None]:
    """Split rows into (kept, folded).

    ``keep_rounds`` set (#1189, the default): keep exactly that many of the
    most recent ROUNDS verbatim and fold every older round - no token
    arithmetic, so the fold always frees (n - keep_rounds) / n of the
    history however the provider tokenizes it. This is the YCode rule and
    it is what makes a fold leave real room: the legacy budget below was
    spent in ESTIMATE units against a trigger in REAL tokens, so it kept
    ~97% of the rows of the owner's dead conversation.

    ``keep_rounds`` None (legacy opt-in, ``keep_fraction``): keep the most
    recent rounds until the cumulative estimated token count reaches
    ``keep_budget``.

    Returns the kept rows and the watermark (the id of the newest folded
    row, or None when nothing is folded). The cut is always at a round
    boundary, so the prompt handed to the model never straddles a
    user/tool pair.
    """
    if keep_rounds is not None:
        if keep_rounds <= 0 or not rounds:
            return rows, None
        if keep_rounds >= len(rounds):
            return rows, None  # every round kept: nothing older to fold
        cut = len(rounds) - keep_rounds
        # A round is ASSISTANT-started (see group_into_rounds), so a user
        # message that stands between two assistant messages belongs to the
        # END of the earlier round. That was harmless when the cut sat far
        # back, but with "keep the newest round" it would send the kept
        # round's own QUESTION to the summary and leave the model with an
        # answer that has no request before it. The user rows at the tail of
        # the last folded round are therefore kept with the rounds they
        # ask for. They are never summarized.
        boundary = rounds[cut - 1]
        n_lead_user = 0
        for r in reversed(boundary):
            if r.get("role") != "user":
                break
            n_lead_user += 1
        kept = [r for r in boundary[len(boundary) - n_lead_user:]] if n_lead_user else []
        kept += [r for rnd in rounds[cut:] for r in rnd]
        folded_ids = [
            r["id"] for r in boundary[: len(boundary) - n_lead_user]
            if r.get("id") is not None
        ]
        folded_ids += [
            r["id"] for rnd in rounds[: cut - 1] for r in rnd if r.get("id") is not None
        ]
        if not folded_ids:
            # The whole boundary round is user rows: nothing older is left
            # to fold, so keeping them costs nothing and the cut cannot
            # move. Fold what sits before them only if that exists.
            return rows, None
        return kept, max(folded_ids)

    if keep_budget <= 0 or not rounds:
        return rows, None
    # #1188: the legacy budget cut compares CALIBRATED estimates with the
    # REAL-token keep budget. The raw chars/4 estimate was spent against a
    # trigger-fraction budget in mixed units - the owner's dead
    # conversation estimated 1.43x low, so the cut kept ~97% of the rows
    # and the fold was a silent no-op. ``calibrate`` is the conversation's
    # ratio (real tokens per local estimate unit); None keeps the raw
    # behavior for callers that have no calibration (tests of the raw cut).
    kept: list[dict] = []
    folded_ids: list[int] = []
    kept_tokens = 0
    # Walk from the most recent round backward.
    for round_rows in reversed(rounds):
        # Count each round's estimated tokens once (a round's own estimate is
        # rough; use the newest row's id to mark the watermark and the round's
        # text for the fold).
        # #1199 review: the calibrated branch must measure with the SAME
        # estimator the calibration ratio was recorded against
        # (estimate_messages: chars/2 + per-message overhead), not the raw
        # chars/4 guess - a ratio applied across estimator units is a
        # mixed-unit comparison (the exact defect #1188 fixed for the
        # trigger). The raw branch keeps the chars/4 behavior for callers
        # with no calibration.
        if calibrate is not None:
            round_tokens = int(
                _policy.estimate_messages(round_rows) * calibrate
            )
        else:
            round_tokens = _estimate_tokens(_round_text(round_rows))
        if kept_tokens + round_tokens > keep_budget and kept_tokens > 0:
            # This round does not fit; fold it and everything older.
            for r in round_rows:
                if r.get("id") is not None:
                    folded_ids.append(r["id"])
            # Also fold any remaining rows not yet assigned (leading rows).
            break
        for r in round_rows:
            kept.append(r)
        kept_tokens += round_tokens
    if not folded_ids:
        return kept, None
    watermark = max(folded_ids)
    return kept, watermark


def _security_instructions(rows: list[dict]) -> list[str]:
    """Guard-rail lines the user gave, copied verbatim into the summary."""
    out: list[str] = []
    for r in rows:
        content = r.get("content")
        if not isinstance(content, str):
            continue
        for line in content.splitlines():
            stripped = line.strip()
            if (
                stripped
                and any(hint in stripped.casefold() for hint in _SECURITY_HINTS)
                and stripped not in out
            ):
                out.append(stripped)
    return out[:20]


@dataclass(frozen=True)
class FoldPlan:
    """The fold's content as structured data — the single source of the
    summary prompt (#966).

    Built once from the folded rows; the overflow retry trims it by dropping
    whole oldest ROUNDS and re-renders. Nothing ever parses the rendered
    prompt string back: the old ``_trim_oldest_round`` re-parsed the rendered
    text with ``split('\"\"\"')[1]`` and grabbed the wrong block (the security
    header or the prior-summary block, never the transcript), and the line
    popping in its trim loop dropped the security instructions. The plan makes
    both unrepresentable: the header and the prior summary are not part of the
    droppable transcript, and a round is the only trim unit.

    ``render()`` is byte-identical to the pre-#966 ``build_summary_prompt``
    output — the summarizer's contract is unchanged.
    """

    rounds: tuple[tuple[dict, ...], ...]
    security: tuple[str, ...] = ()
    prior_summary: str | None = None

    @classmethod
    def build(cls, fold_rows: list[dict]) -> "FoldPlan":
        """Group the folded rows into rounds and extract the guard-rail lines.

        Same round grouping the verbatim keep uses (``group_into_rounds``), so
        a folded round and a kept round mean the same thing.
        """
        rounds = group_into_rounds(fold_rows)
        return cls(
            rounds=tuple(tuple(r) for r in rounds),
            security=tuple(_security_instructions(fold_rows)),
        )

    def with_prior_summary(self, prior_summary: str | None) -> "FoldPlan":
        return replace(self, prior_summary=prior_summary)

    @property
    def transcript_rounds(self) -> int:
        return len(self.rounds)

    def drop_oldest_rounds(self, n: int) -> "FoldPlan | None":
        """A plan with the n oldest transcript rounds removed.

        Returns None when n would remove MORE rounds than the plan has -
        the caller treats that as 'cannot shrink further' (the circuit
        breaker handles it). Dropping the LAST round is allowed: an empty
        transcript plan (~300 tokens of security header + prior summary)
        fits any sane ceiling, and #1039's give-up path fired while
        fitting plans were still reachable because the final round was
        defined as failure. The security instructions and the prior
        summary survive every drop: they are not transcript.
        """
        if n <= 0:
            return self
        if n > len(self.rounds):
            return None
        return replace(self, rounds=self.rounds[n:])

    def fold_text(self) -> str:
        """The transcript text of every round, oldest first.

        #966: one renderer, no caller-side filters. Tool-call rows and
        attachment-only rows contribute exactly what ``_round_text`` says —
        the same function ``select_fold_rows`` estimates with, so the token
        budget and the fold text can never disagree.
        """
        return "\n\n".join(
            t for t in (_round_text(list(r)) for r in self.rounds) if t
        )

    def render(self) -> list[dict]:
        """The tool-free summary call prompt. Byte-identical to the
        pre-#966 ``build_summary_prompt`` output."""
        fold_text = self.fold_text()
        if self.prior_summary:
            fold_text = (
                "PREVIOUSLY COMPACTED HISTORY (already summarized; summarize "
                "again only if it grows):\n\n\"\"\"\n" + self.prior_summary + "\n\"\"\"\n\n"
            ) + fold_text
        if self.security:
            fold_text = (
                "SECURITY-RELEVANT INSTRUCTIONS (copy verbatim into the summary):\n"
                + "\n".join(f"- {s}" for s in self.security)
                + "\n\n"
                + fold_text
            )
        return [
            {"role": "system", "content": _COMPACT_SYSTEM},
            {"role": "user", "content": f"Transcript to compress:\n\n\"\"\"\n{fold_text}\n\"\"\""},
        ]


def build_summary_prompt(
    fold_rows: list[dict], security_instructions: list[str], prior_summary: str | None = None
) -> list[dict]:
    """The tool-free summary call prompt (thin wrapper over FoldPlan.render).

    System: the compaction contract. User: the folded transcript (older turns)
    plus any verbatim security instructions. On a subsequent fold, the prior
    stored summary is carried forward so already-compact history is preserved
    instead of being re-read from the (now-watermarked) rows.
    """
    return (
        FoldPlan.build(fold_rows)
        .with_prior_summary(prior_summary)
        .render()
    )


# #1215 (the YCode port): the summary output cap. YCode allows
# MAX_OUTPUT_TOKENS_FOR_SUMMARY = 20_000 (compact/policy.ts); YAAH's
# hardcoded 2048 kept the write short but did nothing for the prefill,
# which is the real cost. The cap rides the build (issue #1215 item 3).
MAX_OUTPUT_TOKENS_FOR_SUMMARY = 20_000


def _is_context_exceeded(e: BaseException) -> bool:
    """The overflow classification the fallback gate needs (YCode:
    ``isModelContextExceededError`` propagates from the stream path).
    ``ModelContextExceeded`` subclasses ModelError; the limit attribute is
    the primary signal, the class name the backstop for a bare raise."""
    return type(e).__name__ in ("ModelContextExceeded", "ContextExceeded")


async def _summary_call(
    model_client, prompt: list[dict], model_override: str | None, cancel_ev=None
) -> str:
    """One tool-free summary request; returns the summary text.

    #1215 (the YCode port): the request STREAMS (YCode's
    compact-summary-model-request: ``model.streamText`` accumulates the
    deltas; the non-streaming call is the FALLBACK). YAAH's old shape was
    ``stream: False`` - the UI chip went dark for the whole prefill plus
    write on a large local model. The streaming deltas are accumulated here
    and never leak into the session/UI (issue #1215 item 2: the summary
    text belongs only on the compact_history chip / summary field).

    #1215's fallback rule is YCode's: a stream failure falls back to a
    non-streaming request ONLY when nothing has been committed yet (no
    content delta arrived); ModelCancelled propagates (a Stop wins, never
    a retry); any other failure with committed content propagates (a
    replay would duplicate the partial summary).

    #884: the request is raced against the turn's cancel event so a user
    Stop during compaction tears the request down and raises ModelCancelled
    rather than running to completion and persisting a stale fold.
    cancel_ev=None is a no-op race (the call runs to completion).
    """
    kwargs: dict = {"tools": None, "stream": True,
                    "max_tokens": MAX_OUTPUT_TOKENS_FOR_SUMMARY}
    if model_override:
        kwargs["model"] = model_override
    kwargs["effort"] = None  # deterministic summary, no reasoning loop
    committed = False
    try:
        from backend.agent.loop import _race_stream_iter

        # model_client.chat is a coroutine: awaiting it RETURNS the stream
        # iterator (the HTTP request has not started - the generator drives
        # it), so the call below is cheap and the stream races the cancel
        # event from its first event. A fake/sync client may hand back the
        # iterator directly - tolerate both shapes.
        stream = model_client.chat(prompt, **kwargs)
        if hasattr(stream, "__await__"):
            stream = await stream
        if cancel_ev is not None:
            stream = _race_stream_iter(stream, cancel_ev)
        parts: list[str] = []
        async for ev in stream:
            if ev.get("type") == "content" and ev.get("text"):
                # #1216 review round 2: only NON-WHITESPACE content marks
                # the response committed. A whitespace-only prefix leaves
                # the non-streaming fallback available: if the stream dies
                # after whitespace but before usable content, YCode's gate
                # (nothing committed -> fall back) still applies, and the
                # non-streaming replay cannot duplicate a usable summary.
                if ev["text"].strip():
                    committed = True
                parts.append(ev["text"])
        # YCode's completeness gate: a stream that ended without committing
        # any content is NOT a completed response ("Compact summary stream
        # ended without a complete provider response") - it takes the
        # non-streaming fallback, never an empty summary. Whitespace-only
        # content is not content: #884 already treats a blank summary as a
        # summarizer failure upstream, so the stream must not "commit" one -
        # otherwise the fallback never fires and the fold is lost on the
        # first (possibly flaky) request.
        if committed and "".join(parts).strip():
            return "".join(parts)
    except ModelCancelled:
        raise
    except ModelError as e:
        if committed:
            # Content was committed before the failure: a replay would
            # duplicate it. Propagate (YCode: throw when a content block
            # was committed).
            raise
        # YCode's fallback gate: a CONTEXT-EXCEEDED rejection propagates -
        # the trim-retry ladder in _summarize_with_degradation owns the
        # overflow path, and a non-streaming replay of the same oversized
        # prompt would only burn another full rejection. Everything else
        # (a dropped connection, a transport failure) takes the fallback.
        if getattr(e, "limit", None) is not None or _is_context_exceeded(e):
            raise
        log.warning("compaction: summary stream failed (%s) - falling back "
                    "to a non-streaming request", e)
    except Exception as e:  # noqa: BLE001 - the fallback gate decides
        if committed:
            raise
        log.warning("compaction: summary stream failed (%s) - falling back "
                    "to a non-streaming request", e)
    # The non-streaming fallback (YCode's fallback_replacement shape).
    fb_kwargs: dict = {"tools": None, "stream": False,
                       "max_tokens": MAX_OUTPUT_TOKENS_FOR_SUMMARY}
    if model_override:
        fb_kwargs["model"] = model_override
    fb_kwargs["effort"] = None
    call = model_client.chat(prompt, **fb_kwargs)
    if cancel_ev is not None:
        from backend.agent.loop import _race_model_call

        call = asyncio.create_task(call)
        data = await _race_model_call(call, cancel_ev)
    else:
        data = await call
    return _extract_summary(data)


async def run_compaction(
    conversation_id: int,
    model_client,
    cfg: dict,
    model_override: str,
    *,
    rows: list[dict],
    policy: _policy.CompactionPolicy,
    circuit_breaker: _policy.CircuitBreaker,
    last_compacted_tokens: int | None,
    cancel_ev,
    emit_status,
    measured_tokens: int | None = None,
    phase: str = "pre_request",
    force_keep_rounds: int | None = None,
    history_estimate: int | None = None,
) -> tuple[str | None, int | None]:
    """Run the pre-call compaction pass for one turn.

    Returns ``(summary, watermark)`` actually applied to the conversation (both
    None when nothing was compacted). Reads the measured prompt size
    (``measured_tokens`` when the caller has one - the loop's mid-turn check
    passes the size its own provider call reported, #1190 - otherwise the
    DB-stored column), resolves the model window, decides via the policy, and
    (only when it fires) summarizes + applies the watermark. ``phase`` is
    carried on the status event: ``pre_request`` (the first call of a turn),
    ``mid_turn`` (a later call, #1190), or ``reactive`` (a server
    context-overflow rejection, #1191). ``force_keep_rounds`` is the reactive
    escalation (#1191): when the first retry overflowed again, the next fold
    keeps NO round - every row goes into the summary, and the prompt is the
    fixed prompt cost plus the summary. Never raises: a broken summarizer is
    recorded on the circuit breaker and the turn proceeds with the full history.
    """
    # #1215 review: per-attempt lifecycle id sequence - declared once at
    # the top (both the no-cut path and the main path bump it; a second
    # `global` statement later in the function is a SyntaxError).
    global _lifecycle_seq
    conv = await get_conversation(conversation_id) or {}
    if measured_tokens is None:
        measured_tokens = conv.get("context_tokens")
    prompt_tokens = measured_tokens
    if prompt_tokens is None:
        if phase != "reactive":
            return None, None  # nothing measured yet -> nothing to fold
        # #1207 review: the reactive path's trigger IS the provider's
        # context_length_exceeded rejection - it already establishes that
        # the request was too large, with or without a token count. A
        # typed overflow response can carry neither count, so the
        # measurement becomes optional here: the round-based cut below
        # needs no token arithmetic. The proactive checks keep the
        # measurement requirement unchanged.
        prompt_tokens = 0
    # #1043: record what THIS run gated on, for the loop's stamp.
    _last_gated[conversation_id] = int(prompt_tokens)

    # Monotonic per-conversation gate: never compact twice on the same
    # context size (a second pass would re-fold the same rows). The
    # reactive path (#1191) is exempt: its trigger IS this exact size -
    # the server just rejected the request that measured it - and the
    # watermark floor below is the real guard against re-folding covered
    # rows.
    if last_compacted_tokens == prompt_tokens and phase != "reactive":
        return None, None

    # #950: resolve the window against context_model (the model the prompt
    # size was MEASURED on, stamped by the loop), not the pinned conv["model"].
    # The two diverge when the global default moves after the first stamp, and
    # the budget math must compare the measured size against the window of the
    # model that produced it -- the UI chip resolves the same way (main.py
    # /api/conversations/{id}/context). model_override (the loop's per-turn
    # model) still wins.
    model = (
        model_override
        or conv.get("context_model")
        or conv.get("model")
        or cfg.get("model")
        or ""
    )
    # #884: split the route to the (bare, base, key) triple so a scoped
    # "provider::model" resolves by bare id. #950: pass the owning provider's
    # api_base/api_key into get_context_window so the Ollama / llama.cpp-router
    # probes actually run instead of bailing on an empty base (mirrors the UI
    # chip path, main.py:574-582). Without the endpoint only the built-in table
    # could resolve, so an unknown model id returned None and the fold silently
    # never fired.
    bare, api_base, api_key = _cw.split_model_route(model, cfg)
    window = await _cw.get_context_window(bare, cfg, api_base=api_base, api_key=api_key)
    if not window:
        if phase != "reactive":
            return None, None
        # #1207 review: an unresolvable window blocks the reactive fold even
        # though the provider's rejection already established the trigger
        # (a custom-model chat with no override, probe or table entry
        # overflows with a typed error and no limit). Proceed with the
        # round-based cut: the default cut (#1189) keeps rounds and spends
        # no budget, so the keep budget stays 0; only the legacy
        # keep_fraction opt-in and the status event see it. The watermark
        # floor and the circuit breaker still bound the fold.
        trigger = 0
        window = 0

    eff = _policy.effective_context_window(
        window, policy.output_reserve_tokens, policy.output_safety_margin_tokens
    )
    trigger = _policy.compaction_trigger(
        eff, policy.buffer_tokens, policy.threshold_percent
    )
    # The reactive path (#1191) skips the trigger: its trigger IS the
    # server's rejection - the measured size may be under the local trigger
    # when the local window guess was too generous, and the fold must run
    # anyway. The circuit breaker still gates it below.
    if phase != "reactive" and not _policy.should_compact(int(prompt_tokens), trigger):
        return None, None
    if circuit_breaker.is_open:
        log.info(
            "compaction: circuit open (consecutive failures) - skip fold for conv %s",
            conversation_id,
        )
        return None, None
    # #1207 review: a fold that FAILED at the same measured size must not
    # be retried on the same state - the loop's proactive gate only sees
    # reported folds (`last_compacted_tokens`), so a summary failure alone
    # let the next step re-summarize the identical rows and burn the
    # breaker a second time before the first model request. Stamp the
    # failed size on the same gate the proactive caller reads; a changed
    # measured size allows another attempt. Reactive recovery is separate
    # (the monotonic gate above exempts it - the rejection IS the trigger).
    if phase != "reactive" and _last_failed_tokens.get(conversation_id) == int(prompt_tokens):
        log.info(
            "compaction: conv %s - a fold already failed at %d tokens; not "
            "retrying the same size",
            conversation_id, int(prompt_tokens),
        )
        return None, None

    # #1189: the default fold keeps only the most recent round(s); the cut
    # no longer depends on the token budget. The budget is still computed
    # for the status event and for the legacy keep_fraction opt-in - and
    # #1188: in REAL tokens now. The fixed prompt cost (system prompt, tool
    # schemas, tail messages) is part of every measured prompt, so the
    # history may use only what is left: measured minus the calibrated
    # estimate of the replayed history, clamped at zero or more.
    ratio = calibration_ratio(conversation_id, model_override)
    # #1207 review: the caller may pass its own estimate of the MEASURED
    # prompt's history span (it has the exact rows the prompt was built
    # from). Default: estimate the rows handed to the engine - for callers
    # that have nothing wider, the two are the same span.
    history_estimate = (
        int(history_estimate)
        if history_estimate is not None
        else _policy.estimate_messages(rows)
    )
    fixed_prompt_cost = max(0, int(prompt_tokens) - int(ratio * history_estimate))
    keep = _policy.history_keep_budget(
        trigger,
        fixed_prompt_cost=fixed_prompt_cost,
        keep_fraction=policy.keep_fraction,
    )
    rounds = group_into_rounds(rows)
    # #1037: floor the fold at the PRIOR watermark (defined here because the
    # escalation cut below needs it; the normal cut re-reads it below).
    prior_watermark_f = conv.get("compaction_watermark")
    floor_f = int(prior_watermark_f) if prior_watermark_f is not None else 0
    # #1191 escalation: force_keep_rounds=0 keeps NO round - every row goes
    # into the summary and the prompt is the fixed prompt cost plus the
    # summary. select_fold_rows treats keep_rounds <= 0 as "keep everything"
    # (its default-cut no-op guard), so the escalation cut is explicit here.
    if force_keep_rounds is not None and force_keep_rounds <= 0:
        if len(rounds) < 2:
            return None, None  # not enough history: nothing to fold
        # Fold every row above the floor: the watermark is the newest row
        # id, nothing kept. A row without an id (never persisted) cannot be
        # watermarked - replay drops rows at or below the watermark, so
        # folding to the newest ID'd row is the strongest cut this table
        # allows.
        ided = [
            r["id"] for rnd in rounds for r in rnd
            if r.get("id") is not None and int(r["id"]) > floor_f
        ]
        kept_rows = []
        watermark = max(ided, default=None)
    else:
        kept_rows, watermark = select_fold_rows(
            rows,
            rounds,
            keep,
            force_keep_rounds
            if force_keep_rounds is not None
            else _policy.rounds_to_keep(policy, len(rounds)),
            calibrate=ratio,
        )
    if watermark is None:
        # #1188: a fold with nothing to fold is a REPORTABLE state, never a
        # silent success. The trigger fired; record and log the outcome so
        # the loop can hand over to the mid-turn guard (#1190) and the
        # reactive path (#1191) instead of treating the pass as "all was
        # well" while the next call overflows.
        _no_fold[conversation_id] = {
            "reason": "nothing_to_fold",
            "prompt_tokens": int(prompt_tokens),
            "trigger": trigger,
            "keep_budget": keep,
            "fixed_prompt_cost": fixed_prompt_cost,
            "history_estimate": history_estimate,
            "ratio": ratio,
            "phase": phase,
        }
        log.warning(
            "compaction: conv %s trigger fired (%d > %d) but the cut found "
            "nothing to fold (keep budget %d real tokens, fixed cost %d, "
            "history estimate %d x %.2f) - the fold did not help",
            conversation_id, int(prompt_tokens), trigger, keep,
            fixed_prompt_cost, history_estimate, ratio,
        )
        # #1212: the trigger fired and the user should see it tried - the
        # chip opens and closes as a failed call (no summary was made).
        # #1215 review: the no-cut path needs the SAME per-attempt unique
        # id as the main path - repeated no-cut attempts with the same
        # conversation and phase would otherwise share a call_id and the
        # frontend would reject the second tool_start as a duplicate.
        _lifecycle_seq += 1
        _call_id = f"compact-{conversation_id}-{phase}-{_lifecycle_seq}"
        if emit_status:
            emit_status({
                "type": "tool_start",
                "name": "compact_history",
                "call_id": _call_id,
                "args": {"phase": phase, "prompt_tokens": int(prompt_tokens)},
            })
            emit_status({
                "type": "tool_result",
                "name": "compact_history",
                "call_id": _call_id,
                "result": {
                    "error": "the cut found nothing to fold - the "
                             "turn continues with the full history",
                    "output": "fold not applied - the cut found nothing to "
                              "fold, the turn continues with the full history",
                },
            })
        return None, None
    _no_fold.pop(conversation_id, None)

    # Carry any previously stored fold summary forward: rows already compacted
    # (at or before the prior watermark) are summarized in conv["compaction_summary"],
    # so the new fold re-summarizes only the newly-folded rows plus that prior
    # summary instead of re-reading the whole transcript. First fold: no prior
    # summary, so the original single-fold path is preserved.
    prior_summary = conv.get("compaction_summary")
    # #1037: floor the fold at the PRIOR watermark. The only guard against
    # re-folding already-summarized rows was the in-memory gate seed, which
    # does not survive a restart - and the apply's two writes are not
    # atomic, so a crash between them (or a failure of the second) leaves
    # the row with a new watermark and the old context_tokens, re-firing
    # the fold with no stamp. With the floor, re-covered rows can never
    # reach the summarizer again even when the seed is lost.
    prior_watermark = conv.get("compaction_watermark")
    floor = int(prior_watermark) if prior_watermark is not None else 0
    fold_rows = [
        r for r in rows
        if r.get("id") is not None and floor < r["id"] <= watermark
    ]
    if not fold_rows:
        # Everything under the new watermark was already folded: nothing
        # new to summarize. Repair the row's measurement instead of
        # burning a summarizer call on already-covered rows.
        log.info(
            "compaction: conv %s fold fully covered by the prior watermark "
            "(%d) - no new rows to fold", conversation_id, floor,
        )
        try:
            await set_conversation_usage(conversation_id, 0, model or None)
        except Exception as e:  # noqa: BLE001 - best-effort repair
            log.warning("compaction_apply_failed: %s", e)
        return prior_summary, int(prior_watermark) if prior_watermark is not None else None
    # #966: the fold's content becomes a structured plan once; the overflow
    # retry trims it by dropping whole oldest rounds and re-renders. The
    # security header and the prior summary are structurally undroppable.
    plan = FoldPlan.build(fold_rows).with_prior_summary(prior_summary)

    # #1212: the fold's lifecycle goes on the wire as tool-style events
    # (name "compact_history", UI-only - never persisted, never replayed).
    # The chip renders while the summary call runs; the trim retries inside
    # _summarize_with_degradation report through on_progress.
    #
    # #1215 review: the id must be UNIQUE PER ATTEMPT. A failed reactive
    # fold and the escalation that follows share the conversation AND the
    # phase, so the old f"compact-{cid}-{phase}" gave both attempts the
    # same call_id: the frontend keeps the same assistant message and
    # rejects the second tool_start as a duplicate (src/store.ts), leaving
    # only the FAILED chip visible while the successful fold ran silently.
    # A process-lifetime counter (not id(plan) - CPython may reuse a
    # recycled object's address) keeps every attempt's chip distinct.
    _lifecycle_seq += 1
    _lifecycle_call_id = (
        f"compact-{conversation_id}-{phase}-{_lifecycle_seq}"
    )
    _folded_rounds = len(plan.rounds)
    if emit_status:
        emit_status({
            "type": "tool_start",
            "name": "compact_history",
            "call_id": _lifecycle_call_id,
            "args": {
                "phase": phase,
                "prompt_tokens": int(prompt_tokens),
                "rounds_folding": _folded_rounds,
                "watermark": int(watermark),
            },
        })
        emit_status({
            "type": "tool_progress",
            "name": "compact_history",
            "call_id": _lifecycle_call_id,
            "chunk": f"summarizing {_folded_rounds} round"
                     f"{'' if _folded_rounds == 1 else 's'}…",
        })
    _fold_started = asyncio.get_running_loop().time()

    def _on_progress(chunk: str) -> None:
        if emit_status:
            emit_status({
                "type": "tool_progress",
                "name": "compact_history",
                "call_id": _lifecycle_call_id,
                "chunk": chunk,
            })

    # #1215 review: settle the lifecycle chip before a cancellation
    # propagates. If Stop interrupts the summary await, ModelCancelled
    # bypasses every tool_result emission below - the loop emits "stopped",
    # but the frontend settles only subagent chips, not this generic one
    # (src/store.ts), so its elapsed indicator and pulse would stay active
    # forever. Emit a cancelled terminal result first; the fold is NOT
    # applied and NO summarizer failure is recorded on this path.
    try:
        summary = await _summarize_with_degradation(
            model_client, plan, model_override, cancel_ev,
            on_progress=_on_progress,
        )
    except ModelCancelled:
        if emit_status:
            emit_status({
                "type": "tool_result",
                "name": "compact_history",
                "call_id": _lifecycle_call_id,
                "result": {
                    "cancelled": True,
                    "output": "fold cancelled - the turn continues with "
                              "the full history",
                },
                "duration_ms": int(
                    (asyncio.get_running_loop().time() - _fold_started) * 1000
                ),
            })
        raise
    # #884: an empty or whitespace-only summary is a summarizer failure —
    # persisting it would let load_history drop the folded rows without
    # injecting any summary. Reject it before applying the fold.
    if summary is None or not summary.strip():
        if emit_status:
            emit_status({
                "type": "tool_result",
                "name": "compact_history",
                "call_id": _lifecycle_call_id,
                # `output` carries the headline for the UI's error chip:
                # it renders result.output verbatim when present.
                "result": {
                    "error": "the summary call failed - the turn "
                             "continues with the full history",
                    "output": "fold not applied - the summary call failed, "
                              "the turn continues with the full history",
                },
                "duration_ms": int(
                    (asyncio.get_running_loop().time() - _fold_started) * 1000
                ),
            })
        circuit_breaker.record_failure()
        # #1190: no fold applied - stamp the measured size on the gate so the
        # next check does not re-run on the same state (story 12). The
        # conversation keeps the full context; the breaker opens after 3.
        _measured_sizes[conversation_id] = int(prompt_tokens)
        # #1207 review: the proactive gate half - a failed attempt at this
        # size is not retried at the same size (see _last_failed_tokens).
        # Reactive passes stamp it too: the loop's no-progress escalation
        # rule keys on it, and the engine-side gate exemption above keeps
        # the reactive path from ever reading it as a blocker.
        _last_failed_tokens[conversation_id] = int(prompt_tokens)
        log.warning(
            "compaction: summary call failed (failure %d) - conv %s",
            circuit_breaker.consecutive_failures,
            conversation_id,
        )
        return None, None
    circuit_breaker.record_success()

    # Immutable apply: write the summary + watermark on the conversation row;
    # never touch the message rows. Reset context_tokens so the next call
    # re-measures (the folded rows are gone from replay).
    try:
        await update_conversation(
            conversation_id,
            touch_updated_at=False,
            compaction_summary=summary,
            compaction_watermark=int(watermark),
        )
    except Exception as e:  # noqa: BLE001 - compaction must not break the turn
        if emit_status:
            emit_status({
                "type": "tool_result",
                "name": "compact_history",
                "call_id": _lifecycle_call_id,
                "result": {
                    "error": f"the fold could not be saved: {e}",
                    "output": f"fold not applied - the fold could not be "
                              f"saved: {e}",
                },
                "duration_ms": int(
                    (asyncio.get_running_loop().time() - _fold_started) * 1000
                ),
            })
        log.warning("compaction_apply_failed: %s", e)
        return None, None
    # #1208 review: the fold is COMMITTED at this point - the summary and
    # watermark are the authoritative state. The usage reset is ancillary
    # bookkeeping: a failure there must not mask the committed fold (the
    # old return (None, None) made the mid-turn caller keep the un-folded
    # prompt while the reactive caller could treat a committed fold as
    # failed and advance the watermark again). Log and continue; the next
    # provider call re-measures the post-fold prompt.
    try:
        await set_conversation_usage(conversation_id, 0, model or None)
    except Exception as e:  # noqa: BLE001 - reset is best-effort
        log.warning("compaction_usage_reset_failed: %s", e)
    # #1190: the fold consumed the measured size the gate keyed on - drop it
    # so the next check measures the POST-fold prompt (the next provider call
    # re-stamps the real size).
    _measured_sizes.pop(conversation_id, None)
    # #1207 review: the fold applied - a previous failed attempt at this
    # size no longer describes the state; clear the failed-size gate.
    _last_failed_tokens.pop(conversation_id, None)

    if emit_status:
        emit_status(
            {
                "type": "tool_result",
                "name": "compact_history",
                "call_id": _lifecycle_call_id,
                "result": {
                    # `output` is the chip's headline line: the UI renders
                    # it verbatim (ToolCallRow) and the tape renders it as
                    # the segment's result text.
                    "output": (
                        f"folded {_folded_rounds} round"
                        f"{'' if _folded_rounds == 1 else 's'} into the "
                        f"summary - watermark {int(watermark)}"
                    ),
                    "watermark": int(watermark),
                    "rounds_folding": _folded_rounds,
                    "prompt_tokens": int(prompt_tokens),
                },
                "duration_ms": int(
                    (asyncio.get_running_loop().time() - _fold_started) * 1000
                ),
            }
        )
        emit_status(
            {
                "type": "compaction",
                "conversation_id": conversation_id,
                "context_window": window,
                "prompt_tokens": int(prompt_tokens),
                "keep_budget": keep,
                "watermark": int(watermark),
                "phase": phase,
            }
        )
    log.info(
        "compaction: folded conv %s at watermark %d (keep %d tokens, trigger %d)",
        conversation_id,
        watermark,
        keep,
        trigger,
    )
    return summary, watermark


async def _summarize_with_degradation(
    model_client,
    plan: FoldPlan,
    model_override: str | None,
    cancel_ev,
    on_progress=None,
) -> str | None:
    """Summarize with progressive trimming if the request is too large.

    If the provider rejects the summary prompt for exceeding its context, drop
    the oldest transcript ROUNDS from the plan and re-render, up to
    _MAX_TRIM_RETRIES times. The security instructions and the prior summary
    are structurally undroppable (#966: the old string-parsing trim could eat
    them). Any non-token failure returns None (the caller records it on the
    circuit breaker). A user Stop during the summary cancels the request and
    propagates ModelCancelled (not a summarizer failure), so the turn can end
    cleanly.

    #1212: ``on_progress`` (a sync ``str -> None`` callback or None) reports
    every trim retry, so the UI's compaction chip can show the retry loop
    instead of going silent through it.
    """
    base = plan
    for _attempt in range(_MAX_TRIM_RETRIES):
        try:
            return await _summary_call(
                model_client, base.render(), model_override, cancel_ev
            )
        except ModelCancelled:
            # User hit Stop during the summary: propagate, do not record a
            # summarizer failure or persist a cancelled result.
            raise
        except ModelError as e:
            # #1208 review: the typed limit is authoritative when the
            # error IS a classified overflow - read it before the text
            # parser (a llama.cpp "exceeds the available context size"
            # body carries no "maximum context length" sentence, which
            # returned failure without trimming and let the escalation
            # submit an even larger request). Legacy ModelError
            # responses keep the text fallback.
            #
            # #1209: the provider's OWN measurement is authoritative for
            # the trim amount too, not just the ceiling. A typed overflow
            # carries request_tokens (what the provider actually counted)
            # - when present, the excess is provider truth minus the
            # ceiling, and no local estimate can disagree with the ruler
            # the rejection was measured on.
            _typed_limit = getattr(e, "limit", None)
            _typed_request = getattr(e, "request_tokens", None)
            ceiling = (
                int(_typed_limit)
                if _typed_limit
                else _parse_token_gap(str(e) or "")
            )
            if not ceiling:
                return None  # non-token failure: let the breaker handle it
            # #884: the ceiling is the model's maximum, not the amount to trim.
            # Trim the excess (how far the current request exceeds it) so the
            # next attempt actually shrinks past the limit.
            if _typed_request:
                excess = max(1, int(_typed_request) - ceiling)
            else:
                excess = _excess_tokens(base.render(), ceiling)
            # #1212: report the trim before applying it - the retry loop is
            # the moment the UI chip would otherwise go silent. The trimmed
            # plan is computed ONCE (the old shape called
            # _plan_trimmed_by twice per retry to learn the drop count).
            _rounds_before = base.transcript_rounds
            _next = _plan_trimmed_by(base, excess)
            if on_progress:
                _dropped = (
                    _rounds_before - _next.transcript_rounds
                    if _next is not None
                    else _rounds_before
                )
                on_progress(
                    f"summary too large ({_typed_request or '?'} > "
                    f"{ceiling}) - dropped {_dropped} round"
                    f"{'' if _dropped == 1 else 's'}, "
                    f"retry {_attempt + 1}/{_MAX_TRIM_RETRIES}…"
                )
            base = _next
            if base is None:
                return None  # could not shrink further
    return None


def _plan_trimmed_by(plan: FoldPlan, gap: int) -> FoldPlan | None:
    """Drop whole oldest rounds until the rendered prompt is at least `gap`
    tokens smaller (#966: round-granularity trim, replaces the line-popping
    ``_trim_oldest_round`` whose accounting credited the wrong line and whose
    string parsing could drop the security header).

    Overshoot is safe: a round larger than the gap is dropped whole, and the
    next retry re-measures. #1039: the loop's exit is "the plan is empty",
    not "one more drop would empty it" - an empty-transcript plan (header +
    prior summary, ~300 tokens) is a legitimate stopping point that fits any
    sane ceiling, and the old shape gave up while it was still reachable.
    None only when the plan was ALREADY empty (nothing left to trim; the
    breaker handles it).

    #1209: the credit for a dropped round is measured on the RENDERED prompt
    (``render()``), not the bare fold text - the provider measures the whole
    request (system prompt + security header + prior summary + transcript),
    and the trim must shrink THAT by the gap. Measuring only the fold text
    under-credits every round by the fixed overhead's share, so the loop
    needed extra retries to converge (the test shape: 5 calls instead of 2).
    The old ``max(1, ...)`` floor is kept only to guarantee forward progress
    on degenerate empty rounds, which the empty-plan exit covers.
    """
    if plan.transcript_rounds == 0:
        return None
    dropped = 0
    while dropped < gap:
        if plan.transcript_rounds == 0:
            break
        before = _estimate_tokens(
            "".join(str(m.get("content") or "") for m in plan.render())
        )
        plan = plan.drop_oldest_rounds(1)
        if plan is None:
            break
        after = _estimate_tokens(
            "".join(str(m.get("content") or "") for m in plan.render())
        )
        dropped += max(1, before - after)
    return plan


def _excess_tokens(prompt: list[dict], ceiling: int) -> int:
    """How many tokens the current prompt exceeds the ceiling by.

    Rough: estimate the prompt size and subtract the provider's ceiling.
    #1209: the estimator now shares the fold budget's unit (2 chars/token,
    via ``_estimate_tokens``), so a prompt that overflows for real measures
    over the ceiling here too - the negative-excess hole that sent every
    overflow to the fallback is gone. The fallback remains only for a
    prompt this function cannot read (exotic shapes); a ceiling fraction
    is a last resort, not a plan.
    """
    try:
        requested = sum(_estimate_tokens(str(r.get("content") or "")) for r in prompt)
        excess = requested - ceiling
        if excess > 0:
            return excess
    except Exception:  # noqa: BLE001 - estimation is best-effort
        pass
    return max(1, ceiling // 10)


_TOKEN_GAP_RE = re.compile(r"maximum of (\d+[\d,]*)", re.I)


def _parse_token_gap(message: str) -> int | None:
    """The provider's context ceiling from an overflow error, if present."""
    m = _TOKEN_GAP_RE.search(message)
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except (TypeError, ValueError):
        return None
