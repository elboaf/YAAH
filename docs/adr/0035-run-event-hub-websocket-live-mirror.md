# Run event hub: a WebSocket live mirror for interactive and scheduled runs

**Status:** Accepted (2026-12-12, owner-confirmed design via grill round;
implements #1182)

## Context

A run started in one client was invisible to every other client until a
manual refresh. The backend had no push surface at all: each NDJSON turn
stream was bound to the one POST that started the turn, and the only
cross-client mechanism (the live-follow tape poll) covered scheduled
fires only - an interactive turn never entered the running-truth source
or the tape buffer. The owner settled the fix direction in a grill
round: one WebSocket event hub, one fan-out tap, dual-path with the
initiating client's stream untouched.

## Decision

- **One endpoint on both listeners.** `/ws` is served on the primary
  listener (8765, loopback-trusted like today's HTTP) and the LAN
  listener (8766). LAN auth: the pairing token in the handshake query,
  resolved through the SAME session resolver and exact-origin gate as
  the M11 image `?token=` channel. The origin gate runs BEFORE session
  resolution (presence must not move for a refused handshake). The
  `LanDispatchApp` marks `websocket` scopes with `yaah.lan_listener`
  exactly like http scopes, so the route's LAN branch is the real
  dispatcher's mark, not a test artifact.
- **One local fan-out point.** `run_agent` records each interactive or
  scheduled event once, then publishes it with the same tape sequence.
  The initiating client's NDJSON response is untouched. Single-path
  unification is deferred to #1184.
- **Subscribe to the open chat.** A client subscribes to the conversation
  it has open (subscribe frame on open / chat switch, unsubscribe on
  close); the hub tails only subscribed conversations. The route acks
  each subscribe/unsubscribe frame so clients (and tests) have a
  definite landing signal. Reconnect re-subscribes; events missed while
  the socket was down are caught up from the existing tape buffer over
  REST - the socket is live-tail only, never a replay channel.
- **Full mirror, read-only.** A mirrored client renders transcript
  rows, telemetry tape, the ask_user card, and status from the socket
  events. Sending, steering, answering, and cancelling stay on the
  existing REST routes. Rows reconcile with the persisted transcript
  through the existing history-load path. The mirror never sets
  `runLiveByConv` - that flag means "this client owns the initiating
  stream", and the mirror's dual-path guard reads it.
- **Tape for recovery.** A subscription acknowledgment triggers a REST
  catch-up. While a scheduled chat lacks an acknowledged subscription,
  the 500 ms fallback drains retained events. Once subscribed, the timer
  only synchronizes the access-mode indicator. Cleanup makes a final pull.
  Recovery inserts missed text in sequence order. The last persisted
  assistant row ID and sequence distinguish saved text from the live tail.
  The buffer is bounded; persisted history is authoritative at completion.

## Consequences

- The hub is process-local (like `_running_convs` and the tape buffers):
  runs live in this process, so their events fan out from this process.
  A fan-out is fire-and-forget per client with a bounded send timeout;
  a dead or slow client is dropped, never allowed to stall a run.
- Saved remote devices use `run_remote_turn`, not `run_agent`. They do
  not publish to this hub. Their owner-local conversation numbers can
  overlap local IDs. Owner-qualified subscriptions and remote transcript
  live-follow belong to #1183.
- The frontend keeps one shared socket for the app's lifetime with
  backoff reconnect; the LAN page rides the pairing token in the
  handshake query (a browser WebSocket cannot set custom headers).