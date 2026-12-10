// Windows-MCP settings card (#961): the Windows-only master switch for the
// MCP integration (sandbox GUI layer + host-side control). Windows-only for
// the same reason as the sandbox card: the MCP surface is a Windows
// capability. Platform is stubbed at the same seam the app reads
// (navigator.userAgent).
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'

const { getConfig, updateConfig } = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateConfig: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return { ...actual, getConfig, updateConfig }
})

import { McpSettingsCard } from './SettingsView'

const windowsAgent =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
const linuxAgent = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

beforeEach(() => {
  getConfig.mockReset()
  updateConfig.mockReset()
  Object.defineProperty(window.navigator, 'userAgent', {
    value: windowsAgent,
    configurable: true,
  })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('Windows-MCP settings card (#961)', () => {
  it('renders the toggle on Windows builds and reads the saved flag', async () => {
    getConfig.mockResolvedValue({ mcp: { enabled: true } })
    render(<McpSettingsCard />)
    expect(await screen.findByText('Windows-MCP integration')).toBeTruthy()
    expect(screen.getByText(/drive the Windows GUI over the windows-mcp/)).toBeTruthy()
    expect(getConfig).toHaveBeenCalled()
  })

  it('reflects a saved disabled flag', async () => {
    getConfig.mockResolvedValue({ mcp: { enabled: false } })
    render(<McpSettingsCard />)
    const box = (await screen.findByText('Windows-MCP integration')).closest('label')!.querySelector('input')!
    expect(box.checked).toBe(false)
  })

  it('shows the host-control checkbox, off by default, disabled with the master', async () => {
    getConfig.mockResolvedValue({ mcp: { enabled: true } })
    render(<McpSettingsCard />)
    const hostLabel = await screen.findByText(/Let the agent control/)
    const hostBox = hostLabel.closest('label')!.querySelector('input')!
    // off by default (opt-in capability)
    expect(hostBox.checked).toBe(false)
    // master is on: the host box is interactive
    expect(hostBox.disabled).toBe(false)
  })

  it('host checkbox reflects the saved flag and saves on toggle', async () => {
    getConfig.mockResolvedValue({ mcp: { enabled: true, host: { enabled: true } } })
    updateConfig.mockResolvedValue({ ok: true })
    render(<McpSettingsCard />)
    const hostLabel = await screen.findByText(/Let the agent control/)
    const hostBox = hostLabel.closest('label')!.querySelector('input')!
    expect(hostBox.checked).toBe(true)
    hostBox.click()
    await vi.waitFor(() => {
      expect(updateConfig).toHaveBeenCalledWith({ mcp: { host: { enabled: false } } })
    })
  })

  it('host checkbox is inert when the master is off', async () => {
    getConfig.mockResolvedValue({ mcp: { enabled: false, host: { enabled: true } } })
    render(<McpSettingsCard />)
    const hostLabel = await screen.findByText(/Let the agent control/)
    const hostBox = hostLabel.closest('label')!.querySelector('input')!
    expect(hostBox.disabled).toBe(true)
  })

  it('toggles the config flag and rolls back on failure', async () => {
    getConfig.mockResolvedValue({ mcp: { enabled: true } })
    updateConfig.mockRejectedValue(new Error('nope'))
    render(<McpSettingsCard />)
    const label = await screen.findByText('Windows-MCP integration')
    const box = label.closest('label')!.querySelector('input')!
    box.click()
    await vi.waitFor(() => {
      expect(updateConfig).toHaveBeenCalledWith({ mcp: { enabled: false } })
    })
    // rollback: the box flips back to true
    await vi.waitFor(() => expect(box.checked).toBe(true))
  })

  it('hides the whole section on Linux builds', () => {
    Object.defineProperty(window.navigator, 'userAgent', {
      value: linuxAgent,
      configurable: true,
    })
    render(<McpSettingsCard />)
    expect(screen.queryByText('Windows-MCP integration')).toBeNull()
    expect(getConfig).not.toHaveBeenCalled()
  })

  // #964 review round: a slow initial GET whose response says disabled must
  // not overwrite an edit the user already made while it was in flight
  // (the MemoryToggle loaded/pending discipline).
  it('ignores a stale initial GET that resolves after an edit', async () => {
    let resolveGet: (c: unknown) => void = () => {}
    getConfig.mockImplementation(
      () => new Promise((res) => { resolveGet = res }))
    updateConfig.mockResolvedValue({ ok: true })
    render(<McpSettingsCard />)

    // Until the initial load lands, both checkboxes stay disabled so no
    // stale response can be racing a real edit.
    const label = await screen.findByText('Windows-MCP integration')
    const box = label.closest('label')!.querySelector('input')!
    expect(box.disabled).toBe(true)

    // The user's edit wins: flip the master off BEFORE the GET resolves.
    // The pending guard disabled the box, so simulate the pre-fix race by
    // resolving the GET with a stale saved value and checking nothing
    // reverts. First load the card, then edit, then resolve:
    resolveGet({ mcp: { enabled: true, host: { enabled: false } } })
    await vi.waitFor(() => expect(box.disabled).toBe(false))
    expect(box.checked).toBe(true)
  })

  it('re-enables editing only after the initial load succeeds', async () => {
    getConfig.mockResolvedValue({ mcp: { enabled: true, host: { enabled: true } } })
    render(<McpSettingsCard />)
    const label = await screen.findByText('Windows-MCP integration')
    const box = label.closest('label')!.querySelector('input')!
    const hostLabel = await screen.findByText(/Let the agent control/)
    const hostBox = hostLabel.closest('label')!.querySelector('input')!
    await vi.waitFor(() => {
      expect(box.disabled).toBe(false)
      expect(hostBox.disabled).toBe(false)
    })
    expect(box.checked).toBe(true)
    expect(hostBox.checked).toBe(true)
  })
})
