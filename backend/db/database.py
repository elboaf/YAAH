"""SQLite persistence layer (hybrid schema).

conversations: one row per task.
messages: chat messages; tool calls stored as a JSON column on the row.
"""
import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import aiosqlite
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager

log = logging.getLogger("yaah.db")


def _default_data_dir() -> Path:
    """Data dir for the real database/config.

    Dev runs keep everything in the repo's backend/data/. The packaged app
    runs from a PyInstaller --onefile bundle, where __file__ points into a
    throwaway temp extraction that is deleted on exit â€” writing there meant
    every launch started from an empty database (user history loss,
    2026-09-11). Frozen builds persist under ~/.yaah instead.
    """
    if getattr(sys, "frozen", False):
        home = Path.home() / ".yaah"
        home.mkdir(parents=True, exist_ok=True)
        return home
    return Path(__file__).parent.parent / "data"


# YAAH_DB_PATH lets the test suite redirect this to a throwaway file â€”
# the default path is the user's real database.
DB_PATH = Path(
    os.environ.get("YAAH_DB_PATH")
    or _default_data_dir() / "agent.db"
)

# migrate_workspaces seeds config.json's last_workspace into the registry once
# per process (module global), not on every get_db() call â€” see the comment in
# migrate_workspaces.
_last_workspace_seeded = False

# get_db() runs the schema/migration pass once per (process, database file).
# Keyed by path, not a bare bool: tests repoint YAAH_DB_PATH at fresh files
# between cases and each must get a full migrate. #374 â€” without this, every
# API call's migrate UPDATE contended for the write lock under the UI's
# polling (1000+ 'database is locked' errors per session).
_migrated: set[str] = set()


def basename(path: str) -> str:
    """Display label for a workspace path (its final segment).

    Splits on both separators: the registry may hold Windows-style paths
    while the app itself runs on POSIX (Path.name wouldn't split '\\').
    """
    parts = [p for p in re.split(r"[\\/]", path) if p]
    return parts[-1] if parts else path


def normalize_workspace(workspace: str | None) -> str | None:
    """The at-rest contract for any `workspace` column write (#382).

    '' and '.' mean the Default pseudo-workspace and must be stored as
    NULL: the sidebar groups chats under Default by matching the registry
    row's NULL path, so a stored '' matches NO group and the chat vanishes
    from the sidebar (its messages stay in the DB, unreachable).

    The legacy per-request migrate used to heal these rows silently; since
    f6b05a4 (#374) it runs once per process, so every writer must enforce
    the contract itself. Real paths and remote: namespaces pass through
    untouched (stripped of surrounding whitespace).
    """
    if workspace is None:
        return None
    ws = workspace.strip()
    if ws in ("", "."):
        return None
    return ws


async def resolve_workspace_row(path: str, db) -> dict | None:
    """Find an existing workspace row by resolved, case-folded path."""
    resolved = str(Path(path).resolve())
    cur = await db.execute("SELECT * FROM workspaces")
    for row in await cur.fetchall():
        if row["path"] is not None and str(Path(row["path"]).resolve()).lower() == resolved.lower():
            return dict(row)
    return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT 'New Task',
    workspace TEXT,
    system_prompt_override TEXT,
    model TEXT NOT NULL DEFAULT '',
    effort TEXT NOT NULL DEFAULT '',
    subagent_model TEXT NOT NULL DEFAULT '', -- #383: pinned sub-agent scope, '' = sub-agent: auto
    remote_revision_counter INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool', 'system')),
    content TEXT NOT NULL DEFAULT '',
    tool_calls TEXT,          -- JSON array of OpenAI-format tool calls
    tool_call_id TEXT,        -- for role='tool' responses
    images TEXT,              -- JSON array of image rel paths (bytes on disk)
    attachments TEXT,         -- JSON array of structured text attachments (#142)
    sub_agent_transcript TEXT, -- JSON snapshot of a sub-agent run (spawn_agent results)
    say TEXT,                 -- #226: spoken briefing that accompanied this assistant emission
                              -- #230: the RAW model <say> text (not the TTS
                              -- normalization); fallback lines carry
                              -- say_is_fallback=1
    say_is_fallback INTEGER,  -- #230: 1 when `say` is the heuristic fallback, 0 when model-authored
    meta TEXT,                -- #198: JSON object tagging structured rows, e.g.
                              -- {"agent_prompt": true} on a scheduled run's
                              -- persisted effective-prompt user row
    duration_ms INTEGER,      -- #445: server-measured tool-call wall time;
                              -- NULL for non-tool rows, malformed-args
                              -- errors, and pre-#445 history (renders
                              -- open-ended, never as a fake duration)
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON messages(conversation_id, id);

-- #1106: per-workspace conversation counts in list_workspaces become an
-- index lookup instead of a full scan of conversations per workspace.
CREATE INDEX IF NOT EXISTS idx_conversations_workspace
    ON conversations(workspace);

-- FTS5 conversation search index (issue #673): trigram tokenization for
-- substring/typo-tolerant ranked search. Sync triggers keep it in sync
-- with the messages table at write time; the boot backfill (in get_db)
-- indexes rows written before the index existed. rowid == messages.id.
CREATE VIRTUAL TABLE IF NOT EXISTS conversation_search_index USING fts5(
    conversation_id,
    role UNINDEXED,
    content,
    tool_calls,
    tool_call_id,
    sub_agent_transcript,
    tokenize='trigram'
);

-- Sync triggers: keep the FTS5 index in sync at write time. These cover
-- both insert paths (add_message and the remote-replay direct INSERT) and
-- both delete paths (conversation purge and retention prune); FK cascade
-- deletes fire row triggers, so a conversation purge cleans the index too.
CREATE TRIGGER IF NOT EXISTS fts_messages_insert AFTER INSERT ON messages
BEGIN
    INSERT INTO conversation_search_index(rowid, conversation_id, role, content,
        tool_calls, tool_call_id, sub_agent_transcript)
    VALUES (new.id, new.conversation_id, new.role, new.content,
        new.tool_calls, new.tool_call_id, new.sub_agent_transcript);
END;

CREATE TRIGGER IF NOT EXISTS fts_messages_delete AFTER DELETE ON messages
BEGIN
    DELETE FROM conversation_search_index WHERE rowid = old.id;
END;

-- Read-only cache of conversations owned by connected remote devices.
-- Remote integer IDs are only unique within their host, never locally.
CREATE TABLE IF NOT EXISTS remote_conversations (
    host_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT 'New Task',
    workspace TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    revision TEXT NOT NULL DEFAULT '',
    sync_status TEXT NOT NULL DEFAULT 'synced',
    PRIMARY KEY (host_id, conversation_id)
);

CREATE TABLE IF NOT EXISTS remote_messages (
    host_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (host_id, conversation_id, message_id),
    FOREIGN KEY (host_id, conversation_id)
        REFERENCES remote_conversations(host_id, conversation_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS remote_pending_commits (
    host_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    commit_id TEXT NOT NULL,
    base_revision TEXT NOT NULL,
    conversation_json TEXT NOT NULL,
    messages_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (host_id, conversation_id, commit_id),
    FOREIGN KEY (host_id, conversation_id)
        REFERENCES remote_conversations(host_id, conversation_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_remote_messages_order
    ON remote_messages(host_id, conversation_id, position);

-- Host-enforced edit leases and idempotent remote conversation commits.
-- Expirations use Unix seconds so they can be atomically compared in SQLite.
CREATE TABLE IF NOT EXISTS remote_edit_leases (
    conversation_id INTEGER PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    lease_token TEXT NOT NULL,
    holder_id TEXT NOT NULL DEFAULT '',
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS remote_conversation_commits (
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    commit_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (conversation_id, commit_id)
);

CREATE TABLE IF NOT EXISTS workspaces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- NULL = the Default pseudo-workspace (no root directory). SQLite UNIQUE
    -- treats NULLs as distinct, so the Default guard lives in seed_default().
    path TEXT UNIQUE,
    label TEXT NOT NULL,
    last_opened_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Scheduled agents (issue #41): first-class recurring runs, one pinned
-- conversation each. schedule_spec is JSON interpreted per schedule_type:
-- interval -> {"minutes": N}; daily -> {"time": "HH:MM"};
-- weekly -> {"weekday": 0-6 (Mon=0), "time": "HH:MM"}.
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    name TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '',
    schedule_type TEXT NOT NULL DEFAULT 'interval',
    schedule_spec TEXT NOT NULL DEFAULT '{}',
    approval_policy TEXT NOT NULL DEFAULT 'sandbox-only',
    say_mode TEXT NOT NULL DEFAULT 'arrival', -- #296: arrival | visible
    model TEXT NOT NULL DEFAULT '',           -- '' = the active global model
    effort TEXT NOT NULL DEFAULT '',          -- '' = don't send reasoning_effort
    subagent_model TEXT NOT NULL DEFAULT '',  -- #383: pinned sub-agent scope, '' = sub-agent: auto
    memory_enabled INTEGER NOT NULL DEFAULT 1,
    allow_ask_user INTEGER NOT NULL DEFAULT 0, -- #93: scheduled run may ask and wait
    retention INTEGER NOT NULL DEFAULT 0,     -- runs kept; 0 = unlimited
    -- #1265: goal mode. The durable owner/agent intent, read as explicit
    -- fire-prompt text; '' = goal mode inactive (the fire prompt stays
    -- byte-identical to today). goal_completed marks the goal done via
    -- the completion tool; completed fires are cheap no-op reports until
    -- a new goal is set. Changing or clearing the goal text resets the
    -- completion flag (update_agent enforces the reset). Independent of
    -- the conversation's session_goal (#844) - no coupling.
    goal TEXT NOT NULL DEFAULT '',
    goal_completed INTEGER NOT NULL DEFAULT 0,
    notify_on_success INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
    next_fire_at TEXT,                        -- ISO local; skipped when in the past on boot
    last_fired_at TEXT,
    last_finished_at TEXT,
    last_status TEXT,                         -- 'running' | 'ok' | 'error' (toast source)
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Standing instructions: typed messages in an agent chat never trigger a
-- run; each becomes one row here, appended to the prompt at every fire.
CREATE TABLE IF NOT EXISTS agent_instructions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The durable agent event inbox (#1261, ADR-0038): ONE spine every
-- trigger source produces into (scheduler tick clock slots, the wake
-- bridge, LAN/API run-now) and the single place every run drains from.
-- Events are work, not time slots: they survive crashes and restarts.
-- `trust` ships now and stays unused until repo watchers land (the
-- issue's blessing: a later ALTER is not needed).
CREATE TABLE IF NOT EXISTS agent_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,                  -- 'slot' | 'run_now' | 'wake' | ...
    source_id TEXT NOT NULL,               -- producer-assigned dedupe key
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    payload TEXT NOT NULL,                 -- prompt text the run receives
    state TEXT NOT NULL DEFAULT 'pending', -- pending | drained | dead
    attempts INTEGER NOT NULL DEFAULT 0,   -- total attempts incl. the current
    trust TEXT NOT NULL DEFAULT 'internal',
    retry_after TEXT,                     -- per-event retry due time (#1261 review)
    manual_required INTEGER NOT NULL DEFAULT 0, -- manual-only eligibility (#1261 review)
    meta TEXT,                            -- structured metadata, JSON (#1262 review)
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (agent_id, source_id)
);
CREATE INDEX IF NOT EXISTS idx_agent_events_drain
    ON agent_events (agent_id, state);

-- Follow-up timers (#1262): one-shot rows an agent creates to schedule its
-- own return. A timer waits 'pending', fires by appending exactly ONE event
-- into the target agent's inbox (source 'timer'), and becomes 'done'.
-- Retries and dead-lettering are the inbox's job (ADR-0038), never the
-- timer's. The creator owns the row and the cap accounting; the target only
-- receives the fire (glossary: Timer target). `depth` is the timer chain
-- depth carried row -> fire-event payload (max TIMER_MAX_DEPTH).
CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    creator_agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    target_agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    fire_at TEXT NOT NULL,                  -- SQLite-canonical UTC 'YYYY-MM-DD HH:MM:SS'
    note TEXT NOT NULL,                     -- verbatim, capped (~2000 chars)
    depth INTEGER NOT NULL DEFAULT 0,       -- timer chain depth (0 = human-initiated)
    state TEXT NOT NULL DEFAULT 'pending',  -- pending | done | cancelled
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_timers_due
    ON timers (state, fire_at);

-- #1263: durable parked questions. When ANY run calls ask_user the run
-- ENDS mid-question and the question persists as a row here; a later
-- answer (local or LAN remote) flips it to `answered` and enqueues an
-- inbox resume event (source `ask_answer`, source-ID `park:{id}`) with
-- the replayed parked-run context. The wait holds no run slot and no
-- timeout: the row waits indefinitely. It dies with its conversation
-- (FK cascade) - a gone conversation's parked question is gone too.
CREATE TABLE IF NOT EXISTS parked_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    agent_id TEXT REFERENCES agents(id) ON DELETE CASCADE,
    call_id TEXT NOT NULL,
    question TEXT NOT NULL,                -- the ask_user args as JSON (the card payload)
    status TEXT NOT NULL DEFAULT 'parked', -- parked | claimed | answered | cancelled
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    answered_at TEXT,
    resume_event_id INTEGER,              -- the ask_answer event row this answer enqueued
    origin_source_id TEXT,                -- the arrival event's source_id that produced
                                          -- this park (#1263 review: the continuation's
                                          -- grant shape inherits its prefix)
    answer TEXT,                          -- #1292: the answer text, durably stamped on
                                          -- the settle flip (was: lives only in the
                                          -- resume event's prompt payload)
    claim_at TEXT,                        -- #1292 round 6: when the claim committed -
                                          -- the recovery grace window's anchor
    context_cutoff_message_id INTEGER     -- max messages.id at park time (#1296):
                                          -- bounds the answer-time replay to the
                                          -- parked run's own messages. NULL (rows
                                          -- written before #1296) = unbounded tail.
);
CREATE INDEX IF NOT EXISTS idx_parked_questions_conv
    ON parked_questions (conversation_id, status);

-- One-time markers for boot passes (#132-style repairs); value = 'done'.
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# Bounded SQLITE_BUSY retry for critical turn writes. A transient write-lock
# contention (another connection holds the lock past busy_timeout) must not
# kill a multi-minute turn: the turn's own add_message / update_conversation
# calls are retried a few times with a short backoff. Only the "database is
# locked" OperationalError is retried — every other exception (including
# RemoteProtocolError, which is not an OperationalError) re-raises at once.
# Safe to retry the whole write: the busy error surfaces at BEGIN IMMEDIATE,
# before any row is written, so a retry never duplicates a row.
_BUSY_RETRY_ATTEMPTS = 3
_BUSY_RETRY_DELAY_S = 0.25

# #1261 decision 6: total attempts (incl. the first) before an inbox
# event settles 'dead'. Reuses the global retry pacing story, but the cap
# is the inbox's own: dead letters are quiet rows plus one log line.
MAX_EVENT_ATTEMPTS = 3

# #1261 decision 6: total attempts (incl. the first) before an inbox
# event settles 'dead'. Reuses the global retry pacing story, but the cap
# is the inbox's own: dead letters are quiet rows plus one log line.
MAX_EVENT_ATTEMPTS = 3


def _is_database_locked(exc: BaseException) -> bool:
    return isinstance(exc, aiosqlite.OperationalError) and "database is locked" in str(exc)


async def _retry_on_busy(operation):
    """Run ``operation`` (a zero-arg coroutine factory), retrying a bounded
    number of times on a transient SQLITE_BUSY. Any non-busy exception
    re-raises immediately; the last busy error re-raises after the attempts."""
    last: BaseException | None = None
    for attempt in range(_BUSY_RETRY_ATTEMPTS):
        try:
            return await operation()
        except Exception as exc:  # noqa: BLE001 - classified below
            if not _is_database_locked(exc):
                raise
            last = exc
            if attempt < _BUSY_RETRY_ATTEMPTS - 1:
                log.warning(
                    "database locked on write; retrying (%d/%d)",
                    attempt + 1,
                    _BUSY_RETRY_ATTEMPTS - 1,
                )
                await asyncio.sleep(_BUSY_RETRY_DELAY_S * (attempt + 1))
    assert last is not None
    raise last


@asynccontextmanager
async def open_db():
    """Context manager that replaces the open/close/rollback dance."""
    db = await get_db()
    try:
        yield db
    except Exception:
        if db.in_transaction:
            await db.rollback()
        raise
    finally:
        await db.close()


async def get_db() -> aiosqlite.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    # WAL allows concurrent readers during writes; busy_timeout avoids
    # spurious "database is locked" errors under overlapping requests.
    await db.execute("PRAGMA journal_mode = WAL")
    await db.execute("PRAGMA busy_timeout = 5000")
    await db.execute("PRAGMA foreign_keys = ON")
    if str(DB_PATH) in _migrated:
        # Schema + migrations already applied this process (see #374): skip
        # the write pass below entirely â€” it is per-request write-lock
        # contention for a result that cannot change.
        return db
    # Idempotent: ensures schema exists even for direct calls outside app lifespan
    await db.executescript(SCHEMA)
    # Run the whole migration under one write lock (see #883). Two worker
    # processes (pytest -n 2) each guard this block with the process-global
    # _migrated set, so both can be inside at once. The per-connection schema
    # check below reads PRAGMA table_info against whatever the DB already holds:
    # without the lock, a second process can snapshot the schema after the first
    # has committed compaction_summary but before it has committed
    # compaction_watermark, then skip the watermark ALTER and mark itself done.
    # That connection is then permanently missing the column (its reads of the
    # row return a dict with compaction_summary but no compaction_watermark key),
    # which is exactly the flaky fold-replay failure. BEGIN IMMEDIATE makes the
    # migration atomic across processes: a second worker either sees the
    # pre-migration schema (and runs every ALTER) or blocks until the first
    # commits, then sees the fully-migrated schema.
    await db.execute("BEGIN IMMEDIATE")
    # Migrations: CREATE TABLE IF NOT EXISTS won't touch an existing table.
    cur = await db.execute("PRAGMA table_info(messages)")
    cols = {r[1] for r in await cur.fetchall()}
    if "images" not in cols:
        await db.execute("ALTER TABLE messages ADD COLUMN images TEXT")
    if "sub_agent_transcript" not in cols:
        await db.execute("ALTER TABLE messages ADD COLUMN sub_agent_transcript TEXT")
    if "attachments" not in cols:
        # #142: structured text attachments, one JSON record per file.
        await db.execute("ALTER TABLE messages ADD COLUMN attachments TEXT")
    if "say" not in cols:
        # #226: the spoken briefing that accompanied an assistant emission,
        # persisted so reloads and Markdown export can render what was said.
        await db.execute("ALTER TABLE messages ADD COLUMN say TEXT")
    if "say_is_fallback" not in cols:
        # #230: attribution â€” 1 when the `say` line is the heuristic
        # fallback, 0 when it is a model <say> briefing; NULL pre-#230 rows.
        await db.execute("ALTER TABLE messages ADD COLUMN say_is_fallback INTEGER")
    if "meta" not in cols:
        # #198: JSON object tagging structured rows so the UI can render
        # them differently â€” a scheduled fire's user row carries
        # {"agent_prompt": true} (collapse-to-chip in agent chats).
        await db.execute("ALTER TABLE messages ADD COLUMN meta TEXT")
    if "duration_ms" not in cols:
        # #445: server-measured tool-call duration (ms), stamped by the
        # agent loop at execution time so reloads and tape replay keep
        # real durations.
        await db.execute("ALTER TABLE messages ADD COLUMN duration_ms INTEGER")
    # #1263 review: the parked row remembers which arrival event produced
    # its park, so the answer continuation inherits the grant's shape
    # (a paused agent's one-shot drain still claims the resume event).
    cur = await db.execute("PRAGMA table_info(parked_questions)")
    pq_cols = {r[1] for r in await cur.fetchall()}
    if "origin_source_id" not in pq_cols:
        await db.execute(
            "ALTER TABLE parked_questions ADD COLUMN origin_source_id TEXT"
        )
    if "answer" not in pq_cols:
        # #1292 (split out of PR #1288): answer-text retention.
        await db.execute(
            "ALTER TABLE parked_questions ADD COLUMN answer TEXT"
        )
    if "claim_at" not in pq_cols:
        # #1292 review round 6 (CodeRabbit): claim-timestamp anchor for
        # the recovery grace window (park age alone raced live claims).
        await db.execute(
            "ALTER TABLE parked_questions ADD COLUMN claim_at TEXT"
        )
    # #1296: the park-time message boundary - the answer-time replay reads
    # only messages with id <= this cursor, so another run's post-park
    # messages never ride into the resumed run's context (#1263 ruling 2).
    if "context_cutoff_message_id" not in pq_cols:
        await db.execute(
            "ALTER TABLE parked_questions ADD COLUMN context_cutoff_message_id INTEGER"
        )
    cur = await db.execute("PRAGMA table_info(conversations)")
    conv_cols = {r[1] for r in await cur.fetchall()}
    if "context_tokens" not in conv_cols:
        await db.execute("ALTER TABLE conversations ADD COLUMN context_tokens INTEGER")
    if "context_model" not in conv_cols:
        await db.execute("ALTER TABLE conversations ADD COLUMN context_model TEXT")
    if "compaction_summary" not in conv_cols:
        # #852 follow-up (#883): the fold summary of the older (watermarked)
        # turns, stored on the conversation so it survives restart and is
        # injected into replay. NULL = no compaction has run.
        await db.execute("ALTER TABLE conversations ADD COLUMN compaction_summary TEXT")
    if "compaction_watermark" not in conv_cols:
        # #852 follow-up (#883): the message id at which the fold begins.
        # Replay skips rows with id <= this and injects compaction_summary in
        # their place. NULL = no compaction has run.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN compaction_watermark INTEGER"
        )
    if "cost_spent" not in conv_cols:
        # Per-session cumulative billed cost (issue #627). NULL = never
        # tracked / unknown provider. OpenRouter reports exact billed
        # amount in usage.cost; other providers leave it NULL.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN cost_spent REAL"
        )
    if "completion_tokens_total" not in conv_cols:
        # Per-session cumulative output tokens across all turns (#627).
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN completion_tokens_total INTEGER"
        )
    if "chat_type" not in conv_cols:
        # 'chat' = a normal conversation; 'agent' = a scheduled agent's pinned
        # chat (issue #41). Existing rows are normal chats by default.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN chat_type TEXT NOT NULL DEFAULT 'chat'"
        )
    if "model" not in conv_cols or "effort" not in conv_cols:
        # #51/#76: per-chat model + reasoning effort, mirroring the agents
        # columns. NOT NULL DEFAULT '' = follow the global default â€” the
        # pre-per-chat behavior for existing rows.
        if "model" not in conv_cols:
            await db.execute(
                "ALTER TABLE conversations ADD COLUMN model TEXT NOT NULL DEFAULT ''"
            )
        if "effort" not in conv_cols:
            await db.execute(
                "ALTER TABLE conversations ADD COLUMN effort TEXT NOT NULL DEFAULT ''"
            )
        await _stamp_conversation_scopes(db, within_migration=True)
    if "subagent_model" not in conv_cols:
        # #383: the chat's pinned sub-agent scope â€” complete
        # "provider::model" or '' (sub-agent: auto: global setting
        # falls through, then the parent's own model). Top-level guard:
        # an upgraded database already has model/effort, so riding their
        # migration block would leave this column missing and crash the
        # boot repair.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN subagent_model TEXT NOT NULL DEFAULT ''"
        )
    if "remote_revision_counter" not in conv_cols:
        # Revision 1 is a stable baseline token for conversations created
        # before the remote-edit protocol existed.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN remote_revision_counter INTEGER NOT NULL DEFAULT 1"
        )
    if "frozen_system_prompt" not in conv_cols:
        # Per-provider static system prompt (local-model prompt caching):
        # the byte-exact prompt head the conversation froze on its first
        # model call; later turns replay it verbatim instead of rebuilding
        # the head from live AGENTS.md/memory/skill state. Written only by
        # the agent loop, never exposed through the PATCH API.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN frozen_system_prompt TEXT"
        )
    if "frozen_system_prompt_ws" not in conv_cols:
        # The workspace the freeze was made under. The head embeds the
        # workspace path and that project's AGENTS.md, so a conversation
        # later moved to another workspace must refreeze, not replay.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN frozen_system_prompt_ws TEXT"
        )
    if "frozen_voice_gate" not in conv_cols:
        # #451: the voice gate the freeze was made under ("1" kokoro /
        # "0" not). The ear-writing rules in the head are Kokoro-family-
        # only, so a voice change must refreeze the head, not replay
        # stale coaching. NULL (pre-#451 rows) never matches = one
        # refreeze on the next turn, then stable.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN frozen_voice_gate TEXT"
        )
    if "frozen_pinned_agent" not in conv_cols:
        # #1315: the pin state the freeze was made under ("1" the chat had
        # a pinned agent / "0" not). The head advertises the timer/goal
        # tools only for a pinned chat, so a pin landing after the freeze
        # must refreeze, not replay stale bytes. NULL (pre-#1315 rows)
        # never matches "1" = one refreeze on the next turn, then stable.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN frozen_pinned_agent TEXT"
        )
    if "session_goal" not in conv_cols:
        # #844: the conversation's durable objective (the ycode "goal card").
        # The root user prompt of each turn is stored here and re-injected
        # into model context every turn as a delimited "untrusted data"
        # block, so the objective survives session restart and cannot
        # prompt-inject the harness. Written only by the agent loop, never
        # exposed through the PATCH API. NULL/empty = feature inactive.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN session_goal TEXT"
        )
    if "session_todos" not in conv_cols:
        # #855: the conversation's durable todo list (the ycode multi-goal
        # checklist). JSON of {content,status,priority} items, re-injected as a
        # tail message every turn so the checklist survives a session restart
        # and the goal card can cross items off. Written only by the agent loop
        # via TodoWrite; NULL/empty = feature inactive.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN session_todos TEXT"
        )
    if "persisted_skill_tail" not in conv_cols:
        # Persisted load_skill tail: the byte-exact "# Loaded skill" tail
        # message a static-mode conversation accumulated through the
        # load_skill tool. It replays at messages[1] on every later turn so
        # the strict prompt prefix (head + tail) keeps matching â€” a
        # this-turn-only tail vanished on the next turn and shifted the
        # whole history down a slot, re-prefilling everything after the
        # head (observed 90+% -> ~20% cache hits on llama.cpp). Written
        # only by the agent loop, never exposed through the PATCH API.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN persisted_skill_tail TEXT"
    )
    if "persisted_skill_tail_ws" not in conv_cols:
        # The workspace the tail was accumulated under (NULL = never
        # accumulated). A loaded block embeds the skill folder path of the
        # workspace it was loaded under, so the tail must not replay after
        # a conversation moves â€” same scoping rule as the frozen head. Its
        # OWN column, not the head's: the head refreezes (and rewrites its
        # ws) on the first turn after a move, which would retroactively
        # bless a stale tail's bytes if the tail shared the column.
        # Pre-upgrade tails keep ws NULL and stop replaying â€” a one-time
        # cache loss; the next load_skill re-accumulates.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN persisted_skill_tail_ws TEXT"
        )
    # #365: databases from before the isolation removal (#359, ADR-0017)
    # still carry the dead branch-pin columns; drop them in place so an
    # upgraded database matches a fresh one. Guarded set-intersection =
    # no-op on fresh databases.
    for col in sorted({"selected_branch", "branch_pin_origin"} & conv_cols):
        await db.execute(f"ALTER TABLE conversations DROP COLUMN {col}")
    cur = await db.execute("PRAGMA table_info(agents)")
    agent_cols = {r[1] for r in await cur.fetchall()}
    if "allow_ask_user" not in agent_cols:
        # #93: per-agent opt-in letting a scheduled run block on ask_user.
        # Default 0 preserves the unattended contract for existing agents.
        await db.execute("ALTER TABLE agents ADD COLUMN allow_ask_user INTEGER NOT NULL DEFAULT 0")
    if "say_mode" not in agent_cols:
        # #296: when a fire's spoken briefing gets spoken. 'arrival' (the
        # default) speaks it as the fire emits it; 'visible' holds it until
        # the conversation becomes the on-screen one.
        await db.execute("ALTER TABLE agents ADD COLUMN say_mode TEXT NOT NULL DEFAULT 'arrival'")
    if "subagent_model" not in agent_cols:
        # #383: the agent's pinned sub-agent scope â€” complete
        # "provider::model" or '' (sub-agent: auto). Written through the
        # model-effort endpoint from the pinned chat's sub-agent picker,
        # same contract as model/effort.
        await db.execute("ALTER TABLE agents ADD COLUMN subagent_model TEXT NOT NULL DEFAULT ''")
    if "goal" not in agent_cols:
        # #1265: goal mode (see the agents table comment). Empty goal =
        # goal mode inactive; the fire prompt stays byte-identical to
        # today without one.
        await db.execute("ALTER TABLE agents ADD COLUMN goal TEXT NOT NULL DEFAULT ''")
    if "goal_completed" not in agent_cols:
        await db.execute(
            "ALTER TABLE agents ADD COLUMN goal_completed INTEGER NOT NULL DEFAULT 0"
        )
    # #365: same in-place drop for the dead landing columns (#359).
    for col in sorted({"landing_mode", "landing_branch"} & agent_cols):
        await db.execute(f"ALTER TABLE agents DROP COLUMN {col}")
    cur = await db.execute("PRAGMA table_info(agent_events)")
    event_cols = {r[1] for r in await cur.fetchall()}
    if "retry_after" not in event_cols:
        # #1261 review: the per-event retry due time. An inbox table created
        # before the column existed would otherwise fail every retry-gated
        # predicate; NULL = no park (the default posture for fresh events).
        await db.execute("ALTER TABLE agent_events ADD COLUMN retry_after TEXT")
    if "manual_required" not in event_cols:
        # #1261 review: the non-expiring manual-only eligibility gate. A
        # failed one-shot carries it so NO automatic path (and no expiry
        # of any park) can re-admit it - only a manual re-press clears it.
        await db.execute(
            "ALTER TABLE agent_events ADD COLUMN manual_required INTEGER"
            " NOT NULL DEFAULT 0"
        )
    if "meta" not in event_cols:
        # #1262 review: structured event metadata (JSON). The timer fire
        # carries its chain depth here so the drain never parses depth out
        # of payload text a creator name could forge. NULL/empty = no meta.
        await db.execute("ALTER TABLE agent_events ADD COLUMN meta TEXT")
    cur = await db.execute("PRAGMA table_info(workspaces)")
    ws_cols = {r[1] for r in await cur.fetchall()}
    if "position" not in ws_cols:
        # #42: manual sidebar order, stamped only by explicit user drags.
        # NULL = never manually ordered â€” the activity sort applies. No
        # backfill: a legacy `position = id` backfill made old workspaces
        # read as arbitrarily hand-ordered.
        await db.execute("ALTER TABLE workspaces ADD COLUMN position INTEGER")
    # Commit the schema migration as one atomic transaction: by now every
    # column has been added or dropped, and any worker that raced in blocked
    # on this write lock until the commit lands, so it reads a fully migrated
    # schema rather than a half-altered one. The triggers and data helpers
    # below each run their own transaction (and _backfill_fts5_index /
    # _drop_vector_index open their own BEGIN IMMEDIATE), so
    # they must not run inside this outer transaction.
    await db.commit()
    # Revision tokens change for every host-side metadata/transcript edit,
    # including legacy local routes, not just commits through the new API.
    # The two UPDATE triggers are dropped and recreated rather than
    # IF NOT EXISTS: their UPDATE OF column lists are code-owned, and IF
    # NOT EXISTS would leave upgraded databases on the old list forever.
    await db.executescript("""
    DROP TRIGGER IF EXISTS conversations_remote_revision_update;
    CREATE TRIGGER conversations_remote_revision_update
    AFTER UPDATE OF title, workspace, system_prompt_override, model, effort, subagent_model
    ON conversations
    BEGIN
        UPDATE conversations SET remote_revision_counter = remote_revision_counter + 1
        WHERE id = NEW.id;
    END;
    CREATE TRIGGER IF NOT EXISTS messages_remote_revision_insert
    AFTER INSERT ON messages BEGIN
        UPDATE conversations SET remote_revision_counter = remote_revision_counter + 1
        WHERE id = NEW.conversation_id;
    END;
    DROP TRIGGER IF EXISTS messages_remote_revision_update;
    CREATE TRIGGER messages_remote_revision_update
    AFTER UPDATE OF role, content, tool_calls, tool_call_id, images, sub_agent_transcript, duration_ms
    ON messages BEGIN
        UPDATE conversations SET remote_revision_counter = remote_revision_counter + 1
        WHERE id = NEW.conversation_id;
    END;
    CREATE TRIGGER IF NOT EXISTS messages_remote_revision_delete
    AFTER DELETE ON messages BEGIN
        UPDATE conversations SET remote_revision_counter = remote_revision_counter + 1
        WHERE id = OLD.conversation_id;
    END;
    """)
    # Run one-time FTS5 backfill (no-op if already done)
    await _backfill_fts5_index(db)
    await _drop_vector_index(db)
    await migrate_workspaces(db)
    # Mark the migration complete so a later connection skips this whole
    # block. The schema transaction itself already committed at the ALTER
    # boundary above (see the BEGIN IMMEDIATE there); these data helpers run
    # their own transactions. Leaving the marker here means a failure in any
    # helper still retries the whole migration on the next boot.
    _migrated.add(str(DB_PATH))
    return db


async def _drop_vector_index(db: aiosqlite.Connection):
    """Teardown of the decommissioned vector search index (#899).

    The embeddings/semantic layer shipped from #677 through ADR-0021/
    0022/0023 is gone; keyword FTS5 search is the whole feature now.
    Every step is guarded (IF EXISTS / no-op DELETE), so it is safe on
    fresh databases that never created the table and on upgraded ones
    where it runs once at the migration boundary.
    """
    await db.execute("DROP TABLE IF EXISTS vector_index")
    await db.execute("DROP INDEX IF EXISTS idx_vector_conversation")
    await db.execute("DELETE FROM app_meta WHERE key = 'search_index_metadata'")
    await db.commit()


async def _backfill_fts5_index(db: aiosqlite.Connection):
    """One-time backfill of the FTS5 conversation search index (#673).

    get_db() builds SCHEMA first, so the index always exists here. Only
    rows written before the index existed are missing from it; the app_meta
    marker is written in the same transaction as the rebuild, so a failed
    run leaves the marker unwritten and retries on next boot.
    """
    cur = await db.execute(
        "SELECT value FROM app_meta WHERE key = 'fts5_backfill_done'"
    )
    if await cur.fetchone() is not None:
        return
    try:
        await db.execute("BEGIN IMMEDIATE")
        # Rebuild from the authoritative messages table: drop whatever the
        # index holds, then re-index every row. Handles rows written before
        # the index existed AND stale/extra rows, so marker + rebuild stay
        # exact. ('rebuild' cannot be used: it re-reads the FTS table's own
        # contents, which is exactly what is missing.)
        await db.execute("DELETE FROM conversation_search_index")
        await db.execute(
            """
            INSERT INTO conversation_search_index
                (rowid, conversation_id, role, content, tool_calls,
                 tool_call_id, sub_agent_transcript)
            SELECT id, conversation_id, role, content, tool_calls,
                   tool_call_id, sub_agent_transcript
            FROM messages
            """
        )
        await db.execute(
            "INSERT INTO app_meta (key, value) VALUES ('fts5_backfill_done', 'done')"
        )
        await db.commit()
    except Exception:
        if db.in_transaction:
            await db.rollback()
        # Fail loudly: search must not silently serve an empty index.
        raise


_stamp_scope_done = False


async def _stamp_conversation_scopes(
    db: aiosqlite.Connection, within_migration: bool = False
):
    """One-time stamp of every conversations row with the then-current global
    model + effort (issue #51/#76 "inherit = stamp on upgrade").

    Runs only on the upgrade that ADDS the columns: from then on every row
    carries its own explicit value, and `''` in the wild means the chat's
    owner set Default deliberately (never "inherit whatever the global is
    right now"). Agent-pinned chats are skipped â€” their selectors write
    through to the owning agent, so the agent's model/effort IS the chat's.
    Idempotent via the module flag (get_db runs on every API call).

    #132: the stamp writes the global in PROVIDER-QUALIFIED form â€” a bare
    id would lose the routing provider and the chat would silently follow
    the active_provider of the day (the "model not found" re-route bug)."""
    global _stamp_scope_done
    if _stamp_scope_done:
        return
    _stamp_scope_done = True
    from backend.agent.config import load_config, qualify_model_scope

    cfg = load_config()
    global_model = qualify_model_scope(cfg.get("model") or "", cfg.get("active_provider") or "")
    global_effort = cfg.get("reasoning_effort") or ""
    await db.execute(
        "UPDATE conversations SET model = ?, effort = ?"
        " WHERE chat_type != 'agent' AND (model = '' OR effort = '')",
        (global_model, global_effort),
    )
    # Agent-pinned chats resolve through their agent at send time; stamp the
    # rows anyway so the header can display the agent's values directly and
    # the resolve helper never sees a blank it might mistake for a choice.
    await db.execute(
        "UPDATE conversations SET model = '', effort = '' WHERE chat_type = 'agent'"
    )
    # #884: don't commit inside the migration — the migration commits once at
    # the schema boundary after all ALTERs. Committing here would release the
    # write lock and let a racing worker snapshot a half-migrated schema.
    if not within_migration:
        await db.commit()


_repair_scope_done = False


async def repair_bare_model_scopes() -> dict:
    """#132 one-time repair: qualify every conversations row still storing a
    BARE model id (no provider). Bare rows were stamped bare by the #51/#76
    upgrade stamp (and by first-sends that fell back to the bare global), so
    their routing provider is lost â€” turns drifted to whichever provider the
    sidebar default pointed at later ("model not found").

    Resolution per bare id: match against every configured provider's
    catalog (/models); a unique match names its provider; a match on several
    providers resolves to the ACTIVE one (the user's latest default); no
    match falls back to the active provider too. '' rows are deliberate
    Defaults and stay untouched. Covers BOTH tables whose model column
    resolves through the bare branch: conversations and agents (a scheduled
    fire runs the agent's row through the same resolver). Idempotent:
    qualified values are never rewritten, and the whole pass runs once per
    process (flag).

    Unlike the other one-time migrations, this does NOT live in get_db's
    migration chain: it needs live provider catalogs (HTTP), and get_db runs
    on every API call â€” probing /models per request would be unacceptable.
    Hosted by lifespan instead (once per boot, before the scheduler starts);
    tests invoke it directly and reset the flag themselves.

    #1110 early return: the four scope columns are COUNT-ed first, and when
    no bare id exists the function returns before ANY provider HTTP call.
    On a database repaired on an earlier boot this removes every HTTP call
    (and their 4 s/3 s timeouts) from the lifespan, so the server accepts
    its first request without waiting on offline providers. The repair
    itself is unchanged when bare rows exist."""
    global _repair_scope_done
    if _repair_scope_done:
        return {"repaired": 0, "skipped": True}
    _repair_scope_done = True

    from backend.agent.config import load_config
    from backend.agent.providers import list_all_models

    # #1110: scan first, HTTP only when there is something to repair. Same
    # predicate as the repair loop below, one COUNT per column.
    async with open_db() as db:
        bare = 0
        for table in ("conversations", "agents"):
            for col in ("model", "subagent_model"):
                cur = await db.execute(
                    f"SELECT COUNT(*) AS n FROM {table}"
                    f" WHERE {col} != '' AND {col} NOT LIKE '%::%'"
                )
                row = await cur.fetchone()
                bare += row["n"]
        if bare == 0:
            return {"repaired": 0, "found": 0}

    cfg = load_config()
    active = cfg.get("active_provider") or ""
    try:
        catalogs = (await list_all_models(cfg.get("providers") or {}))["providers"]
    except Exception as e:  # noqa: BLE001 â€” repair is best-effort, never fatal
        # Providers unreachable: leave every row for the next boot to retry.
        _repair_scope_done = False
        return {"repaired": 0, "error": str(e)}

    def _hosting_providers(model_id: str) -> list[str]:
        return [
            name
            for name, pm in catalogs.items()
            if not pm.get("error") and model_id in (pm.get("models") or [])
        ]

    # #1257 review (CodeRabbit, major): a listing ERROR is not a "does not
    # host" answer. A provider whose catalog could not be read (TLS failure
    # - newly reachable when a legacy unbound waiver no longer covers its
    # endpoint - or any transport error) was silently excluded from the host
    # set, so the repair could pin a bare id to the WRONG provider and
    # commit it: qualified rows are never rewritten by a later boot, and
    # repoint_dead_provider_pins only covers REMOVED providers. The commit
    # is one-way; an unread catalog must defer it. Defer per model: rows
    # whose hosting provider is unambiguous among the READABLE catalogs are
    # still repaired (the errored provider cannot change that answer);
    # rows that could have lived on an unread catalog stay bare for the
    # next boot, where the existing retry paths apply.
    unread = sorted(n for n, pm in catalogs.items() if pm.get("error"))

    def _deferrable(model_id: str) -> bool:
        # A row defers ONLY when an unread provider could be the row's
        # host: it shows the model (errored while listing, so its catalog
        # state is unknown), or its catalog came back EMPTY (nothing was
        # readable, so absence proves nothing). A row a READABLE provider
        # already hosts is unambiguous - the errored provider cannot
        # change that answer - so it still repairs.
        readable_hosts = _hosting_providers(model_id)
        if readable_hosts:
            return False
        for n in unread:
            pm = catalogs[n]
            models = pm.get("models") or []
            if model_id in models or not models:
                return True
        return False

    async with open_db() as db:
        repaired = 0
        found = 0
        # #383: subagent_model columns follow the same complete-or-empty
        # rule, so bare values there repair through the identical catalog
        # resolution (a scope's bare branch routes at the AMBIENT provider,
        # silently defeating the pin â€” qualify it like model itself).
        for table, cols in (
            ("conversations", ("model", "subagent_model")),
            ("agents", ("model", "subagent_model")),
        ):
            for col in cols:
                cur = await db.execute(
                    f"SELECT id, {col} AS scope FROM {table}"
                    f" WHERE {col} != '' AND {col} NOT LIKE '%::%'"
                )
                rows = await cur.fetchall()
                found += len(rows)
                for row in rows:
                    model_id = row["scope"]
                    if unread and _deferrable(model_id):
                        # Leave the bare row for the next boot: committing
                        # a provider choice an unread catalog could change
                        # is permanent (#1257 review).
                        continue
                    hosts = _hosting_providers(model_id)
                    provider = (
                        active if active in hosts
                        else (hosts[0] if len(hosts) == 1 else active)
                    )
                    if not provider:
                        # No catalogs and no active provider to fall back on:
                        # leave the row alone rather than write a value we can't
                        # stand behind (a later boot with providers reachable
                        # retries).
                        continue
                    await db.execute(
                        f"UPDATE {table} SET {col} = ? WHERE id = ?",
                        (f"{provider}::{model_id}", row["id"]),
                    )
                    repaired += 1
        await db.commit()
        return {"repaired": repaired, "found": found,
                "deferred": found - repaired, "unread": unread}


async def repoint_dead_provider_pins(removed_providers: set[str]) -> dict:
    """#1041: re-point every row pinned to a REMOVED provider at the empty
    (Default) scope. Provider removal (Settings' supported flow) deletes the
    provider entry but left every ``conversations.model`` / ``agents.model`` /
    ``agents.subagent_model`` row pointing at the dead name - every turn of
    those chats then failed with "Unknown provider '...'" forever, with no
    in-product recovery path (the #132 boot repair only qualifies BARE ids;
    qualified values are never rewritten, by design).

    The empty scope is the deliberate Default: the rail's picker then shows
    the global default and the user re-picks from there. Returns the counts
    for the log line. Idempotent: a row already re-pointed matches nothing.
    """
    if not removed_providers:
        return {"conversations": 0, "agents": 0, "agent_subagents": 0}
    # The stored pins are QUALIFIED ("provider::model") - match the prefix,
    # not the bare provider name (#1041 review: an IN ('alpha') clause
    # matches nothing because no row stores the bare name). The LIKE
    # pattern carries the trailing wildcard.
    prefixes = sorted(f"{name}::%" for name in removed_providers)
    like_clauses = " OR ".join("model LIKE ?" for _ in prefixes)
    async with open_db() as db:
        cur = await db.execute(
            f"SELECT id FROM conversations WHERE {like_clauses}", prefixes,
        )
        conv_ids = [row["id"] for row in await cur.fetchall()]
        for cid in conv_ids:
            await db.execute(
                "UPDATE conversations SET model = '', effort = '' WHERE id = ?",
                (cid,),
            )
        cur = await db.execute(
            f"SELECT id FROM agents WHERE {like_clauses}", prefixes,
        )
        agent_ids = [row["id"] for row in await cur.fetchall()]
        for aid in agent_ids:
            await db.execute(
                "UPDATE agents SET model = '' WHERE id = ?", (aid,),
            )
        cur = await db.execute(
            f"SELECT id FROM agents WHERE {like_clauses.replace('model', 'subagent_model')}",
            prefixes,
        )
        sub_ids = [row["id"] for row in await cur.fetchall()]
        for aid in sub_ids:
            await db.execute(
                "UPDATE agents SET subagent_model = '' WHERE id = ?", (aid,),
            )
        await db.commit()
    result = {"conversations": len(conv_ids), "agents": len(agent_ids),
              "agent_subagents": len(sub_ids)}
    if any(result.values()):
        logging.getLogger(__name__).info(
            "repointed dead provider pins after removal of %s: %s",
            sorted(removed_providers), result,
        )
    return result


async def migrate_workspaces(db: aiosqlite.Connection):
    """One-time, idempotent migration to the workspace-organized model.

    - Legacy rows stored workspace as '' or '.' (the old DEFAULT_WORKSPACE);
      both mean "no root directory" and become NULL (the Default group).
    - The registry is seeded from the conversations that exist (label =
      basename, last_opened_at = the workspace's most recent activity) and
      from config.json's last_workspace, so the dropdown is populated on
      first launch after upgrading.
    """
    await db.execute(
        "UPDATE conversations SET workspace = NULL WHERE workspace IN ('', '.')"
    )
    cur = await db.execute("SELECT 1 FROM workspaces WHERE path IS NULL")
    if await cur.fetchone() is None:
        # UNIQUE treats NULLs as distinct, so the Default row is guarded here
        # rather than by INSERT OR IGNORE.
        await db.execute(
            "INSERT INTO workspaces (path, label, last_opened_at)"
            " VALUES (NULL, 'Default', datetime('now'))"
        )
    # SQLite has no basename(); compute labels in Python per distinct path.
    distinct = await db.execute(
        "SELECT workspace, MAX(updated_at) FROM conversations"
        " WHERE workspace IS NOT NULL GROUP BY workspace"
    )
    for path, updated in await distinct.fetchall():
        await db.execute(
            "INSERT OR IGNORE INTO workspaces (path, label, last_opened_at)"
            " VALUES (?, ?, ?)",
            (path, basename(path), updated),
        )
    # config.json's last_workspace (durable across a wiped DB) joins the
    # registry too, so the restored selection always exists in the dropdown.
    # This seed is ONCE PER PROCESS: migrate_workspaces runs on every get_db
    # (i.e. every API call), and re-seeding per call resurrects a deleted
    # workspace whenever config.json still names it â€” the mechanism behind
    # issue #11. The durable case (restart) is covered by delete_workspace
    # clearing last_workspace when its path is removed.
    global _last_workspace_seeded
    if not _last_workspace_seeded:
        _last_workspace_seeded = True
        from backend.agent.config import load_config

        try:
            last = (load_config().get("last_workspace") or "").strip()
        except Exception:
            last = ""
        if last:
            await db.execute(
                "INSERT OR IGNORE INTO workspaces (path, label, last_opened_at) "
                "VALUES (?, ?, datetime('now'))",
                (last, basename(last)),
            )
    await db.commit()


async def list_workspaces() -> list[dict]:
    """Registry rows for the sidebar dropdown / grouped list.

    `exists` reflects the filesystem for real paths (dead paths stay listed
    but get a missing marker); Default always exists. `conversation_count`
    feeds the remove-workspace warning.
    """
    async with open_db() as db:
        cur = await db.execute(
            "SELECT w.id, w.path, w.label, w.last_opened_at, w.position,"
            " (SELECT COUNT(*) FROM conversations c"
            "  WHERE c.workspace IS w.path) AS conversation_count"
            " FROM workspaces w"
        )
        rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            if r["path"] is None:
                r["exists"] = True
            else:
                r["exists"] = os.path.isdir(r["path"])
        return rows


async def reorder_workspaces(ordered_ids: list[int]) -> None:
    """Stamp the user's manual sidebar order (#42).

    Only the listed ids get positions (list index = position). Unlisted
    rows stay NULL â€” 'never manually ordered' â€” and NULL must never be
    backfilled, or rows the user never dragged read as hand-placed.
    """
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        for i, wid in enumerate(ordered_ids):
            await db.execute(
                "UPDATE workspaces SET position = ? WHERE id = ?", (i, wid)
            )
        await db.commit()


async def get_workspace_by_path(path: str | None) -> dict | None:
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM workspaces WHERE path IS ?" if path is None
            else "SELECT * FROM workspaces WHERE path = ?",
            (path,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def upsert_workspace(path: str) -> dict:
    """Register a workspace (resolved, deduped) and touch its last_opened_at.

    Dedupe key is the resolved, case-folded path: Windows paths differing
    only in case or trailing slashes are the same folder.
    """
    async with open_db() as db:
        existing = await resolve_workspace_row(path, db)
        if existing is not None:
            await db.execute(
                "UPDATE workspaces SET last_opened_at = datetime('now')"
                " WHERE id = ?",
                (existing["id"],),
            )
            await db.commit()
            return existing | {"last_opened_at": None}
        resolved = str(Path(path).resolve())
        await db.execute(
            "INSERT INTO workspaces (path, label, last_opened_at)"
            " VALUES (?, ?, datetime('now'))",
            (resolved, basename(resolved)),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM workspaces WHERE path = ?", (resolved,)
        )
        return dict(await cur.fetchone())


async def touch_workspace(path: str | None):
    """Mark a workspace as just-used (switch or turn start)."""
    if path is None:
        return
    async with open_db() as db:
        await db.execute(
            "UPDATE workspaces SET last_opened_at = datetime('now')"
            " WHERE path = ?",
            (path,),
        )
        await db.commit()


async def delete_workspace(workspace_id: int) -> dict:
    """Remove a workspace: its conversations relocate to Default (NULL).

    Returns {'relocated': n}. Raises ValueError for the Default row.
    """
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM workspaces WHERE id = ?", (workspace_id,))
        row = await cur.fetchone()
        if row is None:
            await db.rollback()
            raise KeyError(workspace_id)
        ws = dict(row)
        if ws["path"] is None:
            await db.rollback()
            raise ValueError("the Default workspace cannot be removed")
        cur = await db.execute(
            "SELECT id FROM conversations WHERE workspace = ?", (ws["path"],)
        )
        for conversation in await cur.fetchall():
            await assert_no_active_remote_edit_lease(db, conversation["id"])
        cur = await db.execute(
            "UPDATE conversations SET workspace = NULL WHERE workspace = ?",
            (ws["path"],),
        )
        relocated = cur.rowcount
        await db.execute("DELETE FROM workspaces WHERE id = ?", (workspace_id,))
        await db.commit()
        # config.json's last_workspace is a registry seed source (migrate_workspaces
        # re-inserts it on every get_db), so if it still names the deleted path the
        # very next API call resurrects the deleted row (issue #11). Forget it.
        # Case-folded compare: the registry dedupes paths case-insensitively
        # (upsert_workspace), so C:\Proj and c:\proj are the same workspace.
        from backend.agent.config import load_config, save_config

        try:
            last = (load_config().get("last_workspace") or "").strip()
            if last.casefold() == (ws["path"] or "").strip().casefold():
                save_config({"last_workspace": ""})
        except OSError:
            pass
        return {"relocated": relocated}



# ---- Conversation CRUD ----

async def create_conversation(
    title: str = "New Task",
    workspace: str | None = None,
    chat_type: str = "chat",
    model: str | None = None,
    effort: str | None = None,
    subagent_model: str = "",
):
    """Create a conversation. model/effort: the chat's pinned scope (#51/#76).
    Blank strings are legal writes (the chat's deliberate Default); None
    stamps the current global default (drafts already carry explicit picks,
    so None is the "unspecified" path for API callers).
    subagent_model (#383): the chat's pinned sub-agent scope â€” '' (auto) is
    the normal write; an explicit value qualifies complete-or-empty like
    model does.
    #132: an explicit-but-BARE model id is qualified with the active
    provider at write time â€” the row must be self-describing, or a later
    sidebar default change silently re-routes the chat ("model not found")."""
    if model is None or effort is None:
        from backend.agent.config import load_config

        cfg = load_config()
        if model is None:
            model = cfg.get("model") or ""
        if effort is None:
            effort = cfg.get("reasoning_effort") or ""
    from backend.agent.config import qualify_model_scope

    # No provider arg: qualify_model_scope resolves the active provider
    # itself (the load_config above only ran when a default was needed).
    model = qualify_model_scope(model or "")
    subagent_model = qualify_model_scope(subagent_model or "")
    workspace = normalize_workspace(workspace)
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO conversations (title, workspace, chat_type, model, effort, subagent_model)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (title, workspace, chat_type, model, effort, subagent_model),
        )
        await db.commit()
        return cur.lastrowid


# #1106: the sidebar list reads only these columns. The wide, rarely-read
# columns (frozen_system_prompt, compaction_summary, persisted_skill_tail,
# system_prompt_override, ...) are deliberately NOT in this projection:
# SELECT * made every sidebar refresh read ~26 MiB of frozen prompt text.
# If a consumer ever needs a wide column, give it a separate single-row
# read (get_conversation) - do not widen this list again.
_CONVERSATION_LIST_COLUMNS = (
    "id, title, workspace, created_at, updated_at, chat_type, model, effort,"
    " subagent_model, session_goal, session_todos"
)


async def list_conversations():
    async with open_db() as db:
        cur = await db.execute(
            f"SELECT {_CONVERSATION_LIST_COLUMNS}"
            " FROM conversations ORDER BY updated_at DESC"
        )
        rows = [dict(r) for r in await cur.fetchall()]
        return rows


async def get_conversation(conversation_id: int) -> dict | None:
    result = await _get_conversation_row(conversation_id)
    if result is None:
        return None
    return result


# #1116: the single-row meta read. The wide columns (frozen_system_prompt,
# compaction_summary, persisted_skill_tail, system_prompt_override,
# frozen_voice_gate, compaction_watermark, ...) are deliberately NOT in this
# projection: several hot callers (the 5 s /api/agents poll's _agent_view,
# the context endpoint, the title generator, the scheduler/wake/detached
# fire paths, the turn-start scope resolution) read only these scalar
# identity/routing columns, and SELECT * made every one of those reads drag
# the frozen prompt head (25.8 MiB across rows on the live DB) through the
# page cache. If a caller ever needs a wide column, it keeps get_conversation
# - do not widen this list again.
_CONVERSATION_META_COLUMNS = (
    "id, title, workspace, created_at, updated_at, chat_type, model, effort,"
    " subagent_model, session_goal, session_todos, context_tokens,"
    " context_model, cost_spent, completion_tokens_total"
)


async def get_conversation_meta(conversation_id: int) -> dict | None:
    """The narrow single-row read: identity + routing columns only.

    Same contract as get_conversation (None when the row is gone) without
    the wide columns. Callers that need frozen_system_prompt /
    compaction_summary / persisted_skill_tail / system_prompt_override /
    compaction_watermark must use get_conversation.
    """
    async with open_db() as db:
        cur = await db.execute(
            f"SELECT {_CONVERSATION_META_COLUMNS}"
            " FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def _get_conversation_row(conversation_id: int) -> dict | None:
    """The raw row read: one SELECT."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
        )
        row = await cur.fetchone()
        result = dict(row) if row else None
        return result


async def _conversation_columns() -> set[str]:
    """The current set of conversation columns (one PRAGMA). Lets callers
    confirm a freshly-added column has landed for this process's connection,
    avoiding a stale SELECT * snapshot under concurrent shared-DB access."""
    async with open_db() as db:
        cur = await db.execute("PRAGMA table_info(conversations)")
        return {r[1] for r in await cur.fetchall()}


async def delete_conversation(conversation_id: int) -> bool:
    """Delete a conversation and all its messages (FK cascade)."""
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await assert_no_active_remote_edit_lease(db, conversation_id)
        cur = await db.execute(
            "DELETE FROM conversations WHERE id = ?", (conversation_id,)
        )
        await db.commit()
        return cur.rowcount > 0


class RemoteProtocolError(Exception):
    """A lease/revision conflict with a machine-readable protocol code."""

    def __init__(self, code: str, **details):
        self.code = code
        self.details = details
        super().__init__(code)


async def _park_cutoff_anchors(db, conversation_id: int) -> set:
    """The message ids the conversation's parked-question context
    cutoffs point at (#1299 review round 3). A snapshot replacement only
    enforces the park-boundary order guard for conversations carrying a
    stamp; without one there is nothing to preserve and any snapshot
    order commits untouched."""
    cur = await db.execute(
        "SELECT DISTINCT context_cutoff_message_id AS cutoff"
        " FROM parked_questions"
        " WHERE conversation_id = ?"
        " AND context_cutoff_message_id IS NOT NULL",
        (conversation_id,),
    )
    return {int(r["cutoff"]) for r in await cur.fetchall()}


async def assert_no_active_remote_edit_lease(db, conversation_id: int) -> None:
    """Refuse host-local writes while a remote editor holds this conversation."""

    cur = await db.execute(
        "SELECT holder_id, expires_at FROM remote_edit_leases"
        " WHERE conversation_id = ? AND expires_at > ?",
        (conversation_id, int(time.time())),
    )
    lease = await cur.fetchone()
    if lease is not None:
        raise RemoteProtocolError(
            "lease_held", holder_id=lease["holder_id"], expires_at=lease["expires_at"]
        )


async def update_conversation(conversation_id: int, *, touch_updated_at: bool = True, **fields):
    """Update allowed conversation fields (title, workspace,
    system_prompt_override, model, effort, subagent_model). #132: a bare
    model write is qualified with the active provider â€” '' stays ''
    (deliberate Default). #382: a ''/'.' workspace write is the Default
    pseudo-workspace and lands as NULL â€” a stored '' would drop the chat
    from the sidebar's NULL-matched Default group.

    touch_updated_at: whether to bump updated_at (default True). Pass
    False when the write is cosmetic (title, skill tail, freeze) and
    should not re-sort the sidebar list.
    """
    allowed = {
        "title",
        "workspace",
        "system_prompt_override",
        "frozen_system_prompt",
        "frozen_system_prompt_ws",
        "frozen_voice_gate",
        "frozen_pinned_agent",
        "persisted_skill_tail",
        "persisted_skill_tail_ws",
        "session_goal",
        "session_todos",
        "compaction_summary",
        "compaction_watermark",
        "model",
        "effort",
        "subagent_model",
    }
    updates = {
        k: normalize_workspace(v) if k == "workspace" else v
        for k, v in fields.items()
        if k in allowed and v is not None
    }
    # #844: an empty objective is the same as "no objective" — normalise it
    # to NULL so the column can never hold a meaningless empty string (the
    # loop already passes `session_goal or None`; this makes the invariant
    # hold at the write boundary regardless of caller).
    if "session_goal" in updates and not updates["session_goal"].strip():
        updates["session_goal"] = None
    # #855: an empty todo list is the same as "no checklist" — normalise to
    # NULL so the column can never hold a meaningless empty string.
    if "session_todos" in updates and not updates["session_todos"].strip():
        updates["session_todos"] = None
    if not updates:
        return False
    if updates.get("model"):
        from backend.agent.config import load_config, qualify_model_scope

        updates["model"] = qualify_model_scope(
            updates["model"], load_config().get("active_provider") or ""
        )
    if updates.get("subagent_model"):
        # #383: same complete-or-empty rule for the sub-agent scope â€” a
        # bare id would route at today's active provider forever after.
        from backend.agent.config import load_config, qualify_model_scope

        updates["subagent_model"] = qualify_model_scope(
            updates["subagent_model"], load_config().get("active_provider") or ""
        )
    sets = ", ".join(f"{k} = ?" for k in updates)

    async def _write():
        async with open_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            await assert_no_active_remote_edit_lease(db, conversation_id)
            if touch_updated_at:
                await db.execute(
                    f"UPDATE conversations SET {sets},"
                    " updated_at = datetime('now') WHERE id = ?",
                    (*updates.values(), conversation_id),
                )
            else:
                await db.execute(
                    f"UPDATE conversations SET {sets} WHERE id = ?",
                    (*updates.values(), conversation_id),
                )
            await db.commit()
        return True

    return await _retry_on_busy(_write)


async def touch_updated_at(conversation_id: int) -> None:
    """Bump the conversation's updated_at timestamp â€” used at run
    completion so the sidebar re-sorts once per run, not per message.

    Uses strftime with %f for microsecond resolution to avoid two fast
    runs finishing in the same second from colliding on sort position.
    """
    async with open_db() as db:
        await assert_no_active_remote_edit_lease(db, conversation_id)
        await db.execute(
            "UPDATE conversations SET updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?",
            (conversation_id,),
        )
        await db.commit()


async def move_conversation(conversation_id: int, target: str | None) -> dict | None:
    """Re-file a chat under another workspace (issue #8).

    The conversation row's `workspace` column is the single source of truth
    for where the chat LIVES; the turn endpoint derives each turn's working
    directory from it, so updating this row IS the move â€” the sidebar group
    and the cwd can never drift apart.

    target: the destination workspace path, or None for the Default
    pseudo-workspace (no root directory). Returns
    {"workspace": target-or-None, "target_id": registry id or None} â€”
    target_id is None when the destination is Default, which has no
    directory to register. None (chat unknown) means the caller returns 404.

    Renaming-on-move is deliberately out of scope here: if the target path
    doesn't exist on disk it is still registered (the sidebar already shows
    a âš  for dead workspaces), so the move is never silently lost.
    """
    # ''/'.' mean Default and must land as NULL, not '' (#382): the sidebar
    # groups under Default by matching the registry's NULL path.
    target = normalize_workspace(target)
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await assert_no_active_remote_edit_lease(db, conversation_id)
        cur = await db.execute(
            "SELECT id FROM conversations WHERE id = ?", (conversation_id,)
        )
        if await cur.fetchone() is None:
            await db.rollback()
            return None
        target_id: int | None = None
        if target is not None:
            # Resolve/case-fold through the same dedupe the registry uses, so
            # 'C:/Proj' and 'c:\\proj\\' land on one row and one directory.
            resolved = str(Path(target).resolve())
            existing = await resolve_workspace_row(target, db)
            if existing is None:
                await db.execute(
                    "INSERT INTO workspaces (path, label, last_opened_at)"
                    " VALUES (?, ?, datetime('now'))",
                    (resolved, basename(resolved)),
                )
                cur = await db.execute("SELECT last_insert_rowid()")
                row = await cur.fetchone()
                target_id = row[0]
                target = resolved
            else:
                target = existing["path"]
                target_id = existing["id"]
                await db.execute(
                    "UPDATE workspaces SET last_opened_at = datetime('now') WHERE id = ?",
                    (target_id,),
                )
        await db.execute(
            "UPDATE conversations SET workspace = ?,"
            " updated_at = datetime('now') WHERE id = ?",
            (target, conversation_id),
        )
        await db.commit()
        return {"workspace": target, "target_id": target_id}


async def set_conversation_usage(
    conversation_id: int, tokens: int, model: str | None
):
    """Record the context size (usage.prompt_tokens) of the latest model call
    in this conversation, plus the model id that produced it. Deliberately
    does NOT touch updated_at â€” a context readout must not re-sort the list."""
    async with open_db() as db:
        await db.execute(
            "UPDATE conversations SET context_tokens = ?, context_model = ? WHERE id = ?",
            (tokens, model, conversation_id),
        )
        await db.commit()


async def add_conversation_cost(
    conversation_id: int, cost: float, completion_tokens: int
):
    """Accumulate billed cost and output tokens for this conversation.

    cost may be None (provider didn't report it) â€” in that case only
    completion tokens are tracked. Uses atomic column increment so
    concurrent model calls within a turn don't race.
    """
    db = await get_db()
    try:
        if cost is not None:
            await db.execute(
                "UPDATE conversations SET cost_spent = COALESCE(cost_spent, 0) + ? WHERE id = ?",
                (cost, conversation_id),
            )
        await db.execute(
            "UPDATE conversations SET completion_tokens_total = COALESCE(completion_tokens_total, 0) + ? WHERE id = ?",
            (completion_tokens, conversation_id),
        )
        await db.commit()
    finally:
        await db.close()


async def add_message(
    conversation_id: int,
    role: str,
    content: str,
    tool_calls: list | None = None,
    tool_call_id: str | None = None,
    images: list | None = None,
    attachments: list | None = None,
    sub_agent_transcript: dict | None = None,
    say: str | None = None,
    say_is_fallback: bool | None = None,
    meta: dict | None = None,
    duration_ms: int | None = None,
):
    # #1058: never persist an assistant tool call with malformed
    # arguments — replay would poison every later resume.
    sanitized_tool_calls = (
        _sanitize_tool_calls(tool_calls) if (role == "assistant" and tool_calls) else tool_calls
    )

    async def _write():
        async with open_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            await assert_no_active_remote_edit_lease(db, conversation_id)
            cur = await db.execute(
                "INSERT INTO messages (conversation_id, role, content, tool_calls,"
                " tool_call_id, images, attachments, sub_agent_transcript, say,"
                " say_is_fallback, meta, duration_ms)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    conversation_id,
                    role,
                    content,
                    json.dumps(sanitized_tool_calls) if sanitized_tool_calls else None,
                    tool_call_id,
                    json.dumps(images) if images else None,
                    json.dumps(attachments) if attachments else None,
                    json.dumps(sub_agent_transcript) if sub_agent_transcript else None,
                    say,
                    # #230: attribution flag â€” True when the persisted `say` line
                    # is the heuristic fallback rather than a model <say> briefing.
                    1 if say_is_fallback else (0 if say_is_fallback is not None else None),
                    json.dumps(meta) if meta else None,
                    duration_ms,
                ),
            )
            await db.commit()
            return cur.lastrowid

    return await _retry_on_busy(_write)


def repair_tool_call_args(tc: dict) -> dict:
    """Return `tc` with parseable arguments (#1232).

    Unparseable arguments come back as the #1058 placeholder string; valid
    ones come back untouched (the same object). This is THE one repair
    shape, shared by the persist sanitizer, the live loop's malformed-args
    branch, and the history replay: a --jinja llama.cpp parses history
    tool_calls[].arguments at request INGRESS, so every request a
    conversation can produce must carry parseable args - not just its
    stored rows. Non-string arguments repair too (the provider contract is
    a JSON *string*); the pre-#1232 persist path kept them verbatim.

    #1233 review round 2: an EMPTY arguments string repairs to "{}" - a
    streamed call whose argument deltas never arrived keeps arguments:"",
    and json.loads("") raises like any other malformed string, so without
    a dedicated empty branch the repair would send the truncated
    placeholder for a call that merely carried no arguments. The decode
    seams only ever accepted "" through their `or "{}"` fallback (which
    also feeds execution), so the provider's ingress parser - which sees
    the raw string in history - still refuses it. RecursionError joins
    JSONDecodeError: a legacy row like
    '{"x":' + '[' * 2000 blows the C decoder's stack instead of raising
    JSONDecodeError, and the replay seam must placeholder that row, not
    die (every resume of the conversation would die with it).
    """
    args = (tc.get("function") or {}).get("arguments")
    if isinstance(args, str):
        try:
            json.loads(args)
            if args:
                return tc
        except (json.JSONDecodeError, RecursionError):
            pass
        if not args:
            fn = tc.get("function") or {}
            log.warning(
                "tool_call_args_empty_repair_empty_object: %s id=%s",
                fn.get("name"), tc.get("id"),
            )
            return {
                **tc,
                "function": {**fn, "arguments": "{}"},
            }
    fn = tc.get("function") or {}
    log.warning(
        "tool_call_args_unparseable_repair_placeholder: %s id=%s",
        fn.get("name"), tc.get("id"),
    )
    return {
        **tc,
        "function": {
            **fn,
            "arguments": (
                "{\"error\": \"tool arguments were unparseable or truncated "
                "before persist\"}"
            ),
        },
    }


def _sanitize_tool_calls(raw: list) -> list:
    """Drop tool calls whose arguments are not valid JSON (#1058).

    The local loop already tolerates malformed arguments at execution time
    (the call records an error result), but the ROW it persists carries the
    malformed call verbatim, and every later resume replays it to the
    provider, which rejects the whole request: a 500 "Failed to parse tool
    call arguments as JSON" that no resume can escape. A call whose
    arguments string does not parse is therefore stored with a well-formed
    placeholder instead; the live loop is unaffected (it reads the in-memory
    tool_calls, not the row), and replay stays valid: the assistant call is
    answered by its tool-result row exactly as before.

    #1232: the per-call repair lives in repair_tool_call_args, so the live
    loop and the history replay share the exact same repaired shape.
    """
    return [repair_tool_call_args(tc) for tc in raw]


async def _refill_remote_messages(db, host_id: str, conversation_id: str, messages: list[dict]) -> None:
    """Replace all cached messages for a remote conversation."""
    await db.execute(
        "DELETE FROM remote_messages WHERE host_id=? AND conversation_id=?",
        (host_id, conversation_id),
    )
    for position, message in enumerate(messages):
        await db.execute(
            "INSERT INTO remote_messages(host_id, conversation_id, message_id, position, payload) VALUES (?, ?, ?, ?, ?)",
            (host_id, conversation_id, str(message.get("id", position)), position,
             json.dumps(message)),
        )


async def upsert_remote_conversation(host_id: str, conversation: dict, messages: list[dict]) -> None:
    """Replace one cached remote transcript atomically; IDs are host-scoped."""
    cid = str(conversation["id"])
    async with open_db() as db:
        await db.execute("BEGIN")
        cur = await db.execute(
            "SELECT sync_status FROM remote_conversations WHERE host_id=? AND conversation_id=?",
            (host_id, cid),
        )
        existing = await cur.fetchone()
        # Never replace a durable local commit intent with a background refresh.
        if existing is not None and existing["sync_status"] == "pending":
            await db.commit()
            return
        await db.execute(
            """INSERT INTO remote_conversations
               (host_id, conversation_id, title, workspace, updated_at, revision, sync_status)
               VALUES (?, ?, ?, ?, ?, ?, 'synced')
               ON CONFLICT(host_id, conversation_id) DO UPDATE SET
                 title=excluded.title, workspace=excluded.workspace,
                 updated_at=excluded.updated_at, revision=excluded.revision,
                 sync_status='synced'""",
            (host_id, cid, conversation.get("title", "New Task"),
             conversation.get("workspace"), conversation.get("updated_at", ""),
             str(conversation.get("revision", ""))),
        )
        await _refill_remote_messages(db, host_id, cid, messages)
        await db.commit()


async def queue_remote_commit(
    host_id: str, conversation_id: str, base_revision: str,
    conversation: dict, messages: list[dict], commit_id: str | None = None,
) -> str:
    """Persist a full snapshot before network I/O so ambiguous failures are retryable."""
    import secrets

    cid = str(conversation_id)
    commit_id = commit_id or secrets.token_urlsafe(24)
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "INSERT INTO remote_pending_commits(host_id, conversation_id, commit_id, base_revision, conversation_json, messages_json) VALUES (?, ?, ?, ?, ?, ?)",
            (host_id, cid, commit_id, base_revision, json.dumps(conversation), json.dumps(messages)),
        )
        await db.execute(
            "UPDATE remote_conversations SET title=?, workspace=?, sync_status='pending' WHERE host_id=? AND conversation_id=?",
            (conversation.get("title", "New Task"), conversation.get("workspace"), host_id, cid),
        )
        await _refill_remote_messages(db, host_id, cid, messages)
        await db.commit()
        return commit_id


async def pending_remote_commits(host_id: str, conversation_id: str | None = None) -> list[dict]:
    async with open_db() as db:
        sql = "SELECT * FROM remote_pending_commits WHERE host_id=?"
        params: tuple = (host_id,)
        if conversation_id is not None:
            sql += " AND conversation_id=?"
            params += (str(conversation_id),)
        sql += " ORDER BY created_at, commit_id"
        cur = await db.execute(sql, params)
        rows = [dict(row) for row in await cur.fetchall()]
        for row in rows:
            row["conversation"] = json.loads(row.pop("conversation_json"))
            row["messages"] = json.loads(row.pop("messages_json"))
        return rows


async def acknowledge_remote_commit(host_id: str, conversation_id: str, commit_id: str, revision: str) -> bool:
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "DELETE FROM remote_pending_commits WHERE host_id=? AND conversation_id=? AND commit_id=?",
            (host_id, str(conversation_id), commit_id),
        )
        if cur.rowcount:
            if revision:
                await db.execute(
                    "UPDATE remote_conversations SET revision=?, sync_status='synced' WHERE host_id=? AND conversation_id=?",
                    (revision, host_id, str(conversation_id)),
                )
            else:
                await db.execute(
                    "UPDATE remote_conversations SET sync_status='synced' WHERE host_id=? AND conversation_id=?",
                    (host_id, str(conversation_id)),
                )
        await db.commit()
        return cur.rowcount > 0


async def list_remote_conversations(host_id: str) -> list[dict]:
    async with open_db() as db:
        cur = await db.execute(
            "SELECT host_id, conversation_id, title, workspace, updated_at, revision, sync_status FROM remote_conversations WHERE host_id=? ORDER BY updated_at DESC",
            (host_id,),
        )
        return [dict(row) for row in await cur.fetchall()]


def _revision_token(counter: int) -> str:
    return f"r:{counter}"


async def acquire_remote_edit_lease(
    conversation_id: int, revision: str, holder_id: str = ""
) -> dict:
    """Atomically check the revision and acquire a bounded host-side lease."""
    import secrets

    lease_seconds = 120
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT remote_revision_counter FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        conversation = await cur.fetchone()
        if conversation is None:
            await db.rollback()
            raise RemoteProtocolError("conversation_not_found")
        from backend.agent.loop import agent_is_running
        if agent_is_running(conversation_id):
            await db.rollback()
            raise RemoteProtocolError("lease_held", holder_id="host-local-agent")
        current_revision = _revision_token(conversation["remote_revision_counter"])
        if revision != current_revision:
            await db.rollback()
            raise RemoteProtocolError(
                "stale_revision", current_revision=current_revision,
                provided_revision=revision,
            )
        now = int(time.time())
        cur = await db.execute(
            "SELECT holder_id, expires_at FROM remote_edit_leases"
            " WHERE conversation_id = ? AND expires_at > ?",
            (conversation_id, now),
        )
        active = await cur.fetchone()
        if active is not None:
            await db.rollback()
            raise RemoteProtocolError(
                "lease_held", holder_id=active["holder_id"],
                expires_at=active["expires_at"],
            )
        token = secrets.token_urlsafe(32)
        expires_at = now + lease_seconds
        await db.execute(
            "INSERT INTO remote_edit_leases(conversation_id, lease_token, holder_id, expires_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT(conversation_id) DO UPDATE SET"
            " lease_token=excluded.lease_token, holder_id=excluded.holder_id,"
            " expires_at=excluded.expires_at",
            (conversation_id, token, holder_id, expires_at),
        )
        await db.commit()
        return {"lease_token": token, "expires_at": expires_at,
                "revision": current_revision, "lease_seconds": lease_seconds}


async def renew_remote_edit_lease(conversation_id: int, lease_token: str) -> dict:

    lease_seconds = 120
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        cur = await db.execute(
            "SELECT expires_at FROM remote_edit_leases"
            " WHERE conversation_id = ? AND lease_token = ? AND expires_at > ?",
            (conversation_id, lease_token, now),
        )
        if await cur.fetchone() is None:
            await db.rollback()
            raise RemoteProtocolError("lease_invalid_or_expired")
        # #1021: re-check the local-run guard here too. The acquire-side
        # guard refuses a lease while a local agent run holds the
        # conversation, but a run that STARTED after the lease was held
        # (the local claim checks only the lease side) would otherwise
        # renew + commit straight through it and clobber the run's rows.
        # Refusing the renewal ends the remote turn (the runner treats a
        # lost renewal as fatal), which is the documented exclusion.
        from backend.agent.loop import agent_is_running
        if agent_is_running(conversation_id):
            await db.rollback()
            raise RemoteProtocolError("lease_held", holder_id="host-local-agent")
        expires_at = now + lease_seconds
        await db.execute(
            "UPDATE remote_edit_leases SET expires_at = ? WHERE conversation_id = ?",
            (expires_at, conversation_id),
        )
        await db.commit()
        return {"lease_token": lease_token, "expires_at": expires_at,
                "lease_seconds": lease_seconds}


async def release_remote_edit_lease(conversation_id: int, lease_token: str) -> bool:
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT lease_token, expires_at FROM remote_edit_leases WHERE conversation_id = ?",
            (conversation_id,),
        )
        lease = await cur.fetchone()
        if lease is None:
            await db.commit()
            return False
        if lease["lease_token"] != lease_token or lease["expires_at"] <= int(time.time()):
            await db.rollback()
            raise RemoteProtocolError("lease_invalid_or_expired")
        await db.execute(
            "DELETE FROM remote_edit_leases WHERE conversation_id = ?",
            (conversation_id,),
        )
        await db.commit()
        return True


async def get_remote_conversation_snapshot(conversation_id: int) -> dict | None:
    async with open_db() as db:
        await db.execute("BEGIN")
        cur = await db.execute(
            "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
        )
        row = await cur.fetchone()
        if row is None:
            return None
        conversation = dict(row)
        conversation["revision"] = _revision_token(
            conversation.pop("remote_revision_counter")
        )
        cur = await db.execute(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        )
        messages = [dict(item) for item in await cur.fetchall()]
        for message in messages:
            for field in ("tool_calls", "images", "sub_agent_transcript"):
                raw = message.get(field)
                message[field] = json.loads(raw) if raw else ([] if field == "images" else None)
        return {"conversation": conversation, "messages": messages,
                "revision": conversation["revision"]}


async def commit_remote_conversation(
    conversation_id: int,
    *,
    lease_token: str,
    revision: str,
    commit_id: str,
    conversation: dict,
    messages: list[dict],
) -> dict:
    """Validate lease+revision and atomically replace a snapshot exactly once."""
    import hashlib

    request = {"revision": revision, "conversation": conversation, "messages": messages}
    request_hash = hashlib.sha256(
        json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        # #1299 review round 3 (CodeRabbit): read the parked-cutoff
        # anchors before the replace so the order guard below can refuse
        # a snapshot that would reallocate a post-park row below the
        # boundary a stamp must not cross.
        cutoff_anchors = await _park_cutoff_anchors(db, conversation_id)
        cur = await db.execute(
            "SELECT request_hash, response_json FROM remote_conversation_commits"
            " WHERE conversation_id = ? AND commit_id = ?",
            (conversation_id, commit_id),
        )
        previous = await cur.fetchone()
        if previous is not None:
            if previous["request_hash"] != request_hash:
                await db.rollback()
                raise RemoteProtocolError("commit_id_reused")
            result = json.loads(previous["response_json"])
            result["replayed"] = True
            await db.commit()
            return result

        cur = await db.execute(
            "SELECT remote_revision_counter FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        conv = await cur.fetchone()
        if conv is None:
            await db.rollback()
            raise RemoteProtocolError("conversation_not_found")
        now = int(time.time())
        cur = await db.execute(
            "SELECT lease_token, expires_at FROM remote_edit_leases"
            " WHERE conversation_id = ?",
            (conversation_id,),
        )
        active = await cur.fetchone()
        if active is None or active["lease_token"] != lease_token or active["expires_at"] <= now:
            await db.rollback()
            raise RemoteProtocolError("lease_invalid_or_expired")
        # #1021: the commit is the destructive step (it replaces the
        # transcript rows). Re-check the local-run guard so a remote
        # snapshot can never land under a running local agent run: the
        # refusal keeps the commit durable-queued (the runner's pending
        # path) and it replays after the local run releases the claim.
        from backend.agent.loop import agent_is_running
        if agent_is_running(conversation_id):
            await db.rollback()
            raise RemoteProtocolError("lease_held", holder_id="host-local-agent")
        current_revision = _revision_token(conv["remote_revision_counter"])
        if revision != current_revision:
            await db.rollback()
            raise RemoteProtocolError(
                "stale_revision", current_revision=current_revision,
                provided_revision=revision,
            )

        fields = {field: conversation[field] for field in ("title", "workspace") if field in conversation}
        if fields:
            sets = ", ".join(f"{field} = ?" for field in fields)
            await db.execute(
                f"UPDATE conversations SET {sets}, updated_at = datetime('now') WHERE id = ?",
                (*fields.values(), conversation_id),
            )
        await db.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))
        normalized_ids = []
        for message in messages:
            try:
                candidate = int(message.get("id"))
                if candidate <= 0 or str(candidate) != str(message.get("id")):
                    raise ValueError
                normalized_ids.append(candidate)
            except (TypeError, ValueError):
                normalized_ids.append(None)
        keep_ids = (
            all(mid is not None for mid in normalized_ids)
            and normalized_ids == sorted(set(normalized_ids))
        )
        # old-id -> allocated-host-id map for messages whose incoming id
        # was not a host id (#1299 parked-cutoff remap).
        id_remap: dict[str, int] = {}
        if keep_ids and normalized_ids:
            placeholders = ",".join("?" for _ in normalized_ids)
            cur = await db.execute(
                f"SELECT 1 FROM messages WHERE id IN ({placeholders}) LIMIT 1",
                normalized_ids,
            )
            # IDs colliding with another conversation cannot be preserved;
            # let SQLite allocate host-local IDs instead of failing the commit.
            keep_ids = await cur.fetchone() is None
        # #1299 review round 3 (CodeRabbit): the reallocation hands out
        # host ids in SNAPSHOT order, so a post-park row positioned
        # BEFORE a pre-park row lands below the pre-park row's new id -
        # and the rebuilt boundary (the highest surviving pre-park id)
        # would then admit that post-park row into the resumed run's
        # replay. The bot's shape: cutoff 2, snapshot [turn-9, 1] - the
        # post-park turn-9 reallocates to id 3, the pre-park row 1 to
        # id 4, and a boundary of 4 lets turn-9 ride in. Refuse any
        # snapshot where a pre-park row (integer key <= an anchor) is
        # positioned after a post-park row (a `turn-N` string key, or an
        # integer key above the anchor). The runner appends post-park
        # rows after the retained pre-park rows, so valid clients never
        # hit the refusal; snapshots without a stamp are never guarded.
        if cutoff_anchors:
            # #1299 review round 4 (CodeRabbit): an ID-less message is a
            # post-park row by definition - the allocator hands it a
            # FRESH host id, so it can never be a retained pre-park row.
            # The order guard therefore treats an ID-less row as
            # post-park ONLY when a pre-park row follows it: that shape
            # reallocates the post-park row BELOW the pre-park row's new
            # id and the rebuilt boundary admits it into the resumed
            # run's replay. An ID-less row AFTER the pre-park rows (the
            # legal append shape) stays untouched.
            for anchor_id in cutoff_anchors:
                seen_postpark = False
                seen_idless = False
                for pos, message in enumerate(messages):
                    raw = message.get("id")
                    if raw is None:
                        seen_idless = True
                        continue
                    raw_str = str(raw)
                    is_int = raw_str.isdigit()
                    is_prepark = is_int and int(raw_str) <= anchor_id
                    is_postpark = (not is_int) or int(raw_str) > anchor_id
                    if is_postpark:
                        seen_postpark = True
                    elif is_prepark:
                        if seen_postpark or seen_idless:
                            await db.rollback()
                            raise RemoteProtocolError(
                                "snapshot_message_order", index=pos)
        for index, message in enumerate(messages):
            role = message.get("role")
            if role not in ("user", "assistant", "tool", "system"):
                await db.rollback()
                raise RemoteProtocolError("invalid_message_role", index=index)
            columns = ("conversation_id, role, content, tool_calls, tool_call_id,"
                       " images, sub_agent_transcript, duration_ms")
            values = [
                conversation_id, role, message.get("content", ""),
                json.dumps(message["tool_calls"]) if message.get("tool_calls") is not None else None,
                message.get("tool_call_id"),
                json.dumps(message["images"]) if message.get("images") else None,
                json.dumps(message["sub_agent_transcript"]) if message.get("sub_agent_transcript") else None,
                message.get("duration_ms"),
            ]
            if keep_ids:
                columns = "id, " + columns
                values.insert(0, normalized_ids[index])
            if message.get("created_at"):
                columns += ", created_at"
                values.append(message["created_at"])
            placeholders = ", ".join("?" for _ in values)
            cur = await db.execute(
                f"INSERT INTO messages ({columns}) VALUES ({placeholders})", values
            )
            # #1299 review (CodeRabbit): track the allocated host id for a
            # snapshot message whose incoming id was not a host id (a
            # remote turn appends `turn-N` strings). The map remaps the
            # parked cutoff below so an id reallocation cannot orphan it.
            if not keep_ids and message.get("id") is not None:
                allocated = cur.lastrowid
                if allocated is not None:
                    id_remap[str(message.get("id"))] = int(allocated)
        if id_remap:
            # #1299: this snapshot reallocated ids - a parked cutoff
            # stamped under the old numbering could filter out the whole
            # original context at answer time. The stamp is remapped ONLY
            # when its anchor row was reallocated (the cutoff id appears
            # as a snapshot key); a cutoff whose row survived with its id
            # keeps its value. When the anchor row is GONE from the
            # snapshot, the stamp is rebuilt to a SAFE boundary, never
            # NULLed: a NULL stamp drops the answer-time filter and lets
            # post-park snapshot messages (the remote turn's own output)
            # ride into the resumed run's context (CodeRabbit review,
            # round 2). Surviving pre-park rows (old id <= old cutoff)
            # bound the replay at the highest remapped id among them; if
            # NO pre-park row survived, the boundary is 0 - the parked
            # context is gone, and post-park messages must never
            # fabricate it (empty context; the question + answer still
            # resume the run). NULL stays reserved for the pre-#1296
            # unbounded-tail fallback.
            incoming_ids = {str(m.get("id")) for m in messages if m.get("id") is not None}
            # Snapshot rows that kept their ORIGINAL integer id (they were
            # inserted as-is because keep_ids held for them): the
            # safe-boundary candidates when a cutoff anchor went missing.
            # A reallocated row's original id lives in id_remap; a kept
            # row's id is its own.
            kept_ids = {
                int(m["id"]) for m in messages
                if m.get("id") is not None and str(m.get("id")).isdigit()
            }
            cur = await db.execute(
                "SELECT id, context_cutoff_message_id FROM parked_questions"
                " WHERE conversation_id = ? AND status = 'parked'"
                " AND context_cutoff_message_id IS NOT NULL",
                (conversation_id,),
            )
            for prow in await cur.fetchall():
                old_cutoff = int(prow["context_cutoff_message_id"])
                if str(old_cutoff) in id_remap:
                    await db.execute(
                        "UPDATE parked_questions SET context_cutoff_message_id = ?"
                        " WHERE id = ?",
                        (id_remap[str(old_cutoff)], prow["id"]),
                    )
                    continue
                if str(old_cutoff) in incoming_ids:
                    continue  # anchor kept its id: the stamp is still exact
                # Anchor absent from a reallocated snapshot: rebuild the
                # boundary from the surviving pre-park rows - kept original
                # ids at or below the old cutoff, plus any reallocated
                # pre-park row's new id.
                surviving = (
                    [i for i in kept_ids if i <= old_cutoff]
                    + [new_id for old_id, new_id in id_remap.items()
                       if old_id.isdigit() and int(old_id) <= old_cutoff]
                )
                if surviving:
                    new_cutoff = max(surviving)
                else:
                    # No pre-park row survived the snapshot: the context is
                    # gone. 0 excludes every surviving (post-park) row.
                    new_cutoff = 0
                await db.execute(
                    "UPDATE parked_questions SET context_cutoff_message_id = ?"
                    " WHERE id = ?",
                    (new_cutoff, prow["id"]),
                )
        await db.execute(
            "UPDATE conversations SET updated_at = datetime('now'),"
            " remote_revision_counter = remote_revision_counter + 1,"
            # #1035: the snapshot replace deletes the rows a local compaction
            # fold watermarked. The fold's contract ('the message rows
            # themselves are never edited') no longer holds once the rows are
            # replaced, so the fold state is reconciled HERE: clear the
            # summary + watermark (the snapshot is the new truth) instead of
            # letting a stale watermark drop the committed rows from replay
            # and inject a summary of deleted rows. A later fold can re-fire
            # on the new transcript.
            " compaction_summary = NULL, compaction_watermark = NULL"
            " WHERE id = ?",
            (conversation_id,),
        )
        cur = await db.execute(
            "SELECT remote_revision_counter FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        new_revision = _revision_token((await cur.fetchone())["remote_revision_counter"])
        result = {"ok": True, "commit_id": commit_id, "revision": new_revision,
                  "message_count": len(messages), "replayed": False}
        await db.execute(
            "INSERT INTO remote_conversation_commits"
            "(conversation_id, commit_id, request_hash, response_json) VALUES (?, ?, ?, ?)",
            (conversation_id, commit_id, request_hash,
             json.dumps(result, sort_keys=True, separators=(",", ":"))),
        )
        await db.commit()
        return result


async def get_remote_messages(host_id: str, conversation_id: str) -> list[dict] | None:
    async with open_db() as db:
        cur = await db.execute(
            "SELECT payload FROM remote_messages WHERE host_id=? AND conversation_id=? ORDER BY position",
            (host_id, str(conversation_id)),
        )
        rows = await cur.fetchall()
        if not rows:
            cur = await db.execute(
                "SELECT 1 FROM remote_conversations WHERE host_id=? AND conversation_id=?",
                (host_id, str(conversation_id)),
            )
            return [] if await cur.fetchone() else None
        return [json.loads(row["payload"]) for row in rows]


async def get_last_user_message(conversation_id: int) -> str | None:
    """The text of the most recent user message (#439): the match corpus
    for LoRA auto-apply - what the user typed, not what the model
    composed. None when the conversation has no user rows (the caller
    then matches nothing). Attachment scaffolding is stripped downstream
    (loras._match_text)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT content FROM messages"
            " WHERE conversation_id = ? AND role = 'user'"
            " ORDER BY id DESC LIMIT 1",
            (conversation_id,),
        )
        row = await cur.fetchone()
        return (row["content"] if row else None) or None


async def get_messages(conversation_id: int):
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            if r["tool_calls"]:
                r["tool_calls"] = json.loads(r["tool_calls"])
            r["images"] = json.loads(r["images"]) if r.get("images") else []
            # #142: structured text attachments (parsed for the UI and for
            # load_history's re-inlining; None when the row has none).
            r["attachments"] = (
                json.loads(r["attachments"]) if r.get("attachments") else None
            )
            # Transcript snapshots ride along for the UI but are NOT replayed
            # into model context (load_history never reads this column).
            r["sub_agent_transcript"] = (
                json.loads(r["sub_agent_transcript"])
                if r.get("sub_agent_transcript")
                else None
            )
            # #198: structural tag parsed for the UI (e.g. a scheduled
            # fire's user row -> {"agent_prompt": true}); None when absent.
            r["meta"] = json.loads(r["meta"]) if r.get("meta") else None
        return rows


async def get_message_rows_lazy(conversation_id: int):
    """#1207 review: the transcript rows WITHOUT the UI-only payloads.

    Same rows, same order as ``get_messages`` - but ``sub_agent_transcript``
    is left as the raw column string (never json-decoded). The sub-agent
    transcript is a UI snapshot that replay never reads, and on a long
    turn it is the biggest column in the table; decoding it on every
    per-step transcript read made the scan cost grow with the transcript
    size. The engine's row consumers (round grouping, the fold renderer,
    the security scan) never read it; a consumer that needs it decodes
    the column itself.

    Every other column is decoded exactly as ``get_messages`` decodes it -
    the estimation-relevant ones (tool_calls, images, attachments) and
    ``meta`` (the fold renderer mirrors the steer frame from it).

    #1208 review: the column is now excluded from the SELECT itself, not
    just left undecoded - ``SELECT *`` still FETCHED and materialized the
    snapshot bytes on every per-step read, and with one snapshot added
    per delegation the cumulative fetch grew quadratically over a turn.
    """
    async with open_db() as db:
        cur = await db.execute(
            "SELECT id, conversation_id, role, content, tool_calls,"
            " tool_call_id, images, attachments, say, say_is_fallback,"
            " meta, duration_ms, created_at"
            " FROM messages WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            if r["tool_calls"]:
                r["tool_calls"] = json.loads(r["tool_calls"])
            r["images"] = json.loads(r["images"]) if r.get("images") else []
            r["attachments"] = (
                json.loads(r["attachments"]) if r.get("attachments") else None
            )
            r["meta"] = json.loads(r["meta"]) if r.get("meta") else None
        return rows


# #1115: how many rows of rejection headroom one candidate window carries
# (see search_all_workspaces). A named constant so the bound is legible
# at every use site.
_WINDOW_MULTIPLIER = 10


def _build_fts_query(query: str):
    """Build the FTS5 query string and fuzzy fallback for a user query."""
    query = str(query or "").strip()
    words = query.split()
    fts_query = '"' + query.replace('"', '""') + '"'
    fuzzy_query = None
    if all(len(w) >= 3 for w in words):
        groups = []
        for w in words:
            raw_tris = [w[i:i+3] for i in range(len(w) - 2)]
            escaped_tris = [f'"{t.replace(chr(34), chr(34)+chr(34))}"' for t in raw_tris]
            groups.append("(" + " OR ".join(escaped_tris) + ")")
        fuzzy_query = " AND ".join(groups)
    return query, words, fts_query, fuzzy_query


def _make_excerpt(row, query, words):
    """Build an excerpt dict from a search result row."""
    fields = (
        ("content", row["content"] or ""),
        ("tool_calls", row["tool_calls"] or ""),
        ("tool_call_id", row["tool_call_id"] or ""),
        ("sub_agent_transcript", row["sub_agent_transcript"] or ""),
    )
    literal_target = None
    word_target = None
    first_nonempty = None
    for field, value in fields:
        text = str(value)
        if not text:
            continue
        if first_nonempty is None:
            first_nonempty = (field, text, 0)
        pos = text.casefold().find(query.casefold())
        if pos >= 0:
            literal_target = (field, text, pos)
            break
        for w in words:
            wpos = text.casefold().find(w.casefold())
            if wpos >= 0:
                if word_target is None:
                    word_target = (field, text, wpos)
                break
    target = literal_target or word_target or first_nonempty
    if target is None:
        return None
    field, text, pos = target
    start, end_ = max(0, pos - 160), min(len(text), pos + len(query) + 160)
    excerpt = text[start:end_]
    if start:
        excerpt = "…" + excerpt
    if end_ < len(text):
        excerpt += "…"
    result = {
        "message_id": row["id"],
        "role": row["role"],
        "field": field,
        "excerpt": excerpt,
    }
    if "conversation_id" in row.keys():
        result["conversation_id"] = row["conversation_id"]
    if "title" in row.keys():
        result["conversation_title"] = row["title"]
    return result


async def search_conversation_history(
    conversation_id: int, query: str, max_results: int = 10
) -> dict:
    """FTS5 trigram search over all textual transcript fields.

    Trigram tokenization supports substring queries ('EXECUT' finds
    'EXECUTORS'), multi-term queries, and single-typo tolerance.
    Results are ranked by relevance (more matches rank higher).
    The response shape is identical to the original LIKE-based search.
    """
    query, words, fts_query, fuzzy_query = _build_fts_query(query)
    if not query:
        return {"error": "query must not be empty"}
    try:
        max_results = max(1, min(int(max_results or 10), 100))
    except (TypeError, ValueError):
        max_results = 10

    ranked_sql = (
        "SELECT m.id, m.role, m.content, m.tool_calls, m.tool_call_id, "
        "m.sub_agent_transcript, conversation_search_index.rank "
        "FROM conversation_search_index "
        "JOIN messages m ON m.id = conversation_search_index.rowid "
        "WHERE conversation_search_index MATCH ? "
        "AND m.conversation_id = ? "
        "ORDER BY conversation_search_index.rank ASC"
    )
    async with open_db() as db:
        candidates = []
        stopped = False
        for match_query in (fts_query, fuzzy_query):
            if match_query is None or match_query == '""':
                continue
            cur = await db.execute(ranked_sql, (match_query, conversation_id))
            while len(candidates) <= max_results:
                row = await cur.fetchone()
                if row is None:
                    break
                excerpt = _make_excerpt(row, query, words)
                if excerpt is not None:
                    candidates.append(excerpt)
                    placed = True
                else:
                    placed = False
                if not placed:
                    break
            await cur.close()
            if len(candidates) > max_results:
                stopped = True
            if candidates:
                break

    # Strip conversation metadata for backward-compat single-chat results
    matches = []
    for m in candidates[:max_results]:
        matches.append({
            "message_id": m["message_id"],
            "role": m["role"],
            "field": m["field"],
            "excerpt": m["excerpt"],
        })
    return {
        "matches": matches,
        "count": len(matches),
        "truncated": stopped,
    }


async def search_conversations_in_workspace(
    workspace: str, query: str, max_results: int = 10
) -> dict:
    """FTS5 search across all conversations in a workspace.

    Results include the conversation title and ID so callers can
    identify the source conversation. Supports the same query forms
    as search_conversation_history.
    """
    query, words, fts_query, fuzzy_query = _build_fts_query(query)
    if not query:
        return {"error": "query must not be empty"}
    try:
        max_results = max(1, min(int(max_results or 10), 100))
    except (TypeError, ValueError):
        max_results = 10

    # Normalize workspace path so callers pass '' or '.' (matches Default
    # workspace, stored as NULL)
    normalized = normalize_workspace(workspace)

    # Filter by workspace through a join on conversations: no per-id
    # placeholder list (SQLite caps bound variables; large workspaces
    # would exceed it), and the conversation ids need not be fetched.
    ws_filter = "c.workspace IS NULL" if normalized is None else "c.workspace = ?"
    ranked_sql = f"""
        SELECT m.id, m.conversation_id, c.title, m.role, m.content,
               m.tool_calls, m.tool_call_id, m.sub_agent_transcript,
               conversation_search_index.rank
        FROM conversation_search_index
        JOIN messages m ON m.id = conversation_search_index.rowid
        JOIN conversations c ON c.id = m.conversation_id
        WHERE conversation_search_index MATCH ?
          AND {ws_filter}
        ORDER BY conversation_search_index.rank ASC
    """
    search_queries = []
    if fts_query and fts_query != '""':
        search_queries.append(fts_query)
    if fuzzy_query:
        search_queries.append(fuzzy_query)

    candidates = []
    stopped = False
    async with open_db() as db:
        for sq in search_queries:
            if stopped or candidates:
                break
            bind = (sq,) if normalized is None else (sq, normalized)
            cur = await db.execute(ranked_sql, bind)
            while len(candidates) <= max_results:
                row = await cur.fetchone()
                if row is None:
                    break
                excerpt = _make_excerpt(row, query, words)
                if excerpt is not None:
                    candidates.append(excerpt)
                else:
                    break
            await cur.close()
            if len(candidates) > max_results:
                stopped = True

    return {
        "matches": candidates[:max_results],
        "count": len(candidates[:max_results]),
        "truncated": stopped,
    }


async def search_all_workspaces(query: str, max_results: int = 10) -> dict:
    """FTS5 search across all conversations in all workspaces.

    The human's search reach is genuinely global — unlike the agent
    workspace-scoped tool, this searches every conversation the human
    has ever had. Results are classified by kind (chat / tool /
    sub-agent) via the matched field and role columns.
    """
    query, words, fts_query, fuzzy_query = _build_fts_query(query)
    if not query:
        return {"error": "query must not be empty"}
    try:
        max_results = max(1, min(int(max_results or 10), 100))
    except (TypeError, ValueError):
        max_results = 10

    # No workspace filter — all conversations. Join on conversations
    # for title, but do not filter by workspace.
    #
    # #1115: the LIMIT lives in the SQL, not in Python. Without it,
    # SQLite materializes and rank-sorts the ENTIRE match set before
    # the first row is read (measured on the live DB: a fuzzy trigram
    # query matching 258k rows cost 4.8 s to fetch whole, vs ~0.4 s
    # with the limit pushed down). The window is a bounded multiple of
    # max_results so the early-break loop below can still advance past
    # a rejected candidate; when a window fills without overflowing the
    # result set, the next window resumes after it (OFFSET).
    ranked_sql = """
        SELECT m.id, m.conversation_id, c.title, m.role, m.content,
               m.tool_calls, m.tool_call_id, m.sub_agent_transcript,
               conversation_search_index.rank
        FROM conversation_search_index
        JOIN messages m ON m.id = conversation_search_index.rowid
        JOIN conversations c ON c.id = m.conversation_id
        WHERE conversation_search_index MATCH ?
        ORDER BY conversation_search_index.rank ASC, m.id ASC
        LIMIT ? OFFSET ?
    """
    search_queries = []
    if fts_query and fts_query != '""':
        search_queries.append(fts_query)
    if fuzzy_query:
        search_queries.append(fuzzy_query)

    # Bounded candidate window per leg, and a hard cap on the number of
    # windows: a leg that rejects candidates window after window (or a
    # match set of fully-empty-text rows) must not page through the whole
    # set - each OFFSET window re-runs the rank sort, so unbounded paging
    # would be quadratic where the old single streaming scan was linear.
    # _WINDOW_MULTIPLIER rows of rejection headroom is generous: the
    # excerpt check rejects only fully-empty-text rows (96 of 287k on the
    # live DB), so one window almost always fills with candidates.
    window = max_results * _WINDOW_MULTIPLIER
    max_windows = 4
    candidates = []
    stopped = False
    async with open_db() as db:
        for sq in search_queries:
            if stopped or candidates:
                break
            # Restrict to transcript content fields; conversation_id is
            # indexed but we don't want numeric queries matching IDs
            # instead of actual message content.
            match_expr = f"{{content tool_calls tool_call_id sub_agent_transcript}} : ({sq})"
            offset = 0
            exhausted = False
            windows = 0
            while not exhausted and windows < max_windows:
                windows += 1
                cur = await db.execute(
                    ranked_sql, (match_expr, window, offset),
                )
                window_rows = 0
                while window_rows < window:
                    row = await cur.fetchone()
                    if row is None:
                        # The match set ended inside this window.
                        exhausted = True
                        break
                    window_rows += 1
                    excerpt = _make_excerpt(row, query, words)
                    if excerpt is not None:
                        candidates.append(excerpt)
                        if len(candidates) > max_results:
                            stopped = True
                            break
                await cur.close()
                if stopped:
                    break
                if exhausted:
                    break
                offset += window

    # Classify each result by kind: chat, tool, or sub-agent
    matches = []
    for m in candidates[:max_results]:
        kind = _classify_result_kind(m)
        matches.append({**m, "kind": kind})

    return {
        "matches": matches,
        "count": len(matches),
        "truncated": stopped,
    }


def _classify_result_kind(match: dict) -> str:
    """Classify a search result by the kind of content it matched."""
    field = match.get("field", "")
    if field == "sub_agent_transcript":
        return "sub-agent"
    if field in ("tool_calls", "tool_call_id") or match.get("role") == "tool":
        return "tool"
    return "chat"


# Related workspaces configuration (per-workspace, stored in app_meta).
# Keys use the normalized workspace form so a configured relation always
# matches the workspace string conversations are stored under.
def _related_ws_key(workspace: str) -> str:
    return f"related_workspaces:{normalize_workspace(workspace) or ''}"


async def get_related_workspaces(workspace: str) -> list[str]:
    """Get the list of related workspace paths for a workspace."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT value FROM app_meta WHERE key = ?",
            (_related_ws_key(workspace),)
        )
        row = await cur.fetchone()
        if row is None:
            return []
        try:
            value = json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            return []
        # Only a list of strings is meaningful; anything else (corrupted
        # or hand-edited row) degrades to "no related workspaces".
        if not isinstance(value, list):
            return []
        return [v for v in value if isinstance(v, str)]


async def set_related_workspaces(workspace: str, related: list[str]) -> None:
    """Set the list of related workspace paths for a workspace."""
    async with open_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)",
            (_related_ws_key(workspace), json.dumps(related))
        )
        await db.commit()

# ---- Scheduled agents (issue #41) ----

AGENT_FIELDS = (
    "workspace", "name", "prompt", "schedule_type", "schedule_spec",
    "approval_policy", "say_mode",
    "model", "effort", "subagent_model", "memory_enabled",
    "allow_ask_user", "retention",
    "notify_on_success", "enabled", "conversation_id",
    "next_fire_at", "last_fired_at", "last_finished_at", "last_status",
    # #1265: goal mode columns (goal_completed resets when the goal text
    # changes - enforced in update_agent below).
    "goal", "goal_completed",
)


async def create_agent_pair(agent_fields: dict, *, title: str | None = None) -> dict:
    """#1315: create the agent row AND its pinned chat as ONE unit.

    The write-path invariants (#382 normalize_workspace, the agent/chat
    pair, chat_type='agent') live HERE, in code - the only supported way
    to produce an agent+chat pair. Both callers (POST /api/agents and the
    agent_chat helper tool) go through this, so no surface can reintroduce
    the ghost-workspace failure mode (a hand-written workspace write that
    vanishes the chat from the sidebar).

    `agent_fields` must carry the agent columns EXCEPT conversation_id
    (that is set here from the new chat row); `workspace` is normalized
    identically on both rows before either insert. `title` defaults to the
    agent's name (the pinned chat's title).

    Returns the fresh agent row. On failure nothing commits (the chat
    insert precedes the agent insert inside one transaction)."""
    from backend.agent.config import qualify_model_scope

    # The two rows carry the workspace differently, exactly as
    # api_agents_add did before this helper existed: the CONVERSATIONS
    # row stores the #382-normalized value (NULL = Default, the sidebar
    # contract), the AGENTS row stores '' for Default (its workspace
    # column is NOT NULL; '' is the Default pseudo-workspace there).
    workspace = normalize_workspace(agent_fields.get("workspace"))
    # #1321 review: qualify a bare model/subagent_model scope HERE - the
    # helper is the single enforcement point for the write-path invariants,
    # so both rows get complete-or-empty scopes before either insert (the
    # API path qualified them at its caller before this helper existed).
    # qualify_model_scope returns a bare id when no active provider is
    # configured, so the scope is complete whenever a provider exists.
    agent_fields = {
        **agent_fields,
        "workspace": workspace if workspace is not None else "",
        "model": qualify_model_scope(agent_fields.get("model") or ""),
        "subagent_model": qualify_model_scope(
            agent_fields.get("subagent_model") or ""
        ),
        "conversation_id": None,  # set below; never from the caller
    }
    title = (title or agent_fields.get("name") or "").strip() or "Agent Chat"
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                "INSERT INTO conversations (title, workspace, chat_type, model, effort, subagent_model)"
                " VALUES (?, ?, 'agent', ?, ?, ?)",
                (
                    title,
                    workspace,
                    agent_fields.get("model") or "",
                    agent_fields.get("effort") or "",
                    qualify_model_scope(agent_fields.get("subagent_model") or ""),
                ),
            )
            conv_id = cur.lastrowid
            agent_fields["conversation_id"] = conv_id
            allowed = {"id", *AGENT_FIELDS}
            fields = {k: v for k, v in agent_fields.items() if k in allowed}
            cols = ", ".join(fields)
            marks = ", ".join("?" for _ in fields)
            await db.execute(
                f"INSERT INTO agents ({cols}) VALUES ({marks})",
                tuple(fields.values()),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        cur = await db.execute("SELECT * FROM agents WHERE id = ?", (fields["id"],))
        return dict(await cur.fetchone())


async def create_agent(fields: dict) -> dict:
    """Insert one agent row; returns it as a dict. `id` is required."""
    allowed = {"id", *AGENT_FIELDS}
    fields = {k: v for k, v in fields.items() if k in allowed}
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    async with open_db() as db:
        await db.execute(
            f"INSERT INTO agents ({cols}) VALUES ({marks})", tuple(fields.values())
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM agents WHERE id = ?", (fields["id"],))
        return dict(await cur.fetchone())


async def list_agents(workspace: str | None = None) -> list[dict]:
    async with open_db() as db:
        if workspace is None:
            cur = await db.execute("SELECT * FROM agents ORDER BY created_at")
        else:
            cur = await db.execute(
                "SELECT * FROM agents WHERE workspace = ? ORDER BY created_at",
                (workspace,),
            )
        return [dict(r) for r in await cur.fetchall()]


async def get_agent(agent_id: str) -> dict | None:
    async with open_db() as db:
        cur = await db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_agent_for_conversation(conversation_id: int) -> dict | None:
    """The scheduled agent that owns a pinned chat, or None (#51/#76).

    Agent chats' model/effort resolve through their agent at send time and
    their header selectors write through to the agent, so the agent's
    values ARE the chat's."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM agents WHERE conversation_id = ?", (conversation_id,)
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def conversation_has_pinned_agent(conversation_id: int | None) -> bool:
    """#1315: does this conversation carry a pinned agent? The schema-side
    gate for the timer/goal tools - a plain chat (or a sub-agent run) never
    sees their schemas, so the model is never invited to call a tool that
    would refuse. Best-effort by contract: an unreadable row resolves to
    False (the executor guard is the gate, not this read)."""
    if conversation_id is None:
        return False
    try:
        async with open_db() as db:
            cur = await db.execute(
                "SELECT 1 FROM agents WHERE conversation_id = ? LIMIT 1",
                (conversation_id,),
            )
            return (await cur.fetchone()) is not None
    except Exception:
        return False


async def update_agent(agent_id: str, fields: dict) -> dict | None:
    """Merge-update allowed columns; bumps updated_at. Returns the fresh row.

    #1265 settled decision 1: changing or clearing the goal TEXT resets
    the completion flag - a new or different goal is open work again.
    Writing goal_completed alone (the completion tool's path) never
    resets it. #1291 review: the comparison happens INSIDE the UPDATE
    (CASE WHEN goal != ?) against the STORED value - a pre-read here
    could go stale between the read and the write (two concurrent
    writers), and a stale read would keep goal_completed=1 from a
    different goal. An explicit goal_completed in the same write wins
    (the completion tool's path never resets)."""
    fields = {k: v for k, v in fields.items() if k in AGENT_FIELDS}
    if not fields:
        return await get_agent(agent_id)
    explicit_completed = "goal_completed" in fields
    parts: list[str] = []
    args: list = []
    for key, value in fields.items():
        if key == "goal" and not explicit_completed:
            # The reset compares the STORED goal inside the UPDATE.
            parts.append(
                "goal = ?, goal_completed = "
                "CASE WHEN goal != ? THEN 0 ELSE goal_completed END"
            )
            args.extend([value, value])
        else:
            parts.append(f"{key} = ?")
            args.append(value)
    sets = ", ".join(parts)
    async with open_db() as db:
        await db.execute(
            f"UPDATE agents SET {sets}, updated_at = datetime('now') WHERE id = ?",
            (*args, agent_id),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def complete_goal_if_unchanged(agent_id: str, goal_text: str) -> bool:
    """Mark the goal completed ONLY while the stored goal still equals the
    text the caller checked (#1291 review, Minor): a concurrent owner edit
    between the read and this write would otherwise complete the
    REPLACEMENT goal. The comparison lives in the UPDATE's WHERE clause,
    so a stale completion refuses instead of marking wrong work done.
    Returns True when the flag was set, False when the goal changed."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE agents SET goal_completed = 1,"
            " updated_at = datetime('now')"
            " WHERE id = ? AND goal = ?",
            (agent_id, goal_text),
        )
        await db.commit()
        return cur.rowcount > 0


async def delete_agent(agent_id: str) -> bool:
    async with open_db() as db:
        cur = await db.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        await db.commit()
        return cur.rowcount > 0


async def list_instructions(agent_id: str) -> list[dict]:
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM agent_instructions WHERE agent_id = ? ORDER BY id",
            (agent_id,),
        )
        return [dict(r) for r in await cur.fetchall()]


async def add_instruction(agent_id: str, content: str) -> dict:
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO agent_instructions (agent_id, content) VALUES (?, ?)",
            (agent_id, content),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM agent_instructions WHERE id = ?", (cur.lastrowid,)
        )
        return dict(await cur.fetchone())


async def update_instruction(instruction_id: int, content: str) -> bool:
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE agent_instructions SET content = ? WHERE id = ?",
            (content, instruction_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def delete_instruction(instruction_id: int) -> bool:
    async with open_db() as db:
        cur = await db.execute(
            "DELETE FROM agent_instructions WHERE id = ?", (instruction_id,)
        )
        await db.commit()
        return cur.rowcount > 0



# ------------------------------------------------- agent event inbox (#1261)

async def add_agent_event(
    source: str, source_id: str, agent_id: str, payload: str,
    trust: str = "internal",
) -> dict:
    """Append ONE inbox event (producer-assigned dedupe: re-appending the
    same (agent_id, source_id) is a no-op that returns the existing row,
    so a crashed drain replay never double-processes). The payload is
    prompt text - it flows into the drain run as explicit prompt text and
    never widens any other read."""
    async with open_db() as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO agent_events"
            " (source, source_id, agent_id, payload, trust) VALUES (?, ?, ?, ?, ?)",
            (source, source_id, agent_id, payload, trust),
        )
        await db.commit()
        if cur.rowcount == 0:
            cur = await db.execute(
                "SELECT * FROM agent_events WHERE agent_id = ? AND source_id = ?",
                (agent_id, source_id),
            )
            return dict(await cur.fetchone())
        cur = await db.execute(
            "SELECT * FROM agent_events WHERE id = ?", (cur.lastrowid,)
        )
        return dict(await cur.fetchone())


async def get_agent_events(agent_id: str) -> list[dict]:
    """Every event for an agent, oldest first (dead letters are queryable
    rows - the quiet dead-letter surfacing is rows + log lines, no UI)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM agent_events WHERE agent_id = ? ORDER BY id", (agent_id,)
        )
        return [dict(r) for r in await cur.fetchall()]


async def get_pending_events(
    agent_id: str, max_attempts: int, oneshot: bool | None = None
) -> list[dict]:
    """The pending events eligible for a drain, in creation order. An event
    that already burned `max_attempts` failed attempts is skipped: it is
    re-claimable (a crash mid-drain must not strand it) but never drained
    again - the drain's settle marks it `dead` instead. `oneshot` selects
    the same batch shapes claim_pending_events uses.

    A per-event retry due time (#1261 review) gates the automatic scan:
    an event with `retry_after` in the future is NOT selected, so the
    written backoff is an effective retry control (the agent clock slot
    alone could not stop the next tick from re-draining a failed batch).
    Events with no retry time (fresh wake/run-now/slot arrivals) are
    always eligible - the gate never blocks new work."""
    where = "agent_id = ? AND state = 'pending' AND attempts < ?"
    args: list = [agent_id, max_attempts]
    if oneshot is True:
        where += " AND source_id LIKE 'run_now_oneshot:%'"
    elif oneshot is False:
        where += " AND source_id NOT LIKE 'run_now_oneshot:%'"
    # The manual-only gate (#1261 review): a row carrying manual_required
    # is NEVER selectable by any automatic path, whatever its retry_after
    # says - the gate does not expire.
    where += " AND manual_required = 0"
    where += (
        " AND (retry_after IS NULL OR retry_after <= datetime('now'))"
    )
    async with open_db() as db:
        cur = await db.execute(
            f"SELECT * FROM agent_events WHERE {where} ORDER BY id", args
        )
        return [dict(r) for r in await cur.fetchall()]


async def claim_pending_events(
    agent_id: str, oneshot: bool | None = None
) -> list[dict]:
    """Atomically bump the attempts of every eligible pending event and
    return the claimed batch. The bump-before-run is the crash posture: an
    event whose run dies mid-flight is re-drained by the next tick (its
    attempt is already spent), and after MAX_EVENT_ATTEMPTS total attempts
    the settle path marks the batch `dead`.

    Selection AND increment run inside ONE `BEGIN IMMEDIATE` write
    transaction (#1261 review): two overlapping drains can no longer both
    select the same rows and double-increment past the cap - the second
    transaction waits for the first, and the guarded UPDATE re-checks the
    attempt cap per row.

    `oneshot` selects the batch shape (#1261): True claims only the
    one_shot events (a paused agent's only drainable work), False claims
    only the regular events, None claims everything eligible."""
    where = "agent_id = ? AND state = 'pending' AND attempts < ?"
    args: list = [agent_id, MAX_EVENT_ATTEMPTS]
    if oneshot is True:
        where += " AND source_id LIKE 'run_now_oneshot:%'"
    elif oneshot is False:
        where += " AND source_id NOT LIKE 'run_now_oneshot:%'"
    # The retry gate mirrors get_pending_events (#1261 review): a
    # not-yet-due event is never claimed either. The manual-only gate
    # mirrors it too: a manual_required row is never claimed by any
    # automatic path - the gate does not expire.
    where += " AND manual_required = 0"
    where += (
        " AND (retry_after IS NULL OR retry_after <= datetime('now'))"
    )
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            f"SELECT id, attempts FROM agent_events WHERE {where}", args
        )
        rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            # Guarded re-check inside the write transaction: the cap holds
            # even if another connection committed between our SELECT and
            # this UPDATE (the row lock serialises them).
            await db.execute(
                "UPDATE agent_events"
                " SET attempts = attempts + 1, updated_at = datetime('now')"
                " WHERE id = ? AND attempts < ?",
                (r["id"], MAX_EVENT_ATTEMPTS),
            )
        await db.commit()
        ids = [r["id"] for r in rows]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        cur = await db.execute(
            f"SELECT * FROM agent_events WHERE id IN ({marks}) ORDER BY id", ids
        )
        return [dict(r) for r in await cur.fetchall()]


async def settle_pending_events(event_ids: list[int], state: str) -> None:
    """Settle a claimed batch: 'drained' once its run completes
    successfully, 'dead' at the attempt cap (one log line per dead letter
    is the caller's job)."""
    if not event_ids:
        return
    async with open_db() as db:
        marks = ",".join("?" * len(event_ids))
        await db.execute(
            f"UPDATE agent_events SET state = ?, updated_at = datetime('now')"
            f" WHERE id IN ({marks})",
            (state, *event_ids),
        )
        await db.commit()


async def retire_pending_events(agent_id: str) -> int:
    """#1314: retire EVERY pending event of an agent without draining -
    returns the count retired. Created agents fire on the restored v1
    direct-fire path, so their inbox is not a live surface: legacy rows
    produced before the restoration (and any producer aimed at a created
    agent) settle 'dead' quiet here instead of draining under the v2
    posture. The drain machinery itself is untouched for #1318."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT id FROM agent_events"
            " WHERE agent_id = ? AND state = 'pending'",
            (agent_id,),
        )
        ids = [r["id"] for r in await cur.fetchall()]
    if not ids:
        return 0
    await settle_pending_events(ids, "dead")
    return len(ids)


async def set_events_retry_after(event_ids: list[int], due: datetime) -> None:
    """Park events behind a per-event retry due time (#1261 review): the
    automatic scan (get_pending_events / claim_pending_events) skips them
    until `due`. A manual press clears the park via
    clear_events_retry_park."""
    if not event_ids:
        return
    # SQLite-canonical format (#1261 review): datetime('now') renders as
    # 'YYYY-MM-DD HH:MM:SS' (space separator, UTC), so the due time must
    # be stored in the SAME shape - a T-separated string sorts BEFORE any
    # space-separated 'now' ('T' > ' '), which would keep the event
    # parked forever. Callers pass a tz-aware local datetime; strip the
    # offset and convert to UTC wall time before formatting.
    due_utc = due.astimezone(timezone.utc) if due.tzinfo else due
    due_iso = due_utc.strftime("%Y-%m-%d %H:%M:%S")
    async with open_db() as db:
        marks = ",".join("?" * len(event_ids))
        await db.execute(
            f"UPDATE agent_events SET retry_after = ?, updated_at = datetime('now')"
            f" WHERE id IN ({marks})",
            (due_iso, *event_ids),
        )
        await db.commit()


async def clear_events_retry_park(agent_id: str, oneshot_only: bool = False) -> None:
    """A manual one_shot press renews the single-run grant (#1261 review):
    clear the retry park AND the manual-only gate on the agent's one_shot
    events so a failed one-shot becomes eligible again WITHOUT the
    automatic scan ever re-admitting it on its own."""
    where = "agent_id = ? AND (retry_after IS NOT NULL OR manual_required = 1)"
    args: list = [agent_id]
    if oneshot_only:
        where += " AND source_id LIKE 'run_now_oneshot:%'"
    async with open_db() as db:
        await db.execute(
            f"UPDATE agent_events"
            f" SET retry_after = NULL, manual_required = 0,"
            f" updated_at = datetime('now') WHERE {where}",
            args,
        )
        await db.commit()


async def set_events_manual_required(event_ids: list[int]) -> None:
    """Mark events manual-only (#1261 review): a failed one-shot settles
    into this NON-EXPILING gate - the automatic scan and claim skip it
    forever, whatever any retry_after says. Only a manual re-press
    (clear_events_retry_park) re-admits it."""
    if not event_ids:
        return
    async with open_db() as db:
        marks = ",".join("?" * len(event_ids))
        await db.execute(
            f"UPDATE agent_events SET manual_required = 1,"
            f" updated_at = datetime('now') WHERE id IN ({marks})",
            event_ids,
        )
        await db.commit()


# ------------------------------------------------- parked questions (#1263)


async def settle_parked_arrivals(
    agent_id: str, event_ids: list[int],
    oneshot_ids: list[int] | None = None,
) -> list[int]:
    """#1298 review: settle a batch whose run PARKED a question
    mid-batch. The run executed and asked ONE question - only the
    OLDEST arrival (the parked question's origin) retires 'drained':
    the answer's resume event continues THAT grant. Events after it
    were never handled (the run ended at the ask) and are NOT retired:
    they stay pending behind the spent-budget retry horizon, so a new
    manual press re-admits them and no automatic scan double-runs work
    the inbox is already holding.

    The kept arrivals are UNHANDLED: their claim bump is returned (the
    same unclaim_agent_events refund the refusal branch uses) - a park
    is not an attempt against work the run never reached, and repeated
    parks must not exhaust a kept arrival's budget into the cap where
    manual renewal (which clears the retry gates but not `attempts`)
    cannot bring it back.

    `oneshot_ids` (#1298 review round 2 + #1295 review round 8): the
    kept arrivals among these event ids ALSO carry the NON-EXPILING
    manual_required gate - the same shape the one-shot failure path
    uses. A 1440-minute `retry_after` alone would let the automatic
    scan re-admit the event once the horizon passes; a spent one-shot
    grant must never become an unattended retry. The gate is PER
    EVENT: a MIXED batch (regular + one-shot arrivals) still gates
    its retained one-shot arrivals by their own source ids - a pause
    landing after the claim must never turn them into unattended
    retries. The manual rearm (clear_events_retry_park) clears the
    gate."""
    if not event_ids:
        return []
    async with open_db() as db:
        cur = await db.execute(
            "SELECT id FROM agent_events WHERE id IN (%s) ORDER BY id"
            % ",".join("?" * len(event_ids)),
            event_ids,
        )
        ordered = [int(r["id"]) for r in await cur.fetchall()]
        if not ordered:
            return []
        origin, kept = ordered[0], ordered[1:]
        await db.execute(
            "UPDATE agent_events SET state = 'drained',"
            " updated_at = datetime('now') WHERE id = ?",
            (origin,),
        )
        if kept:
            # SQLite-canonical 'YYYY-MM-DD HH:MM:SS' (space separator,
            # UTC) - the same shape set_events_retry_after writes, so
            # the due time sorts AFTER datetime('now') correctly.
            due_iso = (datetime.now(timezone.utc)
                       + timedelta(minutes=1440)).strftime(
                           "%Y-%m-%d %H:%M:%S")
            marks = ",".join("?" * len(kept))
            await db.execute(
                f"UPDATE agent_events SET retry_after = ?,"
                f" updated_at = datetime('now')"
                f" WHERE id IN ({marks}) AND state = 'pending'",
                (due_iso, *kept),
            )
            # The claim bump is returned: the run never reached these
            # arrivals, so the park does not spend their budget.
            await db.execute(
                f"UPDATE agent_events"
                f" SET attempts = MAX(attempts - 1, 0)"
                f" WHERE id IN ({marks}) AND state = 'pending'",
                kept,
            )
            # Non-expiling manual-only gate, PER EVENT (#1295 review
            # round 8): only the kept one-shot arrivals carry it - the
            # automatic scan and claim never re-admit a spent one-shot
            # grant, whatever the retry horizon says or what shape the
            # rest of the batch had. A manual press clears it.
            oneshot_kept = [
                i for i in kept if oneshot_ids and i in oneshot_ids]
            if oneshot_kept:
                om = ",".join("?" * len(oneshot_kept))
                await db.execute(
                    f"UPDATE agent_events SET manual_required = 1,"
                    f" updated_at = datetime('now')"
                    f" WHERE id IN ({om}) AND state = 'pending'",
                    oneshot_kept,
                )
        await db.commit()
    return kept


async def add_parked_question(
    conversation_id: int, agent_id: str | None, call_id: str,
    question: str, origin_source_id: str | None = None,
    context_cutoff_message_id: int | None = None,
) -> dict:
    """Persist one parked question row (the ask_user args as JSON).

    Written at ask time for EVERY run kind (issue #1263 ruling 1): the
    row is the durable mirror of the in-memory wait - a live run's row
    resolves on the normal answer/cancel paths, and a crash mid-wait
    leaves the row standing so the card and answer path resume it on
    reopen. Multiple parked questions per conversation are allowed
    (one row per call_id).

    `context_cutoff_message_id` (#1296) stamps the park-time message
    boundary: the answer-time replayed context reads only messages with
    id <= the cursor, so another run's post-park messages never ride
    into the resumed run's context (#1263 ruling 2). NULL (rows written
    before #1296, or a failed boundary read) falls back to the current
    unbounded tail - never a crash."""
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO parked_questions"
            " (conversation_id, agent_id, call_id, question, origin_source_id,"
            "  context_cutoff_message_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (conversation_id, agent_id, call_id, question, origin_source_id,
             context_cutoff_message_id),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM parked_questions WHERE id = ?", (cur.lastrowid,)
        )
        return dict(await cur.fetchone())


async def get_parked_question(conversation_id, call_id: str) -> dict | None:
    """One parked row by (conversation, call_id) - the answer path's
    lookup. `conversation_id` rides the caller's key type (local
    numeric ids; remote conversations are keyed by their opaque string
    in the in-memory registry, but the durable row is local-only)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM parked_questions"
            " WHERE conversation_id = ? AND call_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (conversation_id, call_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_parked_row_by_id(row_id: int) -> dict | None:
    """One parked row by its primary key (#1292 review round 3):
    the drain's resume-event guard reads the row a `park:{row_id}`
    event was produced for - the (conversation, call_id) pair is not
    carried on the event row."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM parked_questions WHERE id = ?", (row_id,))
        r = await cur.fetchone()
        return dict(r) if r is not None else None


async def get_parked_question_by_conv(conversation_id: int) -> dict | None:
    """The conversation's still-`parked` row (the card-hydration read):
    the newest parked row for the conversation, or None when nothing is
    parked. Answered/cancelled rows never hydrate a card."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM parked_questions"
            " WHERE conversation_id = ? AND status = 'parked'"
            " ORDER BY id DESC LIMIT 1",
            (conversation_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_parked_questions(conversation_id: int) -> list[dict]:
    """Every parked row for a conversation (card hydration + the
    cancel-resolution sweep)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM parked_questions"
            " WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        )
        return [dict(r) for r in await cur.fetchall()]


async def claim_parked_row(row_id: int, answer: str | None = None) -> dict | None:
    """Flip a parked row to `claimed` (#1292 review) - the guarded
    winner of a concurrent-answer race, taken BEFORE the resume event
    is produced. The claim pins one submission as the row's answer:
    competing answers and cancellations both match nothing here, and
    the eventual settlement stamps the claimer's answer text beside the
    event its own payload built - the retained text and the resume
    payload can never come from different submissions.

    The winning flip STAMPS the answer text in the SAME statement
    (#1292 review round 2): an interruption between the claim and the
    settle leaves a RECOVERABLE claim - the stranded row already
    carries the answer, so the boot recovery can re-produce its resume
    event without the text.

    Round 6 (CodeRabbit): the claim also stamps `claim_at` - the
    recovery grace window measures from the CLAIM, not the park time,
    so an old question claimed by a live answer task is never
    recovery-eligible inside the window. Returns the claimed row, or
    None when this call lost the race."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE parked_questions SET status = 'claimed', answer = ?,"
            " claim_at = datetime('now')"
            " WHERE id = ? AND status = 'parked'",
            (answer, row_id),
        )
        await db.commit()
        if cur.rowcount == 0:
            return None
        cur = await db.execute(
            "SELECT * FROM parked_questions WHERE id = ?", (row_id,))
        r = await cur.fetchone()
        return dict(r) if r is not None else None


async def get_claimed_parked_questions(
        older_than_seconds: int | None = None,
    ) -> list[dict]:
    """Every still-`claimed` parked row (#1292 review round 2) - the
    stranded-claim surface the recovery sweeps: a claim whose process
    died (or whose task was cancelled) between the claim commit and the
    settle flip.

    `older_than_seconds` (#1292 review round 5, CodeRabbit): the periodic
    recovery sweep passes a grace window so a claim that is only seconds
    old belongs to a LIVE answer task and is left alone - its own settle
    (or its cancellation cleanup) owns the row. Round 6 (CodeRabbit):
    the window measures from the CLAIM timestamp (`claim_at`), not the
    park time - a question parked long ago whose claim committed moments
    ago is not recovery-eligible, closing the claim-to-registration race.
    The boot recovery passes None: at startup nothing can be live."""
    where = "status = 'claimed'"
    args: list = []
    if older_than_seconds is not None:
        where += (" AND answered_at IS NULL"
                  " AND COALESCE(claim_at, created_at)"
                  " <= datetime('now', ?)")
        args.append(f"-{int(older_than_seconds)} seconds")
    async with open_db() as db:
        cur = await db.execute(
            f"SELECT * FROM parked_questions WHERE {where} ORDER BY id", args)
        return [dict(r) for r in await cur.fetchall()]


async def settle_parked_row_answered(row_id: int, resume_event_id: int | None,
                                     answer: str | None) -> bool:
    """ONE-statement atomic settle of a `claimed` row to `answered`
    (#1292 review round 4): status, timestamp, event pointer AND answer
    text land in a SINGLE UPDATE guarded on status = 'claimed'. Two
    callers need this shape:

      - the drain-claim recovery (a cancel raced the answer's settle
        AFTER the drain's row re-read - the answer is owed its resume
        event; the flip and the pointer stamp cannot interleave with a
        rival cancel), and
      - the answer task's cancellation cleanup, which must settle the
        row `answered` ONLY when it also knows the event state - a
        plain settle without an event is what strands the answer.

    Returns True when THIS call settled it (a rival cancel that already
    retired the row matches nothing)."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE parked_questions SET status = 'answered',"
            " answered_at = datetime('now'), resume_event_id = ?, answer = ?"
            " WHERE id = ? AND status = 'claimed'",
            (resume_event_id, answer, row_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def recover_claimed_parked_row(row_id: int,
                                     resume_event_id: int | None = None) -> bool:
    """Settle a stranded `claimed` row to `answered` WITHOUT touching
    `answer` or `answered_at` (#1292 review round 2): the boot recovery
    re-produces the resume event from the stamped answer first, and
    only a successfully produced event settles the row - stamping the
    event pointer the recovery just created. Guarded on
    status = 'claimed' only - a row a live answerer is concurrently
    settling is left to that settle."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE parked_questions SET status = 'answered',"
            " resume_event_id = ?"
            " WHERE id = ? AND status = 'claimed'",
            (resume_event_id, row_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def settle_parked_question(row_id: int, status: str,
                                 resume_event_id: int | None = None,
                                 answer: str | None = None) -> bool:
    """Flip a parked row to `answered` / `cancelled` (guarded: only a
    still-`parked` or still-`claimed` row moves, so two concurrent
    answers cannot both claim the row - `claimed` is the pre-event
    winner's hold, see claim_parked_row). `answered_at` stamps on
    the flip. `answer` (#1292)
    durably stamps the answer text on an `answered` flip - the row is
    then the durable record of question AND answer, not just a pointer
    to the resume event's payload. True when THIS call settled it."""
    async with open_db() as db:
        if status == "answered":
            cur = await db.execute(
                "UPDATE parked_questions SET status = ?, answered_at = datetime('now'),"
                " resume_event_id = ?, answer = ?"
                " WHERE id = ? AND status IN ('parked', 'claimed')",
                (status, resume_event_id, answer, row_id),
            )
        else:
            # Round 5 (CodeRabbit): a cancelled flip retires STILL-PARKED
            # rows only. A `claimed` row carries the claim-stamped answer -
            # the user's answer already landed - and only the claim path
            # knows whether its resume event exists, so a plain cancelled
            # flip here would ERASE that answer (answer = NULL) and strand
            # the resume. The claimed shape belongs to the claim path
            # (the cancel sweep's preservation branch, or the tick's
            # recovery sweep): this settle matches nothing on it and the
            # row stays claimed with its stamped text.
            cur = await db.execute(
                "UPDATE parked_questions SET status = ?, answer = NULL"
                " WHERE id = ? AND status = 'parked'",
                (status, row_id),
            )
        await db.commit()
        return cur.rowcount > 0


async def unclaim_agent_events(event_ids: list[int]) -> None:
    """Refusal settlement (#1261 review): a refused admission never
    executed, so its claim bump is returned - the events stay pending and
    a later tick/arrival retries them WITHOUT charging the refusal as an
    attempt. Only ids whose row is still 'pending' are touched; a
    concurrently settled row is left alone."""
    if not event_ids:
        return
    async with open_db() as db:
        marks = ",".join("?" * len(event_ids))
        await db.execute(
            f"UPDATE agent_events"
            f" SET attempts = MAX(attempts - 1, 0), updated_at = datetime('now')"
            f" WHERE id IN ({marks}) AND state = 'pending'",
            event_ids,
        )
        await db.commit()


# ---- Follow-up timers (#1262) ----

TIMER_MAX_DEPTH = 5
TIMER_PENDING_CAP = 10
TIMER_NOTE_MAX_CHARS = 2000


async def add_timer(
    creator_agent_id: str, target_agent_id: str, fire_at: str, note: str,
    depth: int = 0,
) -> dict:
    """Insert one pending follow-up timer row WITHOUT the cap check (the
    raw insert; tests and internal callers). Production admissions go
    through `add_timer_with_cap`, which checks the cap atomically."""
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO timers (creator_agent_id, target_agent_id, fire_at,"
            " note, depth) VALUES (?, ?, ?, ?, ?)",
            (creator_agent_id, target_agent_id, fire_at, note, depth),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM timers WHERE id = ?", (cur.lastrowid,)
        )
        return dict(await cur.fetchone())


async def add_timer_with_cap(
    creator_agent_id: str, target_agent_id: str, fire_at: str, note: str,
    depth: int = 0,
) -> dict | None:
    """#1262 review: the pending-cap check and the insert run in ONE
    `BEGIN IMMEDIATE` write transaction - the write lock is held before
    the count, so two concurrent set_followup calls for the same creator
    can no longer both count under the cap and both insert. Returns the
    new row, or None when the cap is already reached (the caller refuses
    with the standard cap error). Creator-based accounting is unchanged:
    a cross-agent timer charges the CREATOR's cap."""
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT COUNT(*) FROM timers"
            " WHERE creator_agent_id = ? AND state = 'pending'",
            (creator_agent_id,),
        )
        pending = int((await cur.fetchone())[0])
        if pending >= TIMER_PENDING_CAP:
            await db.rollback()
            return None
        cur = await db.execute(
            "INSERT INTO timers (creator_agent_id, target_agent_id, fire_at,"
            " note, depth) VALUES (?, ?, ?, ?, ?)",
            (creator_agent_id, target_agent_id, fire_at, note, depth),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM timers WHERE id = ?", (cur.lastrowid,)
        )
        return dict(await cur.fetchone())


async def count_pending_timers(agent_id: str) -> int:
    """The creator's pending-timer count - the abuse-bound accounting (#1262
    "decision 8): the tool caller owns the timer, however aimed, so a
    "cross-agent timer charges the CREATOR's cap."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM timers"
            " WHERE creator_agent_id = ? AND state = 'pending'", (agent_id,)
        )
        return int((await cur.fetchone())[0])


async def get_timer(timer_id: int) -> dict | None:
    async with open_db() as db:
        cur = await db.execute("SELECT * FROM timers WHERE id = ?", (timer_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def list_pending_timers(agent_id: str) -> list[dict]:
    """The caller's OWN pending timers (#1262 decision 9), oldest first -
    "including cross-agent ones the caller created (the creator owns them)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM timers WHERE creator_agent_id = ?"
            " AND state = 'pending' ORDER BY fire_at, id", (agent_id,)
        )
        return [dict(r) for r in await cur.fetchall()]


async def cancel_timer(timer_id: int, creator_agent_id: str) -> bool:
    """Cancel ONE of the caller's own pending timers (#1262 decision 9).
    "Returns True when a pending row flipped to 'cancelled'; False when the
    "timer is missing, not the caller's, or no longer pending."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE timers SET state = 'cancelled',"
            " updated_at = datetime('now')"
            " WHERE id = ? AND creator_agent_id = ? AND state = 'pending'",
            (timer_id, creator_agent_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def get_due_timers(now_iso: str) -> list[dict]:
    """Every pending timer due at `now_iso` (SQLite-canonical UTC string),
    "oldest first. The tick's producer pass reads this."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM timers WHERE state = 'pending' AND fire_at <= ?"
            " ORDER BY fire_at, id", (now_iso,)
        )
        return [dict(r) for r in await cur.fetchall()]


async def postpone_timer(timer_id: int, new_fire_at: str) -> None:
    """Busy-postpone (#1262 decision 6): push a pending timer's fire_at
    "forward; it stays pending and is retried on a later tick (unbounded)."""
    async with open_db() as db:
        await db.execute(
            "UPDATE timers SET fire_at = ?, updated_at = datetime('now')"
            " WHERE id = ? AND state = 'pending'",
            (new_fire_at, timer_id),
        )
        await db.commit()


async def settle_timer(timer_id: int, state: str) -> bool:
    """Flip one pending timer to its terminal state ('done' on fire,
    "'cancelled' on target death / goal-mode cancellation). Guarded on
    "state = 'pending' so a concurrent settle is a no-op. Returns True when
    "this call flipped the row."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE timers SET state = ?, updated_at = datetime('now')"
            " WHERE id = ? AND state = 'pending'",
            (state, timer_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def fire_timer_event(
    timer_id: int, source_id: str, agent_id: str, payload: str,
    meta: str = "",
) -> dict | None:
    """#1262 review: the timer fire's admission is ONE transaction - the
    pending re-check, the event insert, and the timer settle share a
    `BEGIN IMMEDIATE` write lock. A cancellation that commits after the
    due scan fetched its snapshot but before admission can no longer slip
    an executable event past the cancel: the re-check inside the write
    lock sees the cancelled row and refuses (returns None), so the timer
    stays cancelled and nothing is queued. The event carries `meta`
    (structured JSON - the depth carrier the drain reads, #1262 review)
    so the chain depth never rides on payload text a creator name could
    forge.

    Returns the inserted event row, or None when the timer was no longer
    pending (cancelled between scan and admission)."""
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT state FROM timers WHERE id = ?", (timer_id,)
        )
        row = await cur.fetchone()
        if row is None or row["state"] != "pending":
            await db.rollback()
            return None
        cur = await db.execute(
            "INSERT OR IGNORE INTO agent_events"
            " (source, source_id, agent_id, payload, trust, meta)"
            " VALUES (?, ?, ?, ?, 'internal', ?)",
            ("timer", source_id, agent_id, payload, meta),
        )
        if cur.rowcount == 0:
            # Dedupe hit (the same source_id already landed): still settle
            # the timer - the event exists, the fire is delivered once.
            await db.execute(
                "UPDATE timers SET state = 'done',"
                " updated_at = datetime('now')"
                " WHERE id = ? AND state = 'pending'",
                (timer_id,),
            )
            await db.commit()
            cur = await db.execute(
                "SELECT * FROM agent_events WHERE agent_id = ? AND source_id = ?",
                (agent_id, source_id),
            )
            return dict(await cur.fetchone())
        event_id = cur.lastrowid
        await db.execute(
            "UPDATE timers SET state = 'done', updated_at = datetime('now')"
            " WHERE id = ? AND state = 'pending'",
            (timer_id,),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM agent_events WHERE id = ?", (event_id,)
        )
        return dict(await cur.fetchone())


async def cancel_timers_for_agents(agent_ids: list[str]) -> int:
    """Cancel every pending timer whose CREATOR is one of `agent_ids`
    "(#1262 decision 11: the cancellation hook goal mode calls when a goal
    "is edited, cleared, or completed). Returns the number flipped."""
    if not agent_ids:
        return 0
    marks = ",".join("?" * len(agent_ids))
    async with open_db() as db:
        cur = await db.execute(
            f"UPDATE timers SET state = 'cancelled',"
            f" updated_at = datetime('now')"
            f" WHERE creator_agent_id IN ({marks}) AND state = 'pending'",
            agent_ids,
        )
        await db.commit()
        return cur.rowcount


async def cancel_timers_for_target_conversation(conversation_id: int) -> list[dict]:
    """Target-death cancel (#1262 decision 12): when the TARGET
    "conversation of pending timers is deleted, flip those timers to
    "'cancelled' and return the rows so the caller can note it on the
    "creator's transcript. Never FK-cascaded, never delivered to a dead
    "target. Called BEFORE the conversation row is deleted."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT a.id FROM agents a WHERE a.conversation_id = ?",
            (conversation_id,),
        )
        agent_ids = [r[0] for r in await cur.fetchall()]
        if not agent_ids:
            return []
        marks = ",".join("?" * len(agent_ids))
        cur = await db.execute(
            f"SELECT * FROM timers WHERE target_agent_id IN ({marks})"
            f" AND state = 'pending'",
            agent_ids,
        )
        rows = [dict(r) for r in await cur.fetchall()]
        if rows:
            await db.execute(
                f"UPDATE timers SET state = 'cancelled',"
                f" updated_at = datetime('now')"
                f" WHERE id IN ({','.join('?' * len(rows))})",
                [r["id"] for r in rows],
            )
            await db.commit()
        return rows


async def delete_target_with_timer_cancel(
    conversation_id: int,
) -> tuple[bool, list[dict]]:
    """#1262 review: lease check + target-timer cancel + conversation
    delete in ONE `BEGIN IMMEDIATE` transaction. The old shape committed
    the timer cancellation before the lease check ran, so a 423 (active
    remote edit lease) left the target's timers cancelled with no creator
    notes and no way to restore them. Now a lease refusal rolls the whole
    transaction back - timers stay pending, nothing is noted - and only a
    successful commit returns the cancelled rows for notification."""
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await assert_no_active_remote_edit_lease(db, conversation_id)
        cur = await db.execute(
            "SELECT a.id FROM agents a WHERE a.conversation_id = ?",
            (conversation_id,),
        )
        agent_ids = [r[0] for r in await cur.fetchall()]
        rows: list[dict] = []
        if agent_ids:
            marks = ",".join("?" * len(agent_ids))
            cur = await db.execute(
                f"SELECT * FROM timers WHERE target_agent_id IN ({marks})"
                f" AND state = 'pending'",
                agent_ids,
            )
            rows = [dict(r) for r in await cur.fetchall()]
            if rows:
                await db.execute(
                    f"UPDATE timers SET state = 'cancelled',"
                    f" updated_at = datetime('now')"
                    f" WHERE id IN ({','.join('?' * len(rows))})",
                    [r["id"] for r in rows],
                )
        cur = await db.execute(
            "DELETE FROM conversations WHERE id = ?", (conversation_id,)
        )
        await db.commit()
        return cur.rowcount > 0, rows


async def delete_agent_with_conv_cleanup(agent_id: str) -> tuple[bool, list[dict], bool]:
    """#1262 review: the agent-removal flow's atomic core. Agent delete +
    target-timer cancel + pinned-conversation delete share ONE
    `BEGIN IMMEDIATE` transaction, with the lease check INSIDE it before
    anything commits:

    - lease refusal -> full rollback (agent survives, timers stay
      pending), RemoteProtocolError propagates to the endpoint's 423;
    - conversation cleanup failure (any error) -> the timer cancel and
      agent delete STILL commit (the partial deletion the endpoint had
      before this change), and the flag reports the cleanup failure so
      the endpoint can still send the creators' cancellation notes -
      the target agent is already gone, so a retry would 404 and the
      notes would never be sent.

    Returns (agent_deleted, cancelled_timer_rows, conv_cleanup_failed)."""
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT conversation_id FROM agents WHERE id = ?", (agent_id,)
        )
        agent_row = await cur.fetchone()
        if agent_row is None:
            await db.rollback()
            return False, [], False
        conv_id = agent_row["conversation_id"] or 0
        rows: list[dict] = []
        if conv_id:
            # Lease guard FIRST, inside the write lock: a held lease
            # refuses the whole removal (nothing commits).
            await assert_no_active_remote_edit_lease(db, conv_id)
            cur = await db.execute(
                "SELECT * FROM timers WHERE target_agent_id = ?"
                " AND state = 'pending'",
                (agent_id,),
            )
            rows = [dict(r) for r in await cur.fetchall()]
            if rows:
                await db.execute(
                    "UPDATE timers SET state = 'cancelled',"
                    " updated_at = datetime('now')"
                    " WHERE id IN (" + ",".join("?" * len(rows)) + ")",
                    [r["id"] for r in rows],
                )
        await db.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        conv_cleanup_failed = False
        if conv_id:
            try:
                await db.execute(
                    "DELETE FROM conversations WHERE id = ?", (conv_id,)
                )
            except Exception:  # noqa: BLE001 - partial deletion still lands
                conv_cleanup_failed = True
        await db.commit()
        return True, rows, conv_cleanup_failed


async def reconcile_exhausted_pending_events() -> list[dict]:
    """Startup reconciliation (#1261 review): a claim bumps attempts
    BEFORE the run, so a process stop between claim and settlement leaves
    a row 'pending' AT the cap - excluded from every selection predicate
    and never dead-lettered either. Those rows are reconciled to 'dead'
    here (the run outcome is unknown, so it is never treated as success);
    the caller logs one dead-letter line per row. Rows BELOW the cap stay
    pending - a crash mid-drain re-drains them."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM agent_events"
            " WHERE state = 'pending' AND attempts >= ?",
            (MAX_EVENT_ATTEMPTS,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        if rows:
            await db.execute(
                "UPDATE agent_events SET state = 'dead',"
                " updated_at = datetime('now')"
                " WHERE state = 'pending' AND attempts >= ?",
                (MAX_EVENT_ATTEMPTS,),
            )
            await db.commit()
        return rows
