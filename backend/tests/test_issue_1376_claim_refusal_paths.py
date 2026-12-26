"""#1376 review round: the two claim-refusal paths must settle honestly.

CodeRabbit's finding on PR #1385: fire_agent's pre-check answered
"started", but run_agent refused the claim during fire_agent's awaits.
Two refusal kinds exist and both must be visible to the caller and the
row settle:

1. kind="busy" -- an interactive turn won the claim race. The settle
   records busy_missed (#1373); the run-now endpoint must ALSO see the
   collision, so fire_agent returns "busy" and a one-shot answers
   202 {ok, busy} instead of a silent {"ok": true}.
2. kind="claim_refused" -- a remote edit lease held the conversation.
   run_agent yields it with fatal=False and no run-level verdict, so
   without handling it the fire settled "ok" without ever running. It
   now rides the same miss discipline as the busy race and settles
   "lease_missed".
"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from backend.agent import loop
from backend.agent import scheduler as sched
from backend.db.database import (
    create_agent,
    create_conversation,
    get_agent,
)


def uuid_hex():
    import uuid

    return uuid.uuid4().hex[:12]


def make_agent(conv, **kw):
    fields = {
        "id": kw.pop("id", None) or uuid_hex(),
        "workspace": "C:/ws",
        "name": "n",
        "prompt": "p",
        "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 30}),
        "approval_policy": "sandbox-only",
        "enabled": 1,
        "memory_enabled": 1,
        "conversation_id": conv,
        "next_fire_at": datetime.now().isoformat(timespec="seconds"),
    }
    fields.update(kw)
    return fields


def _install_busy_refusal_mid_await(monkeypatch, conv):
    """Mirror run_agent's busy refusal: the conversation is claimed during
    fire_agent's awaits (list_instructions runs after the pre-check), so
    run_agent yields kind=busy, fatal=False, and returns without running."""

    async def fake_run(cid, prompt, workspace, **kw):
        if loop.agent_is_running(cid):
            yield json.dumps({
                "type": "error",
                "message": "a turn is already running in this conversation",
                "fatal": False,
                "kind": "busy",
            })
            return
        yield json.dumps({"type": "text", "text": "hi"})

    orig_li = sched.list_instructions

    async def claim_mid_fire(aid):
        loop._running_convs.add(conv)  # the interactive turn claims
        return await orig_li(aid)

    monkeypatch.setattr(sched, "list_instructions", claim_mid_fire)
    monkeypatch.setattr(loop, "run_agent", fake_run)


def _install_lease_refusal(monkeypatch, conv):
    """Mirror run_agent's lease refusal: a remote edit lease is active, so
    the claim raises RemoteProtocolError("lease_held") and run_agent yields
    kind=claim_refused, fatal=False, with NO run-level verdict."""

    async def fake_run(cid, prompt, workspace, **kw):
        yield json.dumps({
            "type": "error",
            "message": "a remote edit lease is active in this conversation",
            "fatal": False,
            "kind": "claim_refused",
        })
        return

    monkeypatch.setattr(loop, "run_agent", fake_run)


async def _drain():
    for _ in range(150):
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_late_busy_refusal_returns_busy_and_settles_busy_missed(
    monkeypatch
):
    """A one-shot whose claim race refuses mid-awaits: fire_agent answers
    "busy" (the endpoint turns that into 202 {ok, busy} for a one-shot),
    and the row settles busy_missed -- never "ok", never "started"."""
    conv = await create_conversation("agent chat", chat_type="agent")
    parked = (datetime.now() + timedelta(hours=2)).isoformat(timespec="seconds")
    row = await create_agent(make_agent(conv, enabled=0, next_fire_at=parked))
    _install_busy_refusal_mid_await(monkeypatch, conv)
    try:
        outcome = await sched.fire_agent(await get_agent(row["id"]),
                                        one_shot=True)
        assert outcome == "busy", (
            f"a late busy refusal returned {outcome!r}, not 'busy'"
        )
        await _drain()
        row2 = await get_agent(row["id"])
        assert row2["last_status"] == "busy_missed"
        assert row2["next_fire_at"] == parked, (
            "the one-shot's slot must stay untouched (#199)"
        )
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_regular_late_busy_refusal_still_settles_busy_missed(monkeypatch):
    """The regular fire's late busy refusal: fire_agent answers "busy"
    (the endpoint's 409 shape), the row settles busy_missed, and the slot
    is postponed instead of rolled forward as success."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv))
    _install_busy_refusal_mid_await(monkeypatch, conv)
    try:
        outcome = await sched.fire_agent(await get_agent(row["id"]))
        assert outcome == "busy"
        await _drain()
        row2 = await get_agent(row["id"])
        assert row2["last_status"] == "busy_missed"
        nxt = datetime.fromisoformat(row2["next_fire_at"])
        lower = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS - 5)
        upper = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS + 10)
        assert lower <= nxt <= upper
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_lease_refusal_settles_lease_missed_not_ok(monkeypatch):
    """A remote edit lease refusing the claim mid-race: the fire never ran,
    so it must NOT settle "ok" -- it settles "lease_missed", keeps its
    retry budget, and postpones the slot like any other missed fire."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, id="leaseos1"))
    _install_lease_refusal(monkeypatch, conv)

    outcome = await sched.fire_agent(await get_agent(row["id"]))
    assert outcome == "started"  # the claim verdict is not part of the return
    await _drain()

    row2 = await get_agent(row["id"])
    assert row2["last_status"] == "lease_missed", (
        f"a lease-refused fire settled {row2['last_status']!r}"
    )
    assert row2["last_finished_at"], "the miss must be timestamped"
    state = sched._retry_state.get(row["id"])
    assert state is not None, "a missed fire must not pop the retry state"
    assert state["attempts"] == 0, "a missed fire must not consume a retry"
    nxt = datetime.fromisoformat(row2["next_fire_at"])
    lower = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS - 5)
    upper = datetime.now() + timedelta(seconds=sched.BUSY_RETRY_SECONDS + 10)
    assert lower <= nxt <= upper
    sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_lease_refusal_one_shot_settles_lease_missed_keeps_slot(
    monkeypatch
):
    """#199 discipline on the lease miss: a one-shot refused by the lease
    settles "lease_missed" and never touches the schedule slot."""
    conv = await create_conversation("agent chat", chat_type="agent")
    parked = (datetime.now() + timedelta(hours=2)).isoformat(timespec="seconds")
    row = await create_agent(make_agent(conv, id="leaseos2",
                                        enabled=0, next_fire_at=parked))
    _install_lease_refusal(monkeypatch, conv)

    await sched.fire_agent(await get_agent(row["id"]), one_shot=True)
    await _drain()

    row2 = await get_agent(row["id"])
    assert row2["last_status"] == "lease_missed"
    assert row2["next_fire_at"] == parked, (
        "a one-shot lease miss must not touch the schedule (#199)"
    )


@pytest.mark.asyncio
async def test_api_one_shot_late_busy_refusal_is_202(monkeypatch):
    """Caller-visible outcome: POST /run?one_shot=true whose claim race
    refuses mid-awaits answers 202 {ok, busy, detail} -- the same honest
    collision shape as the pre-check busy path, not a silent {"ok": true}."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, id="api1376", enabled=0))
    _install_busy_refusal_mid_await(monkeypatch, conv)
    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://t") as c:
            r = await c.post(f"/api/agents/{row['id']}/run?one_shot=true")
            assert r.status_code == 202, r.text
            body = r.json()
            assert body["ok"] is True and body["busy"] is True
            assert "mid-turn" in body["detail"]
        await _drain()
        row2 = await get_agent(row["id"])
        assert row2["last_status"] == "busy_missed"
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)