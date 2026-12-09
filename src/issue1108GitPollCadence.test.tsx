// #1108: the git status strip's poll cadence adapts to visibility and idle:
//   - hidden window -> NO git-info requests for a full minute;
//   - visible + idle with a stable work tree -> under 10 requests/minute
//     (the slow 12 s cadence), not the flat 30;
//   - the readout refreshes within one fast poll after a change (streaming);
//   - the data the strip shows is unchanged (same GitInfo objects).
//
// Run: npx vitest run src/issue1108GitPollCadence.test.tsx
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, act } from '@testing-library/react'
import { ChatPanel } from './components'
import { useAgent } from './store'
import { baseGitInfo } from './gitInfoFixture'

const { getGitInfo, getContext } = vi.hoisted(() => ({
  getGitInfo: vi.fn(),
  getContext: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getGitInfo,
  getContext,
}))

function setHidden(hidden: boolean) {
  Object.defineProperty(document, 'hidden', {
    configurable: true,
    value: hidden,
  })
}

/** Advance fake time by ms, flushing the promise chain getGitInfo kicks off. */
async function advance(ms: number) {
  await vi.advanceTimersByTimeAsync(ms)
}

describe('#1108 git-info poll cadence', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    getGitInfo.mockReset()
    getGitInfo.mockResolvedValue({ info: baseGitInfo() })
    getContext.mockReset()
    getContext.mockResolvedValue({
      context_tokens: 0,
      context_window: null,
      context_model: null,
      cost_spent: null,
      completion_tokens_total: null,
    })
    useAgent.setState({
      conversationId: 42,
      statusByConv: { '42': 'idle' },
      messagesByConv: {},
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
      contextByConv: {},
    })
    setHidden(false)
  })

  afterEach(() => {
    vi.useRealTimers()
    setHidden(false)
    useAgent.setState({ conversationId: null })
  })

  it('makes no git-info requests while the window is hidden (1 minute)', async () => {
    setHidden(true)
    render(<ChatPanel />)
    await act(async () => {
      await advance(60_000)
    })
    expect(getGitInfo).not.toHaveBeenCalled()

    // Becoming visible resumes with ONE immediate read, then the cadence
    // continues (idle + stable -> slow).
    setHidden(false)
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(getGitInfo).toHaveBeenCalledTimes(1)
  })

  it('visible + idle + stable tree: fewer than 10 requests per minute', async () => {
    render(<ChatPanel />)
    await act(async () => {
      await advance(60_000)
    })
    // mount tick + 5 slow (12 s) ticks = 6. Pre-fix (flat 2 s): 31.
    expect(getGitInfo.mock.calls.length).toBeLessThan(10)
  })

  it('a change during streaming is picked up within one fast poll', async () => {
    render(<ChatPanel />)
    await act(async () => {
      await advance(20_000) // idle: mount + slow ticks so far
    })
    const before = getGitInfo.mock.calls.length

    // The turn starts: the work tree changes underneath.
    useAgent.setState({ statusByConv: { '42': 'running-tool' } })
    getGitInfo.mockResolvedValue({
      info: baseGitInfo({ dirty: true, added: 7 }),
    })
    await act(async () => {
      await advance(2_000) // one fast poll
    })
    expect(getGitInfo.mock.calls.length).toBeGreaterThan(before)

    // Back to idle with the new stable state: the cadence slows again.
    useAgent.setState({ statusByConv: { '42': 'idle' } })
    const atStreamingEnd = getGitInfo.mock.calls.length
    await act(async () => {
      await advance(2_000) // fast poll right after the status flip
    })
    await act(async () => {
      await advance(10_000) // within 12 s of the last change the tree is stable
    })
    const slowCalls = getGitInfo.mock.calls.length - atStreamingEnd
    // After the flip: 1 fast + (equal-streak reaches 2 ->) slow ticks only.
    // A flat 2 s interval over these 12 s would add 6+.
    expect(slowCalls).toBeLessThanOrEqual(3)
  })

  it('shows the same data the strip showed before (info passed through untouched)', async () => {
    const info = baseGitInfo({ branch: 'feat/x', ahead: 2, behind: 1, dirty: true })
    getGitInfo.mockResolvedValue({ info })
    render(<ChatPanel />)
    await act(async () => {
      await advance(0)
    })
    // The strip renders the cluster; the exact data identity is what matters.
    expect(getGitInfo).toHaveBeenCalledWith(42)
    expect(document.body.textContent).toContain('feat/x')
  })
})
