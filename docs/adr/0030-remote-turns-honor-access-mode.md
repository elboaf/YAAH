# Remote-owned turns honor the global access mode; the runner gates and streams approvals itself

**Status:** Accepted (2026-12-05, decision session for #1022)

## Context

The access-mode gate (ask / plan / full, default **ask**) was built for the
local loop: mutating and shell calls block on an approval card
(`run_gate` + `_await_approval` in `loop.py`). When the gate was ported to
the remote turn runner (#178 return trips), only the plan-mode half was
wired; the ask branch was deferred with an in-code note ("flagged for a
maintainer decision") that never became a tracked decision (#1022). The
shipped result: a remote-owned turn — driven from a paired desktop or a
phone over LAN hosting — executed `bash`, `write_file`, `delete_file`, and
every other mutating tool with no approval, no wait, and no event, while
the desktop's own chats in the same install blocked on each one. The mode
is global config; nothing told the user the remote path ignored it.

The deferral's stated objection — "approval awaits a local conversation_id
a remote turn never owns" — did not survive scrutiny: the runner already
blocks a remote turn on `ask_user` through `loop._pending_answers` keyed by
the remote conversation id, resolved via
`POST /api/remote/devices/{host_id}/turns/{conversation_id}/answer`. The
same keying and the same answer route carry an approval card.

## Decision

1. **Remote-owned turns honor the global access mode.** There is no remote
   exemption. In ask mode a remote turn's mutating/shell call blocks on an
   approval exactly like the local loop's. The alternatives considered —
   forcing full access on remote turns (with a loud warning), or denying
   mutating calls when no approval surface is watching — were rejected: the
   gate is global by design, and silent mode-ignoring is the bug, while a
   hard deny dead-ends the thin-client use case.
2. **The runner streams its own approval events; it does not call
   `run_gate`.** `run_gate`'s event emission and answer keying assume the
   local numeric conversation id; the remote runner streams NDJSON with the
   remote conversation id as the answer key (the wired `ask_user` shape).
   The runner streams `tool_start` + `approval_request`, blocks on the
   pending-answer future keyed by the remote conversation id, resolves
   through the existing remote answer route (`"approve"` executes; anything
   else is a denial result for the model), streams `approval_decision`, and
   registers the park in the backend-truth poller like any other remote
   park. The gate's *semantics* (risk classification, mode read, approve /
   deny / free-text interpretation) stay shared; only the wiring differs.
3. **Every surface that can host a remote turn renders the card.** The
   desktop's remote-transcript dialog and the thin client (LAN hosting
   browser / APK) both get the approval card, mirroring the `#308`
   ask_user pattern — including clearing a parked card when the stream
   dies.
4. **Stream teardown releases the park with a denial.** If the viewer
   closes or the stream dies while an approval is parked, the future
   resolves with a denial result ("user did not answer the approval
   request"), matching the local loop's parked-turn teardown behavior. The
   park does not survive the stream, and teardown does not cancel the turn
   outright.

## Consequences

- The default ask mode now means what it says on every path; the remote
  runner's plan-only gate comment is replaced by the wired ask branch.
- Remote turns on a client without an approval surface can no longer exist:
  both current clients render the card, and a future client that omits it
  would strand turns — the card is part of the remote-turn contract, not a
  desktop convenience.
- The denial-on-teardown choice means an unwatched mutating call fails
  closed as a denial the model sees, never as silent execution and never as
  a zombie future holding the conversation claim.