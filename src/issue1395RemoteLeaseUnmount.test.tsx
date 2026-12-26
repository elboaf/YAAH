// #1395: unmounting the remote transcript dialog while an edit lease is
// held must release that lease - a parent-driven unmount (the dialog is
// dropped without onClose) previously stranded the lease for up to 120s,
// refusing every host-local write on the conversation. Also pins that the
// user-action release paths (Cancel edit) release exactly once.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { RemoteTranscriptDialog } from './components'
import type { StoredMessage } from './api'

const {
  getRemoteDeviceMessages,
  getRemoteDeviceSnapshot,
  acquireRemoteDeviceLease,
  releaseRemoteDeviceLease,
  commitRemoteDeviceSnapshot,
  syncPendingRemoteDeviceCommits,
} = vi.hoisted(() => ({
  getRemoteDeviceMessages: vi.fn(),
  getRemoteDeviceSnapshot: vi.fn(),
  acquireRemoteDeviceLease: vi.fn(),
  releaseRemoteDeviceLease: vi.fn(),
  commitRemoteDeviceSnapshot: vi.fn(),
  syncPendingRemoteDeviceCommits: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getRemoteDeviceMessages,
  getRemoteDeviceSnapshot,
  acquireRemoteDeviceLease,
  releaseRemoteDeviceLease,
  commitRemoteDeviceSnapshot,
  syncPendingRemoteDeviceCommits,
}))

function snapshotRows(): StoredMessage[] {
  return [
    { id: 101, role: 'user' as const, content: 'hello',
      images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    { id: 102, role: 'assistant' as const, content: 'hi there.',
      images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
  ]
}

afterEach(() => {
  cleanup()
  getRemoteDeviceMessages.mockReset()
  getRemoteDeviceSnapshot.mockReset()
  acquireRemoteDeviceLease.mockReset()
  releaseRemoteDeviceLease.mockReset()
  commitRemoteDeviceSnapshot.mockReset()
  syncPendingRemoteDeviceCommits.mockReset()
})

describe('#1395 unmount releases the held edit lease', () => {
  it('a parent-driven unmount while editing releases the lease exactly once', async () => {
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-1', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    const { unmount } = render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )

    fireEvent.click(await screen.findByText('Edit transcript'))
    await screen.findByText('Save changes')
    expect(acquireRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'r:1', expect.any(String))
    expect(releaseRemoteDeviceLease).not.toHaveBeenCalled()

    // The parent drops the dialog without running onClose.
    unmount()

    await waitFor(() =>
      expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-1')
    )
    expect(releaseRemoteDeviceLease).toHaveBeenCalledTimes(1)
  })

  it('Cancel edit releases the lease once and the unmount does not double-release', async () => {
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-2', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    const { unmount } = render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )

    fireEvent.click(await screen.findByText('Edit transcript'))
    fireEvent.click(await screen.findByText('Cancel edit'))
    await waitFor(() =>
      expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-2')
    )
    expect(releaseRemoteDeviceLease).toHaveBeenCalledTimes(1)

    // Unmounting afterwards must not release again (the token is gone).
    unmount()
    await act(async () => { await Promise.resolve() })
    expect(releaseRemoteDeviceLease).toHaveBeenCalledTimes(1)
  })

  it('a lease acquired after unmount is released and edit mode is skipped', async () => {
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    // Acquisition resolves only after the dialog has unmounted.
    let resolveLease: (value: unknown) => void = () => {}
    acquireRemoteDeviceLease.mockReturnValue(new Promise((resolve) => { resolveLease = resolve }))
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    const { unmount } = render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )

    fireEvent.click(await screen.findByText('Edit transcript'))
    unmount()

    await act(async () => {
      resolveLease({ ok: true, lease_token: 'lease-late', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120 })
      await Promise.resolve()
    })

    await waitFor(() =>
      expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-late')
    )
    expect(releaseRemoteDeviceLease).toHaveBeenCalledTimes(1)
  })

  it('an unmount during an in-flight save does not release the lease before the commit', async () => {
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-3', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })
    // The commit is still in flight when the dialog unmounts.
    let resolveCommit: (value: unknown) => void = () => {}
    commitRemoteDeviceSnapshot.mockReturnValue(new Promise((resolve) => { resolveCommit = resolve }))

    const { unmount } = render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )

    fireEvent.click(await screen.findByText('Edit transcript'))
    // Wait for startEditing to settle: the Save button renders disabled
    // while busy, and a click on a disabled button never fires.
    fireEvent.click(await screen.findByText('Save changes'))
    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())

    // The parent drops the dialog WHILE the save is in flight: the save
    // owns the lease through its commit, so cleanup must not release it.
    unmount()
    await act(async () => { await Promise.resolve() })
    expect(releaseRemoteDeviceLease).not.toHaveBeenCalled()

    // Save settlement releases the lease exactly once.
    await act(async () => {
      resolveCommit({ ok: true, commit_id: 'c1', revision: 'r:2', message_count: 2, replayed: false })
      await Promise.resolve()
    })
    await waitFor(() =>
      expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-3')
    )
    expect(releaseRemoteDeviceLease).toHaveBeenCalledTimes(1)
  })
})
