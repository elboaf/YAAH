"""Detached process lifecycle (issue #770).

Every ``bash``/``powershell`` call wraps the child in a Job Object with
kill-on-job-close and tears that job down the instant the call returns, so
any deliberately backgrounded server dies with the call that started it
(the issue's root cause). The two executors here spawn a child WITHOUT that
Job Object -- ``CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`` -- so it
outlives the tool call and keeps running, and they keep an in-process
registry keyed by PID so the backend stays the source of truth for "what the
agent started" (the shape the UI panel reads at stage 2).

Windows-only in effect: only Windows has the Job Object this replaces and
the spawn flags are Windows-only. On POSIX the flags resolve to 0, the module
imports cleanly, and ``start_new_session`` lets ``stop_process`` signal the
child -- but the two tools never reach a model off Windows because the schema
is gated to ``os.name == "nt"``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid

log = logging.getLogger("yaah.detached")

# ---------------------------------------------------------------------------
# Completion notifications (issue #1105)
#
# ``spawn_detached`` was fire-and-forget: nothing told the conversation when
# a detached process exited, so the model had to remember to poll
# ``list_processes`` -- and usually did not. The watcher below turns it into
# fire-and-continue-and-get-told: a lifespan task sweeps the registry, and
# when a registered process is gone it delivers a ``<task-notification>``
# into the OWNING conversation (exit code + log tail) through the same
# queue/start-or-fire posture the wake bridge (#688) settled.
#
# Notifications are claimed once and dropped for a superseded generation:
# - ``_NOTIFIED`` remembers every delivered (or suppressed) exit, so a row
#   can never notify twice (a pruned row is also gone from the registry, so
#   the set is what stops a re-recorded PID from re-notifying);
# - ``_run_generation`` counts runs per conversation: a notification whose
#   spawn predates the CURRENT run generation is stale -- the run that
#   spawned the process has ended, so the notification is claimed (recorded)
#   and dropped instead of firing a turn nobody asked for.
# ---------------------------------------------------------------------------

# How often the watcher sweeps the registry. Each sweep costs one liveness
# check per row (a tasklist CSV parse, or psutil when installed); the sweep
# only runs while rows exist, so an idle backend pays nothing.
WATCHER_TICK_SECONDS = 2.0

# Cap on the log tail embedded in a notification: enough to recognize the
# failure, small enough that a chatty log cannot bloat the transcript.
NOTIFY_TAIL_LINES = 20

# Every conversation that ever spawned a watched process: {conversation_id:
# run_generation}. The watcher reads it to decide whether a completion is
# still owed to a live run.
_convs: dict[int, int] = {}

# (conversation_id, pid, spawn_id) triples whose exit was already delivered
# or claimed. The per-spawn id makes the claim precise: repeated sweeps of
# ONE spawn stay suppressed, while a later spawn the OS happened to give the
# same pid is a different claim and notifies on its own.
_notified: set[tuple[int, int, int]] = set()

# Exits removed from the registry before the watcher could see them (the
# list read prunes dead rows to keep the listing honest). Each entry waits
# here for the watcher's next sweep to claim and deliver it. Capped: if the
# watcher is not running, old completions are the first to go.
_pending: list[dict] = []
_PENDING_CAP = 500

# The watcher task + its loop, and the strong refs to notification turns
# (asyncio holds only weak refs to tasks -- an unreferenced one can be GC'd
# mid-run and vanish silently; the wake bridge learned this the hard way).
_task: asyncio.Task | None = None
_loop: asyncio.AbstractEventLoop | None = None
_run_tasks: set[asyncio.Task] = set()
# #1333 review round 5 (CodeRabbit): the per-conversation fire chain.
# A split batch (or a rapid re-fire) schedules SEVERAL _fire tasks for
# one conversation; competing for the same claim, a busy fire re-queues
# its items and a re-queue landing after the winning run's final drain
# strands them. The chain serializes: each fire awaits its predecessor
# before claiming, so the fires run one after another and every item
# gets its delivery attempt in order.
_fire_chains: dict[int, asyncio.Task] = {}


def note_run_started(conversation_id: int | None) -> None:
    """Stamp a run generation for ``conversation_id``.

    Called at the start of every claimed run (the loop) and by tests. A
    detached spawn records the generation its conversation carried at spawn
    time; a completion whose generation no longer matches is stale -- the
    run that asked for it has ended -- and is claimed-and-dropped instead of
    firing a turn. The entry is never removed while the backend lives, so a
    generation comparison is always well-defined.
    """
    if not conversation_id:
        return
    _convs[int(conversation_id)] = _convs.get(int(conversation_id), 0) + 1
    # #1229 review round 6: a new claim supersedes any retained
    # queued_autosend handoff for this conversation - the client's
    # catch-up must not re-fire prompts the new run already owns.
    from backend.agent import loop as _loop_mod
    _loop_mod.clear_handoff_custody(int(conversation_id))


def _generation_of(conversation_id: int) -> int:
    return _convs.get(int(conversation_id), 0)


def purge_conversation(conversation_id: int) -> None:
    """Drop every registry entry keyed to a deleted conversation (#1361):
    the generation counter, the claimed-exit keys and the pre-delivery
    pending exits. Without this, a reused rowid would read the old
    generation (stale spawns of the OLD conversation could match a NEW
    conversation's generation) and stale claim keys could suppress or
    re-notify for the new conversation. The generation reset to 0 is
    safe: a spawn recorded before the delete carries generation >= 1 and
    mismatches the fresh conversation's first run."""
    cid = int(conversation_id)
    _convs.pop(cid, None)
    with _lock:
        for key in [k for k in _notified if k[0] == cid]:
            _notified.discard(key)
        for entry in [e for e in _pending
                      if int(e.get("conversation_id") or 0) == cid]:
            _pending.remove(entry)


async def _notification_text(entry: dict) -> str:
    """The ``<task-notification>`` payload: task id, status, and the output
    path plus tail -- modeled on YCode's completion message, so the model
    knows exactly what finished and where its output lives."""
    tail = await _log_tail(str(entry.get("log_path") or ""), NOTIFY_TAIL_LINES)
    lines = [
        "<task-notification>",
        f"task_id: pid {entry.get('pid')}",
        f"command: {entry.get('command')}",
        f"status: exited (process no longer running)",
        f"output_file: {entry.get('log_path')}",
    ]
    if tail:
        lines += ["log_tail:", tail]
    else:
        lines.append("log_tail: (log file unreadable or empty)")
    lines.append(
        "This detached process was started by spawn_detached and is no "
        "longer running. Read the output file when you need the result. "
        "This notification is delivered once per process."
    )
    lines.append("</task-notification>")
    return "\n".join(lines)


def _requeue_items(conversation_id: int, items: list[dict]) -> None:
    """Re-queue hand-off items through the normal queue path (the running
    turn's next boundary drains them). Shared by every recovery route so
    the item shape (text, images, attachments, skills) is preserved in
    exactly one place (review #1112 round 5).

    PR #1135 review: a re-queue keeps the item's queue ID. The
    finalization-window rescue watches ONE id; a plain re-queue minted a
    fresh id and the watcher -- which matches on the original id -- gave
    up and left the re-queued notice stranded in the queue. Stable ids
    keep the watcher tracking the SAME entry across every re-queue hop."""
    from backend.agent import loop as loop_mod

    for item in items:
        stable = item.get("id")
        loop_mod.enqueue_message(
            conversation_id,
            str(item.get("text") or ""),
            skills=item.get("skills") or None,
            images=item.get("images") or None,
            attachments=item.get("attachments") or None,
            # Review #1112 round 9: keep the generation stamp. Hand-off
            # items are drained queue items and can CARRY one; dropping
            # the stamp here would let a superseded run's notice ride a
            # newer run's boundary as ordinary user text (the drain's
            # stale filter only sees stamped items).
            run_generation=item.get("run_generation"),
            # #1421 review round 3: keep the origin stamp too -- a
            # continuation's own completion must stay recognizable as
            # its own across a re-queue hop (the hold guards separate
            # same-generation items by origin).
            origin=item.get("origin"),
            # #1441: same discipline for the unattended stamp -- a re-queue
            # must not launder an unattended notice into a form a later
            # scheduled fire's drain would accept.
            unattended_stamp=bool(item.get("unattended_stamp")),
            # #1333: same discipline for the peer-note stamp -- a re-queued
            # peer note keeps its sender identity, so every recovery route
            # (busy drain, claim race, failed fire) lands the SAME labeled
            # row instead of plain user text.
            peer_note=item.get("peer_note"),
            # #1334 review (CodeRabbit, loop.py:2547): same discipline for
            # the watch-notice stamp -- a re-queued watch notice keeps its
            # target identity, so every recovery route lands the SAME
            # labeled row instead of plain user text (the notice would
            # otherwise drain without watch metadata: the persisted row
            # loses the label and the watch framing, and a run-end drain
            # classifies it as ordinary client-bound input).
            watch_notice=item.get("watch_notice"),
            # #1475: same discipline for the fold-committed recovery
            # route -- a re-queued recovery keeps its stamp, so the next
            # consumer fires it through the recovery path (persist_user=
            # False) instead of persisting the resume text as a new user
            # row.
            resume_after_fold=bool(item.get("resume_after_fold")),
            # The chain hop count rides the re-queue too, so a recovery
            # that hops through a claim race still carries its chain's
            # count for the settle's bound check.
            resume_hops=item.get("resume_hops"),
            # PR #1135 review: keep the queue id (only for real ints --
            # synthesized hand-off items may lack it or carry sentinels;
            # enqueue_message falls back to a fresh id then).
            stable_id=stable if isinstance(stable, int) else None,
        )
        # #1441 grill ruling (Q2): a re-queued UNATTENDED notice re-arms
        # the rescue. Without this, a notice re-queued by a busy drain and
        # again by the run-end follow-up outlives the original rescue
        # window, and a later interactive run advances the generation and
        # drops it as stale -- the user never learns the process finished.
        # The fresh rescue watches the SAME (stable) id; the existing
        # busy-sweep in _rescue keeps it alive across further hops.
        if item.get("unattended_stamp") and isinstance(stable, int):
            _schedule_queue_rescue(
                conversation_id, stable,
                str(item.get("text") or ""),
                item.get("run_generation"),
                unattended_stamp=True,
            )



def _busy_refusal(line: str) -> bool:
    """True when the line is the idle->busy claim refusal event: top-level
    ``type == "error"`` and ``kind == "busy"`` (#1373's refusal shape).

    A raw substring match is not enough (#1424, same class as the #1403
    review's gone fix): a ``tool_start`` event carries model-supplied
    ``args``, and args or results that happen to contain the quoted shape
    would false-positive -- the consumer would abandon the live run's
    stream and re-enqueue the wake/notification/hand-off items into the
    still-running conversation, duplicating them. Parse the line and
    require the top-level fields.
    """
    if '"busy"' not in line:
        return False
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return False
    return ev.get("type") == "error" and ev.get("kind") == "busy"


def _claim_refused_refusal(line: str) -> bool:
    """True when the line is the remote edit lease refusal event: top-level
    ``type == "error"`` and ``kind == "claim_refused"`` (#1376's shape).

    Parsed like ``_busy_refusal`` (#1424) -- substring-guarded refusal
    checks false-positive on model-supplied args carrying the quoted
    shape.
    """
    if '"claim_refused"' not in line:
        return False
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return False
    return ev.get("type") == "error" and ev.get("kind") == "claim_refused"


def _gone_refusal(line: str) -> bool:
    """True when the line is the #1361 conversation_gone refusal event:
    top-level ``type == "error"`` and ``kind == "conversation_gone"``.

    A raw substring match is not enough (review of #1403): a
    ``tool_start`` event carries model-supplied ``args``, and args that
    happen to contain the substring would false-positive the check -- the
    consumer would log a live conversation as lost and drop its stream
    (re-queue/hand-off paths included). Parse the line and require the
    top-level fields.
    """
    if '"conversation_gone"' not in line:
        return False
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return False
    return ev.get("type") == "error" and ev.get("kind") == "conversation_gone"


def _collect_autosend(line: str) -> list[dict] | None:
    """Items of a ``queued_autosend`` hand-off event, or None when the line
    is not one. The items were already REMOVED from the queue by the run
    that emitted them -- a consumer that ignores the event loses the
    message (review #1112 round 5)."""
    if '"type": "queued_autosend"' not in line and '"type":"queued_autosend"' not in line:
        return None
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return []
    return ev.get("items") or []


# How long the queue-rescue re-check waits before looking again, and how
# many times it looks. The finalization window is short (the verifier and
# title awaits between the last drain and the claim release); a bounded
# poll covers it without a permanent timer per queued notice.
_RESCUE_POLL_SECONDS = 2.0
_RESCUE_POLLS = 15


def _schedule_queue_rescue(conversation_id: int, item_id: int, text: str,
                           run_generation: int | None,
                           unattended_stamp: bool = False) -> None:
    """Watch a queued notification for the finalization window (review
    #1112 round 5): when the owning conversation goes idle and OUR item is
    still queued -- the run ended after its last drain and never picked it
    up -- claim the item back and deliver it as a turn. A running turn
    that drains the queue wins the race (remove_queued returns False) and
    the rescue stays silent."""
    from backend.agent import loop as loop_mod

    async def _rescue() -> None:
        try:
            for _ in range(_RESCUE_POLLS):
                await asyncio.sleep(_RESCUE_POLL_SECONDS)
                if loop_mod.agent_is_running(conversation_id):
                    continue  # still running: its boundary drains the queue
                # Round 6: a HARD STOP holds the queue on purpose -- the
                # user stopped the run and nothing auto-fires after Stop.
                # The generation-keyed hold lifts on its own the moment a
                # newer run claims the conversation (the generation moves
                # on), so this only holds against the finalization window
                # of the stopped run. The notice stays queued; the user's
                # next run drains or drops it at the boundary.
                if loop_mod.hold_after_stop(conversation_id,
                                            run_generation):
                    return
                if not loop_mod.remove_queued(conversation_id, item_id):
                    # Taken. Two ways to get here: a consumer drained it
                    # (delivered - stay quiet), or a busy fire RE-QUEUED
                    # it under a FRESH item id (the re-queue path keeps
                    # the stamp and the text). Watching only the original
                    # id would exit without ever delivering the re-queued
                    # notice, so sweep the queue for a live stamped
                    # match and keep watching when one is still there.
                    if run_generation is not None and any(
                            it.get("run_generation") == run_generation
                            and it.get("text") == text
                            for it in loop_mod.queue_items(conversation_id)):
                        continue
                    return
                if run_generation is not None and \
                        _generation_of(conversation_id) != run_generation:
                    log.info("detached-process notification for %s dropped: "
                             "its run was superseded before the rescue",
                             conversation_id)
                    return
                log.info("detached-process notification for %s rescued from "
                         "the queue after the run finalized", conversation_id)
                await _deliver(conversation_id, text, run_generation,
                               unattended_stamp=unattended_stamp)
                return
        except Exception:  # the rescue must not kill the watcher
            log.exception("detached-process queue rescue on %s failed",
                          conversation_id)

    task = asyncio.create_task(_rescue())
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)


def deliver_notices(conversation_id: int, items: list[dict], *,
                    workspace: str, model: str = "", effort=None,
                    subagent_scope: str = "",
                    scheduled: bool = False,
                    user_meta: dict | None = None) -> None:
    """Server-side continuation for generation-STAMPED queue items (#1133).

    A queued detached notice that survives into a run-end drain must never
    round-trip through the client: the client re-send path carries no stamp,
    persists the notice as ordinary user text, and advances the generation --
    which claim-and-drops sibling spawns' completions stamped with the older
    generation. This entry point hands the stamped items to
    ``_followup_turn`` instead: it rechecks each stamp against the CURRENT
    generation before persistence (a superseded notice is dropped there) and
    fires the follow-up turn with ``is_notification=True`` -- a continuation
    that does NOT advance the generation, so sibling spawns stay eligible.

    The caller (``loop._handoff_end_items``) has already REMOVED the items
    from the queue, so a re-queue by ``_followup_turn``'s claim race keeps
    the stamps and the next drain drops or delivers them correctly.

    Scope: the caller's turn scope is authoritative. A notice item can
    outlive the turn that queued it (a queued message survives into a later
    run's end drain), so a caller passing a BLANK model/effort falls back
    to the conversation row's own scope -- the same resolution ``_deliver``
    uses -- rather than firing the follow-up on the global default.
    """
    if not items:
        return
    task = asyncio.create_task(
        _deliver_notices_turn(conversation_id, items,
                              workspace=workspace, model=model,
                              effort=effort, subagent_scope=subagent_scope,
                              scheduled=scheduled, user_meta=user_meta)
    )
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)


async def _deliver_notices_turn(conversation_id: int, items: list[dict], *,
                                workspace: str, model: str, effort,
                                subagent_scope: str,
                                scheduled: bool = False,
                                user_meta: dict | None = None) -> None:
    """Resolve the fire scope when the caller passed a blank one, then hand
    the stamped items to ``_followup_turn`` (see ``deliver_notices``).

    Review round: the preparation (the conversation/agent reads below) runs
    BEFORE the caller's run released its claim. A transient failure here
    must not lose the notices -- ``_handoff_end_items`` already removed
    them from the queue and its own re-queue only covers SYNCHRONOUS
    scheduling failures -- so any failure re-queues the stamped items
    (stamps kept) before exiting."""
    from backend.db.database import get_conversation

    try:
        conv = await get_conversation(conversation_id)
        agent = None
        # Agent-pinned chat: the header selectors write through to the
        # AGENT row, not the conversation row -- resolve through the
        # owning agent exactly like ``api_agent_turn`` does, or a blank
        # caller scope falls back to the conversation's stale/default
        # values instead of the agent's pinned scope.
        if conv is not None and (conv.get("chat_type") or "chat") == "agent":
            from backend.db.database import get_agent_for_conversation

            agent = await get_agent_for_conversation(conversation_id)
        if not model or effort is None or not workspace:
            from backend.main import _resolve_turn_scope

            row_model, row_effort, row_scope = _resolve_turn_scope(conv, agent)
            model = model or row_model
            effort = row_effort if effort is None else effort
            subagent_scope = subagent_scope or row_scope
        if not workspace:
            workspace = str((conv or {}).get("workspace") or "")
    except Exception:  # noqa: BLE001 - a failed preparation must not lose the notices
        log.exception("detached notice preparation on %s failed; re-queueing",
                      conversation_id)
        _requeue_items(conversation_id, items)
        return
    await _followup_turn(
        conversation_id, items,
        workspace=workspace, model=model, effort=effort,
        subagent_scope=subagent_scope,
        # #1333: a caller's own meta rides through (the peer-note fire
        # stamps the persisted row with the sender identity); the default
        # keeps the #1133 notice-handoff tag for every other caller.
        user_meta=user_meta or {"detached_notice_handoff": True},
        # #1441: the consuming turn's posture -- an unattended fire never
        # persists another unattended run's notice as its model input.
        scheduled=scheduled,
    )


async def _followup_turn(conversation_id: int, items: list[dict], *,
                         workspace: str, model: str, effort,
                         subagent_scope: str,
                         user_meta: dict | None = None,
                         scheduled: bool = False) -> None:
    """Deliver the items a notification turn handed off (messages the user
    queued during its final model call) as a follow-up turn, WITHOUT
    waiting for an unrelated one (review #1112).

    The items carry everything the queue item carried: text, images,
    attachments and skills. A turn claimed by a user in the meantime
    drains them through its own boundary path (re-queue); a failed fire
    re-queues them so a later turn or retry can still reach the user.
    Runs inside the notification's ``_drain`` task: the caller's stream
    has already ended, so this turn starts after the claim was released.

    The follow-up turn is itself a full run: a message the user queues
    during ITS final model call rides home as its own ``queued_autosend``
    hand-off (review #1112 round 5 -- ignoring it there lost the
    message). Those items are collected and delivered as the next
    follow-up, looping until a stream ends with none."""
    from backend.agent import loop as loop_mod

    if not items:
        return
    # Review #1112 round 9: a hand-off item can CARRY a generation stamp
    # (drained queue items keep theirs). A tagged item whose generation
    # has moved on is stale -- dropping it here keeps it from joining the
    # joined text below as ordinary user text. Untagged items and tagged
    # items that still match pass through.
    current_gen = _generation_of(conversation_id)
    items = [it for it in items
             if it.get("run_generation") is None
             or it["run_generation"] == current_gen
             # #1475 review round (the fire's own delivery): a stamped
             # item carrying the fire's OWN origin passes even when the
             # generation moved on -- the #1421 exemption keeps
             # continuations on the same generation, so the recovery the
             # fire itself holds would otherwise be dropped by its own
             # stamp. A superseded run's item (no origin, or an origin
             # from another generation) still fails the filters above.
             or (it.get("origin") is not None
                 and int(it["origin"]) == int(current_gen))]
    # #1441: an unattended fire never persists ANOTHER unattended run's
    # notice as its model input. The boundary drain applies the same
    # filter; this is the fire-side twin (the notice's own fire path),
    # so a queued unattended notice cannot ride the hand-off into a
    # scheduled fire either. The unattended notices are RE-QUEUED (stamp
    # kept) for the next interactive/wake consumer -- they must not
    # vanish; the user is owed the completion.
    # #1475 review round (the scheduled fire's OWN recovery): a
    # fold-committed resume stamped unattended IS this fire's
    # continuation -- re-queueing it stranded the scheduled agent's own
    # recovery (the item has no queue id, so no rescue arms; a later
    # scheduled fire then refuses it forever). The recovery route rides
    # the flush's own delivery instead: it fires NOW (below) and a
    # LATER scheduled fire never sees the item again.
    if scheduled:
        kept = [it for it in items
                if not it.get("unattended_stamp")
                or it.get("resume_after_fold")]
        dropped = [it for it in items if it not in kept]
        if dropped:
            _requeue_items(conversation_id, dropped)
        items = kept
    if not items:
        return
    # #1475 review round (the recovery route): a fold-committed resume
    # replays the FOLDED history from the database -- the request row is
    # already stored, so persisting the resume text AGAIN would duplicate
    # the user row, and on an escalation fold (which watermarks EVERY row
    # above the prior watermark) the duplicate would sit above the
    # watermark and restore the oversized request into the replay. The
    # recovery fires with persist_user=False; every other hand-off item
    # keeps the normal persistence path. A batch mixing recovery and
    # ordinary items splits: recovery fires alone, the rest ride their
    # own follow-up.
    _recovery = [it for it in items if it.get("resume_after_fold")]
    _rest = [it for it in items if not it.get("resume_after_fold")]
    _resume_persist = False
    if _recovery:
        if _rest:
            await _followup_turn(
                conversation_id, _rest,
                workspace=workspace, model=model, effort=effort,
                subagent_scope=subagent_scope,
                user_meta=user_meta, scheduled=scheduled,
            )
        items = _recovery
        _resume_persist = True
    # Claim race: the user (or another continuation) claimed the
    # conversation in the gap. Queue the items -- the running turn's
    # next boundary drains them through the normal path.
    if loop_mod.agent_is_running(conversation_id):
        _requeue_items(conversation_id, items)
        return
    # #1475 review round (chain bound, fire side): the recovery hop is
    # spent when the fire STARTS the continuation - the settle's chain
    # count derives from the LIVE held items, and this fire consumed
    # them. Nothing extra to record: the item leaves _pending_notices
    # at the flush, so the next settle in the SAME conversation reads a
    # fresh chain (the bound is per chain, not per conversation).

    text = "\n\n".join(str(item.get("text") or "") for item in items)
    images: list = []
    attachments: list[dict] = []
    skills: list[str] = []
    for item in items:
        images.extend(item.get("images") or [])
        attachments.extend(item.get("attachments") or [])
        skills.extend(item.get("skills") or [])
    # #1333: a peer-note item carries its sender identity on the ITEM, so
    # the follow-up persists the row labeled even when the caller passed
    # no explicit meta (the re-queue / claim-race routes keep the stamp).
    if user_meta is None:
        pn = next((it.get("peer_note") for it in items
                   if isinstance(it.get("peer_note"), dict)), None)
        if pn is not None:
            user_meta = {"peer_note": dict(pn)}
    # #1333 review round 5 (CodeRabbit, mixed batch): the joined-text
    # shape persists ONE user row, so one sender's frame must never be
    # applied to a batch carrying another sender's note (or the owner's
    # plain words). A batch the caller flagged mixed (``peer_rows``) --
    # or any batch whose peer stamps disagree -- is split: each peer
    # note fires as its OWN labeled follow-up (its sender's frame, its
    # own row), and plain items ride one unlabeled follow-up. No batch
    # shape persists two senders in one row.
    _pn_stamps = [it.get("peer_note") for it in items
                  if isinstance(it.get("peer_note"), dict)]
    # ANY batch carrying more than one peer note splits - same sender or
    # not: one fire persists ONE row, so a same-sender batch of two notes
    # must not join them into one (review round 5, CodeRabbit follow-up).
    mixed = (isinstance(user_meta, dict)
             and isinstance(user_meta.get("peer_rows"), list))
    if not mixed and len(_pn_stamps) > 1:
        mixed = True
    # #1334 review (CodeRabbit, loop.py:2621): the watch twin of the
    # mixed batch. A batch carrying watch notices from DIFFERENT targets
    # (a ``watch_rows`` flag from the caller, or more than one disagreeing
    # stamp on the items) splits: each notice fires as its OWN labeled
    # follow-up - its target's frame, its own row. A uniform batch of one
    # watch's notices joins (its identity rides ``watch_notice``) - one
    # target's multiple notices are one row's worth of one sender.
    _wn_stamps = [it.get("watch_notice") for it in items
                  if isinstance(it.get("watch_notice"), dict)]
    # #1334 review round 3 (CodeRabbit, loop.py:2645): the cross-kind
    # mix. A batch carrying BOTH peer notes and watch notices splits on
    # the caller's ``mixed_rows`` flag (or the stamps on the items):
    # EVERY stamped item fires as its own labeled follow-up - the peer
    # split alone would pass a watch notice without its metadata (a
    # single watch item never triggers the watch split below).
    _mixed_flag = (isinstance(user_meta, dict)
                   and isinstance(user_meta.get("mixed_rows"), list))
    if not mixed and (_mixed_flag
                      or (_pn_stamps and _wn_stamps)):
        mixed = True
        stamped = [it for it in items
                   if isinstance(it.get("peer_note"), dict)
                   or isinstance(it.get("watch_notice"), dict)]
        plain_items = [it for it in items
                       if not isinstance(it.get("peer_note"), dict)
                       and not isinstance(it.get("watch_notice"), dict)]
        if plain_items:
            await _followup_turn(
                conversation_id, plain_items,
                workspace=workspace, model=model, effort=effort,
                subagent_scope=subagent_scope,
                user_meta=None if _mixed_flag else user_meta,
                scheduled=scheduled,
            )
        for it in stamped:
            if isinstance(it.get("peer_note"), dict):
                _um = {"peer_note": dict(it["peer_note"])}
            else:
                _um = {"watch_notice": dict(it["watch_notice"])}
            await _followup_turn(
                conversation_id, [it],
                workspace=workspace, model=model, effort=effort,
                subagent_scope=subagent_scope,
                user_meta=_um, scheduled=scheduled,
            )
        return
    if not mixed and (
            (isinstance(user_meta, dict)
             and isinstance(user_meta.get("watch_rows"), list))
            or any(w != _wn_stamps[0] for w in _wn_stamps[1:])
    ):
        mixed = True
        wn_items = [it for it in items
                    if isinstance(it.get("watch_notice"), dict)]
        plain_items = [it for it in items
                       if not isinstance(it.get("watch_notice"), dict)]
        if plain_items:
            _plain_meta = (None if isinstance(user_meta, dict)
                           and user_meta.get("watch_rows") is not None
                           else user_meta)
            await _followup_turn(
                conversation_id, plain_items,
                workspace=workspace, model=model, effort=effort,
                subagent_scope=subagent_scope,
                user_meta=_plain_meta, scheduled=scheduled,
            )
        for it in wn_items:
            await _followup_turn(
                conversation_id, [it],
                workspace=workspace, model=model, effort=effort,
                subagent_scope=subagent_scope,
                user_meta={"watch_notice": dict(it["watch_notice"])},
                scheduled=scheduled,
            )
        return
    if mixed:
        peer_items = [it for it in items
                      if isinstance(it.get("peer_note"), dict)]
        plain_items = [it for it in items
                       if not isinstance(it.get("peer_note"), dict)]
        if plain_items:
            _plain_meta = (None if isinstance(user_meta, dict)
                           and user_meta.get("peer_rows") is not None
                           else user_meta)
            await _followup_turn(
                conversation_id, plain_items,
                workspace=workspace, model=model, effort=effort,
                subagent_scope=subagent_scope,
                user_meta=_plain_meta, scheduled=scheduled,
            )
        for it in peer_items:
            await _followup_turn(
                conversation_id, [it],
                workspace=workspace, model=model, effort=effort,
                subagent_scope=subagent_scope,
                user_meta={"peer_note": dict(it["peer_note"])},
                scheduled=scheduled,
            )
        return

    # The items this fire was asked to deliver. run_agent persists them
    # as the user row BEFORE its later setup reads; once the stream has
    # started producing events the input was accepted, and a failure
    # after that point must NOT re-queue them -- a later turn would
    # persist the same content a second time (review #1112 round 5).
    accepted = False

    async def _fire(pending: list[dict]) -> None:
        nonlocal accepted
        try:
            handoff: list[dict] = []
            async for line in loop_mod.run_agent(
                conversation_id,
                text,
                workspace,
                image_paths=images or None,
                skill_names=skills or None,
                attachments=attachments or None,
                model_override=model,
                effort_override=effort,
                subagent_scope=subagent_scope,
                # The user's own queued message, fired by the watcher:
                # a continuation of the conversation's run family, not a
                # superseding user run -- no generation stamp.
                is_notification=True,
                user_meta=user_meta,
                # #1441: the consumer's posture -- when this fire IS the
                # scheduled fire's notice delivery, its own drain keeps
                # the unattended-notice filter (scheduled=True).
                scheduled=scheduled,
                # #1475 review round: a fold-committed recovery replays
                # the FOLDED history from the database -- the request row
                # is already stored, so persisting the resume text again
                # would duplicate the user row (and on an escalation
                # fold, above the watermark, could recreate the oversized
                # prompt). Ordinary notices keep the normal persist.
                persist_user=not _resume_persist,
            ):
                accepted = True
                # Remote edit lease refusal (review #1112 round 5): the
                # run never started and the input was NOT persisted, so
                # the items must stay queued for a later retry -- the
                # stream ends cleanly here, so the except-requeue below
                # never runs and a clean return would silently lose the
                # hand-off items. The _deliver twin re-queues the same
                # refusal; this is the _fire twin.
                # #1424: parsed like the busy check -- only the top-level
                # error event is the refusal.
                if _claim_refused_refusal(line):
                    _requeue_items(conversation_id, pending)
                    return
                # #1424: parsed match, not substring -- model-supplied
                # args containing the quoted shape are not the refusal
                # (same class as the #1403 review's gone fix).
                if _busy_refusal(line):
                    # A turn claimed in the gap: the running turn's
                    # boundary drains the queue. Re-queue and stop.
                    _requeue_items(conversation_id, pending)
                    return
                # #1403: the conversation was deleted between this fire's
                # read and the claim (#1361's conversation_gone refusal).
                # A re-queue is pointless for a deleted id (its queue is
                # purged), so the items are logged as lost instead of
                # vanishing silently.
                if _gone_refusal(line):
                    log.warning("detached hand-off items for conversation "
                                "%s lost: the conversation was deleted "
                                "mid-fire", conversation_id)
                    return
                ev_items = _collect_autosend(line)
                if ev_items is not None:
                    handoff.extend(ev_items)
            # This follow-up's stream ended with its claim released. Any
            # items the user queued during ITS final model call ride home
            # as the next follow-up -- same hand-off path, until a stream
            # ends with nothing left.
            if handoff:
                await _followup_turn(
                    conversation_id, handoff,
                    workspace=workspace, model=model, effort=effort,
                    subagent_scope=subagent_scope,
                    scheduled=scheduled,
                )
        except Exception:  # noqa: BLE001 - the hand-off must survive a failed fire
            log.exception("detached hand-off follow-up turn on %s failed",
                          conversation_id)
            if not accepted:
                # The input never reached run_agent (claim/setup failed
                # before the persist): re-queue so a later turn still
                # reaches the user. After acceptance the stored row is
                # the recovery record -- re-queueing would duplicate it.
                _requeue_items(conversation_id, pending)

    # Review round 5: serialize the fires per conversation. A split batch
    # (or a rapid re-fire) schedules SEVERAL _fire tasks; competing for the
    # same claim, a busy fire re-queues its items and a re-queue landing
    # after the winning run's final drain strands them. The chain holds
    # each fire's task: a new fire joins the CURRENT chain member (shielded
    # - the wait never cancels it) and becomes the new tail, so the fires
    # run one after another and every item gets its delivery attempt in
    # order. Each fire pops only its own entry (a newer fire's tail stays).
    prev = _fire_chains.get(conversation_id)

    async def _chained() -> None:
        try:
            if prev is not None and not prev.done():
                await asyncio.shield(prev)
            await _fire(items)
        finally:
            if _fire_chains.get(conversation_id) is task:
                _fire_chains.pop(conversation_id, None)

    task = asyncio.create_task(_chained())
    _fire_chains[conversation_id] = task
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)


async def _deliver(conversation_id: int, text: str,
                   run_generation: int | None = None,
                   unattended_stamp: bool = False) -> str:
    """Deliver one notification into the owning conversation: queue when the
    conversation is mid-turn (the queue drains at the next step boundary),
    otherwise start a turn. Mirrors the wake bridge's posture (#688): the
    per-conversation run lock stays the one guard; a notification never
    fights it.

    ``run_generation`` (the generation the SPAWN carried) is rechecked at
    every point where the conversation's state may have moved under us --
    the sweep checked it before calling, but each await below can race a
    newer run starting (review #1112): a completion of a superseded run
    must not queue into the new run or start a turn after it ended.
    ``None`` keeps the check off (direct callers, tests).

    ``unattended_stamp`` (#1441): the SPAWN carried the unattended stamp
    (it was made by a scheduled fire). The queued notice carries it too,
    so a LATER scheduled fire's boundary drain refuses to persist it as
    model input -- the generation filter alone cannot, because the fire
    keeps the generation under the #1421 exemption."""
    from backend.agent import loop as loop_mod

    if loop_mod.agent_is_running(conversation_id):
        if run_generation is not None and \
                _generation_of(conversation_id) != run_generation:
            log.info("detached-process notification for %s dropped: its run "
                     "was superseded before the busy queue", conversation_id)
            return "superseded"
        # Round 6: the item CARRIES its generation. The queued notice
        # sits in a queue a NEWER run could drain and persist as ordinary
        # user text (the finalization window below); the drain drops it
        # instead when the generation has moved on.
        item = loop_mod.enqueue_message(conversation_id, text,
                                        run_generation=run_generation,
                                        unattended_stamp=unattended_stamp)
        # Finalization window (review #1112 round 5): the run can end
        # right after its last queue drain (verifier/title awaits sit
        # between the drain and the claim release), so a notice queued
        # here may never be drained -- the conversation goes idle with
        # the notice still queued and no consumer until an unrelated
        # run. A bounded re-check: once the conversation is idle again,
        # claim OUR item back out of the queue and fire it. remove_queued
        # returning False means a consumer already took it -- a RUNNING
        # turn drained it at its boundary (stay quiet, no double
        # delivery), or a newer run's boundary dropped it as stale.
        _schedule_queue_rescue(conversation_id, int(item["id"]), text,
                               run_generation,
                               unattended_stamp=unattended_stamp)
        return "queued"

    from backend.db.database import get_conversation

    conv = await get_conversation(conversation_id)
    if conv is None:
        log.info("detached-process notification target %s is gone; dropped",
                 conversation_id)
        return "gone"

    # The DB read above could have raced a newer run: recheck before firing.
    if run_generation is not None and \
            _generation_of(conversation_id) != run_generation:
        log.info("detached-process notification for %s dropped: its run "
                 "was superseded during the delivery read", conversation_id)
        return "superseded"

    # The target is a user chat: its pinned model/effort/sub-agent scope
    # lives on the conversation row. Same resolution the wake bridge uses.
    from backend.main import _resolve_turn_scope

    model, effort, subagent_scope = _resolve_turn_scope(conv)

    async def _drain() -> None:
        try:
            handoff: list[dict] = []
            refused = False
            async for line in loop_mod.run_agent(
                conversation_id,
                text,
                conv.get("workspace") or "",
                model_override=model,
                effort_override=effort,
                subagent_scope=subagent_scope,
                # #1112 review: a notification turn is a continuation, not a
                # superseding user run -- run_agent must not stamp the
                # generation here (sibling spawns stay eligible). The tag is
                # persisted on the message row like the scheduler's
                # agent_prompt chip, so a transcript reader can tell the
                # turn was fired by the watcher.
                is_notification=True,
                user_meta={"detached_notification": True},
            ):
                # Idle->busy race: a turn started between the busy-check and
                # the claim. run_agent refuses with a non-fatal kind=busy
                # event -- recover the notification through the queue
                # instead of dropping it (the queue drains at the running
                # turn's next boundary). The generation is rechecked at
                # queue time: a superseded notice must not ride into a
                # newer run's queue (review #1112 round 5).
                # #1424: parsed match, not substring -- model-supplied
                # args containing the quoted shape are not the refusal
                # (same class as the #1403 review's gone fix).
                if _busy_refusal(line):
                    if run_generation is not None and \
                            _generation_of(conversation_id) != run_generation:
                        log.info("detached-process notification for %s "
                                 "dropped at the busy fallback: its run was "
                                 "superseded", conversation_id)
                        return
                    # Round 6: the item carries its generation so a newer
                    # run's drain drops it instead of persisting it.
                    # #1441: the unattended stamp rides along (an
                    # unattended spawn's notice must not launder into a
                    # later fire's drain either).
                    loop_mod.enqueue_message(conversation_id, text,
                                             run_generation=run_generation,
                                             unattended_stamp=unattended_stamp)
                    return
                # Remote edit lease refusal (review #1112 round 5): the
                # run never started and the input was NOT persisted, but
                # the exit was already claimed. Re-queue the notice so a
                # later turn (after the lease clears) still delivers it --
                # a claimed-and-lost completion is a silent loss.
                # #1424: parsed like the busy check -- only the top-level
                # error event is the refusal.
                if _claim_refused_refusal(line):
                    refused = True
                    # Round 6: generation-tagged like the busy re-queue
                    # above -- a lease refusal must not hand the notice
                    # to a newer run's drain either. #1441: the unattended
                    # stamp rides along the same way.
                    loop_mod.enqueue_message(conversation_id, text,
                                             run_generation=run_generation,
                                             unattended_stamp=unattended_stamp)
                    return
                # #1403: the conversation was deleted between this fire's
                # read and the claim (#1361's conversation_gone refusal).
                # A re-queue is pointless for a deleted id (its queue is
                # purged), so the notice is logged as lost instead of
                # vanishing silently.
                if _gone_refusal(line):
                    log.warning("detached notification for conversation %s "
                                "lost: the conversation was deleted "
                                "mid-fire", conversation_id)
                    return
                # queued_autosend hand-off (review #1112): a message the
                # user queued during this turn's final model call rides home
                # as a hand-off event -- the queue was already drained, so
                # ignoring the event would LOSE the message. The items are
                # collected here and delivered as a follow-up turn once this
                # run's stream has ended and its claim is released: a
                # re-queue alone only waits for an unrelated turn and dies
                # with the process, it never auto-sends.
                ev_items = _collect_autosend(line)
                if ev_items is not None:
                    handoff.extend(ev_items)
            # The notification run's stream just ended: its claim is
            # released (run_agent's finally). A refused fire re-queued the
            # notice above; nothing else to hand over.
            if not refused and handoff:
                await _followup_turn(
                    conversation_id, handoff,
                    workspace=conv.get("workspace") or "",
                    model=model, effort=effort, subagent_scope=subagent_scope,
                )
        except Exception:  # noqa: BLE001 - a failed fire must not kill the watcher
            log.exception("detached-process notification run on %s failed",
                          conversation_id)

    task = asyncio.create_task(_drain())
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)
    return "started"


def _claim_and_drop(pid: int, entry: dict) -> None:
    """Claim the exit of a stale/spawn-less row WITHOUT notifying: the run
    that spawned it has ended (generation mismatch) or the row carries no
    conversation to notify. Recorded so the row can never re-notify."""
    conv_id = entry.get("conversation_id")
    if conv_id:
        with _lock:
            _notified.add((int(conv_id), int(pid), int(entry.get("spawn_id") or 0)))


async def _sweep_once() -> list[dict]:
    """One watcher pass: find exited registered processes, claim each exit
    exactly once, and deliver a notification for the live ones. Also claims
    the exits a list read pruned into ``_pending`` first. Returns the
    delivered notifications (tests observe this directly).

    Exit code: a process reaped by the backend's own Popen would carry a
    real code, but a detached child outlives every handle by design, so the
    observable truth is "no longer running". A ``stop_process`` kill marks
    the row stopped and its notification is suppressed -- the caller asked
    for the stop, so a completion notice would be noise."""
    delivered: list[dict] = []

    async def _handle(entry: dict) -> None:
        pid = int(entry["pid"])
        conv_id = entry.get("conversation_id")
        if not conv_id:
            return  # spawn-less row (tests, direct _record): nothing to notify
        # Per-spawn claim: the key names THIS spawn, not just the pid, so a
        # later spawn the OS gave the same pid is claimed and notified on
        # its own (review #1112: the old (conv, pid) key suppressed it).
        key = (int(conv_id), pid, int(entry.get("spawn_id") or 0))
        with _lock:
            if key in _notified:
                return  # already delivered or claimed: never notify twice
            _notified.add(key)
        # Superseded run? The conversation has moved to a newer run
        # generation than the spawn carried -- the run that asked for this
        # process has ended. Claimed above; drop it.
        if _generation_of(int(conv_id)) != int(entry.get("run_generation") or 0):
            log.info(
                "detached-process notification for pid %s dropped: its run "
                "(gen %s) was superseded", pid, entry.get("run_generation"),
            )
            return
        text = await _notification_text(entry)
        outcome = await _deliver(
            int(conv_id), text,
            int(entry.get("run_generation") or 0),
            unattended_stamp=bool(entry.get("unattended_stamp")),
        )
        log.info("detached-process exit pid=%s conv=%s delivered=%s",
                 pid, conv_id, outcome)
        delivered.append({"pid": pid, "conversation_id": int(conv_id),
                          "outcome": outcome})

    with _lock:
        # A claimed row that reached the pending list anyway (a race) is
        # dropped, never delivered (review #1112).
        handoff = [e for e in _pending if not e.get("stopped")]
        _pending.clear()
        stale: list[dict] = []
        for pid, entry in list(_REGISTRY.items()):
            if entry.get("stopped"):
                # A caller-requested stop: claimed, never notified. Drop it
                # -- but only once any kill has finished: a row still being
                # killed is retained so a failed kill can restore it
                # (review #1112). stop_process pops it on the outcome.
                if not entry.get("stopping"):
                    _REGISTRY.pop(pid, None)
                continue
            if not _still_ours(pid, entry.get("create_time")):
                _REGISTRY.pop(pid, None)
                # A row that is no longer OUR process (the PID was reused by
                # a stranger) is stale, not an exit of ours: dropped with no
                # completion. Only a genuinely dead process may notify.
                if _alive(pid):
                    continue
                stale.append(entry)
    for entry in handoff + stale:
        try:
            await _handle(entry)
        except Exception:  # noqa: BLE001 - one bad row must not stall the sweep
            log.exception("detached-process notification for pid %s failed",
                          entry.get("pid"))
    return delivered


async def _watch_loop() -> None:
    """The lifespan task: sweep the registry while any row exists, forever.
    Every per-sweep failure is contained here (log and continue) -- the
    watcher degrades, the backend never notices it exists."""
    try:
        while True:
            await asyncio.sleep(WATCHER_TICK_SECONDS)
            with _lock:
                # Both surfaces gate a sweep: a list read can prune the LAST
                # dead row into ``_pending``, leaving the registry empty with
                # a completion waiting -- skipping on _REGISTRY alone would
                # strand it until another process starts (review #1112).
                has_work = bool(_REGISTRY) or bool(_pending)
            if not has_work:
                continue
            try:
                await _sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the watch alive
                log.exception("detached-process watcher sweep failed")
    except asyncio.CancelledError:
        raise


def start_process_watcher() -> bool:
    """Start the completion-watcher task. Idempotent; called from the FastAPI
    lifespan (a desktop backend always wants it -- every spawn_detached in
    the process owes its conversation a completion notice)."""
    global _task, _loop
    if _task is not None and not _task.done():
        return True
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:
        log.warning("no running event loop; detached-process watcher not started")
        return False
    _task = asyncio.create_task(_watch_loop())
    return True


def stop_process_watcher() -> None:
    """Cancel the watcher task (backend shutdown). Notification runs already
    in flight finish naturally: the per-conversation run lock owns them."""
    global _task
    if _task is not None:
        _task.cancel()
        _task = None
    _loop = None

# Windows creation flags, taken from the subprocess module so the value is
# exactly what the platform's CreateProcess honors, with 0 as the non-Windows
# fallback (POSIX has no such flags).
#
# DETACHED_PROCESS (0x8) is deliberately NOT used. It gives the child no
# console at all, and a console-subsystem program then quits immediately:
# exit code 0, no output, no log line, no error. powershell.exe, cmd.exe and
# every .cmd shim (npm, npx, vite) are console programs, so the flag killed
# exactly the dev-server case this tool exists for -- while python.exe and
# node.exe, which are not console-subsystem, survived and made it look like
# the spawn worked. Upstream: PowerShell/PowerShell#28383 (pwsh.exe aborts
# quietly with no console). CREATE_NO_WINDOW gives the same "no visible
# window" outcome without the missing-console failure.
#
# CREATE_NEW_PROCESS_GROUP detaches the child from the caller's CTRL+C
# group, so a console event aimed at the harness never reaches the server.
# CREATE_NO_WINDOW suppresses the console window; without it a spawned
# console program flashes a window on the user's desktop.
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACH_FLAGS = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW

# In-process registry keyed by PID: {command, cwd, log_path, started,
# conversation_id}. Advisory only -- liveness is always re-checked against
# the OS, because the child outlives the backend by design and a restarted
# backend starts with an empty registry.
_REGISTRY: dict[int, dict] = {}
_lock = threading.Lock()

# Default log dir under the workspace when the caller omits log_path.
_DEFAULT_LOG_DIR = ".yaah-detached"
_READINESS_POLL_INTERVAL = 0.2


def _alive(pid) -> bool:
    """Is pid still running? Best-effort, never raises.

    psutil first (an optional dependency), a tasklist CSV parse on Windows,
    then os.kill on POSIX. A stale registry row must report dead -- never
    trust the row itself as proof of life.

    A ZOMBIE counts as dead. It has finished executing; only its
    process-table entry remains until the parent reaps it, and psutil's
    is_running() is True for one. The backend never wait()s a detached child
    (that is the whole point of detaching it), so on POSIX a crashed server
    would otherwise read as alive in the panel forever.
    """
    if not pid:
        return False
    try:
        import psutil

        proc = psutil.Process(pid)
        if not proc.is_running():
            return False
        # A zombie has finished executing; only its process-table entry
        # remains. psutil reports it either as STATUS_ZOMBIE or by raising
        # ZombieProcess (a NoSuchProcess subclass) from status().
        try:
            return proc.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except Exception:  # noqa: BLE001 - status unreadable; trust is_running()
            return True
    except ImportError:
        pass
    except Exception:  # noqa: BLE001 - vanished or inaccessible: treat as dead
        return False

    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except Exception:  # noqa: BLE001
            return False

    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception:  # noqa: BLE001
        return False
    for line in out.splitlines():
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[1].strip() == str(pid):
            return True
    return False


def _create_time(pid) -> float | None:
    """Process creation time, or None if it cannot be read (e.g. psutil
    missing). Used to prove a live PID is still the process we spawned: a
    reused PID has a different start time. A None result is treated as
    unknown and never refuses on its own."""
    try:
        import psutil

        return float(psutil.Process(int(pid)).create_time())
    except Exception:  # noqa: BLE001 - not found or psutil missing: unknown
        return None


def _same_process(pid, create_time) -> bool:
    """True when the live process's creation time matches what we recorded,
    i.e. this PID is still the process we spawned. A None recorded time is
    unknown -- we cannot prove reuse, so we do not refuse. A None live time
    means we cannot prove it is the same process either."""
    live = _create_time(pid)
    if live is None or create_time is None:
        return True
    return abs(live - create_time) < 1.0


def _split(command: str) -> list[str]:
    """Split the caller's command string into argv.

    posix=False (win32 mode): backslash is NOT an escape char, so Windows
    paths (``C:\\Users\\...``) split intact rather than collapsing to
    ``C:Users...``. On POSIX it still honours standard quoting; the shell
    tools remain the surface for Unix shell syntax. The returned argv keeps
    quote characters around a token, which would double-quote it on Windows --
    see ``spawn_detached`` for how the caller's command reaches Popen on that
    platform.
    """
    try:
        parts = shlex.split(command, posix=False)
    except ValueError:
        parts = command.split()
    if not parts:
        raise ValueError("command must not be empty")
    return parts


def _split_launcher(command: str) -> tuple[str, str]:
    """Split a Windows command line into its launcher token and the argument
    suffix, preserving the suffix byte-for-byte.

    The launcher may be quoted (``"C:\\Program Files\\node\\npm.cmd" run
    build``); then the token is what is inside the quotes. Otherwise the token
    ends at the first whitespace. Returns ``(argv0, rest)`` where ``rest``
    keeps its original separator, so the line can be rebuilt as
    ``exe + rest``. ``argv0`` has no surrounding quotes, so it is what
    ``shutil.which`` can resolve.
    """
    s = command.lstrip()
    lead = command[: len(command) - len(s)]
    if s.startswith('"'):
        end = s.find('"', 1)
        if end != -1:
            return s[1:end], lead + s[end + 1:]
    idx = s.find(" ")
    if idx == -1:
        return s, ""
    return s[:idx], lead + s[idx:]


def _resolve_log_path(workspace: str, log_path: str | None) -> str:
    """Absolute path, or a workspace-relative one; parent dir is created.

    An absolute caller path is honored as-is (the log must outlive the
    workspace if the user asked for it); anything else resolves inside the
    workspace. When omitted, a sanitized name under the default dir.
    """
    log_path = (log_path or "").strip()
    if log_path:
        p = log_path
        if not os.path.isabs(p):
            p = os.path.join(workspace or ".", p)
    else:
        stem = re.sub(r"\W", "_", (workspace or "").strip().replace(os.sep, "_"))[:40]
        stem = stem or "detached"
        p = os.path.join(workspace or ".", _DEFAULT_LOG_DIR,
                         f"{stem}-{uuid.uuid4().hex[:8]}.log")

    parent = os.path.dirname(p) or "."
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError:  # noqa: BLE001 - fall back to the caller's path as-is
        pass
    return p


_spawn_seq = 0  # per-spawn identity for the watcher's claim key (below)


def _record(pid, *, command, cwd, log_path, conversation_id,
            run_generation=None, unattended_stamp: bool = False) -> dict:
    global _spawn_seq
    _spawn_seq += 1
    entry = {
        "pid": pid,
        "spawn_id": _spawn_seq,
        "command": command,
        "cwd": cwd,
        "log_path": log_path,
        "started": time.time(),
        "create_time": _create_time(pid),
        "conversation_id": conversation_id,
        "run_generation": run_generation,
        # #1441: the spawning run's posture. A scheduled fire's spawns
        # carry the stamp; the watcher stamps their queued notices with
        # it, and a LATER scheduled fire's drain refuses to persist them
        # as model input (the generation filter alone cannot: the fire
        # keeps the generation under the #1421 exemption).
        "unattended_stamp": bool(unattended_stamp),
    }
    with _lock:
        _REGISTRY[pid] = entry
    return entry


def _recorded(pid) -> dict | None:
    with _lock:
        return _REGISTRY.get(pid)


def _still_ours(pid, create_time) -> bool:
    """Is this PID alive AND still the process we spawned?

    ``_alive`` alone is not enough: Windows reuses PIDs, so a spawned server
    that exited can be replaced by an unrelated program, and the registry row
    would then report that stranger as a live detached process -- showing a
    stale command and log path. The PID must also still have the creation time
    recorded at spawn (the same identity check stop_process uses before it
    kills). A row whose PID is alive but is no longer ours is dead.
    """
    return bool(_alive(pid)) and _same_process(pid, create_time)


def _prune_dead() -> None:
    """Drop registry rows whose process is gone, so the list never accumulates
    dead entries (used by list_processes; keeps the registry honest). A row
    whose PID was reused by a different process is dropped too -- it is not
    alive as *our* process.

    Issue #1105: a pruned row's exit is not lost -- it moves to ``_pending``
    for the watcher's next sweep to claim and deliver. Without the hand-off
    the list read would eat the completion before the watcher ever saw it.
    Rows that stop_process already claimed are marked ``stopped`` and drop
    silently: the caller asked for the stop, so a completion notice would be
    noise."""
    stale = [
        (pid, entry) for pid, entry in list(_REGISTRY.items())
        if not _still_ours(pid, entry.get("create_time"))
    ]
    if stale:
        with _lock:
            for pid, entry in stale:
                # A row a stop_process is still killing is RETAINED until
                # the kill outcome is known (review #1112): a prune that
                # drops it mid-kill loses the row, and when the kill then
                # fails the mark-clearing has nothing to restore -- the
                # process runs on, unnotified forever. stop_process's own
                # pop is the outcome handler.
                if entry.get("stopping"):
                    continue
                _REGISTRY.pop(pid, None)
                # The pending handler honors the mark (review #1112): a
                # claimed row never hands its exit over for delivery.
                if entry.get("stopped") or not entry.get("conversation_id"):
                    continue
                # A reused-PID row (alive but no longer ours) is stale, not
                # an exit: dropped without a completion hand-off.
                if _alive(pid):
                    continue
                _pending.append(entry)
                while len(_pending) > _PENDING_CAP:
                    _pending.pop(0)


async def _wait_for_port(port: int, timeout: float, proc=None) -> bool:
    """Report ready only after 127.0.0.1:port accepts a connection.

    Uses ``asyncio.open_connection`` (which works on every platform, including
    Windows' ProactorEventLoop where ``loop.connect_ex`` does not exist) with
    an ``asyncio.wait_for`` guard so a dead port can never hang the tool past
    its timeout. When ``proc`` is passed, stop polling the moment it exits
    (the port may belong to a stale server): the caller then reports not-ready
    with the real exit code, not a false ready.
    """
    deadline = time.monotonic() + timeout
    while True:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port),
                                   timeout=min(0.5, max(0.1, timeout)))
            return True
        except (OSError, asyncio.TimeoutError):
            pass
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_READINESS_POLL_INTERVAL)


# Notification-tail bounds: at most this many bytes are read from the end of
# the log, and the text embedded in a notification is capped on top of the
# line count -- a huge log, or one gigantic line, cannot bloat the watcher or
# the transcript (review #1112).
_TAIL_READ_BYTES = 256 * 1024
_TAIL_TEXT_CAP = 8192


def _log_tail_sync(path: str, lines: int = NOTIFY_TAIL_LINES) -> str:
    """Byte-bounded tail of ``path``: exactly ``_TAIL_READ_BYTES`` from the
    end of the file (one fixed-size read, so a log that grows mid-read
    cannot push the read past the bound), never a full-file read.

    A leading partial line is dropped only when it is really partial (the
    window started before a line break); a file whose last line is longer
    than the whole window keeps its end -- discarding a long final line
    would report the log as empty (review #1112)."""
    try:
        # Binary read: the window is measured in bytes and decoded here, so
        # a log without a trailing newline (or a single giant line) never
        # trips a text-mode readline that swallows the whole tail.
        with open(path, "rb") as fh:
            try:
                size = fh.seek(0, os.SEEK_END)
                start = max(0, size - _TAIL_READ_BYTES)
                fh.seek(start)
                data = fh.read(_TAIL_READ_BYTES).decode("utf-8", "replace")
            except OSError:
                return ""
        if start > 0:
            if "\n" in data:
                # The window began inside a line: drop that partial first
                # line -- but only when a SECOND break proves a real line
                # follows it. A window whose only break is at the very end
                # is the tail of a single long final line (its own newline
                # landed exactly on the boundary); dropping it would report
                # the log as empty (review #1112).
                head, sep, rest = data.partition("\n")
                if rest and "\n" in rest:
                    data = rest
            # Trailing newline stripped on the text path before too, and
            # the cap counts text, not the line break.
            data = data.rstrip("\r\n")
        # The last ``lines`` lines of the window (the notification's
        # line-count bound, on top of the byte and text caps).
        data = "".join(data.splitlines(keepends=True)[-lines:]).rstrip("\r\n")
    except OSError:
        return ""
    if len(data) > _TAIL_TEXT_CAP:
        data = "...\n" + data[-_TAIL_TEXT_CAP:]
    return data


async def _log_tail(path: str, lines: int = NOTIFY_TAIL_LINES) -> str:
    """The watcher-path tail: same bounded read as ``_log_tail_sync`` but
    off the event loop (the notification text is built inside ``_sweep_once``)."""
    return await asyncio.to_thread(_log_tail_sync, path, lines)


async def spawn_detached(
    workspace: str,
    command: str = "",
    log_path: str = "",
    cwd: str = "",
    ready_port: int | None = None,
    timeout_seconds: int = 10,
    conversation_id: int | None = None,
    scheduled: bool = False,
) -> dict:
    """Spawn ``command`` detached so it outlives the tool call and the backend.

    No job object, stdin devnull, stdout/stderr to a log file, no inherited
    pipe. Returns the PID and log path; with ``ready_port`` the call blocks
    until the port accepts a connection or the timeout expires.

    ``scheduled`` (#1441): the spawning run is an unattended scheduled
    fire. The registry row carries the unattended stamp, and the notice
    the watcher delivers for this spawn is stamped with it too -- a later
    scheduled fire's boundary drain refuses to persist it as model input.
    """
    if not command or not str(command).strip():
        return {"error": "command is required: the command line to launch detached"}

    cwd = _display_cwd((cwd or "").strip() or workspace or ".")
    timeout = max(0.1, min(float(timeout_seconds or 10), 120))

    pid = _find_duplicate(str(command), str(cwd))
    if pid is not None:
        return {
            "error": (
                f"already running: a process launched with the same command "
                f"(pid {pid}) is alive. Stop it before starting another."
            ),
            "pid": pid,
            "started": False,
        }

    log_file = _resolve_log_path(workspace, log_path)
    # Validate non-empty via the split, but on Windows pass the caller's
    # command string straight to Popen: CreateProcess parses the caller's own
    # quoting, so quoted paths and args land intact (a posix=False shlex split
    # would leave the quote characters in, which list2cmdline would then
    # double-escape). On POSIX, argv (already split and quoted-honoured) is
    # passed to Popen as a list.
    _split(str(command))  # still validates non-empty
    argv = str(command) if os.name == "nt" else _split(str(command))
    try:
        fh = open(log_file, "ab", buffering=0)
    except OSError as e:
        return {"error": f"cannot open log file {log_file!r}: {e}", "started": False}

    env = dict(os.environ)
    # Resolve a bare launcher name (npm, npx, vite) that CreateProcess would
    # not find: it appends only .exe, never PATHEXT, so npm.cmd / npx.cmd shims
    # raise FileNotFoundError. Apply PATHEXT resolution here and keep the name
    # unchanged when which finds nothing, so the missing-program error still
    # reports. On POSIX, argv is already resolved, so this is a no-op.
    if os.name == "nt":
        argv0, rest = _split_launcher(argv)
        resolved = shutil.which(argv0, path=env.get("PATH")) if argv0 else None
        if resolved and os.path.isfile(resolved):
            # Quote the resolved executable as its own token whenever it
            # contains a space: CreateProcess splits an unquoted command line
            # at whitespace, so C:\Program Files\...\npm.cmd would otherwise
            # resolve to the first existing prefix (C:\Program.exe) or fail.
            # The argument suffix is preserved byte-for-byte.
            exe = f'"{resolved}"' if " " in resolved else resolved
            argv = exe + rest
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=fh,
            env=env,
            creationflags=_DETACH_FLAGS,
            close_fds=True,
            start_new_session=(os.name != "nt"),
        )
    except Exception as e:  # noqa: BLE001
        fh.close()
        return {"error": f"{type(e).__name__}: {e}", "started": False}
    finally:
        fh.close()

    _record(proc.pid, command=str(command), cwd=str(cwd),
            log_path=log_file, conversation_id=conversation_id,
            run_generation=_generation_of(conversation_id) if conversation_id else None,
            unattended_stamp=scheduled)

    log.info("spawn_detached pid=%s cmd=%s log=%s", proc.pid, str(command), log_file)

    if ready_port is not None:
        ready = await _wait_for_port(int(ready_port), timeout, proc)
        if not ready:
            return {
                "pid": proc.pid,
                "started": True,
                "log_path": log_file,
                "ready": False,
                "exit_code": proc.poll(),
                "error": (
                    f"port {int(ready_port)} did not accept a connection within "
                    f"{timeout:g}s; tail of {log_file}:"
                ),
                "log_tail": _log_tail_sync(log_file),
            }

    return {
        "pid": proc.pid,
        "started": True,
        "log_path": log_file,
        "cwd": str(cwd),
        "ready": True,
    }


def _kill_tree(pid, *, getpgid=None, killpg=None, kill=None) -> bool:
    """Kill a detached process (its tree on Windows, its group on POSIX).

    Returns True when the kill command reported success. Never raises.

    POSIX guard: a detached child gets its own session (``start_new_session``
    in spawn_detached), so its process group normally differs from the
    backend's. When the recorded PID's group MATCHES our own group, the PID is
    not a detached child -- the registry is advisory, so a stale row can name
    anything -- and ``killpg`` would kill the backend itself. This is not
    hypothetical: a test that recorded a child spawned without its own session
    took the whole CI runner down, the "Run tests" step never concluding. In
    that case kill the single PID, never the group.

    The three os functions are injectable so the branch is testable on any
    host, including Windows CI, where the POSIX path never executes natively.
    """
    getpgid = getpgid or getattr(os, "getpgid", None)
    killpg = killpg or getattr(os, "killpg", None)
    kill = kill or getattr(os, "kill", None)
    if os.name == "nt":
        try:
            res = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(int(pid))],
                capture_output=True, text=True, timeout=15,
            )
            return res.returncode == 0
        except Exception:  # noqa: BLE001
            return False
    if getpgid is None or killpg is None or kill is None:
        return False
    try:
        pgid = getpgid(int(pid))
        if pgid != getpgid(0):
            killpg(pgid, 9)
        else:
            kill(int(pid), 9)
        return True
    except Exception:  # noqa: BLE001
        return False


async def stop_process(workspace, pid, conversation_id=None,
                       scheduled=False) -> dict:
    """Kill a process the backend recorded as agent-spawned (tree, not root).

    Refuses any PID absent from the registry: stopping by PID kills an
    arbitrary process, so the registry is the gate. ``conversation_id``
    and ``scheduled`` are the dispatch funnel's injections (#303/#1441);
    this executor reads neither -- the stop posture belongs to the
    registry row, not the caller's run.
    """
    entry = _recorded(pid)
    if entry is None:
        return {"stopped": False, "error": f"no agent-spawned process with pid {pid}"}

    # The registry trusts the PID alone, but Windows reuses PIDs. A detached
    # server that exited can be replaced by another program, so stop by PID
    # would kill an unrelated process. Prove the live PID is still the one we
    # spawned (matching creation time); a mismatch means the row is stale.
    if not _same_process(pid, entry.get("create_time")):
        with _lock:
            # Round 6: only remove the row THIS stop captured -- the
            # identity check proved the pid moved, but a new spawn can
            # already have re-registered the slot; popping by pid alone
            # would delete the replacement row.
            if _REGISTRY.get(pid) is entry:
                _REGISTRY.pop(pid, None)
        return {"stopped": False, "error": f"pid {pid} no longer belongs to the spawned process"}

    # #1105: a caller-requested stop is not a completion the conversation
    # needs to hear about -- but the flags must be set BEFORE the kill is
    # awaited: the worker thread can kill the child while we await, and a
    # watcher sweep or list prune in that window would otherwise claim,
    # deliver or drop the row while the outcome is unknown (review #1112).
    # ``stopping`` retains the row (sweep, prune) until the outcome is
    # known; ``stopped`` suppresses the notification everywhere.
    #
    # Review #1112 round 5: overlapping stops share the row. A failed kill
    # clears the marks only when NO stop is still in flight -- otherwise a
    # concurrent successful kill's row could be seen by the sweep as an
    # unmarked dead process and notified as a normal exit (the caller
    # asked for the stop). ``_stops_in_flight`` refcounts the attempts.
    entry["stopping"] = True
    entry["stopped"] = True
    entry["_stops_in_flight"] = int(entry.get("_stops_in_flight") or 0) + 1

    # _kill_tree runs taskkill (Windows) or killpg (POSIX) with a timeout, so
    # it blocks. Run it in a worker thread; keep the registry lookup, the
    # process-identity check, and the failure handling in the coroutine. This
    # route is awaited by POST /api/processes/stop, so a long kill must not
    # stall the event loop and other in-flight requests.
    #
    # Review #1112 round 5: the caller's task can be CANCELLED while the
    # kill is in flight (the turn's Stop action, a client disconnect) --
    # the worker thread finishes, but a cancelled coroutine never applies
    # the result, stranding the marks (the sweep and prune retain the row
    # forever, and a failed kill's later real exit goes unreported). The
    # kill is SHIELDED and the outcome settled by a task that survives the
    # cancellation: the caller gets its result or its CancelledError, but
    # the registry always reaches a settled state.
    kill_task = asyncio.ensure_future(asyncio.to_thread(_kill_tree, pid))

    def _settle(killed: bool) -> dict:
        """Apply the kill outcome to the row. Returns the caller's result
        dict. Runs exactly once per stop attempt, cancellation or not."""
        entry["_stops_in_flight"] = max(
            0, int(entry.get("_stops_in_flight") or 1) - 1)
        if not killed and _alive(pid):
            if entry.get("_stops_in_flight"):
                # The kill failed and the process is alive, but ANOTHER
                # stop is still in flight: keep the row and the marks --
                # that stop will settle the row. Clearing them here
                # would let the sweep see an unmarked dead row and
                # notify a normal exit for a stopped process (review
                # #1112 round 5).
                return {
                    "stopped": False,
                    "pid": int(pid),
                    "killed": False,
                    "error": "kill failed; the process is still running",
                }
            # Keep the row and refuse to report success when the kill
            # failed and the PID is still alive: the process keeps
            # running, so the row must survive (a retry can still stop
            # it, and the duplicate check still sees it). The
            # stop-in-progress mark comes off with it: the process is
            # alive and the caller never got their stop, so a later
            # real exit is a completion the conversation is still owed.
            entry["stopped"] = False
            entry["stopping"] = False
            return {
                "stopped": False,
                "pid": int(pid),
                "killed": False,
                "error": "kill failed; the process is still running",
            }
        with _lock:
            # Any path that still sees the row (a late prune, a racing
            # sweep) drops it silently: the caller asked for the stop.
            # Round 6: remove ONLY the row this stop captured -- a
            # cancelled stop can settle long after the kill, and a new
            # spawn may have re-registered the same pid by then. Popping
            # by pid alone would delete the replacement row: it would
            # vanish from the listing, be unstoppable through the
            # registry, and never notify its completion.
            if _REGISTRY.get(pid) is entry:
                _REGISTRY.pop(pid, None)
        return {
            "stopped": True,
            "pid": int(pid),
            "command": entry.get("command"),
            "killed": killed,
        }

    try:
        killed = await asyncio.shield(kill_task)
    except asyncio.CancelledError:
        # The caller is gone; the registry still owes a settled state.
        # Settle from the (still-running or finished) kill task without
        # propagating a result to anyone.
        async def _settle_after_cancel() -> None:
            try:
                _settle(await kill_task)
            except Exception:  # noqa: BLE001 - the settle must not raise
                log.exception("detached stop settle after cancel on %s "
                              "failed", pid)

        task = asyncio.ensure_future(_settle_after_cancel())
        _run_tasks.add(task)
        task.add_done_callback(_run_tasks.discard)
        raise
    return _settle(killed)


def list_processes() -> list[dict]:
    """Registry entries with live-liveness applied (for the stage-2 panel).

    A row is reported alive only if the OS still shows the PID; dead rows are
    pruned so the list does not accumulate stale entries.
    """
    _prune_dead()
    rows = []
    with _lock:
        for pid, entry in _REGISTRY.items():
            # `alive` means "alive AND still our process" -- the same
            # identity check the prune used, so a PID reused between the
            # two passes cannot be reported as a live detached process.
            rows.append({**entry, "alive": _still_ours(pid, entry.get("create_time"))})
    return rows


def processes_payload() -> dict:
    """The list shape shared by the agent-facing tool and GET /api/processes.

    One home for the contract, so the tool and the panel route can never
    disagree about what a listing looks like. ``known`` is the count the
    backend can vouch for, never a claim about every process on the machine.
    """
    rows = list_processes()
    return {"processes": rows, "known": len(rows)}


async def list_processes_tool(workspace: str = "",
                              conversation_id=None,
                              scheduled=False) -> dict:
    """Agent-facing listing of the processes this backend started (#770).

    Takes no arguments: the registry is machine-wide, not chat-scoped, so a
    listing is the same answer whichever chat asks. Liveness is applied on
    read (dead rows are pruned), so a process that has since exited does not
    come back as alive.
    """
    return processes_payload()


def _norm_cwd(cwd: str) -> str:
    """Comparison key for a working directory: normcase(normpath(cwd)).

    ``C:\\work\\app``, ``C:\\work\\app\\.`` and ``C:\\work\\app\\`` name the
    same directory, so a second spawn of the same command must be refused as a
    duplicate; normpath folds the redundant ``.``/separator components and
    normcase folds the case (Windows paths are case-insensitive; it is a no-op
    on POSIX). Used for comparison only -- the recorded/returned cwd keeps its
    caller-visible casing via ``_display_cwd``.
    """
    cwd = (cwd or "").strip()
    return os.path.normcase(os.path.normpath(cwd)) if cwd else ""


def _display_cwd(cwd: str) -> str:
    """The cwd as stored and returned: normpath form (fold ``.`` and trailing
    separators) with the caller's casing kept, so the value the model sees
    still reads like the path it passed."""
    cwd = (cwd or "").strip()
    return os.path.normpath(cwd) if cwd else ""


def _find_duplicate(command: str, cwd: str):
    """PID of an already-running registry entry launched with the same
    command *and* cwd, or None. Used to refuse stacking a duplicate on a live
    one; cwd-scoped so the same command in another project is not blocked.

    Both sides are compared as ``_norm_cwd`` keys, so equivalent spellings of
    one directory match.
    """
    key = _norm_cwd(cwd)
    with _lock:
        matches = [e for e in _REGISTRY.values()
                   if e["command"] == command and _norm_cwd(e.get("cwd") or "") == key]
    for entry in matches:
        if _still_ours(entry["pid"], entry.get("create_time")):
            return entry["pid"]
    return None


SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "spawn_detached",
            "description": (
                "Start a long-running process (a dev server, a watcher) that "
                "must survive after this tool call returns. Unlike bash/"
                "powershell, this spawns the child WITHOUT the kill-on-close "
                "Job Object, so it outlives the call and the backend. Takes a "
                "single command line (quoted as needed), a log path for "
                "stdout/stderr (omit to default it under the workspace), an "
                "optional working dir, and an optional ready_port to wait on "
                "(the call blocks until that TCP port accepts a connection, "
                "replacing a sleep-then-check). Returns the PID and log path; "
                "read the log with read_file. Use stop_process to end it. "
                # Review #1112: the task-notification promise below is a
                # LOCAL-workspace promise. get_schemas()/get_help() swap
                # this exact clause for the completion-check workflow on a
                # remote target (tools._NOTIFY_CLAUSES) -- keep the copy in
                # sync with that table.
                "You do NOT need to wait on or poll the process: when it "
                "exits, this conversation receives a task-notification "
                "message with the exit status and the log path -- detach and "
                "continue with other work, and the notification tells you "
                "when it ends."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The command line to launch (quoted as needed), e.g. 'node server.js'.",
                    },
                    "log_path": {
                        "type": "string",
                        "description": "Absolute path or workspace-relative path for stdout/stderr. Omit to default it under the workspace.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Working directory for the child (defaults to the workspace).",
                    },
                    "ready_port": {
                        "type": "integer",
                        "description": "Optional TCP port; the call blocks until it accepts a connection or the timeout expires.",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Max seconds to wait for ready_port (default 10, max 120).",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stop_process",
            "description": (
                "Stop a process this backend started with spawn_detached, "
                "killing its whole tree. Only PIDs the backend recorded can be "
                "stopped; any other PID is refused. Use the pid returned by "
                "spawn_detached."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pid": {
                        "type": "integer",
                        "description": "The pid returned by spawn_detached.",
                    },
                },
                "required": ["pid"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_processes",
            "description": (
                "List the detached processes this backend started with "
                "spawn_detached, with their PID, command, working dir, log "
                "path and whether each is still alive. Use it before "
                "starting a server to see what is already running, or to "
                "recover the PID of a process an earlier turn (or another "
                "chat) started. The list is advisory: a detached process "
                "outlives a backend restart, so a process can keep running "
                "without appearing here."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

EXECUTORS = {
    "spawn_detached": spawn_detached,
    "stop_process": stop_process,
    "list_processes": list_processes_tool,
}
