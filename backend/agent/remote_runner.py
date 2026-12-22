"""Owner-qualified remote turn runner (Phase 6).

Runs the LOCAL model/provider for a conversation owned by a remote device,
persisting the transcript through the owner's lease-checked snapshot
commit instead of the local integer-keyed conversation tables.

Identity and invariants (docs/remote-device-workspaces-and-chats.md):

- Conversation identity is ``(owner device ID, conversation ID)``; a remote
  integer ID never reaches the local agent loop's run state.
- The owner's edit lease is acquired BEFORE any model call, and workspace
  tools dispatch through the device owning the selected workspace
  (``remote:<host-id>:<path>``), never through a process-wide active host.
- Transcript persistence is in-memory during the turn; one durable
  ``queue_remote_commit`` + idempotent owner commit happens at the end.
  A lost network outcome stays durable as a pending commit and is retried
  idempotently by the existing sync-pending path.
- Failure is fail-closed: no owner session, no lease, or a lease conflict
  means the turn does not start and nothing is written.

Same-chat exclusion is two-sided: this runner holds the OWNER's lease for
its duration, and the host's local agent loop refuses to run while that
lease is active (``assert_no_active_remote_edit_lease``), so a local turn
on the host and this remote turn cannot interleave. Multiple different
chats — on this client, on the owner, or on any other device — are never
serialized: the claim is keyed by the exact owner/chat pair.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
import time
from typing import AsyncIterator

from backend.agent import remote as remote_mod
from backend.agent import remote_turn
from backend.agent.remote_run_state import remote_runs
from backend.agent.remote_turn import (
    RemoteTurn,
    RemoteTurnError,
    RemoteTurnIdentityError,
)
from backend.db.database import (
    acknowledge_remote_commit,
    queue_remote_commit,
)

# Local-only tools that must never be offered on a remote-owned turn: they
# act on THIS machine or this process's local conversation state, which is
# not where this conversation's workspace lives. (The host desktop tools
# that used to lead this set were removed outright — #339.)
_LOCAL_ONLY_TOOL_NAMES = {
    "sandbox_test", "sandbox_run", "sandbox_status", "sandbox_stop",
    # Local conversation search: the model context here is the fetched
    # owner snapshot, not the local numeric-keyed transcript tables.
    "search_conversation_history",
    # Sub-agent delegation is out of scope for Phase 6: sub-agent
    # transcripts persist through local integer-keyed tables.
    "spawn_agent",
}

_LEASE_RENEW_SECONDS = 45  # owner leases expire at 120s; renew well before

log = logging.getLogger("yaah.remote")


def _ndjson(event: dict) -> str:
    return json.dumps(event) + "\n"


def _message_id(index: int) -> str:
    """Stable, collision-free transcript identity for in-memory messages.

    Host snapshots already carry integer message IDs; messages this turn
    appends get local-id-prefixed strings so a snapshot commit's
    host-side normalization (integer-only IDs) allocates fresh host IDs
    for them instead of colliding with another conversation's rows.
    """
    return f"turn-{index}"


async def _local_dispatch(name: str, arguments: dict, workspace: str) -> dict:
    """Client-local tool execution for non-workspace tools."""
    from backend.agent.tools import execute_tool

    return await execute_tool(name, arguments, workspace)


def _schemas_for(workspace: str) -> list:
    from backend.agent.loop import EXIT_PLAN_SCHEMA, current_access_mode
    from backend.agent.tools import get_schemas

    schemas = get_schemas(workspace=workspace)
    # exit_plan exists only while plan mode is on, mirroring the local
    # loop (issue #178 return trip #2): the plan note tells the model to
    # present its plan with exit_plan, so the schema must be offered or
    # the plan session can never leave plan mode.
    if current_access_mode() == "plan":
        schemas = schemas + [EXIT_PLAN_SCHEMA]
    return [
        schema for schema in schemas
        if schema["function"]["name"] not in _LOCAL_ONLY_TOOL_NAMES
    ]


def _system_prompt(workspace: str, host: remote_mod.RemoteSession | None) -> str:
    from backend.agent.loop import _default_system_prompt, current_access_mode

    # The loop's prompt builder already resolves the runtime-environment
    # line and tool list from the workspace's owning device.
    prompt = _default_system_prompt(workspace)
    if host is None and remote_mod.parse_ns(workspace) is not None:
        prompt += (
            "\n\nNote: the workspace's owning device is offline right now; "
            "workspace tools will fail until it reconnects."
        )
    # Plan mode framing: the remote turn never receives the exit_plan
    # schema (the local loop appends EXIT_PLAN_SCHEMA separately), so the
    # local note — which orders the model to call exit_plan — would set a
    # guidance loop against a blocked-tool error for a tool it does not
    # have (#179 return trip). Remote turns get a matching note that
    # directs the model to present the plan as text instead.
    if current_access_mode() == "plan":
        prompt += (
            "\n\n---\n\n# Access mode: PLAN\n\n"
            "Plan mode is ON: file edits and shell commands are blocked. "
            "Explore with read-only tools, then present your plan as text "
            "and stop. Remote turns cannot request plan approval; the user "
            "switches out of plan mode themselves."
        )
    return prompt


def _history_from_snapshot(messages: list[dict]) -> list[dict]:
    """Replay the fetched owner transcript into OpenAI-format model context.

    Delegates to loop._replay_rows (shared shape rules: orphaned tool rows
    dropped, image-bearing rows as parts lists) with image URLs kept
    verbatim — they arrive as ready URLs, not rel paths to read from disk.
    No local DB touched.
    """
    from backend.agent import loop  # local import: loop imports heavy deps

    return loop._replay_rows(messages, images_from_rel=False)


class _InMemoryTranscript:
    """The turn's mutable copy of the owner snapshot + this turn's output."""

    def __init__(self, conversation: dict, messages: list[dict]) -> None:
        self.conversation = dict(conversation)
        self.messages = [
            dict(message) if isinstance(message, dict) else message
            for message in messages
        ]
        self.next_index = len(self.messages)

    def append(self, role: str, content, **extra) -> dict:
        message = {"id": _message_id(self.next_index), "role": role,
                   "content": content, **extra}
        self.next_index += 1
        self.messages.append(message)
        return message


async def _commit_via_owner(
    turn: RemoteTurn,
    transcript: _InMemoryTranscript,
) -> dict:
    """Durable-then-network commit of the full snapshot to the owner."""
    owner_id = turn.identity.owner_id
    conversation_id = turn.identity.conversation_id
    # Pre-assign the commit ID so the durable intent and the network commit
    # share one identity: a replay of the pending entry after an ambiguous
    # outcome must hit the host's idempotency window, not create a duplicate.
    commit_id = secrets.token_urlsafe(24)
    await queue_remote_commit(
        owner_id, conversation_id, turn.revision,
        transcript.conversation, transcript.messages, commit_id,
    )
    try:
        result = await turn.commit(
            conversation=transcript.conversation,
            messages=transcript.messages,
            commit_id=commit_id,
        )
    except RemoteTurnError:
        # The durable intent stays queued with this exact commit ID; the
        # existing sync-pending path replays it idempotently on reconnect.
        raise
    await acknowledge_remote_commit(
        owner_id, conversation_id, commit_id, str(result.get("revision") or "")
    )
    return result


async def run_remote_turn(
    owner_id: str,
    conversation_id: str,
    user_text: str,
    workspace: str = "",
    model_override: str = "",
    effort_override: str | None = None,
    claimed: bool = False,
) -> AsyncIterator[str]:
    """One owner-qualified turn. Yields the same JSON-line event shapes as
    the local loop so the existing frontend stream consumer works.

    Claims the (owner, chat) run slot for the whole turn; the owner's edit
    lease is held from before the first model call until the commit lands.

    ``claimed=True``: the caller (the API handler) already holds the claim
    and passed it in, so the internal claim is skipped. Either way the
    slot is released exactly once, in the finally below.
    """
    workspace = workspace or ""
    if not workspace or remote_mod.parse_ns(workspace) is None:
        # Fail closed: a remote-owned turn needs an explicit workspace owner
        # for tool dispatch; guessing the legacy active host is forbidden.
        if claimed:
            # The caller owns the claim; return it — this turn never ran.
            await remote_runs.release(owner_id, conversation_id)
        yield _ndjson({
            "type": "error",
            "message": "remote turns require a remote:<host-id>:<path> workspace",
        })
        return

    if not claimed and not await remote_runs.claim(owner_id, conversation_id):
        yield _ndjson({
            "type": "error",
            "message": "a turn is already running in this conversation",
        })
        return
    try:
        async for event in _run_claimed(
            owner_id, conversation_id, user_text, workspace,
            model_override, effort_override,
        ):
            # #1182 review (Major) predicted this landing: the tap for
            # a remote turn must use an OWNER-QUALIFIED hub key end to
            # end (never the bare remote id, which would int()-coerce
            # into LOCAL conversation 7 and leak across owners). #1203
            # landed it in the DRIVER below (start_remote_server_turn):
            # every event fans out under hub.remote_hub_key(owner, conv)
            # and records on the tape's same qualified key. This
            # generator stays transport-agnostic - it yields lines; the
            # driver decides where they travel.
            yield event
    finally:
        await remote_runs.release(owner_id, conversation_id)


# ---- #1201/#1202/#1203 (ADR-0036): server-task ownership for remote turns --
# The endpoint admits the turn, starts a driver task that consumes it to
# completion, and returns {"run_started": True} - there is NO response
# stream (#1203, ADR-0036 decision 3). The driver fans every event to
# the run event hub under the OWNER-QUALIFIED key ("remote:<owner>:<conv>",
# hub.remote_hub_key - the qualified shape #1182's review demanded and
# the bare remote id must never take) and records it on the conversation's
# tape under the SAME qualified key, so a client that misses a live frame
# catches up over REST and socket and catch-up share one sequence.
#
# A client disconnect cannot touch the run any more (there is no response
# to cancel): the claim releases and the durable commit runs inside the
# turn's own finally, on the driver task (#1202), and the events keep
# flowing to every subscriber of the qualified key.
#
# The #1201/#1202 per-response tap queues are GONE: the hub + tape
# replaced them as the delivery channel, and the saturated-tail machinery
# they carried (overflow markers, owed-signal drains, retired taps,
# run-scoped tokens) has no consumer once no response reads a queue.


def start_remote_server_turn(
    owner_id: str,
    conversation_id: str,
    user_text: str,
    workspace: str = "",
    model_override: str = "",
    effort_override: str | None = None,
    # Test seam: inject the turn generator factory (the production path
    # always uses run_remote_turn). Kept as a parameter - not a module
    # attribute - so module-level stubs cannot leak across tests.
    _turn_factory=None,
    pre_armed: dict | None = None,
) -> asyncio.Task | None:
    """Own one remote-owned turn on the server and return the driver task.

    Returns ``None`` when the shutdown gate closed between the caller's
    admit() and the driver publish (#1223 review round 3 bot follow-up):
    publish_driver re-checks the gate under the registry lock and refuses
    (claim popped, the not-yet-started task cancelled). The caller must
    then refuse cleanly with the shutdown status instead of reporting a
    run that will not start.

    The caller has already claimed the slot (admit); the runner is
    invoked with claimed=True and releases exactly once in its own
    finally - on the driver task, never on request cancellation.

    ``pre_armed`` is the endpoint's tape buffer (armed right after the
    admit, before this call): the closing window between the claim and
    the driver's first step is then invisible to a tape poll - the
    buffer exists and reads running from the moment of admission. When
    None the driver arms its own buffer on its first step.
    """
    from backend.agent import hub as hub_mod
    from backend.agent import scheduler as scheduler_mod

    loop = asyncio.get_running_loop()
    hub_key = hub_mod.remote_hub_key(owner_id, conversation_id)
    # Late binding: the module attribute is read at CALL time, so a
    # monkeypatched run_remote_turn (the existing suites' seam) is seen.
    def _default_factory(*args, **kwargs):
        return run_remote_turn(*args, **kwargs)

    turn_factory = _turn_factory or _default_factory

    async def _drive() -> None:
        # Arm this run's tape buffer under the qualified key - the SAME
        # machinery the local loop uses (arm on claim, append with the
        # identity-checked expected buffer, settle in the finally). The
        # endpoint pre-arms when it can (admit-adjacent), so the arm
        # here is the fallback, not the usual path.
        own_tape = pre_armed or scheduler_mod.rearm_interactive_tape(hub_key)
        # The turn reads its cancel signal from the claim registry itself
        # (remote_runs.cancel_event): the endpoint claimed BEFORE starting
        # this driver, so the registry's event belongs to THIS turn - an
        # explicit cancel endpoint hits it directly, no mirroring needed.
        agen = turn_factory(
            owner_id, conversation_id, user_text, workspace,
            model_override=model_override,
            effort_override=effort_override,
            claimed=True,
        )
        try:
            async for line in agen:
                # Record before publishing so socket and catch-up share
                # the same sequence - the local loop's exact discipline.
                try:
                    payload = json.loads(line)
                except (ValueError, TypeError):
                    payload = None
                if isinstance(payload, dict) and scheduler_mod._tape_append(
                    hub_key, payload, expected=own_tape
                ):
                    hub_mod.fanout_line(
                        hub_key, {**payload, "tape_seq": own_tape["seq"]})
                else:
                    hub_mod.fanout_line(hub_key, line)
        except BaseException as e:
            # An unexpected driver failure reaches every subscriber as a
            # normal error event (the mirror's terminal branch settles on
            # it; `fatal` marks a driver-level failure, not a turn-body
            # error the turn already delivered). Cancellation
            # (lifecycle/explicit stop) is NOT an error and stays quiet.
            if not isinstance(e, asyncio.CancelledError):
                _err = {
                    "type": "error",
                    "message": f"{type(e).__name__}: {e}",
                    "fatal": True,
                }
                # #1229 review: record the fatal error on the driver's
                # OWN tape before publishing, so a catch-up reader that
                # missed the live frame still sees the failure outcome
                # (identity-guarded - never write into a successor's
                # buffer; a driver that died before the arm has no
                # buffer and stays hub-only).
                if own_tape is not None and scheduler_mod._tape_append(
                    hub_key, _err, expected=own_tape
                ):
                    hub_mod.fanout_line(
                        hub_key, {**_err, "tape_seq": own_tape["seq"]})
                else:
                    hub_mod.fanout_line(hub_key, _err)
            raise
        finally:
            # Settle the qualified buffer: events stay readable for
            # catch-up, the running flag clears (the next run re-arms).
            # #1229 review: identity-guarded - a successor that claimed
            # this conversation in the window between the claim release
            # and this settlement has already re-armed its own buffer,
            # and must not be retired by the predecessor's cleanup.
            scheduler_mod.settle_interactive_tape(hub_key, expected=own_tape)

    task = loop.create_task(_drive())
    # #1223 review (Major): record the driver on the claim so shutdown
    # settlement can find it - the endpoint discards its handle, and a
    # remote client that disconnected before the durable commit must not
    # race the service teardown. Cooperative stop first (the claim's
    # cancel event), raw cancel as the bounded-window backstop.
    #
    # #1223 review round 3 (Major): the publish takes the registry's
    # lock (publish_driver), synchronously after the endpoint's admit()
    # - no await between admission and here. The settlement's gate
    # flip + snapshot run behind the same lock, so the driver either
    # lands before the snapshot (settlement settles it) or the
    # admission refused (gate closed) - never in between.
    #
    # #1223 round-3 follow-up (test-shape): the suite stubs
    # runner_mod.remote_runs with a shim that has no publish_driver;
    # a missing method must never kill the driver (settlement skips a
    # None task anyway - the production shape is best-effort).
    _publish = getattr(remote_runs, "publish_driver", None)
    if _publish is not None and not _publish(owner_id, conversation_id, task, loop):
        # #1223 review round 3 (bot follow-up, Major): the registry
        # refused the publish - the shutdown gate closed between the
        # caller's admit() and here (publish_driver re-checks the gate
        # under its lock, pops the claim and cancels the not-yet-
        # started task, so nothing else releases the claim). Refuse:
        # no driver, no run started. The caller answers the shutdown
        # status; a pre-armed tape buffer is retired so it never reads
        # as a live run.
        if pre_armed is not None:
            # #1229 review: identity-guarded - only retire the buffer
            # THIS publish refused, never a successor's rearm.
            scheduler_mod.settle_interactive_tape(hub_key, expected=pre_armed)
        return None
    # Surface driver failures once (a failed turn already yields its own
    # error event; this only keeps an unexpected exception from logging
    # as "never retrieved" at GC time).
    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
    return task


async def _run_claimed(
    owner_id: str,
    conversation_id: str,
    user_text: str,
    workspace: str,
    model_override: str,
    effort_override: str | None,
) -> AsyncIterator[str]:
    from backend.agent import loop as agent_loop
    from backend.agent import model_client

    cancel_event = await remote_runs.cancel_event(owner_id, conversation_id)

    # Snapshot + lease from the explicit owner. Nothing has been written
    # yet, so any conflict here is a clean refusal.
    try:
        turn = await remote_turn.begin_remote_turn(
            owner_id, conversation_id,
            workspace=workspace, holder_id=f"remote-turn:{remote_mod.INSTANCE_ID}",
        )
    # #976: the identity checks in begin_remote_turn historically raised a
    # bare ValueError, outside this runner's error contract — a crafted
    # 'remote:' workspace severed the stream (HTTP 500) before the first
    # event. They now raise RemoteTurnIdentityError; the ValueError in the
    # tuple is defense-in-depth so any future refusal of the same shape
    # still becomes a clean error event instead of a severed stream.
    except (RemoteTurnError, ValueError) as exc:
        yield _ndjson({
            "type": "error",
            "message": f"cannot start remote turn: {exc}",
        })
        return

    transcript = _InMemoryTranscript(turn.conversation, turn.messages)
    workspace_host = remote_mod.get_remote(
        remote_mod.parse_ns(workspace)[0]
    )

    try:
        # Persist the user message in memory only; the commit carries it.
        transcript.append("user", user_text)
        yield _ndjson({"type": "remote_turn_started", "owner_id": owner_id,
                       "conversation_id": conversation_id})

        messages = [
            {"role": "system", "content": _system_prompt(workspace, workspace_host)}
        ]
        messages.extend(_history_from_snapshot(transcript.messages))

        tools = _schemas_for(workspace)
        last_renew = asyncio.get_event_loop().time()

        # Proactive vision probe (issue #430, remote twin): same contract as
        # the local loop - only when the context carries image parts, only a
        # definitive False acts, capped so a dead server cannot stall the
        # turn. The cache is keyed (api_base, model) in THIS process, which
        # is the process that owns the server connection - the correct
        # network view by construction.
        if model_client.has_image_parts(messages):
            from backend.agent import vision as vision_mod

            _vcfg = model_client._resolve_call_cfg(
                dict(model_client.load_config()),
                model_override or "",
                effort_override,
            )
            _verdict = await vision_mod.capability_capped(
                _vcfg["api_base"], _vcfg["model"]
            )
            if _verdict is False:
                messages, _n_stripped = model_client.strip_image_parts(messages)
                model_client.merge_note_into_first_system(
                    messages, model_client.IMAGE_NOVISION_NOTE
                )
                yield _ndjson({
                    "type": "note",
                    "text": (
                        "Model reports no vision support - "
                        f"{_n_stripped} image(s) passed as file paths only."
                    ),
                })
                log.info(
                    "vision probe: pre-stripped %d image part(s) (%s / %s)",
                    _n_stripped, _vcfg["api_base"], _vcfg["model"],
                )

        step = 0
        # Issue #428: one text-only retry after a provider image-input
        # rejection - never a second one.
        _image_retry_spent = False
        # Pre-bound so the settle tail's usage read and the partial-fold
        # helper below are safe even when the first boundary cancel fires
        # before any model step has run (#977).
        state: dict = {"content": "", "tool_calls": None, "usage": None}
        # The first iteration can break at the boundary check before the
        # per-step reset below ever runs; the settle fold must still see a
        # defined flag.
        step_row_appended = False

        def _keep_interrupted_step() -> None:
            """#977: fold the interrupted step's partial model output into
            the transcript before the settle commit. Content the client
            already streamed live stays; tool calls come from state[] (they
            were routed for dispatch the moment they arrived), so an
            interrupted tool step keeps exactly the calls it produced. An
            empty step (the provider never emitted) adds nothing - the
            commit then carries just the user message and finished steps.
            """
            if step_row_appended:
                return  # the step's assistant row is already in the transcript
            if state.get("content") or state.get("tool_calls"):
                transcript.append("assistant", state.get("content") or "",
                                  tool_calls=state.get("tool_calls"))

        while True:
            if cancel_event is not None and cancel_event.is_set():
                # Cancelled at a step boundary. #977: keep what arrived -
                # the user message and every completed step settle through
                # the durable commit below instead of vanishing. Nothing
                # streamed for THIS step yet, so no partial is appended.
                yield _ndjson({"type": "stopped", "reason": "cancelled by user"})
                break
            # Per-step freshness (the state dict used to be re-declared
            # here every step; it is pre-bound above so the settle tail can
            # read it after a mid-call cancel). Reset, never accumulate:
            # each step's stream refills it from zero.
            state["content"] = ""
            state["tool_calls"] = None
            state["usage"] = None
            # True once this step's assistant row joined the transcript;
            # the settle fold must then not append it a second time.
            step_row_appended = False

            async def _consume() -> AsyncIterator[str]:
                # Issue #389 (remote twin): the call dispatch AND the stream
                # drain are raced against the cancel event, so Stop closes
                # the in-flight provider connection instead of waiting out a
                # quiet prefill (the read timeout deliberately covers the
                # whole prefill, up to the 3600 s cap).
                stream = await agent_loop._race_model_call(
                    asyncio.create_task(
                        model_client.chat(
                            messages, tools=tools, stream=True,
                            model=model_override, effort=effort_override,
                        )
                    ),
                    cancel_event,
                )
                async for ev in agent_loop._race_stream_iter(stream, cancel_event):
                    kind = ev["type"]
                    if kind == "content":
                        state["content"] += ev.get("text", "")
                        yield _ndjson({"type": "text", "text": ev.get("text", "")})
                    elif kind == "thinking":
                        yield _ndjson({"type": "thinking", "text": ev.get("text", "")})
                    elif kind == "model_call":
                        yield _ndjson({"type": "model_call", **{
                            k: ev.get(k, "") for k in ("provider", "model")}})
                    elif kind == "tool_calls":
                        state["tool_calls"] = ev["tool_calls"]
                    elif kind == "usage":
                        state["usage"] = ev.get("usage")

            # Lease renewal heartbeat: fail the turn if the owner lease is
            # lost mid-run (expired, revoked, or the owner went offline).
            now = asyncio.get_event_loop().time()
            if now - last_renew >= _LEASE_RENEW_SECONDS:
                try:
                    await turn.renew_lease()
                except RemoteTurnError as exc:
                    yield _ndjson({
                        "type": "error",
                        "message": f"remote edit lease lost: {exc}",
                    })
                    return
                last_renew = now

            try:
                async for line in _consume():
                    yield line
            except model_client.ModelCancelled:
                # Stop mid-call (#389): settle as a user stop, not an API
                # error. #977: keep what arrived - the user message, the
                # streamed partial content, and any finished tool steps
                # settle through the durable commit below instead of
                # vanishing. This is the common case for a quiet
                # local-model prefill.
                yield _ndjson({"type": "stopped", "reason": "cancelled by user"})
                break
            except model_client.ModelImageRejected as exc:
                # Issue #428 (remote twin): the provider refuses image
                # input. Strip the image parts and retry text-only once -
                # the store-rel annotations survive, so the model can still
                # wire generate_image reference_images / upscale_image path
                # server-side. One shot; a second rejection surfaces as a
                # plain error below.
                if _image_retry_spent:
                    yield _ndjson({"type": "error",
                                   "message": f"{type(exc).__name__}: {exc}"})
                    return
                _image_retry_spent = True
                messages, n_stripped = model_client.strip_image_parts(messages)
                # Shared helper (#430): merged into the FIRST system message,
                # never a second system row (strict chat templates reject
                # that); transient - not persisted anywhere.
                model_client.merge_note_into_first_system(
                    messages, model_client.IMAGE_REJECTION_NOTE
                )
                yield _ndjson({
                    "type": "note",
                    "text": (
                        "Provider rejected image input - "
                        f"{n_stripped} image(s) stripped from context, "
                        "retrying text-only with the file paths intact."
                    ),
                })
                log.info(
                    "remote image rejection retry: stripped %d image part(s) (%s)",
                    n_stripped, exc,
                )
                # Issue #430: the rejection is ground truth - cache it so
                # later turns on this provider pre-strip without a failed
                # request. Model/effort overrides are the remote runner's
                # resolved scope; best-effort only.
                try:
                    from backend.agent import vision as _vision

                    _cfgm = model_client._resolve_call_cfg(
                        dict(model_client.load_config()),
                        model_override or "",
                        effort_override,
                    )
                    _vision.record_rejection(_cfgm["api_base"], _cfgm["model"])
                except Exception:  # noqa: BLE001
                    pass
                continue
            except Exception as exc:  # ModelError and transport failures
                yield _ndjson({"type": "error",
                               "message": f"{type(exc).__name__}: {exc}"})
                return

            if cancel_event is not None and cancel_event.is_set():
                # Cancelled mid-emission: stop; the settle tail folds this
                # step's streamed content (and any routed tool calls) into
                # the transcript before the durable commit (#977).
                yield _ndjson({"type": "stopped", "reason": "cancelled by user"})
                break

            assistant_content = state["content"]
            tool_calls = state["tool_calls"]
            transcript.append("assistant", assistant_content,
                              tool_calls=tool_calls)
            step_row_appended = True
            messages.append({"role": "assistant",
                             "content": assistant_content,
                             **({"tool_calls": tool_calls} if tool_calls else {})})

            if not tool_calls:
                break  # final answer

            step += 1
            from backend.agent.config import load_config

            try:
                max_steps = int(load_config().get("max_steps") or 0)
            except (TypeError, ValueError):
                max_steps = 0
            if max_steps and step >= max_steps:
                yield _ndjson({"type": "error",
                               "message": "step budget exhausted"})
                break

            for tc in tool_calls:
                if cancel_event is not None and cancel_event.is_set():
                    yield _ndjson({"type": "stopped",
                                   "reason": "cancelled by user"})
                    break
                name = tc["function"]["name"]
                _t0: float | None = None
                duration_ms = None
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                except json.JSONDecodeError as e:
                    args = None
                    result = {"error": f"Invalid JSON arguments: {e}"}
                if args is not None:
                    # #445: measure at the source (gate wait included).
                    _t0 = time.monotonic()
                    # Plan-mode gate (issue #178 return trip): the local loop
                    # routes every call through run_gate; the remote turn has
                    # no approval machinery, so it enforces the plan-mode
                    # half directly — read tools and full mode pass, anything
                    # else gets the same _plan_block_result the local loop
                    # returns. (Ask mode is deliberately not wired here:
                    # approval awaits a local conversation_id a remote turn
                    # never owns — flagged for a maintainer decision.)
                    from backend.agent.loop import (
                        _exit_plan, _plan_block_result, _ParkedQuestion,
                        current_access_mode,
                    )
                    from backend.agent.tools import tool_risk

                    if name == "ask_user":
                        # Remote ask_user (#1263 park everywhere): the tool
                        # parks the question durably (the owner-qualified
                        # registration + the parked_questions row) and the
                        # run ENDS mid-question. The owner's remote answer
                        # endpoint resolves it through the dual path; the
                        # card renders in the remote transcript dialog.
                        # Handled BEFORE the plan-mode gate: asking the user
                        # a question is not a mutating action (mirrors the
                        # local loop).
                        yield _ndjson({"type": "tool_start", "name": name,
                                       "args": args, "call_id": tc.get("id", "")})
                        from backend.agent.loop import _ask_user, _drop_park_registration
                        # #457: owner_id marks this wait so the backend-truth
                        # poller can report the conversation as parked on a
                        # pending ask_user, even though no window streamed it.
                        try:
                            result = await _ask_user(
                                conversation_id, tc.get("id", ""), args,
                                cancel_event, owner_id=owner_id,
                            )
                        except _ParkedQuestion as pq:
                            # #1263: the question parked - the run ends
                            # mid-question (the parked row is the durable
                            # truth). Drop the in-memory registration (the
                            # local run body's handler owes the same drop;
                            # this catch never reaches it) and settle the
                            # turn as a clean stop.
                            _drop_park_registration(pq)
                            # #1263 review (CodeRabbit): the pre-park
                            # progress (user message, tool results) must
                            # be durable before the run ends - route the
                            # transcript through the commit tail so a
                            # reconnect can replay it. Completion (done)
                            # only after the transcript is retained.
                            _keep_interrupted_step()
                            try:
                                await _commit_via_owner(turn, transcript)
                            except RemoteTurnError as exc:
                                yield _ndjson({
                                    "type": "remote_commit_pending",
                                    "message": f"commit deferred: {exc}",
                                })
                            yield _ndjson({
                                "type": "stopped",
                                "reason": "question parked - run ended",
                            })
                            yield _ndjson({"type": "done"})
                            return
                    elif name == "exit_plan":
                        # Route to the loop's handler BEFORE the risk gate
                        # (issue #178 return trip #2): tool_risk("exit_plan")
                        # is not "read", so without this the plan session can
                        # never obtain approval or leave plan mode.
                        # tool_start goes out first (return trip #3): the
                        # frontend renders the plan-approval card only on
                        # tool_start for exit_plan, and _exit_plan blocks
                        # below until the user answers it.
                        from backend.agent.loop import _drop_park_registration
                        yield _ndjson({"type": "tool_start", "name": name,
                                       "args": args, "call_id": tc.get("id", "")})
                        # #1263 ruling 5: exit_plan parks like ask_user -
                        # the run ends mid-plan (stopped + done). The
                        # in-memory registration is dropped by the shared
                        # helper (the local run body's handler never sees
                        # a remote park).
                        try:
                            result = await _exit_plan(
                                conversation_id, tc.get("id", ""), args,
                                cancel_event, owner_id=owner_id,
                            )
                        except _ParkedQuestion as pq:
                            _drop_park_registration(pq)
                            # #1263 review (CodeRabbit): same commit tail
                            # as the ask park - pre-park progress durable
                            # before the run ends; done after retention.
                            _keep_interrupted_step()
                            try:
                                await _commit_via_owner(turn, transcript)
                            except RemoteTurnError as exc:
                                yield _ndjson({
                                    "type": "remote_commit_pending",
                                    "message": f"commit deferred: {exc}",
                                })
                            yield _ndjson({
                                "type": "stopped",
                                "reason": "plan parked - run ended",
                            })
                            yield _ndjson({"type": "done"})
                            return
                    elif (current_access_mode() == "plan"
                            and tool_risk(name) != "read"):
                        result = _plan_block_result(name)
                    else:
                        yield _ndjson({"type": "tool_start", "name": name,
                                       "args": args, "call_id": tc.get("id", "")})
                        try:
                            result = await turn.dispatch_tool(
                                name, args, _local_dispatch,
                            )
                        except RemoteTurnError as exc:
                            result = {"error": str(exc)}
                if _t0 is not None:
                    duration_ms = int((time.monotonic() - _t0) * 1000)
                yield _ndjson(
                    {
                        "type": "tool_result", "name": name,
                        "result": result, "call_id": tc.get("id", ""),
                        **({"duration_ms": duration_ms}
                           if duration_ms is not None else {}),
                    }
                )
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": json.dumps(result),
                })
                transcript.append("tool", json.dumps(result),
                                  tool_calls=[{"id": tc.get("id", ""),
                                               "name": name}],
                                  tool_call_id=tc.get("id", ""),
                                  **({"duration_ms": duration_ms}
                                     if duration_ms is not None else {}))
            else:
                continue
            break  # cancel inside the tool loop

        # Turn body complete (final answer or user stop): fold the
        # interrupted step's partial output (#977) and settle through the
        # durable commit. Every stop path now converges here; only the
        # error handlers return before this block.
        _keep_interrupted_step()
        try:
            result = await _commit_via_owner(turn, transcript)
        except RemoteTurnError as exc:
            # The pending commit stays durable; the transcript update reaches
            # the owner on the next sync-pending replay.
            yield _ndjson({
                "type": "remote_commit_pending",
                "message": f"commit deferred: {exc}",
            })
            yield _ndjson({"type": "done"})
            return
        yield _ndjson({"type": "usage",
                       "usage_tokens": (state.get("usage") or {}).get("prompt_tokens")})
        yield _ndjson({"type": "remote_turn_committed",
                       "revision": result.get("revision", "")})
        yield _ndjson({"type": "done"})
    finally:
        # Release the owner lease; a lost release acknowledgement is safe —
        # the host's expiry window recovers it.
        try:
            await turn.release()
        except RemoteTurnError:
            pass


# Re-exported for the API layer's claim/cancel wiring.
remote_runs_cancel = remote_runs.cancel
remote_runs_is_running = remote_runs.is_running
