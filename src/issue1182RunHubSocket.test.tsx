// #1182: the run event hub's client socket lifecycle. These tests pin
// the review-round guarantees of src/runHub.ts against a fake WebSocket:
//   - a conversation change REUSES the live socket (no second connection,
//     no duplicate delivery)
//   - a reconnect after a DROP fires the reconcile callback once
//   - subscribe frames are re-sent on every (re)connect

import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'

class FakeWebSocket {
  static OPEN = 1
  static CONNECTING = 0
  static instances: FakeWebSocket[] = []
  readyState = 0
  sent: string[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null
  constructor(public url: string) {
    FakeWebSocket.instances.push(this)
  }
  send(data: string) {
    this.sent.push(data)
  }
  close() {
    this.readyState = 3
  }
  // Test helpers:
  accept() {
    this.readyState = 1
    this.onopen?.()
  }
  drop() {
    this.readyState = 3
    this.onclose?.()
  }
}

vi.stubGlobal('WebSocket', FakeWebSocket)

describe('runHub socket lifecycle (#1182)', () => {
  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.resetModules()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  async function loadHub() {
    const hub = await import('./runHub')
    hub.hubResetForTests()
    return hub
  }

  it('reuses the live socket on a conversation change', async () => {
    const hub = await loadHub()
    hub.hubSubscribe(1)
    expect(FakeWebSocket.instances.length).toBe(1)
    const sock = FakeWebSocket.instances[0]
    sock.accept()
    // A chat switch must NOT open a second connection while the first
    // is open (#1182 review - the old code opened one per change).
    hub.hubSubscribe(2)
    expect(FakeWebSocket.instances.length).toBe(1)
    // Both subscriptions ride the one socket.
    const frames = sock.sent.map((s) => JSON.parse(s))
    expect(frames).toContainEqual({ type: 'subscribe', conversation_id: 1 })
    expect(frames).toContainEqual({ type: 'subscribe', conversation_id: 2 })
  })

  it('reuses a CONNECTING socket - no duplicate while one is opening', async () => {
    const hub = await loadHub()
    hub.hubSubscribe(1)
    hub.hubSubscribe(2) // still CONNECTING
    expect(FakeWebSocket.instances.length).toBe(1)
  })

  it('fires the reconcile callback once after a drop-then-reconnect', async () => {
    vi.useFakeTimers()
    const hub = await loadHub()
    const reconciled: number[] = []
    hub.hubOnReconnect(() => reconciled.push(1))
    hub.hubSubscribe(1)
    const sock = FakeWebSocket.instances[0]
    sock.accept()
    // A clean open does NOT reconcile.
    expect(reconciled).toEqual([])
    expect(hub.hubIsSubscribed(1)).toBe(false)
    sock.onmessage?.({ data: JSON.stringify({ type: 'subscribed', conversation_id: 1 }) })
    expect(hub.hubIsSubscribed(1)).toBe(true)
    // The socket drops; the reconnect timer is scheduled.
    sock.drop()
    expect(hub.hubIsSubscribed(1)).toBe(false)
    expect(reconciled).toEqual([])
    vi.advanceTimersByTime(1000)
    expect(FakeWebSocket.instances.length).toBe(2)
    const sock2 = FakeWebSocket.instances[1]
    sock2.accept()
    // Exactly one reconcile per dropped-then-reopened socket.
    expect(reconciled).toEqual([1])
    // The subscription is re-sent on the new socket.
    const frames = sock2.sent.map((s) => JSON.parse(s))
    expect(frames).toContainEqual({ type: 'subscribe', conversation_id: 1 })
  })
})
