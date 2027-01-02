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


# ------------------------------------------------------- review round
# The 2027-01-01 CodeRabbit round: posture gate on the automatic write,
# the fresh-context UnboundLocalError, section preservation, the atomic
# write, the guarded target conversion, the dispatcher forwarding, the
# owner-facing enable path, and the list tool.

@pytest.mark.asyncio
async def test_list_tool_executor_workspace_scoped():
    # the pre-merge check's demand: a rescue chat lists through a tool
    a = await create_conversation("a", WS)
    far = await create_conversation("far", WS_OTHER)
    await tools.write_handoff_brief(
        WS, goal="Ship it.", sections=_sections(), conversation_id=a)
    await tools.write_handoff_brief(
        WS_OTHER, goal="Elsewhere.", sections=_sections(),
        conversation_id=far)
    res = await tools.list_handoff_briefs(WS)
    ids = [b["conversation_id"] for b in res["briefs"]]
    assert ids == [a]
    entry = res["briefs"][0]
    assert entry["title"] and entry["goal_preview"] == "Ship it."
    assert entry["updated_at"] and isinstance(entry["last_step"], int)


def test_list_tool_schemas_and_registration():
    names = {s["function"]["name"] for s in tools.get_schemas(WS)}
    assert "list_handoff_briefs" in names
    sched = {s["function"]["name"]
             for s in tools.get_schemas(WS, scheduled=True)}
    assert "list_handoff_briefs" not in sched
    assert tools.tool_risk("list_handoff_briefs") == "read"
    assert "list_handoff_briefs" in tools.HANDOFF_TOOLS
    assert "list_handoff_briefs" in tools.EXECUTORS
    from backend.agent import subagents
    assert "list_handoff_briefs" in subagents._ALWAYS_EXCLUDED


@pytest.mark.asyncio
async def test_atomic_write_receipt_failure_keeps_previous_brief(
        monkeypatch):
    # tools.py:5192: a receipt-insert failure must NOT leave the new
    # brief committed - the previous brief survives intact.
    conv = await create_conversation("source", WS)
    cid = conv
    await tools.write_handoff_brief(
        WS, goal="first", sections=_sections(), conversation_id=cid)
    before = await get_handoff_brief(cid)

    async def boom(*args, **kwargs):
        raise RuntimeError("receipt insert exploded")

    monkeypatch.setattr(database, "add_message", boom)
    res = await tools.write_handoff_brief(
        WS, goal="second", sections=_sections(done="landed"),
        conversation_id=cid)
    assert res.get("error") and "exploded" in res["error"]
    after = await get_handoff_brief(cid)
    assert after is not None
    assert after["goal"] == before["goal"] == "first"
    assert after["body"] == before["body"]


@pytest.mark.asyncio
async def test_invalid_target_id_returns_argument_error():
    # tools.py:5530: int(None) / int("abc") used to raise BEFORE the
    # dispatch try, ending the turn on the serial path.
    conv = await create_conversation("source", WS)
    for bad in (None, "abc", "12x"):
        res = await tools.execute_tool(
            "read_handoff_brief",
            {"target_conversation_id": bad},
            WS, conversation_id=conv,
        )
        assert res.get("error"), (bad, res)
        assert "target_conversation_id" in res["error"]


def test_dispatcher_forwards_handoff_context():
    # tools.py:5531: _execute_with_progress must inject conversation_id
    # and scheduled for the handoff pair - without it every real manual
    # write returned "no conversation context".
    import inspect
    from backend.agent import loop as loop_mod
    src = inspect.getsource(loop_mod._execute_with_progress)
    assert "_HANDOFF_TOOL_NAMES" in src
    assert "tool_kwargs[\"conversation_id\"] = conversation_id" in src


def test_owner_path_enables_pressure_setting():
    # database.py:1636: the setting must ride the PATCH contract.
    from backend.main import ConversationUpdate
    fields = set(ConversationUpdate.model_fields)
    assert "handoff_brief_enabled" in fields
    import inspect
    import backend.main as main_mod
    src = inspect.getsource(main_mod)
    assert "\"subagent_model\", \"handoff_brief_enabled\")" in src


@pytest.mark.asyncio
async def test_pressure_arm_preserves_existing_sections(monkeypatch, tmp_path):
    # loop.py:7257: a pressure write must NOT clobber a stored manual
    # brief with "none recorded" placeholders - existing sections win.
    conv = await create_conversation("on", WS)
    await update_conversation(conv, handoff_brief_enabled=1)
    await tools.write_handoff_brief(
        WS, goal="manual goal", sections=_sections(
            settled="DECIDED-XYZ", done="LANDED-ABC"),
        conversation_id=conv)

    written = []
    real_write = tools.write_handoff_brief

    async def spy(workspace, goal, sections, conversation_id=None):
        written.append(dict(sections))
        return await real_write(
            workspace, goal, sections, conversation_id=conversation_id)

    monkeypatch.setattr(tools, "write_handoff_brief", spy)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    _install_model(monkeypatch)
    from backend.agent.loop import run_agent

    async for _line in run_agent(conv, "go", str(tmp_path)):
        pass
    assert written, "the pressure arm never fired"
    secs = written[0]
    assert secs["settled"] == "DECIDED-XYZ"
    assert secs["done"] == "LANDED-ABC"
    # a stored section wins even over the pressure placeholder text
    assert secs["resume"] == "Run the targeted tests."


@pytest.mark.asyncio
async def test_pressure_arm_skipped_on_scheduled_run(monkeypatch, tmp_path):
    # loop.py:7227: the automatic write rides the tool surface's
    # posture - a scheduled fire never writes even with the setting ON.
    conv = await create_conversation("on", WS)
    await update_conversation(conv, handoff_brief_enabled=1)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    _install_model(monkeypatch)
    from backend.agent.loop import run_agent

    frames = []
    async for line in run_agent(conv, "go", str(tmp_path),
                                scheduled=True):
        frames.append(json.loads(line))
    assert frames[-1]["type"] == "done", frames[-3:]
    assert await get_handoff_brief(conv) is None


@pytest.mark.asyncio
async def test_pressure_arm_fresh_context_no_unbound(monkeypatch, tmp_path):
    # loop.py:7229: include_history=False skipped the measurement block,
    # so the trigger's condition raised UnboundLocalError before the
    # try - the outer handler ended the turn before its first call.
    conv = await create_conversation("on", WS)
    await update_conversation(conv, handoff_brief_enabled=1)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    _install_model(monkeypatch)
    from backend.agent.loop import run_agent

    frames = []
    async for line in run_agent(conv, "go", str(tmp_path),
                                include_history=False):
        frames.append(json.loads(line))
    assert frames[-1]["type"] == "done", frames[-3:]


@pytest.mark.asyncio
async def test_dispatched_list_call_no_conversation_injection():
    # tools.py: the conversation_id injection covers only the handoff
    # read/write pair - a dispatched list_handoff_briefs call used to
    # fail argument binding ("Bad arguments") because the listing
    # executor takes no conversation_id.
    res = await tools.execute_tool(
        "list_handoff_briefs", {}, WS, conversation_id=123,
    )
    assert not res.get("error"), res
    assert "briefs" in res

    # the guard is the injection set itself
    assert "list_handoff_briefs" not in tools._HANDOFF_CONTEXT_TOOLS
    assert {"write_handoff_brief", "read_handoff_brief"} == (
        set(tools._HANDOFF_CONTEXT_TOOLS)
    )


@pytest.mark.asyncio
async def test_stored_sections_ignore_header_shaped_lines(monkeypatch):
    # tools.py: only the writer's six canonical header lines split a
    # section - a free-form "== Notes ==" line inside a valid section
    # used to open a phantom section, and the pressure write's
    # preservation pass could then truncate the real section content.
    conv = await create_conversation("shaped", WS)
    body = (
        "Handoff brief. Settled is constraints; Resume is instructions; "
        "verify against current state before acting.\n\n"
        "== Goal ==\nShip the thing.\n\n"
        "== Settled ==\n"
        "== Notes ==\n"
        "the real settled content continues below the shaped line\n\n"
        "== Done ==\nlanded\n\n"
        "== Open ==\nnone\n\n"
        "== Traps ==\nnone\n\n"
        "== Resume ==\ncontinue\n"
    )
    await upsert_handoff_brief(conv, "goal x", body, 0)
    parsed = await tools.get_stored_brief_sections(conv)
    assert parsed is not None
    assert parsed["settled"] == (
        "== Notes ==\nthe real settled content continues below the "
        "shaped line"
    )
    assert "notes" not in parsed
    assert parsed["goal"] == "Ship the thing."


@pytest.mark.asyncio
async def test_stored_sections_ambiguous_body_refuses_parse():
    # tools.py (round 3, extended round 5): a body that is not the
    # writer's exact layout - a missing canonical header, a duplicated
    # header, or a foreign first line - is AMBIGUOUS. The parser
    # returns False (an existing brief whose text must be PRESERVED),
    # never None (which would mean "no brief stored" and let the
    # pressure arm overwrite the owner's text with placeholders).
    from backend.agent.tools import _HANDOFF_HEADER, _HANDOFF_SECTIONS

    NL = chr(10)
    good = [_HANDOFF_HEADER, ""]
    for sec in _HANDOFF_SECTIONS:
        good += ["== " + sec.capitalize() + " ==" + NL
                 + "content for " + sec + NL]
    base = NL.join(good)

    # no brief at all -> None (the placeholders path)
    conv_none = await create_conversation("none", WS)
    assert await tools.get_stored_brief_sections(conv_none) is None

    conv_missing = await create_conversation("miss", WS)
    await upsert_handoff_brief(
        conv_missing, "g", base.replace("== Traps ==" + NL, ""), 0)
    assert await tools.get_stored_brief_sections(conv_missing) is False

    conv_dup = await create_conversation("dup", WS)
    await upsert_handoff_brief(
        conv_dup, "g",
        base.replace("== Goal ==" + NL,
                     "== Goal ==" + NL + "== Goal ==" + NL), 0)
    assert await tools.get_stored_brief_sections(conv_dup) is False

    conv_foreign = await create_conversation("foreign", WS)
    await upsert_handoff_brief(
        conv_foreign, "g",
        "some other tool wrote this" + NL + base, 0)
    assert await tools.get_stored_brief_sections(conv_foreign) is False



@pytest.mark.asyncio
async def test_pressure_arm_ambiguous_body_preserves_the_stored_brief(monkeypatch,
                                                                       tmp_path):
    """#1366 review round 5 (owed demand): an AMBIGUOUS stored body (a
    brief that exists but does not parse - here, a missing Traps header)
    is PRESERVED, never overwritten with placeholders. The parse refuses
    (get_stored_brief_sections answers False), and the pressure arm
    skips its write for this tick: the owner's stored text stays."""
    from backend.agent.tools import _HANDOFF_HEADER

    conv = await create_conversation("ambig", WS)
    await update_conversation(conv, handoff_brief_enabled=1)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    _install_model(monkeypatch)
    # an ambiguous stored body (missing the Traps header) - the parse
    # refuses; the pressure write must NOT replace it
    NL = chr(10)
    body = (
        _HANDOFF_HEADER + NL + NL
        + "== Goal ==" + NL
        + "keep me out of the parse, not out of the write" + NL + NL
        + "== Settled ==" + NL + "settled" + NL + NL
        + "== Done ==" + NL + "done" + NL + NL
        + "== Open ==" + NL + "open" + NL + NL
        + "== Resume ==" + NL + "resume" + NL
    )
    await upsert_handoff_brief(conv, "g", body, 0)

    written = []
    real_write = tools.write_handoff_brief

    async def spy(workspace, goal, sections, conversation_id=None):
        written.append(dict(sections))
        return await real_write(
            workspace, goal, sections, conversation_id=conversation_id)

    monkeypatch.setattr(tools, "write_handoff_brief", spy)
    from backend.agent.loop import run_agent

    frames = []
    async for line in run_agent(conv, "go", str(tmp_path)):
        frames.append(json.loads(line))
    assert frames[-1]["type"] == "done", frames[-3:]
    # the pressure arm never wrote: the ambiguous brief is untouched
    assert written == [], "an ambiguous stored brief must not be overwritten"
    brief = await get_handoff_brief(conv)
    assert brief is not None
    assert brief["body"] == body, (
        "the stored ambiguous text survives the pressure tick verbatim")



@pytest.mark.asyncio
async def test_pressure_arm_fires_without_provider_usage(monkeypatch, tmp_path):
    # loop.py: the pressure arm reads the CALCULATED measurement - the
    # pre-fix snapshot was captured before the estimate fallback, so a
    # usage-less turn (no provider usage stamp) skipped the trigger
    # entirely even though the assembled prompt crossed the threshold.
    conv = await create_conversation("usageless", WS)
    await update_conversation(conv, handoff_brief_enabled=1)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)

    import backend.agent.model_client as mc

    class UsagelessClient:
        """Same shape as FakeClient but NO usage events - the fallback
        estimate is the only measurement source."""

        def __init__(self):
            self.calls = 0

        async def chat(self, messages, tools=None, stream=False, **kw):
            self.calls += 1
            if self.calls == 1:
                # the big user row is already in the prompt by the first
                # call - answer right away (no tool step needed: the
                # trigger sits at the step boundary before the call)
                return _FakeStream([
                    {"type": "content", "text": "done"},
                    {"type": "finish"},
                ])
            return _FakeStream([
                {"type": "content", "text": "done"},
                {"type": "finish"},
            ])

    async def fake_chat(messages, tools=None, stream=False,
                        model="", effort="", **kw):
        client = UsagelessClient()
        return await client.chat(messages, tools=tools, stream=stream)

    monkeypatch.setattr(mc, "chat", fake_chat)
    monkeypatch.setattr(
        "backend.agent.context_window.get_context_window", _fake_window,
    )
    # a huge stored message so the calibrated estimate crosses the
    # trigger line (>= 0.75 of the 100k window minus reserve+margin)
    # without any provider usage stamp
    await add_message(conv, "user", "x" * 200_000)

    written = []
    real_write = tools.write_handoff_brief

    async def spy(workspace, goal, sections, conversation_id=None):
        written.append(dict(sections))
        return await real_write(
            workspace, goal, sections, conversation_id=conversation_id)

    monkeypatch.setattr(tools, "write_handoff_brief", spy)
    from backend.agent.loop import run_agent

    frames = []
    async for line in run_agent(conv, "go", str(tmp_path)):
        frames.append(json.loads(line))
    assert frames[-1]["type"] == "done", frames[-3:]
    assert written, "the pressure arm never fired without provider usage"


@pytest.mark.asyncio
async def test_pressure_arm_incremental_rows_cross_threshold(monkeypatch,
                                                             tmp_path):
    # loop.py (round 4): the pressure arm reads the CALCULATED boundary -
    # the live usage stamp PLUS the calibrated estimate of the rows added
    # since that stamp's row boundary. This test isolates exactly that,
    # IN ORDER: the stamp lands BELOW the trigger line at the first
    # boundary, the large row lands AFTER it, and the trigger must fire
    # only once the incremental row pushes the calculated reading over.
    # The old shape added the row before run_agent, so the first stamp's
    # row boundary already covered it and the isolation was lost; here
    # the row lands mid-run, between the stamp and the next boundary.
    # The pre-fix shapes fail: reading the raw snapshot alone never
    # crosses (10k < the 71,544 line), and the estimate fallback only
    # covers the rows that existed before the run.
    from backend.agent import compaction as comp
    from backend.agent import compaction_engine as ce

    conv = await create_conversation("incr", WS)
    await update_conversation(conv, handoff_brief_enabled=1)
    monkeypatch.setattr(loop, "agent_is_running", lambda cid: False)
    # The usage stamp is 10k tokens; the trigger line is 75% of the
    # effective window (100k - 4096 - 512 = 95,392 -> 71,544). The big
    # row estimates at ~120k tokens (240k chars / 2 chars-per-token,
    # ratio 1.0 uncalibrated): snapshot alone 10k < 71,544; stamp +
    # incremental row 10k + 120k >= 71,544. The row is wide enough to
    # cross even after the loop's per-message overhead estimate.
    ce.reset_ratio_state()
    # The row boundary the stamp covers is UNKNOWN to the run's local
    # state: the engine entry only feeds the fold check. Seeding it here
    # must NOT initialize _last_measured (loop.py initializes its own
    # checkpoint per run) - the boundary below is created by the row
    # order, exactly like production: the goal row persists before the
    # first provider call, the stamp's boundary covers it, and the big
    # row lands after.
    ce.record_measured_size(conv, 10_000)

    import backend.agent.model_client as mc

    class StampClient:
        """One tool call stamped with a usage BELOW the trigger line,
        then the answer. The stamp's prompt_tokens is the snapshot the
        trigger must NOT read alone."""

        def __init__(self):
            self.calls = 0

        async def chat(self, messages, tools=None, stream=False, **kw):
            self.calls += 1
            if self.calls == 1:
                return _FakeStream([
                    {"type": "usage", "usage": {"prompt_tokens": 10_000}},
                    {"type": "tool_calls", "tool_calls": [
                        {"id": "c1", "type": "function", "function": {
                            "name": "bash",
                            "arguments": json.dumps({"command": "echo ok"})}}]},
                    {"type": "finish"},
                ])
            # the second call answers - the turn ends there
            return _FakeStream([
                {"type": "content", "text": "done"},
                {"type": "finish"},
            ])

    client = StampClient()

    async def fake_chat(messages, tools=None, stream=False,
                        model="", effort="", **kw):
        return await client.chat(messages, tools=tools, stream=stream)

    monkeypatch.setattr(mc, "chat", fake_chat)
    monkeypatch.setattr(
        "backend.agent.context_window.get_context_window", _fake_window,
    )

    written = []
    # The write must be a MID-RUN event: before the big row lands, the
    # trigger line cannot be crossed (snapshot 10k < 71,544), so any
    # write recorded before this point would prove nothing about the
    # incremental-row path. The spy records the step at which each write
    # fires so the final assertions can prove the write landed at the
    # NEXT boundary (step 1), never at the stamp's own boundary (step 0).
    real_write = tools.write_handoff_brief

    async def spy(workspace, goal, sections, conversation_id=None):
        written.append((dict(sections), loop.handoff_current_step(
            conversation_id or conv.id)))
        return await real_write(
            workspace, goal, sections, conversation_id=conversation_id)

    monkeypatch.setattr(tools, "write_handoff_brief", spy)
    import backend.agent.remote as _rm
    monkeypatch.setattr(_rm, "get_remote", lambda *a, **k: None)
    monkeypatch.setattr(_rm, "remote_for_workspace", lambda *a, **k: None)
    from backend.agent.loop import run_agent

    # The goal row persists before the first provider call - the stamp's
    # boundary covers it. The big row is added mid-run, from inside the
    # frame pump once the first tool call has returned: an incremental
    # row the next boundary's calculated reading must add.
    await add_message(conv, "user", "goal row before the stamp")
    frames = []
    added = False
    async for line in run_agent(conv, "go", str(tmp_path)):
        f = json.loads(line)
        frames.append(f)
        if not added and f.get("type") == "tool_result":
            # Order proof part 1: the trigger line cannot be crossed
            # before the big row lands (snapshot 10k < 71,544), so
            # nothing may have been written at this point.
            assert not written, (
                "the pressure arm fired BEFORE the big row landed - "
                "the isolation the test exists for is broken"
            )
            added = True
            await add_message(conv, "user", "x" * 240_000)
    assert frames[-1]["type"] == "done", frames[-3:]
    # Order proof: the big row landed mid-run (added from the frame
    # pump) and is still in the conversation's messages; the write
    # recorded after this point crossed the trigger line with the
    # incremental row present - a snapshot-only trigger could not
    # have fired with the goal row alone (10k < 71,544).
    msgs = await get_messages(conv)
    assert len(msgs) >= 4 and any(
        m.get("content") == "x" * 240_000 for m in msgs
    ), [m.get("content", "")[:40] for m in msgs]
    assert written, (
        "the pressure arm never fired on incremental rows - the "
        "calculated boundary (snapshot + added rows) was not read"
    )
    # Order proof part 2: the write fired at the NEXT boundary - step
    # 1, the first step top after the big row landed. Step 0 (the
    # stamp's own boundary) could not have crossed the line (10k <
    # 71,544), so a write stamped at step 0 would prove nothing.
    _write_steps = [step for _s, step in written]
    assert 1 in _write_steps, (
        f"the pressure write fired at step {_write_steps}, not at the "
        "next boundary (step 1) after the incremental row landed"
    )


@pytest.mark.asyncio
async def test_dispatched_list_call_workspace_scoped_two_workspaces():
    # tools.py (round 3): the listing through execute_tool (the real
    # dispatch path a rescue chat rides) is workspace-scoped - briefs
    # in a SECOND workspace never appear in the listing. The direct-
    # executor test covers the helper; this covers the dispatch path.
    a = await create_conversation("a-dispatch", WS)
    far = await create_conversation("far-dispatch", WS_OTHER)
    await tools.write_handoff_brief(
        WS, goal="Here.", sections=_sections(), conversation_id=a)
    await tools.write_handoff_brief(
        WS_OTHER, goal="There.", sections=_sections(),
        conversation_id=far)
    res = await tools.execute_tool(
        "list_handoff_briefs", {}, WS, conversation_id=a)
    assert not res.get("error"), res
    ids = [b["conversation_id"] for b in res["briefs"]]
    assert ids == [a]
    assert far not in ids
