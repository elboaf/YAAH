"""#893 (part 2): model-based goal summary for the goal overlay/card.

The first #893 fix (PR #902) shipped a deterministic 90-char truncation,
which for prompts near the budget is still the prompt itself — the spec
asks for a short PARAPHRASE. This module produces that line with a small
one-shot completion against the same model stack the agent uses.

Display-only by contract (the #893 constraint): the returned text never
touches the conversation row, session_goal, message history, or anything
the agent reads. The caller (the frontend store) keeps it in its own
ephemeral display field; the verbatim objective stays the source of
truth end to end.

Never raises: every failure path (no provider, unknown model hint,
provider error, timeout, empty reply) degrades to the deterministic cap
with ``fallback: true``. The label is decorative — it must never error
into the UI.
"""
from __future__ import annotations

import asyncio
import logging

from backend.agent import model_client
from backend.agent.model_client import ModelError

log = logging.getLogger("yaah.objective_summary")

# One-shot budget. The line is a label, not a generation — keep it tiny.
SUMMARY_MAX_TOKENS = 40
# Hard wall for the whole call (the chat timeout's 3600s read is for agent
# turns, not a label). The agreed design cap.
SUMMARY_TIMEOUT_SECONDS = 10.0

SYSTEM_PROMPT = (
    "Reduce the user's goal to a short plain-English line that captures "
    "the task (at most 15 words). Output only the line — no quotes, no "
    "preamble, no trailing period."
)

# The display cap the frontend's summarizeObjective applies. Mirrored
# here so a failure returns the EXACT same line the UI would have shown
# anyway (one behavior, two runtimes — a mismatch would make the swap
# between model line and fallback visible).
_FALLBACK_LIMIT = 90


def _fallback_line(text: str) -> str:
    """The deterministic 90-char cap — same rule as the frontend
    summarizeObjective (collapse whitespace, cut at the last word
    boundary before the limit, append an ellipsis)."""
    if not text:
        return ""
    collapsed = " ".join(text.split())
    if len(collapsed) <= _FALLBACK_LIMIT:
        return collapsed
    cut = collapsed[:_FALLBACK_LIMIT]
    last_space = cut.rfind(" ")
    head = (cut[:last_space] if last_space > 0 else cut).rstrip()
    return head + "…"


async def _model_hint_for(
    conversation_id: int | None, provider_model: str = ""
) -> str:
    """#893 (part 2): the model the summarizer call should ride.

    An explicit ``provider_model`` (a caller that KNOWS the model) wins.
    Otherwise, when the goal belongs to a conversation, that row's pinned
    model (the same value the turn itself resolves through) is the hint —
    the summary comes from the brain running the goal. A row without a
    pin (or no row) returns "" and the call rides the config's active
    model. Reads the DB directly; any failure degrades to "".
    """
    if provider_model:
        return provider_model
    if not conversation_id:
        return ""
    try:
        from backend.db import database

        # #1116: model is a meta column - narrow read.
        row = await database.get_conversation_meta(conversation_id)
        return (row or {}).get("model") or ""
    except Exception:  # noqa: BLE001 - a hint is an optimization, not a gate
        return ""


async def summarize_objective(
    text: str,
    provider_model: str = "",
    conversation_id: int | None = None,
) -> dict:
    """Summarize a goal for the overlay label. Never raises.

    Returns {"summary": str, "fallback": bool}. On success ``summary`` is
    the model's line; on any failure it is the deterministic cap and
    ``fallback`` is True so the caller can tell the two apart (it only
    affects logging — the UI renders whichever text comes back).

    provider_model: an explicit "provider::model" (or bare id) hint that
    wins over row resolution. conversation_id: when the goal belongs to a
    conversation and no explicit hint was given, the row's pinned model
    is used (the model the turn runs on). An unresolvable hint degrades
    to the fallback rather than erroring.
    """
    text = (text or "").strip()
    if not text:
        return {"summary": "", "fallback": True}
    model_hint = await _model_hint_for(conversation_id, provider_model or "")
    try:
        reply = await asyncio.wait_for(
            model_client.chat(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": text},
                ],
                model=model_hint,
                effort=None,  # no reasoning_effort param — this is a label
                max_tokens=SUMMARY_MAX_TOKENS,
            ),
            timeout=SUMMARY_TIMEOUT_SECONDS,
        )
    except Exception as e:  # noqa: BLE001 - never raises (ModelError,
        # asyncio.TimeoutError, httpx internals, anything): the label is
        # decorative, so every failure degrades to the deterministic cap.
        log.info("objective summary fallback (%s): %s", type(e).__name__, e)
        return {"summary": _fallback_line(text), "fallback": True}

    line = ""
    try:
        line = (
            (reply.get("choices") or [{}])[0]
            .get("message", {})
            .get("content", "")
            or ""
        )
    except (AttributeError, IndexError, TypeError):
        pass
    # A provider may return content as a list of content blocks (or some
    # other non-string shape); .split() below would raise outside the
    # never-raises contract. Coerce to "" so the empty-line branch returns
    # the fallback.
    if not isinstance(line, str):
        line = ""
    line = " ".join(line.split())
    # A model that ignored the one-line instruction still must not dump a
    # wall of text into a label — re-cap at the same budget the frontend
    # would have applied.
    if not line:
        return {"summary": _fallback_line(text), "fallback": True}
    if len(line) > _FALLBACK_LIMIT:
        return {"summary": _fallback_line(line), "fallback": True}
    return {"summary": line, "fallback": False}
