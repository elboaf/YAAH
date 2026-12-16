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

    // The stream completes CLEANLY - the done marker is the confirmed
    // closure (a bare EOF would not retire: a truncated response must
    // not clear a live question). No tool_result for the question.
    await act(async () => {
      deliver!({ type: 'done' })
      resolveStream!()
    })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).toBeUndefined())
    await waitFor(() => expect(screen.queryByText('Ship it?')).toBeNull())
  })

  it('retires EVERY question one turn asked (consecutive questions, both results dropped)', async () => {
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

    // One turn asks TWO questions in a row; the saturated tap drops
    // BOTH tool_results. The store keeps only the latest card, but
    // the retire set must carry BOTH ids - tracking only the first
    // left the second card visible after completion.
    await act(async () => {
      deliver!({ type: 'tool_start', name: 'ask_user', call_id: 'call-A', args: { question: 'First?', options: [] } })
      deliver!({ type: 'tool_start', name: 'ask_user', call_id: 'call-B', args: { question: 'Second?', options: [] } })
    })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]?.callId).toBe('call-B'))

    await act(async () => {
      deliver!({ type: 'done' })
      resolveStream!()
    })
    // Both of this send's cards are retired (the store holds at most
    // one remote card at a time; the set guarantees the LATEST is
    // the one cleared, and a second send's own card would be a
    // different id).
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).toBeUndefined())
  })

  it('an early clean EOF with no done marker does NOT retire a live question', async () => {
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

    await act(async () => {
      deliver!({ type: 'tool_start', name: 'ask_user', call_id: 'call-live', args: { question: 'Still live?', options: [] } })
    })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).not.toBeNull())

    // The stream ends with NO done/stopped marker: a truncated
    // response, not a confirmed closure. The card must survive.
    await act(async () => { resolveStream!() })
    await waitFor(() => expect(
      (useAgent.getState().messagesByConv[KEY] ?? []).length).toBeGreaterThan(0))
    expect(useAgent.getState().pendingQuestions[KEY]?.callId).toBe('call-live')
  })

  it('a saturated stream delivers the closure marker on drain and retires the card (#1223 round-3 follow-up)', async () => {
    // The saturated sequence: the ask_user start queues, the tap
    // saturates, the turn's done event is DROPPED, and the backend
    // reports the confirmed closure on drain (remote_turn_closed -
    // the tap's own record). The retire must fire on that marker;
    // a bare EOF would leave the card stale.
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

    // The queued ask_user start drains; the overflow marker says the
    // tail lost output; the done event never arrives (dropped).
    await act(async () => {
      deliver!({ type: 'tool_start', name: 'ask_user', call_id: 'call-sat', args: { question: 'Ship it?', options: [] } })
      deliver!({ type: 'remote_stream_overflow' })
    })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]?.callId).toBe('call-sat'))

    // The stream ends: NO done/stopped in the queue, but the drain
    // delivered the tap's confirmed-closure marker.
    await act(async () => {
      deliver!({ type: 'remote_turn_closed' })
      resolveStream!()
    })
    await waitFor(() => expect(
      (useAgent.getState().messagesByConv[KEY] ?? []).length).toBeGreaterThan(0))
    // The confirmed closure retires this send's card.
    expect(useAgent.getState().pendingQuestions[KEY]).toBeUndefined()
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

    // #1223 round-3 follow-up (bot): the replacement shape - this
    // send OPENS its own question first (the set is non-empty), then
    // a newer turn's question REPLACES it in the store while this
    // stream is still open. The done marker confirms closure: the
    // retire is call-id scoped, so the newer turn's card survives
    // and this send's own (already replaced) card is a no-op.
    await act(async () => {
      deliver!({ type: 'tool_start', name: 'ask_user', call_id: 'call-own', args: { question: 'My own question?', options: [] } })
    })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]?.callId).toBe('call-own'))

    // A newer turn's question replaces this send's card in the store.
    useAgent.getState().setPendingQuestion({
      callId: 'call-newer',
      question: 'Newer turn question?',
      options: [{ label: 'Yes' }],
      convKey: KEY,
    })
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]?.callId).toBe('call-newer'))

    await act(async () => {
      deliver!({ type: 'done' })
      resolveStream!()
    })
    await waitFor(() => expect(
      (useAgent.getState().messagesByConv[KEY] ?? []).length).toBeGreaterThan(0))
    // The newer turn's card survives the completion retire.
    expect(useAgent.getState().pendingQuestions[KEY]?.callId).toBe('call-newer')
  })
})