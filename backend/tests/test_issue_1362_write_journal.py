"""#1362: the write journal - witness ledger of tool file writes.

Covers the issue's acceptance criteria: journal records per write,
the witness rule (different conversation + lookback window +
uncommitted changes), the silence rules, the marker's live-writer
signal, retention sweep, the shell-changes limit, and journal-failure
degradation.
"""

import asyncio
import hashlib
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.agent import journal as journal_mod
from backend.agent import tools as tools_mod
from backend.db.database import create_conversation, open_db
from backend.tests.gitutil import run_git


@pytest.fixture(autouse=True)
def _clean_journal_memo():
    """The live-writer memo is process-local state; every test starts
    with an empty memo so marker assertions are deterministic."""
    journal_mod.reset_live_writers()
    yield
    journal_mod.reset_live_writers()


async def _journal_rows(workspace: str, path: str) -> list[dict]:
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM write_journal WHERE workspace = ? AND path = ?",
            (str(Path(workspace).resolve()), path),
        )
        return [dict(r) for r in await cur.fetchall()]


async def _two_conversations() -> tuple[int, int]:
    a = await create_conversation(title="alpha sweep")
    b = await create_conversation(title="beta sweep")
    return int(a), int(b)


def _repo(tmp_path) -> str:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    run_git(repo, "config", "user.email", "t@t")
    run_git(repo, "config", "user.name", "t")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "baseline")
    return str(repo)


# ---- AC1: two conversations, two journal entries with correct ids/hashes


@pytest.mark.asyncio
async def test_two_writers_journal_two_entries(tmp_path):
    ws = str(tmp_path)
    (tmp_path / "f.txt").write_text("first\n", encoding="utf-8")
    cid_a, cid_b = await _two_conversations()

    r1 = await tools_mod.write_file(ws, "f.txt", "second\n", conversation_id=cid_a)
    assert "error" not in r1
    r2 = await tools_mod.edit_file(ws, "f.txt", "second", "third", conversation_id=cid_b)
    assert "error" not in r2

    rows = await _journal_rows(ws, "f.txt")
    assert len(rows) == 2
    kinds = {r["kind"] for r in rows}
    assert kinds == {"write", "edit"}
    writers = {r["conversation_id"] for r in rows}
    assert writers == {cid_a, cid_b}
    # Post-write hashes: the newest entry hashes the file as it stands.
    # write_text translates \n to the platform newline (CRLF on Windows),
    # so the expected hash is over the platform-normalized bytes.
    newest = max(rows, key=lambda r: r["id"])
    expected = hashlib.sha256(
        (tmp_path / "f.txt").read_bytes()
    ).hexdigest()
    assert newest["content_hash"] == expected
    assert (tmp_path / "f.txt").read_text(encoding="utf-8") == "third\n"


# ---- AC2: the witness rule fires only when all three conditions hold


@pytest.mark.asyncio
async def test_witness_fires_for_different_conversation_with_uncommitted(tmp_path):
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()

    # A writes (uncommitted change present in a git repo).
    await tools_mod.write_file(ws, "w.txt", "A content\n", conversation_id=cid_a)
    # B writes the same file: different conversation, inside the window,
    # uncommitted changes present -> witness line names A's title.
    r = await tools_mod.write_file(ws, "w.txt", "B content\n", conversation_id=cid_b)
    assert "witness" in r
    assert "alpha sweep" in r["witness"]
    assert "uncommitted changes present" in r["witness"]


@pytest.mark.asyncio
async def test_witness_silent_for_same_conversation(tmp_path):
    ws = _repo(tmp_path)
    cid_a, _cid_b = await _two_conversations()
    await tools_mod.write_file(ws, "w.txt", "one\n", conversation_id=cid_a)
    r = await tools_mod.write_file(ws, "w.txt", "two\n", conversation_id=cid_a)
    assert "witness" not in r


@pytest.mark.asyncio
async def test_witness_silent_on_committed_file(tmp_path):
    # The uncommitted check answers about the file's state BEFORE this
    # write lands: the prior writer committed their work, so there is
    # nothing uncommitted to witness against. (The check runs after the
    # write - no await may separate validation from mutation - but the
    # journal row it consults is still the prior writer's, and the
    # hash-match silence settles the identical-content case.)
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    await tools_mod.write_file(ws, "w.txt", "A\n", conversation_id=cid_a)
    run_git(ws, "add", "-A")
    run_git(ws, "commit", "-q", "-m", "checkpoint")
    # The pre-write state is clean: the check answers False about it.
    assert await journal_mod._has_uncommitted_changes(ws, "w.txt") is False
    r = await tools_mod.write_file(ws, "w.txt", "A\n", conversation_id=cid_b)
    assert "witness" not in r


@pytest.mark.asyncio
async def test_witness_silent_outside_lookback_window(tmp_path):
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    await tools_mod.write_file(ws, "w.txt", "A\n", conversation_id=cid_a)
    # Age the entry past the window.
    old = (
        datetime.now(timezone.utc)
        - timedelta(minutes=journal_mod.LOOKBACK_MINUTES + 5)
    ).strftime("%Y-%m-%d %H:%M:%S")
    async with open_db() as db:
        await db.execute(
            "UPDATE write_journal SET written_at = ?", (old,)
        )
        await db.commit()
    r = await tools_mod.write_file(ws, "w.txt", "B\n", conversation_id=cid_b)
    assert "witness" not in r


@pytest.mark.asyncio
async def test_witness_silent_when_file_unchanged_since_entry(tmp_path):
    # Hash-match silence: the file still carries exactly what the prior
    # writer left - nothing new landed on top of their story.
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    await tools_mod.write_file(ws, "w.txt", "A\n", conversation_id=cid_a)
    r = await tools_mod.write_file(ws, "w.txt", "A\n", conversation_id=cid_b)
    assert "witness" not in r


# ---- review round: resolved-path, literal pathspec, NULL-writer silence

@pytest.mark.asyncio
async def test_witness_fires_for_parent_segment_path(tmp_path):
    # Review round: begin_witness must resolve the caller's path ONCE -
    # a ".." segment would otherwise key a different journal row than
    # the executor's resolved write, and the witness would miss.
    ws = _repo(tmp_path)
    (tmp_path / "repo" / "sub").mkdir()
    cid_a, cid_b = await _two_conversations()

    r1 = await tools_mod.write_file(ws, "sub/w.txt", "A\n", conversation_id=cid_a)
    assert "error" not in r1
    # B writes the SAME file via a parent-segment path from sub/:
    r2 = await tools_mod.write_file(ws, "sub/../sub/w.txt", "B\n", conversation_id=cid_b)
    assert "error" not in r2
    assert "witness" in r2
    assert "alpha sweep" in r2["witness"]
    # One journal row only: the key is the resolved path.
    rows = await _journal_rows(ws, "sub/w.txt")
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_uncommitted_check_is_literal_pathspec(tmp_path):
    # Review round: git's pathspec must be literal - the uncommitted
    # answer for a journal key named "[id].txt" must not pick up an
    # unrelated dirty "i.txt" (the glob would match it).
    ws = _repo(tmp_path)
    (tmp_path / "repo" / "i.txt").write_text("dirty\n", encoding="utf-8")
    assert await journal_mod._has_uncommitted_changes(ws, "[id].txt") is False
    assert await journal_mod._has_uncommitted_changes(ws, "i.txt") is True


@pytest.mark.asyncio
async def test_null_writer_row_never_witnesses(tmp_path):
    # Review round: a record_write with conversation_id None (a direct
    # call outside any run) journals with a NULL writer and must never
    # witness for anyone - "an unnamed writer" is not a different
    # conversation.
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    await journal_mod.record_write(ws, None, "w.txt", "write", tmp_path / "repo" / "w.txt")
    (tmp_path / "repo" / "w.txt").write_text("direct\n", encoding="utf-8")
    r = await tools_mod.write_file(ws, "w.txt", "B\n", conversation_id=cid_b)
    assert "witness" not in r


@pytest.mark.asyncio
async def test_null_current_writer_never_witnesses(tmp_path):
    # Review round: the guard must cover BOTH directions - a NULL
    # CURRENT writer (a direct call outside any run) is not a different
    # conversation, so it gets no witness line even when the prior row
    # carries a real conversation id.
    ws = _repo(tmp_path)
    cid_a, _cid_b = await _two_conversations()
    r1 = await tools_mod.write_file(ws, "w.txt", "A\n", conversation_id=cid_a)
    assert "error" not in r1
    (tmp_path / "repo" / "w.txt").write_text("stale\n", encoding="utf-8")
    r2 = await tools_mod.write_file(ws, "w.txt", "B\n", conversation_id=None)
    assert "error" not in r2
    assert "witness" not in r2


# ---- AC3: the marker's live-writer signal


def test_live_writer_memo_tracks_writes(tmp_path):
    ws = str(tmp_path)
    (tmp_path / "f.txt").write_text("x\n", encoding="utf-8")
    asyncio.get_event_loop().run_until_complete(
        tools_mod.write_file(ws, "f.txt", "y\n", conversation_id=42)
    )
    hits = journal_mod.live_writer_conversations(ws, {"f.txt"})
    assert hits == {42}
    journal_mod.discard_live_writer(42)
    assert journal_mod.live_writer_conversations(ws, {"f.txt"}) == set()


# ---- AC4: a missing/corrupt journal changes no write behavior


@pytest.mark.asyncio
async def test_journal_table_missing_writes_proceed(monkeypatch, tmp_path):
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    await tools_mod.write_file(ws, "w.txt", "A\n", conversation_id=cid_a)

    async def _boom(*a, **k):
        raise OSError("journal table gone")

    monkeypatch.setattr(journal_mod, "last_writer", _boom)
    monkeypatch.setattr(journal_mod, "record_write", _boom)
    r = await tools_mod.write_file(ws, "w.txt", "B\n", conversation_id=cid_b)
    assert "error" not in r
    assert (tmp_path / "repo" / "w.txt").read_text(encoding="utf-8") == "B\n"


# ---- AC5: the retention sweep removes old entries only


@pytest.mark.asyncio
async def test_retention_sweep_removes_old_entries_only():
    ws = str(Path(".").resolve())
    old = (
        datetime.now(timezone.utc)
        - timedelta(days=journal_mod.RETENTION_DAYS + 1)
    ).strftime("%Y-%m-%d %H:%M:%S")
    async with open_db() as db:
        await db.execute(
            "INSERT INTO write_journal"
            " (workspace, path, conversation_id, written_at,"
            "  content_hash, kind) VALUES (?, ?, ?, ?, ?, ?)",
            (ws, "old.txt", None, old, "", "write"),
        )
        await db.commit()
    swept = await journal_mod.sweep_retention()
    assert swept >= 1
    async with open_db() as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM write_journal"
            " WHERE workspace = ? AND path = ?",
            (ws, "old.txt"),
        )
        row = await cur.fetchone()
        assert row[0] == 0


# ---- AC6: shell-made changes are not journaled


@pytest.mark.asyncio
async def test_shell_made_changes_are_not_journaled(tmp_path):
    ws = _repo(tmp_path)
    proc = await asyncio.create_subprocess_shell(
        f'echo "shell made" > made.txt',
        cwd=ws,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    assert (tmp_path / "repo" / "made.txt").exists()
    assert await _journal_rows(ws, "made.txt") == []


# ---- AC7: a journal write failure never fails the tool write


@pytest.mark.asyncio
async def test_journal_append_failure_keeps_write(monkeypatch, tmp_path):
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()

    real_record = journal_mod.record_write
    calls = {"n": 0}

    async def _flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk gone")
        return await real_record(*a, **k)

    monkeypatch.setattr(journal_mod, "record_write", _flaky)
    r = await tools_mod.write_file(ws, "w.txt", "content\n", conversation_id=cid_b)
    assert "error" not in r
    assert (tmp_path / "repo" / "w.txt").read_text(encoding="utf-8") == "content\n"


# ---- lifecycle: delete journals, move journals both endpoints


@pytest.mark.asyncio
async def test_delete_and_move_journal_records(tmp_path):
    ws = _repo(tmp_path)
    (tmp_path / "repo" / "gone.txt").write_text("bye\n", encoding="utf-8")
    run_git(ws, "add", "-A")
    run_git(ws, "commit", "-q", "-m", "add gone")
    cid, = (await _two_conversations())[:1]

    r = await tools_mod.delete_file(ws, "gone.txt", conversation_id=cid)
    assert "error" not in r
    rows = await _journal_rows(ws, "gone.txt")
    assert rows and rows[-1]["kind"] == "delete"

    r = await tools_mod.move_file(ws, "seed.txt", "moved.txt", conversation_id=cid)
    assert "error" not in r
    src_rows = await _journal_rows(ws, "seed.txt")
    dst_rows = await _journal_rows(ws, "moved.txt")
    assert src_rows and src_rows[-1]["kind"] == "move"
    assert dst_rows and dst_rows[-1]["kind"] == "move"


# ---- the dispatch funnel injects the conversation id (no forging)


@pytest.mark.asyncio
async def test_funnel_injects_conversation_id(tmp_path):
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    r = await tools_mod.execute_tool(
        "write_file", {"path": "f.txt", "content": "via funnel\n"},
        ws, conversation_id=cid_a,
    )
    assert "error" not in r
    rows = await _journal_rows(ws, "f.txt")
    assert rows and rows[-1]["conversation_id"] == cid_a

# ---- review round: the remote-exec marker keeps host journals clean


@pytest.mark.asyncio
async def test_no_journal_marker_skips_host_journal(tmp_path):
    # Review round: api_remote_exec strips conversation_id and dispatches
    # straight to the executors - without the explicit marker the host's
    # journal would fill with NULL-writer rows for peer writes, against
    # the stated remote-write exclusion.
    ws = _repo(tmp_path)
    r = await tools_mod.write_file(
        ws, "remote.txt", "peer content\n",
        conversation_id=None, _no_journal=True,
    )
    assert "error" not in r
    assert await _journal_rows(ws, "remote.txt") == []
    assert (tmp_path / "repo" / "remote.txt").read_text(encoding="utf-8") == "peer content\n"


@pytest.mark.asyncio
async def test_no_journal_marker_on_delete_and_move(tmp_path):
    ws = _repo(tmp_path)
    (tmp_path / "repo" / "gone.txt").write_text("bye\n", encoding="utf-8")
    run_git(ws, "add", "-A")
    run_git(ws, "commit", "-q", "-m", "add gone")
    r = await tools_mod.delete_file(
        ws, "gone.txt", conversation_id=None, _no_journal=True)
    assert "error" not in r
    assert await _journal_rows(ws, "gone.txt") == []
    r = await tools_mod.move_file(
        ws, "seed.txt", "moved.txt",
        conversation_id=None, _no_journal=True)
    assert "error" not in r
    assert await _journal_rows(ws, "moved.txt") == []
    assert await _journal_rows(ws, "seed.txt") == []


@pytest.mark.asyncio
async def test_delete_witnesses_the_removed_path(tmp_path):
    # Review round: the deletion erases the prior writer's journal row -
    # their witness line rides the delete's result.
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    await tools_mod.write_file(ws, "gone.txt", "A\n", conversation_id=cid_a)
    r = await tools_mod.delete_file(ws, "gone.txt", conversation_id=cid_b)
    assert "error" not in r
    assert "witness" in r
    assert "alpha sweep" in r["witness"]


# ---- review round: no await may sit between validation and the
# ---- mutation. Each test gates ONE journal interaction (a witness
# ---- check or a settle) so a concurrent call lands its row + write
# ---- inside the held window; the gate then releases and the ordering
# ---- the executor must keep is proven by what survives.

def _hold_begin(monkeypatch, hold_cids):
    """Gate journal_mod.begin_witness on an Event the test controls.

    Only the conversations in hold_cids are gated; every other call
    passes straight through. A concurrency probe needs BOTH tasks in
    flight at once: the gated task holds its witness check while the
    ungated task's full write + journal record lands, then the gate
    releases. Gating BOTH would deadlock the probe on itself - the
    second task's own witness check is part of its executor."""
    gate = asyncio.Event()
    real = journal_mod.begin_witness

    async def slow(ws, cid, path):
        if cid not in hold_cids:
            return await real(ws, cid, path)
        await gate.wait()
        return await real(ws, cid, path)

    monkeypatch.setattr(journal_mod, "begin_witness", slow)
    return gate

def _hold_settle(monkeypatch, hold_cids):
    """Gate journal_mod.settle_witness - the FIRST await a task hits
    AFTER its mutation lands. A task parked here has already written
    its file and appended its journal row: a probe's concurrent writer
    sees real state while the parked task holds."""
    gate = asyncio.Event()
    real = journal_mod.settle_witness

    async def slow(pending, workspace):
        if pending is None:
            return None
        await gate.wait()
        return await real(pending, workspace)

    monkeypatch.setattr(journal_mod, "settle_witness", slow)
    return gate


@pytest.mark.asyncio
async def test_edit_survives_concurrent_write_during_witness_check(
        monkeypatch, tmp_path):
    # The bot's probe: edit A reads the a-line/b-line content, B lands
    # a change, A writes back. The witness check now leads: A holds
    # inside it, B's full write + record lands, then A's read runs
    # AFTER the release - A's snapshot is B's content, so both edits
    # survive (the old shape wrote A's stale read back over B).
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    (Path(ws) / "a.txt").write_text("a=0\nb=0\n", encoding="utf-8")
    run_git(ws, "add", "-A")
    run_git(ws, "commit", "-q", "-m", "a seed")

    gate = _hold_begin(monkeypatch, {cid_a})
    task_a = asyncio.create_task(tools_mod.edit_file(
        ws, "a.txt", "a=0", "a=1", conversation_id=cid_a))
    await asyncio.sleep(0.05)  # A reaches the held check
    r_b = await tools_mod.write_file(ws, "a.txt", "a=0\nb=1\n",
                                     conversation_id=cid_b)
    assert "error" not in r_b
    gate.set()
    r_a = await task_a
    assert "error" not in r_a
    assert (Path(ws) / "a.txt").read_text(encoding="utf-8") == "a=1\nb=1\n"


@pytest.mark.asyncio
async def test_create_refuses_when_concurrent_create_lands_in_window(
        monkeypatch, tmp_path):
    # The bot's paired-create probe: A's exists() check must run AFTER
    # the witness await. A parks INSIDE its witness check (gated); B's
    # create is fully ungated and lands its write while A holds; on
    # release A's check sees B's file and refuses - B's content
    # survives (the old shape checked exists() before the await, so
    # the second create overwrote the first).
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    gate = _hold_begin(monkeypatch, {cid_a})
    task_a = asyncio.create_task(tools_mod.create_file(
        ws, "new.txt", "A\n", conversation_id=cid_a))
    await asyncio.sleep(0.05)  # A parks at its witness check
    r_b = await tools_mod.create_file(
        ws, "new.txt", "B\n", conversation_id=cid_b)
    assert "error" not in r_b
    assert (Path(ws) / "new.txt").read_text(encoding="utf-8") == "B\n"
    gate.set()
    r_a = await task_a
    assert "already exists" in r_a.get("error", "")
    assert (Path(ws) / "new.txt").read_text(encoding="utf-8") == "B\n"


async def test_move_witness_check_leads_the_destination_check(
        monkeypatch, tmp_path):
    # The bot's ordering demand for move_file: the destination check
    # sits AFTER the witness awaits. A holds at the dst witness check;
    # B's write to dst lands inside the window; on release A's check
    # sees B's destination and refuses - the rename never overwrites
    # it (the old shape checked dst before the awaits).
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    (Path(ws) / "src.txt").write_text("S\n", encoding="utf-8")
    run_git(ws, "add", "-A")
    run_git(ws, "commit", "-q", "-m", "src seed")

    gate = _hold_begin(monkeypatch, {cid_a})
    task_a = asyncio.create_task(tools_mod.move_file(
        ws, "src.txt", "dst.txt", conversation_id=cid_a))
    await asyncio.sleep(0.05)  # A reaches the held dst check
    r_b = await tools_mod.write_file(ws, "dst.txt", "B\n",
                                     conversation_id=cid_b)
    assert "error" not in r_b
    gate.set()
    r_a = await task_a
    assert "Destination already exists" in r_a.get("error", "")
    assert (Path(ws) / "dst.txt").read_text(encoding="utf-8") == "B\n"
    assert (Path(ws) / "src.txt").exists()


@pytest.mark.asyncio
async def test_delete_survives_concurrent_write_during_witness_check(
        monkeypatch, tmp_path):
    # delete_file's witness check leads its existence check: A holds
    # inside the check, B's write to the file lands, then A's unlink
    # runs after the release - the file is gone, B's journal row
    # recorded, and no stale-window error escapes.
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    (Path(ws) / "gone.txt").write_text("G\n", encoding="utf-8")
    run_git(ws, "add", "-A")
    run_git(ws, "commit", "-q", "-m", "gone seed")

    gate = _hold_begin(monkeypatch, {cid_a})
    task_a = asyncio.create_task(tools_mod.delete_file(
        ws, "gone.txt", conversation_id=cid_a))
    await asyncio.sleep(0.05)
    r_b = await tools_mod.write_file(ws, "gone.txt", "B\n",
                                     conversation_id=cid_b)
    assert "error" not in r_b
    gate.set()
    r_a = await task_a
    assert "error" not in r_a
    assert r_a.get("deleted") is True
    assert not (Path(ws) / "gone.txt").exists()


@pytest.mark.asyncio
async def test_move_witnesses_both_endpoints(tmp_path):
    # Review round: a move checks BOTH endpoints - the source path's
    # prior writer is named when the source carries their uncommitted
    # work, and the destination's prior writer when dst already had a
    # row (dst must not exist for the move to proceed, so only the
    # source witness can fire on a fresh move).
    ws = _repo(tmp_path)
    cid_a, cid_b = await _two_conversations()
    await tools_mod.write_file(ws, "src.txt", "A\n", conversation_id=cid_a)
    r = await tools_mod.move_file(ws, "src.txt", "dst.txt", conversation_id=cid_b)
    assert "error" not in r
    assert "witness" in r
    assert "alpha sweep" in r["witness"]


# ---- review round: the journal hash never opens a non-regular file

@pytest.mark.skipif(os.name == "nt", reason="Windows cannot create FIFOs")
@pytest.mark.asyncio
async def test_move_of_a_fifo_hashes_without_blocking(tmp_path):
    # Review round (2026-12-31): _hash_file opened ANY non-symlink path
    # for reading. A FIFO with no writer blocks the open indefinitely,
    # so moving one could wedge the tool call inside the journal hash.
    # The regular-file guard must let the move complete: the FIFO row
    # hashes to the empty string (same semantics as _read_path).
    ws = _repo(tmp_path)
    fifo = tmp_path / "repo" / "pipe"
    os.mkfifo(fifo)
    # A hang fails the wait_for instead of blocking CI forever. The FIFO
    # needs no git commit first: the journal never reads git state, and
    # git refuses to commit a FIFO anyway (nothing to commit).
    r = await asyncio.wait_for(
        tools_mod.move_file(ws, "pipe", "moved-pipe", conversation_id=None),
        timeout=30,
    )
    assert "error" not in r
    assert fifo.exists() is False
    rows = await _journal_rows(ws, "moved-pipe")
    # A FIFO exists and its content is empty: it hashes to the SHA-256
    # of the empty bytes, NOT "" ("" is the missing-path sentinel).
    assert rows and rows[-1]["content_hash"] == hashlib.sha256(b"").hexdigest()


# ---- review round (2027-01-02): a symlink vanishing mid-hash must
# not escape _hash_file. The bot's owed demand: os.readlink() sat
# outside the OSError guard, so a link removed between is_symlink()
# and readlink() propagated out of _content_hash - the journal row
# never got inserted (record_write) and settle_witness dropped the
# line. _read_path catches exactly this; the journal must match.

@pytest.mark.skipif(os.name == "nt", reason="readlink race needs POSIX")
@pytest.mark.asyncio
async def test_symlink_vanishing_mid_hash_hashes_to_missing_sentinel(
    monkeypatch, tmp_path
):
    ws = _repo(tmp_path)
    link = tmp_path / "repo" / "dangling"
    link.symlink_to("nowhere")

    real_readlink = os.readlink

    def _vanishing_readlink(p):
        # The race, deterministically: the link is gone by the time
        # readlink() runs - and stays gone, so every later existence
        # check inside the hash sees the missing-path shape too.
        # p may be a str (os.path.realpath calls readlink with the
        # joined string path, not a Path), so unlink via os.
        os.unlink(p)
        return real_readlink(p)

    # The hash itself: a vanished link is the missing-path sentinel,
    # never a raised OSError escaping the worker thread. The race is
    # armed around THIS call only - the direct _hash_file shape.
    monkeypatch.setattr(os, "readlink", _vanishing_readlink)
    assert journal_mod._hash_file(link) == ""
    monkeypatch.undo()

    # The caller shape record_write rides: re-create the link and pass
    # the absolute link path directly - link.resolve() would itself
    # call the patched readlink (pathlib -> os.path.realpath passes a
    # str), unlinking the link inside the argument evaluation. With
    # the raw path, record_write's own _content_hash hits the race.
    # The row must still be inserted with the "" sentinel -
    # record_write never raises, and the journal key is the resolved
    # workspace path (tmp_path is symlink-free on the runner).
    link.symlink_to("nowhere")
    monkeypatch.setattr(os, "readlink", _vanishing_readlink)
    await journal_mod.record_write(
        ws, None, "dangling", "write", link.absolute()
    )
    rows = await _journal_rows(ws, "dangling")
    assert rows and rows[-1]["content_hash"] == ""
    monkeypatch.undo()

    # And the race is really gone: with readlink restored and the link
    # absent, the plain hash path returns "" too (is_symlink False,
    # not a file, not exists).
    assert journal_mod._hash_file(link) == ""
