"""#1189 - an automatic fold keeps ONLY the most recent round.

Measured on the owner's dead conversation (window 262,144; real tokens from
the owner's llama.cpp tokenizer on the real rows): the old rule (keep up to
60% of the trigger) folded 15 of 635 rounds, kept 1,255 of 1,289 rows, and
left a prompt of ~232,980 real tokens - STILL above the 231,782 trigger,
with only 29,164 tokens of room. The YCode rule (keep the newest round
only) leaves ~36,550 tokens and frees 225,594.

These tests drive the real engine entry with the inputs the live loop gives
it and assert the OUTCOME: which rows stay word-for-word, and that the fold
leaves real room.
"""
import pytest

from backend.agent import compaction as _policy
from backend.agent import compaction_engine as _engine
from backend.db.database import (
    add_message,
    create_conversation,
    get_conversation,
    get_messages,
    set_conversation_usage,
)

WINDOW = 262_144
MEASURED = 262_007  # the owner's real prompt_tokens: over the trigger


class _FakeMC:
    def __init__(self):
        self.calls = 0
        self.prompt = None

    async def chat(self, messages, **kwargs):
        self.calls += 1
        self.prompt = messages
        return {"choices": [{"message": {"content": "<analysis>a</analysis><summary>HANDOFF</summary>"}}]}


def _rounds(n, per_round_chars=600, tag="A", with_goal=True):
    """`n` assistant-started rounds, each tagged so two batches are
    distinguishable by text (the DB assigns its own ids; text is the only
    stable identity that survives the round-trip). The shape is a long
    tool-heavy turn: an assistant tool call + its tool result."""
    rows = [{"id": 0, "role": "user", "content": "GOAL_MARKER please do the thing"}] if with_goal else []
    for i in range(n):
        rows.append({
            "id": 0, "role": "assistant", "content": "",
            "tool_calls": [{"id": f"{tag}_c{i}", "type": "function",
                            "function": {"name": "read_file",
                                         "arguments": '{"path": "f%d", "note": "%s"}' % (i, "x" * per_round_chars)}}],
        })
        rows.append({"id": 0, "role": "tool", "tool_call_id": f"{tag}_c{i}",
                     "content": "RESULT_%s%d " % (tag, i) + "y" * per_round_chars})
    return rows


async def _seed(cid, rows):
    for r in rows:
        await add_message(cid, r["role"], r["content"],
                          tool_calls=r.get("tool_calls"), tool_call_id=r.get("tool_call_id"))


async def _run(cid, mc, rows, policy=None):
    """Drive the engine with the rows the DB actually stores (its own ids -
    never the fixture's ids: the watermark is a stored row id, and the
    suite's messages table is AUTOINCREMENT across every test)."""
    return await _engine.run_compaction(
        cid, mc, {"model_context": {"m": {"context_window": WINDOW}}}, "m",
        rows=await get_messages(cid), policy=policy or _policy.CompactionPolicy.defaults(),
        circuit_breaker=_policy.CircuitBreaker(), last_compacted_tokens=None,
        cancel_ev=None, emit_status=None)


def _mark(rows):
    """The stable identity of a fixture row: its text, which survives the
    DB round-trip (RESULT_<i> for tool rows, the goal text for the user row)."""
    return [r["content"] for r in rows]


def _estimate(rows):
    return sum(_engine._estimate_tokens(_engine._round_text(r)) for r in _engine.group_into_rounds(rows))


# --------------------------------------------------------------- the rule

@pytest.mark.asyncio
async def test_fold_keeps_only_the_newest_round():
    """THE regression. 60 rounds over the trigger: exactly the newest round
    stays word-for-word; all 59 older rounds (and the leading user row)
    go to the summary. The old rule kept every round whose estimate fit
    60% of the trigger - here that was ALL of them."""
    cid = await create_conversation("keep-newest")
    rows = _rounds(60)
    await _seed(cid, rows)
    await set_conversation_usage(cid, MEASURED, "m")
    mc = _FakeMC()

    stored = await get_messages(cid)
    summary, watermark = await _run(cid, mc, rows)

    assert summary and watermark is not None, "the fold did not run on a conversation over its trigger"
    kept_rows = [r for r in stored if r["id"] > watermark]
    rounds = _engine.group_into_rounds(stored)
    # exactly ONE round kept, and it is the newest
    assert [r["content"] for r in kept_rows] == [r["content"] for r in rounds[-1]], (
        f"kept {len(kept_rows)} rows; expected only the newest round "
        f"({[r['content'][:30] for r in rounds[-1]]})"
    )
    assert len(kept_rows) == 2, "the newest round is its assistant tool call + its tool result"
    assert kept_rows[-1]["content"].startswith("RESULT_A59 "), "the kept round must be the NEWEST"
    # the watermark is the last row of the second-newest round
    assert watermark == max(r["id"] for r in rounds[-2])
    # the leading user message was folded with the older rounds
    assert min(r["id"] for r in stored) <= watermark


@pytest.mark.asyncio
async def test_fold_leaves_real_room_not_just_under_the_trigger():
    """The fold must free MOST of the history, not shave 5% off the top.
    The old rule kept rows worth ~88% of the trigger (estimate units) and
    left the prompt still over the trigger in real tokens."""
    cid = await create_conversation("room")
    rows = _rounds(60)
    await _seed(cid, rows)
    await set_conversation_usage(cid, MEASURED, "m")
    summary, watermark = await _run(cid, _FakeMC(), rows)
    assert watermark is not None
    stored = await get_messages(cid)
    kept_est = _estimate([r for r in stored if r["id"] > watermark])
    total_est = _estimate(stored)
    assert kept_est <= total_est * 0.10, (
        f"the fold kept {kept_est} of {total_est} estimated tokens "
        f"({kept_est / total_est:.0%}); it must free nearly everything"
    )


@pytest.mark.asyncio
async def test_summary_covers_every_folded_round():
    cid = await create_conversation("covers")
    rows = _rounds(8, per_round_chars=40)
    await _seed(cid, rows)
    await set_conversation_usage(cid, MEASURED, "m")
    mc = _FakeMC()
    _, watermark = await _run(cid, mc, rows)
    assert watermark is not None
    sent = mc.prompt[-1]["content"]
    for i in range(7):  # rounds 0..6 are folded
        assert f"RESULT_A{i} " in sent, f"folded round {i} is missing from the summary request"
    assert "GOAL_MARKER" in sent, "the leading user message was not folded into the summary"
    assert "RESULT_A7 " not in sent, "the kept round must not be summarized"


@pytest.mark.asyncio
async def test_previous_summary_is_carried_forward():
    cid = await create_conversation("carry")
    await _seed(cid, _rounds(6, per_round_chars=40, tag="A"))
    await set_conversation_usage(cid, MEASURED, "m")
    first, wm1 = await _run(cid, _FakeMC(), None)
    assert wm1 is not None
    conv = await get_conversation(cid)
    assert conv["compaction_summary"] == first
    # the turn grows again past the trigger -> a second fold
    # a SECOND batch of rounds, distinguishable by text
    await _seed(cid, _rounds(6, per_round_chars=40, tag="B", with_goal=False))
    await set_conversation_usage(cid, MEASURED, "m")
    mc = _FakeMC()
    second, wm2 = await _run(cid, mc, None, policy=_policy.CompactionPolicy.defaults())
    assert wm2 is not None and wm2 > wm1
    sent = mc.prompt[-1]["content"]
    assert "HANDOFF" in sent, "the previous summary must be carried into the new summary request"
    # The first fold kept round A5. It is older than the newest round now, so
    # it is folded on this pass (that is what "keep only the newest" means).
    assert "RESULT_A5 " in sent, "the previously-kept round must be folded on the second pass"
    # Rounds A0..A4 were summarized in the FIRST fold: they sit at or before
    # the first watermark and must never reach the summarizer again.
    for i in range(5):
        assert f"RESULT_A{i} " not in sent, f"row under the prior watermark reached the summarizer again (A{i})"
    assert "RESULT_B0 " in sent and "RESULT_B4 " in sent, "the new older rounds must be folded"
    # the newest round stays word-for-word
    assert "RESULT_B5 " not in sent, "the newest round must not be summarized"
    # replay now = summary + the newest round only (B5)
    from backend.agent.loop import load_history
    replayed = await load_history(cid)
    assert len(replayed) == 3, f"replay carried {len(replayed) - 1} rows; expected the newest round (2 rows)"
    assert replayed[2]["content"].startswith("RESULT_B5 ")


@pytest.mark.asyncio
async def test_replay_after_fold_is_summary_plus_newest_round():
    from backend.agent.loop import load_history

    cid = await create_conversation("replay")
    rows = _rounds(10, per_round_chars=40, tag="R")
    await _seed(cid, rows)
    await set_conversation_usage(cid, MEASURED, "m")
    summary, watermark = await _run(cid, _FakeMC(), rows)
    stored = await get_messages(cid)
    replayed = await load_history(cid)
    assert replayed[0]["role"] == "user"
    assert "<compacted_history>" in replayed[0]["content"]
    assert "HANDOFF" in replayed[0]["content"]
    # then only the kept round: its assistant row then its tool row
    kept = [r for r in stored if r["id"] > watermark]
    assert len(kept) == 2
    assert len(replayed) == 1 + len(kept), f"replay kept {len(replayed) - 1} rows, expected {len(kept)}"
    assert replayed[1]["tool_calls"][0]["id"] == kept[0]["tool_calls"][0]["id"]
    assert replayed[2]["content"].startswith("RESULT_R9 ")
    # a tool result is never without its tool call before it
    for i, m in enumerate(replayed[1:], 1):
        if m["role"] == "tool":
            assert replayed[i - 1].get("tool_calls"), "orphaned tool result in the replay"


@pytest.mark.asyncio
async def test_transcript_is_immutable():
    cid = await create_conversation("immutable")
    rows = _rounds(10, per_round_chars=40)
    await _seed(cid, rows)
    before = [(m["id"], m["role"], m["content"]) for m in await get_messages(cid)]
    await set_conversation_usage(cid, MEASURED, "m")
    _, watermark = await _run(cid, _FakeMC(), None)
    assert watermark is not None, "the fold did not run; the immutability check below is vacuous"
    after = [(m["id"], m["role"], m["content"]) for m in await get_messages(cid)]
    assert after == before


@pytest.mark.asyncio
async def test_kept_round_keeps_its_own_user_question():
    """A round is ASSISTANT-started, so in a normal chat (user, assistant,
    user, assistant, ...) each user question sits at the END of the earlier
    round. "Keep the newest round" must keep that question with the answer
    it asks for - never send it to the summary and leave the model with an
    answer that has no request before it."""
    cid = await create_conversation("question-stays")
    rows = []
    for i in range(8):
        rows.append({"id": 0, "role": "user", "content": f"QUESTION_{i} please do step {i}"})
        rows.append({"id": 0, "role": "assistant", "content": f"ANSWER_{i} done " + "z" * 200})
    await _seed(cid, rows)
    await set_conversation_usage(cid, MEASURED, "m")
    mc = _FakeMC()
    summary, watermark = await _run(cid, mc, None)
    assert watermark is not None
    kept = [r["content"] for r in await get_messages(cid) if r["id"] > watermark]
    assert len(kept) == 2, f"expected the question + its answer, got {len(kept)} rows"
    assert kept[0].startswith("QUESTION_7 "), "the newest user question must stay word-for-word"
    assert kept[1].startswith("ANSWER_7 "), "the newest answer must stay word-for-word"
    sent = mc.prompt[-1]["content"]
    assert "QUESTION_7" not in sent, "the kept question was also summarized"
    assert "QUESTION_6" in sent and "ANSWER_6" in sent, "the older exchange must be summarized"


@pytest.mark.asyncio
async def test_several_queued_user_messages_all_stay_with_the_kept_round():
    """Steer/queue can land several user rows in a row before the final
    answer. All of them are requests for the kept round: none is folded."""
    cid = await create_conversation("multi-question")
    rows = [{"id": 0, "role": "user", "content": "QUESTION_first"}]
    for i in range(5):
        rows.append({"id": 0, "role": "assistant", "content": f"ANSWER_{i} " + "z" * 200})
        rows.append({"id": 0, "role": "user", "content": f"FOLLOWUP_{i} and also this"})
    # CodeRabbit nitpick (PR #1192): the queued rows must be CONSECUTIVE.
    # With an assistant row between them the boundary round holds a single
    # user row and a bug that keeps only one trailing user still passes.
    # Two user rows back-to-back above the watermark exercise the
    # multi-user suffix handling in _split_rounds (compaction_engine).
    rows.append({"id": 0, "role": "user", "content": "FOLLOWUP_5b and one more thing"})
    rows.append({"id": 0, "role": "assistant", "content": "FINAL_ANSWER " + "z" * 200})
    await _seed(cid, rows)
    await set_conversation_usage(cid, MEASURED, "m")
    mc = _FakeMC()
    summary, watermark = await _run(cid, mc, None)
    assert watermark is not None
    kept = [r["content"] for r in await get_messages(cid) if r["id"] > watermark]
    assert [k.split()[0] for k in kept] == [
        "FOLLOWUP_4", "FOLLOWUP_5b", "FINAL_ANSWER"
    ], kept
    sent = mc.prompt[-1]["content"]
    assert "FOLLOWUP_4" not in sent and "FOLLOWUP_5b" not in sent
    assert "FINAL_ANSWER" not in sent


@pytest.mark.asyncio
async def test_tool_heavy_turn_keeps_last_step_with_its_results():
    """The owner's real shape: ONE user message, then hundreds of assistant
    tool-call steps inside the same turn. The last step is kept with its
    tool result; the first user message is the goal and is summarized with
    the older steps (it is not a question for the last step)."""
    cid = await create_conversation("tool-heavy")
    rows = _rounds(40)
    await _seed(cid, rows)
    await set_conversation_usage(cid, MEASURED, "m")
    summary, watermark = await _run(cid, _FakeMC(), None)
    kept = [r for r in await get_messages(cid) if r["id"] > watermark]
    assert len(kept) == 2 and kept[-1]["content"].startswith("RESULT_A39 ")
    assert kept[0]["tool_calls"][0]["id"] == "A_c39"


# ------------------------------------------------- nothing-to-fold states

@pytest.mark.asyncio
async def test_single_round_cannot_fold():
    """One round: the newest round is all there is. Nothing older exists."""
    cid = await create_conversation("single")
    rows = [{"id": 0, "role": "user", "content": "GOAL"},
            {"id": 0, "role": "assistant", "content": "big " * 5000}]
    await _seed(cid, rows)
    await set_conversation_usage(cid, MEASURED, "m")
    mc = _FakeMC()
    summary, watermark = await _run(cid, mc, None)
    assert summary is None and watermark is None
    assert mc.calls == 0
    conv = await get_conversation(cid)
    assert conv["compaction_watermark"] is None


@pytest.mark.asyncio
async def test_under_trigger_does_not_fold():
    cid = await create_conversation("under")
    rows = _rounds(20)
    await _seed(cid, rows)
    await set_conversation_usage(cid, 1_000, "m")
    mc = _FakeMC()
    assert await _run(cid, mc, None) == (None, None)
    assert mc.calls == 0


@pytest.mark.asyncio
async def test_broken_summarizer_records_failure_and_writes_no_watermark():
    class Broken:
        async def chat(self, messages, **kwargs):
            return {"choices": [{"message": {"content": "   "}}]}

    cid = await create_conversation("broken")
    await _seed(cid, _rounds(10))
    await set_conversation_usage(cid, MEASURED, "m")
    breaker = _policy.CircuitBreaker()
    calls = {"n": 0}

    class Broken:
        async def chat(self, messages, **kwargs):
            calls["n"] += 1
            # #1215: the summary call streams now. The broken summarizer
            # commits NOTHING (whitespace-only content), so YCode's rule
            # sends it to the non-streaming fallback - one logical call,
            # two provider requests. Count logical calls, not requests.
            if kwargs.get("stream"):
                async def _blank_stream():
                    yield {"type": "content", "text": "   "}
                    yield {"type": "finish", "reason": "stop"}
                return _blank_stream()
            return {"choices": [{"message": {"content": "   "}}]}

    summary, wm = await _engine.run_compaction(
        cid, Broken(), {"model_context": {"m": {"context_window": WINDOW}}}, "m",
        rows=await get_messages(cid), policy=_policy.CompactionPolicy.defaults(),
        circuit_breaker=breaker, last_compacted_tokens=None,
        cancel_ev=None, emit_status=None)
    # #1215: 2 provider requests = ONE logical call (the stream + the
    # non-streaming fallback YCode's rule takes when nothing committed).
    assert calls["n"] == 2, "the summarizer was never called, so this test proved nothing"
    assert summary is None and wm is None
    assert breaker.consecutive_failures == 1
    assert (await get_conversation(cid))["compaction_watermark"] is None


# ------------------------------------------------------- explicit opt-out

def test_explicit_keep_fraction_preserves_token_budget_rule():
    """Owners who want more word-for-word history opt in with keep_fraction.
    The default (0 / unset) is the YCode rule."""
    p = _policy.CompactionPolicy.defaults()
    assert p.keep_rounds == 1 and p.keep_fraction == 0.0
    legacy = _policy.CompactionPolicy(keep_fraction=0.6)
    assert _policy.rounds_to_keep(legacy, n_rounds=40) is None  # "use the token budget"
    assert _policy.rounds_to_keep(p, n_rounds=40) == 1
    assert _policy.rounds_to_keep(_policy.CompactionPolicy(keep_rounds=3), n_rounds=40) == 3
    # never keep every round (that would be a no-op fold), never below 1
    assert _policy.rounds_to_keep(_policy.CompactionPolicy(keep_rounds=99), n_rounds=40) == 39
    assert _policy.rounds_to_keep(_policy.CompactionPolicy(keep_rounds=0), n_rounds=40) == 1
