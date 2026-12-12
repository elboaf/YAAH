# Run event hub: a WebSocket live mirror for every run's event stream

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
- **One fan-out point.** A tap inside `run_agent`'s event loop (the
  single generator all three run paths funnel through - interactive,
  scheduled fire, remote turn) publishes every event to the hub. The
  initiating client's NDJSON response is untouched: the hub is additive
  (dual-path). Single-path unification is deferred to a follow-up
  (#1184).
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
- **Tape poll demoted to catch-up.** Scheduled fires keep their tape
  buffer; the 500 ms tape poll remains as the reconnect/catch-up
  source, not as the live mechanism. One live mechanism (socket) plus
  one catch-up mechanism (tape).

## Consequences

- The hub is process-local (like `_running_convs` and the tape buffers):
  runs live in this process, so their events fan out from this process.
  A fan-out is fire-and-forget per client with a bounded send timeout;
  a dead or slow client is dropped, never allowed to stall a run.
- Remote-turn events tap the same shape but carry owner-qualified
  (non-numeric) conversation ids, which the hub drops quietly - remote
  devices get their own live-follow in a deferred follow-up (#1183).
- The frontend keeps one shared socket for the app's lifetime with
  backoff reconnect; the LAN page rides the pairing token in the
  handshake query (a browser WebSocket cannot set custom headers).