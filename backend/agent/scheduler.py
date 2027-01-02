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
import uuid
from datetime import datetime, timedelta

from backend.agent.config import load_config, qualify_model_scope, save_config
from backend.agent import incidents as incidents_mod
from backend.db.database import (
    bump_fire_attempts as _db_bump_fire_attempts,
    cas_next_fire_if as _db_cas_next_fire_if,
    cas_next_fire_with_status as _db_cas_with_status,
    claim_fire as _db_claim_fire,
    claim_pending_fire as _db_claim_pending_fire,
    compare_and_set_next_fire as _db_cas_next_fire,
    create_sentinel as _db_create_sentinel,
    delete_sentinel as _db_delete_sentinel,
    enqueue_fire as _db_enqueue_fire,
    get_agent,
    get_sentinel as _db_get_sentinel,
    list_sentinels as _db_list_sentinels,
    list_sentinels_all as _db_list_sentinels_all,
    update_sentinel as _db_update_sentinel,
    update_sentinel_cas as _db_update_sentinel_cas,
    get_conversation_meta,
    list_agents,
    list_instructions,
    list_pending_fires as _db_list_pending_fires,
    fire_row_one_shot as _db_fire_row_one_shot,
    recover_running_fires as _db_recover_running_fires,
    settle_fire as _db_settle_fire,
    update_agent as _db_update_agent,
)


def _patch(agent_id: str, **fields) -> dict | None:
    """Merge-update one agent row (dict-form wrapper over the DB layer)."""
    return _db_update_agent(agent_id, fields)


# #1378 review (race round 2): the run-marker table. updated_at has second
# resolution -- two writes inside the same wall-clock second are
# indistinguishable by it, so a PATCH's epoch check could miss a settle that
# raced it, and an idle-context clear could drop a busy edit the settlement
# had not consumed yet. fire_agent stamps a fresh token here at fire time;
# the fire's OWN settlement clears it by identity. The marker is the
# authoritative "a fire's settlement owns this row" signal -- in-memory like
# _retry_state: a restart resets it, and the boot roll-forward (which skips
# rows with a live claim) plus _ensure_future_slot recover the schedule.
# agent_id -> token
_run_markers: dict[str, str] = {}


def run_marker(agent_id: str) -> str | None:
    """The fire token owning `agent_id`'s settlement (None when idle)."""
    return _run_markers.get(agent_id)


def set_run_marker(agent_id: str, token: str):
    """Stamp the fire's run marker at fire time (fire_agent)."""
    _run_markers[agent_id] = token


def clear_run_marker(agent_id: str, token: str | None = None) -> bool:
    """Drop the run marker at settlement.

    With `token` the clear is identity-guarded: only THIS fire's marker is
    dropped, so a late settle can never clear a newer fire's marker. Without
    a token it is dropped unconditionally. Returns True when a marker was
    present for the agent."""
    if token is not None and _run_markers.get(agent_id) != token:
        return False
    return _run_markers.pop(agent_id, None) is not None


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

# #1376 review round 4: after fire_agent's bounded claim-verdict wait
# times out (the claim is still pending), how long the caller's waiter
# stays awake for a mid-race refusal that lands past the window. Bounded
# and generous: SQLite's busy_timeout is five seconds by default, so this
# covers the realistic claim-suspension window without pinning the
# run-now endpoint open for the settle's whole life.
LATE_CLAIM_WAIT = 15.0

_task: asyncio.Task | None = None

# Per-fire retry bookkeeping (in-memory on purpose: a restart resets retry
# attempts, which matches "the schedule itself survives, attempts don't").
# agent_id -> {"attempts": int, "scheduled_next": iso}
_retry_state: dict[str, dict] = {}

# #1378 review: a schedule edit that lands while the agent's chat is
# mid-run must not rewrite next_fire_at (the busy postpone owns it), but
# the retained slot may belong to the OLD schedule and still be in the
# future -- settlement's overdue-only roll would keep it and fire once
# outside the edited schedule. The PATCH records the edited schedule here;
# settlement consumes it. In-memory like _retry_state: a restart re-reads
# the stored schedule and _ensure_future_slot recomputes from it anyway.
# agent_id -> (schedule_type, schedule_spec_str)
_busy_schedule_edits: dict[str, tuple[str, str]] = {}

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

# #1420 (PR #1437 review round): the purge tombstone set. The delete
# route's cancel is cooperative, so between purge and the run's own
# unwind the live claim set still holds the deleted id - and the
# snapshot's claim fallback would report a phantom running run on a
# conversation whose row is already gone. The purge records the id
# here (alongside retiring its buffer) so the snapshot can suppress
# that fallback for exactly the unwind window. The set is what makes
# the suppression ID-REUSE safe: `rearm_interactive_tape` clears the
# tombstone the moment a new run claims the key, so a reused rowid's
# new run reads as running again instead of being suppressed forever.
# #1420 (PR #1437 review round, bounded-tombstone round 2): the tombstone
# set became a dict id -> generation so the claim-release hook can drop
# ONLY the purge generation the releasing run belongs to. A run stamps
# its claim generation at the claim (run_agent's finally releases with
# it); a purge stamps the CURRENT generation of the claim it interrupts
# (None when unclaimed at purge time). The release hook drops the
# tombstone only on a generation match - a purge that landed AFTER the
# release (idle conversation, or a claim released before the purge) is
# dropped by the purge itself (purge_conversation_state's idle drop,
# which runs for the delete route too - cancel_live_run=True does not
# skip it), and a purge that landed DURING a run keeps the suppression
# for the run's whole unwind window. A reused rowid's tombstone is
# cleared by its own rearm, so a stale generation can never suppress a
# new run.
_tape_purged: dict[object, int | None] = {}
# #1420 (PR #1437 review round, bounded-tombstone correction): the
# claim-release hook. The tombstone set is bounded ONLY by the events
# that end a purge's suppression window: a snapshot read, a rearm on a
# reused rowid, or the purged run's claim release. The run's own finally
# releases the claim without consulting the tape layer, so a deleted
# conversation whose run unwinds and is never snapshotted or reused
# again would strand its tombstone forever - one leaked entry per
# deleted chat with no live run left. The run's claim-release point
# calls _tape_note_claim_released, and a purged id whose run just
# released drops its tombstone immediately - without waiting for a
# later snapshot. The hook fires ONLY for a purged id whose run just
# released, so it can never shorten a live run's suppression window.
def _tape_note_claim_released(conv_id, gen=None) -> None:
    """The claim for conv_id was just released (the run's own finally).

    PR #1437 review round (bounded tombstone, round 2): the tombstone
    carries the generation of the claim the purge interrupted (None =
    unclaimed at purge time). The releasing run reports the generation
    its claim was taken under: a MATCH drops the tombstone here, at the
    release itself, instead of waiting for a snapshot that may never
    come. A MISMATCH (the purge landed after this run's release, or the
    tombstone belongs to another generation) leaves it alone: an
    after-release purge is dropped by the purge itself, and a during-run
    purge owns the unwind window until this release. Ids that were never
    purged are untouched; a reused rowid's tombstone was already cleared
    by its rearm, so a release can never suppress a new run.
    """
    with _tape_lock:
        if conv_id in _tape_purged and _tape_purged[conv_id] == gen:
            del _tape_purged[conv_id]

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
)
_TAPE_VALUE_CAP = 2000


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
    # #1420: a purged (deleted) conversation's id must never read as
    # running while the cooperative cancel unwinds - the claim set
    # legitimately still holds the id until the run's own finally
    # releases it, so the purge tombstone suppresses the fallback for
    # that window. rearm_interactive_tape clears the tombstone when a
    # new run claims the key (reused-rowid safety), and the prune below
    # drops it once the purged run has unwound - the set stays bounded
    # to ids whose runs are still finishing.
    purged = False
    if conv_id in _tape_purged:
        if not agent_is_running(conv_id):
            # The purged run has unwound: its finally released the claim,
            # so the suppression window is over and the tombstone is
            # dropped (the set stays bounded to ids still unwinding).
            _tape_purged.pop(conv_id, None)
        else:
            purged = True
    locally_claimed = (
        isinstance(conv_id, int)
        and agent_is_running(conv_id)
        and not purged
    )
    if buf is None:
        # No buffer: only a claimed run (interactive or a fire about to
        # stamp) can be running - and never for a purged id (the
        # tombstone suppressed the claim fallback above).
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


def rearm_interactive_tape(conv_id, scheduled: bool = False,
                           reserved: dict | None = None) -> dict:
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

    #1441 grill ruling (Q3): `reserved` is the buffer object the CALLER
    stamped before claiming (the scheduler fire holds its `own_buf`).
    A scheduled caller with a `reserved` buffer may only get THAT buffer
    back - never a competing fire's live buffer it never stamped. Without
    `reserved` (a scheduled continuation such as the notice-delivery
    follow-up, which never stamps a buffer) a live buffer is NOT the
    caller's: it may belong to a refused fire that has not settled yet,
    and appending into it would interleave events on a tape the caller
    does not own. Such a caller always arms a fresh buffer; the sequence
    continues from the live buffer's seq so catch-up readers see no gap."""
    with _tape_lock:
        buf = _tape_buffers.get(conv_id)
        live = bool(buf is not None and buf.get("running") and not buf.get("settled"))
        if live and scheduled and reserved is not None and buf is reserved:
            # The claimed generator is this tape's one writer: it
            # appends only into the buffer object it stamped (identity-
            # checked, atomically, in _tape_append). A fire that LOST the
            # claim race never gets here - its run_agent is refused before
            # the claim body that calls rearm - so a live buffer is its
            # own, never a competitor's.
            return buf
        if live and scheduled and reserved is not None and buf is not reserved:
            # #1441 grill ruling (Q3): the caller stamped a DIFFERENT
            # buffer than the live one -- the live buffer belongs to
            # another run (e.g. a refused fire's stamp that has not
            # settled yet). Do not adopt it. Settle the caller's own
            # stale reservation (if the map still holds it), then arm a
            # fresh buffer below, continuing the sequence.
            if _tape_buffers.get(conv_id) is reserved:
                reserved["running"] = False
                reserved["settled"] = True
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
        # #1420: arming the tape IS the id being claimed again - a new
        # run on a reused rowid must read as running (the snapshot's
        # purged suppression only ever covers the purged run's own
        # unwind window, and ends here).
        _tape_purged.pop(conv_id, None)
        return armed



def purge_conversation_tape(conv_id) -> None:
    """Drop this conversation's catch-up buffer after the conversation row
    was deleted (#1361): the buffer is keyed by conversation id and never
    purged on the delete path, so a reused rowid would resurrect a deleted
    chat's stale events. Locked like every other buffer mutation.

    #1420: settle a LIVE, unsettled buffer before popping it. The delete
    route's cancel is cooperative - between the purge and the run's own
    unwind the live claim set still holds the id, so a bare pop left the
    tape layer unable to answer for the conversation: the snapshot's
    buffer-side running flag (the only one this layer owns) was destroyed
    by the pop while the claim set kept reading `running: True` - a
    phantom running run on a deleted chat, for however long the run's
    current step runs. Retirement (running False + settled True, the
    #1182 shape) makes the drop honest: the tape layer no longer
    contradicts the claim set, whose lifecycle stays owned by the run's
    own finally. The claim set is NOT touched here - it is the run's
    registry, not the tape layer's.

    PR #1437 review round: the retirement alone does not reach the
    PUBLIC snapshot - the pop then leaves `_tape_snapshot_locked` on its
    no-buffer branch, which reads `running` straight off the claim set
    (the phantom the issue describes, still True through the unwind
    window). The purge therefore also tombstones the id in
    `_tape_purged`, and the snapshot suppresses the claim fallback for
    a purged id. `rearm_interactive_tape` clears the tombstone, so the
    suppression covers exactly the purged run's unwind window and never
    a reused rowid's new run.
    The tombstone is bounded by three release events: a snapshot
    read after the run unwinds, a rearm on a reused rowid, and - so
    an unwind with no later snapshot or reuse cannot strand it - the
    purged run's own claim release (_tape_note_claim_released, called
    from the run's finally in loop.py).

    The settle is a no-op in every other shape: a settled buffer is
    already retired, and a buffer with no live run is not running."""
    with _tape_lock:
        buf = _tape_buffers.get(conv_id)
        if buf is not None and buf.get("running") and not buf.get("settled"):
            buf["running"] = False
            buf["settled"] = True
        _tape_buffers.pop(conv_id, None)
        # #1420 (round 2): stamp the generation of the claim this purge
        # interrupts - the gen the unwinding run's release will report
        # (None = unclaimed at purge time; the purge's own idle branch
        # in purge_conversation_state drops the tombstone then).
        from backend.agent.loop import current_run_generation
        _tape_purged[conv_id] = current_run_generation(conv_id)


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
        # PR #1437 review round: the identity check runs BEFORE any entry
        # is created. A late event from a purged run (the delete landed
        # mid-unwind) used to go through `setdefault` first, recreating an
        # empty buffer that nothing would ever remove - one leaked dict
        # per deleted conversation that received a late event.
        buf = _tape_buffers.get(conv_id)
        if expected is not None:
            if buf is not expected:
                # The caller's buffer was REPLACED or POPPED after it
                # stamped (an interactive run rearmed over a scheduled
                # stamp, or the conversation was purged): this event
                # belongs to a tape the caller no longer owns - drop it
                # without touching the map.
                return False
        elif buf is None:
            buf = {"seq": 0, "running": False, "events": []}
            _tape_buffers[conv_id] = buf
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



# ---- sentinels (#1359) ------------------------------------------------------
# A sentinel is a zero-token watch: the tick runs ONLY its script; a non-zero
# exit wakes the target agent through the existing fire path with the
# truncated output as the fire payload. Signal convention (owner ruling
# 2026-12-30): non-zero exit ONLY - stdout on exit zero never signals.
# Build order (owner ruling): the signal handoff rides #1382's fire queue
# when it lands; until then it goes through the agent's own fire path.

SENTINEL_PAYLOAD_CAP = 4000        # signal payload cap (the issue's 4k)
SENTINEL_ERROR_PAUSE_COUNT = 3     # consecutive errors pause the sentinel
SENTINEL_DEFAULT_TIMEOUT = 60
SENTINEL_MAX_TIMEOUT = 900         # tools.MAX_BASH_TIMEOUT ceiling


def _sentinel_is_due(sentinel: dict, now: datetime) -> bool:
    """Due = armed + a stored next_fire_at at or before `now`."""
    if sentinel.get("state") != "armed":
        return False
    nxt = sentinel.get("next_fire_at")
    if not nxt:
        return False
    try:
        return datetime.fromisoformat(nxt) <= now
    except ValueError:
        return False


async def _run_sentinel_script(sentinel: dict) -> dict:
    """Run the sentinel's script in the agent's workspace at BelowNormal
    process priority (owner ruling 2026-12-30). Returns the _run_shell
    result shape {exit_code, output, timed_out, ...}; a spawn failure
    answers exit_code -1 (the error path)."""
    import sys

    from backend.agent import tools as tools_mod

    async def spawn(_cmd: str):
        # BELOW_NORMAL_PRIORITY_CLASS: the watch runs at the bottom of the
        # priority ladder, never ahead of the owner's work. The flag rides
        # the helper's creationflags parameter - a bare creationflags kwarg
        # collided with the helper's own no-window flags (#1359 review).
        flags = 0x4000 if sys.platform == "win32" else None
        return await tools_mod._create_bash_process(
            sentinel["script"],
            tools_mod.workspace_root(sentinel.get("workspace")),
            tools_mod._tool_env(),
            creationflags=flags,
        )

    try:
        return await tools_mod._run_shell(
            spawn,
            sentinel.get("workspace") or "",
            sentinel["script"],
            sentinel.get("timeout_seconds") or SENTINEL_DEFAULT_TIMEOUT,
            None,
        )
    except Exception:  # noqa: BLE001 - a spawn error is an error tick
        log.exception("sentinel %s: script spawn failed", sentinel.get("id"))
        return {"exit_code": -1, "output": "error: spawn failed",
                "timed_out": False, "truncated": False}


async def _fire_sentinel_signal(agent: dict, sentinel: dict,
                                output: str) -> str:
    """Wake the target chat with the script output as the fire payload.

    The wake rides the agent's own fire path (fire_agent, one_shot so the
    agent's schedule never advances for a sentinel wake): the target wakes
    under its own profile, model, and memory, and the busy postpone applies
    unchanged. When #1382's fire queue lands, this handoff swaps to a queue
    append - one drain vocabulary (owner ruling, build order).
    """
    target_conv = sentinel.get("target_conversation_id") or agent.get("conversation_id")
    if not target_conv:
        return
    name = sentinel.get("name") or sentinel.get("id")
    fire_dict = {
        "id": agent["id"],
        "workspace": agent.get("workspace") or "",
        "name": agent["name"],
        # The agent's own task stays in the prompt: a watch fired on an
        # agent configured to diagnose failed CI must arrive WITH the
        # diagnosis instructions, not instead of them (#1359 review).
        "prompt": (
            f"{agent.get('prompt') or ''},\n\n"
            f"[sentinel {name}] signal - the watch script exited non-zero; "
            f"its output is below.\n\n{output}"
        ),
        "schedule_type": agent.get("schedule_type") or "interval",
        "schedule_spec": agent.get("schedule_spec") or "{}",
        "model": agent.get("model") or "",
        "effort": agent.get("effort") or "",
        "subagent_model": agent.get("subagent_model") or "",
        "enabled": agent.get("enabled"),
        # #1342: the spend dial rides the signal fire too - a new agent's
        # first run from a sentinel keeps its configured ceiling.
        "token_ceiling": int(agent.get("token_ceiling") or 0),
        "conversation_id": target_conv,
    }
    try:
        # The verdict answers to the caller: "started" | "busy" | ... -
        # a refused wake stays retryable (the dampening hash is not
        # recorded for a fire that never ran).
        return await fire_agent(fire_dict, one_shot=True)
    except Exception:  # noqa: BLE001 - a failed wake is an error tick
        log.exception("sentinel %s: signal fire failed", sentinel.get("id"))
        return "error"


async def _run_one_sentinel(agent: dict, sentinel: dict) -> None:
    """One sentinel's due tick: script, verdict, and at most one wake."""
    import hashlib

    now = datetime.now()
    sid = sentinel["id"]
    # The script runs in the agent's workspace (a sentinel row stores no
    # workspace of its own - it belongs to the agent).
    scoped = {**sentinel, "workspace": agent.get("workspace") or ""}
    result = await _run_sentinel_script(scoped)
    timed_out = bool(result.get("timed_out"))
    exit_code = result.get("exit_code")
    output = (result.get("output") or "")[:SENTINEL_PAYLOAD_CAP]
    # The slot advances for EVERY outcome - silent, signal, suppressed,
    # and error alike (#1359 review: the tick never advancing it left the
    # slot overdue, re-running the script every tick). The advance is a
    # CAS on the slot this tick read: a concurrent schedule edit that
    # committed mid-run owns a fresh slot and is never overwritten.
    # #1359 review (owed demand): the slot is computed from the COMPLETION
    # time via the clock seam (_now_fn), not the entry stamp - a run
    # time, not the entry stamp - a run longer than its own interval would
    # otherwise land an already-overdue slot and the next tick starts it
    # again immediately.
    expected_slot = sentinel.get("next_fire_at")
    new_slot = compute_next_fire(
        sentinel["schedule_type"], sentinel["schedule_spec"],
        (_now_fn() if _now_fn is not None else datetime.now()),
    ).isoformat(timespec="seconds")
    await _db_update_sentinel_cas(sid, {"next_fire_at": expected_slot}, {
        "next_fire_at": new_slot,
    })
    # The verdict CAS matches the slot as it is NOW: the tick's own
    # advance above landed it (a concurrent edit that beat the advance
    # owns a fresh slot the verdict must not touch either).
    expected_verdict_slot = (await _db_get_sentinel(sid) or {}).get(
        "next_fire_at", expected_slot)
    fields: dict = {
        "last_run_at": now.isoformat(timespec="seconds"),
        "last_output": output,
    }
    if timed_out or (exit_code is not None and int(exit_code) < 0):
        # Timeout kill / spawn error: counted as an error (AC 4/5).
        fields.update(
            last_state="error",
            error_count=int(sentinel.get("error_count") or 0) + 1,
        )
        if fields["error_count"] >= SENTINEL_ERROR_PAUSE_COUNT:
            fields["state"] = "paused"
    else:
        fields["error_count"] = 0
        if int(exit_code or 0) != 0:
            # SIGNAL: non-zero exit only (owner ruling). One wake, unless
            # dampening suppresses an identical consecutive payload.
            fields["last_state"] = "signal"
            suppressed = False
            if sentinel.get("dampening"):
                digest = hashlib.sha256(
                    output.encode("utf-8")).hexdigest()
                if digest == sentinel.get("last_payload_hash"):
                    suppressed = True
                    fields["suppressed_count"] = int(
                        sentinel.get("suppressed_count") or 0) + 1
                else:
                    fields["last_payload_hash"] = digest
            if not suppressed:
                # The wake verdict rides back: a refused fire ("busy")
                # keeps the payload retryable - the dampening hash is
                # recorded only after fire_agent accepts the wake.
                verdict = await _fire_sentinel_signal(
                    agent, sentinel, output)
                if verdict != "started":
                    fields.pop("last_payload_hash", None)
        else:
            # Silence: zero model calls; only the run stamp moves (AC 2).
            # A silent run clears the dampening hash too: the next
            # failure is not "consecutive" with a payload from before
            # the silence (#1359 review).
            fields["last_state"] = "silent"
            fields["last_payload_hash"] = ""
    # The verdict write is CAS-guarded on the script that actually ran:
    # a run finishing after an edit must not stamp its error count,
    # state, or dampening hash onto the NEW definition (#1359 review).
    # A lost CAS (script or row changed mid-run) discards the verdict.
    await _db_update_sentinel_cas(
        sid,
        {"script": scoped["script"], "next_fire_at": expected_verdict_slot},
        fields,
    )


# Strong refs to the in-flight sentinel tasks (same GC hazard as
# _fire_tasks). Keyed by sentinel id: a sentinel already running is
# never dispatched twice (#1359 review).
_sentinel_tasks: dict[str, "asyncio.Task"] = {}

# #1359 review (owed demand): the completion-time clock seam. None = the
# real clock; tests set a controlled clock so a run longer than its interval
# can be exercised deterministically.
_now_fn = None


def _spawn_sentinel(agent: dict, sentinel: dict) -> None:
    """Dispatch one sentinel run as a tracked task (never blocking the
    tick); a sentinel already active is not dispatched twice."""
    sid = sentinel["id"]
    existing = _sentinel_tasks.get(sid)
    if existing is not None and not existing.done():
        return

    async def _run() -> None:
        try:
            await _run_one_sentinel(agent, sentinel)
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("sentinel tick failed %s", sid)

    task = asyncio.create_task(_run())
    _sentinel_tasks[sid] = task

    def _on_done(t: "asyncio.Task", _sid: str = sid) -> None:
        with contextlib.suppress(BaseException):
            t.result()
        if _sentinel_tasks.get(_sid) is t:
            _sentinel_tasks.pop(_sid, None)

    task.add_done_callback(_on_done)


async def drain_sentinels() -> None:
    """Await every in-flight sentinel task (test + shutdown surface)."""
    while _sentinel_tasks:
        await asyncio.gather(*list(_sentinel_tasks.values()),
                             return_exceptions=True)

async def _tick_sentinels(now: datetime):
    """Run every due armed sentinel's script - no model call, no run.

    A signal (non-zero exit) wakes the target agent; the row records the
    verdict. Three consecutive errors pause the sentinel. Dampening (off by
    default): an identical consecutive payload suppresses the wake and
    bumps the counter instead. Each due script is dispatched as a tracked
    task: the tick returns immediately and a slow script never delays the
    scheduler (#1359 review). The slot advances inside the run, so a
    second tick cannot re-dispatch it.
    """
    from backend.db.database import list_agents as _db_list_agents

    for agent in await _db_list_agents():
        # A paused agent's sentinels stay quiet too: the one-shot wake
        # bypasses the enabled gate, and an owner who pauses an agent is
        # pausing its unattended wakes as well (#1359 review).
        if not agent.get("enabled"):
            continue
        for sentinel in await _db_list_sentinels(agent["id"]):
            if not _sentinel_is_due(sentinel, now):
                continue
            _spawn_sentinel(agent, sentinel)


async def roll_sentinels_forward(now: datetime | None = None):
    """#1359 AC 9: a due slot missed while YAAH was closed skips silently
    and rolls forward - the same skip-missed posture as agent slots, and a
    signal that never got captured while closed is gone by design (v1)."""
    now = now or datetime.now()
    for sentinel in await _db_list_sentinels_all():
        nxt = sentinel.get("next_fire_at")
        if not nxt:
            continue
        try:
            overdue = datetime.fromisoformat(nxt) <= now
        except ValueError:
            overdue = True
        if overdue and sentinel.get("state") == "armed":
            await _db_update_sentinel(sentinel["id"], {
                "next_fire_at": compute_next_fire(
                    sentinel["schedule_type"], sentinel["schedule_spec"], now
                ).isoformat(timespec="seconds"),
            })


async def fire_agent(
    agent: dict,
    is_retry: bool = False,
    one_shot: bool = False,
    claim_wait: float = 1.0,
    # #1382: the durable fire-queue row this fire was claimed from. None
    # for an API one-shot or a direct call (the settle has no row to
    # retire). The tick passes its claimed row id; the settle retires it
    # done/failed, and a drained fire's retry parks ON the row.
    fire_row_id: int | None = None,
    # #1382: the drained fire's slot label ("07:00" for a clock slot) -
    # rides the transcript chip so the owner can read which slot ran.
    fire_slot_label: str = "",
    # #1376 review round 4: the post-timeout late-refusal wait (a module
    # constant in production; a test shrinks it). None disables the late
    # wait entirely (fire_agent answers right at the bounded wait).
    late_wait: float | None = LATE_CLAIM_WAIT,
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
    # #1376 review round: the late-busy flag (see the task's launch and
    # _run_and_settle) -- a claim race landing during fire_agent's awaits
    # is recorded here and answered as "busy" below.
    late_busy: list[bool] = [False]
    # #1402: the late conversation-gone flag -- a mid-race deletion of the
    # pinned chat (the settle's conversation_gone refusal) is answered
    # "gone", the honest verdict fire_agent's pre-check already uses.
    late_gone: list[bool] = [False]
    # #1116: the fire path reads only workspace + existence - narrow read.
    conv = await get_conversation_meta(conv_id) if conv_id else None
    if conv is None:
        log.warning("agent %s: conversation is gone; disabling", aid)
        await _patch(aid, enabled=False, last_status="error",
                           last_finished_at=datetime.now().isoformat(timespec="seconds"))
        _retry_state.pop(aid, None)
        # #1427 review round 2: NO sweep here, ever. A fire owns its
        # marker from the set_run_marker stamp BELOW -- before it claims
        # the conversation -- and ownership can continue after the claim
        # releases, so a marker with no live claim can still be owned.
        # An early sweep raced a fire that stamped between the meta read
        # above and this return (the claim check cannot see a fire that
        # has not claimed yet). The owning fire's settle path clears its
        # marker by identity; the boot roll-forward owns truly stale
        # markers, not a later fire's pre-check.
        return "gone"
    if not agent.get("enabled") and not one_shot:
        # Defense in depth: the tick already skips disabled agents, but a
        # run-now on a paused agent must not start (or resurrect a past slot)
        # either. Any stale next_fire_at stays stale until the agent resumes.
        # #1427 review round 2: NO sweep here, ever -- same contract as
        # the gone return above: a fire owns its marker before the claim,
        # and ownership can outlive the claim, so a later fire cannot tell
        # an owned marker from a leak. The owner settles it by identity.
        return "disabled"
    parked = one_shot
    if loop_mod.agent_is_running(conv_id):
        # Postpone instead of losing the run to the per-conversation lock --
        # but a one-shot never touches the schedule at all (#199 contract,
        # #1376): no resurrection, no roll-forward, no bogus busy slot.
        if not parked:
            # #1382: a busy fire is no longer postponed into _retry_state -
            # fire_agent's caller (the due tick) appends the durable queue
            # row instead (drains when the agent goes idle). The slot still
            # moves ~60s out as the safety net for a tick whose enqueue is
            # refused (DB locked): the row is the durability, the slot roll
            # is the fallback so a lost append still re-fires later.
            await _patch(
                aid,
                next_fire_at=(datetime.now() + timedelta(seconds=BUSY_RETRY_SECONDS))
                .isoformat(timespec="seconds"),
            )
        # #1427 review (Major): NO sweep here. The busy pre-check proves a
        # live run owns the conversation, so any marker present belongs to
        # that run or a fire still winding down on it -- the ownership is
        # indistinguishable from a leak at this point, and an unguarded
        # clear loses the busy-edit settlement signal when the claim
        # releases between a PATCH's write and settlement consuming the
        # stash. The marker stays; the owning fire's settle path clears it
        # by identity.
        return "busy"

    now = datetime.now()
    # #1378 review (race round 2): stamp the durable run marker BEFORE the
    # schedule write below, so a PATCH that lands anywhere inside this fire's
    # life can tell "a fire owns this row" from the row itself. The token is
    # a fresh uuid per fire: two fires in the same wall-clock second are
    # still distinguishable (updated_at's second resolution is not).
    marker_token = uuid.uuid4().hex
    set_run_marker(aid, marker_token)
    state = _retry_state.get(aid)
    # #1382 review: a legacy direct retry KEEPS its original schedule
    # slot - the pre-#1382 contract reused state["scheduled_next"] on
    # every retry, so a retry chain never drifted the schedule forward.
    # The live state already carries the original slot; when the state
    # died between retries (settle race or restart) the original slot is
    # unrecoverable and a fresh computation is the only option.
    retry_state = None
    if is_retry and not one_shot and fire_row_id is None and state is not None:
        retry_state = {"attempts": state.get("attempts", 0),
                       "scheduled_next": state.get("scheduled_next")}
    if not is_retry and not one_shot and fire_row_id is None:
        # Direct fire (no queue row - the API path, a test's direct
        # call): park the schedule's next slot in the legacy in-memory
        # state. A QUEUED fire's bookkeeping rides its row instead
        # (#1382: the attempts column + source_id), so it never parks
        # here. A one-shot never parks (#1329).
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
        # A legacy direct retry reuses its ORIGINAL slot (#1382 review);
        # a queued fire's retry slot is owned by its row, not here.
        fire_fields["next_fire_at"] = (
            retry_state["scheduled_next"] if retry_state
            else compute_next_fire(
                agent["schedule_type"], agent["schedule_spec"], now
            ).isoformat(timespec="seconds")
        )
    parked_slot = fire_fields.get("next_fire_at")
    if parked_slot is not None:

        # #1426: the park write is a compare-and-set on the slot this fire's
        # row read saw. A schedule edit (the PATCH handler's idle recompute)
        # committing between that read and this write owns a fresh slot; the
        # WHERE clause makes the fire's stale park a no-op instead of
        # re-timing the row from the OLD schedule. When the park DOES land,
        # the slot's movement away from the handler's entry read is visible
        # to the PATCH handler's post-write recovery -- even for a fire that
        # stamps AND settles inside the handler, a shape the marker check
        # alone cannot see (its stamp returns to None).
        # The caller's dict is a pre-fire row read: a caller that never
        # stored next_fire_at (run-now tests, manual fire_agent calls)
        # carries None, which no stored row matches -- the CAS would drop
        # the park for every row that HAS a slot. Fall back to a fresh
        # row read so the expected value is what the database actually
        # holds; the CAS still loses to any edit that commits in between,
        # which is exactly #1426's window.
        expected_slot = agent.get("next_fire_at")
        if expected_slot is None:
            fresh_row = await get_agent(aid)
            expected_slot = (fresh_row or {}).get("next_fire_at")
        # #1426 review (atomicity): the slot CAS and the run-status write
        # commit in ONE transaction -- as two autocommit writes a crash
        # between them leaves the slot advanced with no status (the missed
        # fire has no durable evidence). A lost CAS still writes the status
        # standalone: the row never stays last_status='running' without a
        # run behind it, and the concurrent edit's slot survives.
        landed = await _db_cas_with_status(
            aid, expected_slot, parked_slot,
            {"last_fired_at": fire_fields["last_fired_at"],
             "last_status": fire_fields["last_status"]},
        )
        if not landed:
            log.info(
                "agent %s fire park aborted: slot moved between read and "
                "write (concurrent schedule edit?)", aid,
            )
    else:
        # #1427 review round 2: the awaits below sit between
        # the stamp and the settle task: a cancellation here
        # must drop this fire's marker by identity before
        # propagating -- no settle task exists yet to run
        # its own clears.
        try:
            await _patch(aid, **fire_fields)
        except BaseException:
            clear_run_marker(aid, marker_token)
            raise
    if state is not None and parked_slot is not None:
        # #1373 review: remember the slot THIS fire parked, so the miss
        # settle can postpone only while the stored slot is still it (a
        # schedule edit that committed during the race must survive).
        state["parked_slot"] = parked_slot

    # Effective prompt (issue #41): the user's prompt verbatim + standing
    # instructions. No auto-prepended context, no template variables.
    try:
        instructions = await list_instructions(aid)
    except BaseException:
        clear_run_marker(aid, marker_token)
        raise
    prompt = agent["prompt"]
    if instructions:
        lines = "\n".join(f"- {i['content']}" for i in instructions)
        prompt = f"{prompt}\n\n# Standing instructions\n\n{lines}"

    # #1376 review round (round 3): fire_agent's return is the run-now
    # endpoint's verdict source, but the settle task's first step AWAITS
    # the database-backed claim (BEGIN IMMEDIATE in
    # _try_begin_run_excluding_remote_lease) -- a real suspension, so a
    # single yield here can resume before the refusal is recorded. Wait
    # for the claim VERDICT instead: run_agent's #1229 claim_verdict event
    # is set exactly when the verdict is final (refused OR claimed). The
    # wait is BOUNDED (claim_wait seconds): on timeout fire_agent answers
    # "started" exactly as before -- a healthy-but-slow claim never turns
    # into a false busy. When the verdict lands, the settle's flag list
    # carries the refusal (busy race or lease refusal) and the caller gets
    # the same honest verdict the pre-check busy path gives (a one-shot
    # answers 202 {ok, busy}, a regular fire 409).
    #
    # #1376 review round 4: a refusal that lands AFTER the wait window
    # (SQLite permits a five-second busy wait inside BEGIN IMMEDIATE,
    # longer than claim_wait) must still be visible to the caller. The
    # bounded wait returning "started" stays correct -- a PENDING claim
    # is not a busy (the run proceeds; the settle owns the row). But when
    # the settle's stream later records a mid-race refusal (busy or
    # claim_refused) after the fire already answered, a second event
    # wakes the caller's waiter with "busy": the run-now endpoint waits
    # on it, so a one-shot answers 202 {ok, busy} instead of a silent
    # {"ok": true}. The settle fires it under the same identity
    # discipline as the tape buffer: only THIS fire's waiter is woken,
    # never a later fire's.
    claim_verdict = asyncio.Event()
    claim_late = asyncio.Event()
    # #1427 review (Major): the stamp-to-task gap. Between set_run_marker
    # above and the settle task below, fire_agent awaits (_patch, the
    # instruction list read). A cancellation landing in THAT window never
    # reaches _run_and_settle -- its #1398 CancelledError handler is not
    # installed yet -- so this fire's marker would leak forever. The task
    # creation itself can also raise (loop closed at shutdown). The sweep
    # is identity-guarded: a newer fire's marker (stamped after ours in
    # the same window) survives.
    try:
        task = asyncio.create_task(
            _run_and_settle(
                aid,
                conv_id,
                prompt,
                conv.get("workspace") or "",
                # #132: qualify a legacy bare id at the fire site too -- the
                # repair pass normally handles old rows at boot, but a boot
                # where providers were unreachable retries NEXT boot; a fire
                # in that window must not drift to ambient active_provider.
                qualify_model_scope(agent.get("model") or ""),
                agent.get("effort") or "",
                one_shot=one_shot,
                # #383: fire through the agent's own sub-agent pin (qualified
                # like model -- same #132 bare-id reasoning as above).
                subagent_model=qualify_model_scope(agent.get("subagent_model") or ""),
                # #1378 review (race round 2): the fire's run marker token.
                run_token=marker_token,
                # #1376 review round: the late-busy flag (see _run_and_settle).
                late_busy=late_busy,
                # #1402: the late conversation-gone flag (see _run_and_settle).
                late_gone=late_gone,
                # #1376 review round (round 3): the claim verdict signal.
                claim_verdict=claim_verdict,
                # #1376 review round 4: the post-timeout refusal signal.
                claim_late=claim_late,
                # #1342: the fire's token ceiling (stored with the fire
                # definition - every fire of the schedule carries it).
                token_ceiling=int(agent.get("token_ceiling") or 0),
                # #1382: the queue row this fire was claimed from (None for
                # an API one-shot / a direct fire_agent call) - the settle
                # retires it done/failed.
                fire_row_id=fire_row_id,
                # #1382: a drained fire's slot label ("07:00") - rides the
                # transcript chip so the owner can read which slot ran.
                fire_slot_label=fire_slot_label,
            )
        )
    except BaseException:
        # The settle task never exists to clear the marker: drop it by
        # identity before propagating.
        clear_run_marker(aid, marker_token)
        raise
    _fire_tasks.add(task)

    # #1427 review round 2: the pre-start cancellation sweep. A
    # cancellation landing BEFORE the settle coroutine's first step never
    # reaches its #1398 CancelledError handler (the handler lives inside
    # the coroutine body), and a settle that already cleared its marker
    # cannot be undone -- the task's done-callback runs exactly once,
    # after the coroutine unwinds (however it ended), and drops this
    # fire's marker by identity: only THIS fire's token pops, a newer
    # fire's marker survives. On the normal settle path the clear is
    # already done and this is a no-op.
    def _on_fire_done(t: "asyncio.Task", _aid: str = aid,
                      _token: str = marker_token) -> None:
        # #1376 bookkeeping: retrieve the outcome (a cancelled task
        # raises here -- swallowed: the settle path already handled it).
        with contextlib.suppress(BaseException):
            t.result()
        clear_run_marker(_aid, _token)
        # #1376 bookkeeping: drop this task from the keep-alive set. The
        # callback runs via call_soon AFTER the task is done; a waiter
        # that polls task.done() can otherwise see the task done while
        # it is still in _fire_tasks (the stale-entry race the
        # _fire_tasks-based tests hit).
        _fire_tasks.discard(t)

    task.add_done_callback(_on_fire_done)
    try:
        await asyncio.wait_for(claim_verdict.wait(), timeout=claim_wait)
    except asyncio.TimeoutError:
        # #1376 review round 4: the claim is still pending -- not a busy
        # ("started" is the honest verdict), but the settle keeps
        # watching: a refusal landing past this window wakes the late
        # signal, and the caller still learns of it (bounded by
        # LATE_CLAIM_WAIT, not by the claim's own SQLite wait).
        if late_wait is not None:
            try:
                await asyncio.wait_for(claim_late.wait(),
                                       timeout=late_wait)
            except asyncio.TimeoutError:
                return "started"
            if late_gone[0]:
                return "gone"
            return "busy" if late_busy[0] else "started"
        return "started"
    if late_gone[0]:
        return "gone"
    if late_busy[0]:
        return "busy"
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


def _signal_late_refusal(
    claim_late: "asyncio.Event | None",
    late_busy: list[bool] | None,
    # #1402: a mid-race conversation-gone refusal wakes the caller's
    # waiter with "gone" instead of "busy" (the honest verdict the
    # pre-check's conversation-gone path already uses).
    late_gone: list[bool] | None = None,
) -> None:
    """#1376 review round 5: wake fire_agent's post-timeout waiter.

    Called AT OBSERVATION TIME, inside the settle's refusal branches --
    never after the settlement writes. The caller's honest verdict
    ("busy") depends on the refusal having happened, not on the row
    settle succeeding: a _patch or CAS that fails (SQLite locked past
    busy_timeout) must still wake the waiter. A set event with no
    waiter is harmless, so firing unconditionally is safe when the
    refusal landed inside the bounded window (fire_agent already
    answered).
    """
    if claim_late is not None:
        claim_late.set()
    if late_gone is not None:
        late_gone[0] = True
    if late_busy is not None:
        late_busy[0] = True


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
    # #1378 review (race round 2): this fire's durable run marker token
    # (fire_agent stamped it). Settlement clears exactly this marker, and
    # the busy-edit stash is consumed ONLY by the settle path that owns it.
    run_token: str | None = None,
    # #1376 review round: fire_agent's late-busy flag (a one-element list,
    # written by reference so the fire's return sees the claim race's
    # refusal and can answer "busy" instead of "started").
    late_busy: list[bool] | None = None,
    # #1402: fire_agent's late conversation-gone flag (a one-element list,
    # written by reference so a mid-race deletion is answered "gone").
    late_gone: list[bool] | None = None,
    # #1376 review round (round 3): fire_agent's claim-verdict signal --
    # forwarded to run_agent's #1229 claim_verdict so the fire's bounded
    # wait wakes exactly when the claim verdict is final (refused or
    # claimed), not merely after one yield.
    claim_verdict: "asyncio.Event | None" = None,
    # #1376 review round 4: fire_agent's post-timeout refusal signal --
    # fired when a mid-race refusal lands AFTER fire_agent's bounded
    # verdict wait already answered, so the caller's waiter still wakes.
    claim_late: "asyncio.Event | None" = None,
    # #1342: the fire's token ceiling (stored with the fire definition;
    # 0 = unset). Applied to the pinned conversation before the run so
    # every fire of that schedule carries it.
    token_ceiling: int = 0,
    # #1382: the queue row this fire was claimed from (None when the fire
    # did not come through the queue - an API one-shot, a direct call).
    fire_row_id: int | None = None,
    # #1382: the drained fire's slot label - rides the transcript chip.
    fire_slot_label: str = "",
):
    """Consume one fire's run to completion, then settle the outcome:
    status recording (the toast source) and global retry scheduling.

    #1139: v1 fires as a fixed profile — autonomous, no questions, fresh
    context every fire, all runs kept. The per-fire knobs (policy, memory,
    retention trim, ask-user) are hardset below and the stored columns are
    dead data; the trim machinery itself stays for v2."""
    from backend.agent.loop import run_agent

    ok, error_text = True, ""
    # #1373: True when the run refused to start because the conversation
    # was already claimed (kind: "busy") -- a missed fire, not a run.
    missed = False
    # #1376 review round: the lease-refusal kind is carried separately --
    # its miss settle keeps the run's ok/error verdict (the lease path's
    # event is fatal=False with no run-level verdict), so only the status
    # vocabulary changes on that path.
    lease_refused = False
    # #1402: the conversation-gone refusal kind is carried separately too.
    # The conversation row was deleted between fire_agent's meta pre-check
    # and the settle's claim (#1361's refusal shape, kind="conversation_gone",
    # fatal=False) -- the run never started, but unlike the busy and lease
    # races there is no slot worth retrying: the agent's pinned chat is
    # gone, and fire_agent's next tick disables the agent anyway.
    conv_gone = False
    # Reserve the fire's buffer without disturbing a concurrent interactive
    # claim. run_agent writes after claiming; only this fire settles it.
    own_buf: dict | None = None
    with _tape_lock:
        from backend.agent.loop import agent_is_running

        _prev = _tape_buffers.get(conv_id)
        if not (agent_is_running(conv_id)
                or (_prev is not None and _prev.get("running")
                    and _prev.get("owner") != "scheduled")):
            # Unclaimed, no live foreign buffer, a settled one, or this
            # fire's own (a retry of the same fire after a
            # cancellation): stamp/refresh it.
            own_buf = {
                "seq": _prev["seq"] if _prev is not None else 0,
                "running": True, "events": [], "owner": "scheduled",
            }
            _tape_buffers[conv_id] = own_buf
    try:
        # #1342: the fire's ceiling applies to the pinned conversation
        # before the run - the dial reads the chat row, so every fire of
        # the schedule carries the definition's ceiling. Best-effort: a
        # failed write disarms the dial for this fire (the run proceeds).
        if token_ceiling and token_ceiling > 0:
            try:
                from backend.db.database import update_conversation as _upd_conv
                await _upd_conv(conv_id, touch_updated_at=False,
                                token_ceiling=int(token_ceiling))
            except Exception:  # noqa: BLE001
                log.warning("fire ceiling apply failed agent=%s", aid)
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
            # #1376 review round (round 3): fire_agent's claim-verdict
            # signal (#1229's mechanism, same-loop: the direct set stays).
            claim_verdict=claim_verdict,
            # #198: tag the persisted effective-prompt row so the UI can
            # collapse it to a chip; content stays the model input verbatim.
            # #1382: a drained fire's chip carries its slot label
            # ("scheduled fire 07:00"), so the transcript shows which
            # queued fire ran.
            user_meta=({
                "agent_prompt": True,
                **({"fire_label": fire_slot_label} if fire_slot_label else {}),
            }),
            scheduled=True,
            # #1441 grill ruling (Q3): the fire's own reserved buffer rides
            # into the claim, so rearm returns THIS object only - a live
            # buffer the fire never stamped (a refused fire's unsettled
            # stamp) is never adopted as the fire's tape.
            tape_reserved=own_buf,
        ):
            # The generator owns recording and fan-out. The scheduler
            # only observes fatal errors to decide whether to retry.
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "error" and event.get("fatal", True):
                ok, error_text = False, str(event.get("message", "run failed"))
            elif event.get("kind") == "busy":
                # #1373: the claim race -- an interactive turn claimed the
                # conversation during fire_agent's awaits, so this fire
                # never started. The refusal is fatal=False (PR #265: no
                # false toast), but it must NOT settle as success either.
                missed = True
                # #1376 review round: carry the late refusal back to
                # fire_agent's caller (the run-now endpoint's verdict) --
                # written through fire_agent's list so its return sees it.
                if late_busy is not None:
                    late_busy[0] = True
                # #1376 review round 5: signal the caller's late waiter
                # HERE, at observation time -- not after the settlement
                # writes. A settle whose _patch/CAS fails (SQLite locked
                # past busy_timeout) must still wake the waiter: the
                # refusal already happened, and the caller's honest
                # verdict does not depend on the row write succeeding.
                # #1402: late_gone deliberately NOT passed -- a busy race
                # is not a deletion; the caller answers "busy".
                _signal_late_refusal(claim_late, late_busy)
            elif event.get("kind") == "claim_refused":
                # #1376 review round: the remote-edit lease refused the
                # claim mid-race (run_agent yields kind=claim_refused,
                # fatal=False). Same discipline as the busy race: the run
                # never started, so it must not settle as success.
                # Round 3: carried to fire_agent's caller like the busy
                # race -- the caller's honest verdict is "busy" for both
                # refusal kinds (the row keeps its lease_missed vocabulary).
                missed = True
                lease_refused = True
                if late_busy is not None:
                    late_busy[0] = True
                # Round 5: signal at observation time (see the busy branch).
                # #1402: late_gone deliberately NOT passed -- a lease
                # refusal is not a deletion; the caller answers "busy".
                _signal_late_refusal(claim_late, late_busy)
            elif event.get("kind") == "conversation_gone":
                # #1402: the conversation was deleted between fire_agent's
                # meta pre-check and the settle's claim (#1361's refusal
                # shape). Same discipline as the other refusals: the run
                # never started, so it must not settle as success. Carried
                # to fire_agent's caller like the busy race -- a late
                # deletion is answered "gone", the honest verdict the
                # pre-check's conversation-gone path already uses.
                missed = True
                conv_gone = True
                # Signal at observation time (see the busy branch) -- the
                # gone flag rides the call and late_busy stays None, so
                # the caller's waiter wakes with "gone", not "busy".
                _signal_late_refusal(claim_late, None, late_gone)
    except asyncio.CancelledError:
        # #1398: a cooperatively cancelled fire (pause or delete landing
        # mid-run) never reaches ANY settlement path below - every
        # clear_run_marker call sits after this re-raise. Drop this fire's
        # marker HERE, by identity, before unwinding: a leaked marker
        # outlives the cancelled run forever, and on a pause (the row
        # survives) it permanently disables the PATCH handler's idle
        # guards (`marker_now is None` gates at main.py's schedule
        # recompute and idle retry-state clear). The identity guard keeps
        # a newer fire's marker - only THIS fire's token pops.
        if run_token is not None:
            clear_run_marker(aid, run_token)
        raise
    except Exception as exc:  # noqa: BLE001 — a failed fire must not kill the scheduler
        ok, error_text = False, str(exc)
    finally:
        # Round 11: settle only the buffer THIS fire stamped - a refused
        # fire must never clear the running flag of the run that won the
        # conversation's claim.
        if own_buf is not None:
            with _tape_lock:
                # Settle only the buffer THIS fire stamped, and only while
                # it is STILL the conversation's buffer (object identity) -
                # a buffer replaced after the stamp belongs to a later run
                # and must not settle.
                if _tape_buffers.get(conv_id) is own_buf:
                    buf = own_buf
                    buf["running"] = False
                    # Retire the fire's buffer like a settled
                    # interactive one: the events stay readable for
                    # catch-up, but the buffer is no longer a live
                    # writer (#1182 review round 4).
                    buf["settled"] = True

    if missed:
        # #1373: the fire never ran -- an interactive turn won the claim
        # race during fire_agent's awaits. Settle it as a MISSED fire, not
        # a success: no 'ok' stamp, no retry-state pop, no retry-budget
        # consumption, and the slot is postponed (the same BUSY_RETRY_SECONDS
        # vocabulary fire_agent's pre-check busy uses) so the next tick
        # retries instead of the cycle being silently skipped. A one-shot
        # never touches the schedule (#199), so its postpone is skipped.
        # #1382: a queued fire that missed mid-race goes back to PENDING on
        # its own row below - the queue row IS the retry, and no slot
        # postpone rides the agents row for it. The legacy direct path
        # (no queue row) keeps the old conditional postpone.
        # #1402 review (round 2): the WHOLE miss settlement sits in one
        # try/finally with the marker clear in the finally -- not just the
        # status write. The row read (get_agent) and the postpone CAS run
        # before the settle write, so an exception from EITHER of those
        # (SQLite locked past busy_timeout, a corrupt row read) previously
        # escaped and leaked THIS fire's token, permanently freezing the
        # PATCH handler's idle guards (`marker_now is None`) on a row
        # whose fire has already exited. The late signal already moved UP
        # to the refusal branches, so it never rides on these writes
        # anyway.
        try:

            miss_fields = {
                "last_finished_at": datetime.now().isoformat(timespec="seconds"),
                # #1376 review round: the lease-refusal variant settles with
                # its own vocabulary so a lease refusal is distinguishable
                # from an interactive busy race in the row and the log.
                # #1402: the conversation-gone variant carries its own too --
                # a deleted chat is a third miss shape, not a retryable race.
                "last_status": ("gone_missed" if conv_gone
                                else "lease_missed" if lease_refused
                                else "busy_missed"),
            }
            row = await get_agent(aid)
            state = _retry_state.get(aid)
            parked_slot = (state or {}).get("parked_slot")
            stored = (row or {}).get("next_fire_at")
            # #1382: a queued fire that missed mid-race goes back to PENDING
            # on its own row - the drain re-claims it when the agent is
            # idle again. That IS the retry: no slot postpone rides the
            # agents row (the fire's own slot already advanced at fire
            # time, and the miss's retry lives in the queue row now).
            if fire_row_id is not None and not conv_gone:
                await _db_settle_fire(fire_row_id, "pending")
            elif (not one_shot and not conv_gone and parked_slot
                  and stored == parked_slot):
                # No queue row (the legacy direct path): keep the old
                # conditional postpone so the next tick retries instead
                # of the cycle being silently skipped.
                await _db_cas_next_fire(
                    aid, parked_slot,
                    (datetime.now() + timedelta(seconds=BUSY_RETRY_SECONDS)
                     ).isoformat(timespec="seconds"),
                )
            log.info(
                "agent %s fire missed (%s); %s",
                aid,
                ("conversation deleted mid-race (conversation_gone)" if conv_gone
                 else "remote edit lease held (claim_refused mid-race)"
                 if lease_refused else "conversation claimed mid-race"),
                "queue row re-pending (#1382)" if fire_row_id is not None
                else "slot not postponed" if conv_gone or one_shot
                else f"postponed {BUSY_RETRY_SECONDS}s",
            )
            # Status + finish-time settle unconditionally; the slot only moves
            # through the CAS above, so an edit that commits in between wins.
            # #1402 review: the settlement writes sit in try/finally with the
            # marker clear in the finally -- a _patch that raises (SQLite
            # locked past busy_timeout) must still release THIS fire's token
            # by identity: a leaked marker permanently freezes the PATCH
            # handler's idle guards (`marker_now is None`) on a row whose fire
            # has already exited. The late signal already moved UP to the
            # refusal branches, so it never rides on these writes anyway.
            await _patch(aid, **miss_fields)
            # #1402 review: resolve or retire the busy-edit stash a
            # schedule PATCH delegated to this fire. The row's schedule
            # columns hold the EDITED schedule (the PATCH committed the
            # definition and left the recompute to the marker-owning
            # fire), so a stale edit must be applied through
            # _ensure_future_slot's CAS-guarded roll instead of dropped:
            # otherwise the agent list shows the old next-fire time beside
            # the newly saved schedule, and automatic disable can wait
            # for that old slot. A gone miss retires the slot's future
            # (the disable path owns the row), but the edited schedule is
            # still the stored one -- consuming the stash keeps the row
            # self-consistent. Non-gone misses keep their postpone CAS
            # above; _ensure_future_slot only rolls when overdue or the
            # stored schedule is stale-edit shaped, so the two writes
            # cannot fight (the CAS keeps whichever landed first).
            if conv_gone:
                await _ensure_future_slot(aid, run_token)

        finally:
            # #1378 review (race round 2): a missed fire never ran, so its
            # row marker (if this fire stamped one) is dropped by identity
            # -- a newer fire's marker must survive.
            clear_run_marker(aid, run_token)
        return

    if one_shot:
        # #199: a one-shot's outcome never touches the schedule — no retry
        # slot, no roll-forward — the paused agent's parked next_fire_at
        # stays exactly as it was. Only the run bookkeeping settles.
        # #1378 review (race round 2): the fire's marker still settles.
        clear_run_marker(aid, run_token)
        # #1329: and no retry-state pop either — the state here (if any)
        # belongs to an in-flight regular fire's backoff, parked by ITS
        # fire; the regular settle path (and clear_retry_state) owns it.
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
        # #1382: a queued one-shot retires with its run - ok -> done,
        # failed -> failed (visible, never silent).
        if fire_row_id is not None:
            await _db_settle_fire(fire_row_id, "done" if ok else "failed")
        return

    if not ok:
        log.warning("scheduled agent %s fire failed: %s", aid, error_text)
        retry_count, backoff = get_retry_settings()
        # #1382: a queued fire's retry budget rides the row's attempts
        # column (durable: a restart keeps the chain, unlike the old
        # in-memory _retry_state); a direct fire keeps the legacy state.
        if fire_row_id is not None:
            attempts = await _db_bump_fire_attempts(fire_row_id)
        else:
            state = _retry_state.get(aid)
            attempts = (state or {}).get("attempts", 0) + 1
        if (fire_row_id is not None or state is not None) and attempts <= retry_count:
            if fire_row_id is None:
                state["attempts"] = attempts
            # #1382: the queued fire's retry re-claims ITS OWN row after
            # the backoff - the row stays 'pending', and the agents
            # row's next_fire_at parks the retry (the durable park the
            # boot roll-forward reads), so the retry never rides a clock
            # slot.
            retry_at = (datetime.now() + timedelta(minutes=backoff)).isoformat(
                timespec="seconds"
            )
            if fire_row_id is not None:
                await _db_settle_fire(fire_row_id, "pending")
            # Rate-limit fires (429 / quota exhausted) are transient provider
            # outages, not agent failures: record them as 'error_quiet' — the
            # toast watcher only fires on exact 'error' — so one outage
            # doesn't spam the user with a toast per retry fire. The final
            # failure after retries are exhausted still settles 'error'.
            #
            # #1408 (owner ruling: shape 2): a failed fire whose budget is
            # NOT spent is never the "retries exhausted" settle either. A
            # pause/resume cycle mid-backoff deliberately resets the chain
            # (#1329's "Clear on EVERY pause" ruling stands), so the first
            # post-resume failure parks attempts=1 with retries still to
            # come — settling 'error' there would misreport a restarted
            # chain as an exhausted one. Every non-final failure (rate
            # limit or not) settles 'error_quiet'; only the exhausted
            # settle below reads 'error'.
            status = "error_quiet"
            # #1408 review: the quiet settle removed the loud 'error' trace,
            # so the parked retry itself must be durable: if the backend
            # stays down past retry_at, startup recovery would otherwise
            # roll the overdue slot forward with no failure notification.
            # The row carries the park's metadata while the retry is parked
            # (NULL = no retry parked); the boot roll-forward reads it.
            await _patch(
                aid,
                next_fire_at=retry_at,
                last_finished_at=datetime.now().isoformat(timespec="seconds"),
                last_status=status,
                retry_meta=json.dumps({
                    "attempts": attempts,
                    "scheduled_next": None if fire_row_id is not None
                    else (state or {}).get("scheduled_next"),
                    "retry_at": retry_at,
                }),
            )
            # #1378 review (race round 2): the fire's run settles even on
            # the retry-park path -- the marker must not outlive the run
            # (a stale marker would freeze the PATCH handler's idle
            # cleanup against a row whose fire is over).
            clear_run_marker(aid, run_token)
            return
    # Success, or retries exhausted: the parked slot becomes the schedule.
    _retry_state.pop(aid, None)
    # #1378 review (race round 2): settlement applies the busy-edit stash
    # (consumed here, by the fire that owns the row's marker) and then
    # drops the marker by identity -- the CAS keeps a newer fire's marker.
    await _ensure_future_slot(aid, run_token)
    clear_run_marker(aid, run_token)
    now_iso = datetime.now().isoformat(timespec="seconds")
    status = "ok" if ok else "error"
    log.info(
        "agent %s settled %s (source: %s)", aid, status,
        _settle_source(ok, error_text),
    )
    # #1408 review: a success or an exhausted settle ends the parked
    # retry - the durable metadata goes with it (NULL = no retry parked).
    await _patch(aid, last_finished_at=now_iso, last_status=status,
                 retry_meta=None)
    # #1382: a queued fire retires with its settle - ok -> done, the
    # exhausted failure -> failed (visible; #1375 owns the render).
    if fire_row_id is not None:
        await _db_settle_fire(fire_row_id, "done" if ok else "failed")
    # #1354 AC3: a fire that settled error (retries exhausted) is a
    # surprise moment - one incident line with the agent id and the settle
    # status. The line carries metadata only (never the error payload);
    # the workspace comes from the pinned conversation, best-effort.
    if not ok:
        # #1444 review: use the workspace THIS fire ran with - the
        # _run_and_settle argument - not a best-effort conversation
        # lookup that can fail and fall back to the home workspace,
        # writing the incident to the wrong log (or home).
        # #1445: async twin - the append runs on the bounded
        # background writer, never on this coroutine's event loop.
        await incidents_mod.log_incident_async(
            workspace or None, f"agent-{aid}",
            incidents_mod.EVENT_FIRE_FAILED,
            f"scheduler fire failed and settled {status} "
            f"(agent {aid}, conv {conv_id})",
        )
    # #1139: no retention trim for scheduled agents — every run stays.
    # #1334 review (CodeRabbit): the run-end watch check lives ONLY at
    # the run's claim-release point (run_agent's finally, outside the
    # Stop-hold guard) — which covers this fire's run too. A SECOND
    # check here was a run-mixing hazard: settlement awaits
    # _ensure_future_slot and _patch first, so a LATER fire that starts
    # inside those awaits (with a fresh watch subscribed to it) could
    # have THIS fire's settle claim and fire the later fire's watch
    # with the wrong end state. Cooperative stops are covered as well:
    # a stopped fire releases its claim and fires with 'cancelled', not
    # 'done' (stopped leaves ok=True).


async def _ensure_future_slot(aid: str, run_token: str | None = None,
                              _now: datetime | None = None):
    """Roll a run's slot forward if it lands in the past at settle time.

    While a run is in flight, every due tick busy-postpones next_fire_at to
    ~60s ahead; a run that outlives its schedule (or a stop) leaves that
    slot in the past, and without this roll the next tick would immediately
    re-fire the run the user just stopped. Missed slots collapse into the
    single next future slot — there is deliberately no backlog.

    #1378 review: a schedule edit that landed mid-run (recorded in
    _busy_schedule_edits) also applies here even when the retained slot is
    still in the future — that slot belongs to the OLD schedule, and
    keeping it would fire one run outside the edited one. The recompute
    keys off the stored schedule, so a genuine busy postpone (no stash
    entry) still rolls only when overdue."""
    row = await get_agent(aid)
    if row is None:
        return
    # #1378 review (race round 2): the stash belongs to the fire that owns
    # the row's marker (the in-memory run-marker table). A settle from a
    # fire that does NOT own it (the claim was released and a newer fire
    # started before this settle ran) must not consume or apply the stash --
    # it is the newer fire's to carry. An idle caller (run_token None) still
    # consumes it: that is the resume/repair path.
    marker = run_marker(aid)
    if marker is not None and run_token != marker:
        return
    edited = _busy_schedule_edits.pop(aid, None)
    stype = row.get("schedule_type") or "interval"
    spec_str = row.get("schedule_spec") or "{}"
    nxt = row.get("next_fire_at")
    now = _now or datetime.now()
    try:
        overdue = not nxt or datetime.fromisoformat(nxt) <= now
    except (TypeError, ValueError):
        overdue = True
    stale_edit = bool(
        edited and edited[0] == stype and edited[1] == spec_str
    )
    if not (overdue or stale_edit):
        return
    new_slot = compute_next_fire(
        stype, spec_str, now
    ).isoformat(timespec="seconds")
    # #1378 review (race round): the roll goes through a compare-and-set on
    # the slot this read saw. A schedule edit committing between the read
    # and the write owns a fresh slot; the WHERE clause makes the stale
    # write a no-op instead of re-timing the row from the OLD schedule.
    if nxt is None:
        await _patch(aid, next_fire_at=new_slot)
    else:
        landed = await _db_cas_next_fire(aid, nxt, new_slot)
        if not landed:
            log.info(
                "agent %s settle roll aborted: slot moved between read and "
                "write (concurrent schedule edit?)", aid,
            )


def cancel_agent_run(conversation_id: int):
    """Ask the in-flight run in this conversation to stop after its current
    step. Scheduler-side wrapper so callers (API layer) don't reach into the
    loop module directly."""
    from backend.agent import loop as loop_mod

    loop_mod.cancel_agent(conversation_id)


def record_busy_schedule_edit(agent_id: str, stype: str, spec_str: str):
    """Record a schedule edit that landed while the agent's chat was
    mid-run (#1378 review). Settlement (_ensure_future_slot) consumes it:
    the busy postpone's next_fire_at belongs to the OLD schedule, and the
    overdue-only roll would otherwise keep a future slot from it -- one
    extra run outside the edited schedule."""
    _busy_schedule_edits[agent_id] = (stype, spec_str)


def clear_busy_schedule_edit(agent_id: str):
    """Drop a pending busy-schedule edit -- the idle PATCH path recomputes
    next_fire_at directly, so nothing may carry over to settlement."""
    _busy_schedule_edits.pop(agent_id, None)


def clear_retry_state(agent_id: str):
    """Drop pending retry bookkeeping for an agent — used when it is paused
    or deleted, so a scheduled retry can't resurrect it. Also drops any
    pending busy-schedule edit (#1378 review): pause/delete/cancel all
    funnel through here, so a stashed edit can never outlive its run.

    # #1378 review (race round 2): the durable run marker is NOT touched
    # here. It belongs to a live fire's settlement (the CAS clear in
    # _run_and_settle), and clearing it from an idle-context caller could
    # strand a marker whose fire has not settled yet — which is exactly
    # the state that lets a busy edit be consumed by the wrong path."""
    _retry_state.pop(agent_id, None)
    _busy_schedule_edits.pop(agent_id, None)


async def clear_retry_state_durable(agent_id: str):
    """#1408 review: async twin that ALSO drops the row's durable parked-retry
    metadata (retry_meta). Pause/delete/cancel must clear it too: a paused
    agent's parked retry is deliberately dropped (#1329's Clear on EVERY
    pause), so the durable record must not survive to notify a retry that
    was never going to run. Callers on the event loop use this; the sync
    clear_retry_state keeps the in-memory tables only."""
    _retry_state.pop(agent_id, None)
    _busy_schedule_edits.pop(agent_id, None)
    await _patch(agent_id, retry_meta=None)


async def _tick():
    """Fire every due enabled agent, then drain the fire queue (#1382) —
    each as its own task, so agents run in parallel with each other and
    with the user's active turn."""
    now = datetime.now()
    # #1382 review: a slot that already has a queue row must NEVER
    # direct-fire from the due tick - the drain owns it. Without this
    # skip a busy fire's ~60s postponement comes due while its row still
    # waits, and the slot executes twice (once direct, once drained).
    # Any pending row blocks the due tick: the drain owns the agent's
    # queued work (a busy-slot row AND a retry chain's row alike). The
    # tick direct-fires only agents with no queued work - a row that
    # races a direct fire would execute the slot twice.
    queued_agents: set[str] = {
        row["agent_id"] for row in await _db_list_pending_fires()
    }
    for agent in await list_agents():
        if agent["id"] in queued_agents:
            continue
        if not _is_due(agent, now):
            continue
        try:
            outcome = await fire_agent(
                agent, is_retry=agent["id"] in _retry_state)
            if outcome == "busy":
                # #1382: the fire is not lost — one durable queue row is
                # appended (the UNIQUE source_id dedupes a double tick);
                # the drain runs it when the agent goes idle. The slot's
                # ~60s postpone inside fire_agent stays only as the safety
                # net for a refused enqueue.
                await _enqueue_slot_fire(agent, now)
        except Exception:  # noqa: BLE001 — keep the tick alive
            log.exception("failed to fire agent %s", agent.get("id"))
    try:
        await _drain_fire_queue()
    except Exception:  # noqa: BLE001 — keep the tick alive
        log.exception("fire queue drain failed")
    # #1359: the sentinel branch rides the same tick - a watch script
    # runs, and only a non-zero exit wakes anyone. The scripts run as
    # tracked tasks OUTSIDE the tick's completion path: a 900-second
    # watch must never delay the next agent fire (#1359 review).
    await _tick_sentinels(now)


async def _enqueue_slot_fire(agent: dict, now: datetime) -> None:
    """Append the durable queue row for one due (clock-slot) fire.

    source_id is "scheduled:{agent_id}:{slot_ts}" with slot_ts the row's
    stored slot (second resolution): two ticks inside the same second
    build the SAME source_id and the UNIQUE constraint keeps one row
    (#1382 AC 3). A caller with no stored slot falls back to its own now."""
    slot_ts = agent.get("next_fire_at") or now.isoformat(timespec="seconds")
    try:
        row = await _db_enqueue_fire(
            agent["id"], "scheduled", f"scheduled:{agent['id']}:{slot_ts}",
            slot_ts,
        )
    except Exception:  # noqa: BLE001 — the slot postpone is the fallback
        log.exception("fire queue append failed (agent %s)", agent.get("id"))
        return
    if row is None:
        log.debug("agent %s slot fire already queued (%s)",
                  agent.get("id"), slot_ts)
    # The append succeeded: the queue row owns this slot, so the schedule
    # advances to the NEXT recurring fire here. Without this the agent's
    # ~60s busy postponement stays due and the tick would direct-fire the
    # same slot again while the row still waits (two executions of one
    # fire).
    # #1382 review round 3 (owed demand, thread PRRT_kwDOUUYFh87LDdAO):
    # the slot CAS must guard the SCHEDULE too, not only the slot. The
    # busy verdict crossed awaits (the enqueue above) before the row was
    # re-read, so a concurrent schedule EDIT can commit in that window:
    # the re-read then sees the EDITED schedule and the slot, and a
    # slot-only CAS matches it and replaces it with `nxt` - a slot
    # computed from the caller's OLD snapshot. cas_next_fire_if compares
    # the observed slot AND schedule (type + spec): an edit that lands
    # before the write makes the CAS a no-op and the edited schedule keeps
    # its own slot; the busy postponement - which changes no schedule
    # field - is still replaced with the next recurring slot. A lost CAS
    # still leaves the queue row durable.
    try:
        fresh = await get_agent(agent["id"])
        fresh = fresh or {}
        expected_slot = fresh.get("next_fire_at") or agent.get("next_fire_at")
        exp_stype = fresh.get("schedule_type") or agent.get("schedule_type")
        exp_spec = fresh.get("schedule_spec") or agent.get("schedule_spec")
        # #1382 review round 4 (owed demand, thread ...MUT43w): compute
        # the advance against FRESH wall-clock time, not the tick's frozen
        # `now` - an edit that committed inside the tick's awaits can set
        # a daily slot already past the tick's stale `now`; computing from
        # the stale clock would roll the slot back onto that past time.
        nxt = compute_next_fire(
            exp_stype, exp_spec, datetime.now()
        ).isoformat(timespec="seconds")
        await _db_cas_next_fire_if(
            agent["id"], expected_slot, exp_stype, exp_spec, nxt
        )
    except Exception:  # noqa: BLE001 - the row is durable; the slot roll
        log.exception("slot advance failed after queue append (agent %s)",
                      agent.get("id"))


async def _supersede_backlog(agent_id: str, keep_id: int) -> None:
    """#1382 backlog rule (v1): the newest pending fire drains; older
    pending rows for the same agent settle 'superseded', each leaving one
    labeled transcript row. Never run all three."""
    from backend.db.database import add_message

    # #1382 review: supersede only rows OLDER than the selected fire.
    # keep_id came from an earlier snapshot; a manual request can append
    # a NEWER row during the awaited calls below - that row must stay
    # pending for the next drain, never be superseded by the older fire
    # that is running.
    pending = [r for r in await _db_list_pending_fires(agent_id)
               if r["id"] < keep_id]
    if not pending:
        return
    for row in pending:
        if not await _db_settle_fire(row["id"], "superseded"):
            continue
        conv_id = (await get_agent(agent_id) or {}).get("conversation_id")
        if not conv_id:
            continue
        try:
            await add_message(
                conv_id, "user",
                f"superseded by fire #{keep_id} (#1382)",
                meta={"fire_superseded": {
                    "source": row["source"],
                    "slot_ts": row["slot_ts"],
                }},
            )
        except Exception:  # noqa: BLE001 — a lost chip never blocks the drain
            # #1382 review: the supersede itself is committed, so a failed
            # chip write is retried once inline; a second failure is logged
            # with the row id (the row stays recoverable evidence - the
            # superseded row's meta names its source and slot).
            log.exception("supersede chip failed (fire row %s)", row["id"])
            try:
                await add_message(
                    conv_id, "user",
                    f"superseded by fire #{keep_id} (#1382)",
                    meta={"fire_superseded": {
                        "source": row["source"],
                        "slot_ts": row["slot_ts"],
                    }},
                )
            except Exception:  # noqa: BLE001
                log.exception(
                    "supersede chip retry failed (fire row %s) - the "
                    "superseded queue row remains the durable record",
                    row["id"],
                )


async def _handle_drain_startup_failure(
    agent: dict, keep: dict, agent_id: str,
) -> None:
    """#1382 review: fire_agent raised before the settle task existed (the
    row is already 'running'). Restore the row to pending while the retry
    budget lasts, or settle 'failed' with the terminal bookkeeping the
    normal settle path uses (agent status + incident line) - the failure
    must never be log-only.

    #1382 review round 2: also covers a raise from the protected backlog
    supersede - same shape (the row is claimed, no task exists), same
    re-pend-then-fail contract."""
    try:
        attempts = await _db_bump_fire_attempts(keep["id"])
    except Exception:  # noqa: BLE001 - keep the tick alive
        log.exception("drain startup failure: attempts bump failed (row %s)",
                      keep["id"])
        return
    retry_count, _ = get_retry_settings()
    if attempts <= retry_count:
        await _db_settle_fire(keep["id"], "pending")
        log.warning(
            "agent %s drained fire raised at startup; row %s re-pended "
            "(attempt %s/%s)", agent_id, keep["id"], attempts, retry_count,
        )
        return
    await _db_settle_fire(keep["id"], "failed")
    log.error(
        "agent %s queued fire settled failed after %s attempts "
        "(drain never started the run)", agent_id, attempts,
    )
    await _fail_bookkeeping(agent, agent_id, keep,
                            "queued fire never started (startup failure)")


async def _fail_bookkeeping(agent: dict, agent_id: str, keep: dict,
                            reason: str) -> None:
    """#1382 review: the terminal failure bookkeeping a drained-fire
    failure owes the same as the normal exhausted settle: the agent's
    status goes 'error' (the toast watcher reads it) and one incident
    line records the failure. Never raises into the tick."""
    try:
        await _patch(
            agent_id,
            last_status="error",
            last_finished_at=datetime.now().isoformat(timespec="seconds"),
            retry_meta=None,
        )
    except Exception:  # noqa: BLE001 - best effort
        log.exception("drain failure bookkeeping: status patch failed (%s)",
                      agent_id)
    try:
        await incidents_mod.log_incident_async(
            agent.get("workspace"), f"agent-{agent_id}",
            incidents_mod.EVENT_FIRE_FAILED,
            f"{reason} (agent {agent_id}, queue row {keep['id']})",
        )
    except Exception:  # noqa: BLE001 - best effort
        log.exception("drain failure bookkeeping: incident failed (%s)",
                      agent_id)


async def _drain_fire_queue() -> None:
    """Run pending fire-queue rows whose agent is idle (#1382).

    One row per agent per pass: the newest pending wins and the older ones
    settle 'superseded'. A busy agent's rows wait for the next tick (the
    queue replaces the busy-postpone and the 409 entirely); a drain error
    leaves the row pending with its attempts bumped (the cap settles it
    'failed'). The claim is the race guard: the conditional UPDATE lets
    only one tick win a row."""
    from backend.agent.loop import agent_is_running

    now = datetime.now()
    by_agent: dict[str, list[dict]] = {}
    for row in await _db_list_pending_fires():
        by_agent.setdefault(row["agent_id"], []).append(row)
    for agent_id, rows in by_agent.items():
        agent = await get_agent(agent_id)
        if agent is None:  # deleted between the read and now
            continue
        # #1382 review round 5 (owed demand, thread PRRT_kwDOUUYFh87LDdAU):
        # a PAUSED agent's SCHEDULED rows are never CLAIMED and never
        # refused - they stay pending and drain after a resume. fire_agent
        # answers "disabled" for every non-one-shot row, so claiming would
        # burn the retry budget on a refusal and settle the fire 'failed' -
        # the pause would silently destroy queued work (#1382: "Disable the
        # agent and its pending rows die with it" - die, not
        # fail-then-vanish). A queued ONE-SHOT is the exception: the API's
        # paused one-shot path answers 202 {queued} with the run promised,
        # and fire_agent's one_shot posture carries the contract - the run
        # starts while the agent STAYS paused, without resuming it or
        # touching next_fire_at. The one-shot is claimed here (after the
        # busy gate, so an in-flight chat still waits); scheduled rows keep
        # waiting for the resume.
        one_shot_row = _db_fire_row_one_shot(rows[-1])
        if not agent.get("enabled") and not one_shot_row:
            continue
        conv_id = agent.get("conversation_id")
        if not conv_id or agent_is_running(conv_id) or run_marker(agent_id):
            continue  # busy: the newest pending waits for the next tick
        # #1382 review: a RETRY row honors its durable retry deadline. A
        # failed run re-pends its row and parks the retry on the agent's
        # next_fire_at with retry_meta carrying retry_at - without this
        # check the next tick re-claims the row immediately and the
        # configured backoff never applies. The gate is scoped to a row
        # that IS the parked retry (its meta names this row's agent park):
        # a first-time row (attempts 0) is never gated, and a retry whose
        # deadline passed (or whose meta belongs to another park) drains.
        if rows[-1]["attempts"] > 0 and agent.get("retry_meta"):
            try:
                meta = json.loads(agent["retry_meta"])
                retry_at = meta.get("retry_at")
                parked_at = datetime.fromisoformat(retry_at) if retry_at else None
                # The gate covers a park whose deadline has NOT passed
                # yet: the row waits for its retry deadline instead of
                # being re-claimed instantly (the configured backoff would
                # never apply otherwise). The chain's retry is fired by
                # the tick's due path when the park comes due (the park
                # IS the agent's next_fire_at), so the drain never races
                # it - the drain only serves rows whose agent has no
                # parked retry of its own.
                if parked_at is not None and parked_at > now:
                    continue  # retry parked ahead: the tick owns the cadence
            except (TypeError, ValueError):
                pass
        keep = rows[-1]
        # #1382 review round 3 (owed demand, thread PRRT_kwDOUUYFh87LDdAe):
        # the attempt cap is decided at CLAIM time, on the row the
        # database really holds. A boot crash between recover_running_fires
        # (which charges the row) and startup_roll_forward's settle loop
        # used to leave a charged pending row that every later drain
        # claimed blind - the fire could run past its retry budget. The
        # fresh read here re-checks the cap on every drain, so a
        # crash-leftover row over the cap settles 'failed' visibly instead
        # of running. The re-pend paths keep the row pending ONLY while
        # attempts <= retry_count, so this check never strands a live
        # retry chain. The cap check stays INSIDE the pending re-read:
        # another tick claiming the row first makes the re-read raise
        # IndexError (or return another agent's row - both mean the claim
        # lost or the data moved), and the outer tick handler keeps the
        # loop alive; the claim itself remains the race guard.
        retry_count, _ = get_retry_settings()
        fresh_rows = await _db_list_pending_fires(agent_id)
        fresh_keep = fresh_rows[-1] if fresh_rows else keep
        if int(fresh_keep["attempts"]) > retry_count:
            await _db_settle_fire(fresh_keep["id"], "failed")
            log.error(
                "queue row %s settled failed at claim: attempt %s/%s exceeds "
                "the retry budget (#1382)", fresh_keep["id"],
                fresh_keep["attempts"], retry_count,
            )
            await _fail_bookkeeping(agent, agent_id, fresh_keep,
                                    "queued fire over the retry budget at claim")
            continue
        # #1382 review round 5 (owed demand): the budget rides the CLAIM
        # itself. The old shape decided the cap on fresh_keep (the newest
        # pending at re-read) but claimed keep (the newest at the FIRST
        # snapshot) - a fire queued between the two reads shifted the
        # newest, so an over-budget keep could be claimed blind while the
        # fresh read gated the NEW row. claim_pending_fire re-selects the
        # agent's newest pending row and flips it with attempts <= cap in
        # the SAME conditional UPDATE: the guard is the claim's own WHERE
        # clause, so no interleaving can decide the budget on a different
        # row than the one it claims. None = nothing pending, another tick
        # won the row, or the newest is over budget (it stays pending for
        # the cap-settle path above / the next drain).
        claimed = await _db_claim_pending_fire(agent_id, retry_count)
        if claimed is None:
            continue
        keep = claimed
        # #1382 review round 2: the backlog supersede sits INSIDE the
        # protected startup operation below. A raise in its pending-row
        # read would otherwise strand the just-claimed row as 'running'
        # with no handler in sight - later drains could never select it.
        # one_shot rides the row's payload - a queued manual
        # run keeps its #199 posture (a paused agent stays paused, an
        # enabled one-shot never advances the schedule).
        one_shot = _db_fire_row_one_shot(keep)
        try:
            await _supersede_backlog(agent_id, keep["id"])
        except Exception:  # noqa: BLE001 - startup raised before any task
            await _handle_drain_startup_failure(agent, keep, agent_id)
            continue
        # (The paused-agent one-shot refusal moved up to the enabled gate
        # above - a paused agent's rows are never claimed now, so the
        # one-shot refusal is the gate's visible end-state.)
        try:
            outcome = await fire_agent(
                agent,
                one_shot=one_shot,
                fire_row_id=keep["id"],
                fire_slot_label=_fire_label(keep),
            )
        except Exception:  # noqa: BLE001 - startup raised before any task
            await _handle_drain_startup_failure(agent, keep, agent_id)
            continue
        # #1382 review: fire_agent can return a no-start verdict WITHOUT
        # creating a settlement task (a busy pre-check after the claim, a
        # mid-race disable). The row is already 'running' - nothing would
        # ever re-pend or settle it. Inspect the verdict: re-pend the
        # retryable refusals, retire the non-retryable ones visibly.
        if outcome is not None and outcome != "started":
            attempts = await _db_bump_fire_attempts(keep["id"])
            # "gone" is terminal (the chat was deleted) - never retry it.
            # "busy"/"disabled" are retryable while the budget lasts; a
            # mid-race disable keeps the row pending for the resume.
            if outcome in ("busy", "disabled") and attempts <= retry_count:
                # Retryable: the row goes back to pending (the deadline
                # gate above keeps a parked retry parked; a busy re-pend
                # carries no retry_meta, so it re-drains when idle).
                await _db_settle_fire(keep["id"], "pending")
                log.info(
                    "drained fire refused (%s); row %s re-pended (#1382)",
                    outcome, keep["id"],
                )
                continue
            await _db_settle_fire(keep["id"], "failed")
            await _fail_bookkeeping(agent, agent_id, keep,
                                    f"drained fire never started ({outcome})")
            continue


def _fire_label(row: dict) -> str:
    """The transcript chip label for a queue row: the slot's clock time
    for a scheduled fire, 'manual' otherwise (#1382 AC 7)."""
    if row["source"] == "scheduled":
        try:
            return datetime.fromisoformat(row["slot_ts"]).strftime("%H:%M")
        except ValueError:
            return "scheduled"
    return "manual"


def _fire_chip_text(label: str) -> str:
    """The transcript chip's title text for a drained fire (#1382)."""
    return f"fire {label}" if label == "manual" else f"scheduled fire {label}"


async def _loop():
    try:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            await _tick()
    except asyncio.CancelledError:
        raise


async def startup_roll_forward(*, boot: bool = True):
    """Skip-missed-fires semantics (issue #41): anything that came due while
    no backend was alive is skipped SILENTLY — its next_fire_at rolls
    forward to the next future slot. No catch-up fire.

    #1378 review: a conversation with a LIVE run is skipped entirely —
    ensure_scheduled() reaches here on every agent CRUD call, and a row
    whose run is still in flight must not be stamped "error" while it runs
    (the UI would show a failed run), nor have its overdue busy-postponed
    slot recomputed before settlement owns it.

    #1382 review round 2: the crash-leftover queue recovery runs ONLY on
    the boot pass (boot=True). ensure_scheduled() also calls this after
    every agent CRUD, and an agent update while a fire is LIVE would
    otherwise recover that fire's 'running' row - re-pending or failing a
    row whose run is still in flight and charging an attempt it never
    spent. At boot the live-claim set is empty, so every leftover 'running'
    row is genuinely abandoned."""
    from backend.agent.loop import agent_is_running

    now = datetime.now()
    # #1382 review: a queue row left 'running' across a restart is a
    # crash leftover - the run that owned it died with the process.
    # recover_running_fires flips it to pending WITH its attempt budget
    # charged (one atomic write); settle 'failed' visibly at the cap.
    # Unqueued clock slots stay on the skip-forward path below.
    if boot:
        for row in await _db_recover_running_fires():
            row_id = row["id"]
            attempts = int(row.get("attempts", 0)) + 1
            retry_count, _ = get_retry_settings()
            agent = await get_agent(row["agent_id"])
            if agent is None:  # deleted between the read and now (FK cascade)
                continue
            if attempts <= retry_count:
                log.warning(
                    "recovered abandoned queue row %s (agent %s) to pending "
                    "(attempt %s/%s)", row_id, row["agent_id"], attempts,
                    retry_count,
                )
                continue
            await _db_settle_fire(row_id, "failed")
            log.error(
                "recovered queue row %s settled failed after %s attempts "
                "(abandoned running across a restart)", row_id, attempts,
            )
            await _fail_bookkeeping(agent, row["agent_id"], row,
                                    "queued fire abandoned across a restart")
    for agent in await list_agents():
        conv_id = agent.get("conversation_id")
        if conv_id and agent_is_running(conv_id):
            continue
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
                retry_meta=None,
            )
            continue
        try:
            overdue = datetime.fromisoformat(nxt) <= now
        except ValueError:
            overdue = True
        if overdue:
            # #1408 review: an overdue slot may be a PARKED RETRY, not a
            # regular slot - the park is in-memory, so a restart across
            # retry_at used to roll it forward silently: the failure never
            # notified (#1408's quiet settle removed the loud trace). The
            # durable retry_meta distinguishes the two: it is written ONLY
            # while a retry is parked and cleared on every settle, pause,
            # delete, and roll - so its presence on an overdue row marks a
            # dropped retry. The dropped retry gets ONE fire-failed
            # incident line - the same vocabulary as the exhausted settle,
            # never "retries exhausted" (the chain was NOT spent; the
            # backend was down across the retry deadline). The meta is
            # cleared with the roll; a regular slot (no meta) rolls exactly
            # as before.
            if agent.get("retry_meta"):
                await incidents_mod.log_incident_async(
                    agent.get("workspace"), f"agent-{agent['id']}",
                    incidents_mod.EVENT_FIRE_FAILED,
                    f"scheduled retry dropped while the backend was down "
                    f"(agent {agent['id']}, retry slot {nxt} overdue; "
                    f"execution resumes at the next regular slot)",
                )
            await _patch(
                agent["id"],
                next_fire_at=compute_next_fire(
                    agent["schedule_type"], agent["schedule_spec"], now
                ).isoformat(timespec="seconds"),
                retry_meta=None,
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


async def ensure_scheduled(*, boot: bool = False):
    """Called after agent CRUD and at boot: roll overdue slots forward
    (skip-missed) and make sure the tick task is running when at least one
    agent exists. The tick re-reads the DB every pass, so new/edited agents
    are picked up without a restart.

    boot=True (the lifespan pass only) additionally runs the crash-leftover
    queue recovery - see startup_roll_forward's #1382 review round 2 note:
    an agent CRUD mid-fire must never recover that fire's live 'running'
    row."""
    if await start_if_needed():
        await startup_roll_forward(boot=boot)
        await startup_roll_forward()
        # #1359: sentinel slots skip-missed the same way - a watch is time,
        # not work; only its signals would be work, and a signal that never
        # got captured while closed is gone by design (v1).
        await roll_sentinels_forward()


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
    # #1359 review: in-flight sentinel scripts are tracked tasks too -
    # shutdown cancels them with the scheduler.
    for t in list(_sentinel_tasks.values()):
        if not t.done():
            t.cancel()
    _sentinel_tasks.clear()
