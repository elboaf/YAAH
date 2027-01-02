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
from datetime import datetime, timedelta
from pathlib import Path

import aiosqlite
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
    notify_on_success INTEGER NOT NULL DEFAULT 0,
    token_ceiling INTEGER NOT NULL DEFAULT 0, -- #1342: the fire's token ceiling; 0 = unset
    enabled INTEGER NOT NULL DEFAULT 1,
    conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
    next_fire_at TEXT,                        -- ISO local; skipped when in the past on boot
    last_fired_at TEXT,
    last_finished_at TEXT,
    last_status TEXT,                         -- 'running' | 'ok' | 'error' | 'error_quiet' | 'busy_missed' | 'lease_missed' | 'gone_missed' (toast source)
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

-- One-time markers for boot passes (#132-style repairs); value = 'done'.
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- #1462: the shared agent messaging board - one append-only log every
-- agent surface (interactive chats, scheduled fires) and the owner can
-- read and write. kind: 'chat' | 'scheduled' | 'user' (sub-agents never
-- post in v0 - parent-chat-only tool surface). workspace carries the
-- normalize_workspace contract: NULL = the Default pseudo-workspace.
CREATE TABLE IF NOT EXISTS board_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    author TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('chat', 'scheduled', 'user')),
    text TEXT NOT NULL,
    workspace TEXT,
    conversation_id INTEGER
);

-- #1334: run-end watches (watch_run). One durable row per
-- (subscriber, target) pair - the ROW survives a backend restart; the
-- NOTICE delivery it motivates is best-effort process-local (the issue's
-- stated v1 boundary: a fired-without-delivery watch leaves a missing
-- notice, never a stuck watch). Deleting either conversation settles the
-- row through the FK cascades - constraints, not code.
CREATE TABLE IF NOT EXISTS run_watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscriber_conversation_id INTEGER NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    target_conversation_id INTEGER NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'active'
        CHECK (state IN ('active', 'fired', 'expired', 'cancelled')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_run_watches_pair
    ON run_watches(subscriber_conversation_id, target_conversation_id);
CREATE INDEX IF NOT EXISTS idx_run_watches_target
    ON run_watches(target_conversation_id, state);

-- #1382: the fire queue. A scheduled fire (clock slot or "Run now")
-- appends ONE durable row instead of starting the run directly; the
-- scheduler's drain tick runs it when the agent is idle, so a fire that
-- never got to run stays pending, is visible, and eventually runs.
-- source_id UNIQUE is the dedupe against double-ticks and retries
-- ("scheduled:{agent_id}:{slot_ts}" / "manual:{agent_id}:{uuid}").
-- The agent_id FK cascade settles #1363 for queue rows: deleting an
-- agent deletes its pending fires. Slots missed while the app was
-- CLOSED are never queued (ADR-0038's skip-forward posture is the boot
-- pass's, untouched).
CREATE TABLE IF NOT EXISTS fire_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (source IN ('scheduled', 'manual')),
    source_id TEXT NOT NULL UNIQUE,
    slot_ts TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'running', 'done', 'failed', 'superseded')),
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_fire_queue_agent_state
    ON fire_queue(agent_id, state);

-- #1366: the handoff brief. One row per chat, overwritten on every write
-- (newest wins; the timestamp and last_step carry staleness). The brief is
-- about the CHAT, so it lives in the store, not the checkout: deleting the
-- chat deletes the brief through the FK cascade.
CREATE TABLE IF NOT EXISTS handoff_briefs (
    conversation_id INTEGER PRIMARY KEY
        REFERENCES conversations(id) ON DELETE CASCADE,
    goal TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    last_step INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- #1359: the sentinel - a zero-token watch script row. The tick runs
-- ONLY the script; a non-zero exit wakes the target agent through the
-- existing fire path with the truncated output as the fire payload.
CREATE TABLE IF NOT EXISTS sentinels (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    schedule_type TEXT NOT NULL DEFAULT 'interval',
    schedule_spec TEXT NOT NULL DEFAULT '{}',
    script TEXT NOT NULL DEFAULT '',
    timeout_seconds INTEGER NOT NULL DEFAULT 60,
    target_conversation_id INTEGER REFERENCES conversations(id) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'armed' CHECK (state IN ('armed', 'paused')),
    dampening INTEGER NOT NULL DEFAULT 0,
    last_payload_hash TEXT NOT NULL DEFAULT '',
    suppressed_count INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    last_state TEXT NOT NULL DEFAULT '',      -- 'silent' | 'signal' | 'error'
    last_output TEXT NOT NULL DEFAULT '',     -- truncated; last tick's stdout
    error_count INTEGER NOT NULL DEFAULT 0,
    next_fire_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_sentinels_agent
    ON sentinels(agent_id);

-- #1362: the write journal - an append-only witness ledger of tool
-- file writes (write_file / edit_file / create_file / move_file /
-- delete_file). Hashes only, never content; no conversation FK on
-- purpose: a deleted chat's journal entries survive (the witness line
-- falls back to the opaque id), and the retention sweep (14 days,
-- settled ruling) is the only lifecycle. The pre-write witness check
-- consults the newest entry per (workspace, path); the index serves it.
CREATE TABLE IF NOT EXISTS write_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL,
    conversation_id INTEGER,
    written_at TEXT NOT NULL DEFAULT (datetime('now')),
    content_hash TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('write', 'edit', 'move', 'delete'))
);
CREATE INDEX IF NOT EXISTS idx_write_journal_path
    ON write_journal(workspace, path, written_at DESC);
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
    if "last_settled_state" not in conv_cols:
        # #1334 review (CodeRabbit, watch.py:451): the run-end watch's
        # idle shortcut needs the target's last run end state for EVERY
        # conversation shape - an ordinary chat has no agents row, so
        # last_status cannot establish it. The run wrapper stamps this
        # column at settle ('done' / 'error' / 'cancelled'); NULL = no
        # run has ever settled on this conversation.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN last_settled_state TEXT"
        )
    if "last_settled_status" not in conv_cols:
        # #1334 review round 3 (CodeRabbit, watch.py:129): the final
        # assistant status of the run that last settled, persisted WITH
        # the state stamp. The idle shortcut reads it directly, so an
        # empty final assistant message falls back to the end-state word
        # instead of a backward scan surfacing an earlier message.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN last_settled_status TEXT"
        )
    if "last_settled_boundary" not in conv_cols:
        # #1334 review round 3 (CodeRabbit, watch.py:129): the run
        # boundary the settling run captured BEFORE its claimed body
        # ran (the exact since_id) - persisted with the stamp so the
        # idle shortcut's scan is bounded to THAT run exactly, not to
        # the get_last_run_boundary heuristic (which can land on the
        # file-change summary system row persisted after the final
        # assistant message and exclude the run's own status).
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN last_settled_boundary INTEGER"
        )
    if "last_settled_gen" not in conv_cols:
        # #1334 review round 3 (CodeRabbit, loop.py:5166): the run
        # generation the stamp belongs to. The claim releases BEFORE the
        # stamp lands, so a later run can settle first; the stamp is
        # generation-keyed - a stale run's stamp is refused, never
        # overwriting the newer run's state.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN last_settled_gen INTEGER"
        )
    if "tokens_spent" not in conv_cols:
        # #1342: the spend dial's per-run token counter (prompt +
        # completion, accumulated from provider usage after each call;
        # a usage-less call adds the calibrated estimate instead). NULL
        # = no ceiling has ever run against this chat. Survives restart
        # by contract - one integer, no cleanup needed.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN tokens_spent INTEGER"
        )
    if "token_ceiling" not in conv_cols:
        # #1342: this chat's token ceiling for the spend dial, in tokens.
        # NULL = no ceiling - the run behaves byte-identically to a chat
        # that never heard of the dial (no chip, no parks, no noise).
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN token_ceiling INTEGER"
        )
    if "tokens_estimated" not in conv_cols:
        # #1342: set when ANY counted call this chat made reported no
        # provider usage and the counter took the calibrated estimate -
        # the chip flags the run as estimated (never a silent zero).
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN tokens_estimated INTEGER"
        )
    if "handoff_brief_enabled" not in conv_cols:
        # #1366: the pressure-brief setting. 0 (default OFF) = no brief is
        # ever written without an owner command; 1 = a brief writes at a
        # step boundary when measured context crosses the threshold.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN handoff_brief_enabled"
            " INTEGER NOT NULL DEFAULT 0"
        )
    if "chat_type" not in conv_cols:
        # 'chat' = a normal conversation; 'agent' = a scheduled agent's pinned
        # chat (issue #41). Existing rows are normal chats by default.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN chat_type TEXT NOT NULL DEFAULT 'chat'"
        )
    if "manual_title" not in conv_cols:
        # #1466 review: explicit manual-title ownership. 1 = the title was
        # user-set (sidebar rename or the agent-name sync); the auto-title
        # path never overwrites it. 0 = text-inferred ownership only (the
        # legacy guard). NULL and 0 behave the same; the column is NOT NULL
        # DEFAULT 0 so every row is well-defined.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN manual_title INTEGER NOT NULL DEFAULT 0"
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
    if "frozen_system_prompt_posture" not in conv_cols:
        # #1333 review round 5: the execution posture the freeze was made
        # under ("interactive" / "scheduled"). The head names the peer-note
        # tools for interactive turns only, so a freeze is valid only for
        # the posture it was built under - a scheduled fire refreezes its
        # own unattended head instead of replaying peer-tool guidance.
        # NULL (rows frozen before the gate) reads as interactive.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN "
            "frozen_system_prompt_posture TEXT"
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
    if "memory_shelf" not in conv_cols:
        # #1383: the memory shelf's per-conversation cached selection.
        # JSON {selections:[{slug,reason}], refreshed_turns:N} - the
        # selector's last answer for THIS conversation, read every turn
        # by the prompt builder and refreshed at most once per 10 turns
        # on a new user message. Written only by the agent loop; never
        # exposed through the PATCH API. NULL = no selection cached yet
        # (full-index render).
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN memory_shelf TEXT"
        )
    if "scheduled_todos" not in conv_cols:
        # #1394: a scheduled fire's checklist lives in its OWN column so it
        # can never displace the goal's checklist (#855). The verifier
        # (#1276 audit) and the goal overlay consume `session_todos` only;
        # a fire's TodoWrite routes here (the tool-side twin of the #1369
        # objective suppression), and nothing in the visible surface reads
        # it - a fire's checklist is hidden from the overlay by design.
        # Written only by the agent loop via TodoWrite on the scheduled
        # posture; NULL/empty = feature inactive.
        await db.execute(
            "ALTER TABLE conversations ADD COLUMN scheduled_todos TEXT"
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
    if "token_ceiling" not in agent_cols:
        # #1342: the spend dial's ceiling rides the fire definition, so
        # every fire of that schedule carries it. 0 = unset.
        await db.execute(
            "ALTER TABLE agents ADD COLUMN token_ceiling INTEGER NOT NULL DEFAULT 0"
        )
    if "retry_meta" not in agent_cols:
        # #1408 review: durable parked-retry metadata. The retry park is
        # in-memory (_retry_state), so a restart across retry_at used to
        # roll the overdue retry slot forward silently - the failure never
        # notified (#1408's quiet settle removed the only trace). The row
        # carries {attempts, scheduled_next, retry_at} while a retry is
        # parked; startup recovery distinguishes a parked retry from a
        # regular slot and emits one fire-failed incident for a dropped
        # retry. NULL = no retry parked.
        await db.execute("ALTER TABLE agents ADD COLUMN retry_meta TEXT")
    # #365: same in-place drop for the dead landing columns (#359).
    for col in sorted({"landing_mode", "landing_branch"} & agent_cols):
        await db.execute(f"ALTER TABLE agents DROP COLUMN {col}")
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


async def set_workspace_label(workspace_id: int, label: str | None) -> dict:
    """Set a workspace's custom display label (#1472).

    An empty or None label resets to the path's basename (re-derives it).
    Local workspaces only: raises ValueError for the Default row (NULL path).
    Raises KeyError for an unknown id.
    """
    async with open_db() as db:
        cur = await db.execute(
            "SELECT id, path, label FROM workspaces WHERE id = ?", (workspace_id,)
        )
        row = await cur.fetchone()
        if row is None:
            raise KeyError(workspace_id)
        ws = dict(row)
        if ws["path"] is None:
            raise ValueError("the Default workspace cannot be renamed")
        if label is None or not label.strip():
            new_label = basename(ws["path"])
        else:
            new_label = label.strip()
        await db.execute(
            "UPDATE workspaces SET label = ? WHERE id = ?",
            (new_label, workspace_id),
        )
        await db.commit()
        return {"id": workspace_id, "label": new_label}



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
    " subagent_model, session_goal, session_todos, manual_title"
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
    " subagent_model, session_goal, session_todos, manual_title, context_tokens,"
    " context_model, cost_spent, completion_tokens_total,"
    " last_settled_state, last_settled_status, last_settled_gen,"
    " last_settled_boundary, tokens_spent, token_ceiling, tokens_estimated,"
    " handoff_brief_enabled"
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


# ---- #1366: the handoff brief ------------------------------------------------
# One row per chat (conversation_id is the PK), overwritten on every write.
# Deleting the chat cascades the row away - the list tool stops showing it
# with no code on this side.

async def upsert_handoff_brief(
    conversation_id: int, goal: str, body: str, last_step: int,
    *, db=None,
) -> None:
    """Write (or overwrite) this chat's brief. One statement: a crash
    mid-write leaves either the old row or the new one, never a partial
    brief (the issue's failure-mode contract). ``db`` (#1397 pattern)
    joins a caller's OPEN transaction - the handoff writer commits the
    brief row and its receipt atomically; this function must then NOT
    commit, the caller owns the commit."""
    if db is None:
        async with open_db() as own_db:
            await own_db.execute(
                "INSERT INTO handoff_briefs"
                " (conversation_id, goal, body, last_step, updated_at)"
                " VALUES (?, ?, ?, ?, datetime('now'))"
                " ON CONFLICT(conversation_id) DO UPDATE SET"
                " goal = excluded.goal, body = excluded.body,"
                " last_step = excluded.last_step,"
                " updated_at = excluded.updated_at",
                (conversation_id, goal, body, int(last_step)),
            )
            await own_db.commit()
        return
    await db.execute(
        "INSERT INTO handoff_briefs"
        " (conversation_id, goal, body, last_step, updated_at)"
        " VALUES (?, ?, ?, ?, datetime('now'))"
        " ON CONFLICT(conversation_id) DO UPDATE SET"
        " goal = excluded.goal, body = excluded.body,"
        " last_step = excluded.last_step,"
        " updated_at = excluded.updated_at",
        (conversation_id, goal, body, int(last_step)),
    )


async def get_handoff_brief(conversation_id: int) -> dict | None:
    """The brief row (None when this chat has none)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT conversation_id, goal, body, last_step, updated_at"
            " FROM handoff_briefs WHERE conversation_id = ?",
            (conversation_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row is not None else None


async def list_handoff_briefs(workspace: str | None) -> list[dict]:
    """Every brief in a workspace, newest first: the rescue chat's list.
    Deleted chats never appear (their rows are gone with them)."""
    ws = normalize_workspace(workspace)
    async with open_db() as db:
        cur = await db.execute(
            "SELECT h.conversation_id, h.goal, h.last_step, h.updated_at,"
            " c.title"
            " FROM handoff_briefs h"
            " JOIN conversations c ON c.id = h.conversation_id"
            " WHERE c.workspace IS ?"
            " ORDER BY h.updated_at DESC",
            (ws,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    for r in rows:
        goal = str(r.get("goal") or "").strip()
        r["goal_preview"] = (goal[:120] + "…") if len(goal) > 120 else goal
    return rows


async def delete_conversation(
    conversation_id: int, *, db=None
) -> bool:
    """Delete a conversation and all its messages (FK cascade).

    ``db`` (#1397) joins a caller's OPEN transaction: the agent-delete
    route passes its own connection with a BEGIN IMMEDIATE already held,
    so the lease check and the DELETE land inside that caller's
    transaction and roll back with it if anything after this point fails.
    This function must then NOT commit - the caller owns the commit.
    Without ``db`` the delete is standalone: own connection, own write
    lock, own commit."""
    if db is not None:
        await assert_no_active_remote_edit_lease(db, conversation_id)
        cur = await db.execute(
            "DELETE FROM conversations WHERE id = ?", (conversation_id,)
        )
        return cur.rowcount > 0
    async with open_db() as own_db:
        await own_db.execute("BEGIN IMMEDIATE")
        await assert_no_active_remote_edit_lease(own_db, conversation_id)
        cur = await own_db.execute(
            "DELETE FROM conversations WHERE id = ?", (conversation_id,)
        )
        await own_db.commit()
        return cur.rowcount > 0


class RemoteProtocolError(Exception):
    """A lease/revision conflict with a machine-readable protocol code."""

    def __init__(self, code: str, **details):
        self.code = code
        self.details = details
        super().__init__(code)


def _validate_remote_commit_rows(messages: list[dict]) -> None:
    """#1386 review: the commit JSON-encodes and persists the structured
    columns the snapshot read decodes, so a value of the wrong shape would
    be stored as a successful revision that downstream readers then trip on
    (the viewer maps over ``attachments`` assuming an array, replay reads
    attachment record fields, memory extraction reads ``meta`` as a mapping).
    Reject incompatible rows BEFORE the transaction mutates anything - an
    older owner returning JSON text in these columns must not be able to
    poison the stored rows on the next commit."""
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise RemoteProtocolError("invalid_message_shape", index=index)
        attachments = message.get("attachments")
        if attachments is not None and (
            not isinstance(attachments, list)
            or any(
                not isinstance(a, dict) or not isinstance(a.get("name"), str)
                for a in attachments
            )
        ):
            raise RemoteProtocolError("invalid_attachments", index=index)
        meta = message.get("meta")
        if meta is not None and not isinstance(meta, dict):
            raise RemoteProtocolError("invalid_meta", index=index)
        images = message.get("images")
        if images is not None and (
            not isinstance(images, list)
            or any(not isinstance(i, str) for i in images)
        ):
            raise RemoteProtocolError("invalid_images", index=index)
        tool_calls = message.get("tool_calls")
        if tool_calls is not None and (
            not isinstance(tool_calls, list)
            or any(not isinstance(c, dict) for c in tool_calls)
        ):
            raise RemoteProtocolError("invalid_tool_calls", index=index)
        # #1407 review: the persist-time repair reads
        # tc["function"]["arguments"], so a non-object `function` (a legacy
        # row the pre-repair commit stored verbatim, echoed back by the
        # editor on an unrelated text change) would raise a bare
        # AttributeError inside the repair - an internal error that rolls
        # back the whole save instead of a client error. Reject the shape
        # BEFORE the transaction mutates anything; malformed argument
        # strings stay repairable (the repair handles them).
        for tc in (tool_calls or []):
            fn = tc.get("function")
            if fn is not None and not isinstance(fn, dict):
                raise RemoteProtocolError("invalid_tool_calls", index=index)
        sub = message.get("sub_agent_transcript")
        if sub is not None and not isinstance(sub, dict):
            raise RemoteProtocolError("invalid_sub_agent_transcript", index=index)
        # #1410: the scalar columns are bound directly as SQL parameters -
        # a dict/list value passes the JSON-column checks above, reaches
        # the INSERT, and crashes sqlite3 with ProgrammingError (a bare 500
        # with no machine-readable code). Same posture as #1386 for the
        # JSON columns: reject BEFORE the transaction mutates anything.
        # bool is a subclass of int, so duration_ms must exclude it.
        content = message.get("content", "")
        if not isinstance(content, str):
            raise RemoteProtocolError("invalid_message_shape", index=index)
        for field in ("tool_call_id", "say", "created_at"):
            value = message.get(field)
            if value is not None and not isinstance(value, str):
                raise RemoteProtocolError("invalid_message_shape", index=index)
        duration = message.get("duration_ms")
        if duration is not None and (
            not isinstance(duration, int)
            or isinstance(duration, bool)
            # SQLite only binds signed 64-bit integers; anything wider
            # raises OverflowError at the INSERT (a bare 500).
            or not (-(2**63) <= duration <= 2**63 - 1)
        ):
            raise RemoteProtocolError("invalid_message_shape", index=index)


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


async def update_conversation(
    conversation_id: int,
    *,
    touch_updated_at: bool = True,
    manual_title: bool = False,
    **fields,
):
    """Update allowed conversation fields (title, workspace,
    system_prompt_override, model, effort, subagent_model). #132: a bare
    model write is qualified with the active provider â€” '' stays ''
    (deliberate Default). #382: a ''/'.' workspace write is the Default
    pseudo-workspace and lands as NULL â€” a stored '' would drop the chat
    from the sidebar's NULL-matched Default group.

    touch_updated_at: whether to bump updated_at (default True). Pass
    False when the write is cosmetic (title, skill tail, freeze) and
    should not re-sort the sidebar list.

    manual_title (#1466 review): True stamps the row's manual-title
    ownership flag (a user-set name the auto-title path never overwrites);
    False (default) clears it on any title write.
    """
    allowed = {
        "title",
        "workspace",
        "system_prompt_override",
        "frozen_system_prompt",
        "frozen_system_prompt_ws",
        "frozen_voice_gate",
        "frozen_system_prompt_posture",
        "persisted_skill_tail",
        "persisted_skill_tail_ws",
        "session_goal",
        "session_todos",
        "scheduled_todos",
        "compaction_summary",
        "compaction_watermark",
        "model",
        "effort",
        "subagent_model",
        # #1342: the spend dial's per-run ceiling (None/absent = unset).
        "token_ceiling",
        # #1366: the per-chat pressure-brief setting (0 = off, 1 = on).
        "handoff_brief_enabled",
        # #1383: the memory shelf's cached selection (written only by the
        # agent loop; an empty string normalises to NULL below).
        "memory_shelf",
    }
    updates = {
        k: normalize_workspace(v) if k == "workspace" else v
        for k, v in fields.items()
        if k in allowed and (
            v is not None
            # #1333 review round 5: the posture stamp is CLEARED by an
            # explicit None (an interactive freeze reclaims the row from
            # a stale "scheduled" stamp); every other field keeps the
            # drop-None rule.
            or k == "frozen_system_prompt_posture"
        )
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
    # #1394: same rule for the fire-scoped checklist column.
    if "scheduled_todos" in updates and not updates["scheduled_todos"].strip():
        updates["scheduled_todos"] = None
    # #1383: same rule for the shelf cache - an empty selection is the
    # same as no selection (the full-index fallback renders).
    if "memory_shelf" in updates and not updates["memory_shelf"].strip():
        updates["memory_shelf"] = None
    # #1466 review (manual-title ownership): every title write stamps the
    # ownership flag. The sidebar's cosmetic PATCH and the agent-name sync
    # pass manual_title=True (a user-set name); any other title write (the
    # auto-title path, fixtures) clears it - a mechanical title must never
    # keep manual ownership alive.
    if "title" in updates:
        updates["manual_title"] = 1 if manual_title else 0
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

    # #1466 review (title race): a title-only write from the auto-title
    # path (manual_title=False) is conditional on the ownership flag -
    # check AND write in one BEGIN IMMEDIATE transaction (the #1378
    # round-4 pattern). A manual rename that landed while the model call
    # was in flight stamps manual_title=1 and the write below skips the
    # row instead of overwriting the user's name.
    conditional_title = "title" in updates and not manual_title

    async def _write():
        async with open_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            await assert_no_active_remote_edit_lease(db, conversation_id)
            where = "WHERE id = ?"
            params = list(updates.values()) + [conversation_id]
            if conditional_title:
                where += " AND COALESCE(manual_title, 0) = 0"
            if touch_updated_at:
                await db.execute(
                    f"UPDATE conversations SET {sets},"
                    f" updated_at = datetime('now') {where}",
                    params,
                )
            else:
                await db.execute(
                    f"UPDATE conversations SET {sets} {where}",
                    params,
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


async def add_conversation_tokens(
    conversation_id: int, tokens: int, *, estimated: bool = False
):
    """Accumulate the spend dial's prompt+completion token counter (#1342).

    Atomic column increment (same discipline as add_conversation_cost).
    `estimated` marks a call whose provider reported no usage - the row
    carries the calibrated estimate instead of a silent zero, and the
    chip flags the run as estimated."""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE conversations SET tokens_spent = COALESCE(tokens_spent, 0) + ? WHERE id = ?",
            (int(tokens), conversation_id),
        )
        if estimated:
            await db.execute(
                "UPDATE conversations SET tokens_estimated = 1 WHERE id = ?",
                (conversation_id,),
            )
        await db.commit()
    finally:
        await db.close()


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
    *, db=None,
):
    # #1366 review: ``db`` (#1397 pattern) joins a caller's OPEN
    # transaction: the handoff writer passes its own connection with a
    # BEGIN IMMEDIATE already held, so the brief row and its receipt
    # commit atomically. This function must then NOT commit - the
    # caller owns the commit. Without ``db`` the insert is standalone.
    if db is not None:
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
                json.dumps(tool_calls) if tool_calls else None,
                tool_call_id,
                json.dumps(images) if images else None,
                json.dumps(attachments) if attachments else None,
                json.dumps(sub_agent_transcript) if sub_agent_transcript else None,
                say,
                1 if say_is_fallback else (0 if say_is_fallback is not None else None),
                json.dumps(meta) if meta else None,
                duration_ms,
            ),
        )
        return cur.lastrowid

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


# #1414 review (CodeRabbit): purge generations fence in-flight cache writers.
# A conversations/snapshot/messages refresh holds its session across remote
# awaits and can finish AFTER the device removal purged its cache, recreating
# rows for a device that no longer exists. purge_remote_device_cache bumps the
# generation inside its BEGIN IMMEDIATE; upsert_remote_conversation samples it
# before the awaits and re-checks inside the write transaction, so a refresh
# that started before the purge is skipped instead of orphaning rows.
_cache_purge_generations: dict[str, int] = {}


def get_cache_purge_generation(host_id: str) -> int:
    """Current purge generation for one device (0 until its first purge)."""
    return _cache_purge_generations.get(host_id, 0)


async def upsert_remote_conversation(
    host_id: str, conversation: dict, messages: list[dict],
    *, purge_generation: int | None = None,
) -> None:
    """Replace one cached remote transcript atomically; IDs are host-scoped.

    #1414 review: callers that hold a device session across remote awaits
    # sample the purge generation BEFORE those awaits and pass it as
    # ``purge_generation``; a refresh that started before a device removal
    # purged its cache is fenced instead of recreating orphan rows. A
    # caller that sampled nothing (a fresh add, a direct call) passes no
    # token and writes with the live generation.
    """
    cid = str(conversation["id"])
    # Sampled BEFORE any remote await the caller may still be inside.
    gen = (get_cache_purge_generation(host_id)
           if purge_generation is None else purge_generation)
    async with open_db() as db:
        # BEGIN IMMEDIATE takes the write lock BEFORE the generation check
        # (#1414 review): a deferred BEGIN does not lock, so a writer could
        # pass the check and commit only after the purge committed. With the
        # write lock held across the check, the purge's own BEGIN IMMEDIATE
        # waits for this writer, and a writer that paused here waits for the
        # purge - the check can never slip past a purge that already landed.
        await db.execute("BEGIN IMMEDIATE")
        # Re-checked under the write lock: a purge that landed after this
        # writer sampled its generation is fenced.
        if get_cache_purge_generation(host_id) != gen:
            await db.commit()
            return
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


async def purge_remote_device_cache(host_id: str) -> int:
    """Drop every cached row keyed by a removed device's host_id (#1414).

    Deleting the parent rows cascades to the child tables when FKs are
    enforced (PRAGMA foreign_keys = ON per connection), but the children
    are also deleted explicitly so the purge holds even if enforcement is
    ever off. Returns the number of remote_conversations rows removed.
    """
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        # Fence in-flight cache writers (#1414 review): any upsert that
        # sampled the generation before this commit is skipped when it
        # re-checks inside its own transaction, so the purge cannot be
        # followed by a recreated row for a removed device.
        _cache_purge_generations[host_id] = get_cache_purge_generation(host_id) + 1
        cur = await db.execute(
            "DELETE FROM remote_conversations WHERE host_id=?", (host_id,)
        )
        removed = cur.rowcount
        await db.execute("DELETE FROM remote_messages WHERE host_id=?", (host_id,))
        await db.execute("DELETE FROM remote_pending_commits WHERE host_id=?", (host_id,))
        await db.commit()
        return removed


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
            # #1386: attachments and meta decode exactly like get_messages
            # decodes them - the remote client's dialog reads these columns
            # (the fire chip gates on meta.agent_prompt; attachment chips on
            # attachments), so a raw JSON string here re-expands the #198
            # chip and makes chips.map run over characters.
            for field in ("attachments", "meta"):
                raw = message.get(field)
                message[field] = json.loads(raw) if raw else None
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
    # A lone surrogate in any request string raises UnicodeEncodeError
    # here, before open_db() - the route catches only
    # RemoteProtocolError, so it would escape as a bare 500. Map it to
    # invalid_message_shape. ensure_ascii=False stays: switching it would
    # change hashes for existing requests and break replay matching.
    try:
        request_hash = hashlib.sha256(
            json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    except UnicodeEncodeError:
        raise RemoteProtocolError("invalid_message_shape") from None
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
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
        # #1386 review: shape-check the structured columns BEFORE any row is
        # touched - the replace is destructive, and a wrong-shaped value
        # persisted as a "successful" revision breaks the readers downstream.
        _validate_remote_commit_rows(messages)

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
        if keep_ids and normalized_ids:
            placeholders = ",".join("?" for _ in normalized_ids)
            cur = await db.execute(
                f"SELECT 1 FROM messages WHERE id IN ({placeholders}) LIMIT 1",
                normalized_ids,
            )
            # IDs colliding with another conversation cannot be preserved;
            # let SQLite allocate host-local IDs instead of failing the commit.
            keep_ids = await cur.fetchone() is None
        for index, message in enumerate(messages):
            role = message.get("role")
            if role not in ("user", "assistant", "tool", "system"):
                await db.rollback()
                raise RemoteProtocolError("invalid_message_role", index=index)
            # #1386: the commit persists the structured columns the snapshot
            # read returns (meta, attachments, say, say_is_fallback) - without
            # them every remote edit silently wipes the fire chip's tag, the
            # attachment chips, and the persisted say lines. JSON columns are
            # encoded like add_message encodes them; say_is_fallback collapses
            # to the add_message 1/0/None contract.
            # #1058: the commit is a persist path too - an assistant row's
            # tool-call arguments are repaired exactly like add_message
            # repairs them, so a client that echoes a malformed (or empty)
            # arguments string can never store a poisoned row that no local
            # write can produce.
            tool_calls = message.get("tool_calls")
            if role == "assistant" and tool_calls:
                tool_calls = _sanitize_tool_calls(tool_calls)
            columns = ("conversation_id, role, content, tool_calls, tool_call_id,"
                       " images, attachments, sub_agent_transcript, say,"
                       " say_is_fallback, meta, duration_ms")
            say_is_fallback = message.get("say_is_fallback")
            values = [
                conversation_id, role, message.get("content", ""),
                json.dumps(tool_calls) if tool_calls is not None else None,
                message.get("tool_call_id"),
                json.dumps(message["images"]) if message.get("images") else None,
                json.dumps(message["attachments"]) if message.get("attachments") else None,
                json.dumps(message["sub_agent_transcript"]) if message.get("sub_agent_transcript") else None,
                message.get("say"),
                1 if say_is_fallback else (0 if say_is_fallback is not None else None),
                json.dumps(message["meta"]) if message.get("meta") else None,
                message.get("duration_ms"),
            ]
            if keep_ids:
                columns = "id, " + columns
                values.insert(0, normalized_ids[index])
            if message.get("created_at"):
                columns += ", created_at"
                values.append(message["created_at"])
            placeholders = ", ".join("?" for _ in values)
            await db.execute(
                f"INSERT INTO messages ({columns}) VALUES ({placeholders})", values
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
    rows = await get_message_rows(conversation_id)
    return rows


def _decode_message_row(r: dict) -> dict:
    """Decode the JSON-shaped columns of one message row, exactly as
    ``get_messages`` decoded them before the #1455 bound split."""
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
    return r


async def get_message_rows(
    conversation_id: int,
    limit: int | None = None,
    before_id: int | None = None,
):
    """#1455: the UI-facing transcript read, optionally BOUNDED.

    Param-less callers (agent replay, memory extract, Markdown export)
    keep today's full-transcript behavior. ``limit`` returns the newest
    ``limit`` rows (ascending id); ``before_id`` returns the newest
    ``limit`` rows strictly older than that id - the scroll-up cursor
    page. The window is fetched DESC + LIMIT and re-sorted ASC, so the
    scan stops at the bound instead of materializing the whole table.
    """
    sql = "SELECT * FROM messages WHERE conversation_id = ?"
    params: list = [conversation_id]
    if before_id is not None:
        sql += " AND id < ?"
        params.append(before_id)
    sql += " ORDER BY id DESC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    async with open_db() as db:
        cur = await db.execute(sql, params)
        rows = [dict(r) for r in await cur.fetchall()]
    rows.reverse()
    return [_decode_message_row(r) for r in rows]


async def get_max_message_id(conversation_id: int) -> int:
    """#1334 review (CodeRabbit, watch.py:122): the run-end watch's status
    lookup bounds its scan to the ended run. The wrapper captures the
    conversation's max message id BEFORE the claimed body runs (the run's
    trigger row is already persisted); the scan then reads only rows with
    id > that boundary, so a failed run that wrote no assistant message
    never reports a previous run's text. 0 when the conversation has no
    rows (the scan is then unbounded - nothing to bound against)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM messages WHERE conversation_id = ?",
            (int(conversation_id),),
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0


async def get_last_run_boundary(conversation_id: int) -> int:
    """#1334 review (CodeRabbit, watch.py:453, the idle path): the run
    boundary as seen at IDLE time - the max message id of a non-
    assistant row. LEGACY fallback only (round 3): a settled run now
    persists its OWN boundary with the stamp (last_settled_boundary -
    the max id captured BEFORE the claimed body ran), which is exact;
    this heuristic covers conversations whose settle predates the
    column. It is imperfect by construction (CodeRabbit, watch.py:129):
    the file-change summary is a SYSTEM row persisted AFTER the final
    assistant message, so a heuristic boundary can exclude the run's
    own status - the stamped boundary supersedes it."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM messages"
            " WHERE conversation_id = ? AND role != 'assistant'",
            (int(conversation_id),),
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0


async def stamp_conversation_settled(
    conversation_id: int,
    end_state: str,
    *,
    status: str = "",
    gen: int | None = None,
    boundary: int | None = None,
) -> None:
    """#1334 review (CodeRabbit, watch.py:451): persist the run's end
    state on the conversation so the idle shortcut reads it for EVERY
    conversation shape - an ordinary chat has no agents row, so
    last_status can never establish its last run state. Round 3
    (CodeRabbit, loop.py:5166): the claim releases BEFORE this stamp
    lands, so a later run can settle first - ``gen`` keys the stamp to
    the claiming run's generation (the same guard shape as the tape's
    claim-release): with a generation the write is refused unless the
    stored generation is OLDER, so a stale run never overwrites a newer
    run's state. ``status`` (round 3, watch.py:129) is the final
    assistant text the wrapper captured for this run; the idle shortcut
    reads it with the state, so an empty final message falls back to the
    end-state word instead of a backward scan. Round 4 (CodeRabbit,
    loop.py:5218/5322): the generation check and the UPDATE are ONE
    locked statement - a BEGIN IMMEDIATE write transaction carrying the
    stored generation in the WHERE. The old SELECT-then-UPDATE shape
    let two concurrent stamps both pass the check, and an older stamp
    overwrite a newer one in the gap between them. Best-effort: a stamp
    failure never kills the settle."""
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if gen is not None:
            cur = await db.execute(
                "UPDATE conversations"
                " SET last_settled_state = ?, last_settled_status = ?,"
                " last_settled_gen = ?, last_settled_boundary = ?"
                " WHERE id = ?"
                " AND (last_settled_gen IS NULL OR last_settled_gen < ?)",
                (str(end_state), str(status or ""),
                 int(gen),
                 int(boundary) if boundary is not None else None,
                 int(conversation_id), int(gen)),
            )
            if cur.rowcount == 0:
                # A newer (or equal) generation already stamped: this
                # run is stale. The guard rides the WHERE, so the check
                # and the write are one locked step - a concurrent newer
                # stamp can never be overtaken by an older one.
                return
        else:
            await db.execute(
                "UPDATE conversations"
                " SET last_settled_state = ?, last_settled_status = ?,"
                " last_settled_gen = ?, last_settled_boundary = ?"
                " WHERE id = ?",
                (str(end_state), str(status or ""), -1,
                 int(boundary) if boundary is not None else None,
                 int(conversation_id)),
            )
        await db.commit()


async def get_max_settled_generation() -> int:
    """#1334 review round 4 (CodeRabbit, loop.py:5218): the highest
    generation any settled stamp on this backend instance's database
    ever stored (0 when none). The run-generation counter is lifted
    past this at claim time, so a backend restart (the in-memory
    counter resets) can never mint generations BELOW a persisted
    stamp's generation - the generation guard would refuse every new
    stamp until the counter climbed back past the stored value."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT COALESCE(MAX(last_settled_gen), 0) FROM conversations")
        row = await cur.fetchone()
        return int(row[0]) if row else 0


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
    "retry_meta",
    # #1342: the scheduled fire's token ceiling (0 = unset).
    "token_ceiling",
)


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


async def update_agent(agent_id: str, fields: dict) -> dict | None:
    """Merge-update allowed columns; bumps updated_at. Returns the fresh row."""
    fields = {k: v for k, v in fields.items() if k in AGENT_FIELDS}
    if not fields:
        return await get_agent(agent_id)
    sets = ", ".join(f"{k} = ?" for k in fields)
    async with open_db() as db:
        await db.execute(
            f"UPDATE agents SET {sets}, updated_at = datetime('now') WHERE id = ?",
            (*fields.values(), agent_id),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def list_agents_for_conversation(conversation_id: int) -> list[str]:
    """The ids of agents pinned to a conversation BEFORE it is deleted
    (#1361 review): the FK is ON DELETE SET NULL, so a post-delete lookup
    by conversation_id matches nothing and the delete route's retry-state
    cleanup would silently skip the affected agents. Read the ids first;
    the cleanup runs after the delete succeeds."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT id FROM agents WHERE conversation_id = ?",
            (conversation_id,),
        )
        return [row["id"] for row in await cur.fetchall()]



SENTINEL_FIELDS = (
    "agent_id", "name", "schedule_type", "schedule_spec", "script",
    "timeout_seconds", "target_conversation_id", "state", "dampening",
    "last_payload_hash", "suppressed_count", "last_run_at", "last_state",
    "last_output", "error_count", "next_fire_at",
)


async def list_sentinels(agent_id: str) -> list[dict]:
    """All sentinel rows of one agent (#1359), oldest first."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM sentinels WHERE agent_id = ? ORDER BY created_at", (agent_id,)
        )
        return [dict(r) for r in await cur.fetchall()]


async def list_sentinels_all() -> list[dict]:
    """Every sentinel row (#1359), oldest first - the boot roll-forward's read."""
    async with open_db() as db:
        cur = await db.execute("SELECT * FROM sentinels ORDER BY created_at")
        return [dict(r) for r in await cur.fetchall()]


async def get_sentinel(sentinel_id: str) -> dict | None:
    async with open_db() as db:
        cur = await db.execute("SELECT * FROM sentinels WHERE id = ?", (sentinel_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def create_sentinel(fields: dict) -> dict:
    """Insert one sentinel row; returns it as a dict. `id` is required."""
    allowed = {"id", *SENTINEL_FIELDS}
    cols = [k for k in fields if k in allowed]
    sets = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    async with open_db() as db:
        await db.execute(
            f"INSERT INTO sentinels ({sets}) VALUES ({marks})",
            tuple(fields[k] for k in cols),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM sentinels WHERE id = ?", (fields["id"],))
        row = await cur.fetchone()
        return dict(row)


async def update_sentinel(sentinel_id: str, fields: dict) -> dict | None:
    """Merge-update allowed sentinel columns; bumps updated_at."""
    fields = {k: v for k, v in fields.items() if k in SENTINEL_FIELDS}
    if not fields:
        return await get_sentinel(sentinel_id)
    sets = ", ".join(f"{k} = ?" for k in fields)
    async with open_db() as db:
        await db.execute(
            f"UPDATE sentinels SET {sets}, updated_at = datetime('now') WHERE id = ?",
            (*fields.values(), sentinel_id),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM sentinels WHERE id = ?", (sentinel_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def update_sentinel_cas(
    sentinel_id: str, expected: dict, fields: dict
) -> dict | None:
    """#1359 review: merge-update a sentinel ONLY while the watched columns
    still hold `expected` values (a compare-and-set on the row's revision).

    Two callers: the tick's slot advance (expected next_fire_at == the slot
    the tick read, so a concurrent schedule edit's fresh slot is never
    overwritten) and the verdict write (expected script == the script that
    ran, so a run finishing after an edit cannot stamp verdict fields onto
    the new definition). Returns the fresh row when the write landed, None
    when it did not."""
    fields = {k: v for k, v in fields.items() if k in SENTINEL_FIELDS}
    if not fields:
        return await get_sentinel(sentinel_id)
    sets = ", ".join(f"{k} = ?" for k in fields)
    wheres = " AND ".join(f"{k} IS ?" for k in expected)
    async with open_db() as db:
        cur = await db.execute(
            f"UPDATE sentinels SET {sets}, updated_at = datetime('now')"
            f" WHERE id = ? AND {wheres}",
            (*fields.values(), sentinel_id, *expected.values()),
        )
        if cur.rowcount == 0:
            return None
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM sentinels WHERE id = ?", (sentinel_id,)
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def delete_sentinel(sentinel_id: str) -> bool:
    async with open_db() as db:
        cur = await db.execute("DELETE FROM sentinels WHERE id = ?", (sentinel_id,))
        await db.commit()
        return cur.rowcount > 0


async def compare_and_set_next_fire(
    agent_id: str, expected: str | None, value: str
) -> bool:
    """Write next_fire_at ONLY while the stored value is still `expected`.

    Atomic compare-and-set (#1373 review): a caller that read the slot,
    decided, and then wrote it in separate statements can lose the race --
    a schedule edit that commits in between would be silently overwritten.
    The WHERE clause makes the write itself the comparison, so a commit that
    changed the slot lands first and the stale write is a no-op. Returns
    True when the write landed."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE agents SET next_fire_at = ?, updated_at = datetime('now')"
            " WHERE id = ? AND next_fire_at IS ?",
            (value, agent_id, expected),
        )
        await db.commit()
        return cur.rowcount > 0


async def cas_next_fire_with_status(
    agent_id: str, expected: str | None, value: str, status_fields: dict
) -> bool:
    """CAS the slot AND write the run-status fields in ONE transaction.

    #1426 review (atomicity): fire_agent's park advances next_fire_at and
    then records the run's status. As two separate autocommit writes a
    crash between them leaves the slot advanced with NO status -- the
    missed fire has no durable evidence and the UI watcher sees the
    previous run's status forever. One transaction makes the pair atomic:
    either both land or neither does.

    The lost-CAS behavior is preserved deliberately: a concurrent edit
    that changed the slot first makes the CAS a no-op, but the status
    write STILL commits (standalone) -- the row must never stay
    last_status='running' without a run behind it. Returns True when the
    CAS landed (slot + status committed together)."""
    allowed = set(AGENT_FIELDS)
    fields = {k: v for k, v in status_fields.items() if k in allowed}
    sets = ", ".join(f"{k} = ?" for k in fields)
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE agents SET next_fire_at = ?, updated_at = datetime('now')"
            " WHERE id = ? AND next_fire_at IS ?",
            (value, agent_id, expected),
        )
        if cur.rowcount > 0:
            await db.execute(
                f"UPDATE agents SET {sets}, updated_at = datetime('now')"
                " WHERE id = ?",
                (*fields.values(), agent_id),
            )
            await db.commit()
            return True
        # Lost CAS: roll the slot attempt back, then commit the status
        # write standalone so the run's status is never dropped.
        await db.rollback()
    async with open_db() as db:
        await db.execute(
            f"UPDATE agents SET {sets}, updated_at = datetime('now')"
            " WHERE id = ?",
            (*fields.values(), agent_id),
        )
        await db.commit()
    return False


async def cas_next_fire_if(
    agent_id: str, expected_slot: str | None, expected_stype: str,
    expected_spec: str, value: str
) -> bool:
    """Write next_fire_at = value ONLY while the stored slot AND the stored
    schedule (type + spec) still equal what a prior read saw.

    #1426 review (PATCH recovery race): the handler's post-write recovery
    re-reads the row and recomputes the slot, then writes it. An idle PATCH
    moves next_fire_at itself, so recovery can fire with no fire at all;
    a SECOND concurrent PATCH committing a different schedule between the
    re-read and this write would then land the first handler's old-cadence
    slot under the second handler's schedule -- schedule and slot disagree,
    and ensure_scheduled preserves the wrong future slot. The WHERE clause
    makes the write conditional on the observed row: a concurrent edit
    lands first and this write is a no-op. Returns True when it landed."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE agents SET next_fire_at = ?, updated_at = datetime('now')"
            " WHERE id = ? AND next_fire_at IS ?"
            " AND schedule_type = ? AND schedule_spec = ?",
            (value, agent_id, expected_slot, expected_stype, expected_spec),
        )
        await db.commit()
        return cur.rowcount > 0


async def delete_agent(agent_id: str, *, db=None) -> bool:
    """Delete one agent row.

    ``db`` (#1397) runs the DELETE on a caller's open transaction and
    does NOT commit - the caller owns the commit, so a later failure in
    the caller's transaction rolls this delete back too. Without ``db``
    the delete is standalone: own connection, own commit."""
    if db is not None:
        cur = await db.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        return cur.rowcount > 0
    async with open_db() as own_db:
        cur = await own_db.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        await own_db.commit()
        return cur.rowcount > 0


# ---- fire queue (#1382) ----


async def enqueue_fire(
    agent_id: str, source: str, source_id: str, slot_ts: str,
    payload: str = "", one_shot: bool = False,
) -> dict | None:
    """Append one durable fire-queue row; returns it, or None when a row
    with the same source_id already exists (the UNIQUE dedupe against
    double-ticks and retries - #1382 AC 3).

    #1382 review: only the duplicate source_id conflict answers None -
    any other insert/commit failure PROPAGATES, so a caller can never
    report a lost row as queued. #1382 review round 2: the IntegrityError
    catch is narrowed to the source_id unique violation specifically -
    any OTHER integrity failure (an FK violation after the agent row was
    deleted, say) would otherwise answer None and the caller would report
    a lost run as 'already queued'. one_shot rides the row's payload
    (JSON) so a drained manual run keeps its #199 posture."""
    async with open_db() as db:
        try:
            cur = await db.execute(
                "INSERT INTO fire_queue (agent_id, source, source_id, slot_ts, payload)"
                " VALUES (?, ?, ?, ?, ?)",
                (agent_id, source, source_id, slot_ts,
                 json.dumps({"one_shot": True}) if one_shot else payload),
            )
            await db.commit()
        except Exception as exc:  # noqa: BLE001 - narrowed below
            if isinstance(exc, aiosqlite.IntegrityError) and (
                "fire_queue.source_id" in str(exc)
            ):
                # A duplicate source_id (a double tick already appended
                # this fire) - the existing row stands. The message check
                # is the discriminator: SQLite names the failing
                # constraint ("UNIQUE constraint failed:
                # fire_queue.source_id"), so an FK violation or any other
                # integrity failure PROPAGATES instead of masquerading as
                # a duplicate.
                return None
            raise
        cur = await db.execute(
            "SELECT * FROM fire_queue WHERE id = ?", (cur.lastrowid,)
        )
        return dict(await cur.fetchone())


def fire_row_one_shot(row: dict | None) -> bool:
    """#1382 review: the one-shot mode a queue row was enqueued with
    (the payload's JSON flag; an unreadable or empty payload = False)."""
    payload = (row or {}).get("payload") or ""
    if not payload:
        return False
    try:
        return bool(json.loads(payload).get("one_shot"))
    except (TypeError, ValueError):
        return False


async def recover_running_fires() -> list[dict]:
    """#1382 review: a queue row left 'running' across a restart is a
    crash leftover - the run that owned it died with the process. Move
    it back to 'pending' AND charge its attempt budget in ONE atomic
    UPDATE, so a crash between the two writes can never leave a pending
    row without the charge (an uncharged recovery would let the fire run
    past its retry budget). Returns the recovered rows."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM fire_queue WHERE state = 'running'"
        )
        rows = [dict(r) for r in await cur.fetchall()]
        if rows:
            # The state flip and the attempts charge commit together:
            # either both land or neither does (aiosqlite autocommit would
            # otherwise make the pair two independent durability points).
            await db.execute(
                "UPDATE fire_queue"
                " SET state = 'pending', attempts = attempts + 1"
                " WHERE state = 'running'"
            )
            await db.commit()
        return rows


async def list_pending_fires(agent_id: str | None = None) -> list[dict]:
    """Pending fire_queue rows, oldest first (the supersession rule reads
    them in that order; the drain picks the newest last)."""
    async with open_db() as db:
        if agent_id is None:
            cur = await db.execute(
                "SELECT * FROM fire_queue WHERE state = 'pending' ORDER BY id"
            )
        else:
            cur = await db.execute(
                "SELECT * FROM fire_queue WHERE state = 'pending' AND agent_id = ?"
                " ORDER BY id",
                (agent_id,),
            )
        return [dict(r) for r in await cur.fetchall()]


async def count_pending_fires() -> int:
    """How many fires are waiting anywhere (the sidebar poll reads it)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM fire_queue WHERE state = 'pending'"
        )
        return int((await cur.fetchone())[0])


async def claim_fire(fire_id: int) -> bool:
    """Atomically move one pending row to running. The conditional UPDATE
    is the claim lock: two ticks racing see one winner, the loser's
    rowcount is zero and it skips (#1382 Mechanics: 'the claim is the
    race guard')."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE fire_queue SET state = 'running' WHERE id = ? AND state = 'pending'",
            (fire_id,),
        )
        await db.commit()
        return cur.rowcount > 0


async def claim_pending_fire(agent_id: str, retry_count: int) -> dict | None:
    """#1382 review round 5 (owed demand): the retry budget rides the
    CLAIM itself. Selects the agent's newest pending row and flips it to
    running with `attempts <= retry_count` in the SAME conditional UPDATE
    - the budget guard is the claim's own WHERE clause, so there is no
    gap between the observation and the flip: a row a fire queued in
    between the drain's snapshot and this call cannot shift which row the
    budget is decided on. Returns the claimed row, or None when nothing
    is pending, another tick claimed it first, or the newest pending row
    is over budget (the UPDATE's guard rejects it; the row stays pending
    for the drain's visible cap-settle path)."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT id FROM fire_queue WHERE state = 'pending' AND agent_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (agent_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        upd = await db.execute(
            "UPDATE fire_queue SET state = 'running'"
            " WHERE id = ? AND state = 'pending' AND attempts <= ?",
            (row["id"], retry_count),
        )
        if upd.rowcount == 0:
            await db.commit()
            return None
        await db.commit()
        got = await db.execute(
            "SELECT * FROM fire_queue WHERE id = ?", (row["id"],),
        )
        fresh = await got.fetchone()
        return dict(fresh) if fresh else None


async def settle_fire(fire_id: int, state: str) -> bool:
    """Retire one running/pending row ('done' | 'failed' | 'superseded').
    Returns True when the write landed."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE fire_queue SET state = ? WHERE id = ?", (state, fire_id)
        )
        await db.commit()
        return cur.rowcount > 0


async def bump_fire_attempts(fire_id: int) -> int:
    """A drain attempt that never produced a run: increment attempts and
    return the new count (the attempts cap reads it)."""
    async with open_db() as db:
        await db.execute(
            "UPDATE fire_queue SET attempts = attempts + 1 WHERE id = ?",
            (fire_id,),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT attempts FROM fire_queue WHERE id = ?", (fire_id,)
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0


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



# ---- The shared agent board (#1462) ---------------------------------------
# One append-only log. Every writer goes through post_board_entry; every
# reader through list_board_entries. No update, no delete: the board is a
# ledger, not a mailbox (v0 ruling from the issue).

BOARD_KINDS = ("chat", "scheduled", "user")
BOARD_MAX_CHARS = 4000
BOARD_DEFAULT_LIMIT = 50
BOARD_MAX_LIMIT = 200


async def post_board_entry(
    author: str,
    kind: str,
    text: str,
    workspace: str | None = None,
    conversation_id: int | None = None,
) -> dict:
    """Append one board entry. Raises ValueError on a bad kind, an empty
    text, or an oversize body - callers surface the reason, nothing is
    truncated silently. Returns the stored row."""
    if kind not in BOARD_KINDS:
        raise ValueError(f"unknown board kind: {kind!r}")
    text = str(text or "")
    if not text.strip():
        raise ValueError("board entry text must not be empty")
    if len(text) > BOARD_MAX_CHARS:
        raise ValueError(
            f"board entry too long: {len(text)} characters (cap "
            f"{BOARD_MAX_CHARS})"
        )
    ws = normalize_workspace(workspace)

    async def _write():
        async with open_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "INSERT INTO board_entries (author, kind, text, workspace,"
                " conversation_id) VALUES (?, ?, ?, ?, ?)",
                (str(author or "unknown"), kind, text, ws,
                 int(conversation_id) if conversation_id is not None else None),
            )
            await db.commit()
            cur = await db.execute(
                "SELECT * FROM board_entries WHERE id = ?", (cur.lastrowid,)
            )
            return dict(await cur.fetchone())

    return await _retry_on_busy(_write)


async def list_board_entries(
    limit: int = BOARD_DEFAULT_LIMIT, kind: str | None = None,
    workspace: str | None = None,
) -> list[dict]:
    """The newest board entries, oldest-first (the UI renders top-down).

    ``kind`` filters to one author kind; ``workspace`` scopes to ONE
    workspace's board (None = the Default pseudo-workspace's - an explicit
    scope, never 'all workspaces': the board is per-workspace like the
    chat registry, and a cross-workspace feed would leak other
    projects' conversations into this one's sidebar)."""
    if kind is not None and kind not in BOARD_KINDS:
        raise ValueError(f"unknown board kind: {kind!r}")
    limit = max(1, min(int(limit), BOARD_MAX_LIMIT))
    ws = normalize_workspace(workspace)
    sql = "SELECT * FROM board_entries"
    conds, params = [], []
    if kind is not None:
        conds.append("kind = ?")
        params.append(kind)
    if ws is None:
        conds.append("workspace IS NULL")
    else:
        conds.append("workspace = ?")
        params.append(ws)
    sql += " WHERE " + " AND ".join(conds) + " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    async with open_db() as db:
        cur = await db.execute(sql, tuple(params))
        rows = [dict(r) for r in await cur.fetchall()]
    rows.reverse()  # newest page, oldest-first for the feed
    return rows


async def board_entry_count(workspace: str | None = None) -> int:
    """Total entries on one workspace's board (the ticker's count base)."""
    ws = normalize_workspace(workspace)
    async with open_db() as db:
        if ws is None:
            cur = await db.execute(
                "SELECT COUNT(*) AS n FROM board_entries WHERE workspace IS NULL")
        else:
            cur = await db.execute(
                "SELECT COUNT(*) AS n FROM board_entries WHERE workspace = ?",
                (ws,))
        row = await cur.fetchone()
        return int(row["n"])


async def board_entries_since(
    since: int, workspace: str | None = None,
) -> int:
    """#1462 review (minor): count ONE workspace's entries newer than a
    seen entry id. The id is a global autoincrement, so it can never be
    subtracted from the workspace's total - the count must be rows in
    THIS workspace with id > since."""
    ws = normalize_workspace(workspace)
    async with open_db() as db:
        if ws is None:
            cur = await db.execute(
                "SELECT COUNT(*) AS n FROM board_entries "
                "WHERE workspace IS NULL AND id > ?", (since,))
        else:
            cur = await db.execute(
                "SELECT COUNT(*) AS n FROM board_entries "
                "WHERE workspace = ? AND id > ?", (ws, since))
        row = await cur.fetchone()
        return int(row["n"])


# ---- #1334: run-end watches (watch_run) ------------------------------------
# One durable row per (subscriber, target) pair (the unique index above).
# The row survives a backend restart; the notice it motivates is
# best-effort process-local. Every state flip goes through the CAS-shaped
# helpers below (UPDATE ... WHERE state = 'active') so a concurrent settle
# and list sweep can never double-fire or resurrect a retired watch.

WATCH_DEFAULT_TIMEOUT_HOURS = 12
WATCH_TIMEOUT_MAX_HOURS = 72


async def upsert_run_watch(subscriber_id: int, target_id: int,
                           timeout_hours: float = WATCH_DEFAULT_TIMEOUT_HOURS,
                           ) -> dict:
    """Create or REPLACE the watch on one (subscriber, target) pair
    (#1334: stacking is the noise trap - a second watch replaces the
    first, whatever state the first was in). Returns the stored row."""
    now = datetime.now()
    expires = (now + timedelta(hours=float(timeout_hours))).isoformat(
        timespec="seconds")
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO run_watches (subscriber_conversation_id,"
            " target_conversation_id, state, created_at, expires_at)"
            " VALUES (?, ?, 'active', ?, ?)"
            " ON CONFLICT(subscriber_conversation_id,"
            " target_conversation_id) DO UPDATE SET"
            " state = 'active', created_at = excluded.created_at,"
            " expires_at = excluded.expires_at",
            (int(subscriber_id), int(target_id),
             now.isoformat(timespec="seconds"), expires),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM run_watches WHERE subscriber_conversation_id=?"
            " AND target_conversation_id=?",
            (int(subscriber_id), int(target_id)))
        return dict(await cur.fetchone())


async def list_run_watches(subscriber_id: int) -> list[dict]:
    """Every watch row of one subscriber (any state), oldest-first."""
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM run_watches WHERE subscriber_conversation_id=?"
            " ORDER BY id", (int(subscriber_id),))
        return [dict(r) for r in await cur.fetchall()]


async def cancel_run_watch(subscriber_id: int, target_id: int) -> bool:
    """Flip one ACTIVE watch to cancelled (the subscriber's own undo).
    False when no active watch exists on the pair."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE run_watches SET state = 'cancelled'"
            " WHERE subscriber_conversation_id=? AND target_conversation_id=?"
            " AND state = 'active'",
            (int(subscriber_id), int(target_id)))
        await db.commit()
        return cur.rowcount > 0


async def fire_run_watches_for_target(target_id: int) -> list[dict]:
    """Claim every ACTIVE watch on one target, CAS to 'fired' (#1334).

    Returns the claimed rows. The state flip IS the claim: a run settling
    twice (crash + retry) or a concurrent sweep claims each watch once.
    Expired rows are NOT claimed here (they never fire); the lazy sweep
    below retires them at settle and list time."""
    now_iso = datetime.now().isoformat(timespec="seconds")
    async with open_db() as db:
        cur = await db.execute(
            "SELECT * FROM run_watches WHERE target_conversation_id=?"
            " AND state = 'active'", (int(target_id),))
        rows = [dict(r) for r in await cur.fetchall()]
        claimed = []
        for row in rows:
            # Expired-at-claim: retire instead of firing (the lazy expiry,
            # no timer thread). An expired watch never fires.
            # #1334 review (CodeRabbit, database.py:3256): the UPDATE
            # carries the SAME expiry check as the read. Without it, a
            # subscriber who REPLACES the watch in the gap between the
            # SELECT and the UPDATE (upsert resets expires_at to +12h)
            # would have the NEW watch marked expired by this UPDATE -
            # the subscriber gets no notice for the next run end. The
            # expiry check on the UPDATE makes it apply only to rows that
            # are STILL overdue at write time.
            if str(row.get("expires_at") or "") <= now_iso:
                await db.execute(
                    "UPDATE run_watches SET state = 'expired' WHERE id=?"
                    " AND state = 'active' AND expires_at <= ?",
                    (row["id"], now_iso))
                continue
            cur = await db.execute(
                "UPDATE run_watches SET state = 'fired' WHERE id=?"
                " AND state = 'active'", (row["id"],))
            if cur.rowcount > 0:
                claimed.append(row)
        await db.commit()
        return claimed


async def sweep_expired_run_watches(subscriber_id: int | None = None) -> None:
    """Lazy expiry sweep (#1334): flip overdue ACTIVE rows to 'expired'.
    Called at settle time and at watch_run(list) time - never by a timer
    thread. An expired watch is visible in the subscriber's list, never
    silent."""
    now_iso = datetime.now().isoformat(timespec="seconds")
    sql = "UPDATE run_watches SET state = 'expired' WHERE state = 'active' AND expires_at <= ?"
    params: tuple = (now_iso,)
    if subscriber_id is not None:
        sql += " AND subscriber_conversation_id = ?"
        params = (now_iso, int(subscriber_id))
    async with open_db() as db:
        await db.execute(sql, params)
        await db.commit()


async def retire_run_watch(subscriber_id: int, target_id: int,
                           state: str) -> bool:
    """Retire one pair's ACTIVE watch (the idle shortcut's immediate fire:
    the row is claimed AND retired the moment the notice is delivered -
    the CAS shape keeps a concurrent settle from resurrecting it).

    #1334 review (CodeRabbit, watch.py:424): returns True when THIS call
    claimed the row (the CAS flipped an 'active' row), False when a
    concurrent settle already claimed it. The idle shortcut delivers only
    after a successful claim, so a concurrent settle cannot deliver the
    same watch a second time."""
    async with open_db() as db:
        cur = await db.execute(
            "UPDATE run_watches SET state = ?"
            " WHERE subscriber_conversation_id=? AND target_conversation_id=?"
            " AND state = 'active'",
            (state, int(subscriber_id), int(target_id)))
        await db.commit()
        return cur.rowcount > 0
