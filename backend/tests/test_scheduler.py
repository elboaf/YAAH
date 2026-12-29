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
                       model_override, effort_override, allow_ask_user=False,
                       subagent_scope="", **_):
        captured.update(
            cid=cid, prompt=prompt, policy=policy, include_history=include_history,
            model=model_override, effort=effort_override,
            allow_ask_user=allow_ask_user, subagent_scope=subagent_scope,
        )
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()

    assert captured["cid"] == conv
    assert captured["prompt"].startswith("summarize commits")
    assert "# Standing instructions" in captured["prompt"]
    assert "- ignore draft PRs" in captured["prompt"]
    assert "- keep it under 10 lines" in captured["prompt"]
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
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()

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
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()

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
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()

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

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()
    row = await get_agent(agent_row["id"])
    # #1408 (owner ruling, shape 2): a non-final failure with retries still
    # to come settles 'error_quiet', never 'error' (the "retries exhausted"
    # vocabulary); only the exhausted settle below reads 'error'.
    assert row["last_status"] == "error_quiet"
    # Retry parked ~backoff minutes out, regular slot preserved.
    retry_at = datetime.fromisoformat(row["next_fire_at"])
    delta = retry_at - datetime.now()
    assert timedelta(0) < delta <= timedelta(minutes=5, seconds=30)

    # The retry fire (via the due tick) succeeds -> settles ok, state cleared.
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent, is_retry=True) == "started"
    await drain_pending()
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok"
    assert agent["id"] not in sched._retry_state


@pytest.mark.asyncio
async def test_retry_exhaustion_leaves_error_and_clears_state(monkeypatch):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(conversation_id=conv))

    async def always_fail(cid, prompt, workspace, **kw):
        raise RuntimeError("down")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", always_fail)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (1, 5))

    agent = await get_agent(agent_row["id"])
    await sched.fire_agent(agent)  # initial attempt fails
    await drain_pending()
    # #1408: the non-final failure settles 'error_quiet' — retries remain.
    row_mid = await get_agent(agent_row["id"])
    assert row_mid["last_status"] == "error_quiet"
    agent = await get_agent(agent_row["id"])
    await sched.fire_agent(agent, is_retry=True)  # retry 1 of 1 fails
    await drain_pending()
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "error"
    assert agent["id"] not in sched._retry_state  # retries exhausted


@pytest.mark.asyncio
async def test_one_shot_settle_preserves_parked_retry_state(monkeypatch):
    """#1329: a one-shot fire must not pop `_retry_state` — the regular
    fire's parked retry bookkeeping survives the one-shot's settle, the
    attempt budget continues, and the parked regular slot is kept."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))

    async def fail_run(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fail_run)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()
    state = sched._retry_state.get(agent_row["id"])
    assert state is not None, "regular fire failure must park retry state"
    assert state["attempts"] == 1
    parked_slot = state["scheduled_next"]

    # One-shot succeeds; its settle must leave the parked state alone.
    async def ok_run(cid, prompt, workspace, **kw):
        if False:
            yield

    monkeypatch.setattr(loop, "run_agent", ok_run)
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent, one_shot=True) == "started"
    await drain_pending()
    state = sched._retry_state.get(agent_row["id"])
    assert state is not None, "one-shot settle wiped the regular fire's retry state"
    assert state["attempts"] == 1
    assert state["scheduled_next"] == parked_slot

    # Make the retry slot due and run the REAL tick: the retry must re-enter
    # as a retry (is_retry=True), continuing the budget, not re-parking a
    # fresh slot from now.
    await update_agent(agent_row["id"], {"next_fire_at": (
        datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds")})
    monkeypatch.setattr(loop, "run_agent", fail_run)
    await sched._tick()
    await drain_pending()
    state = sched._retry_state.get(agent_row["id"])
    assert state is not None
    assert state["attempts"] == 2, "budget must continue from the parked state"
    assert state["scheduled_next"] == parked_slot, "parked slot must survive"
    row = await get_agent(agent_row["id"])
    retry_at = datetime.fromisoformat(row["next_fire_at"])
    delta = retry_at - datetime.now()
    assert timedelta(0) < delta <= timedelta(minutes=5, seconds=30)


@pytest.mark.asyncio
async def test_schedule_edit_clears_parked_retry_state(tmp_path, monkeypatch):
    """A schedule edit on an idle agent clears the parked retry state: the
    old state's scheduled_next belongs to the OLD schedule, and its presence
    would make the next due tick re-enter as a retry and write the old slot
    back over the edited next_fire_at."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=datetime.now().isoformat(timespec="seconds"),
    ))

    async def fail_run(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fail_run)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()
    state = sched._retry_state.get(agent_row["id"])
    assert state is not None, "regular fire failure must park retry state"
    parked_slot = state["scheduled_next"]

    # Full-record replace with a NEW schedule, agent idle (backoff parked,
    # no run in flight): the edit must invalidate the parked state.
    body = {
        "workspace": str(tmp_path),
        "name": agent_row["name"],
        "prompt": agent_row["prompt"],
        "schedule_type": "interval",
        "schedule_spec": {"minutes": 90},
        "model": agent_row["model"] or "",
        "effort": agent_row["effort"] or "",
        "notify_on_success": bool(agent_row["notify_on_success"]),
        "enabled": True,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.patch(f"/api/agents/{agent_row['id']}", json=body)
    assert r.status_code == 200
    assert agent_row["id"] not in sched._retry_state, (
        "schedule edit left the old schedule's parked retry state in place")

    # The next due tick fires as a REGULAR fire: a fresh slot is parked
    # from the edited schedule, not the old parked slot.
    async def ok_run(cid, prompt, workspace, **kw):
        if False:
            yield

    monkeypatch.setattr(loop, "run_agent", ok_run)
    # Direct fire_agent (not _tick): the real tick fires every agent in the
    # shared test DB, and this test only owns its own agent.
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"

    async def wait_settled():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.05)

    await asyncio.wait_for(wait_settled(), timeout=10)
    row = await get_agent(agent_row["id"])
    assert row["last_status"] == "ok", (
        f"regular fire after the edit failed: {row['last_status']}")
    # A successful regular fire pops the state and rolls the slot forward;
    # the edited schedule (90 min) is what the roll must respect.
    assert agent_row["id"] not in sched._retry_state
    nxt = datetime.fromisoformat(row["next_fire_at"])
    assert nxt > datetime.now() + timedelta(minutes=80), (
        f"slot rolled from the stale state, not the edited schedule: {nxt}")
    fresh = datetime.fromisoformat(state["scheduled_next"])
    assert fresh > datetime.now()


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
                       model_override, effort_override, allow_ask_user, **_):
        captured.update(policy=policy, allow_ask_user=allow_ask_user,
                        include_history=include_history)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()
    assert captured["policy"] == "autonomous"
    assert captured["allow_ask_user"] is False
    assert captured["include_history"] is False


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
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()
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

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"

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
async def test_fired_run_with_stored_ask_opt_in_skips_questions_and_completes(
    fake_model, tmp_path, monkeypatch,
):
    """#1139 AC 8: an allow_ask_user=true stored agent skips the question
    with a note and completes — the fire path hardsets ask_user off."""
    from backend.agent import config as cfgmod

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
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"

    async def wait_for_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_for_settle(), timeout=30)
    assert (await get_agent(agent_row["id"]))["last_status"] == "ok"
    events = sched.tape_snapshot(conv)["events"]
    # No question card ever renders: the ask was skipped with a note.
    assert "ask_user_request" not in [e["type"] for e in events]
    result = next(e for e in events if e["type"] == "tool_result")
    assert "skipped" in str(result["result"])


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
    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"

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

    assert await sched.fire_agent(agent_row) == "started"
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

    assert await sched.fire_agent(agent_row) == "started"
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

    assert await sched.fire_agent(agent_row) == "disabled"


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
    assert await sched.fire_agent(agent_row) == "started"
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
    assert agent_row["id"] not in sched._retry_state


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

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent, one_shot=True) == "started"

    # It really runs (the fire task is awaited by the drain below).
    async def wait_for_settle():
        while True:
            row = await get_agent(agent_row["id"])
            if row["last_status"] != "running":
                return row
            await asyncio.sleep(0.02)

    row = await asyncio.wait_for(wait_for_settle(), timeout=10)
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
    assert await sched.fire_agent(agent_row) == "started"
    while not loop.agent_is_running(conv):
        await asyncio.sleep(0.05)

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent, one_shot=True) == "busy"
    hang.set()

    async def wait_settle():
        while (await get_agent(agent_row["id"]))["last_status"] == "running":
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait_settle(), timeout=10)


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
    assert await sched.fire_agent(agent_row, one_shot=True) == "started"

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
        # ...while the one-shot form runs it.
        r = await c.post(f"/api/agents/{agent_row['id']}/run?one_shot=true")
        assert r.status_code == 200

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

    agent = await get_agent(agent_row["id"])
    assert await sched.fire_agent(agent) == "started"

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


@pytest.mark.asyncio
async def test_resume_after_pause_settles_honest_retry_posture(monkeypatch):
    """#1408 (owner ruling, shape 2): a pause mid-backoff deliberately
    resets the retry chain (#1329's "Clear on EVERY pause" stands) - the
    post-resume failure parks attempts=1 AND its settle must NOT read as
    exhausted ('error'). A fresh chain with retries remaining settles
    'error_quiet' like every other non-final failure."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace="C:/ws",
        conversation_id=conv,
    ))
    aid = agent_row["id"]

    async def flaky_run(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", flaky_run)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    body = {
        "workspace": "C:/ws", "name": "nightly",
        "prompt": "summarize commits",
        "schedule_type": "interval", "schedule_spec": {"minutes": 30},
        "model": "", "effort": "", "subagent_model": "",
        "notify_on_success": False, "enabled": True,
    }
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://t") as c:
        # 1. A regular fire fails -> retry state parked (attempts=1).
        agent = await get_agent(aid)
        assert await sched.fire_agent(agent) == "started"
        await drain_pending()
        state = sched._retry_state.get(aid)
        assert state is not None and state["attempts"] == 1
        row = await get_agent(aid)
        assert row["last_status"] == "error_quiet"

        # 2. Pause (the UI's togglePause: full-record PATCH, enabled=false)
        #    clears the parked retry state - deliberate, #1329 stands.
        r = await c.patch(f"/api/agents/{aid}", json={**body, "enabled": False})
        assert r.status_code == 200
        assert aid not in sched._retry_state  # pause clears it - correct

        # 3. Resume (full-record PATCH, enabled=true, same schedule).
        r = await c.patch(f"/api/agents/{aid}", json=body)
        assert r.status_code == 200

        # 4. The next fire fails -> the chain restarts (attempts=1, the
        #    ruling's accepted behavior) BUT the settle must be honest:
        #    retries remain, so 'error_quiet' - never 'error'.
        agent = await get_agent(aid)
        assert await sched.fire_agent(agent) == "started"
        await drain_pending()
        row = await get_agent(aid)
        state = sched._retry_state.get(aid)
        assert state is not None and state["attempts"] == 1, (
            "the post-resume failure restarts the chain at 1 (shape 2)")
        assert row["last_status"] == "error_quiet", (
            "a fresh chain with retries remaining must not settle 'error' "
            "(the retries-exhausted vocabulary)")

        # 5. The chain runs out: attempt 2 fails (attempts=2 == retry_count,
        #    still parked), attempt 3 fails -> exhausted, settles 'error'.
        agent = await get_agent(aid)
        assert await sched.fire_agent(agent, is_retry=True) == "started"
        await drain_pending()
        state = sched._retry_state.get(aid)
        assert state is not None and state["attempts"] == 2
        agent = await get_agent(agent_row["id"])
        assert await sched.fire_agent(agent, is_retry=True) == "started"
        await drain_pending()
        row = await get_agent(aid)
        assert row["last_status"] == "error"
        assert aid not in sched._retry_state  # retries exhausted


async def test_parked_retry_dropped_by_restart_notifies_once(monkeypatch, tmp_path):
    """#1408 review (CodeRabbit round): a non-rate-limit failure parks a
    retry; if the backend stays down past retry_at, the boot roll-forward
    used to advance the overdue slot SILENTLY - the quiet settle removed
    the loud trace, so the failure never notified. The durable retry_meta
    distinguishes a parked retry from a regular slot: the dropped retry
    gets ONE fire-failed incident line (never 'retries exhausted' - the
    chain was not spent), the meta is cleared, and the slot rolls forward.
    A regular overdue slot (no meta) rolls exactly as before."""
    from pathlib import Path

    from backend.agent import incidents as inc

    monkeypatch.setenv("YAAH_INCIDENTS_DIR", str(tmp_path / "inc"))
    inc._FULL_MEMO.clear()

    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
    ))
    aid = agent_row["id"]

    async def flaky_run(cid, prompt, workspace, **kw):
        raise RuntimeError("provider 502")
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", flaky_run)
    monkeypatch.setattr(sched, "get_retry_settings", lambda: (2, 5))

    # 1. A regular fire fails -> retry parked, quiet settle, durable meta.
    agent = await get_agent(aid)
    assert await sched.fire_agent(agent) == "started"
    await drain_pending()
    row = await get_agent(aid)
    assert row["last_status"] == "error_quiet"
    meta = json.loads(row["retry_meta"])
    assert meta["attempts"] == 1
    retry_at = row["next_fire_at"]
    assert meta["retry_at"] == retry_at

    # 2. The backend stays down past retry_at: simulate the restart by
    #    pushing the parked slot into the past, then roll forward.
    await update_agent(aid, {"next_fire_at": (
        datetime.now() - timedelta(minutes=1)
    ).isoformat(timespec="seconds")})
    await sched.startup_roll_forward()
    await drain_pending()

    # 3. The dropped retry notified ONCE, in the fire-failed vocabulary.
    log_file = inc.log_path(str(tmp_path))
    assert log_file.exists(), "the dropped retry must leave an incident line"
    lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines()
             if f"agent-{aid}" in ln and inc.EVENT_FIRE_FAILED in ln]
    assert len(lines) == 1, "exactly ONE notification for the dropped retry"
    assert "retries exhausted" not in lines[0], (
        "the chain was NOT spent - never the exhausted vocabulary")

    # 4. The slot rolled forward and the durable meta is cleared.
    row = await get_agent(aid)
    assert datetime.fromisoformat(row["next_fire_at"]) > datetime.now()
    assert row["retry_meta"] is None


async def test_regular_overdue_slot_rolls_without_notification(monkeypatch, tmp_path):
    """#1408 review: a regular slot with NO parked retry rolls forward
    silently, exactly as before - the durable meta must not turn the
    skip-missed-fires roll (#41) into a notification source."""
    from backend.agent import incidents as inc

    monkeypatch.setenv("YAAH_INCIDENTS_DIR", str(tmp_path / "inc"))
    inc._FULL_MEMO.clear()

    conv = await create_conversation("agent chat", chat_type="agent")
    overdue = (datetime.now() - timedelta(minutes=5)).isoformat(
        timespec="seconds")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path),
        conversation_id=conv,
        next_fire_at=overdue,
    ))
    aid = agent_row["id"]
    assert (await get_agent(aid))["retry_meta"] is None

    await sched.startup_roll_forward()
    await drain_pending()

    row = await get_agent(aid)
    assert datetime.fromisoformat(row["next_fire_at"]) > datetime.now()
    log_file = inc.log_path(str(tmp_path))
    assert not log_file.exists() or aid not in log_file.read_text(
        encoding="utf-8"), "a regular slot must never notify"
