import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
// #1229 review round 16: the refcount test drives the REAL hub module
// (jsdom's WebSocket is stubbed - connect() gives up quietly and
// sendFrame buffers offline frames per key).
import { hubSubscribe, hubUnsubscribe, hubIsSubscribed, hubResetForTests, wantedForTests, unsubscribeFramesForTests } from './runHub'
import { api, postAgentHandoffAccept, postRemoteTurn, ttsTest } from './api'

const fetchMock = vi.fn()

afterEach(() => { vi.unstubAllGlobals(); fetchMock.mockReset() })

beforeEach(() => {
  hubResetForTests()
})

describe('remote conversation edit API contract', () => {
  it('uses owner-scoped local routes for edits, never exposing remote credentials', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'content-type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api('/api/remote/devices/host%2Fa/conversations/7/lease', { method: 'POST', body: JSON.stringify({ revision: 'r:1' }) })
    expect(fetchMock.mock.calls[0][0]).toBe('/api/remote/devices/host%2Fa/conversations/7/lease')
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ revision: 'r:1' })
    expect(JSON.stringify(fetchMock.mock.calls[0][1].headers)).not.toContain('passphrase')
  })
})

describe('remote turn POST bridging (#110, #1203)', () => {
  it('posts to the owner-qualified device turn endpoint and returns immediately', async () => {
    // #1203: the endpoint answers {"run_started": true} at once; every
    // event arrives on the hub WebSocket - there is no response stream.
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ run_started: true }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }))
    vi.stubGlobal('fetch', fetchMock)

    await postRemoteTurn('host-a', '7', 'fix the bug', 'remote:host-a:/repo')

    const [calledUrl, init] = fetchMock.mock.calls[0]
    expect(calledUrl).toBe('/api/remote/devices/host-a/turns/7')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({ message: 'fix the bug', workspace: 'remote:host-a:/repo' })
    expect(JSON.stringify(init.headers)).not.toContain('passphrase')
  })

  it('surfaces HTTP failures from the turn endpoint', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ detail: 'a turn is already running in this conversation' }), { status: 409 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(postRemoteTurn('host-a', '7', 'go', 'remote:host-a:/repo'))
      .rejects.toThrow(/409.*already running/s)
  })
})

// ------------------------------------------------------------------ #205 remote TTS

describe('#205 ttsTest (Settings Test button)', () => {
  it('POSTs the sample to /api/tts/test and reports ok', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'content-type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    const r = await ttsTest('af_heart', 1.0)
    expect(r.ok).toBe(true)
    const [u, init] = fetchMock.mock.calls[0]
    expect(u).toBe('/api/tts/test')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({ voice: 'af_heart', speed: 1.0, engine: undefined })
  })

  it('carries the on-screen engine draft so Test reflects unsaved edits', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'content-type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await ttsTest('af_heart', 1.0, 'remote')
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ voice: 'af_heart', speed: 1.0, engine: 'remote' })
  })

  it('surfaces the backend detail on failure (502 remote error, 400 validation)', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ detail: 'HTTP 401: Incorrect API key' }), { status: 502 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(ttsTest('af_heart', 1.0)).rejects.toThrow('Incorrect API key')
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ detail: 'text must not be empty' }), { status: 400 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(ttsTest('af_heart', 1.0)).rejects.toThrow('text must not be empty')
  })
})

describe('handoff custody accept route (#1229 round 8)', () => {
  it('posts to the SINGULAR /api/agent route the server registers', async () => {
    // The client once posted to /api/agents/{id}/handoff-accept (the
    // PLURAL prefix) - the server registers /api/agent/{id}/handoff-accept,
    // so every accept 404'd silently (best-effort catch swallowed it).
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'content-type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await postAgentHandoffAccept(9)
    expect(fetchMock.mock.calls[0][0]).toBe('/api/agent/9/handoff-accept')
    expect(fetchMock.mock.calls[0][1].method).toBe('POST')
  })
})

describe('#1229 review round 16: the hub subscription refcount', () => {
  it('keeps the shared subscription alive until the LAST consumer releases', async () => {
    // finding #8 (runHub.ts:225): composer and RunHubMirror subscribe to
    // the same conversation; the mirror's cleanup (a chat switch
    // mid-turn) must NOT delete the shared subscription - the send's
    // live feed keeps the key, and the wire unsubscribe fires only on
    // the last release (reconnect re-subscribes from `wanted`).
    // jsdom has no live socket: the wire subscribe never gets its ACK,
    // so `subscribed` stays empty until a subscribed-ack frame lands -
    // the pins ride `wanted` (what reconnect restores) and the wire
    // unsubscribe frames.
    const key = 4242
    hubSubscribe(key)
    hubSubscribe(key)
    // Two consumers hold the key.
    expect(wantedForTests().has(key)).toBe(true)
    // The FIRST release (a chat switch mid-turn): the send's live feed
    // keeps the subscription - no wire unsubscribe, `wanted` intact.
    hubUnsubscribe(key)
    expect(wantedForTests().has(key)).toBe(true)
    expect(unsubscribeFramesForTests()).toHaveLength(0)
    // The LAST release: the key leaves `wanted` and the wire
    // unsubscribe fires (reconnect would no longer restore it).
    hubUnsubscribe(key)
    expect(wantedForTests().has(key)).toBe(false)
    expect(unsubscribeFramesForTests()).toEqual([
      { type: 'unsubscribe', conversation_id: key },
    ])
    // A re-subscribe works normally afterwards (the refcount restarts).
    hubSubscribe(key)
    expect(wantedForTests().has(key)).toBe(true)
  })
})
