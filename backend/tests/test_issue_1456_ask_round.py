"""Issue #1456 (ez-grill): the ask_round tool's backend contract.

A whole grilling round is ONE call: N questions in, one tool result with
N answers out, the agent blocked once for the whole round. This suite pins:

- the loop registers ONE pending wait for the round (the same answer
  future machinery as ask_user) and resolves it with the parsed
  {question, answer, changed} rows,
- `changed` is true only when the user's answer differs from the
  recommendation,
- a scheduled unattended run (policy set, no ask opt-in) never blocks -
  the skip twin of ask_user's #93 guard,
- the hydration registration carries kind "ask_round" (the tape snapshot
  serves it like any question record),
- the schema is offered to interactive local sessions and excluded from
  sub-agents, and the prose list names it (#181 drift guard).
"""
import asyncio
import json

import pytest

from backend.agent import loop, tools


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

    async def fake_chat(messages, tools=None, stream=True):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    return scripts


async def collect(agent_gen):
    out = []
    async for e in agent_gen:
        out.append(json.loads(e))
    return out


ROUND_ARGS = {
    "questions": [
        {
            "question": "Test on the VM harness?",
            "options": [{"label": "VM harness"}, {"label": "Myself"}],
            "recommended": "VM harness",
        },
        {
            "question": "Commit directly?",
            "options": [{"label": "Yes"}, {"label": "No"}],
            "recommended": "1",  # index-as-string: resolves to "No"
        },
    ]
}


@pytest.mark.asyncio
async def test_ask_round_blocks_once_and_returns_parsed_rows(fake_model, tmp_path):
    from backend.db.database import create_conversation

    cid = await create_conversation("ask_round repro")

    fake_model.append(
        [
            {"type": "content", "text": "Let me grill you on the plan."},
            {"type": "tool_calls", "tool_calls": [
                {"id": "r1", "type": "function",
                 "function": {"name": "ask_round",
                              "arguments": json.dumps(ROUND_ARGS)}},
            ]},
            {"type": "finish"},
        ]
    )
    fake_model.append(
        [
            {"type": "content", "text": "Round settled - acting on it."},
            {"type": "finish"},
        ]
    )

    # The user's one submit: a JSON payload of answer rows. Row 2 swaps
    # the recommendation ("1" -> "No" recommended... wait: recommended "1"
    # resolves to option index 1 = "No"; the user answers "Yes" -> changed).
    payload = json.dumps([
        {"question": "Test on the VM harness?", "answer": "VM harness",
         "changed": False},
        {"question": "Commit directly?", "answer": "Yes", "changed": True},
    ])

    async def answer_soon():
        for _ in range(500):
            if f"{cid}:r1" in loop._pending_answers:
                break
            await asyncio.sleep(0.01)
        assert f"{cid}:r1" in loop._pending_answers, "run never registered the round"
        assert await loop.resolve_answer(cid, "r1", payload)

    events, _ = await asyncio.gather(
        collect(loop.run_agent(cid, "go", str(tmp_path))),
        answer_soon(),
    )

    # The tool result the model received: parsed rows with `changed`.
    tool_results = [
        e for e in events
        if e["type"] == "tool_result" and e.get("call_id") == "r1"
    ]
    assert tool_results, [e["type"] for e in events]
    result = tool_results[0]["result"]
    assert result["answers"] == [
        {"question": "Test on the VM harness?", "answer": "VM harness",
         "changed": False},
        {"question": "Commit directly?", "answer": "Yes", "changed": True},
    ]
    # One wait for the whole round: the future was registered exactly once
    # (the loop blocked once, not per question).
    texts = [e.get("text", "") for e in events if e["type"] == "text"]
    assert "Round settled - acting on it." in "\n".join(texts)


@pytest.mark.asyncio
async def test_ask_round_unattended_scheduled_run_never_blocks(tmp_path):
    """The #93 twin: a scheduled run without the ask opt-in gets the skip
    result instead of wedging the turn on an unanswerable wait. Driven
    through the real loop with a policy set and allow_ask_user off."""
    from backend.db.database import create_conversation

    cid = await create_conversation("ask_round unattended")

    fake_model = []

    class FakeStream:
        def __init__(self, events):
            self._events = list(events)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._events:
                raise StopAsyncIteration
            return self._events.pop(0)

    async def fake_chat(messages, tools=None, stream=True):
        return FakeStream([
            {"type": "content", "text": "Grilling unattended."},
            {"type": "tool_calls", "tool_calls": [
                {"id": "r1", "type": "function",
                 "function": {"name": "ask_round",
                              "arguments": json.dumps(ROUND_ARGS)}},
            ]},
            {"type": "finish"},
        ])

    import backend.agent.model_client as mc
    orig = mc.chat
    mc.chat = fake_chat
    try:
        events = []
        async for e in loop.run_agent(
            cid, "go", str(tmp_path),
            policy="scheduled", allow_ask_user=False,
        ):
            events.append(json.loads(e))
    finally:
        mc.chat = orig

    # No wait was ever registered: the run did not block.
    assert f"{cid}:r1" not in loop._pending_answers
    tool_results = [
        e for e in events
        if e["type"] == "tool_result" and e.get("call_id") == "r1"
    ]
    assert tool_results, [e["type"] for e in events]
    result = tool_results[0]["result"]
    assert result["answers"] is None
    assert "skipped" in result["note"]


def test_round_recommendations_resolve_label_and_index():
    recs = loop._round_recommendations(ROUND_ARGS)
    assert recs == ["VM harness", "No"]


def test_round_recommendations_unknown_degrades_to_none():
    args = {"questions": [
        {"question": "q", "options": [{"label": "A"}], "recommended": "ZZZ"},
        {"question": "q2", "options": [{"label": "A"}], "recommended": "9"},
    ]}
    assert loop._round_recommendations(args) == [None, None]


@pytest.mark.asyncio
async def test_ask_round_registration_carries_kind_for_hydration():
    """The tape snapshot serves the round like any question record: the
    registration carries kind "ask_round" so a mid-run subscriber hydrates
    the round card (the pending_question_snapshot accepts it)."""
    from backend.agent import scheduler as scheduler_mod

    CONV = "askround-hydration"
    scheduler_mod._tape_buffers[CONV] = {
        "seq": 0, "running": True, "events": [], "owner": "interactive",
    }
    try:
        loop.note_pending_question(
            CONV, "r1", ROUND_ARGS, kind="ask_round",
        )
        snap = scheduler_mod.tape_snapshot(CONV)
        assert snap["pending_question"]["kind"] == "ask_round"
        assert snap["pending_question"]["args"] == ROUND_ARGS
        # #1456 review: the round rides ONLY the question lane - a gate
        # registration would hydrate a phantom ApprovalCard whose
        # Approve submits the bare word "approve" as a raw answer.
        assert snap["pending_gate"] is None
    finally:
        loop.clear_pending_question(CONV)
        scheduler_mod._tape_buffers.pop(CONV, None)


def test_ask_round_schema_and_prose_present():
    """#181 drift guard's subject: the schema is offered and the prose
    list names it (the parent-prompt guard would fail otherwise)."""
    names = {s["function"]["name"] for s in tools.get_schemas(workspace=None)}
    assert "ask_round" in names
    prompt = loop._default_system_prompt("")
    assert "ask_round" in prompt


def test_ask_round_schema_carries_count_bounds():
    """#1456 review: the schema encodes the advertised 2-8 question
    count with minItems/maxItems (the runtime guard in loop.py stays
    the last word for USABLE-question count, but the schema now says
    the advertised range too)."""
    schema = next(
        s for s in tools.get_schemas(workspace=None)
        if s["function"]["name"] == "ask_round"
    )
    questions = schema["function"]["parameters"]["properties"]["questions"]
    assert questions["minItems"] == 2
    assert questions["maxItems"] == 8


def test_ask_round_excluded_from_subagents():
    from backend.agent import subagents

    defn = subagents.get_agent_def("general-purpose")
    resolved = {
        s["function"]["name"] for s in subagents._resolve_tools(defn, workspace=None)
    }
    assert "ask_round" not in resolved

@pytest.mark.asyncio
async def test_ask_round_empty_questions_never_register_a_wait(fake_model, tmp_path):
    """#1456 review: a round with no usable question must be answered
    with an error BEFORE the wait machinery registers - the frontend
    normalizes an empty round to zero rows, so the phantom card is
    retired as a 409 and no recovery can restore it."""
    from backend.db.database import create_conversation
    cid = await create_conversation("ask_round empty")
    fake_model.append(
        [
            {"type": "content", "text": "Asking an empty round."},
            {"type": "tool_calls", "tool_calls": [
                {"id": "r-empty", "type": "function",
                 "function": {"name": "ask_round",
                              "arguments": json.dumps({"questions": []})}},
            ]},
            {"type": "finish"},
        ]
    )
    fake_model.append([{"type": "content", "text": "Noted."}, {"type": "finish"}])
    events, _ = await asyncio.gather(
        collect(loop.run_agent(cid, "go", str(tmp_path))),
        asyncio.sleep(0.3),
    )
    tool_results = [
        e for e in events
        if e["type"] == "tool_result" and e.get("call_id") == "r-empty"
    ]
    assert tool_results, "expected an ask_round tool_result"
    assert tool_results[0]["result"].get("error")
    # No phantom wait was registered for this call.
    assert f"{cid}:r-empty" not in loop._pending_answers


@pytest.mark.asyncio
async def test_ask_round_blank_questions_never_register_a_wait(fake_model, tmp_path):
    """#1456 review round 3: dict-shaped entries WITHOUT a nonblank
    question string are unusable even though the recommendation list
    resolves to a truthy shape ([None, None]). The guard must count
    usable questions, not recommendations - otherwise the run waits
    while the frontend normalizes every entry away (zero-row card)."""
    from backend.db.database import create_conversation
    cid = await create_conversation("ask_round blank questions")
    fake_model.append(
        [
            {"type": "content", "text": "Asking a blank-question round."},
            {"type": "tool_calls", "tool_calls": [
                {"id": "r-blank", "type": "function",
                 "function": {"name": "ask_round",
                              "arguments": json.dumps({"questions": [{}, {}]})}},
            ]},
            {"type": "finish"},
        ]
    )
    fake_model.append([{"type": "content", "text": "Noted."}, {"type": "finish"}])
    events, _ = await asyncio.gather(
        collect(loop.run_agent(cid, "go", str(tmp_path))),
        asyncio.sleep(0.3),
    )
    tool_results = [
        e for e in events
        if e["type"] == "tool_result" and e.get("call_id") == "r-blank"
    ]
    assert tool_results, "expected an ask_round tool_result"
    assert tool_results[0]["result"].get("error")
    # No phantom wait was registered for this call.
    assert f"{cid}:r-blank" not in loop._pending_answers


def test_ask_round_gate_lane_excluded():
    """#1456 review: an ask_round registration must not surface as
    pending_gate (the approval lane) - only approval and plan gates do."""
    CONV = "askround-gate-lane"
    loop.note_pending_question(CONV, "g1", ROUND_ARGS, kind="ask_round")
    try:
        assert loop.pending_gate_record(CONV) is None
    finally:
        loop.clear_pending_question(CONV)


def test_ask_round_omitted_from_remote_owned_turns():
    """#1456 review: remote dispatch has no ask_round branch, so the
    schema must not be offered on a remote-owned turn (_schemas_for
    filters _LOCAL_ONLY_TOOL_NAMES)."""
    from backend.agent import remote_runner

    offered = {
        s["function"]["name"]
        for s in remote_runner._schemas_for(workspace=None)
    }
    assert "ask_round" not in offered
    assert "ask_user" in offered  # the skill's fallback stays available

    # #1456 review: the prose follows the schema filter's key - the
    # workspace's owning host, not the resolved session. An offline
    # namespaced workspace resolves host=None but STILL executes
    # remotely, so its prompt must omit ask_round too (mirroring the
    # #1428 workspace_map rule).
    # The core-list annotation is the prose entry; the static sub-agent
    # exception list legitimately names the tool regardless of target.
    offline = loop._default_system_prompt("remote:offline-host-1456:/tmp/ws")
    assert "ask_round (put a whole round" not in offline
    local_prompt = loop._default_system_prompt("")
    assert "ask_round (put a whole round" in local_prompt  # local keeps it
