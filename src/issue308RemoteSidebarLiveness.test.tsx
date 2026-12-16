// Issue #308: remote-device conversation rows never show sidebar liveness
// signals. Remote status writes land under the `remote:<host>:<conv>` key
// while the sidebar read only numeric keys, and the remote turn path wrote
// statusByConv directly (bypassing setStatus), so the issue #25 finish
// signal could never fire for a remote turn.
//
// Key discipline (AC 4): ONE approach — the shared `setStatus` setter is made
// key-shape-agnostic. Remote turn writes flow through `setStatus`, the store
// tracks the on-screen remote chat via `activeRemoteKey` (the mirror of
// `conversationId` for `remote:` keys), and the finish-signal rule applies
// uniformly. Sidebar row liveness then just reads both key shapes.
//
// #1203: the remote turn POST answers immediately; the run's events
// arrive on the hub under the owner-qualified key. The POST itself stays
// real; a scripted fetch spy answers it (or fails admission).
// Run: npx vitest run src/issue308RemoteSidebarLiveness.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const { getRemoteDeviceMessages, listRemoteDeviceConversations } = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
  listRemoteDeviceConversations: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
  listRemoteDeviceConversations,
}))

import { DeviceGroups, RemoteTranscriptDialog } from './components'
import { useAgent } from './store'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'
import { hubResetForTests, hubDeliverForTests, hubAckForTests, remoteHubKey } from './runHub'
import type { RemoteDevice, WorkspaceRow } from './api'

const KEY = remoteConversationKey('host-a', '7')
const HUB_KEY = remoteHubKey('host-a', '7')

/** Answer the remote turn POST (or fail admission when `fail` is set). */
const mockTurnPost = (fail = false) => {
  vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
    const u = String(input)
    if (u.includes('/api/remote/devices/')) {
      if (fail) throw new Error('offline')
      return new Response(JSON.stringify({ run_started: true }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    }
    return new Response(JSON.stringify([]), { status: 200 })
  })
}

/** Deliver one run's hub frames for the remote key, inside act boundaries
 *  (the dialog's listeners write the store outside React's handlers). */
const scriptRun = async (events: Array<Record<string, unknown>>) => {
  for (const ev of events) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
      hubDeliverForTests({ type: 'run_event', conversation_id: HUB_KEY, event: ev })
    })
  }
}

const row = (content: string) => ({
  id: 1,
  role: 'user' as const,
  content,
  images: [],
  tool_call_id: null,
  tool_calls: null,
  sub_agent_transcript: null,
})

const device: RemoteDevice = { host_id: 'host-a', url: 'http://a', name: 'Host A', status: 'online', workspaces: [] }
const workspaces: WorkspaceRow[] = []

beforeEach(() => {
  hubResetForTests()
  getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
  listRemoteDeviceConversations.mockResolvedValue({ status: 'online', conversations: [] })
  useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {} })
  useRemoteConversations.setState({ transcripts: {} })
})

afterEach(() => {
  cleanup()
  hubResetForTests()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {} })
  useRemoteConversations.setState({ transcripts: {} })
})

describe('store: key-shape-agnostic setStatus (#308)', () => {
  it('a remote turn that ends off-screen leaves an ok signal under its remote key', () => {
    useAgent.setState({ statusByConv: { [KEY]: 'running-tool' }, activeRemoteKey: null })
    useAgent.getState().setStatus(KEY, 'idle')
    expect(useAgent.getState().finishedByConv[KEY]).toBe('ok')
  })

  it('a remote turn that fails off-screen leaves an error signal', () => {
    useAgent.setState({ statusByConv: { [KEY]: 'thinking' }, activeRemoteKey: null })
    useAgent.getState().setStatus(KEY, 'error')
    expect(useAgent.getState().finishedByConv[KEY]).toBe('error')
  })

  it('a remote turn watched in its own chat does not signal (Q4/Q8)', () => {
    useAgent.setState({ statusByConv: { [KEY]: 'thinking' }, activeRemoteKey: KEY })
    useAgent.getState().setStatus(KEY, 'idle')
    expect(useAgent.getState().finishedByConv[KEY]).toBeUndefined()
  })

  it('opening the remote chat clears its stale signal', () => {
    useAgent.setState({ statusByConv: { [KEY]: 'idle' }, finishedByConv: { [KEY]: 'ok' }, activeRemoteKey: null })
    useAgent.getState().setActiveRemoteKey(KEY)
    expect(useAgent.getState().finishedByConv[KEY]).toBeUndefined()
  })

  it('numeric-key behavior is unchanged (local rows never signal while on screen)', () => {
    useAgent.setState({ statusByConv: { '7': 'thinking' }, conversationId: 7, activeRemoteKey: KEY })
    useAgent.getState().setStatus('7', 'idle')
    expect(useAgent.getState().finishedByConv['7']).toBeUndefined()
  })
})

describe('sidebar: remote rows show liveness signals (#308)', () => {
  const renderSidebar = () =>
    render(
      <DeviceGroups
        devices={[device]}
        workspaces={workspaces}
        conversations={[]}
        onChange={() => {}}
        onOpenConversation={() => {}}
        adding={false}
        setAdding={() => {}}
      />,
    )

  const mountChatRow = async () => {
    listRemoteDeviceConversations.mockResolvedValue({
      status: 'online',
      conversations: [{ host_id: 'host-a', conversation_id: '7', title: 'device chat', workspace: null, updated_at: '2025-01-01', revision: '', sync_status: 'synced' }],
    })
    renderSidebar()
    await screen.findByText('device chat')
  }

  it('shows the running dots while a remote turn is thinking', async () => {
    await mountChatRow()
    expect(document.querySelector('.run-dots')).toBeNull()
    act(() => {
      useAgent.setState({ statusByConv: { [KEY]: 'thinking' } })
    })
    await waitFor(() => expect(document.querySelector('.run-dots')).not.toBeNull())
  })

  it('shows the red pill for a finished-with-error remote turn', async () => {
    await mountChatRow()
    act(() => {
      useAgent.setState({ finishedByConv: { [KEY]: 'error' } })
    })
    await waitFor(() => expect(document.querySelector('.run-bar-red')).not.toBeNull())
  })

  it('shows the green bar for a finished-ok remote turn', async () => {
    await mountChatRow()
    act(() => {
      useAgent.setState({ finishedByConv: { [KEY]: 'ok' } })
    })
    await waitFor(() => expect(document.querySelector('.run-bar-green')).not.toBeNull())
  })
})

describe('remote turn path (#308): status flows through setStatus', () => {
  it('a turn that ends after its chat closes leaves the finished signal', async () => {
    // #1203: the run is server-owned - closing the dialog cannot touch
    // it; the terminal event still arrives on the hub and settles the
    // status (the finished signal keys on that write).
    mockTurnPost()
    const { unmount } = render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    // On-screen while mounted: the store knows this remote chat is open.
    await screen.findAllByText('earlier message')
    expect(useAgent.getState().activeRemoteKey).toBe(KEY)

    fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'run it' } })
    // #1203: the send button's label flips to 'Running…' while a turn is
    // in flight; press Enter instead (the textarea's own send gesture).
    fireEvent.keyDown(screen.getByLabelText('Message this device chat'), { key: 'Enter' })
    // #1229 review: the send waits for the server's subscription ACK.
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: HUB_KEY })
    })
    await waitFor(() => expect(useAgent.getState().statusByConv[KEY]).toBe('thinking'))

    // Switch away: dialog closes; the RUN keeps going on the server.
    unmount()
    expect(useAgent.getState().activeRemoteKey).toBeNull()

    // The run's terminal event lands after the close.
    await scriptRun([{ type: 'done' }])
    await waitFor(() => expect(useAgent.getState().statusByConv[KEY]).toBe('idle'))
    expect(useAgent.getState().finishedByConv[KEY]).toBe('ok')
  })

  it('a turn watched in its own chat does not signal', async () => {
    mockTurnPost()
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message')
    fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'run it' } })
    fireEvent.keyDown(screen.getByLabelText('Message this device chat'), { key: 'Enter' })
    // #1229 review: the send waits for the server's subscription ACK.
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: HUB_KEY })
    })
    await scriptRun([{ type: 'done' }])
    await waitFor(() => expect(useAgent.getState().statusByConv[KEY]).toBe('idle'))
    expect(useAgent.getState().finishedByConv[KEY]).toBeUndefined()
  })

  it('a mid-run failure keeps the turn rows and leaves an error signal', async () => {
    // #1203: an in-run failure is a normal hub EVENT (not a rejected
    // POST) - the rows stay, and the remote row gets an error signal
    // instead of a silent rollback to idle.
    mockTurnPost()
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message')
    fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'run it' } })
    fireEvent.keyDown(screen.getByLabelText('Message this device chat'), { key: 'Enter' })
    // #1229 review: the send waits for the server's subscription ACK.
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: HUB_KEY })
    })
    await scriptRun([
      { type: 'text', text: 'partial reply' },
      { type: 'error', message: 'run died', fatal: true },
    ])
    // The failure lands mid-run: the turn's rows stay, and the remote row
    // gets an error signal instead of a silent rollback to idle.
    await waitFor(() => expect(useAgent.getState().statusByConv[KEY]).toBe('error'))
    const messages = useAgent.getState().messagesByConv[KEY] ?? []
    expect(messages.some((m) => m.role === 'assistant' && m.content.includes('partial reply'))).toBe(true)
    expect(useAgent.getState().finishedByConv[KEY]).toBeUndefined() // watched in its own chat
  })

  it('a rejected send (never started) still rolls back and does not signal', async () => {
    // #1203: the admission failure now arrives as a rejected POST.
    mockTurnPost(true)
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message')
    fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'run it' } })
    fireEvent.keyDown(screen.getByLabelText('Message this device chat'), { key: 'Enter' })
    // #1229 review: the send waits for the server's subscription ACK.
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: HUB_KEY })
    })
    await waitFor(() =>
      expect((useAgent.getState().messagesByConv[KEY] ?? []).some((m) => m.role === 'user' && m.content === 'run it')).toBe(false),
    )
    expect(useAgent.getState().statusByConv[KEY]).toBe('idle')
    expect(useAgent.getState().finishedByConv[KEY]).toBeUndefined()
  })
})
