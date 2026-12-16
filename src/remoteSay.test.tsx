// #226 slice C: the remote device-chat composer ignored `say` events
// entirely, so briefings never landed on remote transcript messages —
// MessageView's say-line (and the say-only fallback) could never fire
// there. Pins the capture: a {"type":"say","text":...} event from the
// remote run reaches the transcript message.
//
// #1203: the remote turn POST answers immediately; the run's events
// arrive on the hub under the owner-qualified key (the POST itself
// stays real; a scripted fetch spy answers it).
//
// Run: npx vitest run src/remoteSay.test.tsx
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { act, cleanup, render, fireEvent, screen } from '@testing-library/react'
import { RemoteTranscriptDialog } from './components'
import { useAgent } from './store'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'
import { hubResetForTests, hubDeliverForTests, remoteHubKey } from './runHub'

const { getRemoteDeviceMessages } = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
}))

const row = (content: string) => ({
  id: 1,
  role: 'user',
  content,
  images: [],
  tool_call_id: null,
  tool_calls: null,
  sub_agent_transcript: null,
})

describe('remote composer captures say briefings (#226)', () => {
  beforeEach(() => {
    hubResetForTests()
    useAgent.setState({
      conversationId: 7,
      messagesByConv: {},
      statusByConv: {},
      pendingQuestions: {},
    })
    useRemoteConversations.setState({ transcripts: {} })
  })

  afterEach(() => {
    cleanup()
    hubResetForTests()
    getRemoteDeviceMessages.mockReset()
    vi.restoreAllMocks()
    useAgent.setState({ conversationId: 7, messagesByConv: {} })
    useRemoteConversations.setState({ transcripts: {} })
  })

  it('lands the briefing on the transcript message', async () => {
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })

    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message')

    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    // #1203: the send button's label flips to 'Running…' while a turn is
    // in flight; press Enter instead (the textarea's own send gesture).
    fireEvent.keyDown(input, { key: 'Enter' })

    // Script the run on the hub: text, say, then the terminal event.
    const key = remoteHubKey('host-a', '7')
    for (const ev of [
      { type: 'text', text: 'Visible remote answer.' },
      { type: 'say', text: 'Remote briefing line.' },
      { type: 'done' },
    ]) {
      await act(async () => {
        await new Promise((r) => setTimeout(r, 0))
        hubDeliverForTests({ type: 'run_event', conversation_id: key, event: ev })
      })
    }

    await screen.findByText('Visible remote answer.')
    const msgs = useAgent.getState().messagesByConv['remote:host-a:7'] ?? []
    const asst = msgs.filter((m) => m.role === 'assistant').pop()
    expect(asst?.say).toBe('Remote briefing line.')
    // The transcript cache the dialog renders from carries it too.
    expect(
      useRemoteConversations.getState().transcripts[remoteConversationKey('host-a', '7')]?.filter((m) => m.role === 'assistant').pop()?.say,
    ).toBe('Remote briefing line.')
  })
})
