"""Owner-qualified run claims for remote-owned conversations.

This registry is deliberately separate from the local integer-keyed agent loop.
It provides identity-safe claim/query/release semantics only; it does not start
agent work, persist transcripts, or route tools.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field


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
        self._lock = asyncio.Lock()

    async def claim(self, owner_id: str, conversation_id: str) -> bool:
        """Claim one owner-qualified chat; return false if already running."""
        key = self._key(owner_id, conversation_id)
        async with self._lock:
            if key in self._runs:
                return False
            self._runs[key] = _RunState()
            return True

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
            async with self._lock:
                if key not in self._runs:
                    self._runs[key] = _RunState()
                    return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(poll_seconds)

    async def is_running(self, owner_id: str, conversation_id: str) -> bool:
        """Return whether this exact owner/chat pair has an active run."""
        key = self._key(owner_id, conversation_id)
        async with self._lock:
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
        async with self._lock:
            return [cid for (own, cid) in self._runs if own == owner_id]

    async def cancel_event(self, owner_id: str, conversation_id: str) -> asyncio.Event | None:
        """Return this run's cancellation signal, if the run is active."""
        key = self._key(owner_id, conversation_id)
        async with self._lock:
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
        async with self._lock:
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
        'nothing to settle' - the settlement skips it)."""
        async with self._lock:
            return [(key, state) for key, state in self._runs.items()]

    @staticmethod
    def _key(owner_id: str, conversation_id: str) -> tuple[str, str]:
        if not owner_id or not conversation_id:
            raise ValueError("owner_id and conversation_id must be non-empty")
        return owner_id, conversation_id


remote_runs = RemoteRunRegistry()
