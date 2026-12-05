"""Thin-client host surface for the Android app (#842).

A thin client has no agent, no model, and no tools. It is a screen and a
keyboard for a desktop YAAH. So a turn it sends must run ON THE DESKTOP,
through the same local agent loop the desktop window uses.

Before these routes the app called ``/api/remote/devices/local/turns/{id}``.
That route runs the model on the CALLER and asks an OWNER for a lease, and no
session is ever registered under the id ``local``. The turn failed inside the
stream with ``remote owner 'local' is not connected`` under an HTTP 200, so the
phone showed no error and the desktop showed no run.

Tested through the real app with the remote-peer marker header, so the
passphrase guard and the namespace gates run exactly as they do for the phone.
"""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import remote as remote_mod
from backend.agent.config import load_config, save_config
from backend.main import app

PASSPHRASE = "thin-client-secret"
HEADERS = {"X-Yaah-Remote": "1", "X-Yaah-Passphrase": PASSPHRASE}


@pytest.fixture
def _host():
    """Set a passphrase, start with no remote sessions, restore config after."""
    remote_mod.clear_remote()
    saved = load_config()
    save_config({"remote": {"passphrase": PASSPHRASE}})
    yield
    remote_mod.clear_remote()
    save_config(saved)


@pytest.fixture
def _no_running():
    """Start and end with no local run claims, whatever the test did."""
    from backend.agent import loop

    before = set(loop._running_convs)
    loop._running_convs.clear()
    yield
    loop._running_convs.clear()
    loop._running_convs.update(before)


async def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _stub_runner(monkeypatch, events, *, hold_open=False):
    """Replace run_agent with a generator that records its call, emits
    ``events``, and holds the run claim the way the real runner does (so the
    running/cancel routes read a claim this process actually holds)."""
    from backend.agent import loop

    calls = []

    async def fake_run_agent(conversation_id, user_text, workspace, **kwargs):
        calls.append({
            "conversation_id": conversation_id,
            "message": user_text,
            "workspace": workspace,
            **kwargs,
        })
        loop._running_convs.add(conversation_id)
        try:
            for event in events:
                yield event
            if hold_open:
                await asyncio.sleep(30)
        finally:
            loop._running_convs.discard(conversation_id)

    monkeypatch.setattr("backend.main.run_agent", fake_run_agent)
    return calls


# ---- create conversation ----------------------------------------------------


@pytest.mark.asyncio
async def test_thin_client_creates_a_conversation_in_a_workspace(_host):
    from backend.db.database import get_conversation

    async with await _client() as c:
        res = await c.post(
            "/api/remote/host/conversations",
            json={"title": "Phone chat", "workspace": "C:\\Users\\me\\repo"},
            headers=HEADERS,
        )
    assert res.status_code == 200, res.text
    cid = res.json()["id"]

    row = await get_conversation(cid)
    assert row is not None, "the new conversation must be stored on the host"
    assert row["title"] == "Phone chat"
    assert row["workspace"] == "C:\\Users\\me\\repo"


@pytest.mark.asyncio
async def test_thin_client_creates_a_default_workspace_conversation(_host):
    from backend.db.database import get_conversation

    async with await _client() as c:
        res = await c.post(
            "/api/remote/host/conversations", json={"title": "No folder"},
            headers=HEADERS,
        )
    assert res.status_code == 200, res.text
    row = await get_conversation(res.json()["id"])
    # No workspace sent = the Default pseudo-workspace (NULL), the same
    # meaning the desktop's POST /api/conversations gives it.
    assert row is not None and not row["workspace"]


@pytest.mark.asyncio
async def test_thin_client_create_refuses_a_wrong_passphrase(_host):
    async with await _client() as c:
        res = await c.post(
            "/api/remote/host/conversations",
            json={"title": "intruder"},
            headers={"X-Yaah-Remote": "1", "X-Yaah-Passphrase": "wrong"},
        )
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_thin_client_create_refuses_a_host_with_no_passphrase():
    save_config({"remote": {"passphrase": ""}})
    try:
        async with await _client() as c:
            res = await c.post(
                "/api/remote/host/conversations", json={"title": "x"},
                headers={"X-Yaah-Remote": "1", "X-Yaah-Passphrase": ""},
            )
        # No passphrase configured = remote access stays off entirely. The
        # new surface must not be the way around that.
        assert res.status_code == 401
        assert "no passphrase set" in res.json()["detail"]
    finally:
        save_config({"remote": {"passphrase": ""}})


# ---- start a turn -----------------------------------------------------------


@pytest.mark.asyncio
async def test_thin_client_turn_runs_the_host_agent_loop(_host, monkeypatch):
    """The send must reach the HOST's agent loop with the host conversation's
    own workspace. This is the defect the user saw: a send that started no
    run on the desktop."""
    from backend.db.database import create_conversation

    cid = await create_conversation("Phone chat", "C:\\Users\\me\\repo")
    calls = _stub_runner(monkeypatch, ['{"type": "text", "text": "hi"}\\n',
                                       '{"type": "done"}\\n'])

    async with await _client() as c:
        res = await c.post(
            f"/api/remote/host/conversations/{cid}/turns",
            json={"message": "list the files"}, headers=HEADERS,
        )
        assert res.status_code == 200, res.text
        body = await res.aread()

    # The run went through the local loop, for this conversation, with this
    # message, inside the chat's own workspace.
    assert len(calls) == 1, calls
    assert calls[0]["conversation_id"] == cid
    assert calls[0]["message"] == "list the files"
    assert calls[0]["workspace"] == "C:\\Users\\me\\repo"
    # The caller did not pin a model: the chat's own pinned model is used.
    assert calls[0]["model_override"] == ""
    # The stream is the desktop's event stream, read by the phone.
    assert b'"type": "text"' in body and b'"type": "done"' in body


@pytest.mark.asyncio
async def test_thin_client_turn_honours_an_explicit_model_pick(_host, monkeypatch):
    from backend.db.database import create_conversation

    cid = await create_conversation("Phone chat", "C:\\repo", model="prov-a::m1")
    calls = _stub_runner(monkeypatch, ['{"type": "done"}\\n'])

    async with await _client() as c:
        res = await c.post(
            f"/api/remote/host/conversations/{cid}/turns",
            json={"message": "hi", "model_override": "prov-b::m2"},
            headers=HEADERS,
        )
    assert res.status_code == 200, res.text
    assert calls[0]["model_override"] == "prov-b::m2"


@pytest.mark.asyncio
async def test_thin_client_turn_resolves_an_agent_pinned_chat_through_its_agent(_host, monkeypatch):
    """An agent-pinned chat must run on the agent's model/effort, exactly like
    the desktop turn route. The conversation row stores empty model/effort for
    these chats, so resolving from the row alone would fall back to the global
    defaults and ignore the agent's settings."""
    import uuid

    from backend.db.database import (
        create_agent,
        create_conversation,
        get_agent_for_conversation,
    )
    from backend.tests.test_scheduler import make_agent

    cid = await create_conversation("agent chat", chat_type="agent", model="", effort="")
    await create_agent(make_agent(
        workspace="C:/ws",
        conversation_id=cid,
        model="groq::llama-3.3-70b",
        effort="high",
        subagent_model="groq::llama-3.3-70b",
    ))
    calls = _stub_runner(monkeypatch, ['{"type": "done"}\n'])

    async with await _client() as c:
        res = await c.post(
            f"/api/remote/host/conversations/{cid}/turns",
            json={"message": "hi"}, headers=HEADERS,
        )
    assert res.status_code == 200, res.text
    assert len(calls) == 1, calls
    assert calls[0]["model_override"] == "groq::llama-3.3-70b"
    assert calls[0]["effort_override"] == "high"
    assert calls[0]["subagent_scope"] == "groq::llama-3.3-70b"
    # The agent that owns the chat must still be the one resolved.
    assert (await get_agent_for_conversation(cid))["conversation_id"] == cid


@pytest.mark.asyncio
async def test_thin_client_turn_404s_for_an_unknown_conversation(_host, monkeypatch):
    calls = _stub_runner(monkeypatch, [])
    async with await _client() as c:
        res = await c.post(
            "/api/remote/host/conversations/987654/turns",
            json={"message": "hi"}, headers=HEADERS,
        )
    assert res.status_code == 404
    assert res.json()["detail"] == "conversation not found"
    assert calls == [], "an unknown conversation must not start a run"


@pytest.mark.asyncio
async def test_thin_client_turn_409s_while_a_run_is_live(_host, _no_running, monkeypatch):
    from backend.agent import loop
    from backend.db.database import create_conversation

    cid = await create_conversation("Phone chat", "C:\\repo")
    calls = _stub_runner(monkeypatch, [])
    # A run is already in flight for this chat (started from the desktop
    # window, say). A second send must be refused, not interleaved.
    loop._running_convs.add(cid)
    try:
        async with await _client() as c:
            res = await c.post(
                f"/api/remote/host/conversations/{cid}/turns",
                json={"message": "second"}, headers=HEADERS,
            )
    finally:
        loop._running_convs.discard(cid)
    assert res.status_code == 409
    assert res.json()["detail"] == "conversation already running"
    assert calls == []


@pytest.mark.asyncio
async def test_thin_client_turn_refuses_a_wrong_passphrase(_host, monkeypatch):
    calls = _stub_runner(monkeypatch, [])
    async with await _client() as c:
        res = await c.post(
            "/api/remote/host/conversations/1/turns",
            json={"message": "hi"},
            headers={"X-Yaah-Remote": "1", "X-Yaah-Passphrase": "nope"},
        )
    assert res.status_code == 401
    assert calls == [], "a refused request must never start a run"


# ---- running state and cancel -----------------------------------------------


@pytest.mark.asyncio
async def test_running_reports_a_live_host_run_and_cancel_stops_it(_host, _no_running, monkeypatch):
    from backend.agent import loop

    cid = 4242
    seen = []
    monkeypatch.setattr(loop, "cancel_agent", seen.append)

    async with await _client() as c:
        # No run yet.
        assert (await c.get("/api/remote/host/running", headers=HEADERS)).json() == {
            "running": []
        }

        # Cancel before any run: still ok (the desktop route answers the
        # same way), and the loop is told the id.
        res = await c.post(f"/api/remote/host/conversations/{cid}/cancel", headers=HEADERS)
        assert res.status_code == 200 and res.json() == {"ok": True}
        assert seen == [cid]

        # A run goes live: the running list names THIS host's local id, so
        # the phone can flip its send control to a stop control.
        loop._running_convs.add(cid)
        try:
            res = await c.get("/api/remote/host/running", headers=HEADERS)
            assert res.status_code == 200
            assert res.json()["running"] == [cid]
        finally:
            loop._running_convs.discard(cid)


@pytest.mark.asyncio
async def test_running_and_cancel_refuse_a_wrong_passphrase(_host, monkeypatch):
    from backend.agent import loop

    seen = []
    monkeypatch.setattr(loop, "cancel_agent", seen.append)
    bad = {"X-Yaah-Remote": "1", "X-Yaah-Passphrase": "nope"}
    async with await _client() as c:
        assert (await c.get("/api/remote/host/running", headers=bad)).status_code == 401
        assert (
            await c.post("/api/remote/host/conversations/1/cancel", headers=bad)
        ).status_code == 401
    assert seen == [], "a refused cancel must not stop a run"


# ---- the gates that must still hold -----------------------------------------


@pytest.mark.asyncio
async def test_old_devices_local_turn_route_still_starts_no_host_run(_host, monkeypatch):
    """Guards the diagnosis: the route the app used before cannot run a turn
    here. No session is registered as 'local', so it must fail, and it must
    NOT fall through to the local agent loop.

    Since #1020 the refusal is the namespace's up-front 404/503 (no session
    is ever saved under the id 'local'), not a 200 with an error inside the
    stream — the in-stream shape was the defect #1020 fixed. What this test
    still guards is unchanged: the legacy route runs nothing on this host.
    """
    from backend.db.database import create_conversation

    cid = await create_conversation("Phone chat", "C:\\repo")
    local_calls = _stub_runner(monkeypatch, [])

    async with await _client() as c:
        res = await c.post(
            f"/api/remote/devices/local/turns/{cid}",
            json={"message": "hi", "workspace": "C:\\repo"}, headers=HEADERS,
        )
        assert res.status_code == 404
        assert res.json()["detail"] == "remote device not found"

    assert local_calls == [], "the local agent loop must never be reached this way"


@pytest.mark.asyncio
async def test_thin_client_still_cannot_use_the_local_agent_routes(_host, monkeypatch):
    """The new surface is a set of specific host-owned routes. It does not
    open the raw local agent namespace to a remote peer."""
    calls = _stub_runner(monkeypatch, [])
    async with await _client() as c:
        res = await c.post(
            "/api/agent/731", json={"message": "hi", "workspace": ""}, headers=HEADERS,
        )
        assert res.status_code == 409
        assert res.json()["detail"]["code"] == "remote_turns_not_enabled"
    assert calls == []


# ---- #1017: the turn-control routes validate device + conversation ---------


@pytest.mark.asyncio
async def test_turn_answer_and_cancel_refuse_an_unknown_device(_host, monkeypatch):
    """#1017: an unknown host_id is refused like the sibling routes
    (404), never a silent ok:true - and it must not reach the local
    pending-answer registry or the run runner at all."""
    from backend.agent import loop
    from backend.agent import remote_runner as rr

    seen = []

    async def fake_cancel(host_id, conversation_id):
        seen.append((host_id, conversation_id))
        return False

    monkeypatch.setattr(rr, "remote_runs_cancel", fake_cancel)
    fut = asyncio.get_running_loop().create_future()
    loop._pending_answers["42:call-1"] = fut
    try:
        async with await _client() as c:
            res = await c.post(
                "/api/remote/devices/NOT-MY-DEVICE/turns/42/answer",
                json={"call_id": "call-1", "answer": "injected by a peer"},
                headers=HEADERS,
            )
            assert res.status_code == 404, res.text
            assert not fut.done(), "an unknown device must not settle a local future"
            res = await c.post(
                "/api/remote/devices/NOT-MY-DEVICE/turns/42/cancel",
                headers=HEADERS,
            )
            assert res.status_code == 404, res.text
        assert seen == [], "the runner must not be invoked for an unknown device"
    finally:
        loop._pending_answers.pop("42:call-1", None)


@pytest.mark.asyncio
async def test_turn_answer_and_cancel_refuse_a_conversation_the_device_does_not_own(
    _host, _reset_saved_devices, monkeypatch,
):
    """#1017: a KNOWN device still cannot answer or cancel a conversation
    that does not belong to it - the conversation_id must resolve against
    the device's own cached remote-conversation store."""
    from backend.agent import loop, remote as remote_mod
    from backend.agent import remote_runner as rr
    from backend.db.database import upsert_remote_conversation

    host_id = "owned-host"
    save_config({"remote_devices": [{"host_id": host_id, "url": "http://host"}]})
    await upsert_remote_conversation(
        host_id,
        {"id": "conv-owned", "title": "Mine", "workspace": "remote:x:/w"},
        [],
    )
    remote_mod.clear_remote()

    seen = []

    async def fake_cancel(hid, cid):
        seen.append((hid, cid))
        return False

    monkeypatch.setattr(rr, "remote_runs_cancel", fake_cancel)
    fut = asyncio.get_running_loop().create_future()
    loop._pending_answers["conv-stolen:call-1"] = fut
    try:
        async with await _client() as c:
            res = await c.post(
                f"/api/remote/devices/{host_id}/turns/conv-stolen/answer",
                json={"call_id": "call-1", "answer": "not mine"},
                headers=HEADERS,
            )
            assert res.status_code == 404, res.text
            assert not fut.done(), "an unowned conversation must not settle a future"
            res = await c.post(
                f"/api/remote/devices/{host_id}/turns/conv-stolen/cancel",
                headers=HEADERS,
            )
            assert res.status_code == 404, res.text
        assert seen == [], "the runner must not be invoked for an unowned conversation"
    finally:
        loop._pending_answers.pop("conv-stolen:call-1", None)


@pytest.mark.asyncio
async def test_turn_answer_happy_path_still_works_for_an_owned_conversation(
    _host, _reset_saved_devices,
):
    """The desktop UI consumes both routes: a known device answering its
    OWN parked conversation must keep working (409 when nothing is
    parked, never a 404)."""
    from backend.agent import remote as remote_mod
    from backend.db.database import upsert_remote_conversation

    host_id = "happy-host"
    save_config({"remote_devices": [{"host_id": host_id, "url": "http://host"}]})
    await upsert_remote_conversation(
        host_id,
        {"id": "conv-1", "title": "Mine", "workspace": "remote:x:/w"},
        [],
    )
    remote_mod.clear_remote()
    async with await _client() as c:
        res = await c.post(
            f"/api/remote/devices/{host_id}/turns/conv-1/answer",
            json={"call_id": "call-x", "answer": "yes"},
            headers=HEADERS,
        )
        # No pending question: the honest 409, not a 404.
        assert res.status_code == 409, res.text
        res = await c.post(
            f"/api/remote/devices/{host_id}/turns/conv-1/cancel",
            headers=HEADERS,
        )
        assert res.status_code == 200
        assert res.json() == {"ok": True, "cancelled": False}


@pytest.mark.asyncio
async def test_peer_cached_numeric_id_cannot_settle_a_local_future(
    _host, _reset_saved_devices,
):
    """#1017 review finding: the ownership check passes on the device's
    CACHED conversation store - and the peer chooses those ids via
    upsert_remote_conversation. A peer caching its conversation as "42"
    used to reach resolve_answer's bare numeric key and settle a LOCAL
    conversation 42's pending future with the peer's text. Remote waits
    now register under the owner-qualified key, so the collision cannot
    happen: the local future stays unsettled and the route answers the
    honest 409 (nothing parked for THIS owner+conversation)."""
    from backend.agent import loop, remote as remote_mod
    from backend.db.database import upsert_remote_conversation

    host_id = "numeric-host"
    save_config({"remote_devices": [{"host_id": host_id, "url": "http://host"}]})
    await upsert_remote_conversation(
        host_id,
        {"id": "42", "title": "Peer's conv", "workspace": "remote:x:/w"},
        [],
    )
    remote_mod.clear_remote()

    # A LOCAL conversation 42 is parked on an ask_user future.
    fut = asyncio.get_running_loop().create_future()
    loop._pending_answers["42:call-1"] = fut
    try:
        async with await _client() as c:
            res = await c.post(
                f"/api/remote/devices/{host_id}/turns/42/answer",
                json={"call_id": "call-1", "answer": "injected by a peer"},
                headers=HEADERS,
            )
            assert res.status_code == 409, res.text
            assert not fut.done(), (
                "a peer-cached numeric id settled a LOCAL future - the "
                "owner-qualified key did not hold"
            )
            assert loop._pending_answers["42:call-1"] is fut
    finally:
        loop._pending_answers.pop("42:call-1", None)


@pytest.mark.asyncio
async def test_remote_parked_answer_resolves_through_the_qualified_key(
    _host, _reset_saved_devices,
):
    """The twin of the collision test: a wait parked WITH an owner (the
    remote runner's shape) IS answerable through the route - the key just
    moved. This pins that the hardening did not brick the happy path at
    the registry level (the route-level happy path is the 409 test above)."""
    from backend.agent import loop

    loop._pending_answers["remote:park-host:conv-9:call-7"] = (
        asyncio.get_running_loop().create_future()
    )
    try:
        from backend.agent.loop import resolve_answer_remote

        verdict = await resolve_answer_remote("park-host", "conv-9", "call-7", "yes")
        assert verdict is True
        # And the local bare key for the same numbers stays untouched.
        assert "9:call-7" not in loop._pending_answers
    finally:
        loop._pending_answers.pop("remote:park-host:conv-9:call-7", None)
        loop._pending_answers.pop("9:call-7", None)
