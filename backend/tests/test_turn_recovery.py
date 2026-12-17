"""Turn-recovery regression tests: truncated tool args, mid-stream drops,
retry scoping, and JSON-safe tool-result clipping.

These simulate model responses by stubbing model_client.chat, so no real
provider is contacted.
"""
import json

import pytest

from backend.agent import loop as agent_loop
from backend.db.database import create_conversation, get_messages


def sse_stream(*events):
    async def it():
        for e in events:
            yield e

    return it()


class FakeChat:
    """Callable standing in for model_client.chat; yields scripted streams."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list] = []

    async def __call__(self, messages, tools=None, stream=False):
        self.calls.append([dict(m) for m in messages])
        return sse_stream(*self.responses.pop(0))


async def run_turn(monkeypatch, responses, workspace="."):
    fake = FakeChat(responses)
    monkeypatch.setattr(agent_loop.model_client, "chat", fake)
    cid = await create_conversation("t", workspace)
    out = []
    async for line in agent_loop.run_agent(cid, "hello", workspace):
        out.append(json.loads(line))
    return fake, out


def tool_call(args: str, name: str = "read_file", id: str = "call1"):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": args}}


@pytest.mark.asyncio
async def test_truncated_args_get_truncation_error_not_invalid_json(monkeypatch):
    """finish_reason=length + cut-off JSON args must tell the model the
    output was clipped — 'Invalid JSON arguments' made it retry the same
    call and truncate again (the reread-same-file loop)."""
    _, out = await run_turn(
        monkeypatch,
        [
            [
                {"type": "tool_calls", "tool_calls": [tool_call('{"path": "src/ma')]},
                {"type": "finish", "reason": "length"},
            ],
            # After the corrective result the model gives up gracefully.
            [{"type": "content", "text": "ok"}, {"type": "finish", "reason": "stop"}],
        ],
    )
    results = [e for e in out if e["type"] == "tool_result"]
    assert len(results) == 1
    assert "max output tokens" in results[0]["result"]["error"]
    assert "Invalid JSON" not in results[0]["result"]["error"]
    assert any(event["type"] == "done" for event in out)


@pytest.mark.asyncio
async def test_unparseable_args_without_truncation_keep_old_message(monkeypatch):
    _, out = await run_turn(
        monkeypatch,
        [
            [
                {"type": "tool_calls", "tool_calls": [tool_call("{oops")]},
                {"type": "finish", "reason": "stop"},
            ],
            [{"type": "content", "text": "ok"}, {"type": "finish", "reason": "stop"}],
        ],
    )
    result = next(e for e in out if e["type"] == "tool_result")["result"]
    assert result["error"].startswith("Invalid JSON arguments")


@pytest.mark.asyncio
async def test_length_finish_on_text_answer_appends_note(monkeypatch):
    _, out = await run_turn(
        monkeypatch,
        [[{"type": "content", "text": "half an ans"}, {"type": "finish", "reason": "length"}]],
    )
    assert any(event["type"] == "done" for event in out)
    notes = [e for e in out if e["type"] == "text" and "truncated" in e.get("text", "")]
    assert notes


@pytest.mark.asyncio
async def test_midstream_model_error_retries_byte_identical(monkeypatch):
    class ExplodingThenFine(FakeChat):
        async def __call__(self, messages, tools=None, stream=False):
            self.calls.append(messages)
            if len(self.calls) == 1:
                async def boom():
                    raise agent_loop.model_client.ModelError("503 bad gateway")
                    yield  # pragma: no cover
                return boom()
            return sse_stream(
                *([{"type": "content", "text": "fine"}, {"type": "finish", "reason": "stop"}])
            )

    fake = ExplodingThenFine([])
    monkeypatch.setattr(agent_loop.model_client, "chat", fake)
    cid = await create_conversation("t", ".")
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "hello", ".")]
    assert len(fake.calls) == 2, "retry must happen after a mid-stream failure"
    # Byte-stable retry: the retry re-sends the identical prompt. Appending
    # corrective context between attempts mutated the prompt — the model
    # never saw it (infra failure), and on prefix-caching providers the
    # mutation killed the cache and re-prefilled the whole grown tail.
    assert [dict(m) for m in fake.calls[0]] == [dict(m) for m in fake.calls[1]]
    assert any(event["type"] == "done" for event in out)


@pytest.mark.asyncio
async def test_model_timeout_is_not_retried(monkeypatch):
    """A read timeout fires while the provider is still prefilling (local
    servers stream no bytes until the first token). Retrying would re-send
    into the busy slot — and any prompt mutation makes the next prefill even
    longer (the retry treadmill). The timeout must surface instead."""

    class TimeoutsOnceThenWouldBeFine(FakeChat):
        async def __call__(self, messages, tools=None, stream=False):
            self.calls.append(messages)
            async def slow():
                raise agent_loop.model_client.ModelTimeout(
                    "no response from local after 3600s (timeout)"
                )
                yield  # pragma: no cover
            return slow()

    fake = TimeoutsOnceThenWouldBeFine(
        [[{"type": "content", "text": "fine"}, {"type": "finish", "reason": "stop"}]]
    )
    monkeypatch.setattr(agent_loop.model_client, "chat", fake)
    cid = await create_conversation("t", ".")
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "hello", ".")]
    assert len(fake.calls) == 1, "a timeout must never be retried"
    assert any(event["type"] == "error" for event in out)
    assert not any(event["type"] == "done" for event in out)


@pytest.mark.asyncio
async def test_two_failures_surface_error(monkeypatch):
    class AlwaysBoom(FakeChat):
        async def __call__(self, messages, tools=None, stream=False):
            self.calls.append(messages)
            async def boom():
                raise agent_loop.model_client.ModelError("503 again")
                yield  # pragma: no cover
            return boom()

    fake = AlwaysBoom([])
    monkeypatch.setattr(agent_loop.model_client, "chat", fake)
    cid = await create_conversation("t", ".")
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "hello", ".")]
    assert len(fake.calls) == 2, "exactly one retry"
    assert any(event["type"] == "error" for event in out)


@pytest.mark.asyncio
async def test_empty_stream_with_no_finish_is_retryable(monkeypatch):
    """A stream that just stops (connection drop) must not be treated as a
    final answer; the retry then completes the turn."""
    class DropThenFine(FakeChat):
        async def __call__(self, messages, tools=None, stream=False):
            self.calls.append(messages)
            if len(self.calls) == 1:
                async def dropped():
                    # partial content, then the connection dies: replicates
                    # _stream_response raising on a missing [DONE]/finish
                    yield {"type": "content", "text": "par"}
                    raise agent_loop.model_client.ModelError(
                        "model stream ended without a finish reason"
                    )
                return dropped()
            return sse_stream(
                {"type": "content", "text": "fine"},
                {"type": "finish", "reason": "stop"},
            )

    fake = DropThenFine([])
    monkeypatch.setattr(agent_loop.model_client, "chat", fake)
    cid = await create_conversation("t", ".")
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "hello", ".")]
    assert len(fake.calls) == 2
    assert any(event["type"] == "done" for event in out)


def test_clip_result_str_keeps_json_valid():
    big = {"path": "f.py", "content": "x" * 50_000}
    s = agent_loop._clip_result_str(big, limit=5_000)
    assert len(s) <= 5_200
    parsed = json.loads(s)  # must not raise
    assert "truncated" in parsed["note"]
    assert parsed["path"] == "f.py"


def test_clip_result_str_passthrough_small():
    s = agent_loop._clip_result_str({"ok": True})
    assert json.loads(s) == {"ok": True}


@pytest.mark.asyncio
async def test_fatal_error_persists_a_failure_marker(monkeypatch):
    """A turn that dies mid-stream must leave a record: the user message is
    already stored, so without a marker the transcript would read as if the
    turn never ran (the audit-trail lie)."""
    class AlwaysBoom(FakeChat):
        async def __call__(self, messages, tools=None, stream=False):
            async def boom():
                raise agent_loop.model_client.ModelError("503 again")
                yield  # pragma: no cover
            return boom()

    monkeypatch.setattr(agent_loop.model_client, "chat", AlwaysBoom([]))
    cid = await create_conversation("t", ".")
    out = [json.loads(l) async for l in agent_loop.run_agent(cid, "hello", ".")]
    assert any(event["type"] == "error" for event in out)

    rows = await get_messages(cid)
    roles = [r["role"] for r in rows]
    assert "system" in roles, "failure marker must be persisted"
    marker = next(r for r in rows if r["role"] == "system")
    assert marker["content"].startswith("turn failed:")
    assert "503 again" in marker["content"]


@pytest.mark.asyncio
async def test_resume_does_not_duplicate_the_user_message(monkeypatch):
    """persist_user=False (the resume path) must not store the prompt again;
    the model still sees it via the replayed history."""
    captured = FakeChat([])
    async def capture_chat(messages, tools=None, stream=False):
        captured.calls.append([dict(m) for m in messages])
        return sse_stream(
            {"type": "content", "text": "ok"},
            {"type": "finish", "reason": "stop"},
        )

    monkeypatch.setattr(agent_loop.model_client, "chat", capture_chat)
    cid = await create_conversation("t", ".")
    out = [
        json.loads(l)
        async for l in agent_loop.run_agent(
            cid, "the original prompt", ".", persist_user=False
        )
    ]
    assert any(event["type"] == "done" for event in out)

    rows = await get_messages(cid)
    user_rows = [r for r in rows if r["role"] == "user"]
    assert len(user_rows) == 0, "resume must not persist the user message again"
    # The model still received the prompt through replayed history — here the
    # history is empty (nothing persisted), so the loop sends the text itself.
    # Verify via the turn completing without a model-visible error.
    assert any(e["type"] == "text" and e.get("text") == "ok" for e in out)


@pytest.mark.asyncio
async def test_resume_replays_prior_history(monkeypatch):
    """Resume builds model context from persisted history: a previously
    stored user message is visible to the model without re-persisting."""
    seen: list[list] = []

    async def capture_chat(messages, tools=None, stream=False):
        seen.append([dict(m) for m in messages])
        return sse_stream(
            {"type": "content", "text": "ok"},
            {"type": "finish", "reason": "stop"},
        )

    monkeypatch.setattr(agent_loop.model_client, "chat", capture_chat)
    cid = await create_conversation("t", ".")
    # First turn stores the user message normally.
    async for _ in agent_loop.run_agent(cid, "the original prompt", "."):
        pass
    # Second turn is a resume: same prompt text, nothing re-persisted.
    async for _ in agent_loop.run_agent(
        cid, "the original prompt", ".", persist_user=False
    ):
        pass

    rows = await get_messages(cid)
    user_rows = [r for r in rows if r["role"] == "user"]
    assert len(user_rows) == 1, "resume must not duplicate the stored prompt"
    # The resumed model call saw the stored prompt in its history.
    resumed_messages = seen[-1]
    assert any(
        m["role"] == "user" and "the original prompt" in str(m.get("content", ""))
        for m in resumed_messages
    )


# ---------------------------------------------------------------------------
# #1232: unparseable tool-call args must be repaired everywhere a request
# (or a replay of one) is BUILT, not only where the row is persisted.
#
# The persist-side sanitizer (#1058) repairs the DB copy, but two poison
# surfaces survived:
#   1. the in-flight `messages` list keeps the RAW truncated string, so the
#      lenient branch's own "retry with a much shorter call" follow-up
#      request still embeds it - a --jinja llama.cpp parses history args at
#      ingress and 500s the whole request before any generation;
#   2. any assistant row persisted before #1058 (or by a future persist-path
#      gap) replays verbatim and kills every resume of that conversation.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_truncated_args_are_repaired_in_the_followup_request(monkeypatch):
    """finish_reason=length: the SAME request that carries the lenient
    retry-advice result must carry PARSEABLE args for the cut call - the
    raw truncated string 500s the follow-up at provider ingress (#1232)."""
    fake, out = await run_turn(
        monkeypatch,
        [
            [
                {"type": "tool_calls", "tool_calls": [tool_call('{"path": "src/ma')]},
                {"type": "finish", "reason": "length"},
            ],
            [{"type": "content", "text": "ok"}, {"type": "finish", "reason": "stop"}],
        ],
    )
    assert len(fake.calls) == 2
    followup_tool_calls = fake.calls[1][-2].get("tool_calls")
    assert followup_tool_calls, "assistant call must be in the follow-up request"
    args = followup_tool_calls[0]["function"]["arguments"]
    json.loads(args)  # must not raise: the provider parses this at ingress
    assert "truncated" in args


@pytest.mark.asyncio
async def test_unparseable_args_without_truncation_are_repaired_in_followup(monkeypatch):
    """The non-length malformed-args branch (plain Invalid JSON) must repair
    the in-memory copy too - the follow-up request rides the same history."""
    fake, out = await run_turn(
        monkeypatch,
        [
            [
                {"type": "tool_calls", "tool_calls": [tool_call("{oops")]},
                {"type": "finish", "reason": "stop"},
            ],
            [{"type": "content", "text": "ok"}, {"type": "finish", "reason": "stop"}],
        ],
    )
    assert len(fake.calls) == 2
    followup_tool_calls = fake.calls[1][-2].get("tool_calls")
    assert followup_tool_calls
    json.loads(followup_tool_calls[0]["function"]["arguments"])  # must not raise


def test_replay_rows_repairs_stored_verbatim_truncated_args():
    """A stored assistant row with verbatim truncated args (pre-#1058 poison)
    must replay with parseable args - replay is where every resume request
    is built, so it is the last line of defense for stored rows."""
    rows = [
        {"id": 1, "role": "user", "content": "go"},
        {
            "id": 2,
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_poison", "type": "function",
                 "function": {"name": "bash", "arguments": '{"command": "echo hi'}}
            ],
        },
        {"id": 3, "role": "tool", "tool_call_id": "call_poison", "content": "{}"},
    ]
    replayed = agent_loop._replay_rows(rows)
    assistant = next(m for m in replayed if m.get("tool_calls"))
    json.loads(assistant["tool_calls"][0]["function"]["arguments"])  # must not raise
    assert "truncated" in assistant["tool_calls"][0]["function"]["arguments"]


def test_replay_rows_leaves_valid_args_untouched():
    """Healthy rows replay byte-identically - the repair is a no-op there."""
    rows = [
        {"id": 1, "role": "user", "content": "go"},
        {
            "id": 2,
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_ok", "type": "function",
                 "function": {"name": "bash", "arguments": '{"command": "echo hi"}'}}
            ],
        },
        {"id": 3, "role": "tool", "tool_call_id": "call_ok", "content": "{}"},
    ]
    replayed = agent_loop._replay_rows(rows)
    assistant = next(m for m in replayed if m.get("tool_calls"))
    assert assistant["tool_calls"][0]["function"]["arguments"] == '{"command": "echo hi"}'

# ---------------------------------------------------------------------------
# #1233 review round: three gaps around the same repair helper.
#   1. a streamed call with id+name but NO argument delta keeps arguments:""
#      - the seams' `or "{}"` fallback decodes it to {} (json.loads itself
#      REJECTS ""), so the malformed-args branch never runs and "" rides
#      the follow-up request (provider ingress parsers refuse it);
#   2. spawn_agent delegations (batch build + guard-denied) never reached
#      the repair - a garbage args string went back to the model raw;
#   3. a deep-nested legacy args string raises RecursionError, not
#      JSONDecodeError, so replay (and thus every resume) died on it.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_args_are_repaired_in_followup_and_execution_gets_empty_object(
    monkeypatch,
):
    """Streamed call with an id and a name and no argument delta: the
    follow-up request must carry "{}" (parseable AND not the empty string
    the provider's ingress parser refuses) while execution still receives
    the empty-object decode - never the truncated-placeholder."""
    exec_args: list = []

    async def fake_execute(name, args, ws, **kw):
        exec_args.append(args)
        return {"output": "probe", "exit_code": 0}

    monkeypatch.setattr(agent_loop, "execute_tool", fake_execute)
    fake, out = await run_turn(
        monkeypatch,
        [
            [
                {"type": "tool_calls", "tool_calls": [tool_call("", name="bash")]},
                {"type": "finish", "reason": "stop"},
            ],
            [{"type": "content", "text": "ok"}, {"type": "finish", "reason": "stop"}],
        ],
    )
    assert exec_args == [{}], "execution must decode empty args as {}"
    assert any(e["type"] == "done" for e in out)
    assert len(fake.calls) == 2
    followup_tc = fake.calls[1][-2].get("tool_calls")
    assert followup_tc, "assistant call must be in the follow-up request"
    args = followup_tc[0]["function"]["arguments"]
    assert args == "{}", f'follow-up must carry the empty OBJECT, got {args!r}'
    json.loads(args)  # and it must parse


@pytest.mark.asyncio
async def test_malformed_spawn_args_are_repaired_in_the_followup_request(monkeypatch):
    """A delegation whose arguments string is garbage ("{oops") must not
    ride the follow-up request raw: the batch build's json.loads used to
    swallow the error (args={}) while the shared assistant message kept
    the raw string. The delegation still executes - with agent_type None
    it gets the agent-type error, never a launch."""
    ran: list = []
    seen_calls: list = []

    async def fake_spawn_batch(calls, ws, cancel_ev, **kw):
        seen_calls.extend(calls)
        ran.extend(c["call_id"] for c in calls)
        return {
            c["call_id"]: {
                "error": f"Unknown agent_type: {c.get('agent_type')}",
                "available": "explore, general-purpose",
            }
            for c in calls
        }

    monkeypatch.setattr(agent_loop.subagents_mod, "spawn_batch", fake_spawn_batch)
    fake, out = await run_turn(
        monkeypatch,
        [
            [
                {"type": "tool_calls",
                 "tool_calls": [tool_call("{oops", name="spawn_agent")]},
                {"type": "finish", "reason": "stop"},
            ],
            [{"type": "content", "text": "ok"}, {"type": "finish", "reason": "stop"}],
        ],
    )
    assert ran, "the delegation must still execute (agent-type error path)"
    # the decode contract is unchanged: spawn_batch receives {} for
    # unparseable args (its agent-type check rejects, never launches) -
    # only the history copy is repaired
    assert seen_calls[0]["args"] == {}
    assert len(fake.calls) == 2
    followup_tc = fake.calls[1][-2].get("tool_calls")
    assert followup_tc
    args = followup_tc[0]["function"]["arguments"]
    json.loads(args)  # the provider parses this at ingress - must not raise
    assert args != "{oops"
    results = [e for e in out if e["type"] == "tool_result"]
    assert results and "Unknown agent_type" in json.dumps(results[0]["result"])


def test_replay_rows_repairs_deep_nested_and_empty_args():
    """A legacy row with deeply nested args raises RecursionError from
    json.loads (the C decoder's stack, not JSONDecodeError) - replay must
    placeholder it, not die (every resume of that conversation would die
    with it). A stored empty-args call replays to "{}".""" 
    # depth 100k: deep enough that json.loads blows the C decoder's stack
    # (RecursionError) on current CPython - depth 2000 only ever raised
    # JSONDecodeError on 3.12+ interpreters.
    poison = '{"x":' + "[" * 100_000
    rows = [
        {"id": 1, "role": "user", "content": "go"},
        {"id": 2, "role": "assistant", "content": "", "tool_calls": [
            {"id": "call_deep", "type": "function",
             "function": {"name": "bash", "arguments": poison}},
        ]},
        {"id": 3, "role": "tool", "tool_call_id": "call_deep", "content": "{}"},
        {"id": 4, "role": "assistant", "content": "", "tool_calls": [
            {"id": "call_empty", "type": "function",
             "function": {"name": "bash", "arguments": ""}},
        ]},
        {"id": 5, "role": "tool", "tool_call_id": "call_empty", "content": "{}"},
    ]
    replayed = agent_loop._replay_rows(rows)
    tcs = [tc for m in replayed for tc in (m.get("tool_calls") or [])]
    deep = next(tc for tc in tcs if tc["id"] == "call_deep")
    empty = next(tc for tc in tcs if tc["id"] == "call_empty")
    assert json.loads(deep["function"]["arguments"]) == {
        "error": "tool arguments were unparseable or truncated before persist"}
    assert json.loads(empty["function"]["arguments"]) == {}

@pytest.mark.asyncio
async def test_deep_nested_batch_member_does_not_crash_the_turn(monkeypatch):
    """A valid read followed by a deeply nested read in ONE batch: the
    batch announcement's decode (tool_start) runs before any member
    executes - a RecursionError there ended the turn before the
    malformed-args path could record anything. The valid member must
    still run with its real args; the poisoned member must take the
    member-level malformed contract ({"error": "Invalid JSON
    arguments"}), and the follow-up request must stay parseable."""
    exec_args: list = []

    async def fake_execute(name, args, ws, **kw):
        exec_args.append(dict(args))
        return {"output": "probe", "exit_code": 0}

    monkeypatch.setattr(agent_loop, "execute_tool", fake_execute)
    poison = '{"path":' + "[" * 100_000
    fake, out = await run_turn(
        monkeypatch,
        [
            [
                {"type": "tool_calls", "tool_calls": [
                    tool_call('{"path": "f.txt"}', name="read_file", id="call_ok"),
                    tool_call(poison, name="read_file", id="call_deep"),
                ]},
                {"type": "finish", "reason": "stop"},
            ],
            [{"type": "content", "text": "ok"}, {"type": "finish", "reason": "stop"}],
        ],
    )
    assert any(e["type"] == "done" for e in out), (
        "the batch announcement must not crash the turn")
    starts = [e for e in out if e["type"] == "tool_start"]
    assert len(starts) == 2, "both members must be announced"
    assert exec_args[0] == {"path": "f.txt"}, (
        "the valid member must execute with its real args")
    assert exec_args[1] == {"error": "Invalid JSON arguments"}, (
        "the poisoned member must take the member-level malformed contract")
    assert len(fake.calls) == 2
    roles = [m.get("role") for m in fake.calls[1]]
    assistants = [m for m in fake.calls[1] if m.get("role") == "assistant"]
    followup_tc = assistants[0].get("tool_calls")
    assert followup_tc and len(followup_tc) == 2, f"roles={roles}"
    for tc in followup_tc:
        json.loads(tc["function"]["arguments"])  # provider parses at ingress
