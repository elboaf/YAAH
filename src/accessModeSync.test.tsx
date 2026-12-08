// #1101 (ADR-0033): the access-mode chip must track backend truth across
// machines. The yaah-access-mode-changed event is window-local, so a save
// from a paired LAN browser never reaches other clients' windows. The fix:
// AccessModeSync also re-reads /api/config on visibility/focus changes and
// on a 60s interval, so a phone-side mode change propagates to the desktop
// chip instead of the chip lying while the tool gate already uses the new
// mode. Run: npx vitest run src/accessModeSync.test.tsx
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render } from '@testing-library/react'

const { getConfig } = vi.hoisted(() => ({ getConfig: vi.fn() }))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return { ...actual, getConfig }
})

import { AccessModeSync } from './App'
import { useAgent } from './store'

afterEach(() => {
  cleanup()
  useAgent.setState({ accessMode: 'ask' })
  vi.restoreAllMocks()
  vi.useRealTimers()
})

const configWith = (access_mode: string) => ({ access_mode })

describe('AccessModeSync cross-machine propagation (#1101)', () => {
  it('loads the persisted mode into the store on mount', async () => {
    getConfig.mockResolvedValue(configWith('full'))
    render(<AccessModeSync />)
    await act(async () => {})
    expect(useAgent.getState().accessMode).toBe('full')
  })

  it('re-reads config when the window regains focus (a phone saved meanwhile)', async () => {
    getConfig.mockResolvedValue(configWith('ask'))
    render(<AccessModeSync />)
    await act(async () => {})
    expect(useAgent.getState().accessMode).toBe('ask')

    // The paired phone saved `full`; this window's next focus re-reads.
    getConfig.mockResolvedValue(configWith('full'))
    useAgent.setState({ accessMode: 'ask' })
    await act(async () => {
      window.dispatchEvent(new Event('focus'))
    })
    expect(useAgent.getState().accessMode).toBe('full')
  })

  it('re-reads config on visibilitychange', async () => {
    getConfig.mockResolvedValue(configWith('ask'))
    render(<AccessModeSync />)
    await act(async () => {})

    getConfig.mockResolvedValue(configWith('plan'))
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(useAgent.getState().accessMode).toBe('plan')
  })

  it('re-reads config on the slow interval (a background window with no focus events)', async () => {
    vi.useFakeTimers()
    getConfig.mockResolvedValue(configWith('ask'))
    render(<AccessModeSync />)
    await act(async () => {})

    getConfig.mockResolvedValue(configWith('full'))
    await act(async () => {
      vi.advanceTimersByTime(60_000)
    })
    expect(useAgent.getState().accessMode).toBe('full')
  })

  it('an invalid mode in config never touches the store', async () => {
    getConfig.mockResolvedValue(configWith('yolo'))
    render(<AccessModeSync />)
    await act(async () => {})
    expect(useAgent.getState().accessMode).toBe('ask')
  })
})
