"""#1362: the write journal - a witness ledger of tool file writes.

Every successful tool write (write_file / edit_file / create_file /
move_file / delete_file) appends one record to the write_journal table:
the path, the writing conversation, the timestamp, and a hash of the
content AFTER the write. Before a write lands, the path's last entry is
consulted: when a DIFFERENT conversation wrote it recently (the lookback
window) and the file still carries uncommitted changes, the writer gets
one witness line inside its own tool result. Nothing is ever refused,
locked, or blocked - the journal is a witness, not a warden (ADR-0017).

Honest limits, stated in the issue and here: shell-made changes are NOT
journaled, no content is stored (hashes only), and there is no journal
for reads. A journal write failure degrades the witness layer to
nothing - the tool write itself always proceeds.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from backend.db.database import get_conversation_meta, open_db

log = logging.getLogger("yaah.journal")

# The witness window: a prior write by another conversation counts only
# when it happened inside this many minutes. 30 is the issue's stated
# default (Open question 1 kept the default - no owner ruling against).
LOOKBACK_MINUTES = 30

# Retention window (SETTLED 2026-12-29, issue Open question 5): the
# journal stores hashes only, so 14 days is right. The sweep rides the
# boot maintenance pass; a fresh entry is never swept (the delete is
# bounded by written_at).
RETENTION_DAYS = 14

# The tools whose successful execution appends a journal record.
JOURNAL_TOOLS = frozenset(
    {"write_file", "edit_file", "create_file", "move_file", "delete_file"}
)

# Per-run memo of live writers: conversation id -> the set of workspace
# paths it has written THIS process lifetime, refreshed on every
# journal append. The transcript marker needs "the other writer's run
# is still in flight" and the memo is the cheapest in-process answer -
# the same shape as loop.py's _live_run_files memo that #1354's collision
# detector rides. Process-local by design: a dead writer's marker is
# absent, which is exactly the designed dead-writer experience (the
# witness line still names it).
_live_writers: dict[int, set[str]] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _sha256_bytes(data: bytes | None) -> str:
    if data is None:
        return ""
    return hashlib.sha256(data).hexdigest()


# SHA-256 of the empty byte string. A non-regular path (FIFO, socket,
# device) hashes to THIS - never to "" - because "" is the sentinel for
# "no content hashed" that _sha256_bytes(None) uses, and the journal
# consumer distinguishes the two (a missing path hashes to "", a FIFO to
# its e3b0c442... digest).
_EMPTY_CONTENT_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def _hash_file(path: Path) -> str:
    """Chunked content hash - the worker-thread half of _content_hash.

    Bounded buffers (1 MiB): a move_file on a large binary must not
    allocate the whole file in one bytes object, and the read itself
    must never run on the event loop. Missing-file behavior matches
    file_changes._read_path (a missing/unreadable path hashes to the
    empty string; a symlink hashes its link target).
    """
    import os

    if path.is_symlink():
        # The link itself can vanish between is_symlink() and
        # readlink() - the same "gone mid-check" race the open below
        # already guards. A vanished link is a missing path: the ""
        # sentinel, matching _read_path's caught OSError.
        try:
            return hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
        except OSError:
            return ""
    if not path.is_file():
        # The regular-file guard: a FIFO, socket or device opened for
        # reading blocks until a writer shows up - move_file accepts
        # FIFOs, so an unguarded open could wedge the tool call (and the
        # journal write riding it) indefinitely. A non-regular path is
        # NOT "missing": it exists and its content is empty, so it hashes
        # to the SHA-256 of the empty bytes - never "", which is the
        # sentinel _sha256_bytes(None) reserves for "no content hashed".
        if path.exists():
            return _EMPTY_CONTENT_SHA256
        return ""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


async def _content_hash(path: Path) -> str:
    """Post-write content hash, read+hash fully off the event loop.

    The WHOLE read+hash runs in a worker thread (asyncio.to_thread):
    a review round caught the earlier shape evaluating _read_path on
    the loop and only threading the hash - the whole-file read still
    blocked the loop. _hash_file keeps the read chunked and bounded.
    """
    return await asyncio.to_thread(_hash_file, path)


def _ws_root(workspace: str) -> Path:
    """The workspace root, resolved - the SAME resolution resolve_path
    uses (Windows 8.3 short paths vs long paths would otherwise make
    the journal key and git's pathspec miss each other)."""
    ws = (workspace or "").strip()
    if not ws or ws == ".":
        return Path.home().resolve()
    return Path(ws).resolve()


def _rel_key(workspace: str, abs_path: Path) -> str:
    """Workspace-relative posix path - the journal key.

    A resolved path outside the workspace keeps its native form so two
    workspaces never collide on one key.
    """
    try:
        return abs_path.resolve().relative_to(_ws_root(workspace)).as_posix()
    except ValueError:
        return abs_path.as_posix()


def _abs_path(workspace: str, rel: str) -> Path:
    p = Path(rel)
    if not p.is_absolute():
        p = _ws_root(workspace) / rel
    return p


async def record_write(
    workspace: str,
    conversation_id: int | None,
    rel_path: str,
    kind: str,
    abs_path: Path,
) -> None:
    """Append one journal record after a successful tool write.

    Never raises: a journal failure degrades the witness layer to
    nothing (issue acceptance criterion 7). conversation_id None (a
    direct test call outside any run) still journals with a NULL writer
    - the record exists, it just never witnesses.

    `abs_path` is the executor's resolved Path (resolve_path output);
    `rel_path` is the workspace-relative key the executor computed.
    """
    try:
        chash = await _content_hash(abs_path)
        async with open_db() as db:
            await db.execute(
                "INSERT INTO write_journal"
                " (workspace, path, conversation_id, written_at,"
                "  content_hash, kind)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    _ws_key(workspace),
                    rel_path,
                    int(conversation_id) if conversation_id is not None else None,
                    _now_iso(),
                    chash,
                    kind,
                ),
            )
            await db.commit()
        if conversation_id is not None:
            _live_writers.setdefault(int(conversation_id), set()).add(
                f"{_ws_key(workspace)}\u0000{rel_path}"
            )
    except Exception as e:  # noqa: BLE001
        log.debug("write journal append failed for %s: %s", rel_path, e)


async def last_writer(
    workspace: str, rel_path: str
) -> dict | None:
    """The journal's newest entry for a path, or None. Never raises."""
    try:
        ws_key = _ws_key(workspace)
        async with open_db() as db:
            cur = await db.execute(
                "SELECT id, workspace, path, conversation_id, written_at,"
                " content_hash, kind FROM write_journal"
                " WHERE workspace = ? AND path = ?"
                " ORDER BY written_at DESC, id DESC LIMIT 1",
                (ws_key, rel_path),
            )
            row = await cur.fetchone()
            return dict(row) if row else None
    except Exception:  # noqa: BLE001
        return None


async def _has_uncommitted_changes(
    workspace: str, rel_path: str, abs_path: Path | None = None
) -> bool:
    """Git's answer to 'does this path still carry uncommitted changes'.

    Best-effort: a non-repo workspace, a git failure, or a vanished path
    all answer False (no uncommitted changes to witness against).

    The pathspec is LITERAL (--literal-pathspecs): a journal key named
    '[id].txt' must not witness against an unrelated dirty 'i.txt' -
    git pathspecs glob by default, and `--` only separates options.
    `abs_path` (when the caller resolved it) is passed as an absolute
    pathspec so a key with a '..' segment or a non-repo-relative form
    still answers about the real file.
    """
    from backend.agent.file_changes import _run_git

    try:
        spec = (
            abs_path.resolve().as_posix()
            if abs_path is not None else rel_path
        )
        rc, out = await _run_git(
            str(_ws_root(workspace)), "--literal-pathspecs",
            "status", "--porcelain", "--", spec
        )
        if rc != 0:
            return False
        return bool(out.strip())
    except Exception:  # noqa: BLE001
        return False


def _within_lookback(written_at: str) -> bool:
    try:
        dt = datetime.strptime(written_at, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return False
    age = (datetime.now(timezone.utc) - dt).total_seconds()
    return 0 <= age <= LOOKBACK_MINUTES * 60


async def _writer_label(conversation_id: int | None) -> str:
    """The prior writer, named by conversation TITLE when available.

    The triage note settles this trade (Q2): a title is actionable - a
    model acting on "chat 481 touched this" needs to know which chat -
    and the leak is the owner's own chat titles on the owner's own
    machine. Falls back to the opaque id when the row is gone.
    """
    if conversation_id is None:
        return "an unnamed writer"
    try:
        meta = await get_conversation_meta(int(conversation_id))
        if meta and meta.get("title"):
            return str(meta["title"])
    except Exception:  # noqa: BLE001
        pass
    return f"conversation {conversation_id}"


async def begin_witness(
    workspace: str,
    conversation_id: int | None,
    path: str,
) -> dict | None:
    """The pre-write witness check. Returns a pending witness, or None.

    All three rules must hold (issue Mechanics): the last writer is a
    DIFFERENT conversation, that write is inside the lookback window,
    and the file carries uncommitted changes (git's answer about the
    state the prior writer left - checked BEFORE the new write lands).

    The hash-match silence rule is settled AFTER the write (see
    settle_witness): a write that lands content identical to the entry's
    hash changes nothing on top of the prior writer's state - silence,
    the common case.

    Delete entries never witness: the file is gone; a later write to
    the path is a create (its record carries the story through the
    empty->nonempty hash transition).

    Never raises - a degraded journal answers None and the write
    proceeds (issue acceptance criterion 7).
    """
    try:
        # Resolve ONCE and use this exact value for both the key and the
        # post-write settle: the journal rows are keyed by the RESOLVED
        # path, so a literal ".." segment in the caller's path would
        # otherwise miss the prior writer's entry.
        abs_p = (
            Path(path) if Path(path).is_absolute()
            else _ws_root(workspace) / path
        ).resolve()
        rel = _rel_key(workspace, abs_p)
        entry = await last_writer(workspace, rel)
        if entry is None:
            return None
        if (entry.get("kind") or "") == "delete":
            return None
        prior = entry.get("conversation_id")
        if prior is None:
            # A NULL-writer row (a direct call outside any run) has not
            # identified a different conversation - the record_write
            # contract says a NULL writer never witnesses.
            return None
        if conversation_id is None:
            # A NULL CURRENT writer (a direct call outside any run) is
            # not a different conversation either: a witness line is a
            # signal to a run, and a direct call has no run to signal.
            return None
        if prior == int(conversation_id):
            return None  # same conversation re-editing: always silent
        if not _within_lookback(str(entry.get("written_at") or "")):
            return None
        if not await _has_uncommitted_changes(workspace, rel, abs_p):
            return None
        who = await _writer_label(prior)
        line = (
            f"witness: conversation '{who}' wrote this file "
            f"{entry.get('written_at')} (uncommitted changes present). "
            "Your write applied on top."
        )
        return {
            "line": line,
            "rel": rel,
            "abs_path": abs_p,
            "entry_hash": str(entry.get("content_hash") or ""),
        }
    except Exception:  # noqa: BLE001
        return None


async def settle_witness(
    pending: dict | None, workspace: str
) -> str | None:
    """Post-write: the witness line stands unless the write landed
    content identical to the prior entry's hash (nothing new on top -
    the mechanics' hash-match silence). Never raises."""
    if not pending:
        return None
    try:
        entry_hash = pending.get("entry_hash") or ""
        if entry_hash:
            # The pending dict carries the resolved path from
            # begin_witness - re-deriving from the raw rel would miss
            # on the same ".." shapes the key already resolved.
            abs_p = pending.get("abs_path") or _abs_path(
                workspace, pending["rel"]
            )
            if await _content_hash(abs_p) == entry_hash:
                return None
        return pending["line"]
    except Exception:  # noqa: BLE001
        return None


def _ws_key(workspace: str) -> str:
    return str(_ws_root(workspace))


def live_writer_conversations(workspace: str, rel_paths: set[str]) -> set[int]:
    """Conversation ids that wrote any of these workspace-relative paths
    THIS process lifetime, scoped to this workspace - the transcript
    marker's live-writer signal. The caller filters out its own
    conversation id.
    """
    out: set[int] = set()
    keys = {f"{_ws_key(workspace)}\u0000{p}" for p in rel_paths}
    for cid, composites in _live_writers.items():
        if composites & keys:
            out.add(cid)
    return out


def discard_live_writer(conversation_id: int) -> None:
    """Drop a finished run's live-writer memo (the run-release point)."""
    _live_writers.pop(int(conversation_id), None)


def reset_live_writers() -> None:
    """Test seam: drop the process-local live-writer memo."""
    _live_writers.clear()


async def sweep_retention() -> int:
    """Remove entries older than the retention window; return the count.

    The boot maintenance pass calls this. Only old entries are ever
    deleted - a fresh entry can never be swept.
    """
    try:
        cutoff = (
            datetime.now(timezone.utc).timestamp() - RETENTION_DAYS * 86400
        )
        cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        async with open_db() as db:
            cur = await db.execute(
                "DELETE FROM write_journal WHERE written_at < ?", (cutoff_iso,)
            )
            await db.commit()
            return cur.rowcount or 0
    except Exception:  # noqa: BLE001
        return 0