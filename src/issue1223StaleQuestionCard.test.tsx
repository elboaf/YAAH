// #1223 review round 3: a saturated tap can drop the ask_user
// tool_result, so a QUEUED ask_user start drains AFTER the turn
// closed and the answer card would stay open for a call that no
// longer accepts answers. The clean-completion path now retires
// exactly this send's own card (call-id scoped: a newer turn's
// live question survives).
// Run: npx vitest run src/issue1223StaleQuestionCard.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const { getRemoteDeviceMessages, listRemoteDeviceConversations, streamRemoteTurn } = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
  listRemoteDeviceConversations: vi.fn(),
  streamRemoteTurn: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
  listRemoteDeviceConversations,
  streamRemoteTurn,
}))

import { RemoteTranscriptDialog } from './components'
import { useAgent } from './store'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'
import type { RemoteDevice } from './api'

const KEY = remoteConversationKey('host-a', '7')

const row = (content: string, id = 1) => ({
  id,
  role: 'user' as const,
  content,
  images: [],
  tool_call_id: null,
  tool_calls: null,
  sub_agent_transcript: null,
})

const device: RemoteDevice = { host_id: 'host-a', url: 'http://a', name: 'Host A', status: 'online', workspaces: [] }

const dialog = () => (
  <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="Remote chat" online deviceName="Host A" onClose={() => {}} />
)

beforeEach(() => {
  getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
  listRemoteDeviceConversations.mockResolvedValue({ status: 'online', conversations: [] })
  useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {}, pendingQuestions: {} })
  useRemoteConversations.setState({ transcripts: {} })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {}, pendingQuestions: {} })
  useRemoteConversations.setState({ transcripts: {} })
})

describe('stale queued question card (#1223 review round 3)', () => {
  it('a clean completion retires this send\'s ask_user card (dropped tool_result)', async () => {
    let deliver: ((ev: { type: string; text?: string; name?: string; call_id?: string; args?: unknown }) => void) | null = null
    let resolveStream: (() => void) | null = null
    streamRemoteTurn.mockImplementation((_h, _c, _m, _w, onEvent) => {
      deliver = onEvent
      return new Promise<void>((resolve) => { resolveStream = resolve })
    })

    render(dialog())
    await screen.findAllByText('earlier message')

    await act(async () => {
      fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'go' } })
    })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /send/i })) })
    await waitFor(() => expect(streamRemoteTurn).toHaveBeenCalledTimes(1))

    // The ask_user start arrives - the card opens. Its tool_result is
    // the event the saturated tap DROPPED (never delivered here).
    await act(async () => {
      deliver!({ type: 'tool_start', name: 'ask_user', call_id: 'call-1', args: { question: 'Ship it?', options: [{ label: 'Yes' }, { label: 'No' }] } })
    })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).not.toBeNull())
    expect(useAgent.getState().pendingQuestions[KEY]?.callId).toBe('call-1')
    // The card renders (an option row the user could click).
    await waitFor(() => expect(screen.getByText('Ship it?')).toBeTruthy())

    // The stream completes CLEANLY - no error, no tool_result for the
    // question. The fix retires this send's card on completion.
    await act(async () => { resolveStream!() })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).toBeUndefined())
    await waitFor(() => expect(screen.queryByText('Ship it?')).toBeNull())
  })

  it('a clean completion leaves a NEWER turn\'s live question alone', async () => {
    let deliver: ((ev: { type: string; text?: string; name?: string; call_id?: string; args?: unknown }) => void) | null = null
    let resolveStream: (() => void) | null = null
    streamRemoteTurn.mockImplementation((_h, _c, _m, _w, onEvent) => {
      deliver = onEvent
      return new Promise<void>((resolve) => { resolveStream = resolve })
    })

    render(dialog())
    await screen.findAllByText('earlier message')

    await act(async () => {
      fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'go' } })
    })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /send/i })) })
    await waitFor(() => expect(streamRemoteTurn).toHaveBeenCalledTimes(1))

    // This send opens NO question of its own (openedQuestionCallId
    // stays null); a DIFFERENT, newer turn's question is already in
    // the store when this stream completes.
    useAgent.getState().setPendingQuestion({
      callId: 'call-newer',
      question: 'Newer turn question?',
      options: [{ label: 'Yes' }],
      convKey: KEY,
    })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).not.toBeNull())

    await act(async () => { resolveStream!() })
    await waitFor(() => expect(
      (useAgent.getState().messagesByConv[KEY] ?? []).length).toBeGreaterThan(0))
    // The newer turn's card survives the completion retire.
    expect(useAgent.getState().pendingQuestions[KEY]?.callId).toBe('call-newer')
  })
})