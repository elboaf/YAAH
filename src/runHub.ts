// #1182: the run event hub's client side - one WebSocket to /ws, per-
// conversation subscribe/unsubscribe, and a live mirror feed.
//
// The socket is a LIVE-TAIL channel only. A client that missed events
// while the socket was down catches up from the existing tape buffer
// over REST (AgentChatLiveFollow owns that path); the hub never replays.
//
// Single shared connection for the app's lifetime: open on first use,
// re-subscribe the currently-open conversation on every (re)connect,
// reconnect with backoff on drop. Sending, steering, answering and
// cancelling stay on the existing REST routes - the mirror is read-only.

import { BASE } from './api'
import { IS_LAN_PAGE, getLanToken } from './lanSession'
import { noteHubEpochBump } from './runHubEpoch'

export interface RunHubFrame {
  type: string
  /** The hub key's own shape (#1203): an int for local conversations,
   *  the owner-qualified string ("remote:<owner>:<conv>") for remote
   *  ones - a frame can never masquerade as another namespace's. */
  conversation_id: number | string
  event: Record<string, unknown>
  /** The tape sequence the backend assigned this event (#1182 review
   *  round 12). Present when the run's tape recorded the event; the
   *  client's catch-up cursor advances past it so a later drain never
   *  re-fetches (and re-appends) what the socket already delivered.
   *  Older backends can omit it. */
  tape_seq?: number
  /** #1182 review round 14: the backend instance's epoch, riding every
   *  tape-stamped frame. A frame from a DIFFERENT epoch than the
   *  client's cursors means the backend restarted - the cursors are
   *  meaningless against the new instance's sequences. */
  epoch?: string
}

/** The ack reports the server tip, not the client's resume cursor. */
export interface RunHubAckFrame {
  type: 'subscribed' | 'unsubscribed'
  conversation_id: number | string
  tape_cursor?: number
  /** #1182 review round 14: the backend instance's epoch. The tape
   *  sequences are process-memory, so a restart starts them at 0 - a
   *  client whose cursors came from a DIFFERENT epoch must reset both
   *  (the subscribe ack is the reset signal; see RunHubMirror). */
  epoch?: string
}

export type RunHubAckListener = (frame: RunHubAckFrame) => void

export type RunHubListener = (frame: RunHubFrame) => void

let ws: WebSocket | null = null
let connecting = false
let closedByUs = false
let reconnectDelay = 1000
let reconnectTimer: number | null = null
// Set when the socket dropped (not by us): the next successful open must
// reconcile - a run may have ended while the socket was down, and the
// hub never replays, so the store has to recover from REST (the mirror
// subscribes this callback).
let droppedSinceOpen = false

// Subscriptions the client WANTS (the open conversation). The socket
// re-sends these on every (re)connect; unsubscribe removes them.
// Hub keys (#1203): int conversation ids (local chats, scheduled fires)
// PLUS owner-qualified remote strings ("remote:<owner>:<conv>"). The
// remote path's bare conversation id must never enter the int namespace
// - the backend's key normalization is the single minting point.
export type HubKey = number | string
// #1229 review round 16 (CodeRabbit, runHub.ts:225): per-key CONSUMER
// refcounts. Composer's listener and RunHubMirror subscribe to the same
// conversation; the FIRST cleanup must not delete the shared
// subscription - the server unsubscribe fires (and the key leaves
// `wanted`) only when the LAST consumer releases it. Without this, a
// chat switch mid-turn (the mirror's cleanup) deleted the key out from
// under the open send: the server stopped sending that conversation's
// frames and a reconnect did not restore it (the key was gone from
// `wanted`) - the live tail was lost until something re-subscribed.
const consumers = new Map<HubKey, number>()
const wanted = new Set<HubKey>()
const subscribed = new Set<HubKey>()
export const hubIsSubscribed = (id: HubKey) => subscribed.has(id)
const listeners = new Set<RunHubListener>()
// The acknowledgment starts catch-up from the client's own cursor.
const ackListeners = new Set<RunHubAckListener>()

export function hubOnAck(fn: RunHubAckListener): () => void {
  ackListeners.add(fn)
  return () => ackListeners.delete(fn)
}

function wsUrl(): string {
  // Same-origin page (LAN-served or dev): relative URL works. The Tauri
  // webview talks to the loopback sidecar by absolute origin (BASE).
  const base = BASE || (typeof window !== 'undefined' ? window.location.origin : '')
  const url = new URL('/ws', base.replace(/^http/, 'ws') + '/')
  // The pairing token rides the query on the LAN listener (a browser
  // WebSocket cannot set custom headers - the M11 <img> rule). The
  // primary listener is loopback-trusted and never checks it.
  if (IS_LAN_PAGE) {
    const token = getLanToken()
    if (token) url.searchParams.set('token', token)
  }
  return url.toString()
}

// #1229 review round 16: every frame the client TRIED to send. The
// socket layer is stubbed in tests (jsdom), so the refcount test
// pins the wire unsubscribe through this seam instead of a live
// socket's send log.
const sentFramesForTests: Array<Record<string, unknown>> = []

function sendFrame(obj: Record<string, unknown>) {
  sentFramesForTests.push(obj)
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(obj))
  }
}

/** Test seam: the unsubscribe frames the hub sent (wire-level pins). */
export function unsubscribeFramesForTests() {
  return sentFramesForTests.filter((f) => f.type === 'unsubscribe')
}

/** Test seam: the keys the hub currently wants (reconnect restores
 *  these). */
export function wantedForTests(): Set<HubKey> {
  return wanted
}

/** Test seam: how many consumer seats hold this key (the idempotent
 *  release test pins the count, not just `wanted`). */
export function consumerSeatsForTests(conversationId: HubKey): number {
  return consumers.get(conversationId) ?? 0
}

// Reconcile hook: the mirror registers a callback fired after a
// (re)connect that followed a DROP - it re-pulls the open conversation's
// state from REST so a run that ended while the socket was down does
// not leave a stale thinking status or a half-rendered placeholder.
// #1204 (F4): a subscriber can opt OUT of waking - a wake is not a drop,
// so a listener that reads a wake as a drop (the remote-send seat) must
// not ride hubForceReconcile. Existing subscribers default to onWake.
type ReconcileEntry = { fn: () => void; wake: boolean }
const reconcileCallbacks = new Map<() => void, ReconcileEntry>()

export function hubOnReconnect(fn: () => void, opts?: { onWake?: boolean }): () => void {
  reconcileCallbacks.set(fn, { fn, wake: opts?.onWake ?? true })
  return () => reconcileCallbacks.delete(fn)
}

function fireReconcile(reason: 'drop' | 'wake' = 'drop') {
  for (const { fn, wake } of [...reconcileCallbacks.values()]) {
    if (reason === 'wake' && !wake) continue
    try {
      fn()
    } catch {
      // One bad reconciler must not block the others.
    }
  }
}

/** #1204 (ADR-0036): force the reconnect reconcilers WITHOUT touching
 *  the socket. The drop path only reconciles when onclose fired - a
 *  suspended webview (mobile sleep) keeps its socket "open" from the
 *  JS side, so nothing ever fires on the wake. The visibility/focus
 *  hook in App.tsx calls this through the same entry point: fire the
 *  mirror's reconcilers so the open conversation reattaches to backend
 *  truth (tape catch-up for a live run, terminal state for an ended
 *  one). No-op when no reconciler is registered.
 *  #1204 (F2/F3 liveness): a wake on an open-but-SILENT socket must not
 *  rely on a single fire - re-fire on a 2s interval up to 5 attempts,
 *  stopping early once a frame has been delivered since the wake. The
 *  reason is 'wake': drop-only subscribers (the remote-send seat, F4)
 *  never ride it. */
const WAKE_RECONCILE_INTERVAL_MS = 2000
const WAKE_RECONCILE_MAX_ATTEMPTS = 5
/** #1204 (round 2): after the bounded fast window, recovery drops to a
 *  SLOW TAIL instead of stopping - a silent socket with no delivered
 *  frame must keep re-pulling until the mirror reports the run settled
 *  (hubWakeSettled) or liveness confirms a frame landed. The tail is
 *  the terminal-miss backstop for a run that ends after the fast
 *  window. */
const WAKE_RECONCILE_TAIL_INTERVAL_MS = 15000
let wakeTimer: number | null = null
/** Liveness marker: how many run_event frames have been delivered. A
 *  wake loop stops once a frame lands after the wake. A COUNTER, not a
 *  timestamp (round 3): a wall-clock read can jump (NTP correction,
 *  suspended webview resume), which would end recovery spuriously -
 *  delivery counts are monotonic by construction. */
let lastFrameCount = 0
/** #1204 (round 2): true when the mirror's REST path reconciled the run
 *  to its TERMINAL state (running:false). A wake loop never re-fires
 *  behind it - the recovery goal is met even though no frame ever
 *  landed (the socket stayed silent while the run ended). */
let wakeSettled = false

/** Mirror hook (round 2): the reconcile REST pull returned the run in
 *  its terminal state (running:false) - terminal state is reconciled,
 *  so any active wake loop stops. A pull that returns running:true
 *  needs NO signal: the loop simply keeps tailing (no frame landed,
 *  not settled), which is exactly the recovery the finding demands.
 *  A DELIVERED frame still ends recovery via lastFrameAt (F2's
 *  liveness stop) - that marker is deliberately untouched here. */
export function hubWakeSettled(): void {
  wakeSettled = true
}

/** #1204 (round 3): whether any wake-enabled reconciler exists. A wake
 *  timer with nobody to fire is idle churn (an idle hub, or a hub whose
 *  only subscriber is the remote-send seat with {onWake:false}), so the
 *  recovery loop must never arm - and a RUNNING loop must stop when the
 *  last wake-enabled listener unsubscribes. */
const hasWakeListeners = (): boolean => {
  for (const { wake } of reconcileCallbacks.values()) {
    if (wake) return true
  }
  return false
}

export function hubForceReconcile(): void {
  const wakeAt = lastFrameCount
  // A repeated wake resets the window: any prior loop is cleared first,
  // and the settled latch re-arms - this wake is a NEW recovery cycle
  // (a later run must recover even though an earlier one settled).
  if (wakeTimer !== null) {
    window.clearInterval(wakeTimer)
    wakeTimer = null
  }
  wakeSettled = false
  // #1204 (round 3): recovery needs someone to recover - make the idle
  // state a no-op instead of arming a timer that fires into nobody.
  if (!hasWakeListeners()) return
  fireReconcile('wake')
  let attempts = 1
  if (lastFrameCount > wakeAt || wakeSettled) return
  wakeTimer = window.setInterval(() => {
    if (lastFrameCount > wakeAt || wakeSettled || !hasWakeListeners()) {
      stopWakeTimer()
      return
    }
    attempts += 1
    fireReconcile('wake')
    if (lastFrameCount > wakeAt || wakeSettled) {
      stopWakeTimer()
      return
    }
    if (attempts >= WAKE_RECONCILE_MAX_ATTEMPTS) {
      // The fast window is exhausted with no frame and no settled
      // verdict: drop to the slow tail instead of stopping. Recovery
      // stays alive until the mirror reports the run settled (or a
      // frame finally lands) - a run that ends after this window is
      // caught by the tail's next pull, not missed.
      stopWakeTimer()
      wakeTimer = window.setInterval(() => {
        // The tail can outlive its listeners: stop when the last
        // wake-enabled reconciler unsubscribes (round 3).
        if (lastFrameCount > wakeAt || wakeSettled || !hasWakeListeners()) {
          stopWakeTimer()
          return
        }
        fireReconcile('wake')
      }, WAKE_RECONCILE_TAIL_INTERVAL_MS)
    }
  }, WAKE_RECONCILE_INTERVAL_MS)
}

function stopWakeTimer(): void {
  if (wakeTimer !== null) {
    window.clearInterval(wakeTimer)
    wakeTimer = null
  }
}

function connect() {
  // Reuse a LIVE socket: a conversation change (or a re-subscribe) must
  // never open a second connection while one is open or opening - the
  // old socket would stay subscribed and every frame would be delivered
  // twice (#1182 review).
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return
  }
  connecting = true
  closedByUs = false
  let socket: WebSocket
  try {
    socket = new WebSocket(wsUrl())
  } catch {
    connecting = false
    scheduleReconnect()
    return
  }
  ws = socket
  socket.onopen = () => {
    connecting = false
    reconnectDelay = 1000
    // #1375 review round 2 (CodeRabbit): bump the reconnect epoch on
    // EVERY successful (re)open, subscription or not. The epoch's only
    // consumer (runHubEpoch's hook, used by the sidebar's parked-chat
    // restore) fires its tape probe from the bump - if it waited for a
    // 'subscribed' ack, a reconnect with no active subscription would
    // send no subscribe frame and never re-probe the parked rows.
    noteHubEpochBump()
    // Re-subscribe everything this client wants after a (re)connect.
    for (const convId of wanted) {
      sendFrame({ type: 'subscribe', conversation_id: convId })
    }
    // A reconnect after a drop: reconcile missed state (the hub is a
    // live tail; it never replays what the socket missed).
    if (droppedSinceOpen) {
      droppedSinceOpen = false
      fireReconcile('drop')
    }
  }
  socket.onmessage = (ev) => {
    if (socket !== ws) return
    let frame: RunHubFrame
    try {
      frame = JSON.parse(ev.data as string) as RunHubFrame
    } catch {
      return
    }
    if (!frame) return
    if (frame.type === 'subscribed' || frame.type === 'unsubscribed') {
      if (frame.type === 'subscribed' && wanted.has(frame.conversation_id)) subscribed.add(frame.conversation_id)
      else subscribed.delete(frame.conversation_id)
      for (const listener of [...ackListeners]) {
        try {
          listener(frame as unknown as RunHubAckFrame)
        } catch {
          // One bad ack listener must not kill the feed.
        }
      }
      return
    }
    if (frame.type !== 'run_event') return
    deliverRunEvent(frame)
  }
  socket.onclose = () => {
    connecting = false
    if (ws !== socket) return
    subscribed.clear()
    ws = null
    if (!closedByUs) {
      droppedSinceOpen = true
      scheduleReconnect()
    }
  }
  socket.onerror = () => {
    // onclose follows; nothing to do here.
  }
}

function scheduleReconnect() {
  if (reconnectTimer !== null) return
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null
    connect()
  }, reconnectDelay)
  // Gentle backoff, capped: the backend restart (Tauri respawn) must
  // not be hammered, but recovery must stay quick.
  reconnectDelay = Math.min(reconnectDelay * 2, 15000)
}

/** The hub key for a remote-owned conversation (owner-qualified; the
 *  backend's hub.remote_hub_key is the single minting point). */
export function remoteHubKey(ownerId: string, conversationId: string): string {
  return `remote:${ownerId}:${conversationId}`
}

/** Subscribe to a conversation's run events (idempotent). The key is an
 *  int conversation id or an owner-qualified remote hub key (#1203). */
export function hubSubscribe(conversationId: HubKey) {
  // #1229 review round 16: one more consumer of this key. The wire
  // subscribe stays idempotent (sendFrame on every call - the server
  // answers 'subscribed' either way).
  consumers.set(conversationId, (consumers.get(conversationId) ?? 0) + 1)
  wanted.add(conversationId)
  connect()
  sendFrame({ type: 'subscribe', conversation_id: conversationId })
}

/** Unsubscribe from a conversation's run events (idempotent). */
export function hubUnsubscribe(conversationId: HubKey) {
  // #1229 review round 16: release ONE consumer's seat. The server
  // unsubscribe (and the key's removal from `wanted`) fires only on
  // the LAST release - another consumer's live feed (an in-flight send
  // following its run) keeps the subscription alive.
  const remaining = (consumers.get(conversationId) ?? 1) - 1
  if (remaining > 0) {
    consumers.set(conversationId, remaining)
    return
  }
  consumers.delete(conversationId)
  subscribed.delete(conversationId)
  wanted.delete(conversationId)
  sendFrame({ type: 'unsubscribe', conversation_id: conversationId })
}

/** Register a live-frame listener; returns the unregister function. */
export function hubOnEvent(listener: RunHubListener): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** One run_event frame to every registered listener. One bad listener
 *  must not kill the feed. Shared by the socket dispatch and the test
 *  seam below (the socket layer is stubbed in tests - no real
 *  WebSocket). */
function deliverRunEvent(frame: RunHubFrame) {
  // #1204 (F2): every delivered frame stamps liveness - a wake loop
  // re-firing behind a silent socket stops as soon as a frame lands.
  lastFrameCount += 1
  for (const listener of [...listeners]) {
    try {
      listener(frame)
    } catch {
      // One bad listener must not kill the feed.
    }
  }
}

/** Test seam: deliver one frame to every registered listener. */
export function hubDeliverForTests(frame: RunHubFrame) {
  deliverRunEvent(frame)
}

/** Test seam: fire every reconnect callback - the socket layer is
 *  stubbed in tests, so a drop-and-reconnect (the reconcile trigger)
 *  has no real onclose/onopen to ride. */
export function hubReconnectForTests() {
  // 'drop' semantics: a test-driven reconnect stands in for the real
  // onclose/onopen drop path - every subscriber rides it.
  fireReconcile('drop')
}

/** Test seam: deliver one ACK frame (subscribe/unsubscribe) to every
 *  registered ack listener - the socket's own onmessage routes these
 *  frames there, never through the run-event feed. */
export function hubAckForTests(frame: RunHubAckFrame) {
  for (const listener of [...ackListeners]) {
    try {
      listener(frame)
    } catch {
      // One bad ack listener must not kill the feed.
    }
  }
}

/** Test seam: drop the socket and all subscription state. */
export function hubResetForTests() {
  closedByUs = true
  if (reconnectTimer !== null) {
    window.clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  reconnectDelay = 1000
  droppedSinceOpen = false
  ws?.close()
  ws = null
  connecting = false
  subscribed.clear()
  consumers.clear()
  // #1204 (round 2): a reset also ends any in-flight wake re-fire
  // window AND clears the settled stamp - the module-level timer must
  // not outlive the test that opened it.
  stopWakeTimer()
  wakeSettled = false
  sentFramesForTests.length = 0
  wanted.clear()
  listeners.clear()
  ackListeners.clear()
  reconcileCallbacks.clear()
}
