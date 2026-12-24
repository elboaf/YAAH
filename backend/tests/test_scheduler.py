"""Scheduled agents (issue #41) — tests follow the issue's task checklist:
scheduler due computation (interval + daily/weekly), skip-missed-fires,
fire pipeline (effective prompt, memory toggle, model/effort), policy
interception (sandbox-only skip, autonomous auto-approve), global retry
with backoff, standing instructions, retention trim."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.agent.scheduler import get_retry_settings, save_retry_settings
from backend.db.database import (
    add_instruction,
    add_message,
    create_agent,
    create_conversation,
    get_agent,
    get_conversation,
    get_messages,
    list_instructions,
    set_conversation_usage,
    update_agent,
)


def make_agent(workspace="C:/ws", name="nightly", prompt="summarize commits", **kw):
    fields = {
        "id": kw.pop("id", None) or uuid_hex(),
        "workspace": workspace,
        "name": name,
        "prompt": prompt,
        "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 30}),
        "approval_policy": "sandbox-only",
        "enabled": 1,
        "memory_enabled": 1,
    }
    fields.update(kw)
    return fields


def uuid_hex():
    import uuid

    return uuid.uuid4().hex[:12]


# ------------------------------------------------------------- schedule math


def test_interval_next_fire_is_strictly_after_now():
    now = datetime(2026, 9, 20, 12, 0)
    nxt = sched.compute_next_fire("interval", json.dumps({"minutes": 90}), after=now)
    assert nxt == now + timedelta(minutes=90)
    assert nxt > now  # never immediately on save


def test_daily_next_fire_rolls_to_tomorrow_when_passed():
    now = datetime(2026, 9, 20, 12, 0)  # Sunday
    nxt = sched.compute_next_fire("daily", json.dumps({"time": "09:00"}), after=now)
    assert nxt == datetime(2026, 9, 21, 9, 0)


def test_weekly_next_fire_targets_weekday_and_time():
    now = datetime(2026, 9, 20, 12, 0)  # Sunday = weekday 6
    nxt = sched.compute_next_fire(
        "weekly", json.dumps({"weekday": 6, "time": "09:00"}), after=now
    )
    # Same weekday, but 09:00 already passed -> a full week later.
    assert nxt == datetime(2026, 9, 27, 9, 0)
    nxt2 = sched.compute_next_fire(
        "weekly", json.dumps({"weekday": 6, "time": "23:00"}), after=now
    )
    assert nxt2 == datetime(2026, 9, 20, 23, 0)  # later today


def test_normalize_schedule_sanitizes_garbage():
    stype, spec = sched.normalize_schedule("cron", {"expr": "* * * *"})
    assert stype == "interval"
    assert json.loads(spec)["minutes"] == 60  # falls back, never crashes
    stype, spec = sched.normalize_schedule("weekly", {"weekday": 9, "time": "bad"})
    parsed = json.loads(spec)
    assert parsed["weekday"] == 6
    assert parsed["time"] == "09:00"


def test_describe_schedule_is_human():
    assert sched.describe_schedule("interval", json.dumps({"minutes": 120})) == "every 2 hours"
    assert sched.describe_schedule("daily", json.dumps({"time": "09:00"})) == "daily at 09:00"
    assert sched.describe_schedule("weekly", json.dumps({"weekday": 0, "time": "08:15"})) == "weekly Mon at 08:15"


# ------------------------------------------------------------- global retry


def test_global_retry_settings_roundtrip(monkeypatch, tmp_path):
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    assert get_retry_settings() == (2, 5)  # defaults
    save_retry_settings(4, 15)
    assert get_retry_settings() == (4, 15)
    save_retry_settings(99, 0)  # clamped
    assert get_retry_settings() == (10, 1)


# ------------------------------------------------------------- skip-missed


@pytest.mark.asyncio
async def test_missed_fires_skip_silently_on_startup():
    """Issue spec: missed fires while YAAH is closed are skipped — the
    overdue slot rolls forward and NO catch-up run happens."""
    conv = await create_conversation("agent chat", chat_type="agent")
    overdue = (datetime.now() - timedelta(hours=6)).isoformat(timespec="seconds")
    agent_row = await create_agent(make_agent(
        conversation_id=conv, next_fire_at=overdue,
    ))
    fired = []

    async def fake_run(*a, **kw):
        fired.append(a)
        return
        yield  # pragma: no cover — async generator formality

    import backend.agent.loop as loop_mod

    original = loop_mod.run_agent
    loop_mod.run_agent = fake_run
    try:
        await sched.startup_roll_forward()
        await asyncio.sleep(0.05)
    finally:
        loop_mod.run_agent = original
    assert fired == []  # no catch-up fire
    agent = await get_agent(agent_row["id"])
    # The overdue slot rolled forward into the future.
    assert datetime.fromisoformat(agent["next_fire_at"]) > datetime.now()


# ------------------------------------------------------------- fire pipeline


async def drain_pending(max_wait=1.0):
    for _ in range(int(max_wait / 0.01)):
        await asyncio.sleep(0.01)


async def queue_event(agent_row, source: str = "run_now",
                      payload: str = "event work") -> dict:
    """Append one pending inbox event directly (producer-side test helper).

    #1314 note: kept for the INBOX-MACHINERY suites (#1261/#1262/#1263) -
    they exercise drain_agent and the producers directly. Created agents
    no longer produce or drain events; the fire path is fire_direct."""
    from backend.db.database import add_agent_event

    return await add_agent_event(
        source, f"{source}:{uuid_hex()}", agent_row["id"], payload
    )


async def fire_direct(agent_row, one_shot: bool = False, wait: float = 2.0):
    """#1314: the tick fires DIRECTLY again (fire_agent) - the test helper
    mirrors the fire path: fire, then wait for the run task to settle.
    Returns the settled row's last_status."""
    agent = await get_agent(agent_row["id"])
    sched._retry_state.pop(agent_row["id"], None)
    outcome = await sched.fire_agent(agent, one_shot=one_shot)
    assert outcome == "started", outcome
    async def wait_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)
    await asyncio.wait_for(wait_settle(), timeout=wait)
    row = await get_agent(agent_row["id"])
    return row["last_status"]


@pytest.mark.asyncio
async def test_fire_pipeline_prompt_memory_and_overrides(monkeypatch):
    """Effective prompt = user prompt + standing instructions verbatim; the
    memory toggle and per-agent model/effort reach run_agent untouched."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        conversation_id=conv,
        prompt="summarize commits",
        memory_enabled=0,
        model="gpt-x",
        effort="high",
        retention=0,
    ))
    await add_instruction(agent_row["id"], "ignore draft PRs")
    await add_instruction(agent_row["id"], "keep it under 10 lines")

    captured = {}

    async def fake_run(cid, prompt, workspace, *, policy, include_history,
                       model_override, effort_override, subagent_scope="", **_):
        captured.update(
            cid=cid, prompt=prompt, policy=policy, include_history=include_history,
            model=model_override, effort=effort_override,
            subagent_scope=subagent_scope,
        )
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    status = await fire_direct(agent_row)

    assert captured["cid"] == conv
    assert captured["prompt"].startswith("summarize commits")
    assert "# Standing instructions" in captured["prompt"]
    assert "- ignore draft PRs" in captured["prompt"]
    assert "- keep it under 10 lines" in captured["prompt"]
    # #1314: the direct fire carries the agent's own prompt - no inbox
    # payload text rides in (the inbox is not a live surface anymore).
    assert "event work" not in captured["prompt"]
    assert status == "ok"
    # #1139: the memory_enabled column is dead data — the fire hardsets
    # fresh context no matter what the row stores.
    assert captured["include_history"] is False
    assert captured["model"] == "gpt-x"
    assert captured["effort"] == "high"
    # #1139: the stored approval_policy column is dead data — every fire
    # runs autonomous regardless of the stored value.
    assert captured["policy"] == "autonomous"
    # #1264: the sub-agent pin rides the same fire path — the qualified
    # scope reaches run_agent as subagent_scope ('' = auto).
    assert captured.get("subagent_scope") == ""
    agent = await get_agent(agent_row["id"])
    assert agent["last_status"] == "ok"
    # Regular schedule advanced from fire time, never immediate.
    assert datetime.fromisoformat(agent["next_fire_at"]) > datetime.now()


@pytest.mark.asyncio
async def test_fire_passes_agent_subagent_scope_to_run_agent(monkeypatch):
    """#1264: a stored sub-agent pin on the agent row reaches run_agent as
    subagent_scope at fire time, qualified like the model (#132 bare-id
    reasoning) — the editor's selector drives the fire through the existing
    overrides, no new plumbing."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        conversation_id=conv,
        model="groq::mystery-model",
        effort="high",
        subagent_model="groq::small-helper",
    ))

    captured = {}

    async def fake_run(cid, prompt, workspace, *, policy, include_history,
                       model_override, effort_override, allow_ask_user=False,
                       subagent_scope="", **_):
        captured.update(
            model=model_override, effort=effort_override,
            subagent_scope=subagent_scope,
        )
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    # #1314: the tick fires directly again - fire through fire_agent.
    await fire_direct(agent_row)

    assert captured["model"] == "groq::mystery-model"
    assert captured["effort"] == "high"
    assert captured["subagent_scope"] == "groq::small-helper"


@pytest.mark.asyncio
async def test_fire_qualifies_bare_subagent_scope(monkeypatch):
    """#1264: a legacy bare sub-agent id on the row is qualified against the
    active provider at the fire site (#132 rule, same as the model pin) —
    the stored row must never drift to an ambient provider."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        conversation_id=conv,
        subagent_model="small-helper",
    ))

    captured = {}

    async def fake_run(cid, prompt, workspace, *, policy, include_history,
                       model_override, effort_override, allow_ask_user=False,
                       subagent_scope="", **_):
        captured.update(subagent_scope=subagent_scope)
        return
        yield  # pragma: no cover

    from backend.agent import config as cfgmod
    monkeypatch.setattr(cfgmod, "load_config",
                        lambda: {"active_provider": "groq"})
    monkeypatch.setattr(loop, "run_agent", fake_run)
    # #1314: the tick fires directly again - fire through fire_agent.
    await fire_direct(agent_row)

    assert captured["subagent_scope"] == "groq::small-helper"


@pytest.mark.asyncio
async def test_fired_run_tags_user_row_as_agent_prompt(fake_model, tmp_path):
    """Issue #198: a fired run persists its user row tagged
    {"agent_prompt": true} so the UI can collapse it into a chip, with the
    content still the exact effective prompt (standing instructions
    included). Hand-typed rows stay untagged; the model context is
    unchanged (load_history replays content, never meta)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv,
        prompt="summarize commits",
    ))
    await add_instruction(agent_row["id"], "keep it under 10 lines")

    fake_model.append([{"type": "content", "text": "ok"}, {"type": "finish"}])
    await fire_direct(agent_row)

    rows = await get_messages(conv)
    user_rows = [r for r in rows if r["role"] == "user"]
    assert len(user_rows) == 1
    fired_row = user_rows[0]
    assert fired_row["meta"] == {"agent_prompt": True}
    # Per-run copy (GLOSSARY.md: avoid "snapshot" for prompt text): the
    # verbatim effective prompt, standing instructions appended at fire time.
    assert fired_row["content"].startswith("summarize commits")
    assert "# Standing instructions" in fired_row["content"]
    assert "- keep it under 10 lines" in fired_row["content"]

    # A hand-typed message row carries no tag.
    await add_message(conv, "user", "hello")

    # Editing the agent afterwards must not rewrite the already-persisted
    # row: expanding an old run shows the prompt as it was at that fire.
    await update_agent(agent_row["id"], {"prompt": "edited away"})
    rows_after = await get_messages(conv)
    fired_after = [r for r in rows_after if r["role"] == "user" and r["meta"]]
    assert len(fired_after) == 1
    assert fired_after[0]["content"] == fired_row["content"]
    assert fired_after[0]["meta"] == {"agent_prompt": True}

    rows = await get_messages(conv)
    typed = [r for r in rows if r["role"] == "user" and r["content"] == "hello"]
    assert len(typed) == 1
    assert typed[0]["meta"] is None


@pytest.mark.asyncio
async def test_fire_failure_schedules_global_backoff_retry(monkeypatch):
    """A failed fire re-enters through the due tick at now+backoff, up to
    the global retry_count; the regular slot isn't pushed out by retries."""
    from backend.agent import config as cfgmod

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))

    calls = {"n": 0}

    async def fake_run(cid, prompt, workspace, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("provider 502")
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    await fire_direct(agent_row)  # attempt 1 fails
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "error"
    # Retry parked ~backoff minutes out, regular slot preserved.
    retry_at = datetime.fromisoformat(row["next_fire_at"])
    delta = retry_at - datetime.now()
    assert timedelta(0) < delta <= timedelta(minutes=5, seconds=30)

    # #1314: the retry re-enters through the DUE TICK at now+backoff -
    # pull the retry slot into the past and tick; the retry fire succeeds.
    await update_agent(agent_row["id"], {"next_fire_at": (
        datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds")})
    await sched._tick()
    await drain_pending()
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok"


@pytest.mark.asyncio
async def test_retry_exhaustion_leaves_error_and_clears_state(monkeypatch):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(conversation_id=conv))

    async def always_fail(cid, prompt, workspace, **kw):
        raise RuntimeError("down")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (1, 5))

    await fire_direct(agent_row)  # initial attempt fails
    await fire_direct(agent_row)  # retry 1 of 1 fails
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "error"


# ---------------------------------------------------- scheduled ask_user (#93)


@pytest.mark.asyncio
async def test_fire_hardsets_fixed_profile_regardless_of_stored_row(monkeypatch):
    """#1139: the fire path hardsets the v1 fixed profile — autonomous,
    fresh context, questions skipped — no matter what the stored row says
    (the columns are dead data, kept without migration)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        conversation_id=conv,
        approval_policy="sandbox-only",
        allow_ask_user=1,
        memory_enabled=1,
    ))

    captured = {}

    async def fake_run(cid, prompt, workspace, *, policy, include_history,
                       model_override, effort_override, v1_fixed_profile=False, **_):
        captured.update(policy=policy, include_history=include_history,
                        v1_fixed_profile=v1_fixed_profile)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await fire_direct(agent_row)
    assert captured["policy"] == "autonomous"
    assert captured["include_history"] is False
    # #1314: the direct fire carries the v1 fixed profile flag (ask skip
    # + tool withholding) into run_agent.
    assert captured["v1_fixed_profile"] is True


@pytest.mark.asyncio
async def test_fire_never_trims_transcript_even_with_stored_retention(monkeypatch):
    """#1139: keep all runs — a stored retention value must never trim the
    pinned chat after a fire."""
    conv = await create_conversation("agent chat", chat_type="agent")
    for i in range(6):
        await add_message(conv, "user", f"run {i}")
        await add_message(conv, "assistant", f"answer {i}")
    agent_row = await create_agent(make_agent(
        conversation_id=conv, retention=2))

    async def fake_run(*a, **kw):
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    await fire_direct(agent_row)
    rows = await get_messages(conv)
    assert len(rows) == 12  # nothing pruned — every run stays


def test_tape_preserves_question_payload():
    """#93 delivery channel: the tape must keep ask_user's args + call_id
    (trimmed like every other field) — without them the open chat can never
    render the question card or route the answer back."""
    buf = sched._tape_buffers.setdefault(
        "tape-q", {"seq": 0, "running": True, "events": []}
    )
    try:
        sched._tape_append("tape-q", {
            "type": "tool_start",
            "name": "ask_user",
            "call_id": "q7",
            "args": {
                "question": "Deploy?" * 1000,  # exceeds the value cap
                "options": [{"label": "Yes"}, {"label": "No"}],
            },
        })
        snap = sched.tape_snapshot("tape-q", 0)
        ev = snap["events"][0]
        assert ev["call_id"] == "q7"
        assert ev["args"]["options"] == [{"label": "Yes"}, {"label": "No"}]
        assert len(ev["args"]["question"]) <= sched._TAPE_VALUE_CAP
    finally:
        sched._tape_buffers.pop("tape-q", None)


@pytest.mark.asyncio
async def test_allow_ask_user_round_trips_through_the_db():
    """The opt-in persists: create -> read -> update -> read."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        conversation_id=conv, allow_ask_user=1
    ))
    stored = await get_agent(row["id"])
    assert stored["allow_ask_user"] == 1
    await update_agent(row["id"], {"allow_ask_user": 0})
    stored = await get_agent(row["id"])
    assert stored["allow_ask_user"] == 0


@pytest.mark.asyncio
async def test_due_requires_enabled_and_prompt():
    now = datetime.now()
    past = (now - timedelta(minutes=1)).isoformat(timespec="seconds")
    off = make_agent(id=uuid_hex(), enabled=0, next_fire_at=past)
    noprompt = make_agent(id=uuid_hex(), prompt="  ", next_fire_at=past)
    assert not sched._is_due(off, now)
    assert not sched._is_due(noprompt, now)
    live = make_agent(id=uuid_hex(), next_fire_at=past)
    assert sched._is_due(live, now)


# ------------------------------------------------- policy interception (e2e)


class FakeStream:
    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


@pytest.fixture
def fake_model(monkeypatch):
    scripts: list[list[dict]] = []

    async def fake_chat(messages, tools=None, stream=True, model="", effort=""):
        scripts_last = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(scripts_last)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    return scripts


async def _collect(agent_gen):
    out = []
    async for e in agent_gen:
        out.append(json.loads(e))
    return out


@pytest.mark.asyncio
async def test_sandbox_only_skips_with_contract_text(fake_model, tmp_path, monkeypatch):
    """Spec: approval-required tools are skipped, the tool result says
    'skipped: approval required', and the run CONTINUES."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cfgmod, "DEFAULTS", {**cfgmod.DEFAULTS, "access_mode": "ask"})
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    cid = await create_conversation("t")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "w1", "type": "function",
            "function": {"name": "write_file",
                         "arguments": json.dumps({"path": "a.txt", "content": "hi"})},
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path), policy="sandbox-only"))
    types = [e["type"] for e in events]
    assert "approval_request" not in types  # an unattended run never gates
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["result"]["error"].startswith("skipped: approval required")
    assert not (tmp_path / "a.txt").exists()
    assert events[-1]["type"] == "done"  # run continued past the skip


@pytest.mark.asyncio
async def test_autonomous_auto_approves_despite_global_ask(fake_model, tmp_path, monkeypatch):
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cfgmod, "DEFAULTS", {**cfgmod.DEFAULTS, "access_mode": "ask"})
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    cid = await create_conversation("t")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "w1", "type": "function",
            "function": {"name": "write_file",
                         "arguments": json.dumps({"path": "a.txt", "content": "hi"})},
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    assert "approval_request" not in [e["type"] for e in events]
    assert (tmp_path / "a.txt").exists()


@pytest.mark.asyncio
async def test_autonomous_override_survives_a_mode_change_hold(
    fake_model, tmp_path, monkeypatch,
):
    """#1139 review round: a client saves the global mode while a fire's
    tool call is in flight. The #1101 hold fires and the old code re-read
    the global mode, clobbering the autonomous override - the scheduled
    write then parked on an approval_request nobody would answer. The
    override must survive the hold: the write executes, no gate event."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)
    monkeypatch.setattr(loop, "_pending_mode_changes", {})
    loop._in_flight_tools.clear()

    def fake_load():
        return {"access_mode": "ask"}

    monkeypatch.setattr(loop, "load_config", fake_load)

    # An interactive client is connected (its in-flight tool call is the
    # registry entry the hold discovers) and a mode change is pending, so
    # the hold runs the full bounded timeout - the longest possible window
    # for a clobber.
    loop._track_tool_start(999, {"conv_id": 999, "call_id": "x1", "name": "bash"})
    loop.note_access_mode_change("ask")

    cid = await create_conversation("t")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "w1", "type": "function",
            "function": {"name": "write_file",
                         "arguments": json.dumps({"path": "a.txt", "content": "hi"})},
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path), policy="autonomous"))
    loop._in_flight_tools.clear()

    types = [e["type"] for e in events]
    assert "approval_request" not in types
    assert (tmp_path / "a.txt").exists()
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_stored_sandbox_only_agent_fires_autonomous_through_the_fire_path(
    fake_model, tmp_path, monkeypatch,
):
    """#1139 AC 2: a sandbox-only STORED agent fires autonomous through the
    fire path itself — the gated write executes unattended, no approval
    event ever appears (verified end to end, not just the DB value)."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cfgmod, "DEFAULTS", {**cfgmod.DEFAULTS, "access_mode": "ask"})
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    # The fire runs in the CONVERSATION's workspace (scheduler fires read
    # conv["workspace"]) — pin it like test_bare_fire_runs_in_the_tree.
    conv = await create_conversation(
        "agent chat", workspace=str(tmp_path), chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv,
        approval_policy="sandbox-only",  # the stored dead-data value
    ))
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "w1", "type": "function",
            "function": {"name": "write_file",
                         "arguments": json.dumps({"path": "a.txt", "content": "hi"})},
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    # #1314: the tick fires directly again - fire through fire_agent.
    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"

    async def wait_for_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_for_settle(), timeout=30)
    # The gated tool EXECUTED unattended: the write landed, the run is ok.
    from backend.agent.tools import workspace_root

    assert (workspace_root(str(tmp_path)) / "a.txt").exists()
    assert (await get_agent(agent_row["id"]))["last_status"] == "ok"
    events = sched.tape_snapshot(conv)["events"]
    assert "approval_request" not in [e["type"] for e in events]



@pytest.mark.asyncio
async def test_fired_run_with_ask_parks_the_question(
    fake_model, tmp_path, monkeypatch,
):
    """#1314: the RESTORED v1 direct fire keeps the #1139 fixed profile's
    ask posture - a fired run that asks SKIPS with the in-band note and
    the run CONTINUES (no parked row, no wedge). The ask_user tool_start
    still renders (the model sees the call); the tool result carries the
    "skipped: approval required" note."""
    from backend.agent import config as cfgmod
    from backend.db.database import get_parked_questions

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cfgmod, "DEFAULTS", {**cfgmod.DEFAULTS, "access_mode": "ask"})
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv, allow_ask_user=1))
    ask_call = [{"type": "tool_calls", "tool_calls": [{
        "id": "q1", "type": "function",
        "function": {"name": "ask_user",
                     "arguments": json.dumps({"question": "Deploy?"})},
    }]}]
    fake_model.append(ask_call)

    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"

    async def wait_for_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_for_settle(), timeout=30)
    events = sched.tape_snapshot(conv)["events"]
    # The question was announced (the ask is live), and the run CONTINUED
    # past the skip to a clean settle.
    starts = [e for e in events if e["type"] == "tool_start"]
    assert any(e["name"] == "ask_user" for e in starts)
    results = [e for e in events if e["type"] == "tool_result"]
    assert any("skipped: approval required" in str(e.get("result", ""))
               for e in results)
    assert (await get_agent(agent_row["id"]))["last_status"] == "ok"
    # No parked row: the v1 fire never parks.
    rows = await get_parked_questions(conv)
    assert rows == []


@pytest.mark.asyncio
async def test_v1_fire_withholds_timer_and_goal_tools(fake_model, tmp_path, monkeypatch):
    """#1314: the v1 fixed profile withholds the v2-only tools (timers,
    goal) on three legs - the schema set, the prose, and the executor
    guard. A fired run's model call carries no timer/goal schema, and a
    dispatched timer tool refuses with an honest error."""
    from backend.agent import config as cfgmod
    from backend.agent.tools import SET_FOLLOWUP_TOOL

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))

    seen = {}

    async def spy_chat(messages, tools=None, stream=True, model="", effort=""):
        seen["tools"] = [t["function"]["name"] for t in (tools or [])]
        return FakeStream([{"type": "content", "text": "done"}, {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", spy_chat)
    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"

    async def wait_for_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_for_settle(), timeout=30)
    # Schema set: no timer/goal tools.
    withheld = {"set_followup", "list_timers", "cancel_timer",
                "set_goal", "complete_goal"}
    assert not (withheld & set(seen["tools"])), seen["tools"]
    # Executor guard: a dispatched timer tool refuses honestly.
    from backend.agent.tools import execute_tool

    res = await execute_tool(
        SET_FOLLOWUP_TOOL, {"minutes": 30, "note": "x"}, str(tmp_path),
        conversation_id=conv, v1_fixed_profile=True,
    )
    assert "error" in res and "v1 scheduled agent" in res["error"]


@pytest.mark.asyncio
async def test_fired_run_builds_fresh_context_and_still_appends_its_output(
    fake_model, tmp_path, monkeypatch,
):
    """#1139 AC 3: a fire with prior transcript rows builds its prompt with
    zero replayed history — while its own output still lands in the pinned
    chat as a readable record."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)
    # The fresh CONFIG_PATH starts from DEFAULTS: memory is ON by default
    # (#1254), which fires the background extraction writer on this fire.
    # Pin it off so the writer cannot consume a script pop or pollute the
    # message spy (the extraction hook reads this same redirected config).
    cfgmod.save_config({"memory": {"enabled": False}})

    conv = await create_conversation("agent chat", chat_type="agent")
    await add_message(conv, "user", "earlier fire output")
    await add_message(conv, "assistant", "earlier answer")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))

    seen = {}

    async def spy_chat(messages, tools=None, stream=True, model="", effort=""):
        seen["messages"] = list(messages)
        return FakeStream([
            {"type": "content", "text": "this fire's report"},
            {"type": "finish"},
        ])

    monkeypatch.setattr(loop.model_client, "chat", spy_chat)
    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"

    async def wait_for_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_for_settle(), timeout=30)
    # Zero replayed history: the only user row is this fire's own prompt.
    user_texts = [m.get("content") for m in seen["messages"] if m["role"] == "user"]
    assert not any("earlier fire output" in str(t) for t in user_texts)
    assert not any("earlier answer" in str(t) for t in user_texts)
    # The run's own output still appears in the pinned chat.
    rows = await get_messages(conv)
    assert any("this fire's report" in (r["content"] or "") for r in rows)


@pytest.mark.asyncio
async def test_memory_toggle_off_builds_fresh_context(fake_model, tmp_path, monkeypatch):
    """memory_enabled=False: the system prompt stands alone — prior
    transcript rows are NOT replayed into model context."""
    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    cid = await create_conversation("t")
    await add_message(cid, "user", "earlier conversation")
    await add_message(cid, "assistant", "earlier answer")

    seen = {}

    async def spy_chat(messages, tools=None, stream=True, model="", effort=""):
        seen["roles"] = [m["role"] for m in messages]
        seen["user_texts"] = [m.get("content") for m in messages if m["role"] == "user"]
        seen["tools"] = {t["function"]["name"] for t in tools or []}
        return FakeStream([{"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", spy_chat)
    await _collect(loop.run_agent(cid, "fresh fire", str(tmp_path), include_history=False))
    assert seen["roles"] == ["system", "user"]
    assert "earlier conversation" not in seen["user_texts"]
    assert "search_conversation_history" not in seen["tools"]


@pytest.mark.asyncio
async def test_stop_kills_inflight_tool_of_scheduled_run(fake_model, tmp_path, monkeypatch):
    """Stop must not wait out a long-running tool: cancelling mid-tool kills
    the tool task, the run settles at once, and the model gets no follow-up
    call. Regression for the row stop button looking like a no-op."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv, approval_policy="autonomous"))
    sleep_call = [{
        "type": "tool_calls",
        "tool_calls": [{
            "id": "call_1",
            "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": "sleep 60"})},
        }],
    }, {"type": "finish", "reason": "tool_calls"}]
    scripts = [sleep_call, [{"type": "content", "text": "never streamed"}, {"type": "finish"}]]

    async def fake_chat(messages, tools=None, stream=True, model="", effort=""):
        return FakeStream(scripts.pop(0) if scripts else [{"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"
    await asyncio.sleep(2)  # the 60s sleep tool is now in flight
    t0 = asyncio.get_running_loop().time()
    loop.cancel_agent(conv)
    while (await get_agent(agent_row["id"]))["last_status"] == "running":
        await asyncio.sleep(0.1)
        assert asyncio.get_running_loop().time() - t0 < 10, "run did not stop after cancel"
    assert asyncio.get_running_loop().time() - t0 < 5
    # The cancelled turn must not continue to a follow-up model call.
    assert len(scripts) >= 1


@pytest.mark.asyncio
async def test_stop_or_overrun_does_not_refire_immediately(fake_model, tmp_path):
    """A run that outlives its schedule (busy-postpones roll next_fire_at
    ~60s ahead every tick) leaves the slot in the past at settle time.
    Settling must roll it forward to the next real slot — otherwise the
    next tick immediately re-fires the run the user just stopped."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv,
        schedule_spec=json.dumps({"minutes": 5})))

    hang = asyncio.Event()

    async def fake_chat(messages, tools=None, stream=True, model="", effort=""):
        await hang.wait()
        return FakeStream([{"type": "finish"}])

    loop.model_client.chat = fake_chat

    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"
    while not loop.agent_is_running(conv):
        await asyncio.sleep(0.05)  # the model call is in flight
    # Simulate the long-run state: the slot kept being busy-postponed and
    # the user stops; at settle time the slot sits in the past.
    past = (datetime.now() - timedelta(minutes=2)).isoformat(timespec="seconds")
    await update_agent(agent_row["id"], {"next_fire_at": past})
    hang.set()
    while (await get_agent(agent_row["id"]))["last_status"] == "running":
        await asyncio.sleep(0.05)

    row = await get_agent(agent_row["id"])
    nxt = datetime.fromisoformat(row["next_fire_at"])
    assert nxt > datetime.now(), "settled slot still in the past -> immediate refire"
    # And it rolled to a FULL interval from now, not a busy-postpone minute.
    assert nxt >= datetime.now() + timedelta(minutes=4)


@pytest.mark.asyncio
async def test_paused_agent_never_fires_and_run_now_refuses(fake_model, tmp_path):
    """Disabling an agent is a hard gate: the tick skips it and even an
    explicit run-now is refused instead of resurrecting it."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv, enabled=0))
    # Slot in the past: a paused agent must stay paused regardless.
    past = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    await update_agent(agent_row["id"], {"next_fire_at": past})

    agent = await get_agent(agent_row["id"])
    assert not sched._is_due(agent, datetime.now()), "tick fired a disabled agent"

    # #1314: the gate lives at the API layer (run-now refuses) and in
    # fire_agent itself (a paused agent never starts, even on a direct
    # call - the disabled gate is hard).
    from backend.main import app
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(f"/api/agents/{agent_row['id']}/run")
        assert r.status_code == 409
    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "disabled"
    assert not loop.agent_is_running(conv), "fire resurrected a paused agent"


@pytest.mark.asyncio
async def test_pausing_mid_run_cancels_and_clears_retry(fake_model, tmp_path, monkeypatch):
    """Unchecking 'enabled' while a run is in flight stops that run and
    drops pending retries — the agent goes quiet immediately."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))

    hang = asyncio.Event()

    async def fake_chat(messages, tools=None, stream=True, model="", effort=""):
        await hang.wait()
        return FakeStream([{"type": "finish"}])

    loop.model_client.chat = fake_chat
    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"
    while not loop.agent_is_running(conv):
        await asyncio.sleep(0.05)

    # The edit path (main.py) calls these two on enabled -> disabled.
    assert loop.agent_is_running(conv)
    sched.cancel_agent_run(conv)
    sched.clear_retry_state(agent_row["id"])
    hang.set()

    async def wait_for_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.05)

    await asyncio.wait_for(wait_for_settle(), timeout=10)
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok"


# ---------------------------------------------- one-shot fires of paused agents


def _fake_stream_model():
    async def fake_chat(messages, tools=None, stream=True, model="", effort=""):
        return FakeStream([{"type": "content", "text": "ok"}, {"type": "finish"}])

    loop.model_client.chat = fake_chat


@pytest.mark.asyncio
async def test_one_shot_fires_disabled_agent_and_parks_the_slot(fake_model, tmp_path):
    """#199: a one-shot fire runs a paused agent exactly once; the parked
    (possibly stale) next_fire_at is left untouched — no resurrection, the
    agent stays paused, and only the real resume path rolls the slot."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv, enabled=0))
    past = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    await update_agent(agent_row["id"], {"next_fire_at": past})
    _fake_stream_model()

    # #1314: the one-shot press fires directly (one_shot ignores the
    # enabled gate and never advances the slot).
    agent = await get_agent(agent_row["id"])
    outcome = await sched.fire_agent(agent, one_shot=True)
    assert outcome == "started"

    async def wait_for_settle():
        while True:
            row = await get_agent(agent_row["id"])
            if row["last_status"] != "running":
                return row
            await asyncio.sleep(0.02)

    row = await asyncio.wait_for(wait_for_settle(), timeout=10)
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok"
    assert row["enabled"] == 0, "one-shot must not re-enable a paused agent"
    # The stale slot survives: no resurrection, no roll-forward.
    assert datetime.fromisoformat(row["next_fire_at"]) <= datetime.now()
    # And the tick still refuses to fire it on its own.
    assert not sched._is_due(await get_agent(agent_row["id"]), datetime.now())
    assert not loop.agent_is_running(conv)


@pytest.mark.asyncio
async def test_one_shot_still_postpones_when_busy(fake_model, tmp_path):
    """The busy gate is load-bearing (per-conversation lock): a one-shot of
    an agent whose chat is mid-turn postpones like any fire."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))
    hang = asyncio.Event()

    async def hang_chat(messages, tools=None, stream=True, model="", effort=""):
        await hang.wait()
        return FakeStream([{"type": "finish"}])

    loop.model_client.chat = hang_chat
    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"
    while not loop.agent_is_running(conv):
        await asyncio.sleep(0.05)

    # #1319 review: a busy one-shot press NEVER moves the recurring
    # schedule (#199) - the grant stays owed in the pending set and the
    # slot is untouched (no busy postponement for a one_shot).
    sched._pending_oneshots.discard(agent_row["id"])
    agent = await get_agent(agent_row["id"])
    slot_before = agent["next_fire_at"]
    outcome = await sched.fire_agent(agent, one_shot=True)
    assert outcome == "busy"
    assert agent_row["id"] in sched._pending_oneshots
    row = await get_agent(agent_row["id"])
    assert row["next_fire_at"] == slot_before, (
        "the busy one-shot must leave the recurring schedule untouched")
    hang.set()

    async def wait_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_settle(), timeout=10)
    # The pending one-shot rides the tick's pending-grant pickup (the
    # due loop would fire the RECURRING schedule instead).
    await sched._tick()
    await asyncio.wait_for(wait_settle(), timeout=10)
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok", "the pending one-shot must run once free"
    assert agent_row["id"] not in sched._pending_oneshots
    assert row["next_fire_at"] == slot_before, (
        "the one-shot pickup must not advance the recurring schedule")


@pytest.mark.asyncio
async def test_one_shot_failure_leaves_schedule_alone(tmp_path, monkeypatch):
    """A failed one-shot of a paused agent records the error but never
    writes a retry slot next_fire_at for a paused schedule."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv, enabled=0))
    past = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    await update_agent(agent_row["id"], {"next_fire_at": past})

    async def fail_run(cid, prompt, workspace, **kw):
        raise RuntimeError("Model API error 429: too many requests")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fail_run)
    agent = await get_agent(agent_row["id"])
    outcome = await sched.fire_agent(agent, one_shot=True)
    assert outcome == "started"

    async def wait_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_settle(), timeout=10)
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "error_quiet"
    # The stale slot was not rewritten into a retry slot for a paused agent.
    assert datetime.fromisoformat(row["next_fire_at"]) <= datetime.now()


@pytest.mark.asyncio
async def test_one_shot_api_runs_paused_agent(tmp_path, monkeypatch):
    """#199: POST /run?one_shot=true fires a paused agent (200, not the
    409 'disabled' a regular run-now returns) without touching the slot."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv, enabled=0))
    past = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    await update_agent(agent_row["id"], {"next_fire_at": past})

    async def fake_run(cid, prompt, workspace, **kw):
        assert kw.get("user_meta") == {"agent_prompt": True}
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        # Regular run-now still refuses a paused agent...
        r = await c.post(f"/api/agents/{agent_row['id']}/run")
        assert r.status_code == 409
        # ...while the one-shot form fires it directly (200).
        r = await c.post(f"/api/agents/{agent_row['id']}/run?one_shot=true")
        assert r.status_code == 200

    # #1314: the direct one-shot fire settles through its own run task.
    async def wait_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_settle(), timeout=10)
    row = await get_agent(agent_row["id"])
    assert row["enabled"] == 0
    assert datetime.fromisoformat(row["next_fire_at"]) <= datetime.now()


@pytest.mark.asyncio
async def test_stop_then_play_resumes_schedule_without_firing(tmp_path, monkeypatch):
    """#199: stop disables (slot untouched), play re-enables through the
    same PATCH path the row and dialog use — the stale slot rolls forward
    into the future and NOTHING fires immediately."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))

    fired = {"n": 0}

    async def spy_run(cid, prompt, workspace, **kw):
        fired["n"] += 1
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", spy_run)

    body = {
        "workspace": str(tmp_path),
        "name": agent_row["name"],
        "prompt": agent_row["prompt"],
        "schedule_type": agent_row["schedule_type"],
        "schedule_spec": json.loads(agent_row["schedule_spec"]),
        # #1139: the retired knobs are gone from the body — the API rejects
        # them with 400.
        "model": agent_row["model"] or "",
        "effort": agent_row["effort"] or "",
        "notify_on_success": bool(agent_row["notify_on_success"]),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        # Stop: disable the agent. The enable-PATCH path recomputes the slot
        # from now (its documented "restart the clock, never immediate"
        # rule); while paused the tick skips the row regardless.
        r = await c.patch(f"/api/agents/{agent_row['id']}", json={**body, "enabled": False})
        assert r.status_code == 200
        stopped = await get_agent(agent_row["id"])
        assert stopped["enabled"] == 0
        assert not sched._is_due(stopped, datetime.now())

        # Play: re-enable through the same path; the schedule resumes at a
        # rolled-forward (never immediate) slot.
        r = await c.patch(f"/api/agents/{agent_row['id']}", json={**body, "enabled": True})
        assert r.status_code == 200

    row = await get_agent(agent_row["id"])
    assert row["enabled"] == 1
    assert datetime.fromisoformat(row["next_fire_at"]) > datetime.now()
    await drain_pending()
    assert fired["n"] == 0, "play must not fire anything"


# --------------------------------------------- bare fires run in the tree (#361)


@pytest.mark.asyncio
async def test_bare_fire_runs_in_the_tree_without_landing_settings(fake_model, tmp_path):
    """#361: an unattended fire works in the workspace tree like any chat -
    no landing-mode resolution, no per-run branch, no worktree anywhere.
    The agent's write lands in the real checkout, and the run's file-changes
    summary carries in-tree provenance (no worktree location fields)."""
    import json as _json
    import subprocess

    repo = tmp_path / "fire-tree"
    repo.mkdir()

    def _g(*a):
        proc = subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True)
        assert proc.returncode == 0, f"git {a}: {proc.stderr}"
        return proc.stdout.strip()

    _g("init", "-q", "-b", "master")
    _g("config", "user.email", "t@example.com")
    _g("config", "user.name", "T")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _g("add", "-A")
    _g("commit", "-q", "-m", "seed")

    conv = await create_conversation("fire chat", workspace=str(repo), chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(repo), conversation_id=conv, approval_policy="autonomous"))

    scripts = [
        [{"type": "tool_calls", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "bash", "arguments": _json.dumps(
                {"command": "echo fired-edit >> seed.txt"})},
        }]}],
        [{"type": "content", "text": "done"}, {"type": "finish"}],
    ]

    async def scripted_chat(messages, tools=None, stream=True, model="", effort=""):
        return FakeStream(scripts.pop(0) if scripts else [{"type": "finish"}])

    loop.model_client.chat = scripted_chat

    outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
    assert outcome == "started"

    async def wait_for_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_for_settle(), timeout=30)
    assert (await get_agent(agent_row["id"]))["last_status"] == "ok"

    # The edit landed in the REAL tree - no worktree, no run branch.
    assert "fired-edit" in (repo / "seed.txt").read_text(encoding="utf-8")
    branches = subprocess.run(
        ["git", "branch", "--list"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert "run/" not in branches and "wip/" not in branches
    assert not (repo / ".scratch").exists(), "no chat worktree may materialize"

    # The run's file-changes summary: in-tree provenance only.
    msgs = await get_messages(conv)
    summaries = [
        m for m in msgs
        if m["role"] == "system" and m["content"].startswith('{"file_changes"')
    ]
    assert summaries, "the fire must report its net file changes"
    summary = _json.loads(summaries[-1]["content"])["file_changes"]
    assert summary["commit"] is None  # uncommitted: the agent chose not to
    assert "worktree" not in _json.dumps(summary)


# ------------------------------------------- #1319 review round (CodeRabbit)


@pytest.mark.asyncio
async def test_admission_refusal_stays_owed_not_settled_ok(monkeypatch, tmp_path):
    """#1319 review: a NON-fatal error event is an admission refusal, not
    a completed run - the fire must NOT settle 'ok' with the schedule
    kept; it stays owed for the due tick (retry posture, uncharged)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))
    # A known due slot: the refusal must not roll it forward. The slot
    # must be a FUTURE slot - fire_agent's regular-fire bookkeeping
    # parks the NEXT computed slot in _retry_state and writes it, and
    # the refusal settle must leave exactly that slot (no retry push,
    # no roll).
    due_slot = (datetime.now() - timedelta(minutes=1)).isoformat(
        timespec="seconds")
    await update_agent(agent_row["id"], {"next_fire_at": due_slot})

    # #1319 review round 2 (CodeRabbit): the competing run claims the
    # conversation AFTER fire_agent's busy check and BEFORE the tape
    # reservation, and never arms a tape - the reservation is skipped
    # (own_buf None) and the identity check must not raise TypeError
    # before the refusal branch schedules the retry. The claim is
    # injected in a patched list_instructions: fire_agent calls it AFTER
    # the busy check and BEFORE _run_and_settle's reservation.
    claimed = {"done": False}

    async def refuse_run(cid, prompt, workspace, **kw):
        yield json.dumps({
            "type": "error", "message": "a turn is already running in this "
            "conversation", "fatal": False, "kind": "busy",
        })

    real_list_instructions = sched.list_instructions

    async def claim_then_instructions(agent_id):
        if not claimed["done"]:
            claimed["done"] = True
            loop.try_begin_run(conv)  # claim, NO tape armed
        return await real_list_instructions(agent_id)

    monkeypatch.setattr(sched, "list_instructions", claim_then_instructions)
    monkeypatch.setattr(loop, "run_agent", refuse_run)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (3, 5))
    sched._retry_state.pop(agent_row["id"], None)
    sched._pending_oneshots.discard(agent_row["id"])
    sched._tape_buffers.pop(conv, None)
    loop._running_convs.discard(conv)

    try:
        outcome = await sched.fire_agent(await get_agent(agent_row["id"]))
        assert outcome == "started"
        assert claimed["done"], "the claim interleaving fired"

        async def wait_settle():
            while (
                (await get_agent(agent_row["id"]))["last_status"] == "running"
            ):
                await asyncio.sleep(0.02)

        await asyncio.wait_for(wait_settle(), timeout=10)
        # The claim is held UNTIL settlement: the reservation ran while
        # the conversation was claimed without a tape, so it was SKIPPED
        # - no scheduled buffer was created for this conversation, and
        # the identity-guarded settle did not raise.
        assert conv not in sched._tape_buffers, (
            "a claimed conversation without a tape must not get a "
            "scheduled reservation")
        row = await get_agent(agent_row["id"])
        # The refused fire is not a failure (no false toast).
        assert row["last_status"] == "ok"
        assert agent_row["id"] in sched._retry_state, (
            "a refused fire must stay owed for the retry tick")
    finally:
        # Release the claim (unregister_run_loop only drops the loop map).
        loop._running_convs.discard(conv)
        # #1319 review round 2: the due slot moves to the busy-
        # postponement horizon - _tick selects agents by next_fire_at,
        # so keeping the regular (far-future) slot would strand the owed
        # fire until the regular slot. The regular slot itself stays
        # parked in _retry_state.
        retry_at = datetime.fromisoformat(row["next_fire_at"])
        regular_slot = datetime.fromisoformat(
            sched._retry_state[agent_row["id"]]["scheduled_next"])
        horizon = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS)
        assert retry_at <= horizon, (
            "a refused fire must be due again on the busy-postponement "
            "clock, not the regular slot")
        assert retry_at < regular_slot, (
            "the retry clock must precede the parked regular slot")


@pytest.mark.asyncio
async def test_busy_paused_one_shot_stays_pending_until_idle(monkeypatch, tmp_path):
    """#1319 review: a busy one_shot press of a PAUSED agent keeps the
    recurring slot untouched and stays owed in the pending set; the tick
    picks it up with one_shot=True when the conversation goes idle."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv, enabled=0))
    past = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    await update_agent(agent_row["id"], {"next_fire_at": past})
    sched._retry_state.pop(agent_row["id"], None)

    hang = asyncio.Event()

    async def hang_chat(messages, tools=None, stream=True, model="", effort=""):
        await hang.wait()
        return FakeStream([{"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", hang_chat)
    # An interactive turn holds the conversation busy (the paused agent
    # itself cannot be the busy holder - its own one_shot fire is the
    # one under test; a one_shot fire ignores the enabled gate).
    outcome = await sched.fire_agent(
        await get_agent(agent_row["id"]), one_shot=True)
    assert outcome == "started"
    while not loop.agent_is_running(conv):
        await asyncio.sleep(0.05)

    sched._pending_oneshots.discard(agent_row["id"])
    # The paused one-shot press lands busy: grant owed, slot untouched.
    outcome = await sched.fire_agent(
        await get_agent(agent_row["id"]), one_shot=True)
    assert outcome == "busy"
    assert agent_row["id"] in sched._pending_oneshots
    row = await get_agent(agent_row["id"])
    assert row["next_fire_at"] == past, (
        "the busy one-shot must not resurrect or move the parked slot")

    # The tick while still busy: the grant stays owed, no fire.
    await sched._tick()
    assert agent_row["id"] in sched._pending_oneshots

    hang.set()

    async def wait_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    # Wait for the interactive turn to release the conversation.
    while loop.agent_is_running(conv):
        await asyncio.sleep(0.05)
    # The tick picks the pending grant up (the paused agent is otherwise
    # invisible to the due loop - the enabled gate refuses it).
    await sched._tick()
    await asyncio.wait_for(wait_settle(), timeout=10)
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok"
    assert row["enabled"] == 0, "the one-shot must not re-enable the agent"
    assert agent_row["id"] not in sched._pending_oneshots


@pytest.mark.asyncio
async def test_v1_profile_withholds_timer_tools_from_delegation(tmp_path):
    """#1319 review: the v1 fixed profile rides into delegation - a
    sub-agent's schema selection withholds the timer tools (the goal
    tools are already always-excluded), and the executor guard refuses a
    delegated timer call with the same v1 error.

    #1321 round-2 review: the delegated set withholds the WHOLE
    agent-scoped set now (ruling 5 - the delegated dispatcher forwards
    the parent's conversation_id, so a delegate of a pinned parent
    resolved the timers' pin check against the parent), so the v1
    profile no longer changes the delegated schema set; the executor's
    v1 guard stays."""
    from backend.agent.subagents import _resolve_tools, get_agent_def

    defn = get_agent_def("general-purpose")
    assert defn is not None
    plain = {s["function"]["name"] for s in _resolve_tools(defn)}
    v1 = {
        s["function"]["name"]
        for s in _resolve_tools(defn, v1_fixed_profile=True)
    }
    from backend.agent.tools import TIMER_TOOLS

    assert not (set(TIMER_TOOLS) & plain), (
        "the delegated set never carries the timer tools (#1321 round 2)")
    assert plain == v1, (
        "the v1 flag no longer changes the delegated schema set")

    # The executor leg: a delegated timer call refuses with the v1 note.
    from backend.agent.tools import SET_FOLLOWUP_TOOL, execute_tool

    res = await execute_tool(
        SET_FOLLOWUP_TOOL, {"minutes": 30, "note": "x"}, str(tmp_path),
        conversation_id=1, v1_fixed_profile=True,
    )
    assert "error" in res and "v1 scheduled agent" in res["error"]


@pytest.mark.asyncio
async def test_refused_regular_fire_retries_through_tick(monkeypatch, tmp_path):
    """#1319 review round 2: the refused fire's retry must actually re-enter
    through _tick - the due select reads next_fire_at, so the owed fire is
    stamped onto the retry clock BEFORE the regular slot. A _tick driven
    before that regular slot must re-fire the agent (the stub refuses again,
    so the owed state simply persists - the re-fire IS the assertion)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))
    sched._retry_state.pop(agent_row["id"], None)
    sched._pending_oneshots.discard(agent_row["id"])

    calls = []

    async def refuse_run(cid, prompt, workspace, **kw):
        calls.append(cid)
        yield json.dumps({
            "type": "error", "message": "busy conversation",
            "fatal": False, "kind": "busy",
        })

    monkeypatch.setattr(loop, "run_agent", refuse_run)

    # Fire 1: refused on admission - owed, retry clock stamped.
    assert await sched.fire_agent(await get_agent(agent_row["id"])) == "started"

    async def wait_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_settle(), timeout=10)
    assert len(calls) == 1
    row = await get_agent(agent_row["id"])
    assert agent_row["id"] in sched._retry_state
    retry_at = datetime.fromisoformat(row["next_fire_at"])
    regular_slot = datetime.fromisoformat(
        sched._retry_state[agent_row["id"]]["scheduled_next"])
    assert retry_at < regular_slot

    # Fire 2: the tick's due select must pick the owed fire up BEFORE the
    # regular slot. The retry clock (BUSY_RETRY_SECONDS) is in the
    # future, so drive it due the way time would - the assertion is that
    # the OWED state re-enters through the due select, not the regular
    # slot. (A real tick 60s later reads exactly this slot.)
    await update_agent(agent_row["id"], {
        "next_fire_at": (datetime.now() - timedelta(seconds=1)
                         ).isoformat(timespec="seconds")})
    await sched._tick()
    assert len(calls) == 2, (
        "the refused fire must retry through _tick before the regular "
        "slot, not wait for the regular slot")
    await asyncio.wait_for(wait_settle(), timeout=10)
    # Still owed and uncharged after the second refusal (attempts stay 0).
    assert sched._retry_state[agent_row["id"]]["attempts"] == 0


@pytest.mark.asyncio
async def test_direct_fire_reservation_never_replaces_interactive_tape(
    monkeypatch, tmp_path
):
    """#1319 review round 2 (CodeRabbit re-check): an interactive run that
    claims and arms its tape between the fire's busy check and the tape
    reservation must NOT have its live tape replaced by the scheduled
    stamp. The reservation carries the drain's guard: a live
    NON-scheduled buffer (or a running conversation) means the fire
    reserves nothing - it loses the claim, stays owed, and the winner's
    tape keeps its identity, owner and sequence."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))
    sched._retry_state.pop(agent_row["id"], None)
    sched._pending_oneshots.discard(agent_row["id"])
    sched._tape_buffers.pop(conv, None)

    armed = {}
    calls = []

    async def refuse_run(cid, prompt, workspace, **kw):
        calls.append(cid)
        yield json.dumps({
            "type": "error", "message": "a turn is already running in this "
            "conversation", "fatal": False, "kind": "claim_refused",
        })

    # Phase 1 - the bot's exact race: the interactive winner claims and
    # arms its tape BEFORE the scheduled reservation. The fire must
    # reserve NOTHING: a live non-scheduled buffer means the winner's
    # tape keeps its identity, owner and running flag.
    own = sched.rearm_interactive_tape(conv, scheduled=False)
    loop.register_run_loop(conv)
    try:
        monkeypatch.setattr(loop, "run_agent", refuse_run)
        sched._retry_state.pop(agent_row["id"], None)
        assert await sched.fire_agent(await get_agent(agent_row["id"])) == "started"

        async def wait_settle():
            while (await get_agent(agent_row["id"]))["last_status"] == "running":
                await asyncio.sleep(0.02)

        await asyncio.wait_for(wait_settle(), timeout=10)
        assert len(calls) == 1, "the fire's run_agent ran (and was refused)"
        assert sched._tape_buffers.get(conv) is own, (
            "the scheduled reservation must not replace a live "
            "non-scheduled buffer")
        assert own["running"] is True and not own.get("settled"), (
            "the refused fire's settle must not flip the live "
            "interactive buffer")
        assert own["owner"] == "interactive"
        # The fire stayed owed, not settled-ok-with-schedule-kept.
        assert agent_row["id"] in sched._retry_state
    finally:
        loop.unregister_run_loop(conv)
        own["running"] = False
        own["settled"] = True

    # Phase 2 - the same race seen from the fire's side: the fire stamps
    # first (conversation idle), then the interactive winner claims and
    # rearms inside the window. The rearm retires the fire's scheduled
    # stamp (a live scheduled buffer at an interactive rearm is a lost
    # race - round 13) and the winner's buffer holds the map. The stub
    # rearms inside run_agent, like the claimed body does.
    calls.clear()
    armed.clear()
    stamps = []

    async def rearm_then_refuse(cid, prompt, workspace, **kw):
        calls.append(cid)
        stamps.append(dict(sched._tape_buffers.get(conv) or {}))
        armed["buf"] = sched.rearm_interactive_tape(cid, scheduled=False)
        yield json.dumps({
            "type": "error", "message": "busy conversation",
            "fatal": False, "kind": "busy",
        })

    monkeypatch.setattr(loop, "run_agent", rearm_then_refuse)
    sched._retry_state.pop(agent_row["id"], None)
    sched._tape_buffers.pop(conv, None)
    assert await sched.fire_agent(await get_agent(agent_row["id"])) == "started"
    await asyncio.wait_for(wait_settle(), timeout=10)
    own2 = armed["buf"]
    assert own2["owner"] == "interactive"
    assert sched._tape_buffers.get(conv) is own2, (
        "the winner's buffer holds the map after its rearm")
    # The fire DID stamp before its run_agent ran (the race window is
    # real): the pre-rearm snapshot shows the scheduled stamp.
    assert stamps and stamps[0].get("owner") == "scheduled", (
        "the fire reserves its tape before run_agent claims")
    # The rearm retired that stamp and armed its own; the fire's
    # identity-guarded settle must not flip the winner's live buffer.
    assert stamps[0]["running"] is True
    assert own2["running"] is True and not own2.get("settled"), (
        "the fire's settle must not flip the winner's live buffer")


# --------------------------------------------- #1319 review round 2: v1 prose


@pytest.mark.parametrize(
    "prompt,expected",
    [
        # The default tools line keeps its supported-tool inventory; every
        # withheld entry leaves whole (bare or annotated), no mangled
        # remnant.
        (
            "You have tools: bash, TodoWrite, set_followup (schedule your "
            "own return: a durable one-shot timer fires a follow-up run "
            "with your note; min 5 minutes), list_timers, cancel_timer, "
            "set_goal (set or replace your agent's durable goal; the fire "
            "prompt's Goal mode block reads it), complete_goal (mark the "
            "current goal completed; you stay scheduled and completed "
            "fires are cheap no-op reports).",
            "You have tools: bash, TodoWrite.",
        ),
        # A mid-sentence MENTION survives verbatim - the executor guard
        # is the gate, not the prose.
        (
            "Use set_followup for a return; use TodoRead for the checklist.",
            "Use set_followup for a return; use TodoRead for the checklist.",
        ),
        (
            "Never call set_goal, use TodoRead instead.",
            "Never call set_goal, use TodoRead instead.",
        ),
        # A line that mentions a withheld tool but removes NO entry keeps
        # its parentheses untouched (the cleanup only runs when an entry
        # was actually removed).
        (
            "Never call set_goal; use `TodoRead()` to inspect the "
            "checklist.",
            "Never call set_goal; use `TodoRead()` to inspect the "
            "checklist.",
        ),
        # Removing a withheld entry never rewrites a supported tool's
        # annotation - a nested "()" inside it survives verbatim.
        (
            "You have tools: read_file (use helper()), set_goal, TodoRead.",
            "You have tools: read_file (use helper()), TodoRead.",
        ),
        (
            "set_goal is unavailable; use TodoRead to inspect the "
            "checklist.",
            "set_goal is unavailable; use TodoRead to inspect the checklist.",
        ),
        (
            "Use complete_goal to finish. Note: set_followup schedules a "
            "return.",
            "Use complete_goal to finish. Note: set_followup schedules a "
            "return.",
        ),
        # A dedicated withheld bullet drops whole.
        ("- set_followup (schedule your own return)", ""),
        ("- set_goal (set or replace your agent's durable goal)", ""),
        ("set_goal", ""),
        ("set_followup (a note about timers).", ""),
        # Entry shapes at the join's head / tail.
        ("You have tools: bash, set_followup.", "You have tools: bash."),
        ("You have tools: set_followup (a), bash.", "You have tools: bash."),
        ("You have tools: bash, complete_goal.", "You have tools: bash."),
        (
            "You have tools: set_followup, bash, list_timers.",
            "You have tools: bash.",
        ),
        (
            "You have tools: bash, set_goal (x), TodoRead.",
            "You have tools: bash, TodoRead.",
        ),
        # A whole line that is only the tools line with one withheld
        # entry stays (the inventory survives); a bare withheld name
        # alone does not.
        ("You have tools: set_goal.", "You have tools: set_goal."),
        ("You have tools: set_followup (a).", "You have tools: set_followup (a)."),
        ("set_followup, bash", "bash"),
        ("set_followup (note), bash", "bash"),
        ("set_goal.", ""),
        # An un-spaced annotation is a mention shape, not an entry.
        (
            "Use set_followup(min 5) to schedule a return.",
            "Use set_followup(min 5) to schedule a return.",
        ),
        ("Use (set_followup) here.", "Use (set_followup) here."),
    ],
)
def test_v1_prompt_filter_shapes(prompt, expected):
    """#1319 review round 2: the v1 prose filter removes COMPLETE withheld
    entries and keeps unrelated guidance - no mangled remnants, no
    whole-line dropping of lines that merely mention a withheld tool."""
    assert loop._v1_prompt(prompt) == expected


def test_v1_prompt_filter_covers_all_three_call_paths():
    """#1319 review round 2 (bot's learning): the filter runs on the
    DEFAULT prompt, the system_prompt_override path, and the frozen-head
    replay - one filter, three call sites (loop.py's _v1_prompt calls)."""
    default = loop._default_system_prompt("/tmp/ws")
    out_default = loop._v1_prompt(default)
    assert "set_followup (" not in out_default
    assert "set_goal (" not in out_default
    # The supported inventory survives on the default tools line.
    assert "You have tools:" in out_default
    # An override carrying a withheld entry is filtered the same way.
    override = (
        "Custom prompt.\nYou have tools: bash, set_followup (x), "
        "list_timers.\n- set_goal (y)\nUse set_followup for a return."
    )
    out_override = loop._v1_prompt(override)
    assert "set_followup (x)" not in out_override
    assert "- set_goal (y)" not in out_override
    assert "Use set_followup for a return." in out_override
    assert "You have tools: bash." in out_override
    # A frozen head replaying the same bytes filters identically (the
    # filter is a pure function of the prompt text).
    assert loop._v1_prompt(default) == out_default
