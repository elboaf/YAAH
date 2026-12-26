// #1395: unmounting the remote transcript dialog while an edit lease is
// held must release that lease - a parent-driven unmount (the dialog is
// dropped without onClose) previously stranded the lease for up to 120s,
// refusing every host-local write on the conversation. Also pins that the
// user-action release paths (Cancel edit) release exactly once.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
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

function snapshotRows(): StoredMessage[] {
  return [
    { id: 101, role: 'user' as const, content: 'hello',
      images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    { id: 102, role: 'assistant' as const, content: 'hi there.',
      images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
  ]
}

beforeEach(() => {
  // Default: renewal succeeds. Tests that care about renewal set
  // their own mock (or reject).
  renewRemoteDeviceLease.mockResolvedValue({ ok: true })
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
  it('Close during an in-flight save does not release the lease (Cancel is a no-op while saving)', async () => {
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-4', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })
    let resolveCommit: (value: unknown) => void = () => {}
    commitRemoteDeviceSnapshot.mockReturnValue(new Promise((resolve) => { resolveCommit = resolve }))

    render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )

    fireEvent.click(await screen.findByText('Edit transcript'))
    fireEvent.click(await screen.findByText('Save changes'))
    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())

    // While the save is in flight the user hits Cancel edit and the Close
    // button (both still enabled). Neither may release the lease the save
    // owns through its commit.
    fireEvent.click(screen.getByText('Cancel edit'))
    fireEvent.click(screen.getByLabelText('Close remote transcript'))
    await act(async () => { await Promise.resolve() })
    expect(releaseRemoteDeviceLease).not.toHaveBeenCalled()

    // Save settlement releases the lease exactly once.
    await act(async () => {
      resolveCommit({ ok: true, commit_id: 'c1', revision: 'r:2', message_count: 2, replayed: false })
      await Promise.resolve()
    })
    await waitFor(() =>
      expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-4')
    )
    expect(releaseRemoteDeviceLease).toHaveBeenCalledTimes(1)
  })

  it('a failed save releases the lease even when the dialog has unmounted', async () => {
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-5', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })
    // The commit fails (host unreachable / lease lost mid-save).
    let rejectCommit: (reason: unknown) => void = () => {}
    commitRemoteDeviceSnapshot.mockReturnValue(new Promise((_resolve, reject) => { rejectCommit = reject }))

    const { unmount } = render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )

    fireEvent.click(await screen.findByText('Edit transcript'))
    fireEvent.click(await screen.findByText('Save changes'))
    await waitFor(() => expect(commitRemoteDeviceSnapshot).toHaveBeenCalled())

    // Unmount mid-save: cleanup skips the release (the save owns it), so
    // the save's failure path must be the one that releases the lease.
    unmount()

    await act(async () => {
      rejectCommit(new Error('host unreachable'))
      await Promise.resolve()
    })
    await waitFor(() =>
      expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-5')
    )
    expect(releaseRemoteDeviceLease).toHaveBeenCalledTimes(1)
  })

  it('unmounting mid-save keeps renewing past the lease window until the commit starts', async () => {
    // Fake timers: the renewal loops are interval-driven (45s); this test
    // advances them instead of waiting real time. Scoped to this test so
    // the other tests keep real timers (waitFor, microtask flushing).
    vi.useFakeTimers()
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    // #1395 review (Major, follow-up): the save-owned renewal must cover a
    // snapshot response that outlives the 120s lease window - the save's
    // snapshot call is deferred past 120s so the commit only STARTS after
    // the lease would have expired without renewal.
    getRemoteDeviceSnapshot
      .mockResolvedValueOnce({
        conversation: { id: 42, title: 'nightly', workspace: null },
        messages: snapshotRows(),
        revision: 'r:1',
      })
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSaveSnapshot = resolve }))
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-6', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    renewRemoteDeviceLease.mockResolvedValue({ ok: true, expires_at: Date.now() + 120_000 })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })
    let resolveCommit: (value: unknown) => void = () => {}
    let resolveSaveSnapshot: (value: unknown) => void = () => {}
    commitRemoteDeviceSnapshot.mockReturnValue(new Promise((resolve) => { resolveCommit = resolve }))

    // With fake timers, advance the clock (default: no tick, just a full
    // microtask flush so mocked promises and their .then chains settle)
    // and let React settle inside act(); sync queries replace waitFor.
    const flush = async (ms = 0) => {
      await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
    }

    const { unmount } = render(
      <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
    )
    await flush()

    fireEvent.click(screen.getByText('Edit transcript'))
    await flush()
    fireEvent.click(screen.getByText('Save changes'))
    // The save's snapshot request is still pending - the commit has NOT
    // started. Unmount now: the cleanup hands the lease to the save-owned
    // renewal loop.
    unmount()
    await flush()
    expect(commitRemoteDeviceSnapshot).not.toHaveBeenCalled()

    // Advance past the FULL 120s lease window while the snapshot response
    // is still pending: a one-shot renewal at unmount would have expired by
    // now and the host rejects a late commit with lease_invalid_or_expired.
    // The save-owned loop must have kept renewing the whole window.
    await flush(120_000)
    expect(commitRemoteDeviceSnapshot).not.toHaveBeenCalled()
    expect(renewRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-6')
    const renewalsDuringWindow = renewRemoteDeviceLease.mock.calls.length
    expect(renewalsDuringWindow).toBeGreaterThan(1)

    // The slow snapshot finally answers (revision unchanged), so the commit
    // starts on the still-renewed lease.
    await act(async () => {
      resolveSaveSnapshot({
        conversation: { id: 42, title: 'nightly', workspace: null },
        messages: snapshotRows(),
        revision: 'r:1',
      })
      await Promise.resolve()
    })
    await flush()
    expect(commitRemoteDeviceSnapshot).toHaveBeenCalled()

    // Settlement releases the lease once and stops the loop.
    await act(async () => {
      resolveCommit({ ok: true, commit_id: 'c1', revision: 'r:2', message_count: 2, replayed: false })
      await Promise.resolve()
    })
    await flush()
    expect(releaseRemoteDeviceLease).toHaveBeenCalledWith('host-a', '42', 'lease-6')
    expect(releaseRemoteDeviceLease).toHaveBeenCalledTimes(1)

    // Settlement stops the save-owned loop: no further renewals after the
    // lease was released.
    const renewalsAfterSettle = renewRemoteDeviceLease.mock.calls.length
    await flush(45_000 * 3)
    expect(renewRemoteDeviceLease.mock.calls.length).toBe(renewalsAfterSettle)
  })

  it('a StrictMode remount does not mark the component unmounted: editing still starts', async () => {
    getRemoteDeviceMessages.mockResolvedValue(snapshotRows())
    getRemoteDeviceSnapshot.mockResolvedValue({
      conversation: { id: 42, title: 'nightly', workspace: null },
      messages: snapshotRows(),
      revision: 'r:1',
    })
    acquireRemoteDeviceLease.mockResolvedValue({
      ok: true, lease_token: 'lease-7', expires_at: Date.now() + 120_000, revision: 'r:1', lease_seconds: 120,
    })
    releaseRemoteDeviceLease.mockResolvedValue({ ok: true, released: true })

    // StrictMode replays every effect (cleanup + setup) at mount - the
    // mounted ref must be RESET by setup, or a lease acquired on the real
    // mount would be treated as post-unmount and released immediately.
    render(
      <React.StrictMode>
        <RemoteTranscriptDialog hostId="host-a" conversationId="42" title="nightly" deviceName="A" online onClose={() => {}} />
      </React.StrictMode>
    )

    fireEvent.click(await screen.findByText('Edit transcript'))
    // Edit mode starts and the lease is held: no release was sent.
    fireEvent.click(await screen.findByText('Save changes'))
    expect(releaseRemoteDeviceLease).not.toHaveBeenCalled()
  })

})
