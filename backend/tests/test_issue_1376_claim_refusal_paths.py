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


def _install_busy_refusal_mid_await(monkeypatch, conv, suspend: float = 0.0):
    """Mirror run_agent's busy refusal: the conversation is claimed during
    fire_agent's awaits (list_instructions runs after the pre-check), so
    run_agent yields kind=busy, fatal=False, and returns without running.

    The fake mirrors the real verdict contract: the #1229 claim_verdict
    event is set BEFORE the refusal yield. `suspend` seconds of await
    before that mirrors the claim's own suspension (BEGIN IMMEDIATE) --
    the shape that made a single yield in fire_agent insufficient."""

    async def fake_run(cid, prompt, workspace, **kw):
        verdict = kw.get("claim_verdict")
        if suspend:
            await asyncio.sleep(suspend)
        if loop.agent_is_running(cid):
            if verdict is not None:
                verdict.set()
            yield json.dumps({
                "type": "error",
                "message": "a turn is already running in this conversation",
                "fatal": False,
                "kind": "busy",
            })
            return
        if verdict is not None:
            verdict.set()
        yield json.dumps({"type": "text", "text": "hi"})

    orig_li = sched.list_instructions

    async def claim_mid_fire(aid):
        loop._running_convs.add(conv)  # the interactive turn claims
        return await orig_li(aid)

    monkeypatch.setattr(sched, "list_instructions", claim_mid_fire)
    monkeypatch.setattr(loop, "run_agent", fake_run)


def _install_lease_refusal(monkeypatch, conv, suspend: float = 0.0):
    """Mirror run_agent's lease refusal: a remote edit lease is active, so
    the claim raises RemoteProtocolError("lease_held") and run_agent yields
    kind=claim_refused, fatal=False, with NO run-level verdict.

    The fake mirrors the real verdict contract (verdict set before the
    yield); `suspend` mirrors the claim's own suspension."""

    async def fake_run(cid, prompt, workspace, **kw):
        verdict = kw.get("claim_verdict")
        if suspend:
            await asyncio.sleep(suspend)
        if verdict is not None:
            verdict.set()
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
    # Round 3: a lease refusal is a refusal like any other -- the caller
    # must see it ("busy"; the endpoint's collision shape), not a silent
    # {"ok": true}. The row keeps its own lease_missed vocabulary.
    assert outcome == "busy", f"a lease refusal returned {outcome!r}"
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
    refuses mid-awaits answers 202 -- the same honest collision shape as
    the pre-check busy path, not a silent {"ok": true}. #1382: the answer
    is 202 {ok, queued} -- the refused run is queued, not dropped."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    conv = await create_conversation("agent chat", chat_type="agent")
    # #1382 review round 4 split the API 202 detail: a paused agent's
    # queued run promises the resume story; this test is about the
    # BUSY (mid-turn) detail, so its agent is enabled and the
    # conversation is already claimed.
    row = await create_agent(make_agent(conv, id="api1376"))
    loop._running_convs.add(conv)  # the interactive turn claimed
    _install_busy_refusal_mid_await(monkeypatch, conv)
    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://t") as c:
            r = await c.post(f"/api/agents/{row['id']}/run?one_shot=true")
            assert r.status_code == 202, r.text
            body = r.json()
            assert body["ok"] is True and body["queued"] is True
            assert "mid-turn" in body["detail"]
        # #1382 review round 4: the busy 202 now QUEUES a durable
        # fire-queue row instead of settling busy_missed on the
        # agent - the drain owns the retry. Assert the row exists
        # and stays pending while the chat is still claimed (the
        # drain's busy gate keeps it; a resume/idle drains it).
        from backend.db.database import list_pending_fires
        await _drain()
        pending = await list_pending_fires(row["id"])
        assert len(pending) == 1, (
            "the busy 202 must queue exactly one pending fire row")
        # The refused run never started: the row's last_status is
        # untouched - the retry home moved to the queue row (#1382).
        row2 = await get_agent(row["id"])
        assert row2["last_status"] is None, (
            "a queued refusal must not settle the agent row")
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)

@pytest.mark.asyncio
async def test_late_busy_refusal_after_claim_suspension_returns_busy(
    monkeypatch
):
    """Round 3 (the bot's race): the claim itself SUSPENDS (BEGIN IMMEDIATE)
    before the refusal is recorded. A single yield in fire_agent resumes
    before the flag is written and answers {"ok": true} for a refused fire.
    The bounded claim-verdict wait catches the refusal however late it
    lands inside the wait window."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, id="suspbusy"))
    _install_busy_refusal_mid_await(monkeypatch, conv, suspend=0.05)
    try:
        outcome = await sched.fire_agent(await get_agent(row["id"]))
        assert outcome == "busy", (
            f"a refusal landing after the claim's suspension returned "
            f"{outcome!r}, not 'busy'"
        )
        await _drain()
        row2 = await get_agent(row["id"])
        assert row2["last_status"] == "busy_missed"
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_lease_refusal_after_claim_suspension_returns_busy(monkeypatch):
    """Round 3, lease kind: the claim suspends, then refuses on the lease.
    The caller sees "busy" (the honest collision verdict) instead of a
    silent {"ok": true}; the row still settles lease_missed."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, id="susplease"))
    _install_lease_refusal(monkeypatch, conv, suspend=0.05)
    try:
        outcome = await sched.fire_agent(await get_agent(row["id"]))
        assert outcome == "busy", (
            f"a suspended lease refusal returned {outcome!r}, not 'busy'"
        )
        await _drain()
        row2 = await get_agent(row["id"])
        assert row2["last_status"] == "lease_missed"
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_slow_claim_times_out_and_answers_started(monkeypatch):
    """The bounded wait's other edge: a claim that stays pending past the
    window must NOT become a false busy -- fire_agent answers "started"
    exactly as before the verdict wait existed (the run proceeds; the
    settle owns the row)."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, id="slowclaim"))

    async def slow_run(cid, prompt, workspace, **kw):
        # Never signals the verdict inside the wait window, then runs.
        verdict = kw.get("claim_verdict")
        await asyncio.sleep(0.3)
        if verdict is not None:
            verdict.set()
        yield json.dumps({"type": "text", "text": "hi"})

    monkeypatch.setattr(loop, "run_agent", slow_run)
    try:
        outcome = await sched.fire_agent(await get_agent(row["id"]),
                                        claim_wait=0.05)
        assert outcome == "started"
        await _drain()
        row2 = await get_agent(row["id"])
        assert row2["last_status"] == "ok"
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)
@pytest.mark.asyncio
async def test_busy_refusal_landing_after_timeout_wakes_the_caller(
    monkeypatch
):
    """Round 4 (the bot's post-timeout race): the claim stays pending past
    the bounded verdict window (SQLite's busy wait can outlast
    claim_wait), fire_agent's first wait times out -- "started" is the
    honest PENDING answer -- but the late signal keeps the collision
    visible: the refusal lands after the timeout, the caller's waiter
    wakes, and the outcome turns "busy" (a one-shot answers 202
    {ok, busy}). The pending claim itself is NOT reported as busy while
    it is still pending: the busy verdict only lands with the refusal."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, id="latelate"))

    async def late_busy_run(cid, prompt, workspace, **kw):
        verdict = kw.get("claim_verdict")
        # Pending past the wait window, then refused (busy race).
        await asyncio.sleep(0.25)
        if verdict is not None:
            verdict.set()
        yield json.dumps({
            "type": "error",
            "message": "a turn is already running in this conversation",
            "fatal": False,
            "kind": "busy",
        })

    monkeypatch.setattr(loop, "run_agent", late_busy_run)
    try:
        outcome = await sched.fire_agent(await get_agent(row["id"]),
                                        claim_wait=0.05,
                                        late_wait=1.5)
        assert outcome == "busy", (
            f"a refusal landing after the timeout returned {outcome!r}, "
            f"not 'busy'"
        )
        await _drain()
        row2 = await get_agent(row["id"])
        assert row2["last_status"] == "busy_missed"
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_pending_claim_past_timeout_stays_started(monkeypatch):
    """Round 4, the other edge: a claim that stays pending and then
    SUCCEEDS past the window must not turn into a false busy -- the late
    wait expires with no refusal on the flag list and fire_agent keeps
    "started". The bot's contract: a pending claim is not a busy."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, id="latepending"))

    async def late_success_run(cid, prompt, workspace, **kw):
        verdict = kw.get("claim_verdict")
        await asyncio.sleep(0.25)
        if verdict is not None:
            verdict.set()
        yield json.dumps({"type": "text", "text": "hi"})

    monkeypatch.setattr(loop, "run_agent", late_success_run)
    try:
        outcome = await sched.fire_agent(await get_agent(row["id"]),
                                        claim_wait=0.05,
                                        late_wait=0.1)
        assert outcome == "started", (
            f"a pending-then-succeeded claim returned {outcome!r}, "
            f"not 'started'"
        )
        await _drain()
        row2 = await get_agent(row["id"])
        assert row2["last_status"] == "ok"
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)


@pytest.mark.asyncio
async def test_late_refusal_wakes_caller_when_settle_write_fails(
    monkeypatch,
):
    """Round 5 (the bot's post-settle-write finding): the late signal must
    fire AT OBSERVATION time, not after the settlement writes. When the
    settle's row write fails (SQLite locked past busy_timeout) but the
    refusal was observed, the caller's late waiter must still wake with
    "busy" -- the honest verdict depends on the refusal having happened,
    not on the row settle succeeding."""
    conv = await create_conversation("agent chat", chat_type="agent")
    row = await create_agent(make_agent(conv, id="settlefail"))

    async def late_busy_run(cid, prompt, workspace, **kw):
        verdict = kw.get("claim_verdict")
        # Pending past the wait window, then refused (busy race).
        await asyncio.sleep(0.25)
        if verdict is not None:
            verdict.set()
        yield json.dumps({
            "type": "error",
            "message": "a turn is already running in this conversation",
            "fatal": False,
            "kind": "busy",
        })

    # The settle's row write is the one that fails -- SQLite locked
    # past busy_timeout. fire_agent's own fire-field pre-write must
    # still land, so only the SECOND _patch call raises.
    real_patch = sched._patch
    calls = {"n": 0}

    async def flaky_patch(aid, **fields):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("database is locked")
        return await real_patch(aid, **fields)

    monkeypatch.setattr(loop, "run_agent", late_busy_run)
    monkeypatch.setattr(sched, "_patch", flaky_patch)
    try:
        outcome = await sched.fire_agent(await get_agent(row["id"]),
                                         claim_wait=0.05,
                                         late_wait=1.5)
        assert outcome == "busy", (
            f"a refusal observed while the settle write failed returned "
            f"{outcome!r}, not 'busy'"
        )
        await _drain()
    finally:
        loop._running_convs.discard(conv)
        sched._retry_state.pop(row["id"], None)
