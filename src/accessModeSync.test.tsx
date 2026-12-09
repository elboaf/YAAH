// #1101 review round 2 (CodeRabbit, thread on backend/main.py): the 60 s
// slow interval left the chip showing the OLD mode for up to a minute
// while the tool gate already used the new one. The fix has two halves:
//   - frontend: AccessModeSync re-reads /api/config every 2 s (the review's
//     regression shape: a phone saves `full` while the desktop stays
//     focused and idle), and the tape poll carries the shown mode as the
//     backend's ack + applies a pendingMode from the response;
//   - backend: the tool gate holds a mode change until every connected
//     client's poll acked it (or the hold lapsed) - covered in
//     backend/tests/test_issue_1101_mode_sync_gate.py.
// Run: npx vitest run src/accessModeSync.test.tsx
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

  it('a phone save while the desktop stays focused propagates within 2 s (round-2 regression)', async () => {
    // The review's shape: the desktop never loses focus, no visibility
    // event fires - only the interval can carry the change. Before round
    // 2 the slowest path was 60 s; the fix re-reads every 2 s.
    vi.useFakeTimers()
    getConfig.mockResolvedValue(configWith('ask'))
    render(<AccessModeSync />)
    await act(async () => {})
    expect(useAgent.getState().accessMode).toBe('ask')

    // The paired phone saves `full` while this window stays focused.
    getConfig.mockResolvedValue(configWith('full'))
    await act(async () => {
      vi.advanceTimersByTime(2_000)
    })
    expect(useAgent.getState().accessMode).toBe('full')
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
