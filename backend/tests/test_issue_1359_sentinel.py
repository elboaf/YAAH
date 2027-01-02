"""#1359: the sentinel - a zero-token watch script that wakes an agent only
when it sees something.

Acceptance criteria under test:
  AC 1  a saved sentinel shows on the agent view (count source for the chip)
  AC 2  a silent tick (exit 0): zero model calls, only last_run_at moves
  AC 3  a signal tick (non-zero exit): one fire with the truncated output
  AC 4  a timeout is killed and counted as an error
  AC 5  three consecutive errors pause; a re-save re-arms and resets
  AC 7  dampening: identical consecutive payloads = one wake + counter bump
  AC 8  deleting the agent cascades the sentinel away
  AC 9  a slot missed while closed skips silently and rolls forward
"""
import asyncio
import json
import sys
import uuid
from datetime import datetime, timedelta

import pytest

from backend.agent import scheduler as sched
from backend.db.database import (
    create_agent,
    update_agent,
    create_conversation,
    create_sentinel,
    delete_agent,
    delete_sentinel,
    get_agent,
    get_sentinel,
    list_sentinels,
    update_sentinel,
)


def _agent_fields(workspace="C:/ws", **kw):
    fields = {
        "id": kw.pop("id", None) or uuid.uuid4().hex[:12],
        "workspace": workspace,
        "name": kw.pop("name", "watcher"),
        "prompt": kw.pop("prompt", "do the thing"),
        "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 30}),
        "enabled": 1,
    }
    fields.update(kw)
    return fields


_CREATED_SENTINELS: list[str] = []


@pytest.fixture(autouse=True)
async def _cleanup_sentinels():
    """The test DB is shared across tests in the file: every sentinel a
    test creates is deleted afterwards, so one test's tick never sees
    another's rows."""
    yield
    while _CREATED_SENTINELS:
        await delete_sentinel(_CREATED_SENTINELS.pop())


async def _mk_agent_and_sentinel(**sent_kw):
    conv = await create_conversation("agent chat", chat_type="agent")
    agent = await create_agent(_agent_fields(conversation_id=conv))
    now = datetime.now()
    sent = await create_sentinel({
        "id": uuid.uuid4().hex[:12],
        "agent_id": agent["id"],
        "name": "ci watch",
        "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 5}),
        "script": "exit 0",
        "timeout_seconds": 60,
        "state": "armed",
        "dampening": 0,
        "next_fire_at": now.isoformat(timespec="seconds"),
    })
    _CREATED_SENTINELS.append(sent["id"])
    for k, v in sent_kw.items():
        await update_sentinel(sent["id"], {k: v})
        sent = await get_sentinel(sent["id"])
    return agent, sent


def _patch_script(monkeypatch, result):
    """Force the next sentinel tick's script result."""
    async def fake_script(sentinel):
        return result
    monkeypatch.setattr(sched, "_run_sentinel_script", fake_script)


def _fired(monkeypatch, calls):
    """Record every fire_agent call (the wake surface)."""
    async def fake_fire(agent, **kw):
        calls.append((agent, kw))
        return "started"
    monkeypatch.setattr(sched, "fire_agent", fake_fire)

async def _tick_and_drain(now=None):
    """Tick the sentinels and await the tracked script tasks (#1359
    review: the tick dispatches; the test drains)."""
    await sched._tick_sentinels(now or datetime.now() + timedelta(seconds=5))
    await sched.drain_sentinels()


# ---------------------------------------------------------------- AC 1 + 2

@pytest.mark.asyncio
async def test_sentinel_saved_row_shows_on_agent_view(monkeypatch):
    """AC 1: the saved sentinel rides the agent view (the chip's source)."""
    agent, sent = await _mk_agent_and_sentinel()
    rows = await list_sentinels(agent["id"])
    assert len(rows) == 1
    assert rows[0]["name"] == "ci watch"
    assert rows[0]["state"] == "armed"
    assert rows[0]["next_fire_at"]


@pytest.mark.asyncio
async def test_silent_tick_updates_only_last_run_at(monkeypatch):
    """AC 2: exit 0 = silence. Zero model calls, only the run stamp moves."""
    agent, sent = await _mk_agent_and_sentinel()
    _patch_script(monkeypatch, {"exit_code": 0, "output": "all quiet",
                                "timed_out": False, "truncated": False})
    calls = []
    _fired(monkeypatch, calls)
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert calls == []  # no wake, no model call
    row = await get_sentinel(sent["id"])
    assert row["last_state"] == "silent"
    assert row["last_run_at"]
    assert row["error_count"] == 0
    assert row["last_output"] == "all quiet"


# ---------------------------------------------------------------- AC 3

@pytest.mark.asyncio
async def test_signal_tick_fires_once_with_truncated_output(monkeypatch):
    """AC 3: non-zero exit = one fire carrying the capped output."""
    agent, sent = await _mk_agent_and_sentinel()
    big = "boom\n" + "x" * (sched.SENTINEL_PAYLOAD_CAP + 500)
    _patch_script(monkeypatch, {"exit_code": 1, "output": big,
                                "timed_out": False, "truncated": True})
    calls = []
    _fired(monkeypatch, calls)
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert len(calls) == 1
    fired_agent, kw = calls[0]
    assert fired_agent["conversation_id"] == agent["conversation_id"]
    assert kw.get("one_shot") is True  # the agent's schedule never advances
    payload = fired_agent["prompt"]
    assert "[sentinel ci watch] signal" in payload
    assert "boom" in payload
    # The payload is capped at the sentinel's 4k cap.
    assert len(payload) <= sched.SENTINEL_PAYLOAD_CAP + 200
    row = await get_sentinel(sent["id"])
    assert row["last_state"] == "signal"


# ---------------------------------------------------------------- AC 4 + 5

@pytest.mark.asyncio
async def test_timeout_counted_as_error(monkeypatch):
    """AC 4: a killed script counts as an error, no wake."""
    agent, sent = await _mk_agent_and_sentinel()
    _patch_script(monkeypatch, {"exit_code": -1, "output": "timed out",
                                "timed_out": True, "truncated": False})
    calls = []
    _fired(monkeypatch, calls)
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert calls == []
    row = await get_sentinel(sent["id"])
    assert row["last_state"] == "error"
    assert row["error_count"] == 1


@pytest.mark.asyncio
async def test_three_consecutive_errors_pause(monkeypatch):
    """AC 5: three consecutive errors pause the sentinel; it never runs."""
    agent, sent = await _mk_agent_and_sentinel()
    _patch_script(monkeypatch, {"exit_code": -1, "output": "boom",
                                "timed_out": True, "truncated": False})
    now = datetime.now() + timedelta(seconds=5)
    for _ in range(3):
        await _tick_and_drain(now)
        row = await get_sentinel(sent["id"])
        # Re-arm the slot for the next tick (the tick itself never advances
        # it - the schedule does, at the next due slot).
        await update_sentinel(sent["id"], {
            "next_fire_at": (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds"),
        })
    row = await get_sentinel(sent["id"])
    assert row["state"] == "paused"
    assert row["error_count"] == 3
    # A paused sentinel never runs: one more due tick changes nothing.
    await update_sentinel(sent["id"], {
        "next_fire_at": (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds"),
    })
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    row = await get_sentinel(sent["id"])
    assert row["error_count"] == 3  # no fourth run


# ---------------------------------------------------------------- AC 7

@pytest.mark.asyncio
async def test_dampening_suppresses_identical_payload(monkeypatch):
    """AC 7: identical consecutive payloads = one wake + a counter bump."""
    agent, sent = await _mk_agent_and_sentinel(dampening=1)
    _patch_script(monkeypatch, {"exit_code": 2, "output": "same failure",
                                "timed_out": False, "truncated": False})
    calls = []
    _fired(monkeypatch, calls)
    now = datetime.now() + timedelta(seconds=5)
    await _tick_and_drain(now)
    assert len(calls) == 1
    await update_sentinel(sent["id"], {
        "next_fire_at": (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds"),
    })
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert len(calls) == 1  # suppressed, not re-fired
    row = await get_sentinel(sent["id"])
    assert row["suppressed_count"] == 1
    # A DIFFERENT payload fires again and resets the dampening hash.
    _patch_script(monkeypatch, {"exit_code": 2, "output": "new failure",
                                "timed_out": False, "truncated": False})
    await update_sentinel(sent["id"], {
        "next_fire_at": (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds"),
    })
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_no_dampening_fires_every_signal(monkeypatch):
    """Dampening off (the default): every signal wakes, no suppression."""
    agent, sent = await _mk_agent_and_sentinel()
    _patch_script(monkeypatch, {"exit_code": 2, "output": "same failure",
                                "timed_out": False, "truncated": False})
    calls = []
    _fired(monkeypatch, calls)
    for _ in range(2):
        await _tick_and_drain(datetime.now() + timedelta(seconds=5))
        await update_sentinel(sent["id"], {
            "next_fire_at": (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds"),
        })
    assert len(calls) == 2


# ---------------------------------------------------------------- AC 8

@pytest.mark.asyncio
async def test_agent_delete_cascades_sentinel():
    """AC 8: the agent's delete takes its sentinels with it (FK cascade)."""
    agent, sent = await _mk_agent_and_sentinel()
    assert await get_sentinel(sent["id"]) is not None
    await delete_agent(agent["id"])
    assert await get_sentinel(sent["id"]) is None


# ---------------------------------------------------------------- AC 9

@pytest.mark.asyncio
async def test_missed_slot_skips_and_rolls_forward(monkeypatch):
    """AC 9: a slot missed while closed rolls forward; no backlog fire."""
    agent, sent = await _mk_agent_and_sentinel()
    overdue = (datetime.now() - timedelta(hours=6)).isoformat(timespec="seconds")
    await update_sentinel(sent["id"], {"next_fire_at": overdue})
    calls = []
    # The roll-forward itself must not fire anything; a silent script proves
    # the tick would stay free even if one ran. monkeypatch restores the real
    # fire_agent afterwards - a manual assign + del would delete the module
    # attribute for every later test in the worker session (CI shard 1: 33
    # cascading AttributeErrors).
    async def fake_fire(a, **kw):
        calls.append(a)
        return "started"
    monkeypatch.setattr(sched, "fire_agent", fake_fire)
    await sched.roll_sentinels_forward()
    assert calls == []
    row = await get_sentinel(sent["id"])
    assert datetime.fromisoformat(row["next_fire_at"]) > datetime.now()



# ---------------------------------------- review round (CodeRabbit)

@pytest.mark.asyncio
async def test_real_spawn_path_accepts_the_priority_flag(monkeypatch,
                                                         tmp_path):
    """#1359 review (Critical): the sentinel's real spawn path runs -
    _run_sentinel_script passes BELOW_NORMAL_PRIORITY_CLASS through the
    helper's creationflags parameter (a bare kwarg collided with the
    helper's own no-window flags and raised TypeError before any
    process was created). The test drives the REAL path: only the
    subprocess boundary is faked."""
    from pathlib import Path

    from backend.agent import tools as tools_mod

    launched = []

    async def fake_shell(*args, **kwargs):
        launched.append(kwargs)

        class _P:
            returncode = 0

            class stdout:
                @staticmethod
                async def read(_n):
                    return b""

            async def wait(_timeout=None):
                return 0

        return _P()

    monkeypatch.setattr(tools_mod, "resolve_git_bash", lambda env=None: None)
    monkeypatch.setattr(tools_mod.asyncio, "create_subprocess_shell",
                        fake_shell)
    monkeypatch.setattr(tools_mod, "_job_create", lambda: None)
    sentinel = {"id": "x", "script": "exit 0", "workspace": str(tmp_path),
                "timeout_seconds": 30}
    result = await sched._run_sentinel_script(sentinel)
    assert result["exit_code"] == 0, result
    assert launched, "the real spawn path never reached the subprocess"
    flags = launched[0].get("creationflags")
    # The no-window flag is always present; BELOW_NORMAL (0x4000) rides
    # on win32 (the CI hosts are Linux - the flag stays None there, and
    # the assertion proves the call SUCCEEDED rather than raising).
    if sys.platform == "win32":
        assert flags & 0x4000
    else:
        assert not flags

@pytest.mark.asyncio
async def test_slow_script_does_not_block_the_tick(monkeypatch):
    """#1359 review (Major): the tick dispatches the script as a tracked
    task and returns; a slow watch never delays the tick. A sentinel that
    is already running is never dispatched twice."""
    agent, sent = await _mk_agent_and_sentinel()
    release = asyncio.Event()
    started = 0

    async def slow_script(scoped):
        nonlocal started
        started += 1
        await release.wait()
        return {"exit_code": 0, "output": "", "timed_out": False,
                "truncated": False}

    monkeypatch.setattr(sched, "_run_sentinel_script", slow_script)
    tick = asyncio.create_task(sched._tick_sentinels(
        datetime.now() + timedelta(seconds=5)))
    await asyncio.wait_for(tick, timeout=2)  # the tick returns immediately
    # A second tick while the script runs: no duplicate dispatch.
    await sched._tick_sentinels(datetime.now() + timedelta(seconds=5))
    assert started == 1
    release.set()
    await sched.drain_sentinels()
    assert started == 1

@pytest.mark.asyncio
async def test_sentinel_slot_advances_across_ticks(monkeypatch):
    """#1359 review (Critical): the tick advances the slot itself - a
    second tick without a manual reset finds nothing due."""
    agent, sent = await _mk_agent_and_sentinel()
    _patch_script(monkeypatch, {"exit_code": 0, "output": "quiet",
                                "timed_out": False, "truncated": False})
    calls = []
    _fired(monkeypatch, calls)
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    row = await get_sentinel(sent["id"])
    assert datetime.fromisoformat(row["next_fire_at"]) > datetime.now()
    # A second tick with NO reset: the slot moved, nothing is due.
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert calls == []
    row = await get_sentinel(sent["id"])
    assert row["last_run_at"]  # only the first tick ran


@pytest.mark.asyncio
async def test_paused_agent_sentinel_stays_quiet(monkeypatch):
    """#1359 review: a disabled agent's sentinels never wake it."""
    agent, sent = await _mk_agent_and_sentinel()
    await update_agent(agent["id"], {"enabled": 0})
    _patch_script(monkeypatch, {"exit_code": 2, "output": "boom",
                                "timed_out": False, "truncated": False})
    calls = []
    _fired(monkeypatch, calls)
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert calls == []
    row = await get_sentinel(sent["id"])
    assert row["last_run_at"] is None  # the script never ran


@pytest.mark.asyncio
async def test_busy_wake_keeps_payload_retryable(monkeypatch):
    """#1359 review (Major): a refused wake ("busy") must not record the
    dampening hash - the same payload fires again once the target is
    free. A silent run clears a stale hash too."""
    agent, sent = await _mk_agent_and_sentinel(dampening=1)
    verdict = ["busy"]
    calls = []
    async def fake_fire(a, **kw):
        calls.append(a)
        return verdict[0]
    monkeypatch.setattr(sched, "fire_agent", fake_fire)
    _patch_script(monkeypatch, {"exit_code": 2, "output": "same failure",
                                "timed_out": False, "truncated": False})
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert len(calls) == 1
    row = await get_sentinel(sent["id"])
    assert not row["last_payload_hash"]  # busy: nothing recorded
    # The target frees up; the SAME payload fires again (no suppression).
    verdict[0] = "started"
    await update_sentinel(sent["id"], {"next_fire_at": (
        datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds")})
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert len(calls) == 2
    row = await get_sentinel(sent["id"])
    assert row["last_payload_hash"]  # accepted: the hash is recorded now
    # A silent run clears the hash: a later identical failure is NOT
    # "consecutive" with a payload from before the silence.
    _patch_script(monkeypatch, {"exit_code": 0, "output": "quiet",
                                "timed_out": False, "truncated": False})
    await update_sentinel(sent["id"], {"next_fire_at": (
        datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds")})
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    row = await get_sentinel(sent["id"])
    assert row["last_payload_hash"] == ""
    verdict[0] = "busy"
    _patch_script(monkeypatch, {"exit_code": 2, "output": "same failure",
                                "timed_out": False, "truncated": False})
    await update_sentinel(sent["id"], {"next_fire_at": (
        datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds")})
    before = len(calls)
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert len(calls) == before + 1  # not suppressed across the silence


@pytest.mark.asyncio
async def test_edit_mid_run_discards_the_old_verdict(monkeypatch):
    """#1359 review (Minor): a run finishing after an edit must not
    stamp its error count onto the NEW definition."""
    agent, sent = await _mk_agent_and_sentinel()
    new_script = "exit 3"  # genuinely different from the fixture script
    async def slow_script(scoped):
        # The owner saves a corrected script while this run is in flight.
        # The tick's own slot advance lands first; the edit changes the
        # script under the run.
        await update_sentinel(sent["id"], {"script": new_script})
        return {"exit_code": -1, "output": "boom", "timed_out": False,
                "truncated": False}
    monkeypatch.setattr(sched, "_run_sentinel_script", slow_script)
    await sched._run_one_sentinel(agent, sent)
    row = await get_sentinel(sent["id"])
    assert row["error_count"] == 0  # the old verdict was discarded
    assert row["last_state"] != "error"


@pytest.mark.asyncio
async def test_resume_after_pause_restarts_the_error_ledger():
    """#1359 review (Minor): resuming a paused sentinel resets its error
    count - the next single timeout must not re-pause it immediately."""
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as client:
        conv = await create_conversation("agent chat", chat_type="agent")
        agent = await create_agent(_agent_fields(conversation_id=conv))
        body = {
            "name": "w", "schedule_type": "interval",
            "schedule_spec": {"minutes": 15}, "script": "exit 1",
            "timeout_seconds": 30, "state": "paused", "dampening": False,
        }
        r = client.post(f"/api/agents/{agent['id']}/sentinels", json=body)
        assert r.status_code == 200
        sid = r.json()["id"]
        await update_sentinel(sid, {"error_count": 3})
        # Resume (same script, state armed): the ledger restarts.
        r = client.patch(f"/api/agents/{agent['id']}/sentinels/{sid}",
                         json=dict(body, state="armed"))
        assert r.status_code == 200
        assert r.json()["error_count"] == 0
        # Saving a changed script re-arms a paused sentinel too.
        await update_sentinel(sid, {"state": "paused", "error_count": 2})
        r = client.patch(f"/api/agents/{agent['id']}/sentinels/{sid}",
                         json=dict(body, state="paused", script="exit 2"))
        assert r.status_code == 200
        assert r.json()["state"] == "armed"
        assert r.json()["error_count"] == 0


@pytest.mark.asyncio
async def test_signal_prompt_keeps_the_agents_task(monkeypatch):
    """#1359 review (Major): the wake carries the agent's configured
    task AND the signal output, plus its token ceiling."""
    agent, sent = await _mk_agent_and_sentinel()
    await update_agent(agent["id"], {"prompt": "diagnose failed CI runs",
                          "token_ceiling": 5000})
    agent = await get_agent(agent["id"])
    _patch_script(monkeypatch, {"exit_code": 1, "output": "build failed",
                                "timed_out": False, "truncated": False})
    calls = []
    _fired(monkeypatch, calls)
    await _tick_and_drain(datetime.now() + timedelta(seconds=5))
    assert len(calls) == 1
    fired_agent = calls[0][0]
    assert "diagnose failed CI runs" in fired_agent["prompt"]
    assert "[sentinel ci watch] signal" in fired_agent["prompt"]
    assert "build failed" in fired_agent["prompt"]
    assert fired_agent["token_ceiling"] == 5000

# ---------------------------------------------------------------- API shape

@pytest.mark.asyncio
async def test_sentinel_api_crud_roundtrip(monkeypatch):
    """The editor's CRUD: create -> view -> replace -> delete."""
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as client:
        conv = await create_conversation("agent chat", chat_type="agent")
        agent = await create_agent(_agent_fields(conversation_id=conv))
        body = {
            "name": "ci watch",
            "schedule_type": "interval",
            "schedule_spec": {"minutes": 15},
            "script": "gh run list --limit 5",
            "timeout_seconds": 30,
            "state": "armed",
            "dampening": False,
        }
        r = client.post(f"/api/agents/{agent['id']}/sentinels", json=body)
        assert r.status_code == 200, r.text
        sent = r.json()
        assert sent["name"] == "ci watch"
        assert sent["schedule_text"]
        assert sent["enabled"] is True
        # The agent view carries the list (AC 1's count source).
        r = client.get("/api/agents")
        view = next(a for a in r.json()["agents"] if a["id"] == agent["id"])
        assert len(view["sentinels"]) == 1
        # Replace re-arms and resets the error ledger on a script change.
        await update_sentinel(sent["id"], {"error_count": 2, "state": "paused"})
        body["script"] = "gh run list --limit 10"
        body["state"] = "armed"
        r = client.patch(f"/api/agents/{agent['id']}/sentinels/{sent['id']}", json=body)
        assert r.status_code == 200, r.text
        row = await get_sentinel(sent["id"])
        assert row["script"] == "gh run list --limit 10"
        assert row["error_count"] == 0
        assert row["state"] == "armed"
        # Delete stops it.
        r = client.delete(f"/api/agents/{agent['id']}/sentinels/{sent['id']}")
        assert r.status_code == 200
        assert await get_sentinel(sent["id"]) is None


@pytest.mark.asyncio
async def test_sentinel_api_rejects_bad_inputs():
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as client:
        conv = await create_conversation("agent chat", chat_type="agent")
        agent = await create_agent(_agent_fields(conversation_id=conv))
        good = {
            "name": "w", "schedule_type": "interval",
            "schedule_spec": {"minutes": 15}, "script": "exit 1",
            "timeout_seconds": 30, "state": "armed", "dampening": False,
        }
        # Unknown agent: 404.
        r = client.post("/api/agents/nope/sentinels", json=good)
        assert r.status_code == 404
        # Empty script refused at set time.
        bad = dict(good, script="  ")
        r = client.post(f"/api/agents/{agent['id']}/sentinels", json=bad)
        assert r.status_code == 400
        # Timeout beyond the tools ceiling refused.
        bad = dict(good, timeout_seconds=5000)
        r = client.post(f"/api/agents/{agent['id']}/sentinels", json=bad)
        assert r.status_code == 400
        # Retired/unknown fields rejected (extra="forbid").
        bad = dict(good, bogus=1)
        r = client.post(f"/api/agents/{agent['id']}/sentinels", json=bad)
        assert r.status_code == 422

class _FakeClock:
    """A controllable clock: `step` advances it. The scheduler's entry
    stamp and completion seam both read through it, so a test can pin
    the moment the tick entered AND the moment the script completed."""

    def __init__(self, start: datetime):
        self.t = start

    def now(self) -> datetime:
        return self.t

    def step(self, delta: timedelta) -> None:
        self.t += delta


class _ClockDatetime(datetime):
    """datetime subclass whose now() reads the fake clock - parsing,
    arithmetic, and formatting stay real; only the clock reads move."""

    @classmethod
    def now(cls, tz=None):
        return cls._clock.now()

    _clock = None  # set by _set_clock via subclass factory


def _set_clock(monkeypatch, entry: datetime, jump: timedelta):
    """Clock-control the scheduler end to end (the owed demand's shape):
    the entry stamp is captured at `entry`, the clock steps INSIDE the
    script (to entry + jump), and completion reads entry + jump. The OLD
    entry-stamped slot calculation returns an already-overdue slot under
    this clock, so the regression tests fail if it regresses."""
    clock = _FakeClock(entry)
    FakeDateTime = type('FakeDateTime', (_ClockDatetime,), {'_clock': clock})
    monkeypatch.setattr(sched, "_now_fn", clock.now)
    monkeypatch.setattr(sched, "datetime", FakeDateTime)
    return clock


@pytest.mark.asyncio
async def test_long_run_slot_advances_from_completion(monkeypatch):
    """#1359 review (owed demand): a run longer than its interval lands
    its next slot from the COMPLETION time - never an already-overdue
    slot the next tick re-fires immediately."""
    agent, sent = await _mk_agent_and_sentinel()
    # Truncated to whole seconds: the slot write stores seconds, so an    # untruncated entry would shave sub-second crumbs off the margin.    entry = (datetime.now() - timedelta(minutes=10)).replace(microsecond=0)

    async def slow_script(scoped):
        # The run takes 6 minutes under a 5-minute interval. The clock
        # steps INSIDE the run: the entry stamp was captured at `entry`,
        # so the OLD entry-stamped calculation would land the slot 1
        # minute in the PAST - these assertions fail on that shape.
        clock.step(timedelta(minutes=6))
        return {"exit_code": 0, "output": "quiet", "timed_out": False,
                "truncated": False}

    clock = _set_clock(monkeypatch, entry, timedelta(minutes=6))
    monkeypatch.setattr(sched, "_run_sentinel_script", slow_script)
    await sched._run_one_sentinel(agent, sent)
    row = await get_sentinel(sent["id"])
    slot = datetime.fromisoformat(row["next_fire_at"])
    # Completion (entry + 6 min) + the 5-minute interval. The entry-stamped
    # shape would have landed a slot 1 minute IN THE PAST; the completion
    # shape lands 4 minutes in the future.
    assert slot >= entry + timedelta(minutes=11, seconds=-1)


@pytest.mark.asyncio
async def test_a_run_longer_than_its_interval_runs_the_script_once(monkeypatch):
    """#1359 review (owed demand): script INVOCATION count, not agent
    fires - a silent 6-minute run under a 5-minute interval is ticked
    again only after the completion-derived slot, so the script runs
    exactly once across the overlap window."""
    agent, sent = await _mk_agent_and_sentinel(
        next_fire_at=(datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds"),
    )
    invocations = []
    # Truncated to whole seconds: the slot write stores seconds, so an    # untruncated entry would shave sub-second crumbs off the margin.    entry = (datetime.now() - timedelta(minutes=10)).replace(microsecond=0)

    async def slow_script(scoped):
        invocations.append(1)
        # The clock steps INSIDE the run: the entry stamp is pinned, the
        # completion lands 6 minutes later. An entry-stamped slot would
        # be already overdue and the next tick would re-run the script.
        clock.step(timedelta(minutes=6))
        return {"exit_code": 0, "output": "quiet", "timed_out": False,
                "truncated": False}

    clock = _set_clock(monkeypatch, entry, timedelta(minutes=6))
    monkeypatch.setattr(sched, "_run_sentinel_script", slow_script)
    if True:
        # Tick 1 dispatches the 6-minute run (silent -> no wake). The run
        # completes with the clock jumped to entry + 6 min.
        await _tick_and_drain(entry + timedelta(seconds=5))
        assert invocations == [1]
        row = await get_sentinel(sent["id"])
        slot = datetime.fromisoformat(row["next_fire_at"])
        assert slot >= entry + timedelta(minutes=11, seconds=-1)
        # Two more ticks inside the overlap window (the real clock barely
        # moved): the completion-derived slot is future, so NOTHING
        # re-fires - the script ran exactly once.
        await _tick_and_drain(datetime.now())
        await _tick_and_drain(datetime.now())
        assert invocations == [1]
