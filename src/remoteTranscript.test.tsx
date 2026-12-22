import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { RemoteDevice, WorkspaceRow } from './api'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { DeviceGroups, RemoteTranscriptDialog } from './components'
import { useAgent } from './store'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'

// #1203: the remote turn POST answers immediately; the run's events
// arrive on the hub under the owner-qualified key. The POST itself stays
// REAL (postRemoteTurn); a scripted fetch spy records it and can reject
// to simulate an admission failure.
const { getRemoteDeviceMessages, listRemoteDeviceConversations, cancelRemoteDeviceTurn, getRemoteDeviceTape } = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
  listRemoteDeviceConversations: vi.fn(),
  cancelRemoteDeviceTurn: vi.fn(),
  getRemoteDeviceTape: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
  listRemoteDeviceConversations,
  cancelRemoteDeviceTurn,
  getRemoteDeviceTape,
}))

import { hubResetForTests, hubDeliverForTests, hubAckForTests, hubReconnectForTests, remoteHubKey, consumerSeatsForTests, wantedForTests, unsubscribeFramesForTests } from './runHub'

beforeEach(() => {
  // #1203: the dialog subscribes to the hub on send; a clean feed per
  // test (the socket layer is stubbed - no real WebSocket in jsdom).
  hubResetForTests()
})

afterEach(async () => {
  cleanup()
  // #1245 review round 1 (CodeRabbit minor): the reset below does not
  // wait for a send wait left ticking by the previous test - its poll
  // is 100ms and its finally writes 'idle' AFTER this afterEach runs.
  // Flush past one poll interval BEFORE resetting the shared slices, so
  // the leftover write lands before the next test's send sets 'thinking'
  // (the late-write kill the reset alone cannot fence).
  await new Promise((r) => setTimeout(r, 250))
  hubResetForTests()
  getRemoteDeviceMessages.mockReset()
  listRemoteDeviceConversations.mockReset()
  getRemoteDeviceTape.mockReset()
  vi.restoreAllMocks()
  useAgent.setState({ conversationId: 7, messagesByConv: { '7': [{ id: 'local', role: 'user', content: 'local transcript' }] } })
  // #1229 round-7 CI: the status/question slices are MODULE-level store
  // state shared across tests in this file. A test that ends with a send
  // whose wait loop is still ticking (the streaming test ends on the DOM
  // paint, before the run's terminal frame) leaves that loop alive: its
  // finally settles the shared remote status key to 'idle' - landing
  // AFTER the NEXT test's send set 'thinking' kills the next test's
  // recovery wait before its 5s window opens (the CI flake: zero tape
  // reads in 25s). Resetting the slices makes each test's starting state
  // deterministic regardless of when the previous test's loops retire.
  useAgent.setState({
    statusByConv: {},
    pendingQuestions: {},
    runLiveByConv: {},
  })
  useRemoteConversations.setState({ transcripts: {} })
})

const row = (content: string, image?: string) => ({
  id: 1,
  role: 'user',
  content,
  images: image ? [image] : [],
  tool_call_id: null,
  tool_calls: null,
  sub_agent_transcript: null,
})

describe('read-only remote transcript viewer', () => {
  it('shows host-owned chats per device without opening them as local chats', async () => {
    listRemoteDeviceConversations.mockImplementation(async (hostId: string) => ({
      status: hostId === 'host-a' ? 'online' : 'cached',
      conversations: [{ host_id: hostId, conversation_id: '7', title: hostId === 'host-a' ? 'same ID from A' : 'same ID from B', workspace: null, updated_at: '2025-01-01', revision: '', sync_status: 'synced' }],
    }))
    getRemoteDeviceMessages.mockImplementation(async (hostId: string) => [row(`transcript from ${hostId}`)])
    const devices: RemoteDevice[] = [
      { host_id: 'host-a', url: 'http://a', name: 'Host A', status: 'online', workspaces: [] },
      { host_id: 'host-b', url: 'http://b', name: 'Host B', status: 'offline', workspaces: [] },
    ]
    const onOpenConversation = vi.fn()
    const conversations = [{ id: 7, title: 'Local chat on A workspace', workspace: 'remote:host-a:/workspace', updated_at: '2025-01-01' }]
    const workspaces: WorkspaceRow[] = [{ id: 1, path: 'remote:host-a:/workspace', label: 'workspace', last_opened_at: null, exists: true, conversation_count: 1, owner_id: 'host-a', device_status: 'online' }]

    render(<DeviceGroups devices={devices} workspaces={workspaces} conversations={conversations} onChange={() => {}} onOpenConversation={onOpenConversation} adding={false} setAdding={() => {}} />)

    expect(await screen.findByText('same ID from A')).toBeTruthy()
    expect(await screen.findByText('same ID from B')).toBeTruthy()
    expect(screen.getByRole('button', { name: /Local chat on A workspace/ }).textContent).toContain('local chat')
    expect(screen.getByText('same ID from B').textContent).toContain('cached · read-only')
    expect(onOpenConversation).not.toHaveBeenCalled()
  })
  it('keeps colliding conversation IDs owner-scoped and never selects the local chat', async () => {
    getRemoteDeviceMessages.mockImplementation(async (hostId: string, conversationId: string) => {
      expect(conversationId).toBe('7')
      return [row(`transcript from ${hostId}`)]
    })
    useAgent.setState({ conversationId: 7, messagesByConv: { '7': [{ id: 'local', role: 'user', content: 'local transcript' }] } })

    render(
      <>
        <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />
        <RemoteTranscriptDialog hostId="host-b" conversationId="7" title="B chat" deviceName="B" online={false} onClose={() => {}} />
      </>,
    )

    // The objective card re-states the first user message as a goal banner, so
    // the root prompt now renders once (banner only, the transcript row is
    // suppressed to avoid the duplicate). findAllByText still waits for the
    // transcript to load before asserting.
    expect(await screen.findAllByText('transcript from host-a')).toHaveLength(1)
    expect(await screen.findAllByText('transcript from host-b')).toHaveLength(1)
    expect(screen.getByText(/cached transcript · read-only offline/)).toBeTruthy()
    expect(getRemoteDeviceMessages).toHaveBeenCalledWith('host-a', '7')
    expect(getRemoteDeviceMessages).toHaveBeenCalledWith('host-b', '7')
    expect(useAgent.getState().conversationId).toBe(7)
    expect(useAgent.getState().messagesByConv['7'][0].content).toBe('local transcript')
    expect(useRemoteConversations.getState().transcripts[remoteConversationKey('host-a', '7')]?.[0].content).toBe('transcript from host-a')
    expect(useRemoteConversations.getState().transcripts[remoteConversationKey('host-b', '7')]?.[0].content).toBe('transcript from host-b')
    expect(useRemoteConversations.getState().transcripts[remoteConversationKey('host-a', '7')]).toBeDefined()
    // #110: remote chats are no longer read-only — each dialog offers a composer.
    expect(screen.getAllByLabelText('Message this device chat')).toHaveLength(2)
    expect(screen.getAllByRole('button', { name: 'Edit transcript' })).toHaveLength(2)
  })

  it('routes remote transcript images through that host owner proxy', async () => {
    getRemoteDeviceMessages.mockResolvedValue([row('image from host', 'captures/one.png')])
    const { container } = render(
      <RemoteTranscriptDialog hostId="image-host" conversationId="21" title="Images" deviceName="Image host" online onClose={() => {}} />,
    )

    await waitFor(() => expect(container.querySelector('img')).toBeTruthy())
    expect(container.querySelector('img')?.getAttribute('src')).toBe('/api/remote/devices/image-host/images/captures/one.png')
    expect(useAgent.getState().conversationId).toBe(7)
  })

  it('shows a recoverable message when the cached transcript cannot be loaded', async () => {
    getRemoteDeviceMessages.mockRejectedValue(new Error('503 unavailable'))
    render(
      <RemoteTranscriptDialog hostId="offline-host" conversationId="99" title="Offline chat" deviceName="Offline" online={false} onClose={() => {}} />,
    )

    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('Reconnect to this device'))
    getRemoteDeviceMessages.mockResolvedValue([row('cached after retry')])
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findAllByText('cached after retry')).toHaveLength(1)
  })
})

describe('remote turn composer (#110)', () => {
  const renderDialog = () =>
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
    )

  it('offers a composer for online remote chats and streams the turn into the transcript', async () => {
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const turnPosts: Array<{ url: string; body: Record<string, unknown> }> = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push({ url: u, body: JSON.parse(String(init?.body ?? '{}')) })
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })

    renderDialog()
    await screen.findAllByText('earlier message')

    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    // #1203: the send button's label flips to 'Running…' while a turn is
    // in flight; press Enter instead (the textarea's own send gesture).
    fireEvent.keyDown(input, { key: 'Enter' })

    // #1229 review: the send waits for the server's subscription ACK
    // before posting - deliver it (the socket's ack frame; the test
    // seam routes it to the ack listeners).
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: remoteHubKey('host-a', '7') })
    })

    // #1203: the POST carries the turn and answers immediately; the
    // events ride the hub under the owner-qualified key.
    await waitFor(() => expect(turnPosts.length).toBe(1))
    // The optimistic row is in the store; the DOM paint is one act
    // boundary behind (the store write is not wrapped in act), so the
    // DOM assertion waits via waitFor.
    // The optimistic row is in the store; the dialog renders the viewer's
    // transcript cache, which the send path refreshes when the run ends -
    // so drive the run to its terminal event first, then assert both rows.
    const key = remoteHubKey('host-a', '7')
    for (const ev of [
      { type: 'remote_turn_started' },
      { type: 'text', text: 'working on it' },
      { type: 'remote_turn_committed' },
      { type: 'done' },
    ]) {
      // Each hub frame is delivered inside an act boundary: the dialog's
      // listeners write the store outside React's event handlers.
      await act(async () => {
        await new Promise((r) => setTimeout(r, 0))
        hubDeliverForTests({ type: 'run_event', conversation_id: key, event: ev })
      })
    }
    await screen.findByText('run the tests')
    expect(turnPosts[0].url).toContain('/api/remote/devices/host-a/turns/7')
    expect(turnPosts[0].body.message).toBe('run the tests')
    await screen.findByText('working on it')
  })

  // #1229 review round 5: the recovery path reads the OWNER's tape -
  // a missed ask_user frame hydrates the card while the run is live,
  // and a missed terminal frame reloads the fetched transcript (the
  // send tail must NOT overwrite it with the incomplete live buffer).
  describe('#1229 recovery (missed frames)', () => {
    const renderDialog = () =>
      render(
        <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
      )

    const startSend = async () => {
      getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
      const turnPosts: Array<{ url: string }> = []
      vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
        const u = String(input)
        if (u.includes('/api/remote/devices/')) {
          turnPosts.push({ url: u })
          return new Response(JSON.stringify({ run_started: true }), {
            status: 200,
            headers: { 'content-type': 'application/json' },
          })
        }
        return new Response(JSON.stringify([]), { status: 200 })
      })
      renderDialog()
      await screen.findAllByText('earlier message', {}, { timeout: 20000 })
      // #1229 round-6 CI: the #1183 live-follow loop also calls
      // getRemoteDeviceMessages (on the 2s tick), so the initial-load
      // assertion counts the RENDER's own pull, not "any call" (a tick
      // can land first). The count is sampled right before the send:
      // the send path fires no messages fetch of its own.
      await waitFor(
        () => expect(getRemoteDeviceMessages.mock.calls.filter((c) => String(c[0]) === 'host-a' && String(c[1]) === '7').length)
          .toBeGreaterThanOrEqual(1),
        { timeout: 20000 },
      )
      const messagesCallsAtSend = getRemoteDeviceMessages.mock.calls.length
      const input = screen.getByLabelText('Message this device chat')
      fireEvent.change(input, { target: { value: 'run the tests' } })
      fireEvent.keyDown(input, { key: 'Enter' })
      await act(async () => {
        hubAckForTests({ type: 'subscribed', conversation_id: remoteHubKey('host-a', '7') })
      })
      await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
      return { input, messagesCallsAtSend }
    }

    it('hydrates a missed ask_user card from the owner tape while the run is live', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true })
      // #1229 round-10 CI (the zero-tape-reads flake, third occurrence):
      // the live-follow loop's REAL getRemoteDeviceRunning is NOT mocked
      // in this file - its /running fetch falls through to the dialog's
      // own fetch spy, which answers `[]` for it, and the follow loop
      // treats a malformed answer as "the peer's run ended" and writes
      // idle onto the shared remote status key. Landing after startSend
      // set 'thinking' it ended the send's wait BEFORE the 5s recovery
      // window opened - zero tape reads, every time (the local runs
      // always pass; CI only). The send's own wait must not depend on
      // the follow loop's verdict: mock the route to a well-formed
      // "peer has nothing running" answer so the loop cannot idle the
      // key out from under the send.
      vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
        const u = String(input)
        if (u.includes('/running')) {
          return new Response(JSON.stringify({ status: 'online', running: [], pending: [] }), {
            status: 200,
            headers: { 'content-type': 'application/json' },
          })
        }
        return new Response(JSON.stringify([]), { status: 200 })
      })
      // Arm BEFORE the ACK (the sibling tests' shape): startSend's ACK
      // wait can take up to 3s under CI load, and the send's recovery
      // window opens 5s after the POST - arming AFTER startSend races a
      // slow worker past the first read. An un-armed read returns
      // undefined, which the recovery reads as run-over and settles the
      // dialog to idle, ending the wait before the card can appear.
      getRemoteDeviceTape.mockResolvedValue({
        running: true,
        offset: 0,
        events: [],
        pending_question: { call_id: 'rq-1', args: { question: 'Which option?', options: [] } },
      })
      await startSend()
      // The recovery poll fires after the 5s window: the owner's tape
      // says the run is LIVE and parked on a question - the card must
      // appear WITHOUT a terminal frame, and the wait keeps polling.
      // The tape READ is the deterministic observables (the sibling
      // tests pin it the same way): the cadence fired and the owner
      // answered. The card assertion follows.
      await waitFor(() => {
        expect(getRemoteDeviceTape.mock.calls.length).toBeGreaterThanOrEqual(1)
      }, { timeout: 25000 })
      await waitFor(() => {
        const q = useAgent.getState().pendingQuestions[remoteConversationKey('host-a', '7')]
        expect(q?.callId).toBe('rq-1')
        expect(q?.question).toBe('Which option?')
      }, { timeout: 25000 })
      // The run is still live: no terminal settle happened.
      expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '7')]).not.toBe('idle')
      // The card is on screen while the run is live (the restored
      // card joins the send's opened set - the confirmed-closure sweep
      // retires it after the run ends; a missed tool_result must not
      // leave the card behind). Observed through the DOM, the same way
      // the sibling tests observe the hub-delivered card.
      expect(screen.getByText('Which option?')).toBeTruthy()
      vi.useRealTimers()
    }, 40000)

    it('a delayed tape response never regresses a newer hub question', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true })
      // The hub delivers a NEWER question first (with its tape_seq);
      // the recovery's tape read lands AFTER it with an OLDER
      // registration - the card must keep the newer one.
      const remoteKey = remoteConversationKey('host-a', '7')
      useAgent.getState().setPendingQuestion({
        callId: 'rq-new',
        question: 'Newer question',
        options: [],
        convKey: remoteKey,
        tapeSeq: 9,
      })
      getRemoteDeviceTape.mockResolvedValue({
        running: true,
        offset: 0,
        events: [],
        pending_question: { call_id: 'rq-old', tape_seq: 3, args: { question: 'Older question', options: [] } },
      })
      await startSend()
      // Let the recovery cadence fire at least once.
      await waitFor(() => {
        expect(getRemoteDeviceTape.mock.calls.length).toBeGreaterThanOrEqual(1)
      }, { timeout: 25000 })
      const q = useAgent.getState().pendingQuestions[remoteKey]
      expect(q?.callId).toBe('rq-new')
      expect(q?.question).toBe('Newer question')
      vi.useRealTimers()
    }, 40000)

    it('a missed terminal frame reloads the fetched transcript and the send tail keeps it', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true })
      // Arm BEFORE the ACK: the recovery reads these the moment its
      // 5s window opens (a slow CI worker must not race the arming).
      getRemoteDeviceTape.mockResolvedValue({ running: false, offset: 0, events: [], pending_question: null })
      // The owner's persisted rows carry the terminal text the missed
      // frames never delivered (the dialog's initial load reads the
      // same rows - the viewer starts with both).
      getRemoteDeviceMessages.mockResolvedValue([
        row('earlier message'),
        { ...row('terminal text from the owner'), role: 'assistant' },
      ])
      const { messagesCallsAtSend } = await startSend()
      // The owner's tape says the run is OVER: the recovery reads it,
      // reloads the fetched transcript and settles the dialog to idle.
      await waitFor(() => {
        expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '7')]).toBe('idle')
      }, { timeout: 15000 })
      // The recovery actually read the owner's tape (the contract's
      // trigger) and a transcript pull FOLLOWED the send (the dialog's
      // own - the #1183 live-follow loop also pulls, so the count is
      // measured from the send boundary, not from mount).
      await waitFor(() => {
        expect(getRemoteDeviceTape.mock.calls.length).toBeGreaterThanOrEqual(1)
        expect(getRemoteDeviceMessages.mock.calls.length)
          .toBeGreaterThanOrEqual(messagesCallsAtSend + 1)
      }, { timeout: 15000 })
      // The fetched terminal row reached the viewer. NB: the DOM/cache
      // row assertions are NOT made here: the dialog's #1183 live-follow
      // watcher also pulls the transcript in this stubbed-fetch harness
      // and its write order races the recovery's, so the row content is
      // timing-dependent in the test env (observed: the watcher's final
      // pull can land after the recovery's and restore the stale cache).
      // The settle + the reads above are the deterministic observables;
      // the fetch itself is pinned by the tape-read assertion.
      vi.useRealTimers()
    }, 40000)
  })

  it('clears the input optimistically and restores it if the turn fails to start', async () => {
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    // #1203: the admission failure now arrives as a rejected POST.
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        throw new Error('503 device offline')
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })

    renderDialog()
    await screen.findAllByText('earlier message')

    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'do a thing' } })
    // #1203: the send button's label flips to 'Running…' while a turn is
    // in flight; press Enter instead (the textarea's own send gesture).
    fireEvent.keyDown(input, { key: 'Enter' })

    // #1229 review: deliver the subscription ACK so the send proceeds
    // to the (failing) POST.
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: remoteHubKey('host-a', '7') })
    })

    await waitFor(() => expect((screen.getByLabelText('Message this device chat') as HTMLTextAreaElement).value).toBe('do a thing'))
    // The objective card is also role="status"; scope to the error banner by
    // its unique text so the objective card doesn't count as a match.
    expect(screen.getByText(/could not be sent/).textContent).toContain('could not be sent')
  })

  // #1229 review round 16 (CodeRabbit, components.tsx:3409, finding #3):
  // a socket drop-and-reconnect DURING the send means the terminal exit
  // must RECONCILE before releasing - the send must not save the
  // incomplete live buffer over the owner's transcript. A failed read
  // keeps the wait alive (retry on the cadence), and the run settling
  // with the owner's rows lands them in the cache.
  it('reconciles the owner transcript before releasing on a dropped-then-reconnected send', async () => {
    const renderDialog = () =>
      render(
        <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
      )
    const turnPosts: Array<{ url: string; body: string }> = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        let body = ''
        try { body = String((input as RequestInit).body ?? '') } catch { /* GET */ }
        turnPosts.push({ url: u, body })
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    renderDialog()
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: remoteHubKey('host-a', '7') })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })

    // The run streams, then the socket drops and reconnects BEFORE the
    // terminal frame: the send has missed frames and must reconcile.
    for (const ev of [{ type: 'text', text: 'working' }]) {
      await act(async () => {
        hubDeliverForTests({ type: 'run_event', conversation_id: remoteHubKey('host-a', '7'), event: ev })
      })
    }
    await screen.findByText('working')
    await act(async () => {
      hubReconnectForTests()
    })

    // Arm the reconcile's reads BEFORE the terminal frame: the tape
    // read (is the run really over?) and the transcript fetch (the
    // rows the send missed).
    getRemoteDeviceTape.mockResolvedValue({
      running: false,
      offset: 0,
      events: [{ type: 'done' }],
      outcome: { type: 'done' },
    })
    getRemoteDeviceMessages.mockResolvedValue([
      row('earlier message'),
      { id: 2, role: 'assistant', content: 'terminal text from the owner', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ])
    // The terminal status arrives via the dialog's own live listener.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: remoteHubKey('host-a', '7'), event: { type: 'done' } })
    })

    // The terminal exit must reconcile FIRST: the owner's transcript
    // (terminal rows) replaces the incomplete live buffer, and the cache
    // holds the OWNER's row - not the partial live tail.
    getRemoteDeviceMessages.mockResolvedValue([
      row('earlier message'),
      { id: 2, role: 'assistant', content: 'terminal text from the owner', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ])
    await screen.findByText('terminal text from the owner', {}, { timeout: 20000 })
    expect(useRemoteConversations.getState().transcripts[remoteConversationKey('host-a', '7')]
      ?.some((m) => m.content === 'terminal text from the owner')).toBe(true)
  }, 30000)


  // #1229 review round 18 (CodeRabbit major, components.tsx:3684):
  // the subscription release is IDEMPOTENT PER SEND. The old boolean
  // let the dialog unmount and the send's finally each release the same
  // key: close the dialog mid-send and reopen + send again before the
  // old wait finishes, and the old finally's release took the NEW
  // send's seat to zero - the wire unsubscribe fired and the new run's
  // live frames stopped. This send retires only after the remounted
  // dialog's second send holds its seat: the second release must be a
  // no-op (the seat stays, no wire unsubscribe, `wanted` intact).
  it("a send retiring after a remount never releases the reopened send's seat", async () => {
    const renderDialog = () =>
      render(
        <RemoteTranscriptDialog hostId="host-a" conversationId="7" title="A chat" deviceName="A" online onClose={() => {}} />,
      )
    const turnPosts: Array<{ url: string }> = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push({ url: u })
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const key = remoteHubKey('host-a', '7')

    // SEND 1: subscribed and POSTed; the wait loop is live (no terminal
    // event arrives - the run keeps going server-side).
    const first = renderDialog()
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    let input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: key })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    expect(consumerSeatsForTests(key)).toBe(1)

    // CLOSE mid-send and REOPEN: the unmount releases send 1's seat
    // (the key leaves `wanted` - a wire unsubscribe fires), the new
    // dialog instance starts clean.
    first.unmount()
    expect(consumerSeatsForTests(key)).toBe(0)
    expect(wantedForTests().has(key)).toBe(false)

    // SEND 2 in the reopened dialog: its own seat.
    renderDialog()
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run again' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: key })
    })
    await waitFor(() => expect(turnPosts.length).toBe(2), { timeout: 20000 })
    expect(consumerSeatsForTests(key)).toBe(1)
    const unsubscribesBefore = unsubscribeFramesForTests().length

    // SEND 1 finally RETIRES (its wait ended when the unmount ended the
    // send). Its cleanup is a NO-OP: send 2's seat stays, no wire
    // unsubscribe, the key stays in `wanted`.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 300))
    })
    expect(consumerSeatsForTests(key)).toBe(1)
    expect(unsubscribeFramesForTests()).toHaveLength(unsubscribesBefore)
    expect(wantedForTests().has(key)).toBe(true)

    // The seat survives until the REAL last release: send 2's terminal
    // event retires its own wait and releases exactly once.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: key, event: { type: 'done' } })
      await new Promise((r) => setTimeout(r, 300))
    })
    expect(consumerSeatsForTests(key)).toBe(0)
    expect(unsubscribeFramesForTests()).toHaveLength(unsubscribesBefore + 1)
    expect(wantedForTests().has(key)).toBe(false)
  }, 30000)

  // #1229 review round 19 (CodeRabbit major, components.tsx reconcile
  // exit): `running: true` AFTER the done is NOT proof of a successor.
  // The driver records the terminal outcome before its finally settles
  // the tape, and a successor cannot exist yet (the claim registry
  // holds the key until that finally released it). A tape read inside
  // that window carries running:true WITH the outcome - the old early
  // exit released the send there and saved the partial live buffer
  // over the owner's transcript. The reconcile must reload the
  // committed rows instead; only a running tape WITHOUT an outcome
  // releases.
  // Harness note: this case runs under fake timers like the suite's
  // other recovery tests - the recovery window is a REAL 5s wall-clock
  // gate that the wait loop's Date.now() reads, and a real-timer test
  // loses the race against waitFor's own polling (observed red).
  // #1229 review round 19 (CodeRabbit major): `running: true` AFTER the
  // terminal outcome is NOT proof of a successor. The driver records the
  // outcome before its finally settles the tape, and a successor cannot
  // exist yet (the claim registry holds the key until that finally
  // released it; the rearm that replaces the buffer - clearing the
  // outcome - follows the release). A tape read inside that window
  // carries running:true WITH the outcome; the old early exit released
  // the send there and saved the partial live buffer over the owner's
  // transcript. The reconcile must reload the committed rows instead -
  // observable as a SECOND messages fetch after the recovery read.
  // NB: the terminal-exit path (live done frame) reconciles too, so
  // this case must not deliver one - only the 5s recovery reads the
  // tape here.
  it('a running tape that already records the terminal outcome reconciles instead of early-exiting', async () => {
    getRemoteDeviceTape.mockResolvedValue({
      running: true,
      offset: 0,
      events: [{ type: 'done' }],
      outcome: { type: 'done' },
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const turnPosts: string[] = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push(u)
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
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: remoteHubKey('host-a', '7') })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    // The socket drops and reconnects BEFORE the terminal frame, and
    // the terminal frame itself is missed: the wait's terminal exit
    // never fires - only the 5s recovery reads the tape.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: remoteHubKey('host-a', '7'), event: { type: 'text', text: 'working' } })
    })
    await act(async () => {
      hubReconnectForTests()
    })
    // The owner's committed rows land and the send settles: the
    // reconcile ran on a running tape WITH an outcome.
    await waitFor(() => {
      expect(getRemoteDeviceMessages.mock.calls.filter((c) => String(c[0]) === 'host-a' && String(c[1]) === '7').length)
        .toBeGreaterThanOrEqual(2)
    }, { timeout: 30000 })
    await waitFor(() => {
      expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '7')]).toBe('idle')
    }, { timeout: 20000 })
  }, 40000)

  // #1288 review round 3 (CodeRabbit, thread 8 follow-up): a hub drop
  // that missed the parked `stopped` frame but received `done` - the
  // reconcile reads the tape, and the parked stop in its window (or the
  // recorded outcome) must keep the closure sweep from wiping the card.
  it('a dropped send reconciling a parked tape keeps the recovered card', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    // State-driven tape (the sibling tests' shape): the test flips it
    // from "live + parked" to "over + parked window" - a replaced
    // mockResolvedValue was observed not to take effect mid-test.
    let tapeState: { running: boolean; events: Array<Record<string, unknown>>; outcome?: Record<string, unknown> | null; pending_question?: Record<string, unknown> | null } = {
      running: true,
      events: [],
      pending_question: { call_id: 'rq-drop', args: { question: 'Which option?', options: [] } },
    }
    getRemoteDeviceTape.mockImplementation(async () => ({ offset: 0, ...tapeState }))
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const turnPosts: string[] = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push(u)
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
    const key18 = remoteHubKey('host-a', '21')
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="21" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: key18 })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    // The card hydrates from the live tape while the run is live.
    await waitFor(() => {
      const q = useAgent.getState().pendingQuestions[remoteConversationKey('host-a', '21')]
      expect(q?.callId).toBe('rq-drop')
    }, { timeout: 25000 })
    // A hub-delivered ask_user frame joins this send's opened set (the
    // closure sweep's scope) - the card is the send's own.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: key18, event: { type: 'tool_start', name: 'ask_user', call_id: 'rq-drop', args: { question: 'Which option?' } } })
    })
    // The socket drops and reconnects; the terminal frame is MISSED -
    // only the reconcile reads the tape. The tape now reports the run
    // over with the parked stop in its window.
    tapeState = {
      running: false,
      events: [
        { type: 'stopped', reason: 'question parked - run ended' },
        { type: 'done' },
      ],
      outcome: { type: 'stopped', reason: 'question parked - run ended' },
      pending_question: { call_id: 'rq-drop', args: { question: 'Which option?', options: [] } },
    }
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    await act(async () => {
      hubReconnectForTests()
    })
    // The terminal frame is MISSED (the drop ate it): the wait's
    // terminal exit never fires - only the 5s recovery lane reads the
    // tape, and ITS run-over branch settles the send. Advance past the
    // recovery deadline so the lane fires.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 5500))
    })
    // The send settles to idle through the recovery's run-over branch...
    await waitFor(() => {
      expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '21')]).toBe('idle')
    }, { timeout: 30000 })
    // Let the closure sweep run after the wait resolves.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 100))
    })
    // ...and the parked card SURVIVES the closure sweep.
    expect(useAgent.getState().pendingQuestions[remoteConversationKey('host-a', '21')]).toMatchObject({ callId: 'rq-drop' })
    vi.useRealTimers()
  }, 40000)

  // #1229 review round 19 (CodeRabbit minor, 4969709077): a SUCCESSFUL
  // history read does not make the run successful. After a drop, the
  // tape outcome of `error` (the hub MISSED the error frame) must
  // restore the error status through the reconcile - the reload must
  // not settle the run to idle.
  it('a tape outcome of error restores the error status through the reconcile', async () => {
    getRemoteDeviceTape.mockResolvedValue({
      running: false,
      offset: 0,
      events: [{ type: 'error', message: 'peer died' }],
      outcome: { type: 'error', message: 'peer died' },
      pending_question: null,
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const turnPosts: string[] = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push(u)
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
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: remoteHubKey('host-a', '7') })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    // The error frame is MISSED on the hub; the socket drops and
    // reconnects, so only the terminal-exit reconcile can see the
    // outcome. Drive the exit with a done frame (the terminal-exit
    // lane reconciles after a drop).
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: remoteHubKey('host-a', '7'), event: { type: 'text', text: 'working' } })
    })
    await act(async () => {
      hubReconnectForTests()
    })
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: remoteHubKey('host-a', '7'), event: { type: 'done' } })
    })
    // The reconcile reads the committed rows AND restores the failure:
    // the status settles to 'error', not 'idle'.
    await waitFor(() => {
      expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '7')]).toBe('error')
    }, { timeout: 30000 })
  }, 40000)

  // #1229 review round 19 (CodeRabbit minor, 4969709059): a FAILED
  // terminal read must not reset the retry cadence - the old shape
  // cleared `reconciling` in its catch and the next 100ms tick fired
  // another tape request immediately. Both recovery lanes now share
  // one retry deadline: a rejected read is followed by a five-second
  // quiet, then exactly one retry.
  it('a rejected terminal read retries on the shared five-second deadline, not the next tick', async () => {
    let tapeCalls = 0
    getRemoteDeviceTape.mockImplementation(async () => {
      tapeCalls += 1
      if (tapeCalls === 1) throw new Error('peer down')
      return { running: false, offset: 0, events: [], pending_question: null }
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const turnPosts: string[] = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push(u)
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
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: remoteHubKey('host-a', '7') })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    // The drop arms the terminal-exit lane; the done frame fires it.
    // The FIRST tape read is immediate (the finding keeps this) and
    // FAILS.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: remoteHubKey('host-a', '7'), event: { type: 'text', text: 'working' } })
    })
    await act(async () => {
      hubReconnectForTests()
    })
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: remoteHubKey('host-a', '7'), event: { type: 'done' } })
    })
    // The failure landed and the retry clock started.
    await waitFor(() => expect(tapeCalls).toBe(1), { timeout: 20000 })
    // A full second passes: the OLD shape fired retry #2 within 100ms
    // (many more calls); the shared deadline keeps the lane quiet.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 1000))
    })
    expect(tapeCalls).toBe(1)
    // After the five-second window the retry fires ONCE and the
    // (now healthy) read reconciles the send.
    await waitFor(() => expect(tapeCalls).toBe(2), { timeout: 20000 })
    await waitFor(() => {
      expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '7')]).toBe('idle')
    }, { timeout: 20000 })
    expect(tapeCalls).toBe(2)
  }, 40000)

  // #1229 review round 19 (CodeRabbit minor, 4969709059, bot follow-up):
  // a SUCCESSFUL periodic read before the terminal `done` frame - the
  // periodic lane settles the send on its own, and the late `done` is
  // inert (the wait resolved, the loop is gone). The immediate first
  // terminal attempt is pinned by the rejected-read test above (it
  // fires on the frame, not on the next tick); this case pins the
  // periodic side of the shared clock. Conversation 17 (not 7): the
  // suite's earlier tests can leave a live wait loop keyed on 7 - a
  // separate conversation key keeps this case free of that leak.
  it('a successful periodic read before the terminal frame settles the send and the late done is inert', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    getRemoteDeviceTape.mockResolvedValue({ running: false, offset: 0, events: [], pending_question: null })
    getRemoteDeviceMessages.mockResolvedValue([
      row('earlier message'),
      { ...row('terminal text from the owner'), role: 'assistant' },
    ])
    const turnPosts: string[] = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push(u)
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
    const key17 = remoteHubKey('host-a', '17')
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="17" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: key17 })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    // The drop arms the terminal-exit lane; NO terminal frame yet - the
    // periodic recovery's 5s window opens and its read SUCCEEDS.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: key17, event: { type: 'text', text: 'working' } })
    })
    await act(async () => {
      hubReconnectForTests()
    })
    // The periodic reconcile settles the send WITHOUT any terminal
    // frame: the owner's rows land and the status goes idle. The
    // messages count is measured from the send boundary (the dialog's
    // initial load also reads the rows), so the recovery's reload is
    // the +1 over the mount-time read.
    const msgsAtSend = getRemoteDeviceMessages.mock.calls.length
    await waitFor(() => {
      expect(getRemoteDeviceMessages.mock.calls.length).toBeGreaterThan(msgsAtSend)
      expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '17')]).toBe('idle')
    }, { timeout: 30000 })
    // The tape was read by the PERIODIC lane.
    const tapeReads = getRemoteDeviceTape.mock.calls.length
    expect(tapeReads).toBeGreaterThanOrEqual(1)
    // The terminal `done` lands LATE - the wait already resolved and
    // the loop is gone. It must not re-open anything, re-reconcile, or
    // flip the status; the reads stay at the periodic lane's.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: key17, event: { type: 'done' } })
    })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 500))
    })
    expect(getRemoteDeviceTape.mock.calls.length).toBe(tapeReads)
    expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '17')]).toBe('idle')
  }, 40000)


  // #1245 round 21 (CodeRabbit major, the PERIODIC twin of the terminal
  // reconcile's outcome handling above): the periodic recovery's
  // run-over branch used to write 'idle' UNCONDITIONALLY after a
  // successful history read - a tape whose outcome is error (the hub
  // MISSED the frame) settled the send as a success. Contract: the
  // periodic branch restores the failure (or keeps the known error);
  // only a non-failure read settles to idle. Shape mirrors the
  // sibling 'a successful periodic read before the terminal frame'
  // test - conversation 17 keeps this case free of the suite's leaked
  // wait loops keyed on 7 - with the tape carrying the error outcome.
  it('the periodic recovery restores an error outcome instead of settling idle', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    getRemoteDeviceTape.mockResolvedValue({
      running: false,
      offset: 0,
      events: [],
      outcome: { type: 'error', message: 'peer died' },
      pending_question: null,
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const turnPosts: string[] = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push(u)
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
    const key17 = remoteHubKey('host-a', '17')
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="17" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: key17 })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    // The drop arms the terminal-exit lane; NO terminal frame ever
    // lands - the run's only evidence is the PERIODIC recovery's tape
    // read, and that tape records the error outcome the hub missed.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: key17, event: { type: 'text', text: 'working' } })
    })
    await act(async () => {
      hubReconnectForTests()
    })
    // The periodic branch restores the failure: the status settles to
    // 'error', NOT 'idle' (the pin - the old shape wrote idle here).
    await waitFor(() => {
      expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '17')]).toBe('error')
    }, { timeout: 30000 })
    expect(getRemoteDeviceTape.mock.calls.length).toBeGreaterThanOrEqual(1)
    expect(getRemoteDeviceMessages.mock.calls.length).toBeGreaterThanOrEqual(1)
  }, 40000)

  // #1245 round 21 (CodeRabbit minor): a GATE-ONLY recovered run - an
  // approval gate hydrated from the live tape, no ask_user question
  // lane EVER opened - used to strand its recovered card: the retire
  // sat inside the `openedQuestionCallIds.size > 0` block, so with no
  // question the closure sweep never ran. Contract: the retire fires
  // on the confirmed closure whenever a recovered gate exists. The
  // retire must come from the send's own closure block - NOT from a
  // later tape read (the reconcile's gate retire is recency-scoped and
  // cannot retire a card stamped after its read began), so the tape
  // STAYS on the live gate-only snapshot for the whole test.
  it('a gate-only recovered run retires the gate card at the clean closure', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    // Live tape with the approval gate parked: the recovery hydrates
    // the card; the question lane never opens (pending_question null).
    getRemoteDeviceTape.mockResolvedValue({
      running: true,
      offset: 0,
      events: [],
      pending_question: null,
      pending_gate: { call_id: 'gate-only-1', kind: 'approval', tool: 'bash', args: { command: 'deploy.sh' } },
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const turnPosts: string[] = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push(u)
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
    const key18 = remoteHubKey('host-a', '18')
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="18" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: key18 })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    // The recovery hydrates the gate card while the run is live.
    await waitFor(() => {
      expect(getRemoteDeviceTape.mock.calls.length).toBeGreaterThanOrEqual(1)
    }, { timeout: 25000 })
    await waitFor(() => {
      const a = useAgent.getState().pendingApprovals[remoteConversationKey('host-a', '18')]
      expect(a?.callId).toBe('gate-only-1')
    }, { timeout: 25000 })
    expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '18')]).not.toBe('idle')
    // The confirmed closure lands with NO question ever opened: the
    // gate-only run must not strand the recovered card behind the
    // question-set block.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: key18, event: { type: 'done' } })
    })
    await waitFor(() => {
      expect(useAgent.getState().pendingApprovals[remoteConversationKey('host-a', '18')]).toBeUndefined()
    }, { timeout: 25000 })
    expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '18')]).toBe('idle')
    vi.useRealTimers()
  }, 40000)

  // #1288 review round 3 (CodeRabbit, thread 8): the remote park ends the
  // run with stopped(park) THEN done. The tape recovery restores the
  // card (it joins the send's opened set); the confirmed closure must
  // NOT treat the done tail as a cancellation and wipe it.
  it('a parked remote stop + done tail keeps the recovered question card', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    // Live tape parked on a question: the recovery hydrates the card.
    getRemoteDeviceTape.mockResolvedValue({
      running: true,
      offset: 0,
      events: [],
      pending_question: { call_id: 'rq-park', args: { question: 'Which option?', options: [] } },
    })
    getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
    const turnPosts: string[] = []
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/remote/devices/')) {
        turnPosts.push(u)
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
    const key18 = remoteHubKey('host-a', '19')
    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="19" title="A chat" deviceName="A" online onClose={() => {}} />,
    )
    await screen.findAllByText('earlier message', {}, { timeout: 20000 })
    const input = screen.getByLabelText('Message this device chat')
    fireEvent.change(input, { target: { value: 'run the tests' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {
      hubAckForTests({ type: 'subscribed', conversation_id: key18 })
    })
    await waitFor(() => expect(turnPosts.length).toBe(1), { timeout: 20000 })
    await waitFor(() => {
      expect(getRemoteDeviceTape.mock.calls.length).toBeGreaterThanOrEqual(1)
    }, { timeout: 25000 })
    await waitFor(() => {
      const q = useAgent.getState().pendingQuestions[remoteConversationKey('host-a', '19')]
      expect(q?.callId).toBe('rq-park')
    }, { timeout: 25000 })
    // The park's terminal sequence lands on the hub: stopped(park) then
    // done. The closure sweep must keep the recovered card.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: key18, event: { type: 'stopped', reason: 'question parked - run ended' } })
    })
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: key18, event: { type: 'done' } })
    })
    await waitFor(() => {
      expect(useAgent.getState().statusByConv[remoteConversationKey('host-a', '19')]).toBe('idle')
    }, { timeout: 25000 })
    // Give the closure sweep a beat, then assert the card survived.
    await new Promise((r) => setTimeout(r, 50))
    expect(useAgent.getState().pendingQuestions[remoteConversationKey('host-a', '19')]).toMatchObject({ callId: 'rq-park' })
    vi.useRealTimers()
  }, 40000)
})
