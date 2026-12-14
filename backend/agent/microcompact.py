"""Local micro-compaction: clear old tool-result content without a model call
(issue #1215, the YCode port of ``compact/microcompact.ts``).

YCode's speed on long agent transcripts comes from a two-tier design: a
LOCAL pass that replaces old tool-result content with a placeholder runs
before every auto-compact check, and the expensive summary model call is
only reached when the local pass cannot free enough space. This module is
tier 1. The values and rules are YCode's, exactly:

- cleared content is the literal ``[Old tool result content cleared]``;
- the 5 most recent tool-result groups stay verbatim;
- only the compactable tool set is cleared (read-only-ish tools; YCode's
  ``DEFAULT_MICROCOMPACT_COMPACTABLE_TOOLS`` mapped to YAAH's tool names);
- error results and media-bearing results are never cleared;
- the trigger is idle (> 60 minutes since the last assistant completion) or
  token pressure (>= min(0.9 * fold trigger, fold trigger - 2000));
- the pass applies nothing when it would save fewer than 256 tokens.

YAAH structural constraint (issue #1215, recorded there): YCode rewrites
its session entries via ``replaceMessages``; YAAH's transcript is immutable
by compaction (ADR-0004), so the clearing is applied at READ/REPLAY time
(``loop.load_history``), never by editing message rows. The persisted
transcript stays intact for review/export/search.

The last-activity anchor is a new conversations column (``microcompact_anchor_at``),
written ONLY when a microcompact actually applies - YCode's
``lastAssistantCompletedAtMs``. It is a derived bookkeeping field (like
``compaction_watermark``), not conversation content.
"""
from __future__ import annotations

import datetime
import json

# YCode constants (microcompact.ts) - do not deviate.
MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE = "[Old tool result content cleared]"
DEFAULT_MICROCOMPACT_KEEP_RECENT_TOOL_RESULTS = 5
DEFAULT_MICROCOMPACT_IDLE_THRESHOLD_MINUTES = 60
DEFAULT_MICROCOMPACT_MIN_TOKEN_SAVINGS = 256
DEFAULT_MICROCOMPACT_THRESHOLD_RATIO = 0.9
DEFAULT_MICROCOMPACT_THRESHOLD_BUFFER_TOKENS = 2_000

# Shipped default: ON. YCode's mechanism requires an explicit
# ``microcompact.enabled === true`` gate; issue #1215 records that YAAH
# ships product defaults in the build (standing rule: fixes ride the
# build, never local-config one-offs), so the mechanism is identical and
# the flag defaults to true. A config ``microcompact`` block can still
# disable it (``{"microcompact": {"enabled": false}}``) or tune the knobs
# by their YCode names.
DEFAULT_MICROCOMPACT_ENABLED = True

# YCode's DEFAULT_MICROCOMPACT_COMPACTABLE_TOOLS:
#   Read, Bash, Grep, Glob, WebFetch, WebSearch, Edit, Write, ApplyPatch
# mapped to YAAH's tool names by SET SEMANTICS (the issue's mapping rule):
#   Read -> read_file            (read text)
#   Bash -> bash, powershell     (shell)
#   Grep/Glob -> search_files    (search)
#   WebFetch -> web_fetch        (fetch)
#   WebSearch -> web_search      (search)
#   Edit -> edit_file            (edit)
#   Write -> write_file, create_file  (write)
#   ApplyPatch -> (no YAAH twin)
# Deliberately EXCLUDED (the set semantics are read-only-ish observation
# tools): view_image/show_image/generate_image/upscale_image (media),
# ask_user (interactive), memory_* (durable state), spawn_agent,
# search_conversation_history, get_help, branch_select, load_skill,
# install_git, move_file/delete_file (not in YCode's set).
COMPACTABLE_TOOLS = frozenset({
    "read_file",
    "bash",
    "powershell",
    "search_files",
    "web_fetch",
    "web_search",
    "edit_file",
    "write_file",
    "create_file",
})


def build_default_microcompact_threshold(auto_compact_threshold: int) -> int:
    """YCode ``buildDefaultMicrocompactThreshold``:
    ``max(0, min(floor(threshold * 0.9), threshold - 2000))``."""
    ratio_threshold = int(auto_compact_threshold * DEFAULT_MICROCOMPACT_THRESHOLD_RATIO)
    buffer_threshold = auto_compact_threshold - DEFAULT_MICROCOMPACT_THRESHOLD_BUFFER_TOKENS
    return max(0, min(ratio_threshold, buffer_threshold))


def _resolve_config(cfg: dict | None) -> dict:
    """The microcompact knobs from the config's ``microcompact`` block,
    merged over the YCode defaults (issue #1215: the mechanism is YCode's;
    YAAH ships it enabled)."""
    block = {}
    if isinstance(cfg, dict):
        raw = cfg.get("microcompact")
        if isinstance(raw, dict):
            block = raw
    return {
        "enabled": bool(block.get("enabled", DEFAULT_MICROCOMPACT_ENABLED)),
        "keep_recent_tool_results": int(
            block.get("keepRecentToolResults",
                      DEFAULT_MICROCOMPACT_KEEP_RECENT_TOOL_RESULTS)),
        "idle_threshold_minutes": int(
            block.get("idleThresholdMinutes",
                      DEFAULT_MICROCOMPACT_IDLE_THRESHOLD_MINUTES)),
        "min_token_savings": int(
            block.get("minTokenSavings", DEFAULT_MICROCOMPACT_MIN_TOKEN_SAVINGS)),
        "threshold_tokens": block.get("thresholdTokens"),
    }


def _estimate_tokens(text: str) -> int:
    """The SAME estimator every other compaction measurement uses
    (compaction.DEFAULT_CHARS_PER_TOKEN via compaction_engine)."""
    from backend.agent.compaction import DEFAULT_CHARS_PER_TOKEN

    return max(0, int(len(text) / DEFAULT_CHARS_PER_TOKEN))


def _is_cleared(content) -> bool:
    if isinstance(content, str):
        return content == MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE
    return False


def _has_media(rows_row: dict) -> bool:
    """YCode ``hasMediaToolResultContent``: a persisted tool row carries
    media in the ``images`` column (rel paths) - the parts-list shape only
    exists post-replay, and the clearing runs on persisted rows."""
    images = rows_row.get("images")
    return isinstance(images, list) and bool(images)


def _row_is_error(rows_row: dict) -> bool:
    """YAAH has no is_error column (the messages schema has none); the
    closest faithful signal for a tool-result error is a JSON payload
    carrying a top-level ``error`` key (denials, invalid args, exceptions).
    YCode's ``clearErrorResults`` defaults false - errors are kept."""
    content = rows_row.get("content")
    if not isinstance(content, str) or not content:
        return False
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    if "error" in parsed:
        return True
    # #1215 review: YAAH's shell tools (bash/powershell) report failure as
    # {"exit_code": -1|nonzero, "output": ..., "timed_out": ...} - there is
    # no top-level "error" key, so the JSON check alone let FAILED command
    # results through the filter and cleared their diagnostics. A nonzero
    # exit code or a timed-out run is a failure (YCode keeps error results);
    # a successful run (exit_code 0, not timed out) stays eligible.
    if "exit_code" in parsed:
        try:
            if int(parsed.get("exit_code") or 0) != 0:
                return True
        except (TypeError, ValueError):
            return True
        if parsed.get("timed_out") is True:
            return True
    return False


def _tool_name(rows_row: dict) -> str:
    """The tool name a persisted tool row answers: the tool_calls column
    carries ``[{"id": ..., "name": ...}]`` (the loop's persist shape)."""
    tcs = rows_row.get("tool_calls")
    if isinstance(tcs, list):
        for tc in tcs:
            if isinstance(tc, dict) and tc.get("name"):
                return str(tc["name"])
    return ""


def collect_compactable_tool_result_groups(rows: list[dict]) -> list[list[dict]]:
    """YCode ``collectCompactableToolResultGroups``: group the clearable
    tool-result rows, one group per assistant message that started a run of
    tool calls (an assistant row flushes the current group). Rows skipped:
    non-tool, not in the compactable set, error rows, media rows, and
    rows already cleared."""
    groups: list[list[dict]] = []
    current: list[dict] | None = None

    def _flush():
        nonlocal current
        if current:
            groups.append(current)
        current = None

    for r in rows:
        role = r.get("role")
        if role == "assistant":
            # YCode: an assistant row with tool calls flushes the current
            # group; the rows that follow belong to the NEXT round.
            _flush()
            continue
        if role != "tool":
            continue
        if _tool_name(r) not in COMPACTABLE_TOOLS:
            continue
        if _is_cleared(r.get("content")):
            continue
        if _has_media(r):
            continue
        if _row_is_error(r):
            continue
        if current is None:
            current = []
        current.append(r)
    _flush()
    return groups


def maybe_microcompact_rows(
    rows: list[dict],
    *,
    trigger_tokens: int | None = None,
    estimated_tokens: int | None = None,
    idle: bool = False,
    cfg: dict | None = None,
) -> tuple[list[dict], dict | None]:
    """The pure decision: return ``(rows, payload)``. ``payload`` is None
    when nothing applied (a YCode ``MicrocompactTrigger``-shaped decision
    dict otherwise, with the cleared/kept ids and the token savings).

    ``trigger_tokens`` is the fold trigger (real tokens) the default
    pressure threshold derives from; ``estimated_tokens`` is the current
    estimate of the transcript in the same units. ``idle`` is resolved by
    the caller from the conversation's anchor (YCode resolves
    ``lastAssistantCompletedAtMs`` the same way).
    """
    conf = _resolve_config(cfg)
    if not conf["enabled"]:
        return rows, None

    # #1215 review: an EXPLICIT thresholdTokens config is honored even when
    # the context window is unresolved (trigger_tokens None) - the pressure
    # trigger must still run against the configured value. The default
    # threshold needs trigger_tokens to derive from; without it there is
    # nothing to pressure against (the idle trigger still applies).
    threshold = None
    if conf["threshold_tokens"] is not None:
        try:
            threshold = int(conf["threshold_tokens"])
        except (TypeError, ValueError):
            threshold = None
    if threshold is None and trigger_tokens is not None:
        threshold = build_default_microcompact_threshold(int(trigger_tokens))

    triggered = False
    if idle:
        triggered = True
    if (
        not triggered
        and threshold is not None
        and estimated_tokens is not None
        and estimated_tokens >= threshold
    ):
        triggered = True
    if not triggered:
        return rows, None

    candidate_groups = collect_compactable_tool_result_groups(rows)
    if not candidate_groups:
        return rows, None

    keep_count = max(1, conf["keep_recent_tool_results"])
    clear_group_count = max(0, len(candidate_groups) - keep_count)
    if clear_group_count == 0:
        return rows, None

    to_clear_groups = candidate_groups[:clear_group_count]
    to_keep_groups = candidate_groups[clear_group_count:]

    clear_ids = {id(r) for g in to_clear_groups for r in g}
    new_rows = [
        (
            {**r, "content": MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE}
            if id(r) in clear_ids
            else r
        )
        for r in rows
    ]

    # YCode measures the savings on the SAME estimator before and after
    # (estimateMessageTokens on both sides - a caller-supplied whole-
    # transcript estimate would cancel out and never gate).
    pre = sum(_estimate_tokens(str(r.get("content") or "")) for r in rows)
    post = sum(_estimate_tokens(str(r.get("content") or "")) for r in new_rows)
    tokens_saved = max(0, int(pre) - int(post))
    if tokens_saved < conf["min_token_savings"]:
        return rows, None

    return new_rows, {
        "clearedMessageCount": len(clear_ids),
        "clearedRowIds": [
            r.get("id") for g in to_clear_groups for r in g if r.get("id") is not None
        ],
        "keptRowCount": sum(len(g) for g in to_keep_groups),
        "preTokens": int(pre),
        "postTokens": int(post),
        "tokensSaved": tokens_saved,
        "trigger": "time_based" if idle else "token_pressure",
    }


def parse_anchor(raw) -> datetime.datetime | None:
    """Parse a conversations timestamp into a naive-UTC datetime (SQLite
    ``datetime('now')`` and the ``strftime('%Y-%m-%d %H:%M:%f', 'now')``
    writer both produce UTC; a naive comparison in UTC is exact)."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip().replace("Z", "").split(".")[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def last_activity(rows: list[dict]) -> str | None:
    """#1216 review round 2 (issue #1215's spec, verbatim: idle = elapsed
    "time since the last assistant completion"): the activity clock is the
    transcript's newest assistant row, not the microcompact anchor. The
    persisted rows already carry ``created_at`` (SQLite
    ``datetime('now')``, UTC - the same format ``parse_anchor`` reads), so
    the timestamp is derived at read time: no schema change, no new
    column, and a conversation that has NEVER been microcompacted is
    idle-eligible exactly like YCode's (``lastAssistantCompletedAtMs``
    exists before the first pass runs). ADOPTED over the shipped
    anchor-passed-as-activity design (the shipped shape made a never-
    cleared transcript never-idle and let an active one go "idle" 60
    minutes after an EARLIER clear - both deviate from the issue)."""
    ts = None
    for r in rows:
        if r.get("role") == "assistant" and r.get("created_at"):
            if ts is None or str(r["created_at"]) > ts:
                ts = str(r["created_at"])
    return ts


def is_idle(anchor_raw, now: datetime.datetime | None = None,
           idle_minutes: int = DEFAULT_MICROCOMPACT_IDLE_THRESHOLD_MINUTES,
           rows: list[dict] | None = None) -> bool:
    """YCode's idle trigger: elapsed time since the last assistant
    completion exceeds the threshold.

    ``rows`` (the transcript being considered) is the activity source
    (#1216 review round 2 - issue #1215's spec): the newest assistant
    row's ``created_at`` is "the last assistant completion". Without
    rows, the legacy ``anchor_raw`` argument still answers - the shipped
    callers pass the anchor and no rows (tests, external callers); the
    anchor measures the last PASS, which under-counts activity for an
    active conversation and over-counts idle for a never-cleared one,
    so in-repo callers must migrate to ``rows=``.

    Nothing measurable (no rows, no anchor): not idle - an empty
    transcript has nothing to clear and no completion to measure.
    """
    source = anchor_raw
    if rows:
        source = last_activity(rows)
    anchor = parse_anchor(source)
    if anchor is None:
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return (now - anchor) > datetime.timedelta(minutes=idle_minutes)


def anchor_now() -> str:
    """The anchor value to write: the same UTC format the conversations
    timestamps use."""
    return datetime.datetime.now(
        datetime.timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S")
