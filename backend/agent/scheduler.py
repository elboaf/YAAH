"""Scheduled agents (issue #41): first-class, user-scheduled recurring runs.

Agents live in the SQLite `agents` table (durable — the Tauri supervisor
respawns the backend on crash, and schedules must survive that), each with a
pinned conversation of chat_type='agent'. The scheduler is an asyncio task
in the FastAPI lifespan: it ticks periodically, computes due agents from the
database, and fires each as a turn via run_agent.

Spec decisions implemented here:
- First fire is never immediate: it lands after the first interval / at the
  next clock slot ("Run now" in the dialogue covers testing).
- Missed fires while no backend was alive are SKIPPED silently — no
  catch-up on launch; overdue next_fire_at values roll forward at boot.
- Failed fires retry per the GLOBAL retry setting (config "agents":
  retry_count / retry_backoff_minutes), not per-agent.
- Runs fire in parallel with the user's turn and each other, unlimited.
  The one guard that remains is per-conversation: a fire while that
  same chat is mid-turn is postponed briefly rather than dropped on the
  run-lock error (the spec's accepted collision risk is about the shared
  working tree, not double-firing one chat).
"""
import asyncio
import contextlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from backend.agent.config import load_config, qualify_model_scope, save_config
from backend.db.database import (
    MAX_EVENT_ATTEMPTS,
    add_agent_event,
    retire_pending_events,
    claim_pending_events,
    fire_timer_event,
    get_agent,
    get_due_timers,
    get_pending_events,
    get_conversation_meta,
    list_agents,
    list_instructions,
    clear_events_retry_park,
    postpone_timer,
    reconcile_exhausted_pending_events,
    set_events_manual_required,
    set_events_retry_after,
    settle_parked_arrivals,
    settle_pending_events,
    settle_parked_row_answered,
    settle_timer,
    unclaim_agent_events,
    update_agent as _db_update_agent,
)

# #1263: parked-question reads for the resume producer.
from backend.db.database import (
    get_agent_events,
    get_messages,
    get_parked_question,
    get_parked_row_by_id,
)


def _patch(agent_id: str, **fields) -> dict | None:
    """Merge-update one agent row (dict-form wrapper over the DB layer)."""
    return _db_update_agent(agent_id, fields)

log = logging.getLogger("yaah.scheduler")

VALID_SCHEDULE_TYPES = ("interval", "daily", "weekly")
# #1139: scheduled agents v1 fires as a FIXED profile — every fire is
# autonomous, never speaks, starts from fresh context, and keeps all runs.
# The approval_policy / say_mode / memory_enabled / allow_ask_user /
# retention columns stay in the schema as dead data (no migration, no
# wipe); nothing below reads them. v2 will not reuse these fields.
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# Interval bounds: below this would hammer the model provider; above a
# month makes "next fire" effectively meaningless.
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 60 * 24 * 30

# How often the scheduler wakes up to look for due agents.
TICK_SECONDS = 30

# #1292 review round 5 (CodeRabbit): grace window for the periodic
# stranded-claim recovery. A claimed parked row younger than this may
# still belong to a live answer task (its settle or cancellation
# cleanup owns it - and the live-task registry skips it regardless);
# an OLDER claimed row has no live task behind it, so the tick's
# recovery sweep re-drives it without waiting for a restart.
RECOVERY_GRACE_SECONDS = 120

# #1262 decision 6: a timer whose target is busy postpones this long per
# tick (unbounded, stays pending). Mirrors master's busy-postpone window.
BUSY_RETRY_SECONDS = 60

_task: asyncio.Task | None = None

# #1314: per-fire retry bookkeeping for the RESTORED v1 direct-fire path
# (in-memory on purpose, the 1297557e posture: a restart resets retry
# attempts - the schedule itself survives, attempts don't). The v2 inbox
# machinery keeps its own DB-side bookkeeping (agent_events.attempts);
# nothing produces inbox events for created agents anymore, so the two
# never meet. agent_id -> {"attempts": int, "scheduled_next": iso}
_retry_state: dict[str, dict] = {}

# #1261: in-flight drain batches, so the arrival trigger never starts a
# second concurrent drain for the same agent. agent_id -> {"started": mono}
_draining: dict[str, dict] = {}
# Set by every inbox producer (tick slot events, wake appends, run-now
# appends): the loop drains immediately instead of waiting for the next
# 30s tick - wake keeps its sub-5s latency, run-now fires in milliseconds.
_arrival_event: asyncio.Event | None = None
# The scheduler's own loop (#1261 review): notify_arrival marshals a
# cross-thread set through it when a producer (LAN listener) runs on a
# different loop.
_scheduler_loop: asyncio.AbstractEventLoop | None = None

# Strong refs to the run tasks. The event loop holds only weak refs to
# tasks, so an unreferenced create_task can be garbage-collected mid-run
# at its next await — the run silently vanishes (no error, no finally),
# leaving last_status="running" forever. This set is what keeps them alive.
_fire_tasks: set[asyncio.Task] = set()

# Process-local catch-up buffer for both interactive and scheduled runs.
# seq is the total appended so far (the frontend polls with `after`).
# The buffer resets at the start of each fire - but the sequence counter
# does NOT (#1182 review round 8): `seq` is the resume key the frontend
# polls with (`after`), and a per-run reset made every later run's events
# replay from index 0. A reconnect reconciler holding the old run's
# offset asked for `after=<old seq>` and the fresh run's events - all
# indexed from 0 - fell before it and were silently dropped.
TAPE_EVENT_CAP = 400
# #1203 (ADR-0036): the buffer map is keyed by the hub's key namespace -
# INT ids for local conversations (interactive + scheduled) and
# owner-qualified strings ("remote:<owner>:<conv>") for remote-owned
# turns. The remote driver arms/settles/appends through the same three
# functions below; nothing else about the buffer shape changes.
_tape_buffers: dict[object, dict] = {}

# #1182 review round 11 (CodeRabbit): guards every read-modify-write of
# the tape buffers. The interactive writer (loop.py's tap) and the REST
# reader (tape_snapshot) can run on DIFFERENT threads - the LAN host
# serves its handlers through asyncio.to_thread - and an unguarded
# snapshot could return an events slice from AFTER the captured cursor
# (the next pull then re-delivers those events and the client's
# appendTape, which concatenates without dedup, doubles them). A
# threading.Lock (not an asyncio one) covers both shapes: CPython dict
# ops are atomic under the GIL, but the slice + seq read must be ONE
# step, and the writers' re-stamp/rearm/settle are read-modify-writes
# too. Held only for microseconds of pure dict work - never across an
# await.
_tape_lock = threading.Lock()

_TAPE_FIELDS = (
    "type", "text", "name", "command", "chunk", "result", "message",
    # #93: ask_user's payload — without args the open chat cannot render the
    # question card, without call_id the answer cannot be routed back.
    "args", "call_id",
    # #1229 review: a fatal driver error must read as fatal on the tape
    # too - a catch-up reader settles its running state on the flag.
    "fatal",
    # #1182 review round 14: tool_result's duration feeds the chip's
    # elapsed readout, and the mirror's catch-up drain renders tape
    # events through tapeChunkForEvent - without the field the drained
    # chip loses its duration the live path shows.
    "duration_ms",
    # #1316 review (CodeRabbit, Major): the park mark must survive the
    # trim - the local loop's park frame carries "parked": True plus a
    # "question parked" reason (#1295), and the client's parked-stop
    # predicates (tapeHasParkedStop / tapeOutcomeIsPark) read exactly
    # these fields off the snapshot. Trimmed away, a real parked stop
    # reads as a cancellation: the drain clears the question lane and
    # the terminal reconcile wipes the parked card (#1316's bug shape,
    # through the tape path). The remote driver's parks carry the
    # reason-only shape and ride the same fields.
    "parked", "reason",
)
_TAPE_VALUE_CAP = 2000


async def hydrate_parked_question(snap: dict, conv_id) -> dict:
    """#1263: add the durable parked-row hydration to a tape snapshot.

    When the snapshot carries no live pending_question, the
    conversation's still-`parked` row hydrates the card (the run ended
    mid-question; the row is the truth - it survives a restart). The
    snapshot itself stays sync (a hot read never blocks on the DB);
    the async endpoints call this after the sync read. Best-effort: a
    failed DB read leaves the snapshot unchanged."""
    if snap.get("pending_question") is not None:
        return snap
    if not isinstance(conv_id, int):
        return snap
    try:
        from backend.db.database import get_parked_question_by_conv
        row = await get_parked_question_by_conv(conv_id)
        if row is None:
            return snap
        import json as _json
        try:
            args = _json.loads(row["question"])
        except Exception:  # noqa: BLE001 - the raw text is the payload
            args = {"question": row["question"]}
        if not isinstance(args, dict):
            args = {"question": row["question"]}
        # #1263 review (CodeRabbit): hydrate BY the stored kind. A plan
        # row ({plan, kind: "plan"}) must restore through the plan-gate
        # lane (the client's plan consumer reads pending_gate.kind),
        # never the question lane (which reads args.question - a plan
        # payload has none and the card renders empty).
        if args.get("kind") == "plan":
            gate = snap.get("pending_gate")
            if not isinstance(gate, dict) or gate.get("kind") != "plan":
                snap["pending_gate"] = {
                    "call_id": row["call_id"],
                    "kind": "plan",
                    "args": {"plan": args.get("plan") or ""},
                }
            return snap
        snap["pending_question"] = {"call_id": row["call_id"], "args": args}
    except Exception:  # noqa: BLE001 - hydration is best-effort
        pass
    return snap


def tape_snapshot(conv_id, after: int = 0) -> dict:
    """Events appended to conv_id's buffer after index `after`, plus the
    run state. `offset` lets the caller resume without re-fetching.

    #1182 review round 2: `running` answers for ANY run in the
    conversation, not just a scheduled fire. The buffer's running flag
    is stamped True by both owners (the scheduler fire and run_agent's
    interactive claim) but only the scheduler's finally clears it - an
    interactive run would leave the flag stuck True and read as "still
    running" forever. The live claim set (agent_is_running) is the
    authoritative answer for interactive runs; a fire keeps the buffer
    flag while its own task owns the conversation.

    #1182 review round 14 (CodeRabbit, "Restore an unanswered question
    when a client subscribes mid-run"): the snapshot also carries the
    conversation's PENDING ask_user question (the run's current gate).
    A client that subscribes mid-run seeds its catch-up cursor past the
    question's tool_start, so the question reducer never sees it - the
    snapshot is the hydration source. The payload is the question's
    registration data (call_id, args), never the answer.

    #1182 review round 14 (CodeRabbit, "Keep tape sequence IDs scoped to
    a backend instance"): the snapshot also carries the backend epoch.
    A client whose cursors came from a DIFFERENT instance (a restart:
    the sequences start at 0 again) resets both cursors on this signal
    instead of discarding the new run's frames."""
    from backend.agent.loop import (
        agent_is_running, pending_gate_record, pending_question_snapshot,
    )
    from backend.agent.hub import BACKEND_EPOCH

    # #1182 review round 11 (CodeRabbit): the events slice and the offset
    # are captured as ONE step under the tape lock - a writer on another
    # thread must not be able to append between the two reads (the next
    # pull would then re-deliver the appended event and the client's
    # appendTape, which concatenates without dedup, would double it).
    with _tape_lock:
        snap = _tape_snapshot_locked(conv_id, after)
    # #1203: a qualified remote key reads its OWN owner's pending
    # question (the registration is keyed (owner, conv)); the local
    # snapshot keeps reading the local record only.
    if isinstance(conv_id, str) and conv_id.startswith("remote:"):
        parts = conv_id.split(":")
        if len(parts) == 3:
            snap["pending_question"] = pending_question_snapshot(
                parts[2], owner_id=parts[1])
        else:
            snap["pending_question"] = None
    else:
        snap["pending_question"] = pending_question_snapshot(conv_id)
        # #1263: the durable parked-row hydration is added by the async
        # endpoints (the snapshot itself stays sync - a hot read must
        # never block on the DB); see _hydrate_parked_question below.
    # #1229 review round 16: the pending APPROVAL/PLAN gate rides its
    # own snapshot field (the question lane never hydrates from an
    # approval record and vice versa). Owner-qualified remote keys
    # read their own owner's record, same discipline as above.
    if isinstance(conv_id, str) and conv_id.startswith("remote:"):
        parts = conv_id.split(":")
        snap["pending_gate"] = pending_gate_record(
            parts[2], owner_id=parts[1]) if len(parts) == 3 else None
    else:
        snap["pending_gate"] = pending_gate_record(conv_id)
    # #1229 review round 6: the drained queued_autosend items' custody
    # record rides the snapshot - a client that missed the live handoff
    # frame (ws-only drop) recovers the prompts here. Local int keys
    # only (the remote-qualified keys have no local claim surface).
    if isinstance(conv_id, int):
        from backend.agent.loop import handoff_custody_snapshot
        snap["handoff_items"] = handoff_custody_snapshot(conv_id)
    snap["epoch"] = BACKEND_EPOCH
    return snap


def _tape_snapshot_locked(conv_id, after: int) -> dict:
    """The buffer read of tape_snapshot - caller must hold _tape_lock."""
    from backend.agent.loop import agent_is_running

    buf = _tape_buffers.get(conv_id)
    # #1203: the live-claim set is the LOCAL conversation surface (an int
    # id); a remote-qualified key has no entry there, so its running
    # truth comes from the buffer flag alone (the remote driver arms and
    # settles its own buffer).
    locally_claimed = isinstance(conv_id, int) and agent_is_running(conv_id)
    if buf is None:
        # No buffer: only a claimed run (interactive or a fire about to
        # stamp) can be running.
        return {"running": locally_claimed, "offset": after, "events": []}
    return {
        # The buffer flag is authoritative while its owner runs (the
        # scheduler finally clears it); the live claim set catches the
        # interactive run, whose own finally clears its owner-tagged
        # buffer. Either True means a run is in flight.
        # A settled buffer (a finished interactive run retired by
        # settle_interactive_tape) never reports running: the claim set
        # catches a new interactive run in flight.
        "running": (buf["running"] and not buf.get("settled"))
        or locally_claimed,
        "offset": buf["seq"],
        # The resume slice may contain only a handoff, or be empty.
        "outcome": buf.get("outcome"),
        "persisted_text": buf.get("persisted_text"),
        # #1182 review round 8: `after` is a resume cursor from an earlier
        # poll. Clamp it into the buffer's live window so an offset from a
        # pre-reset buffer (or a cursor above seq) can never index before
        # the oldest buffered event or past the end.
        "events": buf["events"][
            max(0, min(after, buf["seq"]) - (buf["seq"] - len(buf["events"])))
        :],
    }


def rearm_interactive_tape(conv_id, scheduled: bool = False) -> dict:
    """Arm the tape for the run that just claimed `conv_id`; returns the
    buffer object this run owns (the writer passes it back as
    `_tape_append(..., expected=...)` so its ownership check and its
    append are one atomic step).

    WHO is calling decides ownership - the caller STATES its role with
    `scheduled`; nothing is inferred from timing:

    - `scheduled=True`: a scheduled fire's run_agent. The fire stamped its
      buffer immediately before entering run_agent and holds a reference to
      that exact object for settlement. Keep whatever
      buffer is live now and return.
    - `scheduled=False` (default): an interactive run. A live SCHEDULED
      buffer can only be a fire that lost the claim race (round 13), so it
      is retired; then a fresh interactive buffer is armed.

    Why not a claim-generation comparison (#1182 review round 14, first
    cut): the fire stamps BEFORE its claim exists, so the stamp always read
    generation None while the claim later minted a real one - the
    comparison retired every successful fire's own buffer at rearm. The
    caller's role has no such window.

    #1182 review round 4: a SETTLED buffer (a finished fire or a finished
    interactive run) never keeps ownership of the conversation - the next
    run re-arms its own.

    #1182 review round 11 (CodeRabbit): a refused fire (busy / claim
    refusal) must never be mistaken for a live one. Its run_agent is
    refused BEFORE the claim body that would call this, so a refused fire
    neither re-arms nor retires anything here.
    """
    with _tape_lock:
        buf = _tape_buffers.get(conv_id)
        live = bool(buf is not None and buf.get("running") and not buf.get("settled"))
        if live and scheduled:
            # The claimed generator is this tape's one writer: it
            # appends only into the buffer object it stamped (identity-
            # checked, atomically, in _tape_append). A fire that LOST the
            # claim race never gets here - its run_agent is refused before
            # the claim body that calls rearm - so a live buffer is its
            # own, never a competitor's.
            return buf
        if live and not scheduled:
            # An interactive run claimed the conversation; a still-live
            # SCHEDULED buffer is a fire that lost the claim race (its
            # stamp outlived its own claim refusal, round 13). Retire it
            # (settled - its events stay readable for catch-up) and arm
            # the winner's buffer below, continuing the cumulative
            # sequence.
            buf["running"] = False
            buf["settled"] = True
        # #1182 review round 8: the fresh buffer CONTINUES the
        # conversation's cumulative sequence - a reset-to-0 here made
        # every later interactive run replay from index 0 and starve a
        # client resuming with the old run's offset. The events list is
        # still fresh (the old run's events stay readable until the new
        # appends trim them out).
        # Round 13: a buffer retired by the branch above is gone from the
        # map's ownership view, but its sequence still counts - read the
        # seq from the (retired) buffer before replacing it.
        armed = {
            "seq": buf["seq"] if buf is not None else 0,
            "running": True, "events": [], "owner": "interactive",
        }
        _tape_buffers[conv_id] = armed
        return armed


def mark_persisted_text(conv_id, row_id: int) -> None:
    """The claimed generator has just committed an assistant emission."""
    with _tape_lock:
        buf = _tape_buffers.get(conv_id)
        if buf and buf.get("running") and row_id is not None:
            buf["persisted_text"] = {"row_id": row_id, "seq": buf["seq"]}


def settle_interactive_tape(conv_id, expected: dict | None = None) -> None:
    """Settle and RETIRE the conversation's interactive tape buffer.

    #1229 review: with `expected` (the exact buffer object the run
    stamped or pre-armed) the settlement is identity-guarded the same
    way `_tape_append` guards its writes: a driver that releases its
    claim BEFORE settling can be overtaken by a successor's rearm, and
    must never retire the successor's fresh buffer. `expected=None`
    keeps the key-only settlement the pre-existing callers rely on.

    The buffer stays in place (the reconnect catch-up poll still serves
    its events), but its running flag clears and the owner tag leaves
    the interactive set: a settled buffer is no longer a live writer, so
    the next interactive run re-arms its own instead of appending into a
    dead run's buffer (#1182 review round 4). A buffer a scheduled fire
    owns is left alone - the fire's own finally settles it.

    #1182 review round 11: the owner check + flag writes are one locked
    # step - a concurrent snapshot must never observe the half-settled
    # buffer (running already False while the owner tag still reads
    # "interactive")."""
    with _tape_lock:
        buf = _tape_buffers.get(conv_id)
        if buf is None:
            return
        if expected is not None and buf is not expected:
            # The caller's buffer was REPLACED after it stamped: a
            # successor run owns this key now and settles its own
            # buffer. Retiring it here would make the live successor
            # read as running:false to every catch-up reader.
            return
        if buf.get("owner") == "interactive":
            buf["running"] = False
            # A settled buffer is no longer a live writer: the next
            # interactive run re-arms its own instead of appending into
            # this dead run's buffer.
            buf["owner"] = "settled"


def _tape_append(conv_id, event: dict, expected: dict | None = None) -> bool:
    """Append one event to the conversation's tape; True if it landed.

    #1182 review round 14 (independent verification, "keep the ownership
    check and append atomic"): with `expected` (the exact buffer object the
    caller stamped) the ownership test and the append are ONE locked step.
    A writer that checks in one lock acquisition and appends in another can
    be overtaken by a rearm that replaces the buffer in between, and would
    then write its event into a run that is not its own. `expected=None`
    keeps the unconditional append every pre-existing caller relies on.
    """
    trimmed = {k: v for k in _TAPE_FIELDS if (v := event.get(k)) is not None}
    for k, v in trimmed.items():
        if isinstance(v, str) and len(v) > _TAPE_VALUE_CAP:
            trimmed[k] = v[:_TAPE_VALUE_CAP]
        elif isinstance(v, dict):
            # Structured fields (ask_user's args, #93) feed the question
            # card: cap their string values in place so the payload stays
            # usable (bounded, not dropped) instead of let loose in the
            # buffer.
            trimmed[k] = {
                ik: (iv[:_TAPE_VALUE_CAP] if isinstance(iv, str) and len(iv) > _TAPE_VALUE_CAP else iv)
                for ik, iv in v.items()
            }
        elif isinstance(v, list) and len(json.dumps(v, ensure_ascii=False)) > _TAPE_VALUE_CAP:
            trimmed[k] = {"truncated": True}
    # #1182 review round 11 (CodeRabbit): the buffer mutation is one
    # locked step - the events append, the seq bump and the trim are a
    # single unit, so a concurrent snapshot can never slice a half-
    # applied append. The hub cursor note stays OUTSIDE the lock (it
    # takes the hub's own lock; no ordering hazard, and the note is a
    # catch-up aid that must never hold the tape lock across modules).
    with _tape_lock:
        buf = _tape_buffers.setdefault(
            conv_id, {"seq": 0, "running": False, "events": []}
        )
        if expected is not None and buf is not expected:
            # The caller's buffer was REPLACED after it stamped (an
            # interactive run rearmed over a scheduled stamp): this event
            # belongs to a tape the caller no longer owns.
            return False
        # #1182 review round 14: the event carries its sequence on the
        # wire - the client's catch-up drain records each drained
        # event's sequence into its delivered-sequence dedup state, so
        # a socket frame that lands AFTER the drain cannot append the
        # same event a second time.
        trimmed["tape_seq"] = buf["seq"] + 1
        if trimmed.get("type") in ("done", "error", "stopped"):
            # Keep the latest terminal event for this buffer only. Rearm
            # starts a fresh buffer even though sequence numbers continue.
            buf["outcome"] = trimmed
        buf["events"].append(trimmed)
        buf["seq"] += 1
        if len(buf["events"]) > TAPE_EVENT_CAP:
            del buf["events"][: len(buf["events"]) - TAPE_EVENT_CAP]
        seq = buf["seq"]
    # #1182 review round 10 (CodeRabbit, gap 1): every tape append also
    # advances the hub's per-conversation tape cursor. The cursor is the
    # sequence the buffer assigned, so the reconnect catch-up drain
    # (which polls with hub.tape_cursor) resumes exactly where the live
    # paths stopped - events already delivered over the socket are
    # never re-fetched by a later reconnect.
    try:
        from backend.agent import hub as hub_mod

        hub_mod.note_tape_seq(conv_id, seq)
    except Exception:  # noqa: BLE001 - the cursor is a catch-up aid;
        # a hub import hiccup must never break a run's tape recording.
        log.debug("tape cursor note failed conv=%s", conv_id, exc_info=True)
    return True


# ---- schedule math ----------------------------------------------------------

def parse_schedule_spec(schedule_spec: str) -> dict:
    try:
        spec = json.loads(schedule_spec or "{}")
        return spec if isinstance(spec, dict) else {}
    except json.JSONDecodeError:
        return {}


def normalize_schedule(schedule_type: str, schedule_spec) -> tuple[str, str]:
    """Validate a (type, spec) pair; returns the sanitized JSON spec string.
    Accepts a dict or a JSON string (rows come back from SQLite as text).
    Invalid pieces fall back to a 60-minute interval rather than poisoning
    the fire computation every tick."""
    if isinstance(schedule_spec, str):
        schedule_spec = parse_schedule_spec(schedule_spec)
    schedule_spec = schedule_spec or {}
    stype = schedule_type if schedule_type in VALID_SCHEDULE_TYPES else "interval"
    if stype == "interval":
        try:
            minutes = int(schedule_spec.get("minutes"))
        except (TypeError, ValueError):
            minutes = 60
        minutes = max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, minutes))
        return stype, json.dumps({"minutes": minutes})
    time_of_day = str(schedule_spec.get("time") or "09:00").strip()
    try:
        datetime.strptime(time_of_day, "%H:%M")
    except ValueError:
        time_of_day = "09:00"
    if stype == "weekly":
        try:
            weekday = int(schedule_spec.get("weekday"))
        except (TypeError, ValueError):
            weekday = 0
        weekday = max(0, min(6, weekday))  # 0 = Monday
        return stype, json.dumps({"weekday": weekday, "time": time_of_day})
    return stype, json.dumps({"time": time_of_day})


def compute_next_fire(
    schedule_type: str, schedule_spec: str, after: datetime | None = None
) -> datetime:
    """The next fire strictly AFTER `after` (local time) — the "never
    immediately on save" rule falls out of this directly: save-time passes
    `now`, so the earliest possible fire is one full interval / the next
    clock slot away."""
    after = after or datetime.now()
    stype, spec_str = normalize_schedule(schedule_type, schedule_spec)
    spec = parse_schedule_spec(spec_str)
    if stype == "interval":
        return after + timedelta(minutes=spec["minutes"])
    scheduled = datetime.strptime(spec["time"], "%H:%M")
    candidate = after.replace(hour=scheduled.hour, minute=scheduled.minute,
                              second=0, microsecond=0)
    if stype == "weekly":
        candidate += timedelta(days=(spec["weekday"] - after.weekday()) % 7)
    if candidate <= after:
        candidate += timedelta(days=7 if stype == "weekly" else 1)
    return candidate


def describe_schedule(schedule_type: str, schedule_spec: str) -> str:
    stype, spec_str = normalize_schedule(schedule_type, schedule_spec)
    spec = parse_schedule_spec(spec_str)
    if stype == "interval":
        minutes = spec["minutes"]
        if minutes % 60 == 0:
            n = minutes // 60
            return f"every {n} hour{'s' if n != 1 else ''}"
        return f"every {minutes} min"
    if stype == "daily":
        return f"daily at {spec['time']}"
    return f"weekly {WEEKDAY_NAMES[spec['weekday']]} at {spec['time']}"


# ---- global retry setting ---------------------------------------------------

def get_retry_settings(cfg: dict | None = None) -> tuple[int, int]:
    """(retry_count, backoff_minutes) from the global config "agents" block."""
    cfg = cfg if cfg is not None else load_config()
    block = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    try:
        count = max(0, min(10, int(block.get("retry_count", 2))))
    except (TypeError, ValueError):
        count = 2
    try:
        backoff = max(1, min(1440, int(block.get("retry_backoff_minutes", 5))))
    except (TypeError, ValueError):
        backoff = 5
    return count, backoff


def save_retry_settings(retry_count: int, retry_backoff_minutes: int):
    save_config({"agents": {
        "retry_count": max(0, min(10, int(retry_count))),
        "retry_backoff_minutes": max(1, min(1440, int(retry_backoff_minutes))),
    }})


# ---- the durable event inbox (#1261) -----------------------------------------

def notify_arrival() -> None:
    """Producer side: signal the scheduler loop that an event just landed.
    The next drain starts immediately; the 30s tick remains the backstop.

    Cross-loop safe (#1261 review): a LAN run-now produces on the LAN
    listener's OWN loop/thread, and a plain Event.set() from there never
    wakes the scheduler loop's selector (the drain would start up to a
    tick late). When the caller is not on the scheduler's loop, the set
    is marshalled through call_soon_threadsafe; on the scheduler's own
    loop (or before the loop is known) the direct set stands."""
    if _arrival_event is None or _arrival_event.is_set():
        return
    loop = _scheduler_loop
    try:
        if loop is not None and loop is not asyncio.get_running_loop():
            raise RuntimeError("off-loop producer")
    except RuntimeError:
        # No running loop (sync caller) or a DIFFERENT loop: marshal the
        # set onto the scheduler's loop so its selector wakes.
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(_arrival_event.set)
        return
    _arrival_event.set()


def reset_arrival() -> None:
    """Loop side: consume the arrival signal before a drain pass."""
    if _arrival_event is not None:
        _arrival_event.clear()


async def produce_wake_event(agent_id: str, source_id: str, payload: str) -> dict:
    """The wake bridge's producer half (#1261 decision 8): one debounced
    wake appends one event; the bridge never fires turns itself anymore."""
    event = await add_agent_event("wake", source_id, agent_id, payload)
    notify_arrival()
    return event


async def produce_resume_event(
    agent_id: str, conversation_id: int, row_id: int,
    call_id: str, answer: str,
) -> dict:
    """The answer producer half (#1263 ruling 6/7): a parked question's
    answer enqueues ONE inbox resume event (source `ask_answer`,
    source-ID `park:{row_id}` - the producer-assigned dedupe key, so a
    replayed answer is a no-op row). The payload is the question + the
    answer + the replayed parked-run context as explicit prompt text:
    the one place the fixed profile's fresh-context rule yields (the
    resumed run replays the parked run's OWN messages)."""
    row = await get_parked_question(conversation_id, call_id)
    question_text = ""
    if row is not None:
        try:
            q = json.loads(row["question"])
            question_text = str(q.get("question") or row["question"])
        except Exception:  # noqa: BLE001 - the raw JSON is the fallback
            question_text = row["question"]
    context = await _parked_run_context(conversation_id, row)
    payload = (
        "# Resumed session (parked question answered)\n\n"
        "The run that asked this question ended when it parked; this "
        "run resumes it with the parked context replayed.\n\n"
        f"## Question\n{question_text}\n\n"
        f"## Answer\n{answer}\n\n"
        f"{context}"
    )
    # #1263 review (CodeRabbit): preserve the ORIGINATING grant's shape
    # so the continuation stays drainable under it. The parked row
    # records the arrival event that produced its park (origin_source_id,
    # stamped at park time): a one_shot arrival's continuation keeps the
    # `run_now_oneshot:` prefix, so a paused agent's one-shot-only drain
    # still claims it - without re-enabling the recurring schedule. The
    # ask_answer event's own source_id carries the same prefix, so a
    # re-park's origin inherits it naturally. Interactive chats (no
    # arrival) fall back to the regular shape.
    origin_sid = str((row or {}).get("origin_source_id") or "")
    origin_prefix = (
        "run_now_oneshot" if origin_sid.startswith("run_now_oneshot:")
        else "run_now"
    )
    event = await add_agent_event(
        "ask_answer", f"{origin_prefix}:park:{row_id}", agent_id, payload
    )
    notify_arrival()
    return event


async def _parked_run_context(conversation_id: int, row: dict | None) -> str:
    """The replayed parked-run context (#1263 ruling 2): the parked
    run's OWN messages only - not the conversation's whole lifetime -
    rendered as explicit prompt text. #1296 bounds the read by the
    park-time cursor stamped on the row (messages with id <= the cutoff,
    still capped at the 80-line tail); a row without a stamp (written
    before #1296, or a failed boundary read) falls back to the current
    unbounded tail. Best-effort: a failed read degrades to an empty
    block (the question + answer still resume)."""
    try:
        rows = await get_messages(conversation_id)
    except Exception:  # noqa: BLE001 - the context is an anchor, not a gate
        return ""
    cutoff = (row or {}).get("context_cutoff_message_id")
    if cutoff is not None:
        rows = [r for r in rows if (r.get("id") or 0) <= int(cutoff)]
    lines: list[str] = []
    for r in rows:
        role = r.get("role") or ""
        content = (r.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            lines.append(f"[user] {content}")
        elif role == "assistant":
            lines.append(f"[assistant] {content}")
        elif role == "tool":
            lines.append(f"[tool] {content}")
    if not lines:
        return ""
    joined = "\n".join(lines[-80:])  # bounded: the parked run's own tail
    return f"## Parked-run context (replayed)\n{joined}\n"



def timer_source_id(timer_id: int) -> str:
    """The producer-assigned dedupe key for a timer fire (#1262 decision 5):
    the timer row's own identity, so a crash between fire and settle can
    never append the same timer's event twice."""
    return f"timer:{timer_id}"


def timer_fire_payload(timer: dict, creator: dict | None) -> str:
    """The fire event's prompt text (#1262 decision 7): source label + note +
    timer id/created_at. The chain depth ALSO rides as structured event
    metadata (`timer_event_meta`) - the payload text is creator-influenced
    (the name renders in it) and is never parsed for depth."""
    creator_name = (creator or {}).get("name") or (creator or {}).get("id") or "?"
    return (
        f"[follow-up timer {timer['id']}] set by {creator_name} "
        f"(depth {timer['depth']}, created {timer['created_at']}):\n"
        f"{timer['note']}"
    )


def timer_event_meta(timer: dict) -> str:
    """The structured metadata a timer fire event carries (#1262 review):
    JSON with the chain depth as a number. The drain's batch-depth
    resolver reads THIS field, so a creator name containing "(depth 5,"
    cannot forge the batch depth."""
    import json

    return json.dumps({"timer_depth": int(timer.get("depth") or 0)})


async def produce_timer_fires() -> int:
    """The tick's timer producer half (#1262), retired for created agents
    by #1314: every agent row fires on the restored v1 direct-fire path
    with no inbox, so a due timer cancels with the creator's note instead
    of queueing an undrainable event. The producer body stays dormant for
    #1318's attendant surface. Returns the number of timers fired (always
    0 while every target is a created agent)."""
    from backend.agent import loop as loop_mod

    now = datetime.now()
    # SQLite-canonical UTC shape, same rule as set_events_retry_after.
    now_utc = now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    fired = 0
    for timer in await get_due_timers(now_utc):
        target_id = timer["target_agent_id"]
        target = await get_agent(target_id)
        if target is None:
            # The target agent row is gone (agent deleted): cancel like a
            # dead target - the creator gets the note, never a silent drop.
            await settle_timer(timer["id"], "cancelled")
            await _note_target_gone(timer, "target agent deleted")
            continue
        conv_id = target.get("conversation_id") or 0
        # #1314: the busy-postpone posture rode the inbox fire (a pending
        # event waits for the drain); with the fire path direct and the
        # inbox retired for created agents, a due timer cancels regardless
        # of busyness - nothing would ever drain the event anyway. The
        # postpone branch below stays dormant machinery for #1318.
        if False:  # pragma: no cover - dormant until #1318 rewires this pass
            if conv_id and loop_mod.agent_is_running(conv_id):
                # Busy posture (decision 6): postpone fire_at +60s.
                await postpone_timer(
                    timer["id"],
                    (now + timedelta(seconds=BUSY_RETRY_SECONDS))
                    .astimezone(timezone.utc)
                    .strftime("%Y-%m-%d %H:%M:%S"),
                )
                continue
        if not conv_id or await get_conversation_meta(conv_id) is None:
            # #1262 review: the target has NO live conversation - deleted
            # after the timer was created (the FK's SET NULL leaves
            # conversation_id NULL, or a stale id points at a gone row).
            # Cancel like a dead target: the creator gets the note, never
            # an event the drain would discard when it disables the agent.
            await settle_timer(timer["id"], "cancelled")
            await _note_target_gone(timer, "target conversation deleted")
            continue
        # #1314: every agent row is a created v1 agent (there is no
        # creation surface for inbox workers - #1318 speccs that
        # separately), so a due timer must not queue an undrainable
        # event: cancel it with the creator's note (the dead-target
        # posture), same as a gone target. The fire_timer_event admission
        # below stays dormant machinery for #1318's attendant surface -
        # it is unreachable while every target is a created agent, and
        # #1318 re-wires the producer when the inbox gets a real drainer.
        # (The `if False` keeps the admission reachable-looking for the
        # dormant path without inventing a flag no surface sets yet.)
        if False:  # pragma: no cover - dormant until #1318 rewires this pass
            creator = await get_agent(timer["creator_agent_id"])
            event = await fire_timer_event(
                timer["id"], timer_source_id(timer["id"]), target_id,
                timer_fire_payload(timer, creator),
                meta=timer_event_meta(timer),
            )
            if event is None:
                # Cancelled between the scan and admission: nothing queued,
                # nothing to note (the canceller owns the notification).
                continue
            fired += 1
            log.info(
                "timer %s fired into agent %s inbox (event %s, depth %d)",
                timer["id"], target_id, event["id"], timer["depth"],
            )
            continue
        # #1319 review: the note must not claim the target conversation is
        # gone - the v1 retirement runs the agent directly, so the message
        # is reason-neutral (no false "deleted, no action needed") while
        # the cancellation itself stays the decision.
        await settle_timer(timer["id"], "cancelled")
        await _note_timer_retired(
            timer, "target agent runs on the v1 direct-fire path (no inbox)")
        continue
    if fired:
        notify_arrival()
    return fired


async def _note_timer_retired(timer: dict, reason: str) -> None:
    """#1319 review: the v1 timer-retirement note. Same best-effort shape
    as _note_target_gone, but the wording is reason-neutral: the target
    conversation is NOT gone (the v1 fire path runs the agent directly),
    so the creator is told the follow-up simply will not happen - never a
    false 'the target conversation is gone, no action needed'."""
    log.warning(
        "timer %s retired: %s (creator %s)",
        timer["id"], reason, timer["creator_agent_id"],
    )
    conv_id = 0
    creator = await get_agent(timer["creator_agent_id"])
    if creator:
        conv_id = creator.get("conversation_id") or 0
    if not conv_id:
        return
    try:
        from backend.db.database import add_message

        await add_message(
            conv_id, "user",
            f"[follow-up timer {timer['id']} cancelled: {reason}. "
            "The scheduled follow-up will not run.]",
            meta={"agent_prompt": True},
        )
    except Exception:  # noqa: BLE001 - the note is best-effort
        log.exception("could not note timer retirement for timer %s", timer["id"])


async def _note_target_gone(timer: dict, reason: str) -> None:
    """Target-death note (#1262 decision 12): one line on the CREATOR's
    transcript plus a backend log line. Best-effort - a note that cannot
    land never blocks the cancel."""
    log.warning(
        "timer %s cancelled: %s (creator %s)",
        timer["id"], reason, timer["creator_agent_id"],
    )
    conv_id = 0
    creator = await get_agent(timer["creator_agent_id"])
    if creator:
        conv_id = creator.get("conversation_id") or 0
    if not conv_id:
        return
    try:
        from backend.db.database import add_message

        await add_message(
            conv_id, "user",
            f"[follow-up timer {timer['id']} cancelled: {reason}. "
            "The target conversation is gone, so the timer will not fire. "
            "No action needed.",
            meta={"agent_prompt": True},
        )
    except Exception:  # noqa: BLE001 - the note is best-effort
        log.exception("could not note target death for timer %s", timer["id"])


async def _retire_cancelled_resume_events(
        claimed: list[dict],
) -> tuple[list[dict], list[int]]:
    """#1292 review round 3 (CodeRabbit): a resume event can outlive the
    row it answers. A cancel landing between the claim and the event
    production leaves the event pending while the row sits
    `cancelled` - without a guard the drain would blindly replay the
    payload and resume a question the user cancelled.

    Every `ask_answer` event carries its row's dedupe key
    (`park:{row_id}`, #1261's producer-assigned shape). A guard pass
    re-reads the row here: a `cancelled` (or gone) row retires its
    event `dead` - the answer never lands, and the retired id never
    reaches the run or the settlement. Other sources are untouched."""
    if not claimed:
        return claimed, []
    keep: list[dict] = []
    retired: list[int] = []
    for e in claimed:
        sid = str(e.get("source_id") or "")
        if e.get("source") != "ask_answer":
            keep.append(e)
            continue
        # The producer stamps the origin grant's prefix ahead of the
        # dedupe key: `run_now:park:{id}` / `run_now_oneshot:park:{id}`.
        tail = sid
        for prefix in ("run_now_oneshot:", "run_now:"):
            if tail.startswith(prefix):
                tail = tail[len(prefix):]
                break
        if not tail.startswith("park:"):
            keep.append(e)
            continue
        try:
            row_id = int(tail[len("park:"):])
        except ValueError:
            keep.append(e)
            continue
        row = await get_parked_row_by_id(row_id)
        if row is not None and row.get("status") != "cancelled":
            keep.append(e)
            continue
        retired.append(e["id"])
        log.info(
            "retiring ask_answer event %s: parked row %s is %s",
            e["id"], row_id, "gone" if row is None else row.get("status"),
        )
    if retired:
        await settle_pending_events(retired, "dead")
    return keep, retired


async def _drain_prompt(agent: dict, events: list[dict]) -> str:
    """Build the effective prompt for one batched drain run."""
    prompt = agent["prompt"]
    instructions = await list_instructions(agent["id"])
    if instructions:
        lines = "\n".join(f"- {i['content']}" for i in instructions)
        prompt = f"{prompt}\n\n# Standing instructions\n\n{lines}"
    if not events:
        return prompt
    blocks = []
    for e in events:
        blocks.append(
            f"--- event {e['id']} (source: {e['source']}) ---\n{e['payload']}"
        )
    joined = "\n\n".join(blocks)
    return (
        f"{prompt}\n\n"
        "# Pending inbox events\n\n"
        "The events below arrived since the last run. Act on each in "
        "order; end the turn when all are handled.\n\n"
        f"{joined}"
    )


def _batch_timer_depth(events: list[dict]) -> int:
    """The maximum timer depth carried by any event in the batch (#1262
    decision 4): 0 when the batch holds no timer event. The drain adds
    +1 on top when this is > 0 - the run a timer dispatched is the next
    generation (decision 4); this function resolves the raw carry only. The depth is read from the event's
    STRUCTURED meta field (#1262 review) - never parsed from the payload
    text, which a creator name like "worker (depth 5," could forge."""
    import json

    depth = 0
    for e in events:
        if e.get("source") != "timer":
            continue
        try:
            meta = json.loads(str(e.get("meta") or "")) if e.get("meta") else {}
        except (TypeError, ValueError):
            meta = {}
        d = meta.get("timer_depth")
        if isinstance(d, int):
            depth = max(depth, d)
    return depth


async def drain_agent(agent_id: str, manual: bool = False) -> None:
    """ONE batched drain pass for one agent (#1261 decisions 4-6): every
    eligible pending event folds into ONE run in the agent's own
    conversation under the scheduler's autonomous fire profile. The events
    leave pending only when that run completes successfully; a crash
    mid-drain re-drains them on the next tick (the attempt bump already
    happened at claim time). After MAX_EVENT_ATTEMPTS total attempts an
    event settles 'dead' - quiet rows plus one log line each, settled PER
    EVENT (#1261 review): one event's failure budget never retires a fresh
    event claimed in the same batch.

    Refused admissions stay pending (#1261 review): a run that never
    executed (busy/lease refusal, cooperative stop) returns its claim bump
    and is retried - the refusal is not an attempt.

    Lifecycle (#1261 review): the _draining reservation is installed with
    the initial guard (no await between guard and reservation - a second
    arrival pass can no longer double-claim), and ONE try/finally covers
    setup, execution and settlement: a setup failure clears the
    reservation (committed pending rows retry on a later tick) instead of
    stranding the agent skipped forever.

    The retry park is honoured through AUTOMATIC drains only (#1261
    review): the scan's selection already skips parked events, and the
    claim re-checks the gate - an unconditional park-clear here would let
    a fresh arrival early-retry an older parked event. Only a MANUAL
    drain (manual=True: the operator's re-drain path) re-arms parked
    events; run_now's one-shot press renews its grant at the producer
    (clear_events_retry_park before the event lands)."""
    from backend.agent import loop as loop_mod

    if agent_id in _draining:
        return
    # Reserve BEFORE the first await (#1261 review): the guard and the
    # reservation are atomic with respect to the event loop, so no second
    # drain task can start for this agent while this one awaits.
    _draining[agent_id] = {"started": time.monotonic()}
    try:
        agent = await get_agent(agent_id)
        if agent is None:
            return
        conv_id = agent.get("conversation_id") or 0
        conv = await get_conversation_meta(conv_id) if conv_id else None
        if conv is None:
            log.warning("agent %s: conversation is gone; disabling", agent_id)
            await _patch(agent_id, enabled=False, last_status="error",
                         last_finished_at=datetime.now().isoformat(timespec="seconds"))
            return
        # Batch shape (#199 + #1261): a PAUSED agent drains only its one_shot
        # events (the run-now one-shot family) - the regular inbox never
        # resurrects it. An enabled agent drains everything eligible.
        oneshot = True if not agent.get("enabled") else None
        # Only a MANUAL drain re-arms retry-parked events (#1261
        # review): an automatic drain must NOT clear the park the scan
        # just honoured - a fresh arrival claiming a parked event would
        # otherwise early-retry the older parked rows in the same batch.
        if manual:
            await clear_events_retry_park(agent_id)
        if not await get_pending_events(agent_id, MAX_EVENT_ATTEMPTS, oneshot):
            return
        if loop_mod.agent_is_running(conv_id):
            # Busy posture (#1261 decision 5): stay pending, durable - no
            # in-memory queue. The next tick/arrival retries.
            return
        claimed = await claim_pending_events(agent_id, oneshot)
        if not claimed:
            return
        # #1292 review round 3 (CodeRabbit): a resume event whose row was
        # cancelled (or deleted) after production never runs - the event
        # settles 'dead' here and drops out of the batch.
        claimed, _retired_resume = await _retire_cancelled_resume_events(claimed)
        if not claimed:
            await _patch(agent_id, last_status="ok",
                         last_finished_at=datetime.now().isoformat(
                             timespec="seconds"))
            return
        one_shot_batch = all(
            str(e["source_id"]).startswith("run_now_oneshot:") for e in claimed
        )
        # #1263 review round 2 (CodeRabbit): the claimed batch rides the
        # run so a mid-run park stamps the park row's origin with the
        # ACTUAL arrival event (oldest claimed id) - never a guess from
        # "newest pending" (a newer event claimed in another batch would
        # steal the stamp and hand the answer a grant the paused agent's
        # drain cannot claim).
        claimed_source_ids = [str(e["source_id"]) for e in claimed]
        now = datetime.now()
        fire_fields = {
            "last_fired_at": now.isoformat(timespec="seconds"),
            "last_status": "running",
        }
        # A one_shot batch NEVER advances (or resurrects) the schedule slot
        # (#199 posture, carried into the spine): only the run bookkeeping
        # settles. A regular batch parks the next slot like any fire.
        if not one_shot_batch:
            fire_fields["next_fire_at"] = compute_next_fire(
                agent["schedule_type"], agent["schedule_spec"], now
            ).isoformat(timespec="seconds")
        await _patch(agent_id, **fire_fields)

        prompt = await _drain_prompt(agent, claimed)
        # #1262 decision 4 + review round: the batch's timer chain depth.
        # Timer-fired events carry the depth of the timer that fired them;
        # the run they dispatch is the NEXT generation: a batch holding ANY
        # timer event runs at max(carried depth) + 1 (a depth-0 timer's
        # event carries 0, so the boundary is the PRESENCE of a timer
        # event, not a nonzero carry - otherwise a depth-0 chain would
        # never advance and the depth-5 guard could never stop it). A
        # batch with no timer event is depth 0 (human-initiated or
        # slot/wake work). The advance happens exactly once, here at the
        # timer-hop boundary - set_followup stores the run's depth verbatim.
        turn_timer_depth = (
            _batch_timer_depth(claimed) + 1
            if any(e.get("source") == "timer" for e in claimed)
            else 0
        )
        ok, error_text, refused = True, "", False
        parked = False
        stream_finished = False
        own_buf: dict | None = None
        with _tape_lock:
            from backend.agent.loop import agent_is_running

            _prev = _tape_buffers.get(conv_id)
            if not (agent_is_running(conv_id)
                    or (_prev is not None and _prev.get("running")
                        and _prev.get("owner") != "scheduled")):
                own_buf = {
                    "seq": _prev["seq"] if _prev is not None else 0,
                    "running": True, "events": [], "owner": "scheduled",
                }
                _tape_buffers[conv_id] = own_buf
        try:
            async for line in loop_mod.run_agent(
                conv_id,
                prompt,
                conv.get("workspace") or "",
                # The scheduler's autonomous fire profile (#1261 decision 5):
                # no history, scheduled=True. Ask parks durably (#1263) -
                # there is no ask-user gate anymore. Wake/API profile
                # differences collapse into this one posture.
                policy="autonomous",
                include_history=False,
                model_override=qualify_model_scope(agent.get("model") or ""),
                effort_override=agent.get("effort") or "",
                subagent_scope=qualify_model_scope(agent.get("subagent_model") or ""),
                user_meta={"agent_prompt": True},
                scheduled=True,
                # #1262 decision 4: the batch's timer chain depth.
                timer_depth=turn_timer_depth,

                claimed_source_ids=claimed_source_ids,
            ):
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "error":
                    # Refusal vs failure (#1261 review): a NON-fatal error is
                    # an admission refusal - claim_refused (a remote edit
                    # lease is active) or busy (an interactive turn won the
                    # claim after the busy check). The batch never executed:
                    # it stays pending, its claim bump is returned, and the
                    # retry is NOT charged as an attempt.
                    if not event.get("fatal", True):
                        refused = True
                        continue
                    ok, error_text = False, str(event.get("message", "run failed"))
                elif event.get("type") == "stopped":
                    # #1295: a PARK is a COMPLETION, not a refusal - the
                    # run executed the batch's work and asked a question
                    # mid-way (the frame carries "parked": True). The
                    # arrival events retire like a successful run: the
                    # inbox holds the question until the answer's resume
                    # event continues it. A bare cooperative stop never
                    # executed the batch: same refusal posture (#1261 review).
                    if event.get("parked"):
                        # #1298 review: the run ENDED at the ask - the
                        # stream did NOT run to exhaustion, so this must
                        # not count toward stream_finished (the success
                        # branch would then settle the WHOLE batch
                        # drained, retiring events the run never handled).
                        parked = True
                        continue
                    refused = True
            # The stream ran to exhaustion without a fatal error or a
            # refusal: the batch executed. Only THIS retires the events.
            stream_finished = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed drain must not kill the scheduler
            ok, error_text = False, str(exc)
        finally:
            if own_buf is not None:
                with _tape_lock:
                    if _tape_buffers.get(conv_id) is own_buf:
                        own_buf["running"] = False
                        own_buf["settled"] = True

        event_ids = [e["id"] for e in claimed]
        now_iso = datetime.now().isoformat(timespec="seconds")
        if refused:
            # The run never executed (#1261 review): return the claim bump
            # so the events retry uncharged, and let the next
            # tick/arrival retry. The run bookkeeping still settles - the
            # row was stamped "running" at fire time and must not stay
            # there - but the status is 'ok' (the drain did not fail; the
            # work is simply still owed), so no false failure toast fires
            # (#243 AC 1: the settle source stays logged).
            await unclaim_agent_events(event_ids)
            await _patch(
                agent_id,
                last_finished_at=now_iso,
                last_status="ok",
            )
            log.info(
                "agent %s drained %d event(s), settled ok (source: admission "
                "refused - run not started; %d event(s) stay pending)",
                agent_id, len(claimed), len(claimed),
            )
            return
        # #1298 review: the PARK branch is checked FIRST. A park ENDS the
        # run mid-stream, but the stream loop still exhausts normally
        # afterwards - stream_finished would be True and the success
        # branch below would settle the WHOLE batch drained, retiring
        # events the run never handled (and making this branch dead).
        if parked:
            # #1295 + #1298 review: the run parked a question mid-batch -
            # it EXECUTED (the work happened before the ask). But the
            # park guarantees only ONE question's continuation: only the
            # OLDEST arrival (the parked question's origin, stamped on
            # the parked row) retires 'drained'. Events after it were
            # never handled - the run ended at the ask - so they stay
            # pending behind the spent-budget retry horizon (a new
            # manual press re-admits them; no automatic scan double-runs
            # them). The run bookkeeping settles 'ok' BEFORE the return
            # (the refused branch's shape): a stream failure AFTER the
            # park frame must not leave the row stuck on "running" -
            # the startup roll-forward would then turn the crash
            # leftover into an error with no requeue. No failure toast:
            # the drain did not fail, the work waits on an answer.
            # #1295 review (CodeRabbit round 8): the non-expiring
            # manual-only gate is PER EVENT, not per batch. A MIXED
            # batch (one_shot_batch False via `all(...)`) can still
            # carry run_now_oneshot: arrivals - the batch claimed while
            # the agent was enabled, and a pause can land before the
            # park settles. A retained one-shot grant must never become
            # an unattended retry when its 1440-minute horizon passes,
            # whatever the batch shape says: the helper gates each kept
            # arrival by its OWN source id.
            kept_ids = await settle_parked_arrivals(
                agent_id, event_ids,
                oneshot_ids=[
                    e["id"] for e in claimed
                    if str(e["source_id"]).startswith("run_now_oneshot:")
                ])
            if not one_shot_batch:
                await _ensure_future_slot(agent_id)
            await _patch(
                agent_id,
                last_finished_at=now_iso,
                last_status="ok",
            )
            log.info(
                "agent %s drained %d event(s), settled drained (source: "
                "question parked mid-run - the inbox holds it until the "
                "answer resumes; %d later event(s) stay pending)",
                agent_id, len(claimed), len(kept_ids),
            )
            return
        if stream_finished and ok:
            # Drained semantics (#1261 decision 6): only a successful run
            # retires the batch.
            await settle_pending_events(event_ids, "drained")
        elif one_shot_batch:
            # #199 carried into the spine: a one_shot's outcome never
            # schedules a retry - the paused agent's parked slot stays
            # untouched. The single-run grant is enforced per event
            # (#1261 review): each exhausted event settles 'dead'; the
            # rest stay pending for a new manual press and are marked
            # retry-parked so the AUTOMATIC scan never re-admits them (a
            # paused agent's one grant must not become unattended
            # retries).
            dead_ids, pending_ids = _split_by_cap(claimed)
            if dead_ids:
                await settle_pending_events(dead_ids, "dead")
                for e in claimed:
                    if e["id"] in dead_ids:
                        log.warning(
                            "agent %s one-shot event %s dead after %d attempts: %s",
                            agent_id, e["id"], e["attempts"], error_text,
                        )
            if pending_ids:
                # Manual-only eligibility (#1261 review): the failed grant
                # carries the NON-EXPILING manual_required gate - the
                # automatic scan and claim skip it forever, and no expiry
                # of any park can turn the horizon into an unattended
                # retry window. A new manual press clears the gate (run_now
                # -> clear_events_retry_park).
                await set_events_manual_required(pending_ids)
                log.warning(
                    "agent %s one-shot drain failed; %d event(s) stay pending "
                    "until a new manual press: %s",
                    agent_id, len(pending_ids), error_text,
                )
        else:
            # Per-event settlement (#1261 review): each event's OWN
            # attempt count decides - a fresh event in a batch with an
            # exhausted older event keeps its remaining budget instead of
            # being dead-lettered by the batch maximum.
            dead_ids, pending_ids = _split_by_cap(claimed)
            if dead_ids:
                await settle_pending_events(dead_ids, "dead")
                for e in claimed:
                    if e["id"] in dead_ids:
                        log.warning(
                            "agent %s event %s dead after %d attempts: %s",
                            agent_id, e["id"], e["attempts"], error_text,
                        )
            retry_count, backoff = get_retry_settings()
            spent = max(e["attempts"] for e in claimed)
            if pending_ids and spent - 1 < retry_count:
                # Retry pacing reuses the GLOBAL retry settings (#1261
                # decision 6): the events stay pending and a PER-EVENT
                # retry due time (#1261 review) keeps the automatic scan
                # off them until now+backoff - the written clock slot
                # alone no longer controls retry pacing. Rate-limit
                # failures settle 'error_quiet' - the toast watcher only
                # fires on 'error'.
                await set_events_retry_after(
                    pending_ids,
                    datetime.now(timezone.utc) + timedelta(minutes=backoff),
                )
                await _patch(
                    agent_id,
                    next_fire_at=(datetime.now() + timedelta(minutes=backoff))
                    .isoformat(timespec="seconds"),
                    last_finished_at=now_iso,
                    last_status="error_quiet" if _is_rate_limit(error_text) else "error",
                )
                log.warning(
                    "agent %s drain failed (attempt %d/%d, retrying in %d min): %s",
                    agent_id, spent, MAX_EVENT_ATTEMPTS, backoff, error_text,
                )
                return
            elif pending_ids:
                # The retry budget is spent: park the events far past any
                # tick horizon so no automatic scan re-drains them, and
                # settle the run state honestly (the rows stay pending -
                # the operator can still see them; a new manual press
                # re-admits them by clearing the park).
                await set_events_retry_after(
                    pending_ids,
                    datetime.now(timezone.utc) + timedelta(minutes=1440),
                )
                log.warning(
                    "agent %s drain failed (attempt %d/%d): %s",
                    agent_id, spent, MAX_EVENT_ATTEMPTS, error_text,
                )

        if not one_shot_batch:
            await _ensure_future_slot(agent_id)
        status = "ok" if ok else ("error_quiet" if _is_rate_limit(error_text) else "error")
        log.info(
            "agent %s drained %d event(s), settled %s (source: %s)",
            agent_id, len(claimed), status, _settle_source(ok, error_text),
        )
        await _patch(
            agent_id,
            last_finished_at=now_iso,
            last_status=status,
        )
    finally:
        # ONE cleanup scope for the whole lifecycle (#1261 review): setup,
        # execution and settlement all sit inside the reservation's try,
        # so a setup failure clears _draining (committed pending rows
        # retry on a later tick) instead of stranding the agent skipped
        # forever. The reservation is retained through settlement.
        _draining.pop(agent_id, None)


def _split_by_cap(claimed: list[dict]) -> tuple[list[int], list[int]]:
    """Partition a claimed batch by each event's OWN attempt count
    (#1261 review): events at/above MAX_EVENT_ATTEMPTS settle 'dead';
    the rest stay pending with their remaining budget intact."""
    dead, pending = [], []
    for e in claimed:
        if e["attempts"] >= MAX_EVENT_ATTEMPTS:
            dead.append(e["id"])
        else:
            pending.append(e["id"])
    return dead, pending


# ---- firing -----------------------------------------------------------------

# #1319 review: a busy one-shot press keeps its grant OUT of the retired
# inbox (the v1 contract) - an in-memory set of agent ids whose one-shot
# press is still owed because the conversation was mid-turn. The busy
# postponement (~60s) is the re-pickup clock; for a PAUSED agent the tick
# normally skips it, so _tick consumes the pending grants explicitly.
_pending_oneshots: set[str] = set()


def _scheduler_busy(conv_id: int) -> bool:
    """Live check for the pending one-shot pickup: is this conversation's
    run loop in flight? (Deferred import - loop pulls scheduler at module
    level in places.)"""
    from backend.agent import loop as loop_mod

    try:
        return loop_mod.agent_is_running(conv_id)
    except Exception:  # noqa: BLE001 - a failed check keeps the grant owed
        return True


def _is_due(agent: dict, now: datetime) -> bool:
    if not agent.get("enabled") or not (agent.get("prompt") or "").strip():
        return False
    nxt = agent.get("next_fire_at")
    if not nxt:
        return False
    try:
        return datetime.fromisoformat(nxt) <= now
    except ValueError:
        return False


async def fire_agent(
    agent: dict, is_retry: bool = False, one_shot: bool = False
) -> str:
    """Trigger one run of `agent` now. Returns 'started' | 'busy' | 'gone'.

    Schedule advance happens here, at fire time, from `now` — so "Run now"
    (API) and a due tick behave identically. A retry fire keeps the regular
    slot already parked in _retry_state instead of pushing it out again.

    one_shot (#199): a deliberate single run that ignores the enabled gate —
    a paused agent fires once and STAYS paused. Its parked next_fire_at is
    left untouched (no resurrection, no roll-forward, no retry slot); only
    the resume path (enable PATCH) rolls a stale slot. The busy postpone
    still applies: the per-conversation lock is load-bearing either way."""
    from backend.agent import loop as loop_mod

    aid = agent["id"]
    conv_id = agent.get("conversation_id") or 0
    # #1116: the fire path reads only workspace + existence - narrow read.
    conv = await get_conversation_meta(conv_id) if conv_id else None
    if conv is None:
        log.warning("agent %s: conversation is gone; disabling", aid)
        await _patch(aid, enabled=False, last_status="error",
                           last_finished_at=datetime.now().isoformat(timespec="seconds"))
        _retry_state.pop(aid, None)
        return "gone"
    if not agent.get("enabled") and not one_shot:
        # Defense in depth: the tick already skips disabled agents, but a
        # run-now on a paused agent must not start (or resurrect a past slot)
        # either. Any stale next_fire_at stays stale until the agent resumes.
        return "disabled"
    parked = one_shot
    if loop_mod.agent_is_running(conv_id):
        # Postpone instead of losing the run to the per-conversation lock.
        if one_shot:
            # #1319 review: a one-shot press must never move the recurring
            # schedule (#199) - the route promises the one-shot leaves
            # next_fire_at untouched. The grant stays owed (the pending
            # set) and the postponement drives the RETRY clock only for an
            # enabled agent, whose due tick re-picks it up; a paused agent
            # keeps its parked slot exactly as it was and _tick consumes
            # the pending grant directly when the conversation goes idle.
            _pending_oneshots.add(aid)
        else:
            await _patch(
                aid, next_fire_at=(datetime.now() + timedelta(seconds=BUSY_RETRY_SECONDS))
                .isoformat(timespec="seconds")
            )
        return "busy"
    _pending_oneshots.discard(aid)

    now = datetime.now()
    state = _retry_state.get(aid)
    if not is_retry:
        # Regular fire: park the schedule's next slot; retries reuse it.
        state = {"attempts": 0,
                 "scheduled_next": compute_next_fire(
                     agent["schedule_type"], agent["schedule_spec"], now
                 ).isoformat(timespec="seconds")}
        _retry_state[aid] = state
    fire_fields = {
        "last_fired_at": now.isoformat(timespec="seconds"),
        "last_status": "running",
    }
    if not parked:
        # A one-shot never advances (or resurrects) the schedule slot.
        fire_fields["next_fire_at"] = (
            state["scheduled_next"] if state else compute_next_fire(
                agent["schedule_type"], agent["schedule_spec"], now
            ).isoformat(timespec="seconds")
        )
    await _patch(aid, **fire_fields)

    # Effective prompt (issue #41): the user's prompt verbatim + standing
    # instructions. No auto-prepended context, no template variables.
    instructions = await list_instructions(aid)
    prompt = agent["prompt"]
    if instructions:
        lines = "\n".join(f"- {i['content']}" for i in instructions)
        prompt = f"{prompt}\n\n# Standing instructions\n\n{lines}"

    task = asyncio.create_task(
        _run_and_settle(
            aid,
            conv_id,
            prompt,
            conv.get("workspace") or "",
            # #132: qualify a legacy bare id at the fire site too — the
            # repair pass normally handles old rows at boot, but a boot
            # where providers were unreachable retries NEXT boot; a fire
            # in that window must not drift to ambient active_provider.
            qualify_model_scope(agent.get("model") or ""),
            agent.get("effort") or "",
            one_shot=one_shot,
            # #383: fire through the agent's own sub-agent pin (qualified
            # like model — same #132 bare-id reasoning as above).
            subagent_model=qualify_model_scope(agent.get("subagent_model") or ""),
        )
    )
    _fire_tasks.add(task)
    task.add_done_callback(_fire_tasks.discard)
    return "started"


def _is_rate_limit(error_text: str) -> bool:
    """True when a fire failure is a provider rate-limit / quota error.

    Matched loosely on the message text — the error arrives either as a
    ModelError string ("Model API error 429: ...") or as an in-band error
    event, and providers word their quota messages differently."""
    t = (error_text or "").lower()
    return (
        "429" in t
        or "rate limit" in t
        or "rate-limit" in t
        or "limit exhausted" in t
        or "quota" in t
        or "too many requests" in t
    )


def _settle_source(ok: bool, error_text: str) -> str:
    """#243 AC 1: name WHY a fire settles the way it does, for the log —
    the reported false toast left no visible trace, so the settle source
    must become observable."""
    if ok:
        return "run completed"
    if error_text:
        return f"in-band error event: {error_text[:200]}" if not _is_rate_limit(
            error_text) else f"rate limit: {error_text[:200]}"
    return "exception with empty message"


async def _run_and_settle(
    aid: str,
    conv_id: int,
    prompt: str,
    workspace: str,
    model: str,
    effort: str,
    one_shot: bool = False,
    # #383: the agent's pinned sub-agent scope ('' = sub-agent: auto).
    subagent_model: str = "",
):
    """Consume one fire's run to completion, then settle the outcome:
    status recording (the toast source) and global retry scheduling.

    #1139: v1 fires as a fixed profile — autonomous, no questions, fresh
    context every fire, all runs kept. The per-fire knobs (policy, memory,
    retention trim, ask-user) are hardset below and the stored columns are
    dead data; the trim machinery itself stays for v2."""
    from backend.agent.loop import run_agent

    ok, error_text = True, ""
    refused = False
    # #1319 review: the fire reserves its tape buffer BEFORE run_agent
    # (run_agent's rearm hands the driver the buffer object this run
    # owns), so the reservation must carry the drain's ownership
    # discipline: locked, sequence carried forward (a fresh zero seq
    # would collide with the consumers' watermark and the hub cursor
    # never rewinds), owner-stamped, and identity-guarded on append and
    # settle - an unconditional assignment could replace a competing
    # interactive run's live tape before this fire's claim even lands.
    with _tape_lock:
        from backend.agent.loop import agent_is_running
        # #1319 review round 2: the reservation must NOT replace a
        # competing LIVE tape. run_agent's claim lands after this stamp
        # (and after fire_agent's busy check), so an interactive run can
        # claim and rearm its buffer inside that window - an
        # unconditional assignment here would replace that live buffer
        # before the fire's own claim is even refused. The drain's
        # reservation carries the same guard: when the conversation is
        # running or a live NON-scheduled buffer exists, this fire
        # reserves NOTHING - its run_agent is refused on the claim (the
        # refusal branch keeps the fire owed) and the winner's tape
        # stays untouched.
        _prev = _tape_buffers.get(conv_id)
        _live_other = (
            agent_is_running(conv_id)
            or (_prev is not None and _prev.get("running")
                and _prev.get("owner") != "scheduled")
        )
        if _live_other:
            own_buf = None
        else:
            own_buf = {
                "seq": _prev["seq"] if _prev is not None else 0,
                "running": True, "events": [], "owner": "scheduled",
            }
            _tape_buffers[conv_id] = own_buf
    try:
        async for line in run_agent(
            conv_id,
            prompt,
            workspace,
            # #1139 fixed profile: everything auto-approves unattended;
            # questions are skipped with a note (the run never blocks);
            # the prompt starts fresh — no replayed transcript history.
            policy="autonomous",
            include_history=False,
            model_override=model,
            effort_override=effort,
            # #1314: the ask posture rides v1_fixed_profile (the run's
            # ask/plan branches skip with a note) - run_agent no longer
            # takes an allow_ask_user kwarg (#1263 retired it).
            subagent_scope=subagent_model,
            # #1182: a scheduled fire keeps the scheduler's tape ownership
            # (the restored v1 fire rides the same tape discipline as the
            # inbox drain).
            scheduled=True,
            # #1314: the restored v1 fixed profile - ask/plan skip with a
            # note; the timer/goal tools are withheld from the fire.
            v1_fixed_profile=True,
            # #198: tag the persisted effective-prompt row so the UI can
            # collapse it to a chip; content stays the model input verbatim.
            user_meta={"agent_prompt": True},
        ):
            # The loop persists the transcript itself; here we only relay
            # the events into the per-conversation tape buffer so the open
            # chat can poll them for its live telemetry. An in-band FATAL
            # error event (e.g. provider failure that ended the turn) counts
            # as a failed fire just like a raised exception; non-fatal ones
            # (claim refusal / busy conversation, #243) end the stream
            # without the run having failed — settled 'ok', logged below.
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            # #1319 review: ONE tape writer for a scheduled run - the
            # claimed run_agent records and sequences its own events (it
            # holds this same buffer object via rearm). A second append
            # here would write every streamed event twice with different
            # sequence numbers, and catch-up consumers cannot dedupe
            # those copies. The scheduler only classifies the stream.
            if event.get("type") == "error":
                if not event.get("fatal", True):
                    # #1319 review: a NON-fatal error is an admission
                    # refusal (claim_refused / busy), not a completed run
                    # (#243 posture): the fire is OWED, not settled. The
                    # retry re-enters through the due tick like any other
                    # failure, but is never charged as a failed attempt
                    # (the refusal is not the agent's execution failing).
                    refused = True
                    continue
                ok, error_text = False, str(event.get("message", "run failed"))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a failed fire must not kill the scheduler
        ok, error_text = False, str(exc)
    finally:
        # #1319 review: identity-guarded settle - only THIS fire's buffer
        # is retired, so a refused fire (or any buffer a newer run
        # replaced) never flips a live run's running flag.
        # #1319 review round 2 (CodeRabbit): own_buf is None when the
        # reservation was skipped (a competing live tape) - the identity
        # check must guard None first, or the settle raises TypeError
        # before the refusal branch schedules the retry.
        with _tape_lock:
            if own_buf is not None and _tape_buffers.get(conv_id) is own_buf:
                own_buf["running"] = False
                own_buf["settled"] = True

    if one_shot:
        # #199: a one-shot's outcome never touches the schedule — no retry
        # slot, no roll-forward — the paused agent's parked next_fire_at
        # stays exactly as it was. Only the run bookkeeping settles.
        _retry_state.pop(aid, None)
        if refused:
            # #1319 review: the run never executed (admission refusal), so
            # the grant stays owed - the busy postponement re-picks it up
            # (enabled agent: due tick; paused agent: _tick's pending set).
            _pending_oneshots.add(aid)
        status = "ok" if ok else ("error_quiet" if _is_rate_limit(error_text) else "error")
        log.info(
            "agent %s one-shot settled %s (source: %s)", aid, status,
            _settle_source(ok, error_text),
        )
        if not ok:
            log.warning("scheduled agent %s one-shot failed: %s", aid, error_text)
        await _patch(
            aid,
            last_finished_at=datetime.now().isoformat(timespec="seconds"),
            last_status=status,
        )
        # #1139: no retention trim for scheduled agents — every run stays.
        return

    if refused:
        # #1319 review: the run never EXECUTED (admission refusal - a
        # remote edit lease or a competing turn won the claim after the
        # busy check). Settling 'ok' with the schedule kept would drop
        # the requested run silently: the fire stays OWED and re-enters
        # through the due tick like any retry. A failure on the same
        # stream is never charged as a failed attempt - the refusal is
        # not the agent's execution failing.
        # #1319 review round 2: the retry re-enters through _tick's due
        # SELECT, which reads next_fire_at - the regular slot parked at
        # fire time is the NEXT computed slot, far in the future, so a
        # plain _retry_state entry would leave the owed fire waiting
        # until the regular slot. The due slot moves to the busy
        # postponement horizon: a refusal is an admission problem (the
        # conversation was mid-turn), not a failed execution, so the
        # retry rides the SAME re-pickup clock the busy branch stamps
        # (BUSY_RETRY_SECONDS) instead of consuming the failure backoff.
        # The regular slot stays parked in _retry_state for the retry
        # fire to reuse.
        log.info(
            "agent %s fire refused after a fatal stream end (%s): owed, "
            "not charged", aid, error_text,
        )
        retry_at = (datetime.now() + timedelta(
            seconds=BUSY_RETRY_SECONDS)).isoformat(timespec="seconds")
        await _patch(
            aid,
            next_fire_at=retry_at,
            last_finished_at=datetime.now().isoformat(timespec="seconds"),
            last_status="ok",
        )
        return
    if not ok:
        log.warning("scheduled agent %s fire failed: %s", aid, error_text)
        state = _retry_state.get(aid)
        attempts = (state or {}).get("attempts", 0) + 1
        retry_count, backoff = get_retry_settings()
        if state is not None and attempts <= retry_count:
            state["attempts"] = attempts
            # The retry re-enters through the due-tick at now+backoff; the
            # regular schedule slot stays parked in _retry_state.
            retry_at = (datetime.now() + timedelta(minutes=backoff)).isoformat(
                timespec="seconds"
            )
            # Rate-limit fires (429 / quota exhausted) are transient provider
            # outages, not agent failures: record them as 'error_quiet' — the
            # toast watcher only fires on exact 'error' — so one outage
            # doesn't spam the user with a toast per retry fire. The final
            # failure after retries are exhausted still settles 'error'.
            status = "error_quiet" if _is_rate_limit(error_text) else "error"
            await _patch(
                aid,
                next_fire_at=retry_at,
                last_finished_at=datetime.now().isoformat(timespec="seconds"),
                last_status=status,
            )
            return
    # Success, or retries exhausted: the parked slot becomes the schedule.
    _retry_state.pop(aid, None)
    await _ensure_future_slot(aid)
    now_iso = datetime.now().isoformat(timespec="seconds")
    status = "ok" if ok else "error"
    log.info(
        "agent %s settled %s (source: %s)", aid, status,
        _settle_source(ok, error_text),
    )
    await _patch(aid, last_finished_at=now_iso, last_status=status)
    # #1139: no retention trim for scheduled agents — every run stays.


async def _ensure_future_slot(aid: str):
    """Roll a run's slot forward if it lands in the past at settle time.

    While a run is in flight, every due tick busy-postpones next_fire_at to
    ~60s ahead; a run that outlives its schedule (or a stop) leaves that
    slot in the past, and without this roll the next tick would immediately
    re-fire the run the user just stopped. Missed slots collapse into the
    single next future slot — there is deliberately no backlog."""
    row = await get_agent(aid)
    if row is None:
        return
    nxt = row.get("next_fire_at")
    try:
        overdue = not nxt or datetime.fromisoformat(nxt) <= datetime.now()
    except (TypeError, ValueError):
        overdue = True
    if overdue:
        await _patch(
            aid,
            next_fire_at=compute_next_fire(
                row.get("schedule_type") or "interval",
                row.get("schedule_spec") or "{}",
                datetime.now(),
            ).isoformat(timespec="seconds"),
        )


def cancel_agent_run(conversation_id: int):
    """Ask the in-flight run in this conversation to stop after its current
    step. Scheduler-side wrapper so callers (API layer) don't reach into the
    loop module directly."""
    from backend.agent import loop as loop_mod

    loop_mod.cancel_agent(conversation_id)


# #1323: the shared scheduler-aware stop. Pausing an agent - through the
# desktop API edit or through the agent_chat helper - must stop an
# admitted, in-flight run the SAME way: ask the run to cancel and drop
# the retry bookkeeping so a stale retry slot cannot re-enter after the
# pause. Returns whether a run was actually cancelled (the callers' notes
# tell the truth either way).
async def stop_agent_runs(agent_id: str, conversation_id) -> bool:
    if not conversation_id:
        return False
    from backend.agent.loop import agent_is_running

    if not agent_is_running(conversation_id):
        return False
    cancel_agent_run(conversation_id)
    clear_retry_state(agent_id)
    return True


def clear_retry_state(agent_id: str):
    """#1314: a v1 fire's retry bookkeeping is in-memory again (the
    restored direct-fire path's _retry_state), so a pause/delete DOES
    need the in-memory cleanup: a stale retry slot would otherwise
    re-enter through the due tick after the agent was paused."""
    _retry_state.pop(agent_id, None)
    return None


async def _tick():
    """One pass of the tick (#1314): every due agent FIRES DIRECTLY on the
    restored v1 path (fire_agent). The v2 inbox machinery keeps riding the
    same tick — the timer producer pass and the drain pass stay in place
    for the inbox surface (#1318 will drive them) — but nothing produces
    inbox events for created agents anymore, so the drain pass is a no-op
    for them."""
    now = datetime.now()
    reset_arrival()
    # #1319 review: consume pending one-shot grants (a busy one-shot press
    # whose conversation has gone idle). The due loop below must NOT pick
    # them up - for a PAUSED agent _is_due refuses (the enabled gate is
    # load-bearing) and for an enabled agent it would fire the RECURRING
    # schedule instead of the one-shot grant. They run here, first, with
    # one_shot=True (the schedule stays untouched per #199).
    if _pending_oneshots:
        agents_by_id = {a["id"]: a for a in await list_agents()}
        convs_by_id = {
            a["id"]: (a.get("conversation_id") or 0) for a in agents_by_id.values()
        }
        for aid in list(_pending_oneshots):
            agent = agents_by_id.get(aid)
            if agent is None:
                _pending_oneshots.discard(aid)  # deleted while owed
                continue
            # #1319 review: only fire when the conversation is actually
            # idle - a busy agent keeps its grant owed WITHOUT re-stamping
            # the postponed slot (the busy branch of fire_agent leaves
            # next_fire_at untouched for a one_shot, so a re-fire here
            # would spin at tick rate).
            conv = convs_by_id.get(aid) or 0
            if conv and _scheduler_busy(conv):
                continue
            try:
                outcome = await fire_agent(agent, one_shot=True)
            except Exception:  # noqa: BLE001 — keep the tick alive
                log.exception("failed to fire pending one-shot for agent %s", aid)
                continue
            if outcome == "started":
                _pending_oneshots.discard(aid)
            # 'busy' keeps the grant owed (fire_agent re-stamped the owed
            # set); 'gone' disables the row - the grant dies with it.
    for agent in await list_agents():
        if not _is_due(agent, now):
            continue
        try:
            await fire_agent(agent, is_retry=agent["id"] in _retry_state)
        except Exception:  # noqa: BLE001 — keep the tick alive
            log.exception("failed to fire agent %s", agent.get("id"))
    # #1262: the timer producer pass rides the SAME 30s tick - no new
    # background service. Due timers append their fire events here; the
    # drain pass below picks them up in the same tick.
    try:
        await produce_timer_fires()
    except Exception:  # noqa: BLE001 — keep the tick alive
        log.exception("timer fire pass failed")
    # #1292 review round 5 (CodeRabbit): the stranded-claim recovery
    # rides the SAME tick - a claim whose answer task was cancelled or
    # died is re-driven while the server runs, not only at boot.
    await _recover_parked_claims()
    await _drain_pass()


async def _recover_parked_claims() -> int:
    """The tick's stranded-claim recovery pass (#1292 round 5): rows
    claimed longer than RECOVERY_GRACE_SECONDS ago have no live answer
    task (the live-task registry and the grace window both guard the
    younger shape), so their resume events are re-produced from the
    stamped answer and the rows settle `answered`. Best-effort: a
    failed pass never kills the tick (the next one retries)."""
    from backend.agent import loop as loop_mod

    try:
        return await loop_mod.recover_stranded_claims(
            grace_seconds=RECOVERY_GRACE_SECONDS)
    except Exception:  # noqa: BLE001 - keep the tick alive
        log.exception("stranded-claim recovery pass failed")
        return 0


async def _drain_pass():
    """Drain every agent that has pending events (or was busy-postponed
    past its dead window). Each agent drains as its own task.

    #1314: created agents fire DIRECTLY on the restored v1 path - their
    inbox is not a live surface, so the automatic scan skips them and
    retires any legacy pending rows quiet (a drain run would carry the v2
    posture the v1 contract forbids). The drain machinery itself stays
    untouched for #1318's attendant surface, which drives it directly."""
    from backend.agent import loop as loop_mod

    for agent in await list_agents():
        aid = agent["id"]
        if aid in _draining:
            continue
        # #1314: every row is a created agent today (the only creation
        # surface); #1318's worker rows re-scope this skip when they land.
        # The retire is best-effort and never blocks the scan.
        try:
            stale = await retire_pending_events(aid)
            if stale:
                log.info(
                    "agent %s: retired %d legacy pending event(s) without "
                    "draining (created agents fire directly, #1314)",
                    aid, stale,
                )
        except Exception:  # noqa: BLE001 - keep the scan alive
            log.exception("legacy-event retire scan failed for agent %s", aid)
        continue
    # (the loop body above skips every created agent - the drain task
    # spawn below is reached only by rows #1314's predicate admits, which
    # is none today; #1318's worker rows land here.)
        conv_id = agent.get("conversation_id") or 0
        try:
            if loop_mod.agent_is_running(conv_id):
                continue
            # The AUTOMATIC scan honours the per-event retry park
            # (#1261 review): get_pending_events skips events whose
            # retry_after has not arrived, so a failed batch is not
            # re-drained by the next tick before its backoff is due.
            events = await get_pending_events(aid, MAX_EVENT_ATTEMPTS)
            if not events:
                continue
        except Exception:  # noqa: BLE001 — keep the drain alive
            log.exception("drain scan failed for agent %s", aid)
            continue

        try:
            task = asyncio.create_task(drain_agent(aid))
            _fire_tasks.add(task)
            task.add_done_callback(_fire_tasks.discard)
        except Exception:  # noqa: BLE001
            log.exception("failed to start drain for agent %s", aid)


async def _loop():
    global _arrival_event, _scheduler_loop
    _arrival_event = asyncio.Event()
    _scheduler_loop = asyncio.get_running_loop()
    try:
        while True:
            # #1261 decision 3: once per tick PLUS immediately on event
            # arrival. A settled arrival drains at once; a tick pass clears
            # the flag before scanning, so a producer during the pass is
            # picked up by the NEXT arrival wait (no lost wake-ups).
            try:
                await asyncio.wait_for(
                    _arrival_event.wait(), timeout=TICK_SECONDS
                )
            except asyncio.TimeoutError:
                pass
            await _tick()
    except asyncio.CancelledError:
        raise


async def startup_roll_forward():
    """Skip-missed-fires semantics (issue #41): anything that came due while
    no backend was alive is skipped SILENTLY — its next_fire_at rolls
    forward to the next future slot. No catch-up fire.

    The inbox's crash reconciliation rides here too (#1261 review): a
    claim that committed its attempt bump before a process stop leaves a
    row 'pending' AT the cap - neither selection path can ever pick it up
    again. Those rows are reconciled to 'dead' with one log line each (the
    run outcome is unknown, so it is never treated as success)."""
    now = datetime.now()
    for event in await reconcile_exhausted_pending_events():
        log.warning(
            "agent %s event %s dead at startup (attempt cap reached before "
            "the run settled; outcome unknown): source=%s",
            event["agent_id"], event["id"], event["source"],
        )
    for agent in await list_agents():
        # A restart orphans nothing (runs live in this process), so a row
        # still marked "running" is a crash/interrupt leftover — record it
        # as such instead of leaving the UI showing a run that never ended.
        if agent.get("last_status") == "running":
            await _patch(agent["id"], last_status="error",
                         last_finished_at=now.isoformat(timespec="seconds"))
        nxt = agent.get("next_fire_at")
        if not nxt:
            await _patch(
                agent["id"],
                next_fire_at=compute_next_fire(
                    agent["schedule_type"], agent["schedule_spec"], now
                ).isoformat(timespec="seconds"),
            )
            continue
        try:
            overdue = datetime.fromisoformat(nxt) <= now
        except ValueError:
            overdue = True
        if overdue:
            await _patch(
                agent["id"],
                next_fire_at=compute_next_fire(
                    agent["schedule_type"], agent["schedule_spec"], now
                ).isoformat(timespec="seconds"),
            )


def start_scheduler() -> bool:
    """Start the background tick if any agent is configured. Returns whether
    a scheduler is now running (also True when one was already active)."""
    global _task, _arrival_event
    if _task is not None and not _task.done():
        return True
    # The DB is async; the mere presence check happens in the caller's loop
    # via ensure_scheduled — here we only guard double-start and the
    # config-only case where the API layer knows no agents exist yet.
    if _arrival_event is None:
        _arrival_event = asyncio.Event()
    _task = asyncio.create_task(_loop())
    return True


async def ensure_scheduled():
    """Called after agent CRUD and at boot: roll overdue slots forward
    (skip-missed) and make sure the tick task is running when at least one
    agent exists. The tick re-reads the DB every pass, so new/edited agents
    are picked up without a restart."""
    if await start_if_needed():
        await startup_roll_forward()


async def start_if_needed() -> bool:
    global _task, _arrival_event
    if _task is not None and not _task.done():
        return True
    if not await list_agents():
        return False
    if _arrival_event is None:
        _arrival_event = asyncio.Event()
    _task = asyncio.create_task(_loop())
    return True


def stop_scheduler():
    global _task
    if _task is not None and not _task.done():
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            pass
    _task = None
    _draining.clear()
    if _arrival_event is not None:
        _arrival_event.clear()
