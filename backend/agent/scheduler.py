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
from datetime import datetime, timedelta

from backend.agent.config import load_config, qualify_model_scope, save_config
from backend.db.database import (
    get_agent,
    get_conversation_meta,
    list_agents,
    list_instructions,
    update_agent as _db_update_agent,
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

# When an agent's conversation is mid-turn at fire time: retry after this
# long instead of losing the run to the per-conversation run lock.
BUSY_RETRY_SECONDS = 60

_task: asyncio.Task | None = None

# Per-fire retry bookkeeping (in-memory on purpose: a restart resets retry
# attempts, which matches "the schedule itself survives, attempts don't").
# agent_id -> {"attempts": int, "scheduled_next": iso}
_retry_state: dict[str, dict] = {}

# Strong refs to the run tasks. The event loop holds only weak refs to
# tasks, so an unreferenced create_task can be garbage-collected mid-run
# at its next await — the run silently vanishes (no error, no finally),
# leaving last_status="running" forever. This set is what keeps them alive.
_fire_tasks: set[asyncio.Task] = set()

# UI stream events of the run currently executing in each conversation,
# so the open agent chat can show the live telemetry tape (a scheduled
# run never flows through the frontend's stream handler). Process-local
# on purpose: runs live in this process, like _retry_state. Each entry
# is {"seq": int, "running": bool, "events": [trimmed event dicts]} —
# seq is the total appended so far (the frontend polls with `after`).
# The buffer resets at the start of each fire - but the sequence counter
# does NOT (#1182 review round 8): `seq` is the resume key the frontend
# polls with (`after`), and a per-run reset made every later run's events
# replay from index 0. A reconnect reconciler holding the old run's
# offset asked for `after=<old seq>` and the fresh run's events - all
# indexed from 0 - fell before it and were silently dropped.
TAPE_EVENT_CAP = 400
_tape_buffers: dict[int, dict] = {}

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
    # #1182 review round 14: tool_result's duration feeds the chip's
    # elapsed readout, and the mirror's catch-up drain renders tape
    # events through tapeChunkForEvent - without the field the drained
    # chip loses its duration the live path shows.
    "duration_ms",
)
_TAPE_VALUE_CAP = 2000


def tape_snapshot(conv_id: int, after: int = 0) -> dict:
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
    from backend.agent.loop import agent_is_running, pending_question_snapshot
    from backend.agent.hub import BACKEND_EPOCH

    # #1182 review round 11 (CodeRabbit): the events slice and the offset
    # are captured as ONE step under the tape lock - a writer on another
    # thread must not be able to append between the two reads (the next
    # pull would then re-deliver the appended event and the client's
    # appendTape, which concatenates without dedup, would double it).
    with _tape_lock:
        snap = _tape_snapshot_locked(conv_id, after)
    snap["pending_question"] = pending_question_snapshot(conv_id)
    snap["epoch"] = BACKEND_EPOCH
    return snap


def _tape_snapshot_locked(conv_id: int, after: int) -> dict:
    """The buffer read of tape_snapshot - caller must hold _tape_lock."""
    from backend.agent.loop import agent_is_running

    buf = _tape_buffers.get(conv_id)
    if buf is None:
        # No buffer: only a claimed run (interactive or a fire about to
        # stamp) can be running.
        return {"running": agent_is_running(conv_id), "offset": after, "events": []}
    return {
        # The buffer flag is authoritative while its owner runs (the
        # scheduler finally clears it); the live claim set catches the
        # interactive run, whose own finally clears its owner-tagged
        # buffer. Either True means a run is in flight.
        # A settled buffer (a finished interactive run retired by
        # settle_interactive_tape) never reports running: the claim set
        # catches a new interactive run in flight.
        "running": (buf["running"] and not buf.get("settled"))
        or agent_is_running(conv_id),
        "offset": buf["seq"],
        # #1182 review round 8: `after` is a resume cursor from an earlier
        # poll. Clamp it into the buffer's live window so an offset from a
        # pre-reset buffer (or a cursor above seq) can never index before
        # the oldest buffered event or past the end.
        "events": buf["events"][
            max(0, min(after, buf["seq"]) - (buf["seq"] - len(buf["events"])))
        :],
    }


def _conversation_claimed(conv_id: int) -> bool:
    """True when SOME run holds the conversation's claim right now.

    #1182 review round 13: rearm_interactive_tape runs inside a
    successful-claim body, so a claimed conversation at this point is
    claimed by a run that is NOT the one whose stamp left the live
    buffer (the stamper lost the claim race). The claim set is the
    authoritative ownership signal (the same source the stamp step's
    re-check reads)."""
    from backend.agent.loop import agent_is_running

    return agent_is_running(conv_id)


def rearm_interactive_tape(conv_id: int) -> None:
    """Stamp a fresh interactive tape buffer for an interactive run.

    #1182 review round 4: a SETTLED buffer (a finished fire or a finished
    interactive run) must never keep ownership of the conversation. A
    scheduled fire re-stamps its own buffer unconditionally at its start;
    an interactive run calls this inside its successful-claim body. A
    still-RUNNING buffer is left untouched: it belongs to a scheduled
    fire that already owns the conversation (the fire stamps before
    iterating run_agent), and the fire's relay is that run's single
    writer - appending here as well would double every event.

    #1182 review round 11 (CodeRabbit): a RUNNING buffer is only ever
    the fire's own - the fire re-stamps before it calls run_agent - and
    a refused fire (busy / claim refusal) must never be mistaken for
    one. The refusal arrives as an error event carrying its kind, and
    the fire's relay now retires exactly those buffers (owner="scheduled"
    + settled), so the "live buffer" check below is what keeps the
    fire's real buffer untouched.
    #
    # #1182 review round 13 (CodeRabbit, "a race remains after the
    # stamp"): the "live buffer is the fire's" assumption breaks in the
    # window AFTER the fire's stamp and BEFORE its run_agent claim - an
    # interactive run can claim the conversation there, and rearming
    # must NOT leave the scheduled buffer in place: the fire's relay
    # would stay the single writer while the winner records nowhere
    # (the relay appends into the scheduled buffer, the interactive tap
    # refuses a foreign owner). Ownership must follow the successful
    # claim: a claimed conversation's live scheduled buffer is retired
    # (settled - its events stay readable for catch-up) so this rearm
    # arms a fresh interactive buffer. A fire whose claim SUCCEEDS
    # never reaches this path with a foreign claim (its own claim is
    # held), so retiring a claimed scheduled buffer is always the
    # race case.
    """
    with _tape_lock:
        buf = _tape_buffers.get(conv_id)
        if buf is not None and buf.get("running") and not buf.get("settled"):
            # #1182 review round 14 (CodeRabbit, "a successful scheduled
            # fire records every event twice"): the claim SET alone
            # cannot tell the round-13 race from the fire's OWN
            # successful claim - the fire holds the claim while
            # run_agent rearms, so retiring "a claimed live scheduled
            # buffer" retired the fire's own stamp and BOTH the
            # interactive tap and the fire's relay appended every
            # event. The claim GENERATION discriminates: the fire
            # stamps the claim's generation token with the buffer
            # before calling run_agent; a rearm whose generation
            # matches is the stamping run's own body (keep the
            # buffer), and no match (or no claim at all) is the race
            # case (retire and re-arm interactive).
            from backend.agent.loop import current_run_generation

            if not _conversation_claimed(conv_id) or (
                buf.get("owner") == "scheduled"
                and current_run_generation(conv_id) == buf.get("gen")
            ):
                # A live fire owns the tape: one writer per run.
                return
            # Claimed by a FOREIGN run: the fire's stamp survived its
            # own claim loss (round 13 race). Retire the scheduled
            # buffer (settled - its events stay readable for catch-up)
            # and fall through to the fresh interactive stamp below,
            # which continues the conversation's cumulative sequence.
            buf["running"] = False
            buf["settled"] = True
        # #1182 review round 8: the fresh buffer CONTINUES the
        # conversation's cumulative sequence - a reset-to-0 here made
        # every later interactive run replay from index 0 and starve a
        # client resuming with the old run's offset. The events list is
        # still fresh (the old run's events stay readable until the new
        # appends trim them out).
        # Round 13: a buffer retired by the race branch above is gone
        # from the map's ownership view, but its sequence still counts -
        # read the seq from the (retired) buffer before replacing it.
        _tape_buffers[conv_id] = {
            "seq": buf["seq"] if buf is not None else 0,
            "running": True, "events": [], "owner": "interactive",
        }


def settle_interactive_tape(conv_id: int) -> None:
    """Settle and RETIRE the conversation's interactive tape buffer.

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
        if buf.get("owner") == "interactive":
            buf["running"] = False
            # A settled buffer is no longer a live writer: the next
            # interactive run re-arms its own instead of appending into
            # this dead run's buffer.
            buf["owner"] = "settled"


def _tape_append(conv_id: int, event: dict):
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
        # #1182 review round 14: the event carries its sequence on the
        # wire - the client's catch-up drain records each drained
        # event's sequence into its delivered-sequence dedup state, so
        # a socket frame that lands AFTER the drain cannot append the
        # same event a second time.
        trimmed["tape_seq"] = buf["seq"] + 1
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


# ---- firing -----------------------------------------------------------------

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
        await _patch(
            aid, next_fire_at=(datetime.now() + timedelta(seconds=BUSY_RETRY_SECONDS))
            .isoformat(timespec="seconds")
        )
        return "busy"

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
    # #1182 review round 4: re-stamp the buffer for THIS fire. An
    # interactive run in the same conversation may have left a finished
    # buffer behind (run_agent records into it while a buffer exists);
    # the fresh stamp clears the stale events and re-arms running=True.
    # The owner tag marks THIS fire as the single tape writer: while it
    # owns the buffer, run_agent's tap does NOT append - the fire's own
    # relay below is the one writer (round 3 appended every event twice
    # for a scheduled fire: once in run_agent's tap, once in the relay).
    # #1182 review round 8: the fire's buffer CONTINUES the cumulative
    # sequence of any buffer the conversation left behind (a settled fire
    # or interactive run). Resetting to 0 here was the other half of the
    # missed-events bug: a reconnect reconciler holding the old run's
    # offset (say 3) polled after=3 and the fresh run's events - indexed
    # from 0 - all fell before the cursor.
    # #1182 review round 11 (CodeRabbit): the re-stamp is one locked
    # step, and it refuses to REPLACE a live buffer that is not this
    # fire's. The claim check above (agent_is_running) races the claim
    # itself: an interactive run can claim the conversation during the
    # awaits below, and re-stamping over ITS live buffer would hand the
    # run a settled/foreign tape - the interactive telemetry (thinking
    # included) would stop recording and the reconnect catch-up would
    # lose it. A refused fire (busy / claim refusal, #243) must never
    # touch the winner's buffer: skip the stamp entirely, and the relay
    # below refuses to append either (it only appends into a buffer the
    # fire itself stamped).
    #
    # #1182 review round 12 (CodeRabbit): the claim check alone still
    # races - an interactive run can claim the conversation DURING the
    # awaits below and arm its tape only later (run_agent rearms inside
    # its successful-claim body). The claim set is the authoritative
    # ownership signal, so it is re-checked INSIDE the locked step, at
    # the exact moment the stamp is taken: a claimed conversation means
    # the interactive run won - skip the stamp entirely. A refused fire
    # then appends nothing (stamped=False) and its finally settles
    # nothing, so the winner's tape keeps recording. (Without the
    # re-check the fire's stamp left a live scheduled buffer the
    # interactive rearm refused to take over - the run's events
    # recorded nowhere and the relay wrote into a buffer nobody owned.)
    stamped = False
    stamped_gen = None
    with _tape_lock:
        from backend.agent.loop import agent_is_running, current_run_generation

        _prev = _tape_buffers.get(conv_id)
        # #1182 review round 14: the stamp records the claim's
        # generation token so rearm_interactive_tape can tell this
        # fire's OWN successful claim (generation match - keep the
        # buffer) from a foreign claim that raced in after the stamp
        # (generation mismatch - retire and re-arm interactive). The
        # token is read BEFORE the claim check below: a fire that
        # claims between the two reads must still stamp its own
        # generation (the round-11 re-check covers the refusal side).
        _running = agent_is_running(conv_id)
        _gen = current_run_generation(conv_id) if _running else None
        if not (_running
                or (_prev is not None and _prev.get("running")
                    and _prev.get("owner") != "scheduled")):
            # Unclaimed, no live foreign buffer, a settled one, or this
            # fire's own (a retry of the same fire after a
            # cancellation): stamp/refresh it.
            _tape_buffers[conv_id] = {
                "seq": _prev["seq"] if _prev is not None else 0,
                "running": True, "events": [], "owner": "scheduled",
                "gen": _gen,
            }
            stamped = True
            stamped_gen = _gen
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
            allow_ask_user=False,
            subagent_scope=subagent_model,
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
            if isinstance(event, dict) and stamped:
                # Only the fire that STAMPED the buffer is its writer -
                # a refused fire's stream (busy / claim refusal) appends
                # nothing (round 11).
                # #1182 review round 14: "stamped" is a bool, not a
                # buffer identity - if the buffer was REPLACED after
                # the stamp (an interactive run rearmed over it), the
                # relay would append into the replacement. Check the
                # stamp is still the current buffer (owner + generation)
                # under the tape lock before every append.
                with _tape_lock:
                    _cur = _tape_buffers.get(conv_id)
                    owns = (
                        _cur is not None
                        and _cur.get("owner") == "scheduled"
                        and _cur.get("gen") == stamped_gen
                    )
                if owns:
                    _tape_append(conv_id, event)
            if event.get("type") == "error" and event.get("fatal", True):
                ok, error_text = False, str(event.get("message", "run failed"))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a failed fire must not kill the scheduler
        ok, error_text = False, str(exc)
    finally:
        # Round 11: settle only the buffer THIS fire stamped - a refused
        # fire must never clear the running flag of the run that won the
        # conversation's claim.
        if stamped:
            with _tape_lock:
                buf = _tape_buffers.get(conv_id)
                # Round 14: settle only the buffer THIS fire stamped
                # (owner + generation) - a buffer replaced after the
                # stamp belongs to a later run and must not settle.
                if (buf is not None and buf.get("owner") == "scheduled"
                        and buf.get("gen") == stamped_gen):
                    buf["running"] = False
                    # Retire the fire's buffer like a settled
                    # interactive one: the events stay readable for
                    # catch-up, but the buffer is no longer a live
                    # writer (#1182 review round 4).
                    buf["settled"] = True

    if one_shot:
        # #199: a one-shot's outcome never touches the schedule — no retry
        # slot, no roll-forward — the paused agent's parked next_fire_at
        # stays exactly as it was. Only the run bookkeeping settles.
        _retry_state.pop(aid, None)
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


def clear_retry_state(agent_id: str):
    """Drop pending retry bookkeeping for an agent — used when it is paused
    or deleted, so a scheduled retry can't resurrect it."""
    _retry_state.pop(agent_id, None)


async def _tick():
    """Fire every due enabled agent — each as its own task, so agents run
    in parallel with each other and with the user's active turn."""
    now = datetime.now()
    for agent in await list_agents():
        if not _is_due(agent, now):
            continue
        try:
            await fire_agent(agent, is_retry=agent["id"] in _retry_state)
        except Exception:  # noqa: BLE001 — keep the tick alive
            log.exception("failed to fire agent %s", agent.get("id"))


async def _loop():
    try:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            await _tick()
    except asyncio.CancelledError:
        raise


async def startup_roll_forward():
    """Skip-missed-fires semantics (issue #41): anything that came due while
    no backend was alive is skipped SILENTLY — its next_fire_at rolls
    forward to the next future slot. No catch-up fire."""
    now = datetime.now()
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
    global _task
    if _task is not None and not _task.done():
        return True
    # The DB is async; the mere presence check happens in the caller's loop
    # via ensure_scheduled — here we only guard double-start and the
    # config-only case where the API layer knows no agents exist yet.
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
    global _task
    if _task is not None and not _task.done():
        return True
    if not await list_agents():
        return False
    _task = asyncio.create_task(_loop())
    return True


def stop_scheduler():
    global _task
    if _task is not None and not _task.done():
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            pass
    _task = None
    _retry_state.clear()
