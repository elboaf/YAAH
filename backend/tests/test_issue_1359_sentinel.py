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
import json
import uuid
from datetime import datetime, timedelta

import pytest

from backend.agent import scheduler as sched
from backend.db.database import (
    create_agent,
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
    await sched._tick_sentinels(datetime.now() + timedelta(seconds=5))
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
    await sched._tick_sentinels(datetime.now() + timedelta(seconds=5))
    assert len(calls) == 1
    fired_agent, kw = calls[0]
    assert fired_agent["conversation_id"] == agent["conversation_id"]
    assert kw.get("one_shot") is True  # the agent's schedule never advances
    payload = fired_agent["prompt"]
    assert payload.startswith("[sentinel ci watch] signal")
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
    await sched._tick_sentinels(datetime.now() + timedelta(seconds=5))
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
        await sched._tick_sentinels(now)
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
    await sched._tick_sentinels(datetime.now() + timedelta(seconds=5))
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
    await sched._tick_sentinels(now)
    assert len(calls) == 1
    await update_sentinel(sent["id"], {
        "next_fire_at": (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds"),
    })
    await sched._tick_sentinels(datetime.now() + timedelta(seconds=5))
    assert len(calls) == 1  # suppressed, not re-fired
    row = await get_sentinel(sent["id"])
    assert row["suppressed_count"] == 1
    # A DIFFERENT payload fires again and resets the dampening hash.
    _patch_script(monkeypatch, {"exit_code": 2, "output": "new failure",
                                "timed_out": False, "truncated": False})
    await update_sentinel(sent["id"], {
        "next_fire_at": (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds"),
    })
    await sched._tick_sentinels(datetime.now() + timedelta(seconds=5))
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
        await sched._tick_sentinels(datetime.now() + timedelta(seconds=5))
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