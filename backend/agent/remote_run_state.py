"""Owner-qualified run claims for remote-owned conversations.

This registry is deliberately separate from the local integer-keyed agent loop.
It provides identity-safe claim/query/release semantics only; it does not start
agent work, persist transcripts, or route tools.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class _RunState:
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    # #1223 review (Major): the driver task and its owning loop, recorded
    # when the endpoint starts the driver. Shutdown settlement enumerates
    # the claim registry and cancels each driver ON ITS OWNING LOOP -
    # the endpoint's handle was previously discarded, so a remote client
    # that disconnected before the durable commit raced the service
    # teardown.
    task: "asyncio.Task | None" = None
    loop: "asyncio.AbstractEventLoop | None" = None


class RemoteRunRegistry:
    """In-process run state keyed by stable owner ID and opaque chat ID.

    Owner and conversation IDs are strings to preserve their exact wire identity.
    A given owner/chat pair may have at most one active run. Different owners
    may independently run chats that happen to have the same conversation ID.
    """

    def __init__(self) -> None:
        self._runs: dict[tuple[str, str], _RunState] = {}
        # #1223 review round 3 (Major): the lock is a THREADING lock, not
        # an asyncio.Lock. The registry is module-level (created at import,
        # before any loop exists) and BOTH loops touch it: the primary loop
        # runs shutdown settlement, the LAN listener's own loop runs
        # api_remote_device_turn's claim/release. An asyncio.Lock is bound
        # to whichever loop first awaits it - under contention a waiter's
        # completion crosses loops through a future that is not
        # thread-safe, so the settlement's snapshot can hang or raise.
        # Every critical section below is a plain synchronous dict
        # operation with NO await inside, so the public methods stay
        # async (callers unchanged) while the lock itself works from any
        # thread. The methods are serialized on the GIL by construction:
        # no other coroutine can interleave between two sync statements.
        self._lock = threading.Lock()
        # #1223 review round 3 (bot follow-up, Major): the shutdown
        # gate provider, stored by begin_settlement() under the lock.
        # publish_driver re-reads it under the SAME lock: a settlement
        # that flipped the gate between admit() and the publish makes
        # the publish refuse (pop the claim, cancel the not-yet-started
        # task) instead of leaving a driver the snapshot missed. None
        # until the first settlement: no shutdown coordination
        # requested, the publish is free.
        self._gate_closed: Callable[[], bool] | None = None

    async def claim(self, owner_id: str, conversation_id: str) -> bool:
        """Claim one owner-qualified chat; return false if already running."""
        key = self._key(owner_id, conversation_id)
        with self._lock:
            if key in self._runs:
                return False
            self._runs[key] = _RunState()
            return True

    async def admit(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        gate_closed: Callable[[], bool],
        grace_seconds: float = 2.0,
        poll_seconds: float = 0.1,
    ) -> bool:
        """Claim-or-refuse, atomic with the shutdown gate (#1223 review
        round 3, Major: the cross-loop admission/settlement race).

        The old shape checked the teardown gate and claimed in separate
        steps: a LAN request could pass the gate (not yet tearing down),
        the primary loop could flip the gate and snapshot the claims
        while the request's driver did not exist yet (task still None -
        the snapshot skips it), and the request then published a driver
        that escaped settlement entirely. This method collapses the
        decision into ONE critical section: either

        - the gate is open and the claim is free -> the caller MUST
          publish its driver synchronously right after (no await before
          the publish), and the settlement's snapshot - which runs
          behind the SAME lock after the gate flag - sees the driver; or
        - the gate is closed (or the slot is busy past the grace window)
          -> False; nothing was claimed, nothing to release.

        The grace poll for a briefly-held stale claim stays OUTSIDE the
        lock (a poll must not block every other thread's claim), but
        every re-check re-reads the gate too: a shutdown landing mid-
        grace refuses instead of claiming.
        """
        key = self._key(owner_id, conversation_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, grace_seconds)
        while True:
            with self._lock:
                if not gate_closed() and key not in self._runs:
                    self._runs[key] = _RunState()
                    return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(poll_seconds)

    def publish_driver(self, owner_id: str, conversation_id: str,
                       task: "asyncio.Task", loop_ref: "asyncio.AbstractEventLoop") -> bool:
        """Record the driver task on the claim, synchronously (#1223
        review round 3): the caller has just been through admit() and
        must publish with NO await between admission and here - the
        settlement's snapshot runs behind this same lock, so the
        driver either lands before the snapshot (settlement settles
        it) or never (the gate refused). Returns False when the claim
        is gone (best-effort; settlement skips a None task anyway).

        #1223 review round 3 (bot follow-up, Major): the gate re-check.
        admit() released the lock before the driver task existed, so a
        settlement could flip the gate, snapshot the still-None claim
        and move on - then the publish lands a driver nobody settles.
        begin_settlement() now stores the gate provider under the lock;
        the re-check below reads it under the SAME lock. Closed gate
        here means the settlement's snapshot already passed this claim:
        pop the claim (nothing else releases it - the task never ran
        its first step), cancel the not-yet-started task, and return
        False so the caller refuses cleanly instead of stranding the
        run outside settlement."""
        key = self._key(owner_id, conversation_id)
        with self._lock:
            state = self._runs.get(key)
            if state is None:
                return False
            if self._gate_closed is not None and self._gate_closed():
                self._runs.pop(key, None)
                try:
                    task.cancel()
                except Exception:  # noqa: BLE001 - refusal must never raise
                    pass
                return False
            state.task = task
            state.loop = loop_ref
            return True

    def begin_settlement(self, *, gate_closed: Callable[[], bool] | None = None) -> None:
        """Flip the shutdown gate INSIDE the registry lock and hand the
        lock back for the snapshot (#1223 review round 3, Major).

        The gate flag and the snapshot must be ONE atomic step against
        the admission path: a request whose admit() ran before the flip
        publishes its driver before this method's lock section can
        complete, so the snapshot (taken by the caller immediately
        after, behind the same lock discipline) sees it. A request whose
        admit() runs after sees the closed gate and refuses. There is
        no window left where a request passed the gate, the snapshot
        missed the claim, and the driver then started.

        #1223 review round 3 (bot follow-up, Major): the gate provider
        is stored under the SAME lock as the flip. admit() released the
        lock before the driver task existed, so a settlement could flip
        the gate, snapshot the still-None claim, and move on - then the
        request's publish_driver landed a driver nobody settles. The
        stored provider lets publish_driver re-read the gate under the
        lock and refuse (pop the claim, cancel the task) instead.
        ``gate_closed`` is the caller's gate (main.teardown_started);
        None keeps the pre-provider shape (no gate coordination).
        """
        with self._lock:
            from backend.main import mark_teardown_started

            mark_teardown_started()
            self._gate_closed = gate_closed

    async def snapshot_for_settlement(self) -> list[tuple[tuple[str, str], _RunState]]:
        """The settlement's snapshot: the claims as they stand AFTER
        begin_settlement() flipped the gate. The caller takes this right
        after begin_settlement() returns; both run behind the same
        threading lock, so no admit() can slip a claim in between."""
        with self._lock:
            return [(key, state) for key, state in self._runs.items()]

    async def claim_with_grace(
        self,
        owner_id: str,
        conversation_id: str,
        grace_seconds: float = 2.0,
        poll_seconds: float = 0.1,
    ) -> bool:
        """Acquire the slot, tolerating a briefly-held stale claim.

        The turn handler (main.py, api_remote_device_turn) claims BEFORE it
        builds the stream response, so a just-finished or client-abandoned
        turn whose stream generator has not finished tearing down still
        holds the slot for a moment. That window is transient: the
        generator's finally (or the loop's asyncgen aclose hook) releases
        it within milliseconds to a few seconds. Poll inside the grace
        window instead of refusing a fresh send with a 409 the client
        cannot explain; refuse once the grace is spent, so a genuinely
        live run still gets a clean 409.
        """
        key = self._key(owner_id, conversation_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, grace_seconds)
        while True:
            with self._lock:
                if key not in self._runs:
                    self._runs[key] = _RunState()
                    return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(poll_seconds)

    async def is_running(self, owner_id: str, conversation_id: str) -> bool:
        """Return whether this exact owner/chat pair has an active run."""
        key = self._key(owner_id, conversation_id)
        with self._lock:
            return key in self._runs

    async def running_convs(self, owner_id: str) -> list[str]:
        """Return the conversation IDs this owner has mid-turn.

        The sidebar's run-state parity (issue #457) needs a coarse truth the
        local stream cannot provide: a turn started on another window, after an
        app restart, or with the transcript dialog closed still has to show the
        yellow tracer on the device's rows. One scan answers every chat on the
        device, keyed per conversation so a finished bar can be derived on the
        frontend by the running->not-running transition on that exact row.
        """
        with self._lock:
            return [cid for (own, cid) in self._runs if own == owner_id]

    async def cancel_event(self, owner_id: str, conversation_id: str) -> asyncio.Event | None:
        """Return this run's cancellation signal, if the run is active."""
        key = self._key(owner_id, conversation_id)
        with self._lock:
            state = self._runs.get(key)
            return state.cancel_event if state else None

    async def cancel(self, owner_id: str, conversation_id: str) -> bool:
        """Signal cancellation for exactly one owner/chat pair."""
        event = await self.cancel_event(owner_id, conversation_id)
        if event is None:
            return False
        event.set()
        return True

    async def release(self, owner_id: str, conversation_id: str) -> bool:
        """Release a claim; return false if it was not active."""
        key = self._key(owner_id, conversation_id)
        with self._lock:
            return self._runs.pop(key, None) is not None

    async def driver_entries(self) -> list[tuple[tuple[str, str], "_RunState"]]:
        """Snapshot of the live claims with their driver state (#1223
        review, shutdown settlement). The claim paths mutate ``self._runs``
        under ``self._lock`` (claim, claim_with_grace, release), so an
        unlocked comprehension could raise ``RuntimeError: dictionary
        changed size during iteration`` when a release lands mid-snapshot
        - and the settlement's snapshot call runs BEFORE its try block,
        so that error would stop shutdown before service cleanup. The
        copy happens under the lock instead (a None task/loop still means
        'nothing to settle' - the settlement skips it). The lock is the
        threading lock (see __init__): the snapshot runs on the primary
        loop while LAN-thread claims release on the LAN loop."""
        with self._lock:
            return [(key, state) for key, state in self._runs.items()]

    @staticmethod
    def _key(owner_id: str, conversation_id: str) -> tuple[str, str]:
        if not owner_id or not conversation_id:
            raise ValueError("owner_id and conversation_id must be non-empty")
        return owner_id, conversation_id


remote_runs = RemoteRunRegistry()
