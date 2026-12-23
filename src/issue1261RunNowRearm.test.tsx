// #1314: the restored v1 direct fire - runAgentNow keeps the one-shot
// flag and drops #1261's rearm (the inbox admission path that needed a
// manual re-arm gate is retired for created agents; a fire is a fire).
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

describe('#1314 runAgentNow request path', () => {
  it('a one-shot press sends only one_shot=true', async () => {
    stubOk()
    await runAgentNow('a1', { oneShot: true })
    const url = requestedUrl()
    expect(url).toContain('/api/agents/a1/run')
    expect(url).toContain('one_shot=true')
    expect(url).not.toContain('rearm=')
  })

  it('a regular (non-one-shot) press sends no query', async () => {
    stubOk()
    await runAgentNow('a1')
    const url = requestedUrl()
    expect(url).toContain('/api/agents/a1/run')
    expect(url).not.toContain('?')
  })
})
