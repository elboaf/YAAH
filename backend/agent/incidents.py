"""The incident log (#1354): one plain-text file, `.yaah/incidents.log`,
in the workspace root. The backend appends ONE line each time something
surprising happens inside a run - a possible concurrent-writer collision,
an access-mode denial, a git refusal, a verify-read mismatch, a scheduled
fire that settled error. The next agent that opens the workspace reads it
(via the prompt block below), so surprise knowledge lives in the tree, not
in one chat's transcript.

Design rules (the issue's spec):

- No daemon, no DB table, no event bus: the file IS the record.
- One append helper (`log_incident`) is the only code that knows the line
  format. Call sites never format lines themselves.
- Line format: `UTC-timestamp | run-id | EVENT_TYPE | one-sentence`.
  EVENT_TYPE is a short fixed token from the v1 set. Nothing else - no
  stacks, no payloads, no tool arguments, no file bodies.
- Capped at MAX_LINES lines: once the file holds MAX_LINES lines the writer
  appends exactly one final "log full" line and then never appends again
  (until the file is deleted or pruned by a human). No auto-prune.
- Fire-and-forget: every failure (disk full, permissions, a missing
  directory that will not create) is swallowed with at most a debug log.
  A run is never delayed or failed by the writer, by construction.
- The writer works in ANY workspace, including non-git ones (the
  out-of-the-box rule); `.yaah/` is created on first append.
- Off switch: config `incidents_log.enabled`, default ON. With the flag
  off the file is never created.

Known limit (owner ruling, #1444 review): the cap is enforced with a
PROCESS-level lock only. Two backend processes sharing one workspace
can both pass the count check and overshoot MAX_LINES by a few lines.
Accepted: the cap is a soft guard against unbounded growth, not a
security boundary; a cross-process lock is not worth platform-specific
code in a best-effort writer.

Reader ruling (#1444 review): the prompt surface is a per-turn TAIL
message (the objective/todo tail class), never part of the frozen
system-prompt head - fresh incidents must appear in every conversation,
including frozen ones, and the off switch must work live.
"""

from __future__ import annotations

import asyncio
import atexit
import collections
import logging
import queue
import re
import time
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

# Fixed v1 event set (issue #1354). The fire-failed token stays generic
# ("scheduler fire failed") so #1261's dead-letter design can land
# without rewording existing lines.
EVENT_COLLISION = "collision"
EVENT_VERIFY_MISMATCH = "verify-mismatch"
EVENT_GIT_REFUSAL = "git-refusal"
EVENT_ACCESS_DENIED = "access-denial"
EVENT_FIRE_FAILED = "fire-failed"
EVENT_LOG_FULL = "log-full"

MAX_LINES = 500

_DIR_NAME = ".yaah"
_FILE_NAME = "incidents.log"

# One process-level lock: appends are single short lines, but the cap
# check (count lines, then append) must not interleave two appends into a
# double "log full" line. At this volume a plain thread lock held across
# the short sync append is enough.
_thread_lock = threading.Lock()

# Process-level memo of "the file is already full" - avoids re-reading
# 500 lines on every suppressed append. Reset whenever the file is missing
# (a human deleted or pruned it).
_FULL_MEMO: dict[str, bool] = {}

# ---------------------------------------------------------------- #1445
# Bounded background writer.
#
# The file I/O behind an incident append (mkdir, the cap line count,
# the append) is sync and can block on slow storage. #1445's spec:
# a slow/blocking incident write must never delay the calling run or
# block the event loop. The submission below is nonblocking: the caller
# puts ONE tuple on a bounded queue and returns. One lazily-started
# daemon worker thread does the sync append. Overflow drops the
# incident with a debug log - the fire-and-forget contract holds even
# when the queue is full or the worker is wedged.
# ----------------------------------------------------------------

# Bounded on purpose: an unbounded queue would grow the process heap
# without limit under a wedged disk - the exact failure the writer must
# survive. 100 pending one-line incidents is far past any burst a run
# produces; anything past it is a storage failure in progress.
QUEUE_MAX = 100

_incident_queue: "queue.Queue[tuple | None]" | None = None
_incident_queue_lock = threading.Lock()
_worker: threading.Thread | None = None
# Set once the worker thread has drained the queue and exited (or when
# no worker was ever started): drain() must not spin on an empty queue.
_worker_idle = threading.Event()
_worker_idle.set()
_atexit_registered = False


def _get_queue() -> "queue.Queue":
    """The process queue, created on first use."""
    global _incident_queue
    if _incident_queue is None:
        with _incident_queue_lock:
            if _incident_queue is None:
                _incident_queue = queue.Queue(maxsize=QUEUE_MAX)
    return _incident_queue


def _worker_loop() -> None:
    """The single writer: take items, append, exit ONLY on the poison
    pill. Never raises (the append body swallows).

    Round 5 (CodeRabbit #1448 review): the old "exit when the queue is
    empty" retirement raced a producer - after the worker observed an
    empty queue, a submission could enqueue an item and call
    _ensure_worker() while the old worker was still exiting: startup
    saw the worker alive (not yet unregistered) and did nothing, then
    the worker cleared _worker without processing the new item - the
    incident sat queued until another submission or a drain started a
    worker, and shutdown never starts one, so it could be lost at exit.
    The worker now waits on q.get() until the poison pill: an idle
    worker blocks on the queue, so a submission always finds a live
    worker (or starts one - the queue is never orphaned)."""
    global _worker
    q = _get_queue()
    try:
        while True:
            item = q.get()
            if item is None:
                # Poison pill from _shutdown(): exit now.
                q.task_done()
                break
            workspace, run_id, event_type, message = item
            try:
                # Round 5 (CodeRabbit #1448 review): the SAME lock as
                # log_incident's sync surface - the cap check, the
                # append, and the memo update must stay serialized
                # across BOTH APIs. Without it, a worker append and a
                # sync append can both read a count of MAX_LINES and
                # write two "log full" markers.
                with _thread_lock:
                    _append_sync(workspace, run_id, event_type, message)
            except Exception:  # noqa: BLE001 - worker never dies
                log.debug("incidents worker append failed", exc_info=True)
            finally:
                q.task_done()
    finally:
        _worker_idle.set()
        with _incident_queue_lock:
            _worker = None


def _ensure_worker() -> None:
    """Start the worker thread on demand (daemon: a wedged writer must
    never hold the process open at exit - the atexit flush below is the
    bounded last chance)."""
    global _worker
    with _incident_queue_lock:
        if _worker is None or not _worker.is_alive():
            _worker_idle.clear()
            _worker = threading.Thread(
                target=_worker_loop, name="yaah-incidents-writer",
                daemon=True,
            )
            _worker.start()


def _register_atexit() -> None:
    global _atexit_registered
    if not _atexit_registered:
        _atexit_registered = True
        atexit.register(_shutdown)


def _shutdown(timeout: float = 2.0) -> None:
    """Bounded flush at process exit: poison the queue and join with a
    deadline. A wedged worker loses the remainder - fire-and-forget by
    construction, the exit never blocks long."""
    q = _get_queue()
    _register_atexit()
    try:
        q.put_nowait(None)
    except queue.Full:
        # Queue full: the worker is behind; drain what it can and go.
        pass
    with _incident_queue_lock:
        w = _worker
    if w is not None and w.is_alive():
        w.join(timeout)


def drain_incidents(timeout: float = 5.0) -> bool:
    """Wait until every submitted incident has been appended (tests and
    shutdown paths). Returns True when the queue drained within the
    timeout, False when it is still busy. Never raises."""
    q = _get_queue()
    _ensure_worker()
    _register_atexit()
    deadline = time.monotonic() + timeout
    while q.unfinished_tasks > 0 and time.monotonic() < deadline:
        time.sleep(0.005)
    return q.unfinished_tasks == 0

_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z \| \S+ \| "
    r"(collision|verify-mismatch|git-refusal|access-denial|fire-failed"
    r"|log-full) \| \S.*$"
)


def enabled() -> bool:
    """Config flag `incidents_log.enabled`, default ON, read live. Any
    read failure keeps the default ON: the writer is inert by itself (it
    only appends when a real event fires), and an unreadable config must
    not silently disable a feature the owner never touched."""
    try:
        from backend.agent.config import load_config

        block = load_config().get("incidents_log")
        if isinstance(block, dict):
            return bool(block.get("enabled", True))
        return True
    except Exception:  # noqa: BLE001
        return True


class _PathOutsideWorkspace(Exception):
    """The resolved incident path escapes the workspace root (#1444
    review, Major): a cloned repo can ship a symlinked `.yaah` (or
    `incidents.log`) pointing outside - the reader would feed an
    outside file's content to the model and the writer would append to
    an outside file. Rejected before any I/O."""


def log_path(workspace) -> Path:
    """The incident file for a workspace: `<root>/.yaah/incidents.log`.
    The root resolves through tools.workspace_root (Default pseudo-
    workspace = home; any path works, git or not - the out-of-the-box
    rule).

    Containment (#1444 review): the path is resolved and must stay
    inside the resolved workspace root. A symlinked `.yaah` directory
    or `incidents.log` that escapes the root raises
    _PathOutsideWorkspace - callers swallow it like every other writer
    failure (the incident is lost; the outside file is not touched)."""
    import os

    from backend.agent.tools import workspace_root

    # YAAH_INCIDENTS_DIR (#1444 review): the test suite redirects the
    # Default pseudo-workspace's incident log here (the YAAH_MEMORY_PATH
    # class) so gate tests that pass no workspace never append to the
    # user's real ~/.yaah/incidents.log. An explicit workspace is
    # unaffected: the redirect only replaces the HOME fallback.
    # Only the EMPTY/absent form (the Default pseudo-workspace) takes the
    # redirect. "." and any explicit path are real workspaces: their log
    # stays in their own tree. (A suite passing "." must not have its
    # incident log silently relocated -- the tail-message reader would
    # then show another directory's log inside a strict-prefix test,
    # breaking the prefix-stability invariants those tests pin.)
    override = os.environ.get("YAAH_INCIDENTS_DIR")
    if override and not (workspace or "").strip():
        root = Path(override)
    else:
        root = workspace_root(workspace)
    path = (root / _DIR_NAME / _FILE_NAME).resolve()
    if path != root and root not in path.parents:
        raise _PathOutsideWorkspace(str(path))
    return path


def _format_line(run_id, event_type: str, message: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def safe(s) -> str:
        # One line = one write: strip newlines from every field so a
        # message can never split into two lines (the format invariant
        # the tests scan).
        return re.sub(r"\s+", " ", str(s)).strip() or "-"

    return f"{ts} | {safe(run_id)} | {safe(event_type)} | {safe(message)}"


def _count_lines(path: Path) -> int | None:
    """The line count, or None when it cannot be read (#1444 review:
    returning 0 treated an unreadable file as an EMPTY log - a
    write-only file with 501 lines accepted append #502, bypassing the
    cap indefinitely. None blocks the append instead)."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return None


def _append_sync(workspace, run_id, event_type: str, message: str) -> None:
    """The single append helper body. Never raises."""
    if not enabled():
        return
    try:
        path = log_path(workspace)
    except _PathOutsideWorkspace:
        log.debug("incidents path escaped the workspace; skipped",
                  exc_info=True)
        return
    key = str(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Deleted-while-running: the file is gone -> a human (or prune)
        # reset it; the memo must not keep suppressing. Checked BEFORE
        # the memo return (#1444 review): a memo set on a file that was
        # later deleted suppressed logging forever - the deletion check
        # never ran.
        if not path.exists():
            _FULL_MEMO.pop(key, None)
            count = 0
        else:
            if _FULL_MEMO.get(key):
                return
            count = _count_lines(path)
            if count is None:
                # Unreadable count: an unknown-size log is NOT an empty
                # one - block the append rather than bypass the cap.
                log.debug("incidents line count unreadable; append "
                          "skipped for %s", key)
                return
        if count >= MAX_LINES:
            # Exactly one "log full" line, then silence. The memo is set
            # ONLY when the line landed, so a failed append retries next
            # time instead of silently disabling the feature forever.
            if count == MAX_LINES:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(
                        _format_line(
                            run_id, EVENT_LOG_FULL,
                            f"log full ({MAX_LINES} lines) - prune or let a "
                            "human summarize",
                        )
                        + "\n"
                    )
                _FULL_MEMO[key] = True
            return
        with path.open("a", encoding="utf-8") as fh:
            fh.write(_format_line(run_id, event_type, message) + "\n")
    except Exception:  # noqa: BLE001
        # The feature cannot break a run by construction: swallow, debug
        # log at most.
        log.debug("incidents append failed for %s", key, exc_info=True)


def log_incident(workspace, run_id, event_type: str, message: str) -> None:
    """Fire-and-forget entry point - the SYNC surface, kept exactly as
    before #1445: the append runs inline on the calling thread and the
    file is on disk when the call returns (the existing tests, and the
    sync call sites, depend on that contract). Async call sites use
    `log_incident_async` instead - #1445's latency isolation lives
    there, never here. Swallows every failure. Call sites pass event
    metadata ONLY - never tool arguments, never file bodies, never
    secrets."""
    try:
        with _thread_lock:
            _append_sync(workspace, run_id, event_type, message)
    except Exception:  # noqa: BLE001 - the last-resort net
        log.debug("incidents log failed", exc_info=True)


async def log_incident_async(workspace, run_id, event_type: str,
                             message: str,
                             wait: bool = False) -> None:
    """The async twin (#1445): for call sites that run ON the event
    loop. Submission is a bounded queue put and RETURNS - the file I/O
    runs on the background writer, so a slow disk can never delay the
    calling run or block the loop. Overflow drops the incident with a
    debug log (a full queue IS the storage-failure case the
    fire-and-forget contract covers). `wait=True` additionally waits
    for the drain (bounded by the worker's own progress) - for call
    sites whose callers assert the file right after. Never raises."""
    try:
        q = _get_queue()
        _register_atexit()
        q.put_nowait((workspace, run_id, event_type, message))
        _ensure_worker()
    except queue.Full:
        log.debug("incidents queue full; incident dropped "
                  "(%s %s)", event_type, run_id)
        return
    except Exception:  # noqa: BLE001 - the last-resort net
        log.debug("incidents log failed", exc_info=True)
        return
    if wait:
        # Round 5 (CodeRabbit #1448 review): the drain polls with
        # time.sleep() - calling it directly would block the event
        # loop for up to the drain timeout, defeating this API's whole
        # latency-isolation purpose. Run it in a thread and await the
        # result: the wait behavior is preserved, the loop stays free.
        try:
            await asyncio.to_thread(
                drain_incidents, 5.0)  # bounded, same as the sync path
        except Exception:  # noqa: BLE001
            log.debug("incidents drain wait failed", exc_info=True)


def incident_line_re() -> re.Pattern:
    """The line-format invariant, exposed for tests."""
    return _LINE_RE


def prompt_block(workspace, tail_lines: int = 20) -> str:
    """The prompt-surface block (#1354's reader): tells agents the file
    exists and renders its most recent lines. Empty string when the file
    does not exist (a clean workspace stays clean - no placeholder).
    Never raises: optional context must never break a turn."""
    if not enabled():
        return ""
    try:
        path = log_path(workspace)
    except _PathOutsideWorkspace:
        # A symlinked escape is not this workspace's log: show nothing
        # rather than an outside file's content (#1444 review, Major).
        return ""
    try:
        if not path.exists():
            return ""
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            # #1445: capped tail read. The block shows the last
            # tail_lines only; a whole-file readlines() on a huge log
            # is unbounded work on the caller - sync or loop. Keep a
            # rolling window of at most tail_lines lines and count the
            # skipped ones: exact "older lines" count, bounded memory,
            # one pass.
            keep = collections.deque(maxlen=max(1, tail_lines))
            total = 0
            for line in fh:
                total += 1
                keep.append(line)
            lines = list(keep)
        recent = [ln.rstrip("\n") for ln in lines if ln.strip()]
        shown = "\n".join(recent)
        more = max(0, total - len(recent))
        head = (
            "# Incident log (.yaah/incidents.log)\n\n"
            "This workspace records surprise moments in its runs here. "
            "Skim the recent lines before starting workspace work - they "
            "say where this workspace bites.\n\n"
        )
        if more > 0:
            head += f"...{more} older line(s) not shown.\n"
        return head + shown
    except Exception:  # noqa: BLE001
        return ""
