// #1223 review (Minor): a stale overflow reload must not wipe a newer
// send's optimistic rows. An overflowed turn's saved-transcript reload
// is slow; the user closes the dialog (streamingRef resets on remount)
// and sends again; the OLDER reload's response lands after the new send
// and replaces both the send buffer and the transcript cache with a
// snapshot taken before the new send. The module-level send generation
// makes reloadSavedTranscript skip the stale write.
// Run: npx vitest run src/issue1223StaleOverflowReload.test.tsx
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
import type { RemoteDevice, WorkspaceRow } from './api'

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
const workspaces: WorkspaceRow[] = []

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

describe('stale overflow reload (#1223 review)', () => {
  it('a newer send survives a stale overflow reload landing after it', async () => {
    // Send 1: the stream overflows, then completes. Its reload is held
    // open until the test releases it - AFTER send 2 has started.
    let deliverFirst: ((ev: { type: string; text?: string }) => void) | null = null
    let resolveFirstStream: (() => void) | null = null
    let deliverSecond: ((ev: { type: string; text?: string }) => void) | null = null
    streamRemoteTurn.mockImplementationOnce((_h, _c, _m, _w, onEvent) => {
      deliverFirst = onEvent
      return new Promise<void>((resolve) => { resolveFirstStream = resolve })
    })
    // Hold the reload's transcript GET open: this is the slow window.
    // The mock distinguishes the dialog's initial fetch (default rows)
    // from the overflow reload's GET (held open).
    let resolveReload: ((rows: unknown[]) => void) | null = null
    getRemoteDeviceMessages.mockImplementation(async () => [row('earlier message')])
    const holdReload = () => {
      getRemoteDeviceMessages.mockImplementation(
        () => new Promise<unknown[]>((resolve) => { resolveReload = resolve }))
    }
    // Send 2: a normal stream that stays open. The second implementation
    // is installed only once send 1's completion handler has run, so it
    // cannot consume send 1's own call.
    const secondImpl = (_h: string, _c: string, _m: string, _w: string, onEvent: (ev: { type: string; text?: string }) => void) => {
      deliverSecond = onEvent
      return new Promise(() => { /* stays open */ })
    }

    render(dialog())
    await screen.findAllByText('earlier message')

    // --- Send 1 ---
    await act(async () => {
      fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'first' } })
    })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /send/i })) })
    await waitFor(() => expect(streamRemoteTurn).toHaveBeenCalledTimes(1))
    await act(async () => {
      deliverFirst!({ type: 'remote_stream_overflow' })
      deliverFirst!({ type: 'text', text: 'partial one' })
    })
    // The stream completes -> the overflow path calls reloadSavedTranscript,
    // whose GET is held open once the mock is installed below.
    getRemoteDeviceMessages.mockImplementationOnce(
      () => new Promise<unknown[]>((resolve) => { resolveReload = resolve }))
    await act(async () => { resolveFirstStream!() })
    await waitFor(() => expect(resolveReload).not.toBeNull())
    // Install send 2's stream mock now (after send 1's call is spent).
    streamRemoteTurn.mockImplementation(secondImpl as never)
    // The reload is still in flight...

    // --- Simulate the remount: close + reopen the dialog (fresh instance,
    // fresh streamingRef - the old instance's guard cannot see send 2). ---
    cleanup()
    // The remount's initial fetch must NOT steal the hold: restore the
    // default for it, re-arm after the remount settles.
    getRemoteDeviceMessages.mockImplementation(async () => [row('earlier message')])
    render(dialog())
    await screen.findAllByText('earlier message')
    holdReload()
    // --- Send 2 ---
    await act(async () => {
      fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'second' } })
    })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /send/i })) })
    await waitFor(() => expect(streamRemoteTurn).toHaveBeenCalledTimes(2))
    // Send 2's optimistic rows are in the buffer.
    await waitFor(() => expect(
      (useAgent.getState().messagesByConv[KEY] ?? []).some((m) => m.content === 'second')).toBe(true))

    // --- The stale reload lands NOW: its snapshot predates send 2. ---
    await act(async () => { resolveReload!([row('earlier message'), row('a saved row', 2)]) })
    // Let any pending writes settle.
    await act(async () => { await new Promise((r) => setTimeout(r, 50)) })

    // The stale write must have been SKIPPED: send 2's rows survive.
    const buffer = useAgent.getState().messagesByConv[KEY] ?? []
    expect(buffer.some((m) => m.content === 'second')).toBe(true)
    // The optimistic USER row of send 2 survives (id starts with the
    // remote-user- prefix; the exact timestamp varies).
    expect(buffer.some((m) => m.id.startsWith('remote-user-'))).toBe(true)
    // And the transcript cache was not replaced either (both stores stay
    // consistent - the fix skips both writes together).
    const cached = useRemoteConversations.getState().transcripts
    const cachedRows = Object.values(cached).flat() as Array<{ content?: string }>
    expect(cachedRows.some((m) => m.content === 'a saved row')).toBe(false)

    // Send 2's stream still delivers into its row.
    await act(async () => { deliverSecond!({ type: 'text', text: 'second partial' }) })
    await waitFor(() => expect(
      (useAgent.getState().messagesByConv[KEY] ?? []).some((m) => m.content === 'second partial')).toBe(true))
  })

  it('a reload with no newer send still applies (the fix is not a no-op)', async () => {
    let deliverFirst: ((ev: { type: string }) => void) | null = null
    let resolveFirstStream: (() => void) | null = null
    streamRemoteTurn.mockImplementation((_h, _c, _m, _w, onEvent) => {
      deliverFirst = onEvent
      return new Promise<void>((resolve) => { resolveFirstStream = resolve })
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message'), row('a saved row', 2)])

    render(dialog())
    await screen.findAllByText('earlier message')
    await act(async () => {
      fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'first' } })
    })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /send/i })) })
    await waitFor(() => expect(streamRemoteTurn).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(deliverFirst).not.toBeNull())
    await act(async () => { deliverFirst!({ type: 'remote_stream_overflow' }) })
    await act(async () => { resolveFirstStream!() })
    await waitFor(() => expect(
      (useAgent.getState().messagesByConv[KEY] ?? []).some((m) => m.content === 'a saved row')).toBe(true))
  })
})
