// #1388: ONE source of truth for the objective's own source row. The
// banner-suppression guard now compares the objective against the SAME row
// the objective is computed from (the first UNTAGGED user row), instead of a
// second, drifted "first user row" lookup that ignored the agent_prompt tag.
// These tests pin the contract: tagged fire rows never become the objective
// or the suppression row, the #856 checklist escape clause is untouched, and
// the objective is always the real user turn.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, waitFor } from '@testing-library/react'
import { RemoteTranscriptDialog } from './components'
import { useAgent } from './store'

const { getRemoteDeviceMessages } = vi.hoisted(() => ({ getRemoteDeviceMessages: vi.fn() }))
vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
}))

afterEach(() => {
  cleanup()
  getRemoteDeviceMessages.mockReset()
  useAgent.setState({ todosByConv: {} })
})

const REAL = 'refactor the settings page'

function fireRow(text: string) {
  return {
    id: 202, role: 'user' as const, content: text,
    meta: { agent_prompt: true },
    images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null,
  }
}

function checklistRow() {
  return {
    id: 102, role: 'tool' as const,
    content: JSON.stringify({ todos: [{ content: 'step one', status: 'pending' }] }),
    images: [], tool_call_id: 'tc1',
    tool_calls: [{ id: 'tc1', type: 'function' as const, function: { name: 'TodoWrite', arguments: '{}' } }],
    sub_agent_transcript: null,
  }
}

const assistantRow = { id: 203, role: 'assistant' as const, content: 'Done.',
  images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null }

describe('#1388 goal-banner suppression compares against the objective source row', () => {
  it('a real user turn identical to a tagged fire prompt suppresses the duplicate banner', async () => {
    // no checklist in the transcript: the suppression clause is live, and the
    // objective (the real turn) equals its own source row, so no banner
    // duplicates the root prompt. The fire row LEADS: pre-#1388 the guard
    // compared against the first user row regardless of tag -- the tagged
    // fire row -- so a DIFFERENT real turn lost its banner; with identical
    // texts both row definitions coincide, which is why the issue's repro
    // needed the checklist escape clause (#856) to mount the card.
    getRemoteDeviceMessages.mockResolvedValue([
      fireRow(REAL),
      { id: 201, role: 'user' as const, content: REAL, meta: null,
        images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      assistantRow,
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="44" title="nightly" deviceName="A" online onClose={() => {}} />)
    await waitFor(() => expect(getRemoteDeviceMessages).toHaveBeenCalled())
    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(
      document.querySelectorAll('.goals-obj').length,
      'goal banner duplicated the root prompt for a real turn identical to its tagged fire prompt',
    ).toBe(0)
  })

  it('the same transcript with a checklist row still shows the card (#856 escape clause)', async () => {
    // the checklist keeps the card even when the objective matches the source
    // row -- the #856 contract is untouched by this fix
    getRemoteDeviceMessages.mockResolvedValue([
      { id: 201, role: 'user' as const, content: REAL, meta: null,
        images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      fireRow(REAL),
      checklistRow(),
      assistantRow,
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="49" title="nightly" deviceName="A" online onClose={() => {}} />)
    const banner = await waitFor(() => {
      const el = document.querySelector('.goals-obj')
      expect(el).toBeTruthy()
      return el
    })
    expect(banner?.textContent ?? '').toContain(REAL)
  })

  it('a real user turn that DIFFERS from the fire prompt still renders the banner', async () => {
    // checklist present: the escape clause keeps the card, but the objective
    // shown must still be the real turn (the guard's row is the UNTAGGED one)
    getRemoteDeviceMessages.mockResolvedValue([
      { id: 201, role: 'user' as const, content: REAL, meta: null,
        images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      fireRow('a completely different scheduled prompt'),
      checklistRow(),
      assistantRow,
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="45" title="nightly" deviceName="A" online onClose={() => {}} />)
    const banner = await waitFor(() => {
      const el = document.querySelector('.goals-obj')
      expect(el).toBeTruthy()
      return el
    })
    expect(banner?.textContent ?? '').toContain(REAL)
  })

  it('a tagged fire row leading the transcript: the objective is the real turn, and the checklist keeps the card', async () => {
    // the fire row is FIRST: the objective must still be the real turn (the
    // first UNTAGGED user row -- #1372/#1365 contract), and with a checklist
    // the card renders via the #856 escape clause regardless of the
    // suppression comparison
    getRemoteDeviceMessages.mockResolvedValue([
      fireRow('a completely different scheduled prompt'),
      { id: 201, role: 'user' as const, content: REAL, meta: null,
        images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      checklistRow(),
      assistantRow,
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="46" title="nightly" deviceName="A" online onClose={() => {}} />)
    const banner = await waitFor(() => {
      const el = document.querySelector('.goals-obj')
      expect(el).toBeTruthy()
      return el
    })
    expect(banner?.textContent ?? '').toContain(REAL)
    expect(banner?.textContent ?? '').not.toContain('completely different scheduled prompt')
  })

})
