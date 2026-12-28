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
"""

from __future__ import annotations

import logging
import re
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


def log_path(workspace) -> Path:
    """The incident file for a workspace: `<root>/.yaah/incidents.log`.
    The root resolves through tools.workspace_root (Default pseudo-
    workspace = home; any path works, git or not - the out-of-the-box
    rule)."""
    from backend.agent.tools import workspace_root

    return workspace_root(workspace) / _DIR_NAME / _FILE_NAME


def _format_line(run_id, event_type: str, message: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def safe(s) -> str:
        # One line = one write: strip newlines from every field so a
        # message can never split into two lines (the format invariant
        # the tests scan).
        return re.sub(r"\s+", " ", str(s)).strip() or "-"

    return f"{ts} | {safe(run_id)} | {safe(event_type)} | {safe(message)}"


def _count_lines(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _append_sync(workspace, run_id, event_type: str, message: str) -> None:
    """The single append helper body. Never raises."""
    if not enabled():
        return
    path = log_path(workspace)
    key = str(path)
    if _FULL_MEMO.get(key):
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Deleted-while-running: the file is gone -> a human (or prune)
        # reset it; the memo must not keep suppressing.
        if not path.exists():
            _FULL_MEMO.pop(key, None)
            count = 0
        else:
            count = _count_lines(path)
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
    """Fire-and-forget entry point. Formats one line and appends it;
    swallows every failure. Call sites pass event metadata ONLY - never
    tool arguments, never file bodies, never secrets."""
    try:
        with _thread_lock:
            _append_sync(workspace, run_id, event_type, message)
    except Exception:  # noqa: BLE001 - the last-resort net
        log.debug("incidents log failed", exc_info=True)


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
    path = log_path(workspace)
    try:
        if not path.exists():
            return ""
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        recent = [ln.rstrip("\n") for ln in lines[-tail_lines:] if ln.strip()]
        shown = "\n".join(recent)
        more = len(lines) - len(recent)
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
