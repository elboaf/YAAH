"""The memory shelf (#1383): a render-time relevance selection between
the project's memory store and the system prompt.

The full index still exists on disk and memory_search still finds
everything; the shelf only changes WHAT the prompt block shows. When the
store has SHELF_MIN_ENTRIES+ entries, one cheap selector call (the run's
own configured model) picks up to SHELF_MAX_SELECTED slugs for the
current conversation, each with a short reason. The block then renders
in two tiers: a "relevant now" tier (selected entries, type-prefixed
like today, each with its reason) plus a tier-2 footer line naming the
remainder. The selection is cached on the conversation record and
refreshed at most once per SHELF_REFRESH_TURNS turns on a new user
message - never mid-run.

Every failure path (no provider, timeout, malformed output) falls back
to today's full-index render: the prompt block must never fail to build,
the same never-raises contract index_for_prompt already follows. The
store itself is never touched - no pruning, no rewriting, no deletion.
"""
import asyncio
import json
import logging
import re

from backend.agent import memory

log = logging.getLogger(__name__)

# v1 constants (settled in the issue body; no settings knob in v1).
SHELF_MIN_ENTRIES = 15
SHELF_MAX_SELECTED = 8
SHELF_REFRESH_TURNS = 10
SHELF_REASON_MAX_CHARS = 80
SHELF_SELECTOR_TIMEOUT = 20.0

_TRUNCATED_MARKER = "\u2026[truncated]"

# The selector's contract, verbatim to the model.
SELECTOR_SYSTEM = (
    "You pick which saved memories are relevant to a conversation. You are "
    "given a manifest of the project's saved memories (one line each: "
    "type, title, file, description) and the conversation's opening "
    "message. Reply with ONLY a JSON object, no prose, no code fences:\n"
    '{"selections": [{"slug": "<file name without .md>", "reason": '
    '"<one line, under 80 characters>"}]}\n'
    f"Pick at most {SHELF_MAX_SELECTED} memories. Every slug must appear in "
    "the manifest. Skip memories that cannot matter to this task. When "
    "nothing is relevant, reply with an empty selections list."
)


def _entry_slug(line: str) -> str:
    """The slug an index line links ("" when it links none)."""
    m = memory._ENTRY_RE.search(line)
    return m.group(1)[:-3] if m else ""


def parse_index_lines(block: str) -> list[str]:
    """The pure index lines of a rendered index_for_prompt block (the
    type-prefixed `- [title](slug.md) — desc` rows), in render order."""
    if not block:
        return []
    return [
        ln.strip()
        for ln in block.splitlines()
        if ln.startswith("[") and ".md)" in ln
    ]


def _slug_set(lines: list[str]) -> set:
    return {s for s in (_entry_slug(ln) for ln in lines) if s}


def count_on_disk_entries(workspace: str | None) -> int:
    """The real entry count of the project's MEMORY.md index - the tier-2
    count's source of truth. Never raises: 0 on any read failure."""
    try:
        idx = memory._index_path(workspace)
        text = idx.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return 0
    return sum(1 for ln in text.splitlines() if memory._ENTRY_RE.search(ln))


def trimmed_count(workspace: str | None) -> int:
    """How many entries the full index's cap trimmed from the render:
    on-disk entries minus rendered lines, when the render is capped.
    0 when the index renders in full."""
    full = memory.index_for_prompt(workspace)
    if _TRUNCATED_MARKER not in full:
        return 0
    return max(count_on_disk_entries(workspace) - len(parse_index_lines(full)), 0)


def render_shelf(
    full_block: str, lines: list[str], selections: list[dict], trimmed: int
) -> str:
    """The two-tier memory block: selected entries (type-prefixed, reason
    appended) plus the tier-2 footer. `lines` are the CURRENT index lines
    (the selector's answer is matched against them, so a slug deleted
    since the cache renders skipped silently). `trimmed` is the count of
    on-disk entries the full index's cap trimmed from the render - the
    tier-2 line must name it (the issue's tier-2 format)."""
    if not selections:
        return full_block
    by_slug = {_entry_slug(ln): ln for ln in lines if _entry_slug(ln)}
    tier1: list[str] = []
    for sel in selections:
        slug = str(sel.get("slug") or "").strip()
        if slug not in by_slug:
            continue  # deleted-since-cache: skipped silently
        reason = " ".join(str(sel.get("reason") or "").split())
        if len(reason) > SHELF_REASON_MAX_CHARS:
            reason = reason[: SHELF_REASON_MAX_CHARS - 1].rstrip() + "\u2026"
        ln = by_slug[slug]
        tier1.append(f"{ln} ({reason})" if reason else ln)
    if not tier1:
        return full_block
    # Review round: the tier-2 remainder is the ON-DISK remainder
    # (criterion 6): entries the index cap trimmed are still on disk and
    # memory_search finds them, so they count in the total.
    remaining = max(len(lines) + trimmed - len(tier1), 0)
    if trimmed:
        footer = (
            f"\n\n{remaining} more memories exist "
            f"({trimmed} trimmed by the index cap); memory_search finds "
            "them by topic."
        )
    else:
        footer = (
            f"\n\n{remaining} more memories exist; memory_search finds "
            "them by topic."
        )
    body = "\n".join(tier1) + footer
    return memory.MEMORY_HEADING + body + "\n"


def _parse_selector_output(text: str) -> list[dict] | None:
    """Parse the selector's reply. Returns the selections list, or None
    when the output is malformed (the caller falls back to full index)."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    # Tolerate prose around the object: take the first {...} span.
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    sel = data.get("selections")
    if not isinstance(sel, list):
        return None
    out: list[dict] = []
    for item in sel[:SHELF_MAX_SELECTED]:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        out.append({"slug": slug, "reason": str(item.get("reason") or "")})
    return out


def _build_selector_prompt(manifest_lines: list[str], task_text: str) -> list:
    task = " ".join((task_text or "").split())
    if len(task) > 2000:
        task = task[:2000]
    manifest = "\n".join(manifest_lines)
    if len(manifest) > 20_000:
        manifest = manifest[:20_000]
    return [
        {"role": "system", "content": SELECTOR_SYSTEM},
        {
            "role": "user",
            "content": (
                "Manifest of saved memories:\n" + manifest + "\n\n"
                "Conversation opening (the task to judge relevance "
                "against):\n" + (task or "(no opening message)")
            ),
        },
    ]


async def _call_selector(
    manifest_lines: list[str], task_text: str,
    *, model: str = "", effort: str | None = "",
    usage_sink: list | None = None,
) -> list[dict] | None:
    """One cheap selector call on the run's own configured model. None on
    any failure (no provider, timeout, malformed output) - the caller
    falls back to the full index; the fallback IS the retry policy.

    model/effort: the run's per-call overrides (review round: the spec's
    "the run's own configured model" - a pinned run must not send its
    memory manifest to the ambient provider). usage_sink: when given, the
    response's usage dict is appended there so the caller can record the
    billed tokens (the spec's cost-accounting clause)."""
    from backend.agent import model_client

    messages = _build_selector_prompt(manifest_lines, task_text)
    coro = model_client.chat(
        messages, tools=None, stream=False, model=model, effort=effort
    )
    try:
        data = await asyncio.wait_for(coro, timeout=SHELF_SELECTOR_TIMEOUT)
    except Exception:  # noqa: BLE001 - a failed selector never breaks a turn
        return None
    # Review round: capture the response's usage FIRST - the provider
    # billed for this call even when its content is malformed or a
    # non-string. A caller that records the sink must record it before
    # ANY content-shape failure return, never after (the cost was spent).
    if usage_sink is not None:
        try:
            usage = data.get("usage")
            if isinstance(usage, dict) and usage:
                usage_sink.append(usage)
        except (AttributeError, TypeError):
            pass
    content = ""
    try:
        content = (
            ((data.get("choices") or [{}])[0].get("message") or {}).get(
                "content"
            )
            or ""
        )
    except (AttributeError, TypeError, IndexError):
        return None
    if not isinstance(content, str):
        return None
    return _parse_selector_output(content)


def cache_state(conv: dict | None) -> dict | None:
    """Parse a conversation row's memory_shelf column into a state dict
    ({"selections": [...], "refreshed_turns": N}), or None. Never raises:
    corrupt JSON reads as no cache (the full-index fallback renders).

    A CACHED EMPTY selection ({"selections": [], ...}) is a valid state,
    not "no cache": it is a completed selector answer that selected
    nothing, and it follows the same refresh rule as any selection
    (review round: an empty answer must not re-trigger the selector
    every turn)."""
    raw = (conv or {}).get("memory_shelf")
    if not raw or not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(
        data.get("selections"), list
    ):
        return None
    if "workspace" not in data:
        # Review round: no stamp = legacy row (predates the stamp
        # discipline) - never reusable for ANY workspace. Rejection here
        # makes every consumer (turn boundary, sub-agent lane) reject it,
        # and a missing stamp can never silently equal a moved-to-Default
        # conversation's stamp (which refresh writes as an explicit
        # False).
        return None
    return data


def cache_turn_count(state: dict | None) -> int:
    if not isinstance(state, dict):
        return 0
    try:
        return int(state.get("refreshed_turns") or 0)
    except (TypeError, ValueError):
        return 0


def should_refresh(state: dict | None, user_turns: int) -> bool:
    """The settled refresh rule: a new selection is needed when none is
    cached (missing or unparseable state), or when SHELF_REFRESH_TURNS
    new user messages have arrived since the last refresh. A cached
    EMPTY selection is a completed answer and follows the same 10-turn
    rule (review round: only a missing/unparseable cache forces an
    immediate refresh). Never mid-run - the caller evaluates this at
    the turn boundary only."""
    if not isinstance(state, dict):
        return True
    return user_turns - cache_turn_count(state) >= SHELF_REFRESH_TURNS


async def record_selector_usage(
    conversation_id: int | None, usage: dict | None
) -> None:
    """Record one selector call's billed usage on the conversation (#1383
    spec: "the selector call's tokens are attributed to the run like any
    call, and the spend dial sees them"). Same atomic-increment discipline
    as the loop's per-call writes. Never raises: an accounting failure is
    never a failed selection."""
    if conversation_id is None or not isinstance(usage, dict) or not usage:
        return
    try:
        from backend.db import database

        cost = usage.get("cost")
        if cost is not None:
            try:
                cost = float(cost)
            except (TypeError, ValueError):
                cost = None
        completion = int(usage.get("completion_tokens", 0) or 0)
        prompt = usage.get("prompt_tokens")
        if cost is not None or completion:
            await database.add_conversation_cost(
                conversation_id, cost, completion
            )
        if prompt is not None:
            try:
                total = int(prompt) + completion
            except (TypeError, ValueError):
                total = None
            if total:
                await database.add_conversation_tokens(
                    conversation_id, total
                )
    except Exception:  # noqa: BLE001 - accounting never breaks a selection
        log.warning("memory_shelf usage record failed conv=%s", conversation_id)


async def select_for(
    workspace: str, task_text: str,
    *, model: str = "", effort: str | None = "",
    conversation_id: int | None = None,
    usage_sink: list | None = None,
) -> dict | None:
    """One selector call for a task, WITHOUT a conversation cache (the
    sub-agent own-task lane: its conversation_id is the parent's chat,
    so its selection must not be written to that row). Returns the state
    dict or None on any failure. Same never-raises contract as refresh.

    conversation_id: when given, the call's usage is recorded there
    (the sub's own-task spend bills to the parent conversation, matching
    the sub spend discipline). model/effort: the run's per-call overrides."""
    try:
        from backend.agent.tools import memory_enabled

        if not memory_enabled():
            return None  # memory off: no block, no selector call
        full_block = memory.index_for_prompt(workspace)
    except Exception:  # noqa: BLE001
        return None
    lines = parse_index_lines(full_block)
    if len(lines) < SHELF_MIN_ENTRIES:
        return None  # small store: no selection to make
    valid = _slug_set(lines)
    usage_sink: list = []
    selections = await _call_selector(
        lines, task_text, model=model, effort=effort,
        usage_sink=usage_sink,
    )
    # Review round: the call was billed even when its output is malformed
    # (selections None) - record the usage before this failure return, so
    # a malformed response's tokens still land on the run.
    if usage_sink:
        await record_selector_usage(conversation_id, usage_sink[-1])
    if selections is None:
        return None
    # Review round: a model answer can repeat a slug; dedupe preserving
    # selection order before caching (duplicates would render as
    # duplicate rows and skew the remainder count).
    seen: set = set()
    uniq: list[dict] = []
    for s in selections:
        if s["slug"] in valid and s["slug"] not in seen:
            seen.add(s["slug"])
            uniq.append(s)
    return {"selections": uniq, "refreshed_turns": 0}


async def refresh(
    cid: int | None,
    workspace: str,
    task_text: str,
    *,
    refreshed_turns: int = 0,
    model: str = "",
    effort: str | None = "",
    workspace_stamp: str | None | bool = None,
) -> dict | None:
    """Run one selector call for the conversation and cache the answer on
    its record. `refreshed_turns` stamps the refresh clock (the persisted
    user-message count the selector ran at). Returns the state dict, or
    None on any failure (the caller renders the full index). Best-effort
    by contract: a DB read/write failure is a failed refresh, never a
    broken turn."""
    if cid is None:
        return None
    from backend.db import database

    usage_sink: list = []
    state = await select_for(
        workspace, task_text, model=model, effort=effort,
        conversation_id=cid, usage_sink=usage_sink,
    )
    if state is None:
        return None
    state["refreshed_turns"] = refreshed_turns
    if workspace_stamp is not None or workspace_stamp is False:
        # Review round: stamp the canonical workspace the selection was
        # made for - a conversation moved to another workspace must not
        # reuse this selection. The Default pseudo-workspace (NULL at
        # rest) is stamped EXPLICITLY as False, so a cached state always
        # carries the key and a legacy row (no stamp) can never compare
        # equal to a moved-to-Default conversation's stamp.
        state["workspace"] = workspace_stamp
    try:
        await database.update_conversation(
            cid, touch_updated_at=False, memory_shelf=json.dumps(state)
        )
    except Exception:  # noqa: BLE001 - a failed cache write is not fatal
        log.warning("memory_shelf cache write failed conv=%s", cid)
    return state
