// #1261 review (bot): the UI one-shot press must re-arm the failed
// one-shot's manual-only gate. A paused agent's "run now" is the only
// manual re-press path; if runAgentNow drops the rearm flag, the renewed
// grant stays gated (retry park + manual_required) while the fresh grant
// is eligible immediately - the press looks successful but the failed one
// never runs.
// Run: npx vitest run src/issue1261RunNowRearm.test.tsx
import { afterEach, describe, expect, it, vi } from 'vitest'
import { runAgentNow } from './api'

const fetchMock = vi.fn()

afterEach(() => {
  vi.unstubAllGlobals()
  fetchMock.mockReset()
})

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

function stubOk() {
  fetchMock.mockResolvedValue(jsonResponse({ ok: true, queued: false }))
  vi.stubGlobal('fetch', fetchMock)
}

function requestedUrl(): string {
  return String(fetchMock.mock.calls[0][0])
}

describe('#1261 runAgentNow request path', () => {
  it('a one-shot press sends rearm=true - the UI re-press re-arms the gate', async () => {
    stubOk()
    await runAgentNow('a1', { oneShot: true, rearm: true })
    const url = requestedUrl()
    expect(url).toContain('/api/agents/a1/run')
    expect(url).toContain('one_shot=true')
    expect(url).toContain('rearm=true')
  })

  it('a regular (non-one-shot) press sends no rearm', async () => {
    stubOk()
    await runAgentNow('a1')
    const url = requestedUrl()
    expect(url).toContain('/api/agents/a1/run')
    expect(url).not.toContain('rearm=')
    expect(url).not.toContain('one_shot=')
  })

  it('a one-shot press without rearm keeps the old shape (no stray query)', async () => {
    stubOk()
    await runAgentNow('a1', { oneShot: true })
    const url = requestedUrl()
    expect(url).toContain('one_shot=true')
    expect(url).not.toContain('rearm=')
    expect(url).not.toContain('?&')
  })
})
