// LAN hosting settings card (#988): the save flow (config PUT first, then
// the listener apply), presence rendering from last-seen stamps, and
// revoke. The API layer is mocked at the module boundary like the
// browser-control card tests; jsdom's host is localhost, which the card
// never cares about (it is a desktop-surface component).
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const {
  getLanStatus,
  listLanSessions,
  revokeLanSession,
  applyLanHosting,
  updateConfig,
} = vi.hoisted(() => ({
  getLanStatus: vi.fn(),
  listLanSessions: vi.fn(),
  revokeLanSession: vi.fn(),
  applyLanHosting: vi.fn(),
  updateConfig: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getLanStatus,
    listLanSessions,
    revokeLanSession,
    applyLanHosting,
    updateConfig,
  }
})

import { LanHostingSettingsCard } from './components'

const ACTIVE_NOW = Date.now() / 1000 - 10 // ten seconds ago
const STALE = Date.now() / 1000 - 3 * 3600 // three hours ago

function statusResponse(overrides: Record<string, unknown> = {}) {
  return {
    enabled: false,
    port: 8766,
    paired_devices: 1,
    server_running: false,
    server_port: null,
    url: 'http://192.168.1.20:8766',
    has_dedicated_passphrase: false,
    ...overrides,
  }
}

beforeEach(() => {
  getLanStatus.mockResolvedValue(statusResponse())
  listLanSessions.mockResolvedValue({
    devices: [
      { id: 'dev1', name: 'Chrome browser', created: 1, last_seen: ACTIVE_NOW },
      { id: 'dev2', name: 'Firefox browser', created: 2, last_seen: STALE },
    ],
    active: 2,
  })
  updateConfig.mockResolvedValue({ ok: true })
  applyLanHosting.mockResolvedValue(statusResponse({ enabled: true, server_running: true }))
  revokeLanSession.mockResolvedValue({ ok: true })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('LanHostingSettingsCard', () => {
  it('renders the paired-device list with presence from the last-seen stamps', async () => {
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    expect(screen.getByText('active now')).toBeTruthy()
    expect(screen.getByText(/last seen 3 h ago/)).toBeTruthy()
  })

  it('saves by PUTting the config first, then applying the listener', async () => {
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    fireEvent.click(screen.getByLabelText(/Host the thin client on the LAN/))
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    await waitFor(() => expect(applyLanHosting).toHaveBeenCalled())
    // Order is the contract: the stored block must exist before the
    // listener converges onto it.
    expect(updateConfig).toHaveBeenCalledBefore(applyLanHosting)
    expect(updateConfig.mock.calls[0][0]).toEqual({
      lan_hosting: { enabled: true, port: 8766 },
    })
    expect(screen.getByText(/Hosting on/)).toBeTruthy()
  })

  it('does not apply the listener before the config save COMPLETES', async () => {
    let resolveSave: (() => void) = () => {}
    updateConfig.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          resolveSave = resolve
        }),
    )
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    fireEvent.click(screen.getByLabelText(/Host the thin client on the LAN/))
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    // The save is still pending: the listener apply must not have started.
    await waitFor(() => expect(updateConfig).toHaveBeenCalled())
    expect(applyLanHosting).not.toHaveBeenCalled()
    resolveSave()
    await waitFor(() => expect(applyLanHosting).toHaveBeenCalled())
  })

  it('sends a typed pairing passphrase and never re-sends an untouched one', async () => {
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    await fireEvent.change(screen.getByLabelText('Dedicated pairing passphrase'), {
      target: { value: 'fresh-secret' },
    })
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    await waitFor(() => expect(applyLanHosting).toHaveBeenCalled())
    expect(updateConfig.mock.calls[0][0].lan_hosting.pair_passphrase).toBe('fresh-secret')
    // The field clears after a save; a second save without typing carries
    // no passphrase key at all (never an accidental clear).
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    await waitFor(() => expect(updateConfig).toHaveBeenCalledTimes(2))
    expect(updateConfig.mock.calls[1][0].lan_hosting).not.toHaveProperty('pair_passphrase')
  })

  it('revokes a device and drops its row immediately', async () => {
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    const revokeButtons = screen.getAllByRole('button', { name: /revoke/i })
    fireEvent.click(revokeButtons[0])
    await waitFor(() => expect(revokeLanSession).toHaveBeenCalledWith('dev1'))
    expect(screen.queryByText('Chrome browser')).toBeNull()
    expect(screen.getByText('Firefox browser')).toBeTruthy()
  })

  it('shows the copyable LAN URL when hosting is enabled', async () => {
    getLanStatus.mockResolvedValue(statusResponse({ enabled: true }))
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    expect(screen.getByText('http://192.168.1.20:8766')).toBeTruthy()
  })

  it('shows the bind error even when the session refresh fails (round-3)', async () => {
    // The save applies a FAILED bind; the device-list refresh then
    // rejects. The bind error (with its retry guidance) must win -
    // the refresh failure may not replace it via the catch block.
    applyLanHosting.mockResolvedValue(
      statusResponse({ enabled: true, server_running: false, error: 'port 8766 is in use' }),
    )
    // Call 1 is the mount-time refresh (must succeed so the card has
    // its device list); call 2 is the post-save refresh (the failure).
    listLanSessions
      .mockResolvedValueOnce({
        devices: [{ id: 'dev1', name: 'Chrome browser', created: 1, last_seen: ACTIVE_NOW }],
        active: 1,
      })
      .mockRejectedValueOnce(new Error('session list unavailable'))
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    await waitFor(() =>
      expect(screen.getByText(/Could not start the listener: port 8766 is in use/)).toBeTruthy(),
    )
    expect(screen.queryByText(/session list unavailable/)).toBeNull()
  })

  it('refuses a typed port outside 1-65535 instead of rewriting or shipping it raw (#1018)', async () => {
    // A typed 0 must NOT silently become 8766 (the old falsy fallback),
    // and an out-of-range port must NOT ship raw and come back as a
    // JSON 422 blob. Both are ordinary typing outcomes.
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    fireEvent.change(screen.getByLabelText('LAN port'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    await waitFor(() =>
      expect(screen.getByText(/Port must be a whole number between 1 and 65535/)).toBeTruthy(),
    )
    expect(updateConfig).not.toHaveBeenCalled()
    expect(applyLanHosting).not.toHaveBeenCalled()

    fireEvent.change(screen.getByLabelText('LAN port'), { target: { value: '99999' } })
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    await waitFor(() =>
      expect(screen.getByText(/Port must be a whole number between 1 and 65535/)).toBeTruthy(),
    )
    expect(updateConfig).not.toHaveBeenCalled()

    // A valid typed port still saves as itself.
    fireEvent.change(screen.getByLabelText('LAN port'), { target: { value: '9000' } })
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    await waitFor(() => expect(applyLanHosting).toHaveBeenCalled())
    expect(updateConfig.mock.calls[0][0]).toEqual({
      lan_hosting: { enabled: false, port: 9000 },
    })
  })

  it('shows the backend message, not the raw JSON blob, when the config PUT is refused (#1011)', async () => {
    // The desktop-only guard answers a non-desktop save with a structured
    // 403; the notice must carry the friendly message, not the raw body.
    updateConfig.mockRejectedValueOnce(
      new Error('403: {"detail":{"code":"lan_hosting_desktop_only","message":"LAN hosting is managed from the desktop app"}}'),
    )
    render(<LanHostingSettingsCard />)
    await screen.findByText('Chrome browser')
    fireEvent.click(screen.getByRole('button', { name: /save/i }))
    await waitFor(() =>
      expect(screen.getByText(/LAN hosting is managed from the desktop app/)).toBeTruthy(),
    )
    expect(screen.queryByText(/403:/)).toBeNull()
  })
})
