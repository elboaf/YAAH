"""Endpoint-free regression for #1058: a tool call whose arguments the model
emitted as unparseable JSON must never be persisted verbatim.

The bug chain: a provider-side truncation produced tool-call arguments cut
mid-string (the same class of cut that made the provider answer 500 "Failed
to parse tool call arguments as JSON"). The local loop tolerated the bad
args at execution time (an error result), but the assistant ROW carried the
malformed call verbatim. Every later resume replays that row, the provider
rejects the whole request with 500, and the chat is unresumable — the error
names the very row that was persisted.

Fix at the persistence layer (db.add_message): assistant tool calls with
malformed arguments are stored with a well-formed placeholder. The live
loop reads the in-memory tool_calls (unaffected); replay stays valid
because the call is still answered by its tool-result row.
"""

import json

import pytest

from backend.agent import loop as agent_loop
from backend.db.database import (
    add_message,
    create_conversation,
    get_messages,
    _sanitize_tool_calls,
)


def tool_call(args: str, name: str = "edit_file", id: str = "call1"):
    return {"id": id, "type": "function",
            "function": {"name": name, "arguments": args}}


def sse_stream(*events):
    async def it():
        for e in events:
            yield e

    return it()


class FakeChat:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list] = []

    async def __call__(self, messages, tools=None, stream=False):
        self.calls.append([dict(m) for m in messages])
        return sse_stream(*self.responses.pop(0))


@pytest.mark.asyncio
async def test_add_message_stores_placeholder_for_malformed_args():
    """The persisted row must parse cleanly and keep the call answered."""
    cid = await create_conversation("t", ".")
    mid = await add_message(
        cid, "assistant", "", tool_calls=[tool_call('{"path": "src/ma')]
    )
    rows = await get_messages(cid)
    row = next(r for r in rows if r["id"] == mid)
    stored = row["tool_calls"]
    # The stored payload parses, and every call's arguments parse too.
    tcs = json.loads(stored) if isinstance(stored, str) else stored
    assert tcs[0]["id"] == "call1"
    assert tcs[0]["function"]["name"] == "edit_file"
    json.loads(tcs[0]["function"]["arguments"])  # must not raise


@pytest.mark.asyncio
async def test_add_message_keeps_well_formed_calls_untouched():
    cid = await create_conversation("t", ".")
    good = tool_call('{"path": "a.py"}')
    await add_message(cid, "assistant", "", tool_calls=[good])
    rows = await get_messages(cid)
    stored = rows[-1]["tool_calls"]
    tcs = json.loads(stored) if isinstance(stored, str) else stored
    assert tcs == [good]


@pytest.mark.asyncio
async def test_full_resume_after_malformed_args_call(monkeypatch):
    """The user-facing contract: a turn whose model emitted cut-off tool
    arguments is followed by a successful resume — the poisoned replay the
    provider used to reject with 500 must not happen."""
    responses = [
        # Turn 1: the model emits a tool call with arguments cut mid-string.
        [
            {"type": "tool_calls", "tool_calls": [tool_call('{"path": "src/ma')]},
            {"type": "finish", "reason": "stop"},
        ],
        # The loop records the error result and calls the model again...
        [{"type": "content", "text": "done"}, {"type": "finish", "reason": "stop"}],
        # Resume (fresh run_agent): history replays from the DB. If the
        # row carried malformed args, a real provider 500s here.
        [{"type": "content", "text": "resumed ok"}, {"type": "finish", "reason": "stop"}],
    ]
    fake = FakeChat(responses)
    monkeypatch.setattr(agent_loop.model_client, "chat", fake)

    cid = await create_conversation("t", ".")
    async for _ in agent_loop.run_agent(cid, "hello", "."):
        pass

    # The replayed history (what the provider would see on resume) must be
    # fully parseable: every assistant tool call's arguments included.
    from backend.agent.loop import load_history

    history = await load_history(cid)
    for m in history:
        for tc in m.get("tool_calls") or []:
            json.loads(tc["function"]["arguments"])

    # And a resumed turn completes against that history.
    async for _ in agent_loop.run_agent(cid, "resume", "."):
        pass
    assert fake.calls[-1], "the resume must have made a model call"


def test_sanitize_mixed_batch_keeps_order():
    """A batch of one bad and one good call: both kept, in order, the bad
    one repaired, the good one byte-identical."""
    bad = tool_call("{oops", id="b1")
    good = tool_call('{"q": 1}', id="g1")
    out = _sanitize_tool_calls([bad, good])
    assert [tc["id"] for tc in out] == ["b1", "g1"]
    json.loads(out[0]["function"]["arguments"])
    assert out[1] is good


def test_sanitize_non_dict_shape_does_not_raise():
    """Degenerate rows (None function) pass through without exploding —
    replay's shape check already drops them."""
    out = _sanitize_tool_calls([{"id": "x"}, {"function": None, "id": "y"}])
    assert len(out) == 2