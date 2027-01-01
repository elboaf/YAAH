"""The handoff brief (issue #1366): write_handoff_brief + read_handoff_brief.

One durable row per chat (six fixed sections, overwritten on every write),
a transcript receipt line tagged meta.handoff_brief (FTS5-searchable
through the messages trigger), workspace-scoped rescue reads, and the
pressure trigger's contract: default OFF writes nothing; a setting-ON run
crossing the threshold writes ONE brief at a step boundary and continues.

Covered acceptance criteria (the body's eight):
1. manual write -> one row, six sections, receipt row present;
2. survival across a fresh schema open (the restart stand-in) and an
   unrelated chat's deletion;
3. a second chat in the same workspace reads the brief (rescue read);
4/5. the pressure trigger fires with the setting ON, never with OFF;
6. a refused write (missing section) leaves no row and no receipt;
7. the row carries updated_at + last_step (the staleness carriers);
8. deleting the source chat cascades the row away.
"""

import json

import pytest

from backend.agent import loop, tools
from backend.db import database
from backend.db.database import (
    add_message,
    create_conversation,
    delete_conversation,
    get_handoff_brief,
    get_messages,
    get_conversation,
    list_handoff_briefs,
    update_conversation,
    upsert_handoff_brief,
)

WS = "C:\\ws\\handoff"
WS_OTHER = "C:\\ws\\other"


def _sections(**over):
    base = {
        "goal": "Ship the handoff brief.",
        "settled": "Store default (owner ruling Q1). #1366.",
        "done": "PR pending.",
        "open": "Review round.",
        "traps": "none",
        "resume": "Run the targeted tests.",
    }
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def _fresh_schema(monkeypatch):
    """Fresh schema per test (the handoff_briefs table + the new column
    apply to the shared test DB on the first open - the test_issue_1334
    fresh-boot discipline)."""
    monkeypatch.setattr(database, "_migrated", set())
    loop._run_step_counter.clear()
    yield
    loop._run_step_counter.clear()


@pytest.fixture(autouse=True)
async def _clean_brief_rows():
    yield
    async with database.open_db() as db:
        await db.execute("DELETE FROM handoff_briefs")
        await db.commit()


# ------------------------------------------------------- write + receipt

@pytest.mark.asyncio
async def test_manual_write_one_row_six_sections_receipt():
    conv = await create_conversation("source", WS)
    cid = conv
    res = await tools.write_handoff_brief(
        WS, goal="Ship the handoff brief.", sections=_sections(),
        conversation_id=cid,
    )
    assert res.get("ok") is True, res
    brief = await get_handoff_brief(cid)
    assert brief is not None
    body = brief["body"]
    for sec in ("Goal", "Settled", "Done", "Open", "Traps", "Resume"):
        assert f"== {sec} ==" in body, sec
    assert brief["goal"] == "Ship the handoff brief."
    # criterion 7: the staleness carriers
    assert brief["updated_at"]
    assert isinstance(brief["last_step"], int)
    # the receipt row: one system row, tagged, FTS5-indexed
    msgs = await get_messages(cid)
    receipts = [m for m in msgs
                if isinstance(m.get("meta"), dict)
                and isinstance(m["meta"].get("handoff_brief"), dict)]
    assert len(receipts) == 1
    assert receipts[0]["role"] == "system"
    assert receipts[0]["content"] == "wrote handoff brief"
    async with database.open_db() as db:
        cur = await db.execute(
            "SELECT rowid FROM conversation_search_index"
            " WHERE content MATCH 'handoff brief'"
        )
        assert await cur.fetchone() is not None


@pytest.mark.asyncio
async def test_overwrite_lifecycle_one_row_newest_wins():
    conv = await create_conversation("source", WS)
    cid = conv
    await tools.write_handoff_brief(
        WS, goal="first", sections=_sections(), conversation_id=cid)
    await tools.write_handoff_brief(
        WS, goal="second", sections=_sections(done="landed"),
        conversation_id=cid)
    brief = await get_handoff_brief(cid)
    assert brief["goal"] == "second"
    assert "landed" in brief["body"]
    async with database.open_db() as db:
        cur = await db.execute(
            "SELECT COUNT(*) AS n FROM handoff_briefs"
            " WHERE conversation_id = ?", (cid,))
        assert (await cur.fetchone())["n"] == 1


@pytest.mark.asyncio
async def test_refused_write_leaves_no_row_and_no_receipt():
    conv = await create_conversation("source", WS)
    cid = conv
    res = await tools.write_handoff_brief(
        WS, goal="g", sections=_sections(traps=""), conversation_id=cid)
    assert res.get("error") and "traps" in res["error"]
    assert await get_handoff_brief(cid) is None
    msgs = await get_messages(cid)
    assert not [m for m in msgs
                if isinstance(m.get("meta"), dict)
                and "handoff_brief" in m["meta"]]


# ------------------------------------------------------- rescue read + list

@pytest.mark.asyncio
async def test_second_chat_reads_the_brief_same_workspace():
    src = await create_conversation("source", WS)
    rescue = await create_conversation("rescue", WS)
    await tools.write_handoff_brief(
        WS, goal="Ship it.", sections=_sections(),
        conversation_id=src)
    res = await tools.read_handoff_brief(
        WS, target_conversation_id=src,
        conversation_id=rescue)
    assert res.get("body") and res.get("goal") == "Ship it."
    assert res["updated_at"] and isinstance(res["last_step"], int)
    # own brief, no target: exists once written for self
    own = await tools.read_handoff_brief(WS, conversation_id=rescue)
    assert own.get("brief") is None


@pytest.mark.asyncio
async def test_cross_workspace_read_refused():
    src = await create_conversation("source", WS)
    other = await create_conversation("other", WS_OTHER)
    await tools.write_handoff_brief(
        WS, goal="Ship it.", sections=_sections(),
        conversation_id=src)
    res = await tools.read_handoff_brief(
        WS_OTHER, target_conversation_id=src,
        conversation_id=other)
    assert res.get("error") and "workspace" in res["error"]


@pytest.mark.asyncio
async def test_list_briefs_workspace_scoped_and_cascade():
    a = await create_conversation("a", WS)
    b = await create_conversation("b", WS)
    far = await create_conversation("far", WS_OTHER)
    for cid in (a, b, far):
        await tools.write_handoff_brief(
            WS if cid != far else WS_OTHER,
            goal="g", sections=_sections(), conversation_id=cid)
    listed = await list_handoff_briefs(WS)
    ids = {r["conversation_id"] for r in listed}
    assert ids == {a, b}
    # criterion 8: deleting the source chat cascades the brief away
    assert await delete_conversation(a)
    assert await get_handoff_brief(a) is None
    listed = await list_handoff_briefs(WS)
    assert {r["conversation_id"] for r in listed} == {b}


@pytest.mark.asyncio
async def test_brief_survives_restart_and_unrelated_deletion():
    conv = await create_conversation("source", WS)
    other = await create_conversation("other", WS)
    await upsert_handoff_brief(conv, "g", "body", 3)
    # unrelated deletion
    assert await delete_conversation(other)
    # "restart": the row is in the store; a fresh reader sees it
    brief = await get_handoff_brief(conv)
    assert brief is not None and brief["body"] == "body"
    assert brief["last_step"] == 3


# ------------------------------------------------------- pressure trigger

class _FakeStream:
    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


class FakeClient:
    """Step 1 calls a bash tool (so a step boundary exists); step 2
    answers. Two model calls, both with a fat usage stamp so the
    measured context crosses any sane threshold."""

    def __init__(self):
        self.calls = 0

    async def chat(self, messages, tools=None, stream=False, **kw):
        self.calls += 1
        if self.calls == 1:
            return _FakeStream([
                {"type": "usage", "usage": {"prompt_tokens": 900_000}},
                {"type": "tool_calls", "tool_calls": [
                    {"id": "c1", "type": "function", "function": {
                        "name": "bash",
                        "arguments": json.dumps({"command": "echo ok"})}}]},
                {"type": "finish"},
            ])
        return _FakeStream([
            {"type": "usage", "usage": {"prompt_tokens": 900_000}},
            {"type": "content", "text": "done"},
            {"type": "finish"},
        ])


def _install_model(monkeypatch):
    import backend.agent.model_client as mc

    client = FakeClient()

    async def fake_chat(messages, tools=None, stream=False,
                        model="", effort=""):
        return await client.chat(messages, tools=tools, stream=stream)

    monkeypatch.setattr(mc, "chat", fake_chat)
    # The window resolves small so the measured context crosses 75%.
    monkeypatch.setattr(
        "backend.agent.context_window.get_context_window",
        _fake_window,
    )
    return client


async def _fake_window(model, cfg=None, api_base=None, api_key=""):
    return 100_000


@pytest.mark.asyncio
async def test_pressure_trigger_off_by_default(monkeypatch, tmp_path):
    conv = await create_conversation("off", WS)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    _install_model(monkeypatch)
    from backend.agent.loop import run_agent

    frames = []
    async for line in run_agent(conv, "go", str(tmp_path)):
        frames.append(json.loads(line))
    assert frames[-1]["type"] == "done"
    assert await get_handoff_brief(conv) is None


@pytest.mark.asyncio
async def test_pressure_trigger_writes_once_and_continues(monkeypatch, tmp_path):
    conv = await create_conversation("on", WS)
    await update_conversation(conv, handoff_brief_enabled=1)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    _install_model(monkeypatch)
    from backend.agent.loop import run_agent

    frames = []
    async for line in run_agent(conv, "go", str(tmp_path)):
        frames.append(json.loads(line))
    # criterion 4: the run continued to its natural end
    assert frames[-1]["type"] == "done", frames[-3:]
    brief = await get_handoff_brief(conv)
    assert brief is not None
    assert "pressure" in brief["body"].lower()


# ------------------------------------------------------- registration

def test_schemas_offered_and_stripped():
    names = {s["function"]["name"] for s in tools.get_schemas(WS)}
    assert "write_handoff_brief" in names
    assert "read_handoff_brief" in names
    sched = {s["function"]["name"]
             for s in tools.get_schemas(WS, scheduled=True)}
    assert "write_handoff_brief" not in sched
    assert "read_handoff_brief" not in sched


def test_risk_classification():
    assert tools.tool_risk("write_handoff_brief") == "mutating"
    assert tools.tool_risk("read_handoff_brief") == "read"


def test_subagents_excluded():
    from backend.agent import subagents
    assert "write_handoff_brief" in subagents._ALWAYS_EXCLUDED
    assert "read_handoff_brief" in subagents._ALWAYS_EXCLUDED
