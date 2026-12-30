"""Issue #1133: detached notices must not round-trip through the client.

A queued detached notice (a queue item carrying ``run_generation``) that
survives into a run-end drain is split off by ``loop._handoff_end_items``:
it goes to the server-side continuation (``detached.deliver_notices`` ->
``_followup_turn``), which rechecks the generation stamp before
persistence and fires the follow-up turn with ``is_notification=True`` --
no generation advance, so sibling spawns' completions stay eligible.
Ordinary unstamped messages keep the client hand-off (the
``queued_autosend`` wire event) unchanged.

The same split guards the steer endpoint's run-ended path (main.py),
which used to hand EVERY drained item back to the client.
"""

import asyncio
import json

import pytest

from backend.agent import detached
from backend.agent import loop


# ---- _handoff_end_items: the split itself ----------------------------------


@pytest.mark.asyncio
async def test_split_stamped_items_go_server_side(monkeypatch):
    """A generation-stamped item is handed to deliver_notices and NEVER
    returned for the client hand-off; the unstamped item still is."""
    calls: list = []

    def _fake_deliver(cid, items, **kw):
        calls.append((cid, [it["text"] for it in items], kw))

    monkeypatch.setattr(detached, "deliver_notices", _fake_deliver)

    cid = 9001
    loop._message_queues.pop(cid, None)
    loop.enqueue_message(cid, "plain user text")
    loop.enqueue_message(cid, "<task-notification>...", run_generation=5)
    try:
        plain = loop._handoff_end_items(cid, workspace="ws")
    finally:
        loop._message_queues.pop(cid, None)

    assert [it["text"] for it in plain] == ["plain user text"]
    assert calls == [(cid, ["<task-notification>..."],
                      {"workspace": "ws", "model": "",
                       "effort": None, "subagent_scope": "",
                       # #1441: the consuming turn's posture rides the
                       # notice fire (an interactive drain: False).
                       "scheduled": False,
                       # #1333 review round 4: a plain notice batch
                       # carries no peer sender meta.
                       "user_meta": None})], calls


@pytest.mark.asyncio
async def test_split_unstamped_only_keeps_client_handoff(monkeypatch):
    """No stamped items: deliver_notices is never called; everything rides
    the client hand-off (no regression in the #7 auto-send)."""
    def _boom(*a, **k):
        raise AssertionError("deliver_notices must not fire for plain items")

    monkeypatch.setattr(detached, "deliver_notices", _boom)

    cid = 9002
    loop._message_queues.pop(cid, None)
    loop.enqueue_message(cid, "what got done?")
    try:
        plain = loop._handoff_end_items(cid, workspace="ws")
    finally:
        loop._message_queues.pop(cid, None)

    assert [it["text"] for it in plain] == ["what got done?"]


@pytest.mark.asyncio
async def test_split_fallback_requeues_when_continuation_fails(monkeypatch):
    """A failed scheduling must not LOSE the notice: it is re-queued with
    its stamp kept, and nothing is returned to the client hand-off."""
    def _boom(cid, items, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(detached, "deliver_notices", _boom)

    cid = 9003
    loop._message_queues.pop(cid, None)
    loop.enqueue_message(cid, "<task-notification>", run_generation=3)
    plain = loop._handoff_end_items(cid, workspace="ws")
    try:
        assert plain == []
        queued = loop.queue_items(cid)
        assert len(queued) == 1
        assert queued[0]["run_generation"] == 3
    finally:
        loop._message_queues.pop(cid, None)


# ---- deliver_notices: the server-side continuation -------------------------


@pytest.mark.asyncio
async def test_stale_stamped_notice_is_dropped_not_persisted(monkeypatch):
    """Acceptance criterion 1: a stamped item whose generation has moved on
    is dropped by the continuation -- it never fires a turn, so it is never
    persisted as ordinary user text."""
    from backend.agent import loop as loop_mod

    fired: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield "{}"

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: False)

    cid = 9004
    detached.note_run_started(cid)          # gen -> N
    detached.note_run_started(cid)          # gen -> N+1 (notice stamped N)
    gen = detached._generation_of(cid)
    try:
        detached.deliver_notices(
            cid,
            [{"id": 1, "text": "stale notice", "run_generation": gen - 1}],
            workspace="", model="m", effort=None, subagent_scope="",
        )
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)
    finally:
        loop_mod._message_queues.pop(cid, None)

    assert fired == [], fired


@pytest.mark.asyncio
async def test_fresh_stamped_notice_delivered_without_generation_advance(monkeypatch):
    """Acceptance criterion 2: a stamped item matching the current
    generation IS delivered, and the delivery does NOT advance the
    generation -- sibling spawns stamped with it stay eligible."""
    from backend.agent import loop as loop_mod

    fired: list = []
    kwargs_seen: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        kwargs_seen.append(k)
        yield "{}"

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid: False)

    cid = 9005
    detached.note_run_started(cid)
    gen = detached._generation_of(cid)
    try:
        detached.deliver_notices(
            cid,
            [{"id": 1, "text": "fresh notice", "run_generation": gen}],
            workspace="ws", model="m", effort=None, subagent_scope="",
        )
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)
    finally:
        loop_mod._message_queues.pop(cid, None)

    assert fired == ["fresh notice"], fired
    assert kwargs_seen and kwargs_seen[0].get("is_notification") is True
    # The continuation fired WITHOUT a generation stamp: the generation
    # did not move on, so a sibling spawn's completion is still deliverable.
    assert detached._generation_of(cid) == gen


@pytest.mark.asyncio
async def test_blank_caller_scope_falls_back_to_the_conversation_row(monkeypatch):
    """The steer endpoint's split passes a blank scope; the continuation
    resolves the conversation row's own scope instead of firing on the
    global default (the notice may outlive the turn that queued it)."""
    from backend.agent import loop as loop_mod
    from backend.db.database import create_conversation

    cid = await create_conversation("i1133-row-scope")
    fired: list = []

    async def _fake_run_agent(cid_, text, *a, **k):
        fired.append((text, k.get("model_override"), k.get("effort_override")))
        yield "{}"

    async def _fake_get_conversation(cid_):
        return {"workspace": "row-ws", "model": "row-model", "effort": None}

    def _fake_resolve(conv, agent=None):
        return "row-model", None, ""

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid_: False)
    monkeypatch.setattr("backend.db.database.get_conversation",
                        _fake_get_conversation)
    import backend.main as main_mod
    monkeypatch.setattr(main_mod, "_resolve_turn_scope", _fake_resolve)

    # Stamp with the conversation's CURRENT generation: the continuation's
    # stale filter (review #1112 round 9) drops items whose generation has
    # moved on; this test is about the SCOPE fallback, not the filter.
    detached.note_run_started(cid)
    gen = detached._generation_of(cid)
    try:
        detached.deliver_notices(
            cid, [{"id": 1, "text": "notice", "run_generation": gen}],
            workspace="", model="", effort=None, subagent_scope="",
        )
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)
    finally:
        loop_mod._message_queues.pop(cid, None)

    assert fired == [("notice", "row-model", None)], fired


# ---- end-to-end: the run-end drain split ------------------------------------


class _FakeStream:
    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    # Review round: __anext__ must return an AWAITABLE -- the race wraps it
    # in asyncio.ensure_future, and a plain dict raises TypeError there.
    # (The old sync version only passed because the unexpected-error
    # handler performed the same queue split.)
    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


class _FakeClient:
    """Single-step model: answers final text (no tools)."""

    async def chat(self, messages, tools=None, stream=False, **kw):
        return _FakeStream([{"type": "content", "text": "done"},
                            {"type": "finish"}])


@pytest.fixture()
def patch_model(monkeypatch):
    import backend.agent.model_client as mc

    def _install(client):
        async def fake_chat(messages, tools=None, stream=False, model="",
                            effort=""):
            return await client.chat(messages, tools=tools, stream=stream)

        monkeypatch.setattr(mc, "chat", fake_chat)

    return _install


@pytest.fixture()
def no_title_model(monkeypatch):
    """The turn-end title generator must not fire a real model call in the
    split tests: the fake client above answers content, not a title."""
    async def _no_title(*a, **k):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", _no_title)


@pytest.fixture()
def no_extract(monkeypatch):
    """Memory extraction fires as a detached task (#341); stub it out."""
    from backend.agent import extract as _extract

    async def _noop(cid, ws):
        return None

    monkeypatch.setattr(_extract, "schedule", _noop)


async def _collect(gen):
    out = []
    async for line in gen:
        out.append(json.loads(line))
    return out


@pytest.mark.asyncio
async def test_run_end_split_stamped_notice_never_reaches_client(
        patch_model, no_title_model, no_extract, monkeypatch, tmp_path):
    """End-to-end: a user run ends with one plain + one stamped item.
    The wire event carries ONLY the plain item; the stamped notice goes to
    the server-side continuation (stubbed here) with its stamp intact."""
    from backend.db.database import create_conversation

    cid = await create_conversation("i1133-e2e-split")
    patch_model(_FakeClient())

    calls: list = []

    def _fake_deliver(cid_, items, **kw):
        calls.append((cid_, [it["text"] for it in items], kw))

    monkeypatch.setattr(detached, "deliver_notices", _fake_deliver)

    loop.enqueue_message(cid, "what got done?")
    loop.enqueue_message(cid, "<task-notification>", run_generation=7)

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))

    # Review round: the run must complete SUCCESSFULLY -- the split is not
    # allowed to pass through the unexpected-error handler.
    assert not [e for e in events if e["type"] == "error"], events
    assert any(e["type"] == "done" for e in events), events
    auto = [e for e in events if e["type"] == "queued_autosend"]
    assert len(auto) == 1
    assert [it["text"] for it in auto[0]["items"]] == ["what got done?"]
    assert calls and calls[0][0] == cid
    assert calls[0][1] == ["<task-notification>"]
    # The queue is empty: the stamped item left through the continuation.
    assert loop.queue_items(cid) == []
# ---- the steer endpoint's run-ended path (the other client round-trip) -----


@pytest.mark.asyncio
async def test_steer_endpoint_split_stamped_notice_never_returned(monkeypatch):
    """The steer endpoint used to hand EVERY drained item back to the
    client (run_ended + queued). #1133: a stamped notice is split off to
    the server-side continuation; the client only ever sees the unstamped
    items. With ONLY a stamped notice queued, the response carries no
    queued list at all (nothing for the client to send)."""
    from backend.main import app
    from backend.agent.loop import enqueue_message, _running_convs, _steer_flags
    from fastapi.testclient import TestClient

    calls: list = []

    def _fake_deliver(cid, items, **kw):
        calls.append((cid, [it["text"] for it in items]))

    monkeypatch.setattr(detached, "deliver_notices", _fake_deliver)

    client = TestClient(app)

    # Case 1: plain + stamped -> the client gets only the plain item.
    cid = 9101
    loop._message_queues.pop(cid, None)
    enqueue_message(cid, "plain queued text")
    enqueue_message(cid, "<task-notification>", run_generation=4)
    _running_convs.discard(cid)
    _steer_flags.pop(cid, None)
    try:
        r = client.post(f"/api/agent/{cid}/steer")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["run_ended"] is True
        assert [it["text"] for it in body["queued"]] == ["plain queued text"]
        assert calls == [(cid, ["<task-notification>"])], calls
    finally:
        loop._message_queues.pop(cid, None)

    # Case 2: stamped only -> no queued list; the notice went server-side.
    cid = 9102
    loop._message_queues.pop(cid, None)
    enqueue_message(cid, "<task-notification>", run_generation=5)
    _running_convs.discard(cid)
    _steer_flags.pop(cid, None)
    try:
        r = client.post(f"/api/agent/{cid}/steer")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "queued" not in body
        assert calls[-1] == (cid, ["<task-notification>"]), calls
    finally:
        loop._message_queues.pop(cid, None)

    # Case 3: empty queue -> still 409 (the #460 behavior is intact).
    cid = 9103
    loop._message_queues.pop(cid, None)
    _running_convs.discard(cid)
    _steer_flags.pop(cid, None)
    r = client.post(f"/api/agent/{cid}/steer")
    assert r.status_code == 409


# ---- review round: deferred delivery, requeue-on-failed-prep, agent scope --


@pytest.mark.asyncio
async def test_owned_run_holds_notices_and_fires_after_claim_release(
        patch_model, no_title_model, no_extract, monkeypatch, tmp_path):
    """Review round: the OWNING run's end drain holds the stamped notice
    (fire_after_release=True) -- deliver_notices must NOT fire while the
    claim is still held -- and run_agent's finally flushes it AFTER the
    release, so the continuation never sees the conversation as busy."""
    from backend.db.database import create_conversation

    cid = await create_conversation("i1133-deferred")
    patch_model(_FakeClient())

    calls: list = []
    busy_seen: list = []

    def _fake_deliver(cid_, items, **kw):
        calls.append((cid_, [it["text"] for it in items]))
        # The flush point must be AFTER the claim release: a continuation
        # fired here must find the conversation idle.
        busy_seen.append(loop.agent_is_running(cid_))

    monkeypatch.setattr(detached, "deliver_notices", _fake_deliver)
    loop.enqueue_message(cid, "<task-notification>", run_generation=7)

    events = await _collect(loop.run_agent(cid, "go", str(tmp_path)))

    assert not [e for e in events if e["type"] == "error"], events
    assert any(e["type"] == "done" for e in events), events
    assert calls == [(cid, ["<task-notification>"])], calls
    assert busy_seen == [False], busy_seen
    # Nothing stranded: the held notices were flushed, the queue is empty.
    assert loop._pending_notices.get(cid) in (None, [])
    assert loop.queue_items(cid) == []


@pytest.mark.asyncio
async def test_failed_notice_preparation_requeues_stamped_items(monkeypatch):
    """Review round: a transient failure in the continuation's preparation
    (the get_conversation read) must not LOSE the notice -- _handoff_end_
    items already removed it from the queue and cannot catch an async
    failure, so the continuation re-queues it with its stamp kept."""
    from backend.agent import loop as loop_mod

    cid = 9201
    loop_mod._message_queues.pop(cid, None)
    loop_mod._pending_notices.pop(cid, None)

    async def _boom(cid_):
        raise RuntimeError("db down")

    monkeypatch.setattr("backend.db.database.get_conversation", _boom)

    try:
        detached.deliver_notices(
            cid,
            [{"id": 1, "text": "<task-notification>", "run_generation": 3}],
            workspace="", model="", effort=None, subagent_scope="",
        )
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)
        queued = loop_mod.queue_items(cid)
        assert len(queued) == 1
        assert queued[0]["run_generation"] == 3
    finally:
        loop_mod._message_queues.pop(cid, None)


@pytest.mark.asyncio
async def test_agent_pinned_chat_resolves_scope_through_the_agent(monkeypatch):
    """Review round: an agent-pinned chat's selectors write to the AGENT
    row; a blank caller scope must resolve through the owning agent (like
    api_agent_turn), not the conversation row's stale/default values."""
    from backend.agent import loop as loop_mod
    from backend.db.database import create_conversation, create_agent

    cid = await create_conversation("i1133-agent-scope", chat_type="agent")
    await create_agent({"id": "i1133-agent", "name": "pinned",
                        "workspace": "agent-ws",
                        "conversation_id": cid, "model": "agent-model",
                        "effort": "high"})
    fired: list = []

    async def _fake_run_agent(cid_, text, *a, **k):
        fired.append((text, k.get("model_override"),
                      k.get("effort_override")))
        yield "{}"

    async def _fake_get_conversation(cid_):
        return {"workspace": "agent-ws", "chat_type": "agent",
                "model": "stale-row-model", "effort": "low"}

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running", lambda cid_: False)
    monkeypatch.setattr("backend.db.database.get_conversation",
                        _fake_get_conversation)

    detached.note_run_started(cid)
    gen = detached._generation_of(cid)
    try:
        detached.deliver_notices(
            cid, [{"id": 1, "text": "notice", "run_generation": gen}],
            workspace="", model="", effort=None, subagent_scope="",
        )
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)
    finally:
        loop_mod._message_queues.pop(cid, None)

    # The AGENT's pinned scope fired the turn, not the conversation row's.
    assert fired and fired[0][1] == "agent-model", fired
    assert fired[0][2] == "high", fired


# ---- review round (CodeRabbit, PR #1135): stable notice identity ---------


@pytest.mark.asyncio
async def test_requeued_notice_keeps_its_queue_identity(monkeypatch):
    """A busy fire RE-QUEUES the notice (claim race): the re-queued item
    keeps the ORIGINAL queue id, so the finalization-window rescue --
    which watches one id -- still finds it instead of giving up and
    leaving the notice stranded (CodeRabbit review round)."""
    from backend.agent import loop as loop_mod

    loop_mod._message_queues.pop(7, None)
    detached.note_run_started(7)
    gen = detached._generation_of(7)
    try:
        # A replacement turn holds the claim: the continuation takes the
        # claim-race route and re-queues the notice. Use a high sentinel
        # id: _queue_seq is process-global and other tests leave it high,
        # so a low id would fall back to a fresh id instead of being kept.
        loop_mod._running_convs.add(7)
        detached.deliver_notices(
            7,
            [{"id": 900001, "text": "notice", "run_generation": gen}],
            workspace="", model="", effort=None, subagent_scope="",
        )
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)
        queued = loop_mod.queue_items(7)
        assert len(queued) == 1, queued
        assert queued[0]["text"] == "notice"
        assert queued[0]["run_generation"] == gen
        # The re-queued item kept the ORIGINAL queue id.
        assert queued[0]["id"] == 900001, queued
    finally:
        loop_mod._running_convs.discard(7)
        loop_mod._message_queues.pop(7, None)


@pytest.mark.asyncio
async def test_rescue_fires_a_notice_requeued_under_the_same_id(monkeypatch):
    """End of the race the review named: a replacement turn re-queues the
    notice under its ORIGINAL id (the stable-identity fix), and the
    rescue -- already watching that id -- claims it back and delivers
    it instead of giving up and leaving the notice stranded."""
    from backend.agent import loop as loop_mod

    fired: list = []

    async def _fake_run_agent(cid, text, *a, **k):
        fired.append(text)
        yield "{}"

    monkeypatch.setattr(loop_mod, "run_agent", _fake_run_agent)
    monkeypatch.setattr(loop_mod, "agent_is_running",
                        lambda cid: cid in loop_mod._running_convs)
    monkeypatch.setattr(detached, "_RESCUE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(detached, "_RESCUE_POLLS", 20)

    async def _fake_get_conversation(cid):
        return {"workspace": ""}

    import backend.db.database as db_mod
    import backend.main as main_mod

    monkeypatch.setattr(db_mod, "get_conversation", _fake_get_conversation)
    monkeypatch.setattr(
        main_mod, "_resolve_turn_scope", lambda conv: ("", None, ""),
    )

    loop_mod._message_queues[7] = []
    detached.note_run_started(7)
    gen = detached._generation_of(7)
    try:
        # A run claimed the conversation: the notice queues (busy
        # posture) and the rescue is already watching its id. _deliver
        # is the single enqueue here (the queue must start empty: a
        # leftover item with the same text would confuse the match).
        loop_mod._running_convs.add(7)
        loop_mod._message_queues[7] = []  # isolate from other tests' leftovers
        outcome = await detached._deliver(7, "the notice", gen)
        assert outcome == "queued"
        queued = loop_mod.queue_items(7)
        assert len(queued) == 1, queued
        item = queued[0]

        # The replacement turn takes the item at its boundary and
        # re-queues it under the SAME id (the claim-race re-queue path).
        drained = [it for it in loop_mod._drain_queue(7)
                   if it["id"] == item["id"]]
        assert drained, "the notice must be in the drained batch"
        loop_mod._running_convs.add(7)
        detached._requeue_items(7, drained)
        loop_mod._running_convs.discard(7)
        requeued = loop_mod.queue_items(7)
        assert [it["id"] for it in requeued if it["text"] == "the notice"]             == [item["id"]], requeued

        # The conversation is idle with the re-queued notice still in
        # the queue: the rescue must claim it back and fire it.
        while detached._run_tasks:
            await asyncio.gather(*list(detached._run_tasks),
                                 return_exceptions=True)
            await asyncio.sleep(0)

        assert fired == ["the notice"], fired
        assert loop_mod.queue_items(7) == [], loop_mod.queue_items(7)
    finally:
        loop_mod._running_convs.discard(7)
        loop_mod._message_queues.pop(7, None)
