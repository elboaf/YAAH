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
import logging

log = logging.getLogger(__name__)

# conversation id -> open client sessions subscribed to it (a list: a
# session is a dict with a "send" coroutine callable and the conversation
# id, so unhashable). Duplicates are impossible: subscribe() checks.
_subscribers: dict[int, list] = {}

# Bound on one send: a client that stops reading must never wedge the
# fan-out of every other client. The route wraps ws.send in this timeout.
SEND_TIMEOUT_S = 5.0


def subscribe(conversation_id: int, session) -> None:
    subs = _subscribers.setdefault(int(conversation_id), [])
    if session not in subs:
        subs.append(session)


def unsubscribe(conversation_id: int, session) -> None:
    subs = _subscribers.get(int(conversation_id))
    if subs is None:
        return
    if session in subs:
        subs.remove(session)
    if not subs:
        _subscribers.pop(int(conversation_id), None)


def subscriber_count(conversation_id: int) -> int:
    return len(_subscribers.get(int(conversation_id), ()))


def _parse_event(line: str) -> dict | None:
    try:
        ev = json.loads(line)
    except (ValueError, TypeError):
        return None
    return ev if isinstance(ev, dict) else None


def fanout_line(conversation_id, event) -> None:
    """Publish one run event to every subscriber of the conversation.

    `event` is either a dict or one NDJSON line (str); a non-numeric
    conversation id (a remote turn's owner-qualified string) coerces to
    no subscribers and drops quietly. Fire-and-forget per client: a dead
    or slow client is dropped, never allowed to stall the run's
    generator."""
    try:
        conv = int(conversation_id)
    except (TypeError, ValueError):
        return
    if isinstance(event, dict):
        line = json.dumps(event, ensure_ascii=False)
    else:
        line = event
    _fanout_line(conv, line)


def _fanout_line(conversation_id: int, line: str) -> None:
    ev = _parse_event(line)
    if ev is None:
        return
    subs = _subscribers.get(int(conversation_id))
    if not subs:
        return
    payload = json.dumps(
        {"type": "run_event", "conversation_id": int(conversation_id),
         "event": ev},
        ensure_ascii=False,
    )
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log.debug("hub: no running loop; event dropped conv=%s", conversation_id)
        return
    for session in list(subs):
        try:
            loop.create_task(_send_guarded(session, payload))
        except RuntimeError:
            # Loop closing under us - the run ended with the process.
            return


async def _send_guarded(session, payload: str) -> None:
    """Deliver one frame with a send timeout; drop the session on any
    failure (the client reconnects and catches up from the tape)."""
    try:
        await asyncio.wait_for(session["send"](payload),
                               timeout=SEND_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - any send failure drops the client
        # The session dict carries its conversation id: unsubscribe
        # exactly the registration it belongs to.
        unsubscribe(session["conversation_id"], session)


def reset() -> None:
    """Test seam: drop every subscription."""
    _subscribers.clear()
