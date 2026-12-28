"""Wake bridge (issue #688): an external event file starts chat turns.

Some agent workflows produce events nobody forwards into a YAAH chat —
today's case: an impeccable live session. Its detached poll loop appends
every bar event (pick, steer, accept) to a journal on disk, but a journal
is just a file: only a running chat turn ever acts on it, and once the
driving chat's run ends, events pile up unhandled until a human pokes the
conversation.

This module closes that loop in-process, the same way the scheduler
(issue #41) closes the time loop: an asyncio task in the FastAPI lifespan
tails a configured file, and actionable events fire a turn of the pinned
conversation via run_agent. The chat then reads the journal and answers
the events itself — the same CLI commands a live session's driving agent
already uses.

Design decisions (mirroring the scheduler's settled postures):

- Config-driven ("wake" block), enabled=False by default: zero behavior
  change for every existing install. Partial merge at the Settings API,
  like voice/remote/computer_use.
- No catch-up: the watcher starts at the file's CURRENT end (boot forgets
  history), and anything older than the debounce window collapses into
  one wake naming the count — the same skip-missed spirit as
  startup_roll_forward.
- Busy target = queue, not a second stream: if the conversation is
  mid-turn the prompt goes through the existing queue (#7) and drains at
  the next step boundary. The per-conversation run lock stays the one
  guard; the watcher never fights it.
- Signal vs noise: only event types someone must answer fire a wake
  (heartbeat "timeout" lines never do). Config "types" overrides the
  default set.
- A crash or bad config disables the bridge, never the app: every poll
  is defended, fire failures are logged, the target going missing logs
  and skips without touching the config.

v1 is config-only (no Settings UI, single source file, single target
chat) — follow-ups tracked in the issue.
"""
import asyncio
import contextlib
import itertools
import json
import logging
import os
import time

from backend.agent.config import load_config
from backend.db.database import get_conversation_meta

log = logging.getLogger("yaah.wake")

# How often the watcher looks at the file. Cheap stat + (usually) a
# short read; well under any debounce a human-perceived flow needs.
TICK_SECONDS = 1.0

# Bursts of events (a pick + its generate, several steers) collapse into
# ONE wake this many seconds after the last actionable line.
DEFAULT_DEBOUNCE_SECONDS = 3.0

# The journal's heartbeat lines would wake the chat every few seconds
# forever — they are the poll loop saying "still alive", not work.
# The spec default is everything EXCEPT these: unknown event types wake
# the chat too, so a journal the chat doesn't recognize still gets read
# and answered by the one party that can interpret it.
DEFAULT_NOISE = frozenset({"timeout"})

DEBOUNCE_MIN, DEBOUNCE_MAX = 0.0, 60.0

_watcher: "WakeFileWatcher | None" = None
_task: asyncio.Task | None = None

# Strong refs to wake-fired run tasks (asyncio holds only weak refs to
# tasks — unreferenced ones can be GC'd mid-run and vanish silently).
_run_tasks: set[asyncio.Task] = set()


def read_wake_config(cfg: dict | None = None) -> dict:
    """The sanitized "wake" block. Garbage fields sanitize to their safe
    defaults rather than poisoning the watcher every boot (same posture
    as normalize_schedule); types must be a non-empty list of non-empty
    strings to count as an override. Accepts the spec's `file` key as an
    alias of `path` (the issue text and early docs say `file`)."""
    cfg = cfg if cfg is not None else load_config()
    block = cfg.get("wake") if isinstance(cfg.get("wake"), dict) else {}
    try:
        conv_id = int(block.get("conversation_id") or 0)
    except (TypeError, ValueError):
        conv_id = 0
    try:
        debounce = float(block.get("debounce_seconds", DEFAULT_DEBOUNCE_SECONDS))
    except (TypeError, ValueError):
        debounce = DEFAULT_DEBOUNCE_SECONDS
    debounce = max(DEBOUNCE_MIN, min(DEBOUNCE_MAX, debounce))
    types = block.get("types")
    if (
        isinstance(types, list)
        and types
        and all(isinstance(t, str) and t for t in types)
    ):
        types = list(types)
    else:
        types = None
    prompt = str(block.get("prompt") or "").strip()
    return {
        "enabled": bool(block.get("enabled", False)),
        "path": str(block.get("path") or block.get("file") or "").strip(),
        "conversation_id": conv_id,
        "debounce_seconds": debounce,
        "types": types,
        "prompt": prompt,
    }


def tail_new_lines(path: str, offset: int) -> tuple[list[str], int]:
    """Complete JSON lines appended since byte `offset`, plus the new
    offset. Byte offsets on purpose (binary read + decode): text-mode
    seek() with a byte count breaks on multibyte characters mid-file.
    A trailing partial line waits for its rest — the next poll finishes
    it. errors="replace" guards a torn UTF-8 sequence at the seam."""
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read()
    except OSError:
        return [], offset
    if not data:
        return [], offset
    if not data.endswith(b"\n"):
        cut = data.rfind(b"\n")
        if cut < 0:
            return [], offset  # one partial line, no newline yet
        data = data[: cut + 1]
    # split("\n") — NOT splitlines(): JSON strings may legally contain
    # U+2028/U+2029/U+0085, and JSON.stringify / json.dumps(
    # ensure_ascii=False) emit them raw inside strings; splitlines()
    # would cut such an event in half and both fragments would fail
    # json.loads (silent drop). data is guaranteed to end with b"\n"
    # here, so the final split element is the empty remainder. A trailing
    # \r per line (CRLF journals — cmd redirection writes them too) is
    # stripped, but a lone \r never separates lines.
    lines = data.decode("utf-8", errors="replace").split("\n")[:-1]
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines], offset + len(data)


class WakeFileWatcher:
    """Tails one journal file and coalesces its actionable events into
    wakes of one target conversation. The parsing half (handle_line /
    tail_new_lines) is deliberately side-effect-free so tests can drive
    lines through without a conversation or a clock."""

    def __init__(
        self,
        path: str,
        conversation_id: int,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        types: list[str] | None = None,
        prompt: str = "",
        offset: int | None = None,
    ):
        """Pin the journal identity (file id + size) and the start offset.
        `offset=None` starts at the file's current end — boot forgets
        history (no catch-up), matching the scheduler's skip-missed
        posture; an explicit offset replays from there (tests)."""
        self.path = path
        self.conversation_id = conversation_id
        self.debounce_seconds = max(DEBOUNCE_MIN, min(DEBOUNCE_MAX, debounce_seconds))
        # None = the default noise-blocklist (everything but heartbeats);
        # an explicit list is a whitelist override.
        self.types = list(types) if types is not None else None
        self.custom_prompt = prompt.strip()
        # (dev, inode) identifies the file CONTENT for rotation/replacement
        # detection: os.stat st_ino (Linux/NTFS file ids) + st_dev catch a
        # journal deleted-and-recreated or swapped, even at equal-or-larger
        # size, where byte-size comparison alone sees nothing.
        try:
            st = os.stat(path)
            self._file_id = (st.st_dev, st.st_ino)
        except OSError:
            self._file_id = None
        try:
            self._size = os.path.getsize(path)
        except OSError:
            self._size = 0
        # Boot forgets history: without an explicit offset we start at the
        # file's current end (no catch-up on launch, like the scheduler).
        self.offset = self._size if offset is None else offset
        self._pending_count = 0
        self._last_action_at: float | None = None

    def handle_line(self, raw: str) -> str | None:
        """The event type if this line should wake the chat, else None.
        Unparseable lines never wake anything: a torn or foreign journal
        must not turn into prompt spam. Default mode is a NOISE
        blocklist (everything but heartbeats wakes the chat — the chat
        reads and answers unknown types itself); an explicit config
        `types` list narrows it to a whitelist."""
        raw = raw.strip()
        if not raw:
            return None
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(event, dict):
            return None
        etype = str(event.get("type") or "")
        if self.types is not None:
            return etype if etype in self.types else None
        if not etype or etype in DEFAULT_NOISE:
            return None
        return etype

    def prompt_for(self, count: int) -> str:
        """The wake prompt: names the journal and the contract — read the
        new events, answer each per its own _instructions, with the same
        CLI a hand-driven live session uses. Config `prompt` replaces it
        wholesale when set."""
        if self.custom_prompt:
            return self.custom_prompt
        return (
            f"[wake] {count} new event(s) in the live-session journal "
            f"{self.path}. Read the file tail, take the events since your "
            "last reply, and act on each exactly as its _instructions "
            "field directs (generate/steer/accept replies via the "
            "impeccable CLI). When no unhandled events remain, end the "
            "turn."
        )

    async def poll_once(self) -> None:
        """One look at the file: absorb new lines, fire when the debounce
        window has passed with pending events. Rotation/replacement resets
        to the new content's start; a missing file forgets its identity.
        Fires enqueue when the target chat is mid-turn (the queue drains
        at the next step boundary) — never a second concurrent stream."""
        try:
            st = os.stat(self.path)
        except OSError:
            # Missing this poll: forget the file identity so a recreated
            # journal (possibly smaller) is picked up fresh instead of
            # being seeked past until it outgrows the old offset.
            self._size = 0
            self._file_id = None
            return
        if st.st_size < self._size or self._file_id != (st.st_dev, st.st_ino):
            # Truncated, rotated, or replaced (even at equal-or-larger
            # size): start from zero on the new content, and discard the
            # stale burst — it belongs to the old generation.
            self.offset = 0
            self._pending_count = 0
            self._last_action_at = None
        self._size = st.st_size
        self._file_id = (st.st_dev, st.st_ino)
        lines, self.offset = tail_new_lines(self.path, self.offset)
        for raw_line in lines:
            if self.handle_line(raw_line):
                self._pending_count += 1
                self._last_action_at = time.monotonic()
        if (
            self._pending_count
            and self._last_action_at is not None
            and time.monotonic() - self._last_action_at >= self.debounce_seconds
        ):
            count, self._pending_count = self._pending_count, 0
            self._last_action_at = None
            await _fire_wake(self.conversation_id, self.prompt_for(count))


def _retire_lease_retry_chain(conversation_id: int,
                              chain: "int | None") -> None:
    """Retire ONE fire's retry chain when its drain reports an outcome.

    The chain’s budget entry lives in _lease_chains (a per-chain
    bookkeeping dict keyed by chain id), so overlapping fires each hold
    their own budget: a late retire from one chain never touches
    another chain's entry, and a retry that fires after its timer
    already finished still increments ITS OWN chain's count instead of
    a fresh chain's (review of PR #1439, second round: the timer's done
    callback no longer pops the budget - only a drain outcome report or
    exhaustion retires it).

    A fire whose chain id is None (it never scheduled a retry, or it
    started under no chain) carries no ownership: the retire is a
    no-op, so it can never erase another fire's pending retry chain.
    """
    if chain is None:
        return
    state = _lease_chains.pop(chain, None)
    if state is None:
        return
    # Drop the conversation's pointer only when it still points at this
    # chain - a newer chain that took the entry keeps its pointer.
    cur = _lease_retries.get(conversation_id)
    if cur is not None and cur.get("chain") == chain:
        _lease_retries.pop(conversation_id, None)


async def _fire_wake(conversation_id: int, prompt: str,
                     chain: "int | None" = None) -> str:
    """Start (or queue) one wake turn. Returns 'started' | 'queued' |
    'gone'. Idle targets get run_agent in a held-ref background task (a
    wake run is fire-and-forget, like a scheduler fire); a busy target
    gets the prompt via the queue; an idle->busy claim race is recovered
    from run_agent's kind=busy refusal by enqueueing.

    ``chain`` is the retry-chain id this fire belongs to (a retry
    re-fire carries its chain; a first fire passes None and the drain
    claims the chain the refusal created). Every budget pop in the drain
    is chain-guarded by it, so one fire landing never erases another
    fire's pending retry chain (review of PR #1439)."""
    from backend.agent import loop as loop_mod

    # Stamp this fire with the next fire id (review of PR #1439, third
    # round): the drain carries it into its refusal's chain-claim call,
    # where the exhaustion watermark decides whether the refusal may
    # start a fresh chain. EVERY fire is stamped - a retry re-fire
    # carries its chain (the watermark never gates it), but a fire
    # that started BEFORE an exhaustion must not be able to claim a
    # fresh chain even if its own chain entry was retired meanwhile.
    fire_id = next(_lease_fires_iter)

    if loop_mod.agent_is_running(conversation_id):
        loop_mod.enqueue_message(conversation_id, prompt)
        return "queued"
    # #1116: the wake path reads workspace + the scope columns
    # (_resolve_turn_scope) - all meta columns, narrow read.
    conv = await get_conversation_meta(conversation_id)
    if conv is None:
        log.warning("wake target conversation %s is gone", conversation_id)
        return "gone"
    # The target is a user chat: its pinned model/effort/sub-agent scope
    # lives on the conversation row. Resolution is owned by backend.main
    # (the same call an interactive send uses); the scheduler never needs
    # it because agent rows carry their own scope columns. Deferred import
    # — main imports this module at the lifespan, never the reverse at
    # load time.
    from backend.main import _resolve_turn_scope

    model, effort, subagent_scope = _resolve_turn_scope(conv)

    async def _drain() -> None:
        """Consume one wake-fired run's stream. The loop persists the
        transcript itself; the stream has no UI — except the kind=busy
        refusal, which is the idle->busy race signal and re-routes the
        prompt into the running turn's queue (see the comment below)."""
        try:
            async for line in loop_mod.run_agent(
                conversation_id,
                prompt,
                conv.get("workspace") or "",
                model_override=model,
                effort_override=effort,
                subagent_scope=subagent_scope,
                # #1112 review: a wake-fired turn is a continuation, not a
                # superseding user run -- no detached generation stamp, so
                # sibling spawns' completions stay eligible.
                is_wake=True,
            ):
                # Idle->busy race: the target started a turn between our
                # busy-check and the claim. run_agent refuses with a
                # non-fatal `kind: busy` event — recover the wake through
                # the queue instead of dropping the events on the floor
                # (the queue drains at the running turn's next boundary).
                # #1424: parsed match, not substring -- a tool_start's
                # model-supplied args containing the quoted shape are not
                # the refusal (same class as the #1403 review's gone fix).
                if _busy_refusal(line):
                    loop_mod.enqueue_message(conversation_id, prompt)
                    return
                # #1418: a remote edit lease held the conversation (the
                # claim gate refused with kind=claim_refused, fatal=False).
                # The run never started and the prompt was NOT persisted.
                # A plain re-queue would strand (no run is running to drain
                # the queue until the lease clears), so schedule a bounded
                # delayed retry: the lease TTL is 120s with renewals only
                # while the remote editor is active, so retrying past the
                # window lands the wake when the lease clears. Retries are
                # capped so a long-held lease cannot loop forever; past the
                # cap the loss is logged, never silent.
                if _lease_refusal(line):
                    # This fire joins the chain the refusal schedules
                    # through (a fresh chain when none exists): later
                    # pops - clean end, failure, exhaustion - are
                    # guarded by this id. The fire id rides along so a
                    # fire in flight when exhaustion hit can never
                    # claim a fresh chain (review of PR #1439, third
                    # round).
                    nonlocal chain
                    chain = _schedule_lease_retry(
                        conversation_id, prompt, chain, fire_id=fire_id)
                    return
                # #1403: the conversation was deleted between this fire's
                # meta read and the claim (#1361's conversation_gone
                # refusal). The journal events were consumed BEFORE the
                # fire, and a re-queue is pointless - a deleted id's queue
                # is purged - so the honest shape is a log line naming the
                # loss, mirroring the meta-read "is gone" warning above.
                if _gone_refusal(line):
                    log.warning("wake target conversation %s was deleted "
                                "mid-fire: the wake is gone", conversation_id)
                    return
            # #1418: the stream ended with NO refusal - this fire's turn
            # ran to its end. This fire's chain's budget is spent (the
            # wake landed). The pop is chain-guarded (review of PR
            # #1439): an overlapping fire's retry chain keeps its own
            # budget - the bound is enforced per chain, and one fire
            # landing never erases another chain's pending retries.
            _retire_lease_retry_chain(conversation_id, chain)
        except Exception:  # noqa: BLE001 — a failed wake must not kill the watcher
            # #1418: the drain failed on its own terms, not on a lease
            # refusal - this fire's chain's budget does not carry it,
            # and another chain's budget survives (chain-guarded).
            _retire_lease_retry_chain(conversation_id, chain)
            log.exception("wake-fired run on conversation %s failed", conversation_id)

    task = asyncio.create_task(_drain())
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)
    return "started"


def _busy_refusal(line: str) -> bool:
    """True when the line is the idle->busy claim refusal event: top-level
    ``type == "error"`` and ``kind == "busy"`` (#1373's refusal shape).

    A raw substring match is not enough (#1424, same class as the #1403
    review's gone fix): a ``tool_start`` event carries model-supplied
    ``args``, and args or results that happen to contain the quoted shape
    would false-positive -- the consumer would abandon the live run's
    stream and re-enqueue the wake into the still-running conversation,
    duplicating it. Parse the line and require the top-level fields.
    """
    if '"busy"' not in line:
        return False
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return False
    return ev.get("type") == "error" and ev.get("kind") == "busy"


# #1418: lease-refusal retry budget. The lease TTL is 120s (database.py's
# acquire_remote_edit_lease); a renewal extends it only while the remote
# editor stays active, so a bounded number of post-TTL attempts covers the
# honest cases (editor released, editor idle past TTL) without looping on
# a lease that is continuously renewed for hours.
LEASE_RETRY_DELAY_SECONDS = 125
LEASE_RETRY_MAX_ATTEMPTS = 3
# Conversations waiting out a lease refusal, with their retry state:
# the attempt count, the chain id (so a pop can be guarded by ownership -
# a late pop from an older chain must not erase a newer chain's budget),
# the watcher generation it was scheduled under, and its pending timer.
_lease_retries: dict[int, dict] = {}
# Per-chain budget bookkeeping (review of PR #1439, second round): each
# retry chain holds its own state entry, keyed by its chain id, so a
# chain's count survives the conversation pointer moving to a newer
# chain. _lease_chain_ids is the chain-id source.
_lease_chains: dict[int, dict] = {}
_lease_chain_ids = itertools.count(1)
# Pending retry timers, tagged with the watcher generation they belong to:
# stop_wake_watcher cancels them, so a disabled/reconfigured bridge never
# fires a stale retry turn (already-started drains keep running).
_lease_retry_tasks: set[tuple[int, int, asyncio.Task]] = set()
_watcher_generation = 0
# Per-conversation fire watermark (review of PR #1439, third round):
# every fire claims a global fire id, and exhaustion records the
# highest fire id ISSUED so far - not merely the highest id in flight
# at that moment. A fire id <= the watermark was issued before the
# exhaustion, so it may never start a fresh chain even if its own
# chain entry was already retired by a later pop (a drain held while
# another fire exhausted still carries its chain), and even if the
# drain never scheduled a retry and carries no id at all. A fire
# AFTER the watermark is a genuinely new wake and may claim a fresh
# chain. The watermark is cleared when the bridge stops: a restart is
# a new era.
_lease_fires_iter = itertools.count(1)
_exhausted_fire_watermark: dict[int, int] = {}


def _schedule_lease_retry(conversation_id: int, prompt: str,
                          chain: "int | None" = None,
                          fire_id: "int | None" = None) -> "int | None":
    """Retry one wake after the lease window instead of dropping it (#1418).

    The retry is a plain re-fire of _fire_wake: it re-resolves the scope
    and re-checks the cheap gates itself (busy -> queue, gone -> log), and
    re-enters this same recovery on another lease refusal. The prompt text
    is the only carried state - the scope lives on the conversation row.

    Returns the chain id this refusal was scheduled through (a fresh one
    when the caller passed no chain), or None when the refusal starts NO
    budget: a fire that was in flight when the conversation's retry
    budget was exhausted is not allowed to claim a fresh chain (review
    of PR #1439, third round) - its refusal is logged as lost instead.

    ``fire_id`` is the fire this refusal's drain belongs to. An explicit
    ``chain`` is authoritative and always finds its own entry; the
    watermark only gates FRESH chain claims (chain is None).
    """
    # The exhaustion watermark gates EVERY fresh chain claim, not only
    # the chain-less refusal (review of PR #1439, fourth round): the
    # watermark is raised to the highest fire id issued so far, so a
    # fire issued before the exhaustion may never claim a fresh budget
    # even when it still carries its chain id - exhaustion drops the
    # chain entries, and the old `chain is None`-only check let a held
    # drain with a live chain straight through to a fresh budget. A
    # retry re-fire carries an explicit chain from BEFORE the
    # exhaustion, so its fire id is <= the watermark too and cannot
    # resurrect a dropped entry.
    watermark = _exhausted_fire_watermark.get(conversation_id)
    if fire_id is not None and watermark is not None and fire_id <= watermark:
        log.warning("wake target conversation %s refused by a remote "
                    "edit lease after its retry budget was exhausted: "
                    "the wake is lost (no fresh budget)",
                    conversation_id)
        return None
    state = _lease_chains.get(chain) if chain is not None else None
    if state is None or state["generation"] != _watcher_generation:
        # No usable chain (or a chain from a previous watcher
        # generation): start a fresh one. A stale generation never
        # inherits its budget. The chain's entry is keyed by the chain
        # id itself (_lease_chains), never by the conversation: a
        # retry carrying its chain ALWAYS finds its own entry, even
        # after a newer chain replaced the conversation's pointer, so
        # the count is per-chain and a delayed refusal can never reset
        # it (review of PR #1439, second round).
        if fire_id is None:
            # A fire with no id (a retry re-fire stamped before this
            # module's fire-id scheme, or a direct _fire_wake call)
            # cannot be watermark-checked: it is only allowed a fresh
            # chain while no exhaustion has been recorded for this
            # conversation, so it can never ride past a bound.
            if watermark is not None:
                log.warning("wake target conversation %s refused by a "
                            "remote edit lease after its retry budget was "
                            "exhausted: the wake is lost (no fresh budget)",
                            conversation_id)
                return None
        chain = next(_lease_chain_ids)
        state = {"attempts": 0, "chain": chain, "conv": conversation_id,
                 "generation": _watcher_generation, "task": None}
        _lease_chains[chain] = state
        _lease_retries[conversation_id] = state
    state["attempts"] += 1
    attempts = state["attempts"]
    if attempts > LEASE_RETRY_MAX_ATTEMPTS:
        # Exhaustion invalidates the WHOLE conversation's retry state
        # (review of PR #1439): every pending retry timer for this
        # conversation is cancelled and every chain budget entry it
        # holds is dropped. The conversation's fire watermark is
        # raised to the HIGHEST fire id issued so far - the next id
        # minus one, not this exhausting fire's own id (review of PR
        # #1439, fourth round): a later-started fire that was already
        # in flight when the exhaustion lands carries a HIGHER id, and
        # recording only the exhausting fire's id let that drain claim
        # a fresh budget. With the issued-max watermark every fire
        # whose id was stamped before this moment - in flight or held
        # - is barred from a fresh chain (the bound holds across
        # overlapping wakes).
        _exhausted_fire_watermark[conversation_id] = max(
            _exhausted_fire_watermark.get(conversation_id, 0),
            next(_lease_fires_iter) - 1,
        )
        _cancel_conversation_retries(conversation_id)
        _retire_lease_retry_chain(conversation_id, chain)
        log.warning("wake target conversation %s refused by a remote edit "
                    "lease %s times: the wake is lost (the lease is held "
                    "continuously)", conversation_id,
                    LEASE_RETRY_MAX_ATTEMPTS)
        return chain

    async def _retry() -> None:
        try:
            await asyncio.sleep(LEASE_RETRY_DELAY_SECONDS)
        except asyncio.CancelledError:
            raise
        # A retry that fires under a NEWER watcher generation (the bridge
        # was stopped and restarted while this sleep ran) drops: the old
        # generation’s retries are invalid.
        if state["generation"] != _watcher_generation:
            return
        # _fire_wake re-checks the cheap gates itself (busy -> queue,
        # gone -> log) and re-drains with the SAME lease recovery, so a
        # retry is a plain re-fire: another lease refusal re-enters this
        # budget (the drain schedules the next retry), a cleared lease
        # starts the turn and the drain pops the budget. The outcome
        # carries no landing signal - "started" only means the drain task
        # was spawned, so it is logged, not acted on.
        try:
            outcome = await _fire_wake(conversation_id, prompt,
                                       chain=state["chain"])
        except asyncio.CancelledError:
            raise
        except Exception:
            # The re-fire failed before any drain existed (meta read /
            # scope resolution): nothing else will pop this chain’s
            # budget, so the failure is contained here - clear the
            # chain’s state and log the loss with the conversation id,
            # never silent.
            _retire_lease_retry_chain(conversation_id, state["chain"])
            log.exception("wake retry fire for conversation %s failed",
                          conversation_id)
            return
        log.info("wake retry for conversation %s (attempt %s/%s) -> %s",
                 conversation_id, attempts, LEASE_RETRY_MAX_ATTEMPTS,
                 outcome)

    task = asyncio.create_task(_retry())
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)
    state["task"] = task
    _lease_retry_tasks.add((_watcher_generation, conversation_id, task))

    def _done(t: asyncio.Task,
              _c: int = conversation_id, _s: dict = state) -> None:
        _lease_retry_tasks.discard((_s["generation"], _c, t))
        # Timer completion does NOT retire the chain's budget
        # (review of PR #1439, second round): the timer's job was only
        # to re-fire _fire_wake, whose drain reports the outcome
        # separately. _fire_wake returns right after spawning the drain
        # task, so the timer can be done while the drain has not yet
        # seen its lease refusal - popping here would erase the chain's
        # count and let that refusal start a FRESH budget, bypassing
        # the bound. The chain entry is retired only when a drain
        # reports an outcome (_retire_lease_retry_chain) or exhaustion
        # cancels the conversation's timers and entries.

    task.add_done_callback(_done)


def _cancel_conversation_retries(conversation_id: int) -> None:
    """Cancel every pending retry timer scheduled for a conversation and
    drop every chain budget entry it holds (#1418 review, PR #1439):
    exhaustion means the lease is held continuously, so the pending
    timers - possibly from an overlapping fire's chain - must not fire
    (and their chains' budgets must not survive to reset a fresh chain's
    count) past it. The timers' done callbacks no longer retire the
    chains (a timer finishing says nothing about the drain's outcome),
    so the entries are dropped HERE, by the exhausting fire that owns
    the invalidation."""
    for _gen, cid, task in list(_lease_retry_tasks):
        if cid == conversation_id and not task.done():
            task.cancel()
    for chain, state in list(_lease_chains.items()):
        if state.get("conv") == conversation_id:
            _lease_chains.pop(chain, None)
    cur = _lease_retries.get(conversation_id)
    if cur is not None:
        _lease_retries.pop(conversation_id, None)


def _refusal_kind(line: str, kind: str) -> bool:
    """True when the line is a refusal event of the given kind: top-level
    ``type == "error"`` and ``kind == <kind>``.

    A raw substring match is not enough (review of #1403): a
    ``tool_start`` event carries model-supplied ``args``, and args that
    happen to contain the substring would false-positive the check -- the
    consumer would log a live conversation as lost and stop draining its
    stream. Parse the line and require the top-level fields.
    """
    if '"%s"' % kind not in line:
        return False
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return False
    return ev.get("type") == "error" and ev.get("kind") == kind


def _lease_refusal(line: str) -> bool:
    """True when the line is the #1418 claim refusal: a remote edit lease
    held the conversation (run_agent's kind=claim_refused, fatal=False).
    """
    return _refusal_kind(line, "claim_refused")


def _gone_refusal(line: str) -> bool:
    """True when the line is the #1361 conversation_gone refusal event:
    top-level ``type == "error"`` and ``kind == "conversation_gone"``.

    A raw substring match is not enough (review of #1403): a
    ``tool_start`` event carries model-supplied ``args``, and args that
    happen to contain the substring would false-positive the check -- the
    consumer would log a live conversation as lost and stop draining its
    stream. Parse the line and require the top-level fields.
    """
    if '"conversation_gone"' not in line:
        return False
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return False
    return ev.get("type") == "error" and ev.get("kind") == "conversation_gone"


async def _watch_loop() -> None:
    """The lifespan task: poll the watcher once per tick, forever. Every
    per-poll failure is contained here (log and continue) — the bridge
    degrades, the backend never notices it exists."""
    try:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            watcher = _watcher
            if watcher is None:
                continue
            try:
                await watcher.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — keep the watch alive
                log.exception("wake poll failed")
    except asyncio.CancelledError:
        raise


def start_wake_watcher() -> bool:
    """Start the tail loop if the config enables a complete wake block.
    Returns whether a watcher is now running. Incomplete config logs and
    stays off — a half-typed block must not fire turns at conversation 0."""
    global _watcher, _task
    if _task is not None and not _task.done():
        return True
    block = read_wake_config()
    if not block["enabled"]:
        return False
    if not block["path"] or block["conversation_id"] <= 0:
        log.warning(
            "wake block incomplete (path=%r conversation_id=%r); not starting",
            block["path"], block["conversation_id"],
        )
        return False
    _watcher = WakeFileWatcher(
        path=block["path"],
        conversation_id=block["conversation_id"],
        debounce_seconds=block["debounce_seconds"],
        types=block["types"],
        prompt=block["prompt"],
    )
    _task = asyncio.create_task(_watch_loop())
    log.info(
        "wake watcher: %s -> conversation %s (debounce %.1fs, types %s)",
        block["path"], block["conversation_id"],
        block["debounce_seconds"], block["types"] or "default",
    )
    return True


def stop_wake_watcher() -> None:
    global _watcher, _task, _watcher_generation
    if _task is not None and not _task.done():
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            pass
    _task = None
    _watcher = None
    # #1418 review: a pending lease-retry timer must not outlive the
    # bridge - after a stop (wake block disabled or target reconfigured,
    # backend/main.py) the retry could still start a turn for a disabled
    # watcher or a re-pointed target. Cancel the pending timers and bump
    # the generation: a retry that already passed its sleep checks the
    # generation before re-firing, so a stopped bridge never fires one.
    _watcher_generation += 1
    for _g, _cid, _t in list(_lease_retry_tasks):
        if not _t.done():
            _t.cancel()
    # The exhaustion watermark dies with the bridge: a restart is a new
    # era, and stale watermarks must not block fresh wakes (#1418).
    _exhausted_fire_watermark.clear()
    # Runs already in flight finish naturally: the per-conversation run
    # lock owns them, and killing a started turn would strand the chat's
    # transcript mid-run.
