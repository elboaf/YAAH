"""#1376 - a one-shot "Run now" on a busy agent chat must not rewrite
next_fire_at (the #199 contract), and the busy collision must not read as a
hard failed run: the one-shot API form answers 202 {ok, busy}, while the
regular run-now keeps its 409. The regular fire's busy postpone (the
schedule's retry slot) stays pinned by test_scheduler.py's
test_one_shot_still_postpones_when_busy."""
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
    update_agent,
)


def uuid_hex():
    import uuid

    return uuid.uuid4().hex[:12]


def make_agent(workspace="C:/ws", name="nightly", **kw):
    fields = {
        "id": kw.pop("id", None) or uuid_hex(),
        "workspace": workspace,
        "name": name,
        "prompt": "summarize commits",
        "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 30}),
        "approval_policy": "sandbox-only",
        "enabled": 1,
        "memory_enabled": 1,
    }
    fields.update(kw)
    return fields


@pytest.mark.asyncio
async def test_one_shot_busy_leaves_parked_slot_untouched(tmp_path, monkeypatch):
    """The issue's repro: a paused agent with a parked slot, chat busy,
    one_shot fire -> 'busy' outcome, model never reached, parked slot
    unchanged."""
    conv = await create_conversation("agent chat", chat_type="agent")
    aid = f"busyos{uuid_hex()}"
    parked = "2099-01-01T00:00:00"
    await create_agent({
        "id": aid, "workspace": str(tmp_path), "name": "n",
        "prompt": "p", "schedule_type": "interval",
        "schedule_spec": json.dumps({"minutes": 30}), "enabled": 0,
        "conversation_id": conv,
        "next_fire_at": parked,
    })
    hang = asyncio.Event()
    calls = []

    async def hang_chat(messages, tools=None, stream=True, model="", effort=""):
        calls.append(1)
        await hang.wait()
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(loop.model_client, "chat", hang_chat)
    loop._running_convs.add(conv)
    try:
        out = await sched.fire_agent(await get_agent(aid), one_shot=True)
        assert out == "busy"
        assert len(calls) == 0, "the one-shot reached the model"
        row = await get_agent(aid)
        assert row["next_fire_at"] == parked, (
            "a one-shot busy postpone rewrote the paused agent's parked slot"
        )
    finally:
        loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_regular_busy_still_postpones(tmp_path):
    """The regular fire keeps the busy postpone: a busy collision parks the
    retry slot BUSY_RETRY_SECONDS out."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))
    await update_agent(row["id"], {"next_fire_at": "2099-01-01T00:00:00"})
    loop._running_convs.add(conv)
    try:
        before = datetime.now()
        assert await sched.fire_agent(await get_agent(row["id"])) == "busy"
        after = datetime.now()
        slot = datetime.fromisoformat((await get_agent(row["id"]))["next_fire_at"])
        assert before + timedelta(seconds=55) <= slot <= after + timedelta(
            seconds=sched.BUSY_RETRY_SECONDS + 5)
    finally:
        loop._running_convs.discard(conv)


@pytest.mark.asyncio
async def test_api_one_shot_busy_is_202_regular_is_409(tmp_path, monkeypatch):
    """#1376: POST /run?one_shot=true on a busy chat answers 202 -- not
    the hard 409. #1382: the regular run-now on the same busy chat ALSO
    answers 202 now -- busy is no longer a refusal; the run is queued."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(
        workspace=str(tmp_path), conversation_id=conv))

    async def fake_run(cid, prompt, workspace, **kw):
        return
        yield  # pragma: no cover

    monkeypatch.setattr(loop, "run_agent", fake_run)
    loop._running_convs.add(conv)
    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://t") as c:
            r = await c.post(f"/api/agents/{row['id']}/run?one_shot=true")
            assert r.status_code == 202, r.text
            body = r.json()
            assert body["ok"] is True and body["queued"] is True
            assert "mid-turn" in body["detail"]
            r = await c.post(f"/api/agents/{row['id']}/run")
            assert r.status_code == 202
            assert r.json()["queued"] is True
    finally:
        loop._running_convs.discard(conv)
