"""#1471 - fold-committed auto-resume: the work resumes itself.

The four "fold COMMITTED (summary + watermark persisted) but the rebuilt
prompt could not be read back" settles used to stop the turn and wait for
a human to click Resume turn (or type the next message). A scheduled agent
that hit this state died with no one to resume it - the AA-loop death
class. The fix: each of those settles holds exactly ONE server-side
continuation in ``_pending_notices``; run_agent's finally flushes it AFTER
the claim release (the same held-notices machinery the run-end hand-off
uses, #1133 review), so a NEW run replays the folded history and continues
the work.

The claim-race check the handoff flagged is now the DESIGN, not a risk:
the settle fires nothing directly (the ending run still holds its claim -
a direct fire would see busy, re-queue, and strand the unstamped item
with no rescue watching it). The item is HELD; the run's own finally
flushes it after the release; the flush's deliver_notices fires with the
conversation idle. The tests pin both halves: the settle holds, and the
release flush fires.

The bounds and refusals:
  * one hold per turn (a second overflow settle never holds a second one);
  * a user Stop is terminal - cancel_ev set, or a hard-Stop hold on the
    run's generation (the durable form, #1421), holds nothing;
  * non-fold settles (nothing to fold, bound reached) hold nothing;
  * the held item carries the session's own last user message;
  * a scheduled fire's resume carries the #1441 unattended stamp, so a
    later scheduled fire never replays it as model input.

The rebuild-failure seam: the fake client cannot make the rebuild read
fail naturally (it reads the same throwaway DB the fold just wrote), so
the tests monkeypatch ``load_history`` to fail only AFTER the first model
call - the same flaky-read seam test_issue_1191 uses. The rebuild's
bounded retry fails both attempts, the fold has committed, and the settle
reaches the resume hold.
"""
import asyncio
import json

import pytest

from backend.agent import detached
from backend.agent import loop as agent_loop
from backend.agent import model_client as mc
from backend.db.database import (
    add_message,
    create_conversation,
    get_conversation,
    get_messages,
    set_conversation_usage,
)

from backend.tests.test_issue_1191_reactive_compact import (
    StepClient,
    _small_window,
)


@pytest.fixture
async def _capture(monkeypatch):
    """Spy the release flush + the deliver fire, and drain detached tasks
    after each test (the flush's fire would otherwise run against the
    exhausted fake client in a stray task)."""
    flushes: list[list[dict]] = []
    fires: list[tuple[int, list[dict], dict]] = []

    real_flush = agent_loop._flush_pending_notices

    def _spy_flush(cid, **kw):
        flushes.append(list(agent_loop._pending_notices.get(cid, [])))
        return real_flush(cid, **kw)

    monkeypatch.setattr(agent_loop, "_flush_pending_notices", _spy_flush)
    monkeypatch.setattr(
        detached, "deliver_notices",
        lambda cid, items, **kw: fires.append((cid, items, kw)),
    )

    yield flushes, fires

    # Drain any detached task the flush scheduled.
    while detached._run_tasks:
        tasks = list(detached._run_tasks)
        detached._run_tasks.clear()
        await asyncio.gather(*tasks, return_exceptions=True)


def _held(cid: int) -> list[dict]:
    return list(agent_loop._pending_notices.get(cid, []))


async def _foldable_conversation(title: str):
    """A conversation with enough real history to fold, sitting UNDER the
    pre-request fold trigger (#1207 lesson: the stored usage must stay
    below the trigger or the pre-request fold fires before the scripted
    overflow). The turn's own message is the resume text: run_agent
    persists it, and the settle reads it back as the continuation."""
    cid = await create_conversation(title, ".")
    await add_message(cid, "user", "CONTINUE-THE-WORK " + "g" * 40)
    for i in range(6):
        await add_message(cid, "assistant", f"worked on part {i} " + "w" * 800)
        await add_message(cid, "user", f"next please {i} " + "u" * 200)
    await set_conversation_usage(cid, 200_000, "m")
    return cid


def _flaky_rebuild(monkeypatch, client, strict_only=False):
    """load_history fails only AFTER the first model call - the rebuild's
    read fails while the turn-start build (before the overflow) works.
    The rebuild's bounded retry fails both attempts -> the fold-committed
    settle runs.

    ``strict_only`` (review #1475): ONLY the strict rebuild reads fail
    (``strict_fold=True``); the ordinary turn-start/history loads keep
    working. The real follow-up run drives its own turn-start load, so a
    test that executes the follow-up needs this variant - the plain one
    would kill the follow-up's history read too."""
    orig = agent_loop.load_history

    async def _flaky(*a, **kw):
        # Plain: EVERY read after the first model call fails (the rebuild's
        # strict read included). strict_only: ONLY the strict rebuild reads
        # fail - the ordinary turn-start/history loads keep working, so a
        # test that drives the real follow-up can run its own history read.
        if len(client.calls) >= 1 and (
                (strict_only and kw.get("strict_fold", False))
                or not strict_only):
            raise RuntimeError("db read gone")
        return await orig(*a, **kw)

    monkeypatch.setattr(agent_loop, "load_history", _flaky)


@pytest.mark.asyncio
async def test_fold_committed_settle_holds_one_resume(monkeypatch, _capture):
    """THE fix: fold committed, rebuild read failed -> the turn settles
    with the accurate error and holds exactly ONE continuation carrying
    the session's last user message; the run's release flush fires it."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-resume")
    flushes, fires = _capture

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]

    # The settle still reports the honest state on the wire.
    errors = [e for e in out if e["type"] == "error"]
    assert errors, "the turn did not settle"
    assert "folded history" in errors[0]["message"].lower(), errors
    assert not any(e["type"] == "done" for e in out)
    # The fold committed (the resume replays from this state).
    conv = await get_conversation(cid)
    assert conv["compaction_summary"], "the fold did not commit"
    assert conv["compaction_watermark"], "the watermark did not commit"
    # The claim-race design: the settle HELD the resume (never fired it
    # while the run held its claim), and the run's own finally flushed
    # it after the release - exactly one fire, carrying the resume text.
    assert flushes and len(flushes[0]) == 1, flushes
    assert flushes[0][0]["text"] == "CONTINUE-THE-WORK " + "g" * 40
    assert len(fires) == 1, fires
    _fcid, items, _kw = fires[0]
    assert _fcid == cid
    assert [it["text"] for it in items] == ["CONTINUE-THE-WORK " + "g" * 40]
    # Nothing is left held after the flush.
    assert _held(cid) == []


@pytest.mark.asyncio
async def test_release_flush_fires_the_resume_idle(monkeypatch, _capture):
    """The recovery half, deterministic: at flush time the conversation
    is idle (the claim is released), so the flush's deliver_notices is
    the fire - _followup_turn claims it and the work resumes instead of
    re-queueing. Pinned here without a real run: hold an item, flush,
    and prove the fire shape (idle conversation, one deliver, item
    shape preserved)."""
    flushes, fires = _capture
    cid = await create_conversation("1471-flush", ".")
    agent_loop._pending_notices[cid] = [
        {"text": "RESUME-ME", "unattended_stamp": False}]

    assert not agent_loop.agent_is_running(cid)
    agent_loop._flush_pending_notices(
        cid, workspace=".", model="m", effort=None,
        subagent_scope="", scheduled=False,
    )
    assert _held(cid) == []
    assert len(fires) == 1, fires
    _fcid, items, kw = fires[0]
    assert _fcid == cid
    assert items == [{"text": "RESUME-ME", "unattended_stamp": False}]
    assert kw.get("workspace") == "."
    assert kw.get("model") == "m"
    # Drain the detached fire task (idle conversation -> _followup_turn
    # would try to claim and run against the exhausted fake client).
    while detached._run_tasks:
        tasks = list(detached._run_tasks)
        detached._run_tasks.clear()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_second_fold_committed_settle_holds_no_second_resume(
        monkeypatch):
    """One per TURN, not per settle: the resume that overflows and settles
    again in the same run never holds a second continuation.

    Review #1475: the follow-up is DRIVEN for real (the fire route runs,
    the second run claims and overflows again), so the assertion proves
    the bound - removing the guard would let the chain continue and this
    test would fail. The flaky rebuild fails only the STRICT reads, so
    the follow-up's own turn-start history load works while its rebuild
    still settles fold-committed."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-once")
    # The flush is spied but the FIRE IS REAL: _capture stubs
    # deliver_notices with a list append, which would never start the
    # follow-up - this test drives the actual chain instead.
    flushes: list[list[dict]] = []
    real_flush = agent_loop._flush_pending_notices

    def _spy_flush(cid, **kw):
        flushes.append(list(agent_loop._pending_notices.get(cid, [])))
        return real_flush(cid, **kw)

    monkeypatch.setattr(agent_loop, "_flush_pending_notices", _spy_flush)

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client, strict_only=True)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    assert not any(e["type"] == "done" for e in out)
    # The first settle held the resume; the flush fired it; the fire
    # route delivered the item to _followup_turn, which started the
    # SECOND run (the second scripted overflow). Drain the detached
    # fire task so the second run completes before the assertions.
    while detached._run_tasks:
        tasks = list(detached._run_tasks)
        detached._run_tasks.clear()
        await asyncio.gather(*tasks, return_exceptions=True)
    # BOTH overflow calls happened: the follow-up really ran.
    assert len(client.calls) >= 2, client.calls
    # The second settle held NO second resume: exactly one item ever
    # reached the flush (the chain bound stopped the second hold).
    held_items = [it for f in flushes for it in f]
    assert len(held_items) == 1, flushes
    assert _held(cid) == [], _held(cid)


@pytest.mark.asyncio
async def test_user_stop_blocks_the_resume(monkeypatch, _capture):
    """A user Stop is terminal: the settle runs but never holds the
    continuation."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-stop")
    flushes, fires = _capture

    class StopDuringSummary(StepClient):
        async def chat(self, messages, tools=None, stream=False, model="",
                       effort="", **kwargs):
            if not stream:
                self.summary_calls += 1
                # Stop lands while the reactive summary is in flight -
                # cancel_ev is set by the time the settle runs.
                ev = agent_loop._cancel_events.get(cid)
                if ev is not None:
                    ev.set()
                raise mc.ModelCancelled()
            return await super().chat(
                messages, tools=tools, stream=stream, model=model, effort=effort
            )

    client = StopDuringSummary([("overflow", 262_197, 262_144), ("text", "x")])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    # The Stop settles the turn (stopped, not done)...
    assert any(e["type"] == "stopped" for e in out), out[-3:]
    assert not any(e["type"] == "done" for e in out)
    # ...and nothing is held or fired behind the user's back.
    assert all(f == [] for f in flushes), flushes
    assert fires == [], fires
    assert _held(cid) == [], _held(cid)


@pytest.mark.asyncio
async def test_stop_hold_blocks_the_resume_even_when_cancel_ev_is_clear(
        monkeypatch, _capture):
    """The durable Stop form (#1421): a hard-Stop hold stamped on the
    CURRENT generation blocks the resume even when cancel_ev is already
    clear at settle time (the Stop landed and the run unwound).

    The stamp is placed at the FIRST model call of this run (the fake
    client stamps the hold on the run's own generation) - the shape the
    #1208 followup guard produces: cancel_ev clear, hold stamped, settle
    reached. A pre-run stamp would be lifted by the claim (a new run's
    note_run_started moves the generation past an earlier hold)."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-stophold")
    flushes, fires = _capture

    class _HoldAtFirstCall(StepClient):
        async def chat(self, messages, tools=None, stream=False, model="",
                       effort="", **kwargs):
            if stream and not self.calls:
                gen = detached._generation_of(cid)
                agent_loop.note_run_stopped(cid, gen)
            return await super().chat(
                messages, tools=tools, stream=stream, model=model, effort=effort
            )

    client = _HoldAtFirstCall([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    assert not any(e["type"] == "done" for e in out)
    # The settle saw the live hold: nothing held, nothing fired.
    assert all(f == [] for f in flushes), flushes
    assert fires == [], fires
    assert _held(cid) == [], _held(cid)


@pytest.mark.asyncio
async def test_not_enough_history_settle_holds_no_resume(
        monkeypatch, _capture):
    """Nothing to fold (fewer than two rounds): the settle has no fold to
    resume from - nothing may be held."""
    _small_window(monkeypatch, window=256_000)
    cid = await create_conversation("1471-short", ".")
    await add_message(cid, "user", "GOAL")
    await set_conversation_usage(cid, 200_000, "m")
    flushes, fires = _capture

    client = StepClient([("overflow", 262_197, 262_144), ("text", "x")])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "GOAL", ".")]
    errors = [e for e in out if e["type"] == "error"]
    assert errors and "context window" in errors[0]["message"].lower(), errors
    assert all(f == [] for f in flushes), flushes
    assert fires == [], fires
    assert _held(cid) == [], _held(cid)


@pytest.mark.asyncio
async def test_fold_bound_settle_holds_no_resume(monkeypatch, _capture):
    """The reactive fold budget ran out (bound reached): no fold-committed
    state to resume from - nothing may be held."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-bound")
    flushes, fires = _capture

    # Every call overflows forever: the folds run out and the bound settle
    # stops the turn. (A fold that cannot free space settles WITHOUT the
    # resume flag even when the fold itself committed.)
    client = StepClient([("overflow", 262_197, 262_144)] * 20)
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    errors = [e for e in out if e["type"] == "error"]
    assert errors, "the bound stop never fired"
    assert "context window" in errors[0]["message"].lower(), errors
    assert all(f == [] for f in flushes), flushes
    assert fires == [], fires
    assert _held(cid) == [], _held(cid)


@pytest.mark.asyncio
async def test_happy_path_fold_retry_holds_no_resume(monkeypatch, _capture):
    """Negative control: the fold commits, the rebuild READS FINE, the
    retry succeeds - nothing is held (the turn already recovered
    in-session)."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-happy")
    flushes, fires = _capture

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    assert any(e["type"] == "done" for e in out)
    assert all(f == [] for f in flushes), flushes
    assert fires == [], fires
    assert _held(cid) == [], _held(cid)


@pytest.mark.asyncio
async def test_scheduled_resume_carries_the_unattended_stamp(
        monkeypatch, _capture):
    """#1441 discipline on the resume: a scheduled fire that dies
    fold-committed holds its resume STAMPED unattended, so a LATER
    scheduled fire's drain never replays it as model input."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-scheduled")
    flushes, _fires = _capture

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".", scheduled=True)]
    assert not any(e["type"] == "done" for e in out)
    held_items = [it for f in flushes for it in f]
    assert len(held_items) == 1, flushes
    assert held_items[0].get("unattended_stamp") is True, held_items


@pytest.mark.asyncio
async def test_interactive_resume_is_not_unattended_stamped(
        monkeypatch, _capture):
    """An interactive run's resume carries NO unattended stamp: the user's
    own continuation must ride a later interactive consumer's drain."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-interactive")
    flushes, _fires = _capture

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    assert not any(e["type"] == "done" for e in out)
    held_items = [it for f in flushes for it in f]
    assert len(held_items) == 1, flushes
    assert not held_items[0].get("unattended_stamp"), held_items


@pytest.mark.asyncio
async def test_fold_committed_settle_persists_the_visible_notice(
        monkeypatch, _capture):
    """#1471 acceptance (review #1475): when the resume is HELD, the
    transcript carries the visible notice - the owner sees why a new
    turn appeared after reload."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-notice")
    flushes, _fires = _capture

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    assert not any(e["type"] == "done" for e in out)
    held_items = [it for f in flushes for it in f]
    assert len(held_items) == 1, flushes
    # The notice is a persisted system row with the issue's wording.
    rows = await get_messages(cid)
    notices = [r["content"] for r in rows
               if r["role"] == "system"
               and "resuming with the folded history" in r["content"]]
    assert notices, rows
    assert any("context overflow" in n for n in notices), notices


@pytest.mark.asyncio
async def test_held_resume_carries_the_generation_stamp(
        monkeypatch, _capture):
    """Review #1475: the held item carries the generation it was made
    under, so a newer user run makes it ineligible (the stale filter
    drops it) instead of landing later as ordinary user text."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-gen")
    flushes, _fires = _capture

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    assert not any(e["type"] == "done" for e in out)
    held_items = [it for f in flushes for it in f]
    assert len(held_items) == 1, flushes
    it = held_items[0]
    assert it.get("resume_after_fold") is True, it
    assert it.get("run_generation") is not None, it
    # A plain interactive run stamps no origin: a newer user run
    # (the generation moves) drops it as stale.
    assert it.get("origin") is None, it
    # The stale filter itself: a moved generation drops the item.
    gen = detached._generation_of(cid)
    detached.note_run_started(cid)  # a newer user run claims
    current = detached._generation_of(cid)
    assert current > gen
    eligible = (it.get("run_generation") is None
                or it["run_generation"] == current
                or (it.get("origin") is not None
                    and int(it["origin"]) == int(current)))
    assert not eligible, it


@pytest.mark.asyncio
async def test_stop_during_the_resume_lookup_holds_nothing(
        monkeypatch, _capture):
    """Review #1475: a Stop landing DURING the settle's DB lookup
    (cancel_ev set after the guard ran) is rechecked before the hold
    - nothing is held behind the user's back."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-race")
    flushes, fires = _capture

    real_lookup = agent_loop.get_last_user_message

    async def _slow_lookup(cid2):
        text = await real_lookup(cid2)
        # The Stop lands in the lookup window: cancel_ev is set
        # AFTER the settle's first guard ran.
        ev = agent_loop._cancel_events.get(cid2)
        if ev is not None:
            ev.set()
        return text

    monkeypatch.setattr(agent_loop, "get_last_user_message",
                        _slow_lookup)

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    assert not any(e["type"] == "done" for e in out)
    # The recheck caught the Stop: nothing held, nothing fired.
    assert all(f == [] for f in flushes), flushes
    assert fires == [], fires
    assert _held(cid) == [], _held(cid)


@pytest.mark.asyncio
async def test_scheduled_fire_consumes_its_own_recovery(
        monkeypatch):
    """Review #1475: a scheduled fire's fold-committed resume is its
    OWN continuation - the fire route delivers it (persist_user=
    False) instead of re-queueing it into a strand. Driven for real:
    the flush fires, _followup_turn runs the recovery, and the second
    run claims and settles."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-sched-fire")

    flushes: list[list[dict]] = []
    real_flush = agent_loop._flush_pending_notices

    def _spy_flush(cid2, **kw):
        flushes.append(list(agent_loop._pending_notices.get(cid2, [])))
        return real_flush(cid2, **kw)

    monkeypatch.setattr(agent_loop, "_flush_pending_notices", _spy_flush)

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client, strict_only=True)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".", scheduled=True)]
    assert not any(e["type"] == "done" for e in out)
    # Drain the real fire task: the scheduled fire's OWN recovery
    # runs (the second scripted overflow) instead of being stranded.
    while detached._run_tasks:
        tasks = list(detached._run_tasks)
        detached._run_tasks.clear()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert len(client.calls) >= 2, client.calls
    # The recovery was held exactly once (the chain bound stopped the
    # second hold) and never re-queued into the message queue.
    held_items = [it for f in flushes for it in f]
    assert len(held_items) == 1, flushes
    assert agent_loop.queue_items(cid) == [], agent_loop.queue_items(cid)


@pytest.mark.asyncio
async def test_recovery_fire_does_not_persist_a_second_user_row(
        monkeypatch):
    """Review #1475: the recovery route fires with persist_user=False
    - the replay reads the STORED request, no duplicate user row."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-nodup")

    flushes: list[list[dict]] = []
    real_flush = agent_loop._flush_pending_notices

    def _spy_flush(cid2, **kw):
        flushes.append(list(agent_loop._pending_notices.get(cid2, [])))
        return real_flush(cid2, **kw)

    monkeypatch.setattr(agent_loop, "_flush_pending_notices", _spy_flush)

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client, strict_only=True)

    _out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    # The FIRST run persists its own user row (persist_user defaults
    # True - the fixture pre-seeds the text, the run stores it again
    # before the fold). Snapshot AFTER the first run and BEFORE the
    # fire tasks drain: the recovery's contribution is measured in
    # that window, and it must be zero rows.
    mid = await get_messages(cid)
    user_rows_mid = sum(1 for r in mid if r["role"] == "user")
    while detached._run_tasks:
        tasks = list(detached._run_tasks)
        detached._run_tasks.clear()
        await asyncio.gather(*tasks, return_exceptions=True)
    after = await get_messages(cid)
    user_rows_after = sum(1 for r in after if r["role"] == "user")
    # The recovery fired for real (the follow-up ran) but persisted NO
    # new user row: the replay read the stored request.
    assert len(client.calls) >= 2, client.calls
    assert user_rows_after == user_rows_mid, (user_rows_mid,
                                               user_rows_after)


@pytest.mark.asyncio
async def test_stop_during_the_notice_write_drops_the_hold(
        monkeypatch, _capture):
    """Review #1475 (the bot's narrowing): a Stop landing DURING the
    settle's notice-write await (after the item was appended) drops the
    held continuation - the claim-release flush never rechecks, so the
    settle drops it by identity before the run ends."""
    _small_window(monkeypatch, window=256_000)
    cid = await _foldable_conversation("1471-notice-race")
    flushes, fires = _capture

    real_add = agent_loop.add_message

    async def _slow_notice(conv, role, content, *a, **kw):
        row = await real_add(conv, role, content, *a, **kw)
        if role == "system" and "resuming with the folded history" in content:
            # The Stop lands in the notice-write window: cancel_ev is
            # set AFTER the item was appended to _pending_notices.
            ev = agent_loop._cancel_events.get(conv)
            if ev is not None:
                ev.set()
        return row

    monkeypatch.setattr(agent_loop, "add_message", _slow_notice)

    client = StepClient([
        ("overflow", 262_197, 262_144),
        ("text", "done"),
    ])
    monkeypatch.setattr(agent_loop.model_client, "chat", client.chat)
    _flaky_rebuild(monkeypatch, client)

    out = [json.loads(l) async for l in agent_loop.run_agent(
        cid, "CONTINUE-THE-WORK " + "g" * 40, ".")]
    assert not any(e["type"] == "done" for e in out)
    # The drop caught the Stop: nothing held, nothing fired.
    assert all(f == [] for f in flushes), flushes
    assert fires == [], fires
    assert _held(cid) == [], _held(cid)
