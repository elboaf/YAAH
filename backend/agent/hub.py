"""#1182: the run event hub - one fan-out point for every run's live events.

The settled design (grill round 2026-12-11): every run path (interactive
turns, scheduled fires, remote turns) funnels its UI events through one
async generator; ONE tap here publishes each event to every WebSocket
client that subscribed to the conversation. The socket is a LIVE-TAIL
channel only: a client that missed events while its socket was down
catches up from the existing tape buffer over REST - the hub never
replays.

The hub is process-local (like _running_convs and the tape buffers):
runs live in this process, so their events fan out from this process.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import logging
import uuid

log = logging.getLogger(__name__)

# #1182 review round 14 (CodeRabbit, "Keep tape sequence IDs scoped to
# a backend instance"): the tape sequences are process-memory, so a
# backend restart starts them at 0 while a client's delivered-sequence
# watermark survives in the page - the next run's frames at or below
# the old watermark would be discarded and the run would render dead
# until a page reload. The epoch names THIS process instance: every
# tape-carrying frame and every subscribe ack carries it, and a client
# resets both cursors when it changes (catching up from the retained
# tape). YAAH_BACKEND_EPOCH overrides for a test seam; otherwise a
# per-process UUID (stable for the process lifetime, unique across
# restarts).
BACKEND_EPOCH = os.environ.get("YAAH_BACKEND_EPOCH") or str(uuid.uuid4())

# conversation key -> open client sessions subscribed to it (a list: a
# session is a dict with a "send" coroutine callable, its owning event
# loop, and an optional "close" callable, so unhashable). Duplicates
# are impossible: subscribe() checks. drop_session() removes a session
# from every registration.
#
# #1203 (ADR-0036): the key namespace is INT conversation ids (local
# chats, scheduled fires) PLUS owner-qualified STRINGS for remote-owned
# conversations ("remote:<owner_id>:<conversation_id>"). A remote turn's
# bare conversation id (often a plain number like "7") must NEVER enter
# the int namespace: it would collide with LOCAL conversation 7 and leak
# the turn's events to its subscribers (the #1182 review's cross-owner
# leak). The remote path always publishes under the qualified string
# (remote_hub_key), so the two namespaces cannot meet.
_subscribers: dict[object, list] = {}


def remote_hub_key(owner_id: str, conversation_id: str) -> str:
    """The hub key for a remote-owned conversation, owner-qualified.

    The single place the qualified shape is minted: the remote driver,
    the WS subscribe validation, and the tape endpoint all build their
    keys through here so the namespace cannot drift (ADR-0036 #1203).
    """
    return f"remote:{owner_id}:{conversation_id}"


def is_remote_hub_key(key) -> bool:
    """True for an owner-qualified remote hub key (the string namespace)."""
    if not isinstance(key, str) or not key.startswith("remote:"):
        return False
    parts = key.split(":")
    return len(parts) == 3 and bool(parts[1]) and bool(parts[2])

# Hub state lock: guards the subscription lists and each session's
# delivery-gate bookkeeping. fanout_line reads the subscriber list under
# it (a concurrent unsubscribe must never tear a list mid-iteration),
# and revoke_session's callback takes it to cut a revoked socket.
_state_lock = threading.Lock()

# Bound on one send: a client that stops reading must never wedge the
# fan-out of every other client. The route wraps ws.send in this timeout.
SEND_TIMEOUT_S = 5.0

# How often _fanout_line re-checks a session's delivery gate at most.
# The gate is a cheap map lookup, but a busy conversation must not
# serialize on the hub's state lock per event.
GATE_CHECK_INTERVAL_S = 1.0


def _hub_key(conversation_id) -> object:
    """Normalize a conversation id to its hub key.

    Int ids (local conversations, scheduled fires) stay ints; an
    owner-qualified remote string ("remote:<owner>:<conv>") passes
    through untouched; anything else (a non-numeric id that is not a
    qualified remote key) becomes a sentinel that no run path publishes
    under, so the caller's fan-out/subscribe lands on an empty
    registration instead of a cross-owner collision (#1182 review).
    """
    if isinstance(conversation_id, str):
        if is_remote_hub_key(conversation_id):
            return conversation_id
        # A bare remote id (or any other non-numeric string) must NOT
        # enter the int namespace and must NOT guess a qualified one.
        return f"__unrouted__:{conversation_id}"
    try:
        return int(conversation_id)
    except (TypeError, ValueError):
        return f"__unrouted__:{conversation_id}"


def subscribe(conversation_id, session) -> None:
    key = _hub_key(conversation_id)
    with _state_lock:
        subs = _subscribers.setdefault(key, [])
        if session not in subs:
            subs.append(session)
        _gate_touch(session)


def unsubscribe(conversation_id, session) -> None:
    with _state_lock:
        _unsubscribe_locked(_hub_key(conversation_id), session)


def _unsubscribe_locked(key: object, session) -> None:
    """Caller must hold _state_lock; `key` is a NORMALIZED hub key."""
    subs = _subscribers.get(key)
    if subs is None:
        return
    if session in subs:
        subs.remove(session)
    if not subs:
        _subscribers.pop(key, None)


def drop_session(session) -> None:
    """Remove a session from EVERY conversation registration it holds.

    The route registers one session under many conversation ids, so a
    send failure or a disconnect must clean up socket-wide: relying on
    any single conversation id would leave the dead socket subscribed
    (and later events would keep scheduling sends for it).
    """
    with _state_lock:
        for cid in list(_subscribers.keys()):
            _unsubscribe_locked(cid, session)


def _gate_touch(session) -> None:
    """Start the gate re-check window for a session (subscribe time).

    The first delivery after a subscribe is always gated; later
    deliveries re-check at most every GATE_CHECK_INTERVAL_S.
    """
    session["_gate_checked"] = 0.0


def _close_async(session) -> None:
    """Best-effort socket close after a drop; NEVER block the caller.

    The session's close callable awaits websocket.close(), which is
    bound to the session's owning loop. Calling it synchronously from a
    foreign thread deadlocks (the owner loop is busy waiting on the
    caller), so the close is ALWAYS handed to the owner loop via
    run_coroutine_threadsafe, without waiting for it: the gate already
    cut delivery, the close only ends the client's wait. A caller that
    is already ON the owner loop schedules it as a task instead.
    """
    close = session.get("close")
    if close is None:
        return
    owner = session.get("loop")
    try:
        if owner is not None and not owner.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is owner:
                # Same loop (the in-loop delivery gate): schedule.
                owner.create_task(_await_close(close))
            else:
                asyncio.run_coroutine_threadsafe(_await_close(close), owner)
        else:
            # No owner loop (test sessions, closed loops): call inline.
            result = close()
            if asyncio.iscoroutine(result):
                result.close()
    except Exception:  # noqa: BLE001 - the gate already cut delivery
        pass


async def _await_close(close) -> None:
    try:
        await close()
    except Exception:  # noqa: BLE001 - best-effort close
        pass


def revoke_session(session) -> None:
    """Cut a session's feed the moment its authorization is revoked.

    A client that sends no further subscribe frame must not keep
    receiving events for its existing subscriptions (#1182 review):
    the delivery gate is tripped now, every scheduled send checks it,
    and the socket is closed so the client sees the disconnect.
    """
    with _state_lock:
        session["_revoked"] = True
    drop_session(session)
    _close_async(session)


def subscriber_count(conversation_id) -> int:
    return len(_subscribers.get(_hub_key(conversation_id), ()))


# The per-conversation tape cursor (#1182 review round 10): every event
# the fan-out tap publishes also lands on the tape (scheduler
# ._tape_append), and the cursor is the tape sequence the event carries -
# the SAME cumulative sequence number the tape poll reports as its
# resume offset. The reconnect catch-up polls with this value instead of
# a locally guessed one, so live frames and catch-up drains can never
# overlap: everything the socket already delivered has a cursor the
# next pull resumes from.
_tape_seqs: dict[object, int] = {}


def note_tape_seq(conversation_id, seq) -> None:
    """Advance the conversation's tape cursor to `seq`.

    Called by the tape writers right after each append (the value the
    writer read off the buffer), so the cursor is the sequence the
    buffer itself assigned - not a client-side guess. A non-positive
    value is ignored: the cursor only ever moves forward to a real
    tape index. The key goes through the same normalization as the
    subscription registry (#1203): int ids stay ints, owner-qualified
    remote strings pass through, anything else lands on the unrouted
    sentinel (a cursor nobody can ever read).
    """
    try:
        s = int(seq)
    except (TypeError, ValueError):
        return
    if s <= 0:
        return
    key = _hub_key(conversation_id)
    with _state_lock:
        cur = _tape_seqs.get(key, 0)
        if s > cur:
            _tape_seqs[key] = s


def tape_cursor(conversation_id) -> int:
    """The conversation's last-delivered tape sequence (0 = none)."""
    key = _hub_key(conversation_id)
    with _state_lock:
        return _tape_seqs.get(key, 0)


def purge_conversation(conversation_id) -> None:
    """Drop this conversation's tape cursor after the row was deleted
    (#1417): the cursor is keyed by conversation id and never purged on
    the delete path, so a deleted chat's entry survives for the process
    lifetime - and ``note_tape_seq`` is a one-way ratchet, so a reused
    rowid would inherit the dead conversation's baseline and silently
    drop the fresh conversation's early tape events for reconnecting
    clients. The key goes through the same normalization as
    ``note_tape_seq``/``tape_cursor`` (#1203), locked like every other
    cursor mutation."""
    key = _hub_key(conversation_id)
    with _state_lock:
        _tape_seqs.pop(key, None)


def _parse_event(line: str) -> dict | None:
    try:
        ev = json.loads(line)
    except (ValueError, TypeError):
        return None
    return ev if isinstance(ev, dict) else None


def fanout_line(conversation_id, event) -> None:
    """Publish one run event to every subscriber of the conversation.

    `event` is either a dict or one NDJSON line (str). The key goes
    through the same normalization as the subscription registry
    (#1203): int ids route to local conversations, owner-qualified
    strings ("remote:<owner>:<conv>") route to the remote namespace,
    anything else lands on the unrouted sentinel and drops quietly
    (no subscribers can hold it). Fire-and-forget per client: a dead
    or slow client is dropped, never allowed to stall the run's
    generator."""
    key = _hub_key(conversation_id)
    if isinstance(key, str) and key.startswith("__unrouted__:"):
        return
    if isinstance(event, dict):
        line = json.dumps(event, ensure_ascii=False)
    else:
        line = event
    _fanout_line(key, line)


def _fanout_line(key: object, line: str) -> None:
    ev = _parse_event(line)
    if ev is None:
        return
    with _state_lock:
        subs = list(_subscribers.get(key) or ())
    if not subs:
        return
    # #1182 review round 12 (CodeRabbit, "tapeOffset does not advance"):
    # the tape sequence a tape-carrying frame's payload was stamped with
    # (the run loop stamps it BEFORE fan-out so the client's catch-up
    # cursor can advance past every delivered event) rides the frame
    # beside the event - the client reads frame.tape_seq, never an
    # event field.
    #
    # #1203: the frame's conversation_id echoes the hub key's OWN type -
    # an int for local conversations, the qualified string for remote
    # ones - so a client matches a frame against the identifier it
    # subscribed with, and a remote frame can never masquerade as a
    # local conversation's.
    frame = {"type": "run_event", "conversation_id": key,
             "event": ev}
    if isinstance(ev.get("tape_seq"), int):
        frame["tape_seq"] = ev.pop("tape_seq")
        # The epoch rides every stamped frame: the client's cursors are
        # only meaningful within one backend instance (see BACKEND_EPOCH).
        frame["epoch"] = BACKEND_EPOCH
    payload = json.dumps(frame, ensure_ascii=False)
    try:
        _running = asyncio.get_running_loop()
    except RuntimeError:
        log.debug("hub: no running loop; event dropped conv=%s", key)
        return
    for session in subs:
        if not _session_deliverable(session):
            continue
        # Deliver each frame on the loop that OWNS the socket. The
        # publisher runs on the primary loop; a LAN socket's send awaits
        # a Uvicorn protocol bound to the LAN server thread's loop
        # (lan_host serves it in its own thread), and awaiting that from
        # the primary loop touches a loop-bound primitive from the wrong
        # loop (a paused transport's writable Event belongs to the LAN
        # loop). The session records its owning loop at subscribe time;
        # a cross-loop delivery is scheduled onto it via
        # run_coroutine_threadsafe (its own send timeout applies there).
        owner = session.get("loop")
        if owner is not None and owner is not _running:
            try:
                asyncio.run_coroutine_threadsafe(
                    _send_guarded(session, payload), owner
                )
            except RuntimeError:
                # The owner loop is closed: drop this client - the
                # socket dies with it, and the client reconnects.
                drop_session(session)
            continue
        try:
            _running.create_task(_send_guarded(session, payload))
        except RuntimeError:
            # Loop closing under us - the run ended with the process.
            return


def _session_deliverable(session) -> bool:
    """Delivery gate: a revoked (or send-failed) session never receives.

    Checked BOTH here and inside _send_guarded: the fan-out schedules
    sends onto the owning loop, and revocation can land between the
    schedule and the send. Re-checks are throttled per session
    (GATE_CHECK_INTERVAL_S) so a busy conversation does not serialize
    on the hub lock per event. Returns False (and drops + closes the
    session) on the first failing check.
    """
    now = time.monotonic()
    if now - session.get("_gate_checked", 0.0) < GATE_CHECK_INTERVAL_S:
        return True
    with _state_lock:
        session["_gate_checked"] = now
        revoked = session.get("_revoked", False)
    if revoked:
        drop_session(session)
        _close_async(session)
        return False
    return True


async def _send_guarded(session, payload: str) -> None:
    """Deliver one frame with a send timeout; drop AND close the session
    on any failure (the client reconnects and catches up from the tape)."""
    if not _session_deliverable(session):
        return
    try:
        # A revocation landing BETWEEN the fan-out check and this send
        # is caught here: the gate is re-checked at delivery time.
        with _state_lock:
            if session.get("_revoked", False):
                return
        await asyncio.wait_for(session["send"](payload),
                               timeout=SEND_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - any send failure drops the client
        # Socket-wide cleanup: one session may be registered under many
        # conversations, and a dead socket must stop receiving all of
        # them (#1182 review round 2). Closing is part of the drop: a
        # send failure or timeout usually means the peer is gone, and a
        # half-dead socket whose route still sits in receive_text()
        # would stay "connected" while receiving nothing. close() is
        # optional (test sessions may omit it) and idempotent-ish: a
        # failure here is already covered by drop_session.
        with _state_lock:
            session["_revoked"] = True
        drop_session(session)
        close = session.get("close")
        if close is not None:
            try:
                result = close()
                if asyncio.isfuture(result) or asyncio.iscoroutine(result):
                    await asyncio.wait_for(result, timeout=SEND_TIMEOUT_S)
            except Exception:  # noqa: BLE001 - the socket is dropped anyway
                pass


def reset() -> None:
    """Test seam: drop every subscription AND every tape cursor.

    A cursor left by one test must never bleed into the next: the
    reconnect catch-up polls with it.
    """
    with _state_lock:
        _subscribers.clear()
        _tape_seqs.clear()
