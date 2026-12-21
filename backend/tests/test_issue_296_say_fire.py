"""Scheduled-fire spoken briefings (issue #296) — the consumption half.

Generation and relay are correct end to end: run_agent emits
{"type": "say", "text": ...} per briefing and the fire's _tape_append
relays it into the tape buffer with text intact.

#1139 retired the fire-SPEECH feature: scheduled agents v1 never speak
(the AgentSayWatcher and the per-agent say_mode policy are gone). What
remains guarded here is the readable-text path — the briefing text still
reaches the tape (and with it the pinned chat) as text:

- the fire relay must keep say text on the tape (a whitelist regression
  would reintroduce #296's "bare type tag" drop);
- the say_mode knob is retired from the API: a body still sending it
  gets a 400 (the stored column stays as dead data — no migration).

The frontend text path (tape render) is covered by
src/issue296SayFire.test.tsx.
"""
import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import (
    create_agent,
    create_conversation,
    get_agent,
    get_messages,
)


def uuid_hex():
    return uuid.uuid4().hex[:12]


def make_agent(workspace="C:/ws", name="nightly", prompt="summarize commits", **kw):
    """Row dict shaped like the API layer's create payload (mirrors
    test_scheduler's helper)."""
    import json

    fields = {
        "id": uuid_hex(),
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


async def drain_pending(max_wait=1.0):
    for _ in range(int(max_wait / 0.01)):
        await asyncio.sleep(0.01)


# ------------------------------------------------------------- fire relay


@pytest.mark.asyncio
async def test_fire_relays_say_text_to_tape(fake_model, tmp_path):
    """The one thing #296's reporter observed missing upstream of speech:
    a fired run's say briefing must reach the tape WITH its text. The
    maintainer triage note verified this already works; this test is the
    regression lock (a _TAPE_FIELDS whitelist drop reintroduces #296's
    'bare {"type":"say"}' silently)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    agent_row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv,
        prompt="summarize commits",
    ))
    fake_model.append([
        {"type": "content", "text": "Working. <say>Run finished, all green.</say>"},
        {"type": "finish"},
    ])
    from backend.tests.test_scheduler import queue_event

    await queue_event(agent_row)
    await sched.drain_agent(agent_row["id"])
    await drain_pending()

    snapshot = sched.tape_snapshot(conv)
    events = snapshot["events"]
    saved = snapshot["persisted_text"]
    rows = await get_messages(conv)
    assert any(row["id"] == saved["row_id"] and row["role"] == "assistant" for row in rows)
    assert all(e["tape_seq"] <= saved["seq"] for e in events if e["type"] == "text")
    says = [e for e in events if e.get("type") == "say"]
    assert says, "say event never reached the tape — #296 regressed upstream of speech"
    assert says[0].get("text"), (
        "say event lost its text on the tape — a _TAPE_FIELDS whitelist "
        "drop would make the briefing unrenderable and unspeakable"
    )


# ------------------------------------------- say_mode retired (#1139) rails


def _client():
    from backend.main import app

    return TestClient(app)


def _agent_body(**kw):
    base = {
        "name": "say mode",
        "prompt": "p",
        "schedule_type": "interval",
        "schedule_spec": {"minutes": 30},
    }
    base.update(kw)
    return base


def test_api_rejects_retired_fire_fields():
    """#1139: the retired knobs (say_mode and friends) are gone from the
    agent body — a client still sending one is rejected with a 400 (the
    issue's contract), never a silent ignore. The stored columns stay as
    dead data."""
    with _client() as c:
        r = c.post("/api/agents", json=_agent_body(say_mode="arrival"))
        assert r.status_code == 400, f"say_mode must be a 400, got {r.status_code}"
        for field, value in (
            ("approval_policy", "autonomous"),
            ("memory_enabled", False),
            ("allow_ask_user", True),
            ("retention", 5),
        ):
            r = c.post("/api/agents", json=_agent_body(**{field: value}))
            assert r.status_code == 400, f"{field} must be rejected with 400"


def test_unrelated_validation_error_stays_422():
    """Only the retired-field rejections are mapped to 400; any other
    validation error (a missing required field) keeps FastAPI's 422."""
    with _client() as c:
        r = c.post("/api/agents", json={"prompt": "p"})  # no name
        assert r.status_code == 422


def test_retired_fields_rejected_on_patch_too():
    with _client() as c:
        r = c.post("/api/agents", json=_agent_body())
        assert r.status_code == 200
        aid = r.json()["id"]
        r = c.patch(f"/api/agents/{aid}", json=_agent_body(say_mode="visible"))
        assert r.status_code == 400, f"say_mode must be a 400 on PATCH too, got {r.status_code}"


def test_malformed_json_body_stays_422():
    """#1139 review round: the agent routes parse the body by hand, and a
    manual request.json() raises JSONDecodeError instead of FastAPI's
    auto-parse 422. Malformed (and empty) bodies must keep the 422 on
    BOTH routes - never a 500."""
    with _client() as c:
        for method, url in (("post", "/api/agents"),):
            r = getattr(c, method)(url, content=b'{"name": "x",,}',
                                   headers={"Content-Type": "application/json"})
            assert r.status_code == 422, f"malformed body on POST must be 422, got {r.status_code}"
            r = getattr(c, method)(url, content=b"",
                                   headers={"Content-Type": "application/json"})
            assert r.status_code == 422, f"empty body on POST must be 422, got {r.status_code}"
        r = c.post("/api/agents", json=_agent_body())
        assert r.status_code == 200
        aid = r.json()["id"]
        r = c.patch(f"/api/agents/{aid}", content=b'{"name": "x",,}',
                    headers={"Content-Type": "application/json"})
        assert r.status_code == 422, f"malformed body on PATCH must be 422, got {r.status_code}"
        r = c.patch(f"/api/agents/{aid}", content=b"",
                    headers={"Content-Type": "application/json"})
        assert r.status_code == 422, f"empty body on PATCH must be 422, got {r.status_code}"
