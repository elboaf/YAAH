// Issue #482 (owner-reopened): open a NEW remote chat, send a message, the
// running dots on the sidebar row must show while the modal is streaming.
//
// #1203: the remote turn POST answers immediately; the run's events
// arrive on the hub under the owner-qualified key. The POST itself stays
// real; a scripted fetch spy answers it.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor, fireEvent } from '@testing-library/react'

const { getRemoteDeviceMessages, listRemoteDeviceConversations } = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(), listRemoteDeviceConversations: vi.fn(),
}))
vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages, listRemoteDeviceConversations,
}))
import { DeviceGroups } from './components'
import { useAgent } from './store'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'
import { hubResetForTests } from './runHub'
import type { RemoteDevice, WorkspaceRow } from './api'

const KEY = remoteConversationKey('host-a', '7')
const device: RemoteDevice = { host_id: 'host-a', url: 'http://a', name: 'Host A', status: 'online', workspaces: [] as WorkspaceRow[] }

beforeEach(() => {
  hubResetForTests()
  getRemoteDeviceMessages.mockResolvedValue([{ id: 1, role: 'user' as const, content: 'earlier', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null }])
  listRemoteDeviceConversations.mockResolvedValue({ status: 'online', conversations: [{ host_id: 'host-a', conversation_id: '7', title: 'device chat', workspace: null, updated_at: '2025-01-01', revision: '', sync_status: 'synced' }] })
  useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {}, pendingQuestions: {} })
  useRemoteConversations.setState({ transcripts: {} })
  // #1203: the turn POST answers immediately; the run stays open (no
  // terminal event scripted) so the dots show mid-run.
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
})
afterEach(() => { cleanup(); hubResetForTests(); vi.restoreAllMocks(); vi.clearAllMocks(); useAgent.setState({ statusByConv: {}, finishedByConv: {}, activeRemoteKey: null, conversationId: null, messagesByConv: {}, pendingQuestions: {} }); useRemoteConversations.setState({ transcripts: {} }) })

describe('issue #482: modal streaming populates sidebar row dots', () => {
  it('the sidebar row shows dots while the remote modal streams', async () => {
    render(<DeviceGroups devices={[device]} workspaces={[]} conversations={[]} onChange={() => {}} onOpenConversation={() => {}} adding={false} setAdding={() => {}} />)
    await screen.findByText('device chat')
    fireEvent.click(screen.getByText(/device chat/))
    await screen.findAllByText('earlier')
    expect(useAgent.getState().activeRemoteKey).toBe(KEY)

    fireEvent.change(screen.getByLabelText('Message this device chat'), { target: { value: 'go' } })
    // #1203: the send button's label flips to 'Running…' while a turn is
    // in flight; press Enter instead (the textarea's own send gesture).
    fireEvent.keyDown(screen.getByLabelText('Message this device chat'), { key: 'Enter' })
    await waitFor(() => expect(useAgent.getState().statusByConv[KEY]).toBe('thinking'), { timeout: 3000 })
    // Dots must show on the sidebar row even while the modal is open.
    await waitFor(() => expect(document.querySelector('.run-dots')).not.toBeNull(), { timeout: 3000 })
  }, 20000)
})
