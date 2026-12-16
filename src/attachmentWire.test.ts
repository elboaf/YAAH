import { afterEach, describe, expect, it, vi } from 'vitest'
import { queueMessage, postAgentTurn } from './api'

const fetchMock = vi.fn()

afterEach(() => { vi.unstubAllGlobals(); fetchMock.mockReset() })

const okJson = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })

describe('structured attachments on the wire (#142)', () => {
  it('postAgentTurn sends the attachments array alongside images', async () => {
    // #1203: the turn POST returns immediately; the attachments ride the
    // request body exactly as before.
    fetchMock.mockImplementation(async (_u: unknown, _init?: RequestInit) => {
      expect(String(_u)).toMatch(/\/api\/agent\/7$/)
      return okJson({ run_started: true })
    })
    vi.stubGlobal('fetch', fetchMock)
    const records = [{ name: 'a.txt', size: 3, content: 'abc' }]
    await postAgentTurn(7, 'hello', '.', undefined, [], [], false, records)
    const body = JSON.parse(String(fetchMock.mock.calls[0][1].body))
    expect(body.attachments).toEqual(records)
    expect(body.message).toBe('hello')
  })

  it('queueMessage sends the attachments array', async () => {
    fetchMock.mockImplementation(async (_u: unknown, _init?: RequestInit) => {
      expect(String(_u)).toMatch(/\/api\/agent\/7\/queue$/)
      return okJson({ ok: true, item: { id: 1, text: 'look', skills: [], images: [] } })
    })
    vi.stubGlobal('fetch', fetchMock)
    const records = [{ name: 'big.log', size: 204_800, path: '.yaah-attachments/big.log' }]
    await queueMessage(7, 'look', [], [], records)
    const body = JSON.parse(String(fetchMock.mock.calls[0][1].body))
    expect(body.attachments).toEqual(records)
  })
})
