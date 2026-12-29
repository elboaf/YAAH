"""Tests for the agent loop and tools (model is faked)."""
import asyncio
import json

import pytest

from backend.agent import loop
from backend.agent.tools import execute_tool, resolve_path, workspace_root
from backend.tests.gitutil import run_git

from pathlib import Path


# ---------------------------------------------------------------- tools

@pytest.mark.asyncio
async def test_bash_tool(tmp_path):
    r = await execute_tool("bash", {"command": "echo hi"}, str(tmp_path))
    assert r["exit_code"] == 0
    assert "hi" in r["output"]


@pytest.mark.asyncio
async def test_bash_streams_chunks_live(tmp_path):
    """on_chunk must fire incrementally while the command runs, before the
    final result comes back — that is the whole point of tool_progress."""
    chunks: list[str] = []
    r = await execute_tool(
        "bash",
        {"command": "echo one; echo two", "timeout_seconds": 10},
        str(tmp_path),
        on_chunk=chunks.append,
    )
    assert r["exit_code"] == 0
    assert chunks, "no live chunks delivered"
    assert "one" in "".join(chunks)
    assert "one" in r["output"] and "two" in r["output"]
    # Final output must be the full stream, not just the first chunk.
    assert "".join(chunks).strip() == r["output"].strip()


@pytest.mark.asyncio
async def test_bash_stream_timeout_kills_tree(tmp_path):
    """The incremental read loop must enforce the deadline and kill the
    tree just like the old communicate() path did."""
    # run_bash executes commands through Git Bash on Windows (msys2), so the
    # POSIX backgrounding form is the portable shape. cmd's `start /b` must
    # NOT be used here: msys2 path-converts the single-slash argument to a
    # drive path (B:\), popping a "B:\ cannot be found" dialog, and the
    # detached cmd child escapes the kill-on-terminate Job Object anyway.
    command = "sleep 30 &"
    chunks: list[str] = []
    r = await asyncio.wait_for(
        execute_tool(
            "bash",
            {"command": command, "timeout_seconds": 0.2},
            str(tmp_path),
            on_chunk=chunks.append,
        ),
        timeout=15,
    )
    assert r["timed_out"] is True


@pytest.mark.asyncio
async def test_bash_timeout_flushes_partial_utf8(tmp_path):
    """#221 return trip: if the deadline lands mid-UTF-8-character, the
    decoder's buffered bytes must still be flushed (with errors=replace),
    not silently dropped by the timeout return path."""
    # 200 'é' as UTF-8 = 400 bytes; a 4096-byte read can't split it, so
    # instead emit a lone lead byte whose continuation never arrives.
    # Octal escape: dash's printf on Linux does not support \xHH.
    r = await asyncio.wait_for(
        execute_tool(
            "bash",
            {
                "command": "printf '\\303'; sleep 30",
                "timeout_seconds": 2,
            },
            str(tmp_path),
        ),
        timeout=15,
    )
    assert r["timed_out"] is True
    idx = r["output"].find("[timed out after")
    assert idx != -1
    # The lone \xc3 lead byte is flushed through errors="replace" as U+FFFD.
    assert "\ufffd" in r["output"][:idx]


@pytest.mark.asyncio
async def test_bash_timeout_returns_partial_output(tmp_path):
    """#180: output captured before the deadline must not be discarded —
    it is returned ahead of the [timed out ...] marker."""
    r = await asyncio.wait_for(
        execute_tool(
            "bash",
            {"command": "echo progress-marker; sleep 30", "timeout_seconds": 0.2},
            str(tmp_path),
        ),
        timeout=15,
    )
    assert r["timed_out"] is True
    idx = r["output"].find("[timed out after")
    assert idx != -1
    assert "progress-marker" in r["output"][:idx]


@pytest.mark.asyncio
async def test_bash_on_chunk_errors_swallowed(tmp_path):
    """A throwing on_chunk (dead UI stream) must never fail the tool."""
    def bad(_chunk):
        raise RuntimeError("stream gone")

    r = await execute_tool(
        "bash", {"command": "echo ok"}, str(tmp_path), on_chunk=bad
    )
    assert r["exit_code"] == 0
    assert "ok" in r["output"]


@pytest.mark.asyncio
async def test_bash_timeout_kills_backgrounded_child(tmp_path):
    """A backgrounded child inherits the output pipe; the timeout path must
    kill the whole tree or run_bash hangs in the post-kill communicate()
    (and leaks an orphan server)."""
    # Same shape as test_bash_stream_timeout_kills_tree: Git Bash runs the
    # command on Windows too, so `start /b` (msys2 converts `/b` to a drive
    # path) and the detached child it spawns are both wrong here.
    command = "sleep 30 &"
    r = await asyncio.wait_for(
        execute_tool("bash", {"command": command, "timeout_seconds": 0.2}, str(tmp_path)),
        timeout=15,
    )
    assert r["timed_out"] is True


@pytest.mark.asyncio
async def test_write_read_edit_roundtrip(tmp_path):
    ws = str(tmp_path)
    await execute_tool("write_file", {"path": "a.txt", "content": "hello world"}, ws)
    r = await execute_tool("read_file", {"path": "a.txt"}, ws)
    assert "hello world" in r["content"]
    r = await execute_tool("edit_file", {"path": "a.txt", "old_text": "world", "new_text": "there"}, ws)
    assert r["replaced"] == 1
    r = await execute_tool("read_file", {"path": "a.txt"}, ws)
    assert "hello there" in r["content"]


@pytest.mark.asyncio
async def test_edit_requires_unique_match(tmp_path):
    ws = str(tmp_path)
    await execute_tool("write_file", {"path": "b.txt", "content": "x x x"}, ws)
    r = await execute_tool("edit_file", {"path": "b.txt", "old_text": "x", "new_text": "y"}, ws)
    assert "matches 3" in r["error"]


def test_path_escape_allowed(tmp_path):
    # #1450: no containment gate - escaping paths resolve, not raise.
    p = resolve_path(str(tmp_path), "../outside.txt")
    assert p == (tmp_path / ".." / "outside.txt").resolve()
    assert p.parent == tmp_path.parent.resolve()


def test_default_workspace_is_home():
    from pathlib import Path

    for ws in ("", ".", None):
        assert workspace_root(ws) == Path.home().resolve()
    # Relative paths still resolve against home; escaping paths resolve too
    # (#1450: no containment gate). The expected parent comes from the
    # RESOLVED home: on runners whose $HOME is a symlink (the herp pool's
    # /home/<user> -> /srv/home/<user>), the unresolved home's parent is a
    # different directory than the resolved workspace root's parent.
    home = Path.home().resolve()
    assert str(resolve_path("", "notes.txt")).startswith(str(home))
    assert resolve_path("", "../outside.txt") == (home.parent / "outside.txt").resolve()


# ---------------------------------------------------------------- loop

class FakeStream:
    """Async iterator over preset events."""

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
    """Patch model_client.chat to return scripted responses per call."""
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


@pytest.mark.asyncio
async def test_run_emits_persisted_per_file_change_summary(fake_model, tmp_path, monkeypatch):
    from backend.db.database import create_conversation, get_messages

    # Use a non-Git workspace to exercise the filesystem-snapshot fallback;
    # it already contains earlier-run dirt that must not be reported again.
    wt = tmp_path / "workspace"
    wt.mkdir()
    (wt / "existing.txt").write_text("before\n", encoding="utf-8")
    (wt / "previous-run.txt").write_text("older work\n", encoding="utf-8")
    (wt / "earlier.txt").write_text("from prior turn\n", encoding="utf-8")
    baseline = await loop.file_changes.snapshot_workspace(str(wt))
    original_snapshot = loop.file_changes.snapshot_workspace
    snapshots = 0

    async def fake_snapshot(path):
        nonlocal snapshots
        snapshots += 1
        if snapshots == 1:
            # #1086: this is the lazy baseline, captured at the first
            # write-capable tool call - the tree is still untouched.
            return baseline
        # Simulate the run changing one existing file, adding one, and
        # deleting one. The earlier file remains untouched.
        (wt / "existing.txt").write_text("after\nnew line\n", encoding="utf-8")
        (wt / "added.txt").write_text("added line\n", encoding="utf-8")
        (wt / "previous-run.txt").unlink()
        return await original_snapshot(path)

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)
    monkeypatch.setattr(loop.file_changes, "snapshot_workspace", fake_snapshot)
    cid = await create_conversation("file change summary")
    # #1086: a write-capable tool call is what triggers the lazy baseline
    # capture (the fake snapshot below performs the "run's changes").
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "call_write1", "type": "function",
            "function": {"name": "write_file", "arguments": json.dumps({
                "path": "added.txt", "content": "placeholder\n",
            })},
        }]},
    ])
    fake_model.append([{"type": "content", "text": "Done."}, {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "go", str(wt)))
    event = next(e for e in events if e["type"] == "file_changes")
    assert event["added"] == 3
    assert event["deleted"] == 2
    assert {f["path"] for f in event["files"]} == {"existing.txt", "added.txt", "previous-run.txt"}
    assert "earlier.txt" not in {f["path"] for f in event["files"]}
    # The direct world (#361): no location provenance - there is ONE tree.
    assert "worktree_role" not in event
    assert events[-1]["type"] == "done"

    persisted = await get_messages(cid)
    saved = next(json.loads(m["content"]) for m in persisted if m["role"] == "system" and "file_changes" in m["content"])
    assert saved["file_changes"] == {
        "files": event["files"],
        "added": 3,
        "deleted": 2,
        "commit": None,
        "extra_commits": 0,
        "truncated": False,
        "total_files": 3,
    }
@pytest.mark.asyncio
async def test_readonly_turn_never_snapshots_workspace(fake_model, tmp_path, monkeypatch):
    """#1086: a turn with no write-capable tool call must not pay the
    workspace snapshot at all - not at turn start, not at end."""
    from backend.db.database import create_conversation

    calls = 0

    async def counting_snapshot(_path):
        nonlocal calls
        calls += 1
        raise AssertionError("read-only turn must never snapshot the workspace")

    monkeypatch.setattr(
        loop.file_changes, "snapshot_workspace", counting_snapshot
    )

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)
    cid = await create_conversation("readonly no snapshot")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "call_read1", "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({
                "path": "anything.txt",
            })},
        }]},
    ])
    fake_model.append([{"type": "content", "text": "Done."}, {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))
    assert events[-1]["type"] == "done"
    assert calls == 0
    assert not any(e["type"] == "file_changes" for e in events)


@pytest.mark.asyncio
async def test_parallel_read_batch_runs_concurrently(fake_model, tmp_path, monkeypatch):
    """#1088: a multi read-only tool_call emission executes each member
    EXACTLY ONCE and truly concurrently (a barrier releases all three
    together - serial execution would deadlock the barrier and fail the
    turn), while tool results still reach the model in call order."""
    from backend.db.database import create_conversation, get_messages
    from backend.agent import tools as tools_mod

    for i in range(3):
        (tmp_path / f"f{i}.txt").write_text(f"content {i}\n", encoding="utf-8")

    real_read = tools_mod.read_file
    exec_counts: dict[str, int] = {}
    lock = asyncio.Lock()
    # All three members must arrive before any may proceed: the barrier
    # only releases under true concurrency. Serial execution would stall
    # the first member's wait forever (test timeout), never silently pass.
    barrier = asyncio.Barrier(3)

    async def fake_execute(name, arguments, workspace, **kwargs):
        if name == "read_file":
            path = arguments.get("path", "")
            async with lock:
                exec_counts[path] = exec_counts.get(path, 0) + 1
            try:
                await asyncio.wait_for(barrier.wait(), timeout=5)
            except asyncio.TimeoutError:
                return {"error": "read did not run concurrently (barrier timed out)"}
            return await real_read(workspace=workspace, **arguments)
        return await tools_mod.execute_tool(name, arguments, workspace, **kwargs)

    # _execute_with_progress resolves execute_tool from the loop module's
    # namespace at call time, so patching there covers both the batch and
    # the serial tail.
    monkeypatch.setattr(loop, "execute_tool", fake_execute)

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)
    cid = await create_conversation("parallel reads")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [
            {"id": f"r{i}", "type": "function",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": f"f{i}.txt"})}}
            for i in range(3)
        ]},
    ])
    fake_model.append([{"type": "content", "text": "Done."}, {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))

    assert events[-1]["type"] == "done"
    # Exactly-once: each requested path executed a single time - a
    # re-launched batch (quadratic execution) would trip this.
    assert exec_counts == {"f0.txt": 1, "f1.txt": 1, "f2.txt": 1}, exec_counts
    # Tool results reach the model in CALL order (serial tail invariant).
    tool_rows = [m for m in await get_messages(cid) if m["role"] == "tool"]
    assert [m["tool_calls"][0]["id"] for m in tool_rows] == ["r0", "r1", "r2"]
    # No file changes happened: the lazy baseline never fired (#1086).
    assert not any(e["type"] == "file_changes" for e in events)


@pytest.mark.asyncio
async def test_mixed_batch_stops_at_first_non_read(fake_model, tmp_path, monkeypatch):
    """#1088: a read run followed by a write does NOT batch the write in -
    the batch ends at the first non-read call and the write runs serially
    after, in order."""
    from backend.db.database import create_conversation, get_messages

    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)
    cid = await create_conversation("mixed batch")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [
            {"id": "m0", "type": "function",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": "a.txt"})}},
            {"id": "m1", "type": "function",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": "a.txt"})}},
            {"id": "m2", "type": "function",
             "function": {"name": "write_file",
                          "arguments": json.dumps({"path": "b.txt", "content": "b\n"})}},
        ]},
    ])
    fake_model.append([{"type": "content", "text": "Done."}, {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))
    assert events[-1]["type"] == "done"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "b\n"
    tool_rows = [m for m in await get_messages(cid) if m["role"] == "tool"]
    assert [m["tool_calls"][0]["id"] for m in tool_rows] == ["m0", "m1", "m2"]
    # The write fired the lazy baseline, so the chip reports b.txt.
    chip = next(e for e in events if e["type"] == "file_changes")
    assert "b.txt" in {f["path"] for f in chip["files"]}


@pytest.mark.asyncio
async def test_batch_member_durations_and_single_start(fake_model, tmp_path, monkeypatch):
    """#1088 review: the FAST member is the batch HEAD, with a delayed
    baseline snapshot in front of the launch - each call gets exactly ONE
    tool_start, and the fast head's duration_ms measures only its own
    execution: no snapshot time, no announcement time, no slow-sibling
    wait."""
    from backend.db.database import create_conversation, get_messages
    from backend.agent import tools as tools_mod

    (tmp_path / "fast.txt").write_text("fast\n", encoding="utf-8")
    (tmp_path / "slow.txt").write_text("slow\n", encoding="utf-8")

    real_read = tools_mod.read_file

    async def fake_execute(name, arguments, workspace, **kwargs):
        if name == "read_file":
            if arguments.get("path") == "slow.txt":
                await asyncio.sleep(0.4)
            return await real_read(workspace=workspace, **arguments)
        return await tools_mod.execute_tool(name, arguments, workspace, **kwargs)

    monkeypatch.setattr(loop, "execute_tool", fake_execute)

    # Delay the baseline snapshot: it runs between the head's iteration
    # and the member tasks' launch. If the head's stamp were taken before
    # the snapshot (or the snapshot leaked into a member's window), the
    # fast head's duration would carry this delay.
    real_snapshot = loop.file_changes.snapshot_workspace
    snapshot_done = asyncio.Event()

    async def slow_snapshot(path):
        snap = await real_snapshot(path)
        await asyncio.sleep(0.4)
        snapshot_done.set()
        return snap

    monkeypatch.setattr(
        loop.file_changes, "snapshot_workspace", slow_snapshot
    )

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)
    cid = await create_conversation("batch durations")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [
            # FAST member is the batch HEAD (d0).
            {"id": "d0", "type": "function",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": "fast.txt"})}},
            {"id": "d1", "type": "function",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": "slow.txt"})}},
        ]},
    ])
    fake_model.append([{"type": "content", "text": "Done."}, {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))
    assert events[-1]["type"] == "done"

    # Exactly one tool_start per call - the batch head must not be
    # announced twice (once by the loop, once by the launch).
    starts = [e for e in events if e["type"] == "tool_start"]
    assert [e["call_id"] for e in starts] == ["d0", "d1"], starts

    # The fast head's duration is its own execution only: a bare file
    # read is single-digit ms. It must NOT include the 0.4s snapshot
    # delay, the announcement yields, or the slow sibling's wait. The
    # slow member likewise measures its own ~0.4s sleep, not the batch.
    results = {e["call_id"]: e for e in events if e["type"] == "tool_result"}
    fast_ms = results["d0"].get("duration_ms")
    slow_ms = results["d1"].get("duration_ms")
    assert fast_ms is not None and slow_ms is not None
    assert fast_ms < 100, f"fast head absorbed snapshot/announcement/sibling time: {fast_ms}ms"
    assert slow_ms >= 350, slow_ms


@pytest.mark.asyncio
async def test_non_batch_calls_carry_duration_ms(fake_model, tmp_path, monkeypatch):
    """#1088 review: the per-call timer must survive the batch refactor -
    a SINGLE read and a GATED (ask-mode) write both carry duration_ms on
    the tool_result event AND on the persisted tool row."""
    from backend.agent import config as cfgmod
    from backend.db.database import create_conversation, get_messages

    # ask mode: write_file goes through the approval gate.
    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(
        cfgmod, "DEFAULTS", {**cfgmod.DEFAULTS, "access_mode": "ask"}
    )
    monkeypatch.setattr(loop, "load_config", cfgmod.load_config)

    (tmp_path / "r.txt").write_text("r\n", encoding="utf-8")

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)
    cid = await create_conversation("non-batch durations")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [
            {"id": "s0", "type": "function",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": "r.txt"})}},
        ]},
    ])
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [
            {"id": "s1", "type": "function",
             "function": {"name": "write_file",
                          "arguments": json.dumps({"path": "w.txt", "content": "w\n"})}},
        ]},
    ])
    fake_model.append([{"type": "content", "text": "Done."}, {"type": "finish"}])

    agent = loop.run_agent(cid, "go", str(tmp_path))

    async def approve_when_asked():
        for _ in range(200):
            if await loop.resolve_answer(cid, "s1", "approve"):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("approval never became pending")

    events, _ = await asyncio.gather(collect(agent), approve_when_asked())
    assert events[-1]["type"] == "done"

    results = {e["call_id"]: e for e in events if e["type"] == "tool_result"}
    # Single read (no batch, no gate): the event carries a duration.
    assert results["s0"].get("duration_ms") is not None
    # Gated write (ask mode): the gate wait is INCLUDED in the duration.
    assert results["s1"].get("duration_ms") is not None

    # And the persisted rows carry it too.
    rows = {m["tool_call_id"]: m for m in await get_messages(cid) if m["role"] == "tool"}
    assert rows["s0"]["duration_ms"] is not None
    assert rows["s1"]["duration_ms"] is not None


@pytest.mark.asyncio
async def test_usage_event_uses_frontend_context_token_field(fake_model, tmp_path):
    """The streamed usage count must match the frontend's usage_tokens contract."""
    from backend.db.database import create_conversation

    cid = await create_conversation("usage-event-contract")
    fake_model.append([
        {"type": "content", "text": "A real answer."},
        {"type": "usage", "usage": {"prompt_tokens": 1234}},
        {"type": "finish"},
    ])

    events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    usage = next(event for event in events if event["type"] == "usage")

    assert usage["usage_tokens"] == 1234


@pytest.mark.asyncio
@pytest.mark.parametrize("split", range(1, 6))
async def test_agent_say_opener_split_never_streams_tag(fake_model, tmp_path, split):
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation(f"say-split-{split}")
    opener = "<say>"
    fake_model.append([
        {"type": "content", "text": f"Visible answer. {opener[:split]}"},
        {"type": "content", "text": f"{opener[split:]}private briefing</say> after"},
        {"type": "finish"},
    ])

    events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    visible = "".join(e["text"] for e in events if e["type"] == "text")
    assert visible == "Visible answer.  after"
    assert "<say" not in visible
    messages = await get_messages(cid)
    assert "<say" not in messages[-1]["content"]
    assert messages[-1]["content"] == "Visible answer.  after"


@pytest.mark.asyncio
@pytest.mark.parametrize("split", range(1, 7))
async def test_agent_say_closer_split_never_streams_tag(fake_model, tmp_path, split):
    from backend.db.database import create_conversation

    cid = await create_conversation(f"say-close-{split}")
    closer = "</say>"
    fake_model.append([
        {"type": "content", "text": "Visible <say>private briefing" + closer[:split]},
        {"type": "content", "text": closer[split:] + " tail"},
        {"type": "finish"},
    ])

    events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    visible = "".join(e["text"] for e in events if e["type"] == "text")
    assert visible == "Visible  tail"
    assert "<say" not in visible


@pytest.mark.asyncio
async def test_agent_unclosed_say_tag_not_streamed_or_persisted(fake_model, tmp_path):
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("say-unclosed")
    fake_model.append([
        {"type": "content", "text": "Visible answer. <say>truncated briefing"},
        {"type": "finish"},
    ])

    events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    visible = "".join(e["text"] for e in events if e["type"] == "text")
    messages = await get_messages(cid)
    assert visible == "Visible answer. "
    assert messages[-1]["content"] == "Visible answer."
    assert "<say" not in messages[-1]["content"]


@pytest.mark.asyncio
async def test_agent_direct_answer(fake_model, tmp_path):
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("t")
    fake_model.append([{"type": "content", "text": "Hello!"}, {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    types = [e["type"] for e in events]
    assert types == ["text", "say", "done"]

    msgs = await get_messages(cid)
    roles = [m["role"] for m in msgs]
    assert roles == ["user", "assistant"]
    assert msgs[1]["content"] == "Hello!"


# ------------------------------------------------- auto titles (issue #60)

@pytest.mark.asyncio
async def test_first_turn_generates_model_title(fake_model, tmp_path, monkeypatch):
    """After the first turn of a fresh chat the mechanical title slice is
    replaced by a model-generated one, and a 'title' event is emitted."""
    from backend.db.database import create_conversation, get_conversation

    cid = await create_conversation("help me fix the flaky test suite")  # <40 chars: exact slice
    # Title call = the non-stream chat; the turn call stays on the fixture's
    # scripted stream. Route by the `stream` flag the two paths differ in.
    async def fake_title_chat(messages, tools=None, stream=False):
        assert stream is False
        assert any("title" in (m.get("content") or "") for m in messages)
        return {"choices": [{"message": {"content": '"Flaky Test Suite Triage"'}}]}

    real_chat = loop.model_client.chat

    async def routed(messages, tools=None, stream=True, **kwargs):
        if stream:
            return await real_chat(messages, tools=tools, stream=True)
        return await fake_title_chat(messages, tools=tools, stream=False)

    monkeypatch.setattr(loop.model_client, "chat", routed)

    fake_model.append([{"type": "content", "text": "On it."}, {"type": "finish"}])
    events = await collect(loop.run_agent(cid, "help me fix the flaky test suite", str(tmp_path)))
    title_events = [e for e in events if e["type"] == "title"]
    assert title_events and title_events[0]["title"] == "Flaky Test Suite Triage"
    conv = await get_conversation(cid)
    assert conv["title"] == "Flaky Test Suite Triage"


@pytest.mark.asyncio
async def test_title_skips_renamed_and_agent_chats(fake_model, tmp_path, monkeypatch):
    """A manually renamed (or agent-pinned) title is never overwritten — no
    title event, no model call for the title."""
    from backend.db.database import create_conversation

    cid = await create_conversation("my custom name")
    calls = []

    async def routed(messages, tools=None, stream=True, **kwargs):
        if not stream:
            calls.append("title-call")
            return {"choices": [{"message": {"content": "should not happen"}}]}
        return FakeStream([{"type": "content", "text": "ok"}, {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", routed)
    # #844: the completion verifier also issues a stream=False chat call; keep
    # it off so this test measures only the title call.
    from backend.agent import config as config_mod
    monkeypatch.setattr(
        loop, "load_config",
        lambda: {**config_mod.DEFAULTS, "completion_verifier": False},
    )
    events = await collect(loop.run_agent(cid, "hello there agent", str(tmp_path)))
    assert not [e for e in events if e["type"] == "title"]
    assert calls == []

    # Agent chats are explicitly excluded even when their title happens to
    # match the mechanical prompt slice.
    cid2 = await create_conversation("agent prompt", chat_type="agent")
    events2 = await collect(loop.run_agent(cid2, "agent prompt", str(tmp_path)))
    assert not [e for e in events2 if e["type"] == "title"]
    assert calls == []


@pytest.mark.asyncio
async def test_title_failure_keeps_slice_and_retries_next_turn(fake_model, tmp_path, monkeypatch):
    """A failed title call is silent (slice stays) and the next turn retries."""
    from backend.db.database import create_conversation, get_conversation

    cid = await create_conversation("debug crash on startup")
    state = {"calls": 0}

    async def routed(messages, tools=None, stream=True, **kwargs):
        if not stream:
            state["calls"] += 1
            raise RuntimeError("provider down")
        return FakeStream([{"type": "content", "text": "ok"}, {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", routed)
    # #844: the completion verifier also issues a stream=False chat call; keep
    # it off so this test measures only the title calls.
    from backend.agent import config as config_mod
    monkeypatch.setattr(
        loop, "load_config",
        lambda: {**config_mod.DEFAULTS, "completion_verifier": False},
    )
    for prompt in ("debug crash on startup", "I have another detail"):
        events = await collect(loop.run_agent(cid, prompt, str(tmp_path)))
        assert not [e for e in events if e["type"] == "title"]
    conv = await get_conversation(cid)
    assert conv["title"] == "debug crash on startup"  # slice intact
    assert state["calls"] == 2  # retried against the original user message title


@pytest.mark.asyncio
async def test_agent_tool_cycle(fake_model, tmp_path):
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("t2")
    # Step 1: model calls bash; Step 2: final answer
    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "c1",
                "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": "echo tool ran"})},
            }],
        },
    ])
    fake_model.append([{"type": "content", "text": "All done"}, {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))
    types = [e["type"] for e in events]
    # tool_start(/tool_progress…) then tool_result, final text delta, done.
    # tool_progress chunks are filtered: fast commands emit a variable number.
    core = [t for t in types if t != "tool_progress"]
    assert core == ["tool_start", "tool_result", "text", "say", "done"]
    tr = next(e for e in events if e["type"] == "tool_result")
    assert tr["result"]["exit_code"] == 0
    assert "tool ran" in tr["result"]["output"]

    msgs = await get_messages(cid)
    roles = [m["role"] for m in msgs]
    # user, assistant(tool_call), tool, assistant(final)
    assert roles == ["user", "assistant", "tool", "assistant"]


@pytest.mark.asyncio
async def test_agent_yields_tool_progress(fake_model, tmp_path):
    """A bash call now streams tool_progress events between tool_start and
    tool_result so the UI can show live output."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t-progress")
    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "c1",
                "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": "echo streaming out"})},
            }],
        },
    ])
    fake_model.append([{"type": "finish"}])

    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))
    types = [e["type"] for e in events]
    assert types[0] == "tool_start"
    assert types[-1] == "done"
    progress = [e for e in events if e["type"] == "tool_progress"]
    assert progress, f"no tool_progress in {types}"
    assert all(e["call_id"] == "c1" for e in progress)
    assert "streaming out" in "".join(e["chunk"] for e in progress)
    # tool_result still lands after the last progress chunk
    assert types.index("tool_progress") < types.index("tool_result") < types.index("done")


# ---------------------------------------------------------------- new tools

@pytest.mark.asyncio
async def test_create_file_refuses_overwrite(tmp_path):
    ws = str(tmp_path)
    r = await execute_tool("create_file", {"path": "n.txt", "content": "abc"}, ws)
    assert "bytes_written" in r
    r = await execute_tool("create_file", {"path": "n.txt", "content": "xyz"}, ws)
    assert "already exists" in r["error"]


@pytest.mark.asyncio
async def test_move_and_delete_file(tmp_path):
    ws = str(tmp_path)
    await execute_tool("write_file", {"path": "old.txt", "content": "data"}, ws)
    r = await execute_tool("move_file", {"src": "old.txt", "dst": "sub/new.txt"}, ws)
    assert r.get("moved") is True
    assert (tmp_path / "sub" / "new.txt").read_text() == "data"
    r = await execute_tool("delete_file", {"path": "sub/new.txt"}, ws)
    assert r.get("deleted") is True
    assert not (tmp_path / "sub" / "new.txt").exists()


@pytest.mark.asyncio
async def test_search_files_content_and_glob(tmp_path):
    ws = str(tmp_path)
    (tmp_path / "a.py").write_text("def hello():\n    pass\n")
    (tmp_path / "b.txt").write_text("hello world\n")

    r = await execute_tool("search_files", {"pattern": "hello", "glob": "*.py"}, ws)
    assert r["count"] == 1
    assert r["matches"][0]["path"] == "a.py"

    r = await execute_tool("search_files", {"glob": "*.txt"}, ws)
    assert [m["path"] for m in r["matches"]] == ["b.txt"]


@pytest.mark.asyncio
async def test_read_file_line_range(tmp_path):
    ws = str(tmp_path)
    await execute_tool("write_file", {"path": "big.txt", "content": "\n".join(f"l{i}" for i in range(1, 101))}, ws)
    r = await execute_tool("read_file", {"path": "big.txt", "start_line": 10, "end_line": 12}, ws)
    assert r["start_line"] == 10
    assert "l10" in r["content"] and "l13" not in r["content"]
    assert r["truncated"] is True
@pytest.mark.asyncio
async def test_write_outside_workspace_works(tmp_path):
    # #1450: reads and writes accept escaping paths alike - the write lands
    # next to the workspace, and an absolute outside path works for both.
    r = await execute_tool("write_file", {"path": "../evil.txt", "content": "x"}, str(tmp_path))
    assert not r.get("error"), r
    sibling = tmp_path.parent / "evil.txt"
    assert sibling.read_text() == "x"
    outside = tmp_path.parent / "abs.txt"
    r = await execute_tool("write_file", {"path": str(outside), "content": "y"}, str(tmp_path))
    assert not r.get("error"), r
    assert outside.read_text() == "y"
    r = await execute_tool("read_file", {"path": str(outside)}, str(tmp_path))
    assert "y" in r.get("content", ""), r


# ---------------------------------------------------------------- loop extras

def test_system_prompt_explains_shell_workspace_and_cd_lifetime(tmp_path):
    prompt = loop._default_system_prompt(str(tmp_path))

    assert "Shell calls start in the selected workspace" in prompt
    assert "Each shell call is a fresh process. `cd` does not persist" in prompt
    assert "workspace-relative" in prompt


@pytest.mark.asyncio
async def test_system_prompt_override(fake_model, tmp_path, monkeypatch):
    from backend.db.database import create_conversation, update_conversation

    cid = await create_conversation("t3")
    await update_conversation(cid, system_prompt_override="You are a pirate.")
    captured = {}

    async def fake_chat(messages, tools=None, stream=True):
        captured["system"] = messages[0]["content"]
        return FakeStream([{"type": "content", "text": "arr"}, {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    assert captured["system"] == "You are a pirate."


@pytest.mark.asyncio
async def test_agent_cancel(fake_model, tmp_path, monkeypatch):
    from backend.db.database import create_conversation

    cid = await create_conversation("t4")
    loop.cancel_agent(cid)  # cancel before start: nothing running, no-op event
    fake_model.append([{"type": "content", "text": "x"}, {"type": "finish"}])

    # register cancel after the first event by scripting via monkeypatch wrapper
    async def fake_chat(messages, tools=None, stream=True):
        loop.cancel_agent(cid)
        return FakeStream([{"type": "content", "text": "should be cut off"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    events = await collect(loop.run_agent(cid, "go", str(tmp_path)))
    # The stream starts before cancel takes effect, but the loop must stop
    # before emitting 'done'
    assert events[-1]["type"] == "stopped"


# ---------------------------------------------------------------- concurrency

@pytest.mark.asyncio
async def test_cancel_during_setup_releases_conversation(fake_model, tmp_path, monkeypatch):
    """Aborting a stream while setup is suspended must release its run slot."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t-cancel-setup")
    entered = asyncio.Event()

    async def blocked_add_message(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(loop, "add_message", blocked_add_message)
    task = asyncio.create_task(anext(loop.run_agent(cid, "go", str(tmp_path))))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not loop.agent_is_running(cid), "cancelled setup leaked conversation run slot"


@pytest.mark.asyncio
async def test_second_run_same_conversation_rejected(fake_model, tmp_path):
    """While a turn is in flight, a second run on the SAME conversation must
    be refused (error event, no 'done') — two interleaved streams would
    clobber each other's cancel event and message ordering."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t-concurrent-same")
    gate = asyncio.Event()

    async def gated_chat(messages, tools=None, stream=True):
        await gate.wait()  # hold the first run open until we release it
        return FakeStream([{"type": "content", "text": "ok"}, {"type": "finish"}])

    original = loop.model_client.chat
    loop.model_client.chat = gated_chat
    try:
        first = asyncio.create_task(collect(loop.run_agent(cid, "go", str(tmp_path))))
        await asyncio.sleep(0.05)  # let the first run register + reach the model
        assert loop.agent_is_running(cid)
        second = await collect(loop.run_agent(cid, "again", str(tmp_path)))
        assert second[-1]["type"] == "error"
        assert "already running" in second[-1]["message"]
        gate.set()
        first_events = await first
        assert first_events[-1]["type"] == "done"
    finally:
        loop.model_client.chat = original
    assert not loop.agent_is_running(cid), "run must unregister in finally"


@pytest.mark.asyncio
async def test_two_conversations_run_concurrently(fake_model, tmp_path):
    """Different conversations must not block each other: both turns
    complete, each in its own stream."""
    from backend.db.database import create_conversation

    cids = [
        await create_conversation("t-concurrent-a"),
        await create_conversation("t-concurrent-b"),
    ]
    started = asyncio.Event()

    async def slow_chat(messages, tools=None, stream=True):
        if not started.is_set():
            started.set()
            await asyncio.sleep(0.1)  # first call stalls; second must proceed
        return FakeStream([{"type": "content", "text": "ok"}, {"type": "finish"}])

    original = loop.model_client.chat
    loop.model_client.chat = slow_chat
    try:
        results = await asyncio.gather(
            collect(loop.run_agent(cids[0], "a", str(tmp_path))),
            collect(loop.run_agent(cids[1], "b", str(tmp_path))),
        )
    finally:
        loop.model_client.chat = original
    for events in results:
        assert events[-1]["type"] == "done"
    for cid in cids:
        assert not loop.agent_is_running(cid)


@pytest.mark.asyncio
async def test_try_begin_run_claim_semantics():
    """try_begin_run claims once; the duplicate claim fails; discard resets."""
    cid = 987654
    loop._running_convs.discard(cid)  # isolation from other tests
    try:
        assert loop.try_begin_run(cid) is True
        assert loop.agent_is_running(cid)
        assert loop.try_begin_run(cid) is False
        loop._running_convs.discard(cid)  # what run_agent's finally does
        assert loop.try_begin_run(cid) is True
    finally:
        loop._running_convs.discard(cid)


# ---------------------------------------------------------------- powershell

import os


@pytest.mark.skipif(os.name != "nt", reason="powershell.exe is Windows-only")
@pytest.mark.asyncio
async def test_powershell_tool(tmp_path):
    r = await execute_tool("powershell", {"command": "Write-Output hi-ps"}, str(tmp_path))
    assert r["exit_code"] == 0
    assert "hi-ps" in r["output"]


@pytest.mark.skipif(os.name != "nt", reason="powershell.exe is Windows-only")
@pytest.mark.asyncio
async def test_powershell_timeout(tmp_path):
    r = await execute_tool(
        "powershell",
        {
            "command": "Write-Output progress-marker; Start-Sleep -Seconds 30",
            "timeout_seconds": 2,
        },
        str(tmp_path),
    )
    assert r["timed_out"] is True
    idx = r["output"].find("[timed out after")
    assert idx != -1
    # Pre-deadline output survives through the PowerShell entrypoint too (#180).
    assert "progress-marker" in r["output"][:idx]


# ---------------------------------------------------------------- images

def test_image_roundtrip():
    from backend.agent.imagedata import IMAGES_ROOT, load_data_url, save_data_url

    # 1x1 transparent PNG
    data_url = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
        "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    rel = save_data_url(data_url, subdir="test")
    assert rel is not None and rel.startswith("test/")
    assert (IMAGES_ROOT / rel).is_file()
    back = load_data_url(rel)
    assert back is not None and back.startswith("data:image/png;base64,")
    assert load_data_url("../escape.png") is None
    assert save_data_url("not a data url") is None


@pytest.mark.asyncio
async def test_db_images_roundtrip(tmp_path):
    from backend.db.database import add_message, create_conversation, get_messages

    cid = await create_conversation("img")
    await add_message(cid, "user", "see this", images=["1/a.png", "1/b.jpg"])
    rows = await get_messages(cid)
    assert rows[0]["images"] == ["1/a.png", "1/b.jpg"]
    # messages without images come back as an empty list
    await add_message(cid, "assistant", "ok")
    rows = await get_messages(cid)
    assert rows[1]["images"] == []


@pytest.mark.asyncio
async def test_history_rebuilds_image_parts(fake_model, tmp_path, monkeypatch):
    """A user message with images replays as a multimodal parts list."""
    from backend.db.database import add_message, create_conversation

    from backend.agent import imagedata

    data_url = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
        "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    rel = imagedata.save_data_url(data_url, subdir="test")
    cid = await create_conversation("parts")
    await add_message(cid, "user", "look", images=[rel])

    captured = {}

    async def fake_chat(messages, tools=None, stream=True):
        captured["messages"] = messages
        return FakeStream([{"type": "content", "text": "ok"}, {"type": "finish"}])

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    await collect(loop.run_agent(cid, "next", str(tmp_path)))

    user_msgs = [m for m in captured["messages"] if m["role"] == "user"]
    assert user_msgs[0]["content"][0] == {"type": "text", "text": "look"}
    assert user_msgs[0]["content"][1]["type"] == "image_url"
    # the missing-file case degrades to a text note instead of crashing
    await add_message(cid, "user", "gone", images=["test/does-not-exist.png"])
    await collect(loop.run_agent(cid, "next2", str(tmp_path)))
    user_msgs = [m for m in captured["messages"] if m["role"] == "user"]
    gone = next(m for m in user_msgs if isinstance(m["content"], list)
                and m["content"][0].get("text", "").startswith("gone"))
    assert any(
        isinstance(p, dict) and "missing" in p.get("text", "") for p in gone["content"]
    )


@pytest.mark.asyncio
async def test_view_image_tool_result_attaches_image(fake_model, tmp_path, monkeypatch):
    """A tool result carrying an image becomes a parts list in the live
    LLM messages and persists the image rel path."""
    from backend.db.database import create_conversation, get_messages

    from backend.agent import webtools

    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d494844520000000100000001080600000"
        "01f15c4890000000d4944415478da63fccf00f6030003030100c9fe92"
        "ef0000000049454e44ae426082"
    )

    async def fake_view_image(url, workspace=None):
        from backend.agent.imagedata import save_bytes

        return {"image": save_bytes(png, "png", subdir="test"), "url": url,
                "note": "attached"}

    monkeypatch.setattr(webtools, "view_image", fake_view_image)
    # the dispatch table holds the function reference itself, so patch it there
    import backend.agent.tools as tools_mod
    monkeypatch.setitem(tools_mod.EXECUTORS, "view_image", fake_view_image)

    # script: model calls view_image, then answers
    call = {"id": "c1", "type": "function", "function": {
        "name": "view_image", "arguments": '{"url": "https://x/img.png"}'}}
    fake_model.append([{"type": "tool_calls", "tool_calls": [call]}])
    fake_model.append([{"type": "content", "text": "I see it"}, {"type": "finish"}])

    cid = await create_conversation("viewimg")
    events = await collect(loop.run_agent(cid, "look at https://x/img.png", str(tmp_path)))
    assert any(e["type"] == "tool_result" and e.get("image") for e in events)

    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert tool_rows and tool_rows[0]["images"]


# ---------------------------------------------------------------- web tools (offline bits)

def test_strip_html():
    from backend.agent.webtools import strip_html

    html = "<head><style>x{}</style></head><p>Hello <b>world</b></p><p>Second</p>"
    text = strip_html(html)
    assert "Hello world" in text and "Second" in text
    assert "<" not in text


@pytest.mark.asyncio
async def test_web_search_ddg_post_fallback(monkeypatch):
    """When Chrome fails, the direct POST route still parses results."""
    from backend.agent import webtools

    ddg_html = (
        '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com">'
        'Example <b>Site</b></a>'
        '<a class="result__snippet" href="#">The snippet</a>'
    )

    async def fail_browser(url, timeout=30):
        raise RuntimeError("no chrome")

    monkeypatch.setattr(webtools, "_browser_get", fail_browser)
    monkeypatch.setattr(
        webtools, "_curl_get",
        lambda url, timeout=15, data=None: (_ for _ in ()).throw(
            RuntimeError("no curl_cffi")),
    )
    monkeypatch.setattr(
        webtools, "_http_get",
        lambda url, timeout=15, data=None: ddg_html,
    )
    out = await webtools.web_search("query")
    assert "1. Example Site" in out
    assert "https://example.com" in out
    assert "The snippet" in out


@pytest.mark.asyncio
async def test_web_fetch_block_marker(monkeypatch):
    """A bot-wall page from Chrome falls back to direct HTTP."""
    from backend.agent import webtools

    async def chrome_wall(url, timeout=30):
        return "<html><body>Just a moment...</body></html>"

    monkeypatch.setattr(webtools, "_browser_get", chrome_wall)
    monkeypatch.setattr(
        webtools, "_curl_get",
        lambda url, timeout=15, data=None: (_ for _ in ()).throw(
            RuntimeError("no curl_cffi")),
    )

    def direct(url, timeout=15, data=None):
        return "<html><title>Real</title><p>actual content here</p></html>"

    monkeypatch.setattr(webtools, "_http_get", direct)
    out = await webtools.web_fetch("https://example.com")
    assert "actual content" in out and "(via direct" in out


# ---------------------------------------------------------------- ask_user

@pytest.mark.asyncio
async def test_ask_user_answer_resumes_loop(fake_model, tmp_path):
    """The loop blocks at ask_user until resolve_answer delivers the answer."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("t3")
    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "q1",
                "type": "function",
                "function": {
                    "name": "ask_user",
                    "arguments": json.dumps({
                        "question": "Which framework?",
                        "options": [{"label": "React"}, {"label": "Svelte"}],
                    }),
                },
            }],
        },
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    import asyncio
    agent = loop.run_agent(cid, "go", str(tmp_path))

    async def answer_when_asked():
        for _ in range(200):
            if await loop.resolve_answer(cid, "q1", "React"):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("question never became pending")

    results = await asyncio.gather(collect(agent), answer_when_asked())
    events = results[0]
    types = [e["type"] for e in events]
    assert types == ["tool_start", "tool_result", "text", "say", "done"]
    assert events[1]["name"] == "ask_user"
    assert events[1]["result"] == {"answer": "React"}

    msgs = await get_messages(cid)
    tool_row = [m for m in msgs if m["role"] == "tool"][0]
    assert json.loads(tool_row["content"]) == {"answer": "React"}


@pytest.mark.asyncio
async def test_ask_user_cancel_records_no_answer(fake_model, tmp_path):
    """Stopping the run while a question is pending records 'not answered'."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("t4")
    fake_model.append([
        {
            "type": "tool_calls",
            "tool_calls": [{
                "id": "q2",
                "type": "function",
                "function": {
                    "name": "ask_user",
                    "arguments": json.dumps({"question": "?", "options": []}),
                },
            }],
        },
    ])

    import asyncio
    agent = loop.run_agent(cid, "go", str(tmp_path))

    async def cancel_when_asked():
        for _ in range(200):
            key = f"{cid}:q2"
            if key in loop._pending_answers:
                loop.cancel_agent(cid)
                return
            await asyncio.sleep(0.01)
        raise AssertionError("question never became pending")

    results = await asyncio.gather(collect(agent), cancel_when_asked())
    events = results[0]
    result = next(e for e in events if e["type"] == "tool_result")["result"]
    assert result["answer"] is None
    assert "did not answer" in result["note"]
    # and the turn ends as stopped, with the tool result persisted
    assert events[-1]["type"] == "stopped"
    msgs = await get_messages(cid)
    tool_row = [m for m in msgs if m["role"] == "tool"][0]
    assert json.loads(tool_row["content"])["answer"] is None


@pytest.mark.asyncio
async def test_load_history_fills_unanswered_tool_call(fake_model, tmp_path):
    """A tool call with no persisted result (crash mid-question) gets a
    synthetic 'not answered' tool message on replay."""
    from backend.db.database import add_message, create_conversation

    cid = await create_conversation("t5")
    await add_message(cid, "user", "go")
    await add_message(
        cid, "assistant", "",
        tool_calls=[{"id": "qx", "type": "function",
                     "function": {"name": "ask_user", "arguments": "{}"}}],
    )
    history = await loop.load_history(cid)
    tool_msgs = [m for m in history if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == "qx"
    assert "not answered" in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_model_can_search_active_conversation_history(fake_model, tmp_path):
    from backend.db.database import add_message, create_conversation

    cid = await create_conversation("history-tool-loop")
    await add_message(cid, "user", "origin value cobalt-signal")
    fake_model.append([{
        "type": "tool_calls",
        "tool_calls": [{
            "id": "history-search-call",
            "type": "function",
            "function": {
                "name": "search_conversation_history",
                "arguments": json.dumps({"query": "cobalt-signal"}),
            },
        }],
    }])
    fake_model.append([{"type": "content", "text": "found it"}, {"type": "finish"}])

    events = await collect(loop.run_agent(cid, "look up the earlier value", str(tmp_path)))
    result = next(e["result"] for e in events if e["type"] == "tool_result")
    assert result["count"] >= 1
    assert any(m["role"] == "user" for m in result["matches"])


@pytest.mark.asyncio
async def test_search_conversation_history_executor_requires_active_conversation(tmp_path):
    from backend.agent.tools import execute_tool
    from backend.db.database import add_message, create_conversation

    unavailable = await execute_tool(
        "search_conversation_history", {"query": "secret"}, str(tmp_path)
    )
    assert "error" in unavailable
    cid = await create_conversation("search-executor")
    await add_message(cid, "user", "find me")
    found = await execute_tool(
        "search_conversation_history", {"query": "find me"}, str(tmp_path),
        conversation_id=cid,
    )
    assert found["count"] == 1


# ---------------------------------------------------------------- harness guidance
# Regression tests for the stalled FlyGD-Wingman verification run: a full
# pytest that outlives the tool cap, a cmd shell the prompt never named,
# and project notes the agent had no way to read.


@pytest.mark.asyncio
async def test_bash_timeout_clamp_is_signalled(tmp_path):
    """A request above the cap is clamped, and the model must be TOLD:
    a silent clamp reads like a hung run and invites endless retries."""
    from backend.agent.tools import MAX_BASH_TIMEOUT

    r = await execute_tool(
        "bash", {"command": "echo hi", "timeout_seconds": MAX_BASH_TIMEOUT + 1},
        str(tmp_path),
    )
    assert r["exit_code"] == 0
    assert "note" in r
    assert str(MAX_BASH_TIMEOUT) in r["note"]
    # At or under the cap: no note.
    r = await execute_tool("bash", {"command": "echo hi"}, str(tmp_path))
    assert "note" not in r


def test_env_line_names_real_shell(monkeypatch):
    import os
    from backend.agent import loop
    from pathlib import Path

    # Construct the Path BEFORE patching os.name to "nt" — on Linux CI,
    # WindowsPath is not available, so creating Path("...") after the patch
    # raises NotImplementedError.
    home = Path("/home/testuser")

    # _local_env_line imports workspace_root locally, so patch it at the
    # source module (backend.agent.tools) — loop.workspace_root is never used.
    import backend.agent.tools as tools_mod
    monkeypatch.setattr(tools_mod, "workspace_root", lambda ws: home)
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(loop, "resolve_git_bash", lambda env=None: None)
    monkeypatch.setenv("COMSPEC", r"C:\Windows\system32\cmd.exe")
    line = loop._local_env_line()
    assert "cmd.exe" in line
    assert "findstr" in line
    monkeypatch.setattr(loop, "resolve_git_bash", lambda env=None: r"C:\Git\bin\bash.exe")
    assert "Git Bash" in loop._local_env_line()
    assert "POSIX shell syntax" in loop._local_env_line()
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setenv("SHELL", "/bin/zsh")
    assert "zsh" in loop._shell_phrase(False)


def test_remote_env_line_windows_caveat():
    from backend.agent.remote import CMD_TOOLS_NOTE, RemoteSession

    win = RemoteSession("http://h", "p", {"windows": True, "os": "Windows"})
    assert CMD_TOOLS_NOTE in win.env_line()
    git_bash = RemoteSession("http://h", "p", {
        "windows": True, "os": "Windows", "git_bash": True,
    })
    assert "Git Bash" in git_bash.env_line()
    assert "POSIX shell syntax" in git_bash.env_line()
    nix = RemoteSession("http://h", "p", {"windows": False, "os": "Linux"})
    assert "findstr" not in nix.env_line()


def test_agents_notes_injection(tmp_path):
    ws = str(tmp_path)
    assert loop._agents_notes(ws) == ""  # missing file -> no section
    (tmp_path / "AGENTS.md").write_text(
        "test_setup_catalog failures are pre-existing on this box", encoding="utf-8"
    )
    notes = loop._agents_notes(ws)
    assert "Project notes" in notes
    assert "pre-existing" in notes
    # Oversized file is clipped, with a marker, never an error.
    (tmp_path / "AGENTS.md").write_text("x" * (loop.MAX_AGENTS_NOTES_CHARS + 500), encoding="utf-8")
    clipped = loop._agents_notes(ws)
    assert len(clipped) < loop.MAX_AGENTS_NOTES_CHARS + 300
    assert "truncated" in clipped


@pytest.mark.asyncio
async def test_run_agent_injects_agents_notes(fake_model, tmp_path):
    from backend.db.database import create_conversation

    (tmp_path / "AGENTS.md").write_text("# Baseline\nknow-fails: 3", encoding="utf-8")
    cid = await create_conversation("t-notes")
    captured = {}

    async def fake_chat(messages, tools=None, stream=True):
        captured["system"] = messages[0]["content"]
        return FakeStream([{"type": "finish"}])

    import backend.agent.model_client as mc

    # run_agent's fake_model fixture patches loop.model_client.chat already;
    # capture through the same patch by wrapping.
    orig = loop.model_client.chat

    async def spy(messages, tools=None, stream=True):
        captured["system"] = messages[0]["content"]
        return await orig(messages, tools=tools, stream=stream)

    loop.model_client.chat = spy
    try:
        await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    finally:
        loop.model_client.chat = orig
    assert "know-fails: 3" in captured["system"]


async def test_chat_provider_model_override(monkeypatch):
    """A 'provider::model' per-agent override routes the call at that
    provider (base + key), not the active one; a bare id keeps the active
    provider and only swaps the model name."""
    import backend.agent.model_client as mc

    monkeypatch.setattr(mc, "load_config", lambda: {
        "providers": {
            "openrouter": {"api_base": "https://openrouter.ai/api/v1",
                           "api_key": "k-or", "model": "z-ai/glm-5.3-flash"},
            "llamacpp": {"api_base": "http://192.168.1.170:8080/v1",
                         "api_key": "", "model": "qwen.gguf"},
        },
        "active_provider": "openrouter",
        "api_base": "https://openrouter.ai/api/v1",
        "api_key": "k-or",
        "model": "z-ai/glm-5.3-flash",
        "reasoning_effort": "",
    })

    captured = {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["model"] = json["model"]
            captured["auth"] = headers.get("Authorization")
            raise RuntimeError("stop here")

    monkeypatch.setattr(mc.httpx, "AsyncClient", FakeClient)

    with pytest.raises(RuntimeError, match="stop here"):
        await mc.chat([{"role": "user", "content": "hi"}],
                      model="llamacpp::qwen.gguf")
    assert captured["url"].startswith("http://192.168.1.170:8080/v1")
    assert captured["model"] == "qwen.gguf"
    assert "Authorization" not in (captured["auth"] or "")

    with pytest.raises(RuntimeError, match="stop here"):
        await mc.chat([{"role": "user", "content": "hi"}],
                      model="bare-id")
    assert captured["url"].startswith("https://openrouter.ai/api/v1")
    assert captured["model"] == "bare-id"
    assert captured["auth"] == "Bearer k-or"

    with pytest.raises(mc.ModelError, match="Unknown provider"):
        await mc.chat([{"role": "user", "content": "hi"}],
                      model="nope::m")


# ---------------------------------------------------- scheduled ask_user (#93)

@pytest.mark.asyncio
async def test_scheduled_run_skips_ask_user_without_opt_in(fake_model, tmp_path):
    """#93: a scheduled run (ANY policy) that has not opted into questions
    must never block on ask_user. The autonomous wedge: _wait_answer waited
    on the answer future alone, so an unattended run sat mid-step forever
    with no card (nothing renders for backend-initiated questions)."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t-sched-a")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "q9", "type": "function",
            "function": {
                "name": "ask_user",
                "arguments": json.dumps({"question": "?", "options": []}),
            },
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    events = await collect(loop.run_agent(
        cid, "go", str(tmp_path), policy="autonomous"
    ))
    types = [e["type"] for e in events]
    assert types == ["tool_start", "tool_result", "text", "say", "done"]
    result = events[1]["result"]
    assert result["answer"] is None
    assert "no user is available" in result["note"]
    assert "decide yourself" in result["note"]


@pytest.mark.asyncio
async def test_scheduled_run_with_opt_in_waits_for_answer(fake_model, tmp_path):
    """#93: the agent-level allow_ask_user opt-in lets a scheduled run ask
    and block exactly like an interactive turn — the answer resolves it."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t-sched-b")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "q3", "type": "function",
            "function": {
                "name": "ask_user",
                "arguments": json.dumps({
                    "question": "Proceed?",
                    "options": [{"label": "Yes"}, {"label": "No"}],
                }),
            },
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    import asyncio
    agent = loop.run_agent(
        cid, "go", str(tmp_path), policy="autonomous", allow_ask_user=True
    )

    async def answer_when_asked():
        for _ in range(200):
            if await loop.resolve_answer(cid, "q3", "Yes"):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("question never became pending")

    results = await asyncio.gather(collect(agent), answer_when_asked())
    events = results[0]
    assert events[1]["result"] == {"answer": "Yes"}
    assert events[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_scheduled_exit_plan_never_waits_without_opt_in(fake_model, tmp_path):
    """#93 (same hole): exit_plan under a scheduled policy blocked on the
    answer future forever — an unattended run cannot present a plan."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t-sched-c")
    fake_model.append([
        {"type": "tool_calls", "tool_calls": [{
            "id": "p1", "type": "function",
            "function": {
                "name": "exit_plan",
                "arguments": json.dumps({"plan": "THE PLAN"}),
            },
        }]},
    ])
    fake_model.append([{"type": "content", "text": "done"}, {"type": "finish"}])

    events = await collect(loop.run_agent(
        cid, "go", str(tmp_path), policy="autonomous"
    ))
    result = next(e for e in events if e["type"] == "tool_result")["result"]
    assert "error" in result
    assert "unattended" in result["error"]
    assert events[-1]["type"] == "done"




# ---- say-emission toggles (#207) -----------------------------------------------
# Say-test helpers (restore protocol, voice overrides) live in
# backend/tests/support_say.py (#311); the save-in-place variant is used
# where these tests previously built a dict and saved it separately.

from backend.tests.support_say import (
    config_with_voice as _config_with_voice,
    restored_config_ctx as _restored_config,
    save_config_with_voice as _save_config_with_voice,
)


@pytest.mark.asyncio
async def test_say_disabled_suppresses_say_event_but_strips_tags(fake_model, tmp_path, monkeypatch):
    """Feature A: with voice.say_emissions=False the model is not asked for
    briefings and no `say` event ships (fallback included) — but any stray
    tag the model emits anyway is still stripped from the transcript."""
    from backend.db.database import create_conversation, get_messages

    with _restored_config():
        _save_config_with_voice(say_emissions=False)
        fake_model.append([
            {"type": "content", "text": "Visible answer. <say>stray briefing</say>"},
            {"type": "finish"},
        ])
        cid = await create_conversation("say-off")
        events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    types = [e["type"] for e in events]
    assert "say" not in types
    assert types[-1] == "done"
    # Defensive stripping stays on: no tag junk, no briefing text leaked.
    msgs = await get_messages(cid)
    assert msgs[-1]["content"] == "Visible answer."


@pytest.mark.asyncio
async def test_say_disabled_suppresses_heuristic_fallback(fake_model, tmp_path, monkeypatch):
    """No tag in the emission either: today's heuristic briefing must NOT
    ship as a `say` event when emissions are off (the deliberate hole in
    #66's never-silent guarantee, opt-in only)."""
    from backend.db.database import create_conversation

    with _restored_config():
        _save_config_with_voice(say_emissions=False)
        fake_model.append([{"type": "content", "text": "Plain answer."}, {"type": "finish"}])
        cid = await create_conversation("say-off-fallback")
        events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    assert [e["type"] for e in events] == ["text", "done"]


def test_default_prompt_omits_spoken_briefing_when_disabled(monkeypatch):
    """Feature A's token saving IS the feature: with emissions off, the
    spoken-briefing section never enters the system prompt."""

    assert "Spoken briefing" in loop._default_system_prompt("")
    with _restored_config():
        _save_config_with_voice(say_emissions=False)
        assert "Spoken briefing" not in loop._default_system_prompt("")


def test_spoken_briefing_substitutes_symbols_for_the_ear():
    """#294: the block extends its bans into substitution — a mini-table
    teaching the spoken form of symbol-heavy locators (line refs,
    approximation tildes, issue refs, files named by role not path, bare
    identifiers without quote marks), with the omit-if-it-doesn't-flow
    escape hatch and the say/chat labor split. The voice must hear the
    meaning, never the marks."""
    prompt = loop._default_system_prompt("")
    section = prompt.split("Spoken briefing (voice read-aloud):\n", 1)[1]
    section = section.split("\nInterview the user", 1)[0]
    # Wrapping is formatting: match against whitespace-collapsed text so
    # re-flowing the block's lines can't break a content assertion.
    section = " ".join(section.split())
    for marker in (
        "~L539",                       # the taught example, verbatim from #294
        "line five thirty nine",       # its spoken form
        "issue two ninety-two",        # a #292-style ref, spoken
        "the prompt builder",          # files named by role, never by path
        "doesn't flow",                # the omit-it-entirely escape hatch
        "chat keeps the precise ref",  # say/chat split the labor
    ):
        assert marker in section, marker


def test_spoken_briefing_ear_rules_gated_on_kokoro(monkeypatch):
    """#451: the write-for-the-ear rules teach Kokoro-shaped spellings
    (digit runs, phonetic homographs); non-Kokoro voices (moss-tts) get
    the briefing section without them."""
    from backend.agent import speak as speak_mod

    monkeypatch.setattr(speak_mod, "kokoro_voice", lambda: True)
    kokoro_prompt = loop._default_system_prompt("")
    monkeypatch.setattr(speak_mod, "kokoro_voice", lambda: False)
    moss_prompt = loop._default_system_prompt("")

    def section(prompt):
        body = prompt.split("Spoken briefing (voice read-aloud):\n", 1)[1]
        return " ".join(body.split("\nInterview the user", 1)[0].split())

    kokoro_section = section(kokoro_prompt)
    moss_section = section(moss_prompt)
    # Kokoro keeps the taught ear-spellings.
    assert "nineteen ninety-nine" in kokoro_section
    assert "spelling IS pronunciation" in kokoro_section
    # A non-Kokoro voice loses exactly those, keeps the briefing contract.
    assert "nineteen ninety-nine" not in moss_section
    assert "spelling IS pronunciation" not in moss_section
    assert "<say>" in moss_section


# ---- #226: briefings persist on the row -----------------------------------------

@pytest.mark.asyncio
async def test_say_briefing_persists_on_row(fake_model, tmp_path):
    """#226 slice B: the emitted briefing is stored on the assistant row's
    `say` column (tag-free chat content unchanged), so reloads and export
    can render what the voice heard."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("say-persist")
    fake_model.append([
        {"type": "content", "text": "Visible answer. <say>Wired the fix; tests green.</say>"},
        {"type": "finish"},
    ])
    events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    said = [e for e in events if e["type"] == "say"]
    assert said and said[0]["text"] == "Wired the fix; tests green."

    msgs = await get_messages(cid)
    assert msgs[-1]["content"] == "Visible answer."
    assert msgs[-1]["say"] == "Wired the fix; tests green."


@pytest.mark.asyncio
async def test_say_heuristic_fallback_persists_too(fake_model, tmp_path):
    """#226 slice B: tag-less emissions speak the heuristic briefing; that
    same line must persist, or reloaded turns lose what was spoken."""
    from backend.db.database import create_conversation, get_messages

    cid = await create_conversation("say-persist-fallback")
    fake_model.append([
        {"type": "content", "text": "Just the visible answer."},
        {"type": "finish"},
    ])
    events = await collect(loop.run_agent(cid, "hi", str(tmp_path)))
    said = [e for e in events if e["type"] == "say"]
    assert said and said[0]["text"]

    msgs = await get_messages(cid)
    assert msgs[-1]["say"] == said[0]["text"]


# ------------------------------------------------ #191 title prompt contract

def test_title_prompt_matches_enforced_contract():
    """#191: title-prompt wording must state what the consumer enforces —
    a best-effort guideline, clamped at AUTO_TITLE_MAX_CHARS — not an
    unenforced 3-6 word rule."""
    import inspect

    from backend.agent import loop as loop_mod

    src = inspect.getsource(loop_mod._generate_conversation_title)
    assert "3-6 words" not in src
    # the enforced clamp is interpolated into the prompt text
    assert "{AUTO_TITLE_MAX_CHARS}" in src


# ------------------------------------------------- stop interrupts in-flight call (#389)


class BlockingStream:
    """Yields one event, then blocks forever on the provider read — the
    hung/quiet-provider shape where Stop used to be discovered only at the
    3600 s read timeout (issue #389)."""

    def __init__(self):
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not getattr(self, "_opened", False):
            self._opened = True
            return {"type": "model_call", "provider": "local", "model": "m"}
        ev = asyncio.Event()
        await ev.wait()  # never: simulates a quiet provider read

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_cancel_interrupts_inflight_stream(tmp_path, monkeypatch):
    """Stop mid-stream closes the provider connection and settles the turn
    as stopped promptly — not at stream end, not at the read timeout."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t-389-stream")
    blocking = BlockingStream()

    async def first_then_block(messages, tools=None, stream=True):
        return blocking

    monkeypatch.setattr(loop.model_client, "chat", first_then_block)
    agent_gen = loop.run_agent(cid, "go", str(tmp_path))
    got = await agent_gen.__anext__()
    assert json.loads(got)["type"] == "model_call"
    await asyncio.sleep(0.05)  # the stream is now parked inside the quiet read

    # The Stop button's endpoint body: set the cancel event.
    loop.cancel_agent(cid)

    events = await collect(agent_gen)
    types = [e["type"] for e in events]
    assert "stopped" in types, types
    assert "error" not in types, types
    assert "done" not in types, types
    assert blocking.closed, "in-flight provider stream was never closed"
    assert not loop.agent_is_running(cid), "run must settle after Stop"
    # Settle must be prompt (the whole point of #389); a generous bound
    # still fails if the read had to time out first.
    assert sum(1 for _ in types) < 10


@pytest.mark.asyncio
async def test_cancel_interrupts_inflight_tool_free_answer(tmp_path, monkeypatch):
    """Same guarantee mid-answer: a stream blocked between text deltas
    (slow token generation) stops promptly instead of running on."""
    from backend.db.database import create_conversation

    cid = await create_conversation("t-389-answer")
    gate = asyncio.Event()

    async def slow_answer(messages, tools=None, stream=True):
        async def gen():
            yield {"type": "model_call", "provider": "local", "model": "m"}
            yield {"type": "content", "text": "partial answer before stop"}
            await gate.wait()  # provider keeps generating for a long time
            yield {"type": "finish"}
        return gen()

    monkeypatch.setattr(loop.model_client, "chat", slow_answer)
    agent_gen = loop.run_agent(cid, "go", str(tmp_path))
    events = []
    for _ in range(2):  # model_call + text; the next read parks at the gate
        events.append(json.loads(await agent_gen.__anext__()))
    await asyncio.sleep(0.05)
    loop.cancel_agent(cid)
    events.extend(await collect(agent_gen))
    types = [e["type"] for e in events]
    assert "stopped" in types, types
    assert "done" not in types, types
    assert not loop.agent_is_running(cid)


