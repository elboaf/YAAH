// #1409: after a FAILED remote transcript commit the dialog settles the
// dead lease completely. Before the fix the catch block released the lease
// row but never cleared the component's held-token state, so the 45s
// renewal interval kept renewing the dead token: the host rejected the
// renewal (lease row gone), the renewal error handler tore down edit mode
// and wiped the "Changes remain pending locally" message 45s after the
// failure - exactly the teardown the failure message promised would not
// happen. The acceptance criteria: (1) no renewal traffic on the dead
// token after the failure, (2) the pending-commit message stays visible,
// (3) the user keeps a working path forward (retry re-acquires, cancel
// exits cleanly).
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import React from 'react'
import { RemoteTranscriptDialog } from './components'
import type { StoredMessage } from './api'

const {
  getRemoteDeviceMessages,
  getRemoteDeviceSnapshot,
  acquireRemoteDeviceLease,
  renewRemoteDeviceLease,
  releaseRemoteDeviceLease,
  commitRemoteDeviceSnapshot,
  syncPendingRemoteDeviceCommits,
} = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
  getRemoteDeviceSnapshot: vi.fn(),
  acquireRemoteDeviceLease: vi.fn(),
  renewRemoteDeviceLease: vi.fn(),
  releaseRemoteDeviceLease: vi.fn(),
  commitRemoteDeviceSnapshot: vi.fn(),
  syncPendingRemoteDeviceCommits: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
  getRemoteDeviceSnapshot,
  acquireRemoteDeviceLease,
  renewRemoteDeviceLease,
  releaseRemoteDeviceLease,
  commitRemoteDeviceSnapshot,
  syncPendingRemoteDeviceCommits,
}))

function syncMessageText(): string {
  // Several status paragraphs can render (the live-follow degrade hint,
  // the composer note); the sync message is the amber one carrying the
  // pending/saved text. Query by content, not by role.
  const nodes = Array.from(document.querySelectorAll('p[role="status"]'))
  return nodes.map((n) => n.textContent ?? '').join(String.fromCharCode(10))
}

function snapshotRows(): StoredMessage[] {
  return [
    { id: 101, role: 'user' as const, content: 'hello',
      images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    { id: 102, role: 'assistant' as const, content: 'hi there.',
      images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
  ]
}

beforeEach(() => {
  renewRemoteDeviceLease.mockResolvedValue({ ok: true })
  syncPendingRemoteDeviceCommits.mockResolvedValue({ synced: 0, pending: 0 })
})

afterEach(() => {
  vi.useRealTimers()
  cleanup()
  getRemoteDeviceMessages.mockReset()
  getRemoteDeviceSnapshot.mockReset()
  acquireRemoteDeviceLease.mockReset()
  renewRemoteDeviceLease.mockReset()
  releaseRemoteDeviceLease.mockReset()
  commitRemoteDeviceSnapshot.mockReset()
  syncPendingRemoteDeviceCommits.mockReset()
  syncPendingRemoteDeviceCommits.mockResolvedValue({ synced: 0, pending: 0 })
})

describe('#1409 a failed commit settles the dead lease', () => {
  it('after a failed commit the dead token gets no renewal traffic and the pending message stays', async () => {
    // Fake timers: the renewal loops are interval-driven (45s); this test
    // advances them instead of waiting real time.
    vi.useFakeTimers()
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-1', expires_at: Date.now() + 120_000,
      revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })
    // The commit fails (host unreachable / lease lost mid-save).
    commitRemoteDeviceSnapshot.mockRejectedValue(new Error('host unreachable'))

    const flush = async (ms = 0) => {
      await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
    }

    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )
    await flush()

    fireEvent.click(screen.getByText('Edit transcript'))
    await flush()
    fireEvent.click(screen.getByText('Save changes'))
    await flush()

    // The failure settled: the lease row released once, and the
    // pending-commit message is showing.
    expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-1')
    expect(syncMessageText()).toContain('Changes remain pending locally')

    // Criterion 1: NO renewal traffic on the dead token after the failure.
    const renewalsAtFailure = renewRemoteDeviceLease.mock.calls.length
    await flush(45_000 * 3)
    expect(renewRemoteDeviceLease.mock.calls.length).toBe(renewalsAtFailure)

    // Criterion 2: the pending-commit message is still visible three
    // renewal windows later - the dead-token teardown never fired.
    expect(syncMessageText()).toContain('Changes remain pending locally')

    // Criterion 3a: the dialog is still in edit mode with its draft -
    // retry is possible.
    expect(screen.getByText('Save changes')).toBeTruthy()
    expect(screen.getByText('Cancel edit')).toBeTruthy()
  })

  it('a retry after the failure re-acquires a fresh lease, keeps the edited draft, and clears the pending message', async () => {
    vi.useFakeTimers()
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-2', expires_at: Date.now() + 120_000,
      revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })
    commitRemoteDeviceSnapshot.mockRejectedValueOnce(new Error('host unreachable'))

    const flush = async (ms = 0) => {
      await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
    }

    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )
    await flush()

    fireEvent.click(screen.getByText('Edit transcript'))
    await flush()

    // #1409 review (Minor): the retry exercises the RETAINED EDITED DRAFT -
    // change a message BEFORE the first save so the assertions below prove
    // the draft survives the failure and the retry commits it.
    fireEvent.change(screen.getByLabelText('Edit assistant message 2'), { target: { value: 'hi there - edited' } })
    fireEvent.click(screen.getByText('Save changes'))
    await flush()
    expect(syncMessageText()).toContain('Changes remain pending locally')
    // The draft is retained through the failure (no Cancel, no re-edit).
    expect((screen.getByLabelText('Edit assistant message 2') as HTMLTextAreaElement).value).toBe('hi there - edited')

    // The user's working path: Save changes again re-acquires a fresh lease
    // and commits the retained draft - WITHOUT cancelling (Cancel would
    // discard it) and WITHOUT re-entering Edit.
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-3', expires_at: Date.now() + 120_000,
      revision: 'r:1', lease_seconds: 120,
    })
    commitRemoteDeviceSnapshot.mockResolvedValue({
      ok: true, commit_id: 'c1', revision: 'r:2', message_count: 2, replayed: false,
    })
    expect(acquireRemoteDeviceLease).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByText('Save changes'))
    await flush()

    // Two commit attempts total: the failed one, then the retry's - and the
    // retry's commit carries the EDITED text on the FRESH lease token.
    expect(commitRemoteDeviceSnapshot).toHaveBeenCalledTimes(2)
    const retryCommit = commitRemoteDeviceSnapshot.mock.calls[1]
    expect(retryCommit[2].lease_token).toBe('lease-3')
    const committedRows: StoredMessage[] = retryCommit[2].messages
    const editedRow = committedRows.find((row) => row.id === 102)
    expect(editedRow?.content).toBe('hi there - edited')
    expect(syncMessageText()).toContain('Changes saved to device')
    expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-3')
  })

  it('Cancel edit is the explicit discard path: reopening edit starts from the stored snapshot', async () => {
    vi.useFakeTimers()
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-1', expires_at: Date.now() + 120_000,
      revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    const flush = async (ms = 0) => {
      await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
    }

    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )
    await flush()

    fireEvent.click(screen.getByText('Edit transcript'))
    await flush()
    fireEvent.change(screen.getByLabelText('Edit assistant message 2'), { target: { value: 'draft that is discarded' } })
    fireEvent.click(screen.getByText('Cancel edit'))
    await flush()
    expect(screen.getByText('Edit transcript')).toBeTruthy()

    // Reopening edit shows the STORED snapshot text, not the discarded draft.
    fireEvent.click(screen.getByText('Edit transcript'))
    await flush()
    expect((screen.getByLabelText('Edit assistant message 2') as HTMLTextAreaElement).value).toBe('hi there.')
  })
})
