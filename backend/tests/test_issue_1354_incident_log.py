"""#1354: the incident log - .yaah/incidents.log, one line per surprise.

Covers the acceptance criteria:
  1. collision line naming both run ids and the file ("possible collision")
  2. access-mode denial -> one incident line; run unaffected
  3. scheduler fire settling error after retries -> one incident line
  4. non-git workspace still appends; .yaah/ created
  5. file at 500+ lines -> no further appends, exactly one "log full" line
  6. no incident line contains a tool argument or file body (format scan)
  7. config flag off -> no file ever created
  8. simulated append failure does not fail or delay the run
"""
import asyncio

import pytest

from backend.agent import incidents


@pytest.fixture(autouse=True)
def _clear_full_memo():
    """The full-file memo is process-level; every test starts clean."""
    incidents._FULL_MEMO.clear()
    yield
    incidents._FULL_MEMO.clear()


# ---------------------------------------------------------------- writer core


def test_first_append_creates_dir_and_file(tmp_path):
    """AC4: a non-git workspace still appends; .yaah/ is created."""
    ws = str(tmp_path / "plain-dir")  # never git-init'ed
    incidents.log_incident(ws, "run-1", incidents.EVENT_GIT_REFUSAL,
                           "branch switch refused by git")
    path = incidents.log_path(ws)
    assert path.exists()
    assert path.parent.name == ".yaah"
    line = path.read_text(encoding="utf-8")
    assert line.endswith("\n")
    assert incidents.incident_line_re().match(line.strip())


def test_line_format_is_metadata_only(tmp_path):
    """AC6: one line = one write. A message with newlines is flattened."""
    ws = str(tmp_path)
    incidents.log_incident(
        ws, "run-2", incidents.EVENT_ACCESS_DENIED,
        "user denied write_file\nsecond-phantom-line",
    )
    lines = incidents.log_path(ws).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert incidents.incident_line_re().match(lines[0])


def test_log_full_cap(tmp_path):
    """AC5: at 500 lines, no further appends; exactly one 'log full' line."""
    ws = str(tmp_path)
    path = incidents.log_path(ws)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for i in range(incidents.MAX_LINES):
            fh.write(f"2026-01-01T00:00:00Z | r | collision | fill {i}\n")
    incidents.log_incident(ws, "run-3", incidents.EVENT_COLLISION,
                           "one more")
    incidents.log_incident(ws, "run-4", incidents.EVENT_COLLISION,
                           "and one more")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == incidents.MAX_LINES + 1
    assert sum("log-full" in ln for ln in lines) == 1


def test_deleted_file_resumes_appending(tmp_path):
    """The file deleted mid-life is recreated on the next incident."""
    ws = str(tmp_path)
    incidents.log_incident(ws, "r1", incidents.EVENT_COLLISION, "first")
    path = incidents.log_path(ws)
    path.unlink()
    incidents.log_incident(ws, "r2", incidents.EVENT_COLLISION, "second")
    assert path.exists()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_flag_off_never_creates_file(tmp_path, monkeypatch):
    """AC7: with the config flag off, no file is ever created."""
    from backend.agent import config as config_mod

    monkeypatch.setattr(
        config_mod, "load_config",
        lambda: {"incidents_log": {"enabled": False}},
    )
    ws = str(tmp_path)
    incidents.log_incident(ws, "r1", incidents.EVENT_COLLISION, "x")
    assert not incidents.log_path(ws).exists()
    assert not (tmp_path / ".yaah").exists()
    assert incidents.prompt_block(ws) == ""


def test_append_failure_is_swallowed(tmp_path):
    """AC8: an append failure never raises and never delays the caller.
    The .yaah path is blocked by a FILE, so mkdir raises inside the
    writer - the swallow is the contract."""
    blocker = tmp_path / "blocker"
    blocker.mkdir()
    fake = blocker / ".yaah"
    fake.write_text("not a directory", encoding="utf-8")
    incidents.log_incident(str(blocker), "r1",
                           incidents.EVENT_COLLISION, "boom")
    assert fake.read_text(encoding="utf-8") == "not a directory"


def test_prompt_block_empty_when_missing(tmp_path):
    """A clean workspace stays clean: no placeholder, no block."""
    assert incidents.prompt_block(str(tmp_path)) == ""


def test_prompt_block_renders_recent_lines(tmp_path):
    ws = str(tmp_path)
    for i in range(25):
        incidents.log_incident(ws, f"r{i}", incidents.EVENT_COLLISION,
                               f"line {i}")
    block = incidents.prompt_block(ws)
    assert "Incident log" in block
    assert "line 24" in block  # newest visible
    assert "older line(s) not shown" in block


# ---------------------------------------------------------------- wiring


def test_collision_detector_names_both_runs(tmp_path):
    """AC1: two concurrent runs whose change sets overlap -> one incident
    line naming both run ids and the file, worded 'possible collision'."""
    from backend.agent import file_changes, loop

    ws = str(tmp_path)
    loop._live_run_files.clear()
    try:
        # Run 101 "finished" first with one touched file.
        loop._live_run_files[101] = (ws, {"src/a.py"})
        before = file_changes.WorkspaceSnapshot(
            workspace=ws, files={"src/a.py": b"old\n"}, head_sha=None)
        after = file_changes.WorkspaceSnapshot(
            workspace=ws, files={"src/a.py": b"new\n"}, head_sha=None)

        async def _fake_snapshot(workspace):
            return after

        orig = file_changes.snapshot_workspace
        file_changes.snapshot_workspace = _fake_snapshot
        try:
            asyncio.run(loop._emit_file_changes(102, ws, before))
        finally:
            file_changes.snapshot_workspace = orig
        path = incidents.log_path(ws)
        assert path.exists()
        text = path.read_text(encoding="utf-8")
        assert "possible collision" in text
        assert "conv-102" in text
        assert "conv-101" in text
        assert "src/a.py" in text
        assert incidents.incident_line_re().match(text.strip())
    finally:
        loop._live_run_files.clear()


def test_collision_ignores_other_workspaces(tmp_path):
    """The memo is scoped per workspace: same relative path in a different
    workspace is NOT a collision."""
    from backend.agent import file_changes, loop

    ws_a, ws_b = str(tmp_path / "a"), str(tmp_path / "b")
    loop._live_run_files.clear()
    try:
        loop._live_run_files[101] = (ws_a, {"src/a.py"})
        before = file_changes.WorkspaceSnapshot(
            workspace=ws_b, files={"src/a.py": b"old\n"}, head_sha=None)
        after = file_changes.WorkspaceSnapshot(
            workspace=ws_b, files={"src/a.py": b"new\n"}, head_sha=None)

        async def _fake_snapshot(workspace):
            return after

        orig = file_changes.snapshot_workspace
        file_changes.snapshot_workspace = _fake_snapshot
        try:
            asyncio.run(loop._emit_file_changes(102, ws_b, before))
        finally:
            file_changes.snapshot_workspace = orig
        assert not incidents.log_path(ws_b).exists()
    finally:
        loop._live_run_files.clear()


def test_access_denial_logs_one_line(tmp_path):
    """AC2: an ask-mode denial writes one incident line and the caller
    gets its denial result unchanged (the run is unaffected)."""
    from backend.agent import loop

    ws = str(tmp_path)

    async def _fake_wait_answer(conversation_id, call_id, cancel_ev,
                                args=None, kind=None, tool=None):
        fut = asyncio.get_event_loop().create_future()
        fut.set_result("deny")
        return fut

    orig = loop._wait_answer
    loop._wait_answer = _fake_wait_answer
    try:
        result = asyncio.run(loop.run_gate(
            "write_file", {"path": "secret-args.py"}, "call-1", 501,
            asyncio.Event(), mode="ask", workspace=ws,
        ))
    finally:
        loop._wait_answer = orig
    assert result == {"error": "user denied the write_file tool call"}
    text = incidents.log_path(ws).read_text(encoding="utf-8")
    assert "access-denial" in text
    assert "write_file" in text
    # Metadata only: the call's args never ride the line.
    assert "secret-args.py" not in text


def test_git_refusal_logs_one_line(tmp_path):
    """The git-refusal call site: a refused checkout writes one line with
    git's own first line, and the tool result is unchanged."""
    import subprocess

    from backend.agent import tools as tools_mod

    ws = tmp_path
    subprocess.run(["git", "init", "-b", "main", str(ws)],
                   check=True, capture_output=True)
    # Commit on main, branch off, then make the file DIRTY with content
    # the checkout would clobber: git refuses to overwrite uncommitted
    # work when switching to a branch where the file differs.
    (ws / "dirty.txt").write_text("committed version" + chr(10), encoding="utf-8")
    subprocess.run(["git", "-C", str(ws), "add", "dirty.txt"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-m", "c1"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "branch", "other"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "-c", "user.name=t",
                    "-c", "user.email=t@t", "checkout", "other"],
                   check=True, capture_output=True)
    (ws / "dirty.txt").write_text("committed version on other" + chr(10),
                                  encoding="utf-8")
    subprocess.run(["git", "-C", str(ws), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-am", "c2"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "checkout", "main"],
                   check=True, capture_output=True)
    # Now dirty main's copy so switching back to other would clobber it.
    (ws / "dirty.txt").write_text("dirty local edit" + chr(10), encoding="utf-8")
    result = asyncio.run(tools_mod.branch_select(
        workspace=str(ws), branch="other", create=False,
        conversation_id=9,
    ))
    assert result.get("ok") is False
    text = incidents.log_path(str(ws)).read_text(encoding="utf-8")
    assert "git-refusal" in text
    assert "other" in text


def test_fire_failed_settle_logs_agent_and_status(tmp_path):
    """AC3: a scheduled fire that settles error after retries logs one
    line naming the agent id and the settle status."""
    from backend.agent import scheduler

    ws = str(tmp_path)

    async def _stub_run(*args, **kwargs):
        # Yield one fatal error event: the run failed in-band.
        yield '{"type": "error", "message": "model exploded", "fatal": true}'

    async def _fake_patch(agent_id, **fields):
        return None

    async def _fake_ensure(aid, run_token=None, _now=None):
        return None

    async def _fake_meta(conv_id):
        return {"workspace": ws}

    orig = (scheduler._patch, scheduler._ensure_future_slot,
            scheduler.get_conversation_meta)
    scheduler._patch = _fake_patch
    scheduler._ensure_future_slot = _fake_ensure
    scheduler.get_conversation_meta = _fake_meta
    scheduler._retry_state.clear()
    # Stub the run itself: the settle path imports run_agent from loop.
    from backend.agent import loop as loop_mod

    orig_run = loop_mod.run_agent
    loop_mod.run_agent = _stub_run
    try:
        asyncio.run(scheduler._run_and_settle(
            "agent-x", 77, "prompt", ws, "", "",
        ))
    finally:
        (scheduler._patch, scheduler._ensure_future_slot,
         scheduler.get_conversation_meta) = orig
        loop_mod.run_agent = orig_run
        scheduler._retry_state.clear()
    text = incidents.log_path(ws).read_text(encoding="utf-8")
    assert "fire-failed" in text
    assert "agent-x" in text
    assert "error" in text
    # Metadata only: the error payload never rides the line.
    assert "model exploded" not in text


def test_verify_mismatch_wired_in_slotcache():
    """The verify-mismatch call site exists at the #1349 empty-reread
    site (the one post-write verification read that exists today)."""
    import inspect

    from backend.agent import slotcache

    src = inspect.getsource(slotcache)
    assert "EVENT_VERIFY_MISMATCH" in src
    assert "verify-mismatch" in incidents.EVENT_VERIFY_MISMATCH


# ------------------------------------------------- #1444 review-round tests


def test_symlinked_dir_escape_is_rejected(tmp_path):
    """#1444 review (Major): a symlinked `.yaah` pointing outside the
    workspace is rejected before any I/O - the writer never appends to
    the outside file, the reader shows nothing."""
    import os

    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    target = outside / "secret.log"
    target.write_text("do not read" + chr(10), encoding="utf-8")
    try:
        os.symlink(str(outside), str(ws / ".yaah"))
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")

    # Writer: the incident is lost (swallowed), the outside file untouched.
    incidents.log_incident(str(ws), "run-1", incidents.EVENT_GIT_REFUSAL,
                           "should not land")
    assert target.read_text(encoding="utf-8") == "do not read" + chr(10)
    # Reader: nothing shown - an outside file's content never reaches the
    # model through the prompt block.
    assert incidents.prompt_block(str(ws)) == ""


def test_unreadable_count_blocks_the_append(tmp_path, monkeypatch):
    """#1444 review: a line count that cannot be read is NOT an empty
    log - the append is blocked instead of bypassing the cap."""
    ws = str(tmp_path / "ws")
    path = incidents.log_path(ws)
    path.parent.mkdir(parents=True)
    path.write_text("x" + chr(10) * 5, encoding="utf-8")

    monkeypatch.setattr(incidents, "_count_lines",
                        lambda p: (_ for _ in ()).throw(OSError("boom")))
    incidents.log_incident(ws, "run-1", incidents.EVENT_GIT_REFUSAL,
                           "count unreadable")
    # The original content is untouched: no appended line.
    assert path.read_text(encoding="utf-8") == "x" + chr(10) * 5


def test_memo_does_not_suppress_after_deletion(tmp_path):
    """#1444 review: after the log-full memo is set, deleting the file
    restores appending - the deletion check runs BEFORE the memo return."""
    ws = str(tmp_path / "ws")
    path = incidents.log_path(ws)
    path.parent.mkdir(parents=True)
    # Fill to the cap so the next append writes log-full and sets the memo.
    lines = "".join(
        f"2026-12-28T00:00:00Z | run-1 | git-refusal | line {i}" + chr(10)
        for i in range(incidents.MAX_LINES))
    path.write_text(lines, encoding="utf-8")
    incidents.log_incident(ws, "run-1", incidents.EVENT_GIT_REFUSAL,
                           "trigger log-full")
    assert incidents._FULL_MEMO.get(str(path)) is True
    # A human deletes the file.
    path.unlink()
    # The next incident recreates and appends (the memo was cleared).
    incidents.log_incident(ws, "run-2", incidents.EVENT_COLLISION,
                           "after deletion")
    assert path.exists()
    assert "collision" in path.read_text(encoding="utf-8")


def test_default_workspace_honors_the_test_redirect(tmp_path, monkeypatch):
    """#1444 review: YAAH_INCIDENTS_DIR redirects the Default
    pseudo-workspace's log (the conftest isolation) - a workspace-less
    append never touches the real home."""
    monkeypatch.setenv("YAAH_INCIDENTS_DIR", str(tmp_path / "inc"))
    incidents.log_incident("", "run-1", incidents.EVENT_GIT_REFUSAL,
                           "redirected")
    assert (tmp_path / "inc" / ".yaah" / "incidents.log").exists()
    # An EXPLICIT workspace is unaffected by the redirect.
    ws = str(tmp_path / "explicit")
    incidents.log_incident(ws, "run-1", incidents.EVENT_GIT_REFUSAL, "x")
    assert incidents.log_path(ws).is_file()


def test_git_refusal_line_carries_no_raw_output(tmp_path):
    """#1444 review (Major): the incident line carries metadata only -
    a fixed refusal message plus the exit status. The merged git output
    (which a filter could fill with file content) never lands in the log.
    """
    from backend.agent import tools as tools_mod

    import subprocess

    ws = tmp_path / "ws"
    ws.mkdir()
    # A real repo; `other` carries a DIFFERENT committed version and the
    # working tree is dirty -- the checkout is refused by git with its
    # own error text on stderr (the raw-output case the finding probes).
    subprocess.run(["git", "init", "-b", "main", str(ws)],
                   check=True, capture_output=True)
    (ws / "f.txt").write_text("v1" + chr(10), encoding="utf-8")
    subprocess.run(["git", "-C", str(ws), "add", "f.txt"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-m", "c1"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "-c", "user.name=t",
                    "-c", "user.email=t@t", "checkout", "-b", "other"],
                   check=True, capture_output=True)
    (ws / "f.txt").write_text("other version" + chr(10), encoding="utf-8")
    subprocess.run(["git", "-C", str(ws), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-am", "c2"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "checkout", "main"],
                   check=True, capture_output=True)
    (ws / "f.txt").write_text("dirty local edit" + chr(10), encoding="utf-8")
    result = asyncio.run(tools_mod.branch_select(
        workspace=str(ws), branch="other", create=False, conversation_id=9))
    assert result.get("ok") is False
    text = incidents.log_path(str(ws)).read_text(encoding="utf-8")
    assert "git-refusal" in text
    # The line is metadata: it names the branch and the exit status, and
    # never carries git's raw words ("is not a git command" etc.).
    assert "other" in text
    assert "would be overwritten" not in text
    assert "(exit " in text
