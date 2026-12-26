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
    // The row serialization preserves the STORED 1/0/None column contract
    // verbatim (the backend collapses either form to 1/0/None on persist).
    expect(assistant.say_is_fallback).toBe(0)
    // The edit only changed content: unedited drafts commit the same content.
    expect(fire.content).toBe(FIRE_PROMPT)
  })

  // #1386 review (round 7): an empty-content assistant tool-call row
  // followed by a non-empty emission. The join inserts NO separator, so the
  // second row's offset is 0 - the block text is the emission itself and an
  // unedited save must commit both rows byte-identical (no character shift).
  it('saveEditing splits pooled emissions correctly when the first row is empty', async () => {
    const rows: StoredMessage[] = [
      { id: 301, role: 'assistant' as const, content: '',
        images: [], tool_call_id: null, sub_agent_transcript: null,
        tool_calls: [{ id: 'tcB', type: 'function' as const, function: { name: 'bash', arguments: '{"cmd":"ls"}' } }] },
      { id: 302, role: 'tool' as const, content: '"out"',
        images: [], tool_call_id: 'tcB',
        tool_calls: [{ id: 'tcB', type: 'function' as const, function: { name: 'bash', arguments: '{"cmd":"ls"}' } }],
        duration_ms: 77, sub_agent_transcript: null },
      { id: 303, role: 'assistant' as const, content: 'Done.',
        images: [], tool_call_id: null, say: null, sub_agent_transcript: null, tool_calls: null },
    ]
    getRemoteDeviceMessages.mockResolvedValue(rows)
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: rows,
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-5', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    commitRemoteDeviceSnapshot.mockResolvedValue({
      ok: true, commit_id: 'c5', revision: 'r:2', message_count: 3, replayed: false,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    render(<RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />)

    fireEvent.click(await screen.findByText('Edit transcript'))
    // The display block coalesces 301+303 and absorbs 302: the block text is
    // exactly 'Done.' (the empty row contributes nothing, no separator).
    const save = await screen.findByText('Save changes')
    await act(async () => { fireEvent.click(save) })

    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())
    const body = commitRemoteDeviceSnapshot.mock.calls[0][2]
    expect(body.messages).toHaveLength(3)
    // No character shift: the empty row stays empty, the emission keeps its
    // full text - a phantom offset of 1 would have committed 'D' + 'one.'.
    expect(body.messages[0].content).toBe('')
    expect(body.messages[2].content).toBe('Done.')
  })

  // #1386 review (round 8): the offset-split scheme committed a length
  // change in the FIRST emission onto the SECOND row ('abc\nDEF' ->
  // 'abcdef\nDEF' split as 'abcd' + 'ef\nDEF'). The edit is row-local:
  // each pooled emission has its own textarea, so changing the length of
  // the first emission touches ONLY the first row.
  it('editing one pooled emission never shifts text onto the next row', async () => {
    const rows: StoredMessage[] = [
      { id: 401, role: 'assistant' as const, content: 'abc',
        images: [], tool_call_id: null, say: null, sub_agent_transcript: null, tool_calls: null },
      { id: 402, role: 'assistant' as const, content: 'DEF',
        images: [], tool_call_id: null, say: null, sub_agent_transcript: null, tool_calls: null },
    ]
    getRemoteDeviceMessages.mockResolvedValue(rows)
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: rows,
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-8', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    commitRemoteDeviceSnapshot.mockResolvedValue({
      ok: true, commit_id: 'c8', revision: 'r:2', message_count: 2, replayed: false,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    render(<RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />)

    fireEvent.click(await screen.findByText('Edit transcript'))
    // The two rows coalesce into ONE block with two emission textareas.
    const first = (await screen.findByLabelText('Edit assistant message 1, emission 1 of 2')) as HTMLTextAreaElement
    const second = screen.getByLabelText('Edit assistant message 1, emission 2 of 2') as HTMLTextAreaElement
    expect(first.value).toBe('abc')
    expect(second.value).toBe('DEF')
    // Lengthen ONLY the first emission.
    await act(async () => { fireEvent.change(first, { target: { value: 'abcdef' } }) })
    const save = await screen.findByText('Save changes')
    await act(async () => { fireEvent.click(save) })

    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())
    const body = commitRemoteDeviceSnapshot.mock.calls[0][2]
    expect(body.messages).toHaveLength(2)
    expect(body.messages.map((m: StoredMessage) => m.id)).toEqual([401, 402])
    // The first row carries the edit; the second is byte-identical - the
    // old offset split would have committed 'abcd' + 'ef\nDEF'.
    expect(body.messages[0].content).toBe('abcdef')
    expect(body.messages[1].content).toBe('DEF')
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
    expect(body.messages[2].say_is_fallback).toBe(1)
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
  // #1386 review (Major): the round-trip the coalescing/absorption mapping
  // breaks - an assistant call row, its MATCHING tool-result row, and a
  // follow-up assistant emission. buildMessages pools the two emissions
  // into one block and absorbs the tool row; committing that display model
  // deleted both. The commit must carry every original row and its
  // structured fields, each duration on its own tool-result row.
  it('saveEditing preserves absorbed tool rows and pooled emissions (round-trip)', async () => {
    const rows: StoredMessage[] = [
      { id: 201, role: 'user' as const, content: 'run the check',
        images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      { id: 202, role: 'assistant' as const, content: 'calling the tool',
        images: [], tool_call_id: null, say: null, sub_agent_transcript: null,
        tool_calls: [{ id: 'tcA', type: 'function' as const, function: { name: 'bash', arguments: '{"cmd":"ls"}' } }] },
      { id: 203, role: 'tool' as const, content: '"file.txt"',
        images: [], tool_call_id: 'tcA',
        tool_calls: [{ id: 'tcA', type: 'function' as const, function: { name: 'bash', arguments: '{"cmd":"ls"}' } }],
        duration_ms: 4321, sub_agent_transcript: null },
      { id: 204, role: 'assistant' as const, content: 'and a follow-up emission',
        images: [], tool_call_id: null, say: 'check finished', say_is_fallback: 1,
        sub_agent_transcript: null, tool_calls: null },
    ]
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
      ok: true, commit_id: 'c4', revision: 'r:2', message_count: 4, replayed: false,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    render(<RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />)

    fireEvent.click(await screen.findByText('Edit transcript'))
    // The display model coalesces 202+204 into ONE block and absorbs 203:
    // three textareas (user, pooled assistant, ... ) - the draft has fewer
    // messages than the stored rows.
    const save = await screen.findByText('Save changes')
    await act(async () => { fireEvent.click(save) })

    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())
    const body = commitRemoteDeviceSnapshot.mock.calls[0][2]
    // EVERY original row survives the round trip - the absorbed tool row
    // and the pooled second emission are NOT deleted.
    expect(body.messages).toHaveLength(4)
    expect(body.messages.map((m: StoredMessage) => m.id)).toEqual([201, 202, 203, 204])
    // The tool row keeps its linkage and its OWN duration...
    expect(body.messages[2].tool_call_id).toBe('tcA')
    expect(body.messages[2].duration_ms).toBe(4321)
    // ...and the duration does NOT ride onto the assistant rows.
    expect(body.messages[1].duration_ms ?? null).toBeNull()
    expect(body.messages[3].duration_ms ?? null).toBeNull()
    // The pooled emissions keep their separate rows: 202 keeps its own text,
    // 204 keeps its own text and say attribution.
    expect(body.messages[1].content).toBe('calling the tool')
    expect(body.messages[3].content).toBe('and a follow-up emission')
    expect(body.messages[3].say).toBe('check finished')
    expect(body.messages[3].say_is_fallback).toBe(1)
  })
