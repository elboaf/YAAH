// #1365: the remote transcript dialog's goal banner must never re-expand a
// scheduled fire's collapsed agent-prompt row (#198 chip contract). A row
// tagged meta.agent_prompt is a fire prompt, not the user's objective
// (#1346's backend rule, now the remote banner's too).
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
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

const FIRE_PROMPT =
  'summarize commits\n\n# Standing instructions\n\n- keep it under 10 lines\n- never force push'

function fireRow() {
  return {
    id: 101, role: 'user' as const, content: FIRE_PROMPT,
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

describe('#1365 remote objective banner vs tagged agent_prompt rows', () => {
  it('a tagged fire prompt never renders as the goal banner, even with a checklist', async () => {
    getRemoteDeviceMessages.mockResolvedValue([
      fireRow(),
      checklistRow(),
      { id: 103, role: 'assistant', content: 'Done.', images: [],
        tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />)
    // the #198 chip still renders the tagged row (collapsed, correct)
    const chip = await screen.findByText(/Agent prompt/)
    expect(chip).toBeTruthy()
    // the goal banner must not leak the standing-instructions blob
    const bannerText = document.querySelector('.goals-obj')?.textContent ?? ''
    expect(
      bannerText.includes('Standing instructions'),
      `goal banner leaks the standing-instructions blob: ${JSON.stringify(bannerText)}`,
    ).toBe(false)
  })

  it('a tagged fire row BEFORE the real user turn still yields that turn as the objective', async () => {
    // #1372 review round: distinguishes "skip tagged rows" from "only check
    // the first user row" — the fire row leads, the real turn follows.
    getRemoteDeviceMessages.mockResolvedValue([
      fireRow(),
      { id: 202, role: 'user' as const, content: 'refactor the settings page',
        meta: null, images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      checklistRow(),
      { id: 203, role: 'assistant', content: 'Done.', images: [],
        tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="44" title="nightly" deviceName="A" online onClose={() => {}} />)
    const banner = await waitFor(() => {
      const el = document.querySelector('.goals-obj')
      expect(el).toBeTruthy()
      return el
    })
    expect(banner?.textContent ?? '').toContain('refactor the settings page')
    expect(banner?.textContent ?? '').not.toContain('Standing instructions')
  })

  it('an agent chat with a real user turn shows THAT turn as the objective', async () => {
    getRemoteDeviceMessages.mockResolvedValue([
      { id: 201, role: 'user' as const, content: 'refactor the settings page',
        meta: null, images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      fireRow(),
      checklistRow(),
      { id: 203, role: 'assistant', content: 'Done.', images: [],
        tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="43" title="nightly" deviceName="A" online onClose={() => {}} />)
    const banner = await waitFor(() => {
      const el = document.querySelector('.goals-obj')
      expect(el).toBeTruthy()
      return el
    })
    expect(banner?.textContent ?? '').toContain('refactor the settings page')
    expect(banner?.textContent ?? '').not.toContain('Standing instructions')
  })
})

// #1387: the sibling of #1365's leak - #1372's skip leaves remoteObjective ''
// on a fire-only chat, but the banner condition's todos clause still mounted
// the card, rendering an EMPTY objective line above the checklist. The card
// may still show (the #856 checklist intent), but never with a hollow line.
describe('#1387 fire-only chat with a checklist: no empty objective line', () => {
  it('renders the checklist without an empty goal objective line', async () => {
    getRemoteDeviceMessages.mockResolvedValue([
      fireRow(),
      checklistRow(),
      { id: 103, role: 'assistant', content: 'Done.', images: [],
        tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="45" title="nightly" deviceName="A" online onClose={() => {}} />)
    // the checklist still renders (#856 intent preserved)
    const card = await waitFor(() => {

      const el = document.querySelector('.goals-card')

      expect(el).toBeTruthy()

      return el!

    })

    expect(card.querySelector('.goals-row')).toBeTruthy()
    // the hollow objective line is GONE: no empty .goals-obj div
    const obj = document.querySelector('.goals-obj')
    expect(obj, 'fire-only chat renders an empty goal objective line').toBeNull()
  })

  it('a real (untagged) objective still renders the line with the checklist', async () => {
    getRemoteDeviceMessages.mockResolvedValue([
      { id: 201, role: 'user' as const, content: 'refactor the settings page',
        meta: null, images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      checklistRow(),
      { id: 203, role: 'assistant', content: 'Done.', images: [],
        tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ])
    render(<RemoteTranscriptDialog hostId="host-a" conversationId="46" title="nightly" deviceName="A" online onClose={() => {}} />)
    const banner = await waitFor(() => {
      const el = document.querySelector('.goals-obj')
      expect(el).toBeTruthy()
      return el
    })
    expect(banner?.textContent ?? '').toContain('refactor the settings page')
  })
})
