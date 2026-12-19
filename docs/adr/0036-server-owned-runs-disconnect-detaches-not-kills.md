# ADR 0036: Runs are server-owned; client streams are disposable tails

**Status:** Accepted (2026-12-19, epic #1196 fully landed — all six children
shipped; per #1206's acceptance criteria the status flips when the shipped
shape matches the ADR. Owner-confirmed design via grill round, 2026-12-12;
supersedes the dual-path delivery shape of ADR 0035)

## Context

A client disconnect (phone screen sleeps, mobile network drops) today
kills the run it started. The HTTP streaming response owns the run:
Starlette cancels the response on disconnect, the bridge wrapper cancels
the pump, and the run generator is closed - by design, so a conversation
is never left busy after a client is gone. The consequence: a phone that
sleeps mid-turn eats the run. All work in flight is lost; the transcript
records only #1056 interruption rows.

The remote-owned path is worse than merely lossy: `api_remote_device_turn`
streams `run_remote_turn` directly, without the protected-shutdown
pattern the local bridge uses, so a disconnect cancels the response
mid-`finally` - the run claim can strand (a permanent 409 until backend
restart) and the durable end-of-turn commit never runs.

The pieces for a fix already exist: the scheduler and the wake bridge
drive runs from server-side tasks with no client present; the #1182 event
hub fans run events out to WebSocket subscribers with tape catch-up over
REST; the `#457` running/pending endpoints expose backend run truth to
any client. What is missing is ownership: the run belongs to the request.

## Decision

- **Server tasks own every interactive run.** Local desktop chats,
  LAN/phone chats, scheduled fires, and remote-owned turns are all
  driven by a backend task (the scheduler's shape). An HTTP stream is a
  disposable tail that attaches to the hub and detaches on disconnect
  without touching the run. One ownership model for all run paths; the
  request-ownership/detach-handoff and don't-cancel-flag alternatives
  were rejected for leaving the "request cancels the run" coupling
  half-alive at every teardown layer.
- **The hub is the single live-event channel.** The #1182 dual-path
  (initiating client keeps its NDJSON response, hub mirrors) is retired:
  the turn POST returns immediately (run started), and every client -
  initiating or mirroring - reads the hub WebSocket plus tape catch-up.
  A per-path channel split was rejected: it would resurrect the
  two-models problem at the transport layer.
- **Atomic cutover.** Backend and clients ship together in one release;
  the NDJSON stream is removed in the same change. A deprecation window
  or capability negotiation was rejected: all clients are in-repo and
  versions ship as one, so the compatibility window buys nothing and
  costs the dual-path complexity this ADR retires.
- **Reconnect = reattach, driven by backend truth.** If the run is
  alive, the client catches up from the tape and follows; if it ended,
  the transcript shows where it ended. No user choice dialog: the
  backend already knows the exact state.
- **Unattended policy: complete if it can, park only on user input.**
  The per-model step budget bounds the work; `ask_user` and the
  pending-access-mode gate park the run (pending-answer futures held)
  until the client reconnects and answers. A second idle-timeout knob
  was rejected: the step budget already bounds token burn. Auto-answering
  with defaults was rejected as unsafe for consent gates. Push
  notification for parked runs is deferred to its own issue.
- **Cancel is explicit or lifecycle-only.** The cancel endpoint stays;
  backend shutdown and conversation deletion still tear runs down.
  Network silence never cancels a run - that is the point of this change.
  Grace-expiry auto-cancel was rejected: it contradicts park-don't-kill.
- **Boundary: detach covers client loss, not backend loss.** The run
  registry, tape buffers, and parked futures are in-process memory; a
  backend restart still kills every detached run, and the #1056
  interruption rows record it. Crash-safe step checkpointing and
  resume-after-restart were scoped out as a much larger project; the
  reported pain is the client, not the backend.
- **The remote-path teardown fix folds into this work** (owner
  decision): no standalone patch lands first; the server-task shape
  removes the unprotected teardown by construction.

## Consequences

- Every teardown path in `loop.py`/`main.py` that assumes "consumer
  disconnect means the run dies" must be re-audited; the claim-release
  discipline (nested finally, unconditional release) stays, but the
  release trigger moves from request cancellation to task completion,
  park, or explicit cancel.
- The glossary's Run stream and Event hub entries change meaning: the
  hub stops being "additive; the POST stream stays" and becomes the only
  live channel.
- #1183 (live-follow for remote devices) becomes a consumer of this
  shape rather than a parallel design; its scope note should reference
  this ADR.