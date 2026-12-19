// Issue #308 follow-up: remote ask_user parity. The remote turn's ask_user
// call renders the answer card in the remote transcript dialog (answers go to
// the device-turn answer endpoint) and the sidebar row shows the blocked
// yellow bar while a question is parked.
//
// #1203: the remote turn POST answers immediately; the run's events
// arrive on the hub under the owner-qualified key. The POST itself stays
// real; a scripted fetch spy answers it (or fails admission).
// Run: npx vitest run src/issue308RemoteAskUser.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const { getRemoteDeviceMessages, listRemoteDeviceConversations, submitRemoteAnswer } = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
  listRemoteDeviceConversations: vi.fn(),
  submitRemoteAnswer: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
  listRemoteDeviceConversations,
  submitRemoteAnswer,
}))

import { DeviceGroups, RemoteTranscriptDialog } from './components'
import { useAgent } from './store'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'
import { hubResetForTests, hubDeliverForTests, remoteHubKey } from './runHub'
import type { RemoteDevice, WorkspaceRow } from './api'

const HUB_KEY = remoteHubKey('host-a', '7')

/** Answer the remote turn POST (or fail admission when `fail` is set). */
const mockTurnPost = (fail = false) => {
  vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
    const u = String(input)
    if (u.includes('/api/remote/devices/')) {
      if (fail) throw new Error('503 device offline')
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

const device: RemoteDevice = { host_id: 'host-a', url: 'http://a', name: 'Host A', status: 'online', workspaces: [] }
const workspaces: WorkspaceRow[] = []

beforeEach(() => {
  hubResetForTests()
  getRemoteDeviceMessages.mockResolvedValue([row('earlier message')])
  listRemoteDeviceConversations.mockResolvedValue({ status: 'online', conversations: [] })
  useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {}, pendingQuestions: {} })
  useRemoteConversations.setState({ transcripts: {} })
})

afterEach(() => {
  cleanup()
  hubResetForTests()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {}, pendingQuestions: {} })
  useRemoteConversations.setState({ transcripts: {} })
})

describe('remote ask_user (#308 follow-up)', () => {
  it('the ask tool_start renders the card and an answer hits the remote endpoint', async () => {
    mockTurnPost()
    submitRemoteAnswer.mockResolvedValue({ ok: true })

    render(<RemoteTranscriptDialog hostId="host-a" conversationId="7" title="Remote chat" online deviceName="Host A" onClose={() => {}} />)
    await screen.findAllByText('earlier message')

    await act(async () => {
      fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'go' } })
    })
    // #1203: the send button's label flips to 'Running…' while a turn is
    // in flight; press Enter instead (the textarea's own send gesture).
    await act(async () => {
      fireEvent.keyDown(screen.getByLabelText('Message this device chat'), { key: 'Enter' })
    })

    // The run stays open while the question is parked; deliver the
    // ask_user start on the hub.
    await scriptRun([
      { type: 'tool_start', name: 'ask_user', call_id: 'c1', args: { question: 'which color?', options: [{ label: 'red' }, { label: 'blue' }] } },
    ])
    expect(await screen.findByText('which color?')).toBeTruthy()

    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'blue' })) })
    await waitFor(() => expect(submitRemoteAnswer).toHaveBeenCalledWith('host-a', '7', 'c1', 'blue'))
    // The card clears on answer.
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).toBeUndefined())
  })

  it('the sidebar row shows the blocked yellow bar while a question is parked', async () => {
    listRemoteDeviceConversations.mockResolvedValue({
      status: 'online',
      conversations: [{ host_id: 'host-a', conversation_id: '7', title: 'device chat', workspace: null, updated_at: '2025-01-01', revision: '', sync_status: 'synced' }],
    })
    useAgent.setState({ pendingQuestions: { [KEY]: { callId: 'c1', question: '?', options: [], convKey: KEY } } })
    render(<DeviceGroups devices={[device]} workspaces={workspaces} conversations={[]} onChange={() => {}} onOpenConversation={() => {}} adding={false} setAdding={() => {}} />)
    await screen.findByText('device chat')
    const bar = document.querySelector('.run-bar-orange')
    expect(bar).toBeTruthy()
    expect(bar?.getAttribute('title')).toMatch(/question/i)
  })

  it('a mid-run failure clears the parked question (it can never be answered)', async () => {
    mockTurnPost()

    render(<RemoteTranscriptDialog hostId="host-a" conversationId="7" title="Remote chat" online deviceName="Host A" onClose={() => {}} />)
    await screen.findAllByText('earlier message')
    await act(async () => {
      fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'go' } })
    })
    await act(async () => {
      fireEvent.keyDown(screen.getByLabelText('Message this device chat'), { key: 'Enter' })
    })
    // The question parks in the store when the hub delivers the
    // tool_start (Zustand updates are synchronous), so assert on the
    // store state, not the DOM: under CI load React's render of the card
    // can lag behind the store write. The store write is the
    // deterministic signal that the card will render.
    await scriptRun([
      { type: 'tool_start', name: 'ask_user', call_id: 'c1', args: { question: 'which?' } },
    ])
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).toEqual({
      callId: 'c1',
      question: 'which?',
      options: [],
      convKey: KEY,
      // #1229 review round 6: the card carries its delivery recency
      // (the stale-response guard's clock); the pin is on the card's
      // CONTENT, not the absence of the guard field.
      openedAt: expect.any(Number),
    }))
    // Fail the run mid-flight now (the error event); the parked question
    // can never be answered.
    await scriptRun([
      { type: 'error', message: 'run died', fatal: true },
    ])
    await waitFor(() => expect(useAgent.getState().statusByConv[KEY]).toBe('error'))
    await waitFor(() => expect(useAgent.getState().pendingQuestions[KEY]).toBeUndefined())
  })
})