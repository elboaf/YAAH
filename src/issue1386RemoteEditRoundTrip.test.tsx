// #1386: the remote transcript edit round-trips the structured columns.
// The dialog's saveEditing must forward meta, attachments, say and
// say_is_fallback (whatever the snapshot read decoded) and must keep a tool
// row's real tool_call_id + #445 durationMs - previously it hard-coded
// tool_call_id to null and dropped every structured column, so each remote
// edit silently wiped the fire chip's tag, the attachment chips, the say
// line, and the tool-row linkage/duration.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { RemoteTranscriptDialog } from './components'
import { useAgent } from './store'
import type { StoredMessage } from './api'

const {
  getRemoteDeviceMessages,
  getRemoteDeviceSnapshot,
  acquireRemoteDeviceLease,
  commitRemoteDeviceSnapshot,
  releaseRemoteDeviceLease,
} = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
  getRemoteDeviceSnapshot: vi.fn(),
  acquireRemoteDeviceLease: vi.fn(),
  commitRemoteDeviceSnapshot: vi.fn(),
  releaseRemoteDeviceLease: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
  getRemoteDeviceSnapshot,
  acquireRemoteDeviceLease,
  commitRemoteDeviceSnapshot,
  releaseRemoteDeviceLease,
}))

const FIRE_PROMPT = 'summarize the nightly commits'

function snapshotRows(): StoredMessage[] {
  return [
    {
      id: 101, role: 'user' as const, content: FIRE_PROMPT,
      meta: { agent_prompt: true },
      attachments: [{ name: 'notes.md', size: 128, content: 'hello' }],
      images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null,
    },
    {
      id: 102, role: 'tool' as const,
      content: JSON.stringify({ todos: [{ content: 'step one', status: 'pending' }] }),
      images: [], tool_call_id: 'tc1',
      tool_calls: [{ id: 'tc1', type: 'function' as const, function: { name: 'TodoWrite', arguments: '{}' } }],
      duration_ms: 1234,
      sub_agent_transcript: null,
    },
    {
      id: 103, role: 'assistant' as const, content: 'Done.',
      say: 'nightly summary finished',
      say_is_fallback: 0,
      images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null,
    },
  ]
}

function snapshotPayload() {
  return {
    conversation: { id: 42, title: 'nightly', workspace: null },
    messages: snapshotRows(),
    revision: 'r:1',
  }
}

afterEach(() => {
  cleanup()
  getRemoteDeviceMessages.mockReset()
  getRemoteDeviceSnapshot.mockReset()
  acquireRemoteDeviceLease.mockReset()
  commitRemoteDeviceSnapshot.mockReset()
  releaseRemoteDeviceLease.mockReset()
  useAgent.setState({ todosByConv: {} })
})

describe('#1386 remote transcript edit round-trips structured columns', () => {
  it('saveEditing forwards meta, attachments, say and the tool row linkage unchanged', async () => {
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue(snapshotPayload())
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-1', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    commitRemoteDeviceSnapshot.mockResolvedValue({
      ok: true, commit_id: 'c1', revision: 'r:2', message_count: 3, replayed: false,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    render(<RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />)

    fireEvent.click(await screen.findByText('Edit transcript'))
    const save = await screen.findByText('Save changes')
    await act(async () => { fireEvent.click(save) })

    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())
    const body = commitRemoteDeviceSnapshot.mock.calls[0][2]
    const [fire, tool, assistant] = body.messages

    // The fire row's meta + attachments ride back unchanged...
    expect(fire.meta).toEqual({ agent_prompt: true })
    expect(fire.attachments).toEqual([{ name: 'notes.md', size: 128, content: 'hello' }])
    // ...the tool row keeps its real tool_call_id and duration...
    expect(tool.tool_call_id).toBe('tc1')
    expect(tool.duration_ms).toBe(1234)
    // ...and the assistant row carries the persisted say line AND its
    // attribution flag (#1386 review: buildMessages must hydrate
    // say_is_fallback so a save does not re-label the line's provenance).
    // The wire carries the boolean; the backend collapses it to its 1/0/None
    // column contract on persist.
    expect(assistant.say).toBe('nightly summary finished')
    expect(assistant.say_is_fallback).toBe(false)
    // The edit only changed content: unedited drafts commit the same content.
    expect(fire.content).toBe(FIRE_PROMPT)
  })
})


  it('say_is_fallback=1 (heuristic fallback) round-trips with its attribution', async () => {
    const rows = snapshotRows()
    rows[2] = { ...rows[2], say_is_fallback: 1 }
    getRemoteDeviceMessages.mockResolvedValue(rows)
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: rows,
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-1', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    commitRemoteDeviceSnapshot.mockResolvedValue({
      ok: true, commit_id: 'c2', revision: 'r:2', message_count: 3, replayed: false,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    render(<RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />)

    fireEvent.click(await screen.findByText('Edit transcript'))
    const save = await screen.findByText('Save changes')
    await act(async () => { fireEvent.click(save) })

    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())
    const body = commitRemoteDeviceSnapshot.mock.calls[0][2]
    expect(body.messages[2].say_is_fallback).toBe(true)
  })

  it('commit strips the remote-image scope prefix from images', async () => {
    const rows = snapshotRows()
    rows[0] = { ...rows[0], images: ['shots/night.png'] }
    getRemoteDeviceMessages.mockResolvedValue(rows)
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: rows,
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-1', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    commitRemoteDeviceSnapshot.mockResolvedValue({
      ok: true, commit_id: 'c3', revision: 'r:2', message_count: 3, replayed: false,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    render(<RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />)

    fireEvent.click(await screen.findByText('Edit transcript'))
    const save = await screen.findByText('Save changes')
    await act(async () => { fireEvent.click(save) })

    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())
    const body = commitRemoteDeviceSnapshot.mock.calls[0][2]
    // The draft carries the scoped ref; the commit must store the host-local rel.
    expect(body.messages[0].images).toEqual(['shots/night.png'])
  })
