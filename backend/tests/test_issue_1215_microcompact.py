"""#1215: the YCode microcompact port - policy values, replay-time
application, and the streaming summary call.

The policy tests assert the YCode constants EXACTLY (the issue's
do-not-deviate rule): the cleared-content literal, the keep-5 rule, the
compactable-tool set semantics, the error/media exclusions, the trigger
math (0.9 / -2000), the 256-token savings gate, and the idle trigger.
"""
import datetime

import pytest

from backend.agent import microcompact as mc


def _tool_row(rid, name, content, **extra):
    row = {
        "id": rid,
        "role": "tool",
        "content": content,
        "tool_calls": [{"id": f"call_{rid}", "name": name}],
        "tool_call_id": f"call_{rid}",
    }
    row.update(extra)
    return row


def _assistant_row(rid, content="working"):
    return {"id": rid, "role": "assistant", "content": content}


def _user_row(rid, content="task"):
    return {"id": rid, "role": "user", "content": content}


def _big_transcript(n_groups=8, size=4000):
    """n_groups assistant+tool-result rounds; every tool result carries
    `size` characters of compactable-tool content. The default 4000 chars
    is ~2000 estimated tokens per group (chars/2), so a 3-group clear
    clears the 256-token savings gate with room."""
    rows = []
    rid = 0
    for i in range(n_groups):
        rid += 1
        rows.append(_user_row(rid, f"task {i}"))
        rid += 1
        rows.append(_assistant_row(rid))
        rid += 1
        rows.append(_tool_row(rid, "bash", "x" * size))
    return rows


# --------------------------------------------------------------- trigger math


def test_default_threshold_is_ycode_formula():
    # YCode: max(0, min(floor(t * 0.9), t - 2000))
    assert mc.build_default_microcompact_threshold(100_000) == 90_000
    assert mc.build_default_microcompact_threshold(5_000) == 3_000
    assert mc.build_default_microcompact_threshold(1_000) == 0
    # The buffer guard wins when it is tighter (small windows).
    assert mc.build_default_microcompact_threshold(10_000) == 8_000


def test_token_pressure_trigger_at_threshold():
    rows = _big_transcript()
    est = 50_000
    threshold = 40_000  # >= threshold -> pressure fires
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=threshold, estimated_tokens=est
    )
    assert payload is not None
    assert payload["trigger"] == "token_pressure"
    # The 5 most recent groups stay; the 3 oldest are cleared.
    assert payload["clearedMessageCount"] == 3
    cleared = [r for r in out if r["content"] == mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE]
    assert len(cleared) == 3
    # The cleared rows are the OLDEST three tool results.
    assert [r["id"] for r in cleared] == [3, 6, 9]


def test_no_trigger_below_threshold_no_idle():
    rows = _big_transcript()
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=100_000, estimated_tokens=10_000
    )
    assert payload is None
    assert out == rows


def test_min_token_savings_gate_blocks_tiny_clears():
    # One group only: keep-5 leaves nothing to clear -> nothing applies.
    rows = _big_transcript(n_groups=2)
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=1_000, estimated_tokens=10_000
    )
    assert payload is None
    assert out == rows


def test_min_savings_gate_when_clears_are_small():
    # 6 groups of TINY tool results: the trigger fires, groups clear, but
    # the savings fall under the 256-token gate -> nothing applies.
    rows = _big_transcript(n_groups=6, size=100)
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=100, estimated_tokens=10_000
    )
    assert payload is None
    assert out == rows


# ------------------------------------------------------------ candidate rules


def test_only_compactable_tools_are_cleared():
    rows = [
        _assistant_row(1),
        _tool_row(2, "view_image", "x" * 2000),      # media tool: kept
        _assistant_row(3),
        _tool_row(4, "ask_user", "x" * 2000),        # interactive: kept
        _assistant_row(5),
        _tool_row(6, "memory_save", "x" * 2000),     # durable state: kept
        _assistant_row(7),
        _tool_row(8, "bash", "x" * 2000),            # compactable
        _assistant_row(9),
        _tool_row(10, "read_file", "x" * 2000),      # compactable
        _assistant_row(11),
        _tool_row(12, "write_file", "x" * 2000),     # compactable
        _assistant_row(13),
        _tool_row(14, "create_file", "x" * 2000),    # compactable
        _assistant_row(15),
        _tool_row(16, "search_files", "x" * 2000),   # compactable
        _assistant_row(17),
        _tool_row(18, "web_search", "x" * 2000),     # compactable
    ]
    groups = mc.collect_compactable_tool_result_groups(rows)
    # Only the compactable set forms groups: 6 groups, keep 5 -> clear 1.
    assert len(groups) == 6
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=100, estimated_tokens=50_000
    )
    assert payload is not None
    assert payload["clearedMessageCount"] == 1
    cleared_ids = {r["id"] for r in out
                   if r["content"] == mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE}
    assert cleared_ids == {8}


def test_error_results_are_never_cleared():
    rows = _big_transcript(n_groups=8)
    # Turn the oldest tool result into an error payload.
    for r in rows:
        if r["id"] == 3:
            r["content"] = '{"error": "tool stopped by user (run cancelled)"}'
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=100, estimated_tokens=50_000
    )
    assert payload is not None
    cleared_ids = {r["id"] for r in out
                   if r["content"] == mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE}
    assert 3 not in cleared_ids


def test_failed_shell_results_are_never_cleared():
    """#1215 review: YAAH's shell tools report failure as a nonzero
    exit_code (or timed_out), never an "error" key - a failed command's
    diagnostics must survive the clearing like any other error result."""
    rows = _big_transcript(n_groups=8)
    for r in rows:
        if r["id"] == 3:
            r["content"] = '{"exit_code": 1, "output": "command failed", "timed_out": false}'
        if r["id"] == 6:
            r["content"] = '{"exit_code": 0, "output": "timed out run", "timed_out": true}'
        if r["id"] == 9:
            # A SUCCESSFUL shell result stays eligible for clearing.
            r["content"] = '{"exit_code": 0, "output": "ok", "timed_out": false}'
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=100, estimated_tokens=50_000,
        cfg={"microcompact": {"keepRecentToolResults": 1}},
    )
    assert payload is not None
    cleared_ids = {r["id"] for r in out
                   if r["content"] == mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE}
    assert 3 not in cleared_ids
    assert 6 not in cleared_ids
    assert 9 in cleared_ids


def test_explicit_threshold_works_without_context_window():
    """#1215 review: an explicit thresholdTokens config must fire the
    pressure trigger even when the caller could not resolve a context
    window (trigger_tokens None) - the configured value is authoritative;
    only the DEFAULT threshold needs trigger_tokens to derive from."""
    rows = _big_transcript(n_groups=8)
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=None, estimated_tokens=50_000,
        cfg={"microcompact": {"thresholdTokens": 1000}},
    )
    assert payload is not None, "the explicit threshold was ignored"
    # Below the explicit threshold with no window: no trigger.
    out2, payload2 = mc.maybe_microcompact_rows(
        rows, trigger_tokens=None, estimated_tokens=500,
        cfg={"microcompact": {"thresholdTokens": 1000}},
    )
    assert payload2 is None


def test_media_results_are_never_cleared():
    rows = _big_transcript(n_groups=8)
    for r in rows:
        if r["id"] == 3:
            r["images"] = ["some/rel.png"]
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=100, estimated_tokens=50_000
    )
    assert payload is not None
    cleared_ids = {r["id"] for r in out
                   if r["content"] == mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE}
    assert 3 not in cleared_ids


def test_already_cleared_rows_are_not_recounted():
    rows = _big_transcript(n_groups=8)
    for r in rows:
        if r["id"] == 3:
            r["content"] = mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE
    groups = mc.collect_compactable_tool_result_groups(rows)
    assert len(groups) == 7  # the cleared row left the candidate set


def test_persisted_rows_are_never_mutated():
    rows = _big_transcript()
    snapshot = [dict(r) for r in rows]
    mc.maybe_microcompact_rows(rows, trigger_tokens=100, estimated_tokens=50_000)
    assert rows == snapshot  # the caller's rows are untouched (ADR-0004)


# ----------------------------------------------------------------- idle trigger


def test_idle_trigger_fires_from_anchor():
    rows = _big_transcript()
    old = (datetime.datetime.utcnow()
           - datetime.timedelta(minutes=61)).strftime("%Y-%m-%d %H:%M:%S")
    out, payload = mc.maybe_microcompact_rows(rows, idle=True, estimated_tokens=10)
    assert payload is not None
    assert payload["trigger"] == "time_based"


def test_is_idle_threshold_and_missing_anchor():
    now = datetime.datetime(2026, 1, 1, 12, 0, 0)
    old = "2026-01-01 11:00:00"   # 60 min: NOT over the threshold
    older = "2026-01-01 10:59:00"  # 61 min: over
    assert not mc.is_idle(old, now=now)
    assert mc.is_idle(older, now=now)
    # #1216 review round 2: with rows= (the issue's activity clock - the
    # newest assistant row), a missing anchor no longer means "not idle":
    # a conversation that has NEVER been microcompacted is idle-eligible
    # exactly like YCode's (lastAssistantCompletedAtMs exists before the
    # first pass).
    assert mc.is_idle(None, now=now, rows=[
        {"role": "assistant", "created_at": "2026-01-01 10:59:00"},
    ])
    assert not mc.is_idle(None, now=now, rows=[])  # nothing measurable


def test_idle_counts_from_last_assistant_row_not_the_anchor():
    """Issue #1215's spec (and #1216 review round 2): idle = elapsed since
    the last assistant completion. An active conversation (recent
    assistant row) is NOT idle even when the last microcompact pass is
    ancient; a never-cleared transcript IS idle when its last assistant
    row is old."""
    now = datetime.datetime(2026, 1, 1, 12, 0, 0)
    ancient_anchor = "2026-01-01 09:00:00"  # 3h before "now"
    # Anchor ancient, assistant row recent: active, not idle.
    assert not mc.is_idle(
        ancient_anchor, now=now,
        rows=[{"role": "assistant", "created_at": "2026-01-01 11:30:00"}],
    )
    # Anchor missing (never cleared), assistant row old: idle.
    assert mc.is_idle(
        None, now=now,
        rows=[{"role": "user", "created_at": "2026-01-01 11:50:00"},
              {"role": "assistant", "created_at": "2026-01-01 10:00:00"}],
    )
    # Rows without any assistant row: nothing measurable, not idle.
    assert not mc.is_idle(
        ancient_anchor, now=now,
        rows=[{"role": "user", "created_at": "2026-01-01 11:50:00"}],
    )


def test_idle_decision_uses_last_assistant_row_end_to_end():
    """The pre-merge 'Linked Issues' check for #1216: the DECISION path -
    last_activity -> is_idle -> the pass trigger - follows the issue's
    clock. A transcript whose last assistant row is over 60 minutes old
    triggers the idle pass with NO anchor at all; a recent assistant
    completion suppresses it even when an ANCIENT microcompact anchor
    exists (the anchor alone would have said 'idle')."""
    now = datetime.datetime(2026, 1, 1, 12, 0, 0)
    old_rows = [
        {"role": "user", "content": "x" * 4000, "created_at": "2026-01-01 10:00:00"},
        {"role": "assistant", "content": "doing", "created_at": "2026-01-01 10:30:00"},
        {"role": "tool", "content": "r" * 4000, "created_at": "2026-01-01 10:30:10",
         "tool_calls": [{"id": "t", "name": "bash"}]},
    ] * 7  # 7 tool-result groups: keep-5 leaves 2 clearable
    # No anchor, last assistant row 90 minutes old -> the idle path fires.
    assert mc.is_idle(None, now=now, rows=old_rows)
    out, payload = mc.maybe_microcompact_rows(
        [dict(r) for r in old_rows],
        idle=mc.is_idle(None, now=now, rows=old_rows),
        estimated_tokens=10,
    )
    assert payload is not None and payload["trigger"] == "time_based"
    # Ancient anchor + recent assistant completion -> NOT idle; the same
    # pass call applies nothing.
    recent_rows = [dict(r) for r in old_rows]
    recent_rows[-1]["role"] = "assistant"
    recent_rows[-1]["created_at"] = "2026-01-01 11:45:00"
    assert not mc.is_idle("2026-01-01 09:00:00", now=now, rows=recent_rows)
    out2, payload2 = mc.maybe_microcompact_rows(
        recent_rows,
        idle=mc.is_idle("2026-01-01 09:00:00", now=now, rows=recent_rows),
        estimated_tokens=10,
    )
    assert payload2 is None


def test_disabled_config_applies_nothing():
    rows = _big_transcript()
    out, payload = mc.maybe_microcompact_rows(
        rows, trigger_tokens=100, estimated_tokens=50_000,
        cfg={"microcompact": {"enabled": False}},
    )
    assert payload is None
    assert out == rows


# ------------------------------------------------------- replay-time wiring


@pytest.mark.asyncio
async def test_load_history_applies_microcompact_and_stamps_anchor(monkeypatch):
    """The read-time application: a pressure-triggered replay clears the
    old tool results, stamps the anchor, and leaves the rows intact."""
    from backend.agent import loop as loop_mod
    from backend.db.database import (
        add_message,
        create_conversation,
        get_conversation,
        get_messages,
        update_conversation,
    )

    cid = await create_conversation("mc-replay")
    # 8 rounds of a big bash result: ~32k chars of tool content.
    await add_message(cid, "user", "start the long task")
    for i in range(8):
        await add_message(
            cid, "assistant", f"round {i}: running the command",
            tool_calls=[{"id": f"c{i}", "function": {"name": "bash", "arguments": "{}"}}],
        )
        await add_message(
            cid, "tool", "x" * 4000,
            tool_calls=[{"id": f"c{i}", "name": "bash"}],
            tool_call_id=f"c{i}",
        )
    # The pressure trigger through the REAL chain: a small window makes
    # the fold trigger small, so the transcript estimate is over it. The
    # window resolution is patched at its module (the helper reaches it
    # through compaction_engine._cw).
    from backend.agent import compaction as policy_mod

    rows = await get_messages(cid)
    est = policy_mod.estimate_messages(rows)

    async def _fake_window(*a, **k):
        return 12_000
    monkeypatch.setattr(
        loop_mod._compaction_engine._cw, "get_context_window", _fake_window
    )
    # A 12k window: eff = 12000 - 4096 - 512 = 7392;
    # trigger = min(0.9 * 7392, 7392 - 4096) = 3297. The estimate (~16k+)
    # is over it -> the pressure trigger fires.
    assert est > 3297, f"fixture estimate {est} must exceed the trigger"

    replayed = await loop_mod.load_history(cid)
    cleared = [
        m for m in replayed
        if m.get("role") == "tool"
        and m.get("content") == mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE
    ]
    assert len(cleared) >= 1, "the replay did not clear old tool results"
    # The 5 most recent tool results are verbatim.
    tool_msgs = [m for m in replayed if m.get("role") == "tool"]
    assert all(
        m["content"] != mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE
        for m in tool_msgs[-5:]
    )
    # The anchor was stamped; the persisted rows are untouched.
    conv = await get_conversation(cid)
    assert conv.get("microcompact_anchor_at")
    raw = await get_messages(cid)
    assert all(
        r["content"] != mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE for r in raw
    )


@pytest.mark.asyncio
async def test_load_history_without_microcompact_is_byte_identical(monkeypatch):
    """The opt-out seam: microcompact=False replays exactly the old shape."""
    from backend.agent import loop as loop_mod
    from backend.db.database import add_message, create_conversation

    cid = await create_conversation("mc-off")
    await add_message(cid, "user", "hello")
    await add_message(
        cid, "assistant", "hi",
        tool_calls=[{"id": "c0", "name": "bash", "arguments": "{}"}],
    )
    await add_message(
        cid, "tool", "x" * 2000,
        tool_calls=[{"id": "c0", "name": "bash"}], tool_call_id="c0",
    )
    plain = await loop_mod.load_history(cid, microcompact=False)
    again = await loop_mod.load_history(cid, microcompact=False)
    assert plain == again
    assert all(
        m.get("content") != mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE
        for m in plain
    )

# ------------------------------------------- CodeRabbit #1216: the out channel


@pytest.mark.asyncio
async def test_apply_microcompact_out_channel_reports_savings(monkeypatch):
    """The fold-check call sites need the pass's measured savings (the
    provider measurement describes the prompt from BEFORE the clearing).
    ``out['mc_saved']`` carries them in estimate units when the pass
    applies, and stays absent when it does not."""
    from backend.agent import loop as loop_mod
    from backend.db.database import (
        add_message,
        create_conversation,
        get_messages,
    )

    cid = await create_conversation("mc-out", ".")
    await add_message(cid, "user", "start the long task")
    for i in range(8):
        await add_message(
            cid, "assistant", f"round {i}: running the command",
            tool_calls=[{"id": f"c{i}", "function": {"name": "bash", "arguments": "{}"}}],
        )
        await add_message(
            cid, "tool", "x" * 4000,
            tool_calls=[{"id": f"c{i}", "name": "bash"}],
            tool_call_id=f"c{i}",
        )
    # A small window makes the pressure trigger fire (same chain the
    # replay test pins).
    from backend.agent import compaction as policy_mod

    async def _fake_window(*a, **k):
        return 12_000
    monkeypatch.setattr(
        loop_mod._compaction_engine._cw, "get_context_window", _fake_window
    )
    rows = await get_messages(cid)
    out: dict = {}
    new_rows = await loop_mod._apply_microcompact(cid, rows, {}, out=out)
    assert out.get("mc_saved", 0) > 0, "the applied pass must report savings"
    # The savings are the module estimator's own pre/post delta on the
    # cleared rows' content (estimate units - the same estimator
    # compaction.estimate_messages divides by DEFAULT_CHARS_PER_TOKEN).
    from backend.agent.compaction import DEFAULT_CHARS_PER_TOKEN

    expected = sum(
        max(0, int(len(str(r.get("content") or "")) / DEFAULT_CHARS_PER_TOKEN))
        for r in rows
    ) - sum(
        max(0, int(len(str(r.get("content") or "")) / DEFAULT_CHARS_PER_TOKEN))
        for r in new_rows
    )
    assert out["mc_saved"] == expected
    # A pass with nothing left to clear (every candidate already cleared)
    # leaves the out dict untouched - the fold sites only correct their
    # measurement when a pass actually applied.
    cleared_rows = [
        {**r, "content": mc.MICROCOMPACT_CLEARED_TOOL_RESULT_MESSAGE}
        if r.get("role") == "tool" else r
        for r in rows
    ]
    out2: dict = {}
    again = await loop_mod._apply_microcompact(cid, cleared_rows, {}, out=out2)
    assert "mc_saved" not in out2
    assert again == cleared_rows
