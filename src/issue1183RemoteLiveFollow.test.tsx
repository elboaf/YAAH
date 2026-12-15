// Issue #1183: live-follow (poll-bridge) for the remote transcript dialog.
// A run started on a peer device must show live progress here without a
// manual refresh: while the peer's /running list carries the conversation,
// the dialog pulls the transcript and mirrors 'thinking'; on the
// active->idle transition it pulls once more and releases the status.
// Old peers (no /running route) degrade to a visible refresh-required hint.
//
// Deterministic by construction: the /running mock is driven by a mutable
// state object the implementation reads at call time (never re-stubbed
// mid-test - a replaced mockResolvedValue was observed not to take effect
// in this worker setup, silently pinning the first value).
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen } from '@testing-library/react'
import { RemoteTranscriptDialog } from './components'
import { useAgent } from './store'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'
import type { RemoteDevice } from './api'

const { getRemoteDeviceMessages, getRemoteDeviceRunning } = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
  getRemoteDeviceRunning: vi.fn(),
}))
vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
  getRemoteDeviceRunning,
}))

const KEY = remoteConversationKey('host-a', '7')

const row = (content: string) => ({
  id: 1,
  role: 'user' as const,
  content,
  images: [],
  tool_call_id: null,
  tool_calls: null,
  sub_agent_transcript: null,
})

const renderDialog = () =>
  render(
    <RemoteTranscriptDialog
      hostId="host-a"
      conversationId="7"
      title="Peer chat"
      online
      deviceName="Host A"
      onClose={() => {}}
    />,
  )

// The peer's reported run state, read by the mock at call time.
let peerRunning: { running: string[]; pending: string[] } = { running: [], pending: [] }
let peerRunningFails = false
// The transcript payload served per pull - the test flips it to prove each
// follow pull actually landed.
let transcriptContent = 'initial transcript'

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  peerRunning = { running: [], pending: [] }
  peerRunningFails = false
  transcriptContent = 'initial transcript'
  useAgent.setState({
    statusByConv: {}, finishedByConv: {}, activeRemoteKey: KEY,
    conversationId: null, messagesByConv: {}, pendingQuestions: {},
  })
  useRemoteConversations.setState({ transcripts: {} })
  getRemoteDeviceMessages.mockReset()
  getRemoteDeviceRunning.mockReset()
  getRemoteDeviceMessages.mockImplementation(async (...args: unknown[]) => {
    return [row(transcriptContent)]
  })
  getRemoteDeviceRunning.mockImplementation(async (...args: unknown[]) => {
    if (peerRunningFails) throw new Error('404 not found')
    return { status: 'online', ...peerRunning }
  })
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.resetAllMocks()
  useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {}, pendingQuestions: {} })
  useRemoteConversations.setState({ transcripts: {} })
})

// Fake timers freeze waitFor's clock, so wait via explicit timer advances
// instead: each step advances past one 2s follow tick and flushes effects.
const tick = async () => {
  await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
}

// Advance until the on-open transcript fetch settles.
const settleOpen = async () => {
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
}

describe('issue #1183: remote transcript live-follow (poll-bridge)', () => {
  it('pulls the transcript and mirrors thinking while a peer run is active, then does one final pull on completion', async () => {
    renderDialog()
    await settleOpen()

    // The peer starts a run; the /running list carries the conversation.
    peerRunning = { running: ['7'], pending: [] }
    transcriptContent = 'mid-run tail'
    await tick()
    expect(useAgent.getState().statusByConv[KEY]).toBe('thinking')
    // The follow pull landed: the transcript buffer now holds the tail.
    expect(useRemoteConversations.getState().transcripts[KEY]?.slice(-1)[0]?.content).toBe('mid-run tail')

    // The run finishes: one final pull, release the status, stop following.
    peerRunning = { running: [], pending: [] }
    transcriptContent = 'final transcript'
    await tick()
    expect(useAgent.getState().statusByConv[KEY]).toBe('idle')
    expect(useRemoteConversations.getState().transcripts[KEY]?.slice(-1)[0]?.content).toBe('final transcript')

    // No further pulls after the follow stopped (initial + 1 mid-run + 1 final).
    await tick()
    await tick()
    expect(getRemoteDeviceMessages).toHaveBeenCalledTimes(3)
  })

  it('does not follow a run started by this viewer (its own stream owns the buffer and the status)', async () => {
    useAgent.setState({ statusByConv: { [KEY]: 'thinking' } })
    renderDialog()
    await settleOpen()
    peerRunning = { running: ['7'], pending: [] }
    await tick()
    await tick()
    // The viewer's own turn is excluded: no follow pull, and the status is
    // left untouched - even when /running goes idle mid-view.
    expect(getRemoteDeviceMessages).toHaveBeenCalledTimes(1)
    expect(useAgent.getState().statusByConv[KEY]).toBe('thinking')
    peerRunning = { running: [], pending: [] }
    await tick()
    expect(useAgent.getState().statusByConv[KEY]).toBe('thinking')
  })

  it('degrades to the visible refresh-required hint when the peer has no /running route', async () => {
    peerRunningFails = true
    renderDialog()
    await settleOpen()
    await tick()
    expect(await screen.findByText(/Live updates unavailable on this device/)).toBeTruthy()
    // The poll loop stops after the degrade - it does not hammer a dead route.
    const callsAfterDegrade = getRemoteDeviceRunning.mock.calls.length
    expect(callsAfterDegrade).toBe(1)
    await tick()
    await tick()
    expect(getRemoteDeviceRunning).toHaveBeenCalledTimes(callsAfterDegrade)
    // The loaded transcript survives the degrade.
    expect(screen.getByText('initial transcript')).toBeTruthy()
  })

  it('keeps following when the peer starts a SECOND run after the first completed', async () => {
    renderDialog()
    await settleOpen()
    // First run: follow, then complete.
    peerRunning = { running: ['7'], pending: [] }
    transcriptContent = 'run one tail'
    await tick()
    expect(useAgent.getState().statusByConv[KEY]).toBe('thinking')
    peerRunning = { running: [], pending: [] }
    transcriptContent = 'run one end'
    await tick()
    expect(useAgent.getState().statusByConv[KEY]).toBe('idle')
    // Second run on the same chat: the follow loop must still be alive and
    // pick it up (the completion branch must not kill the loop).
    peerRunning = { running: ['7'], pending: [] }
    transcriptContent = 'run two tail'
    await tick()
    expect(useAgent.getState().statusByConv[KEY]).toBe('thinking')
    expect(useRemoteConversations.getState().transcripts[KEY]?.slice(-1)[0]?.content).toBe('run two tail')
    // And it completes cleanly again.
    peerRunning = { running: [], pending: [] }
    transcriptContent = 'run two end'
    await tick()
    expect(useAgent.getState().statusByConv[KEY]).toBe('idle')
    expect(useRemoteConversations.getState().transcripts[KEY]?.slice(-1)[0]?.content).toBe('run two end')
  })

  it('stays quiet while the conversation sits idle on the peer', async () => {
    renderDialog()
    await settleOpen()
    await tick()
    await tick()
    await tick()
    // Idle the whole time: no extra pulls, no status writes.
    expect(getRemoteDeviceMessages).toHaveBeenCalledTimes(1)
    expect(useAgent.getState().statusByConv[KEY]).toBeUndefined()
  })
}, 30000)