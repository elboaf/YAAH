// Issue #401 review follow-up (CodeRabbit): the remote-device live stream
// stored tool results verbatim, so image rels inside ev.result stayed
// LOCAL-scoped and every streamed remote image (generate_image, view_image,
// MCP attachments) pointed at the viewer's own /api/images endpoint instead
// of the owning device's. History load scopes via scopeRemoteMedia; the
// live path must too.
//
// #1203: the remote turn POST answers immediately; the run's events
// arrive on the hub under the owner-qualified key (the POST itself
// stays real; a scripted fetch spy answers it).
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { act, cleanup, render, fireEvent, screen } from '@testing-library/react'
import { RemoteTranscriptDialog } from './components'
import { useAgent } from './store'
import { useRemoteConversations } from './remoteConversationStore'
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

describe('streamed remote tool results scope media to the device (#401)', () => {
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

  it('an image result arriving over the stream carries the remote ref', async () => {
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
    fireEvent.change(input, { target: { value: 'draw a gecko' } })
    // #1203: the send button's label flips to 'Running…' while a turn is
    // in flight; press Enter instead (the textarea's own send gesture).
    fireEvent.keyDown(input, { key: 'Enter' })

    // Script the run on the hub: the tool start/result, then done.
    const key = remoteHubKey('host-a', '7')
    for (const ev of [
      { type: 'tool_start', name: 'generate_image', call_id: 'call_r1', args: { prompt: 'a gecko' } },
      {
        type: 'tool_result',
        name: 'generate_image',
        call_id: 'call_r1',
        result: { images: ['generate_image/abc.png'], saved_to: 'ai-images/abc.png', display: 'inline' },
      },
      { type: 'done' },
    ]) {
      await act(async () => {
        await new Promise((r) => setTimeout(r, 0))
        hubDeliverForTests({ type: 'run_event', conversation_id: key, event: ev })
      })
    }

    // The inline ToolCallRow branch renders the artwork (unique alt); the
    // ticker chip's name text is not unique.
    await screen.findByAltText('generated image')
    const msgs = useAgent.getState().messagesByConv['remote:host-a:7'] ?? []
    const asst = msgs.filter((m) => m.role === 'assistant').pop()
    const call = asst?.toolCalls?.find((t) => t.id === 'call_r1')
    expect(call?.result).toBeTruthy()
    const images = (call!.result as { images?: string[] }).images ?? []
    expect(images[0]).toBe('remote-image:host-a:generate_image/abc.png')
  })
})
