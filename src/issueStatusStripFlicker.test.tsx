// Status-strip flicker regression: during a run, EVERY tool call made the
// composer's meta row (context counter, branch selector, local/origin sync
// readout) disappear and reappear, shifting the chat area down and back up.
//
// Root cause: ChatPanel's git-info poll effect lists `streaming` and
// `status` in its dependency array, and its FIRST statement is
// setGitInfo(null). A run flips the status thinking <-> running-tool <->
// idle at every tool-call boundary, so the effect re-runs, the git cluster
// unmounts (GitChipCluster renders null for info === null), and the meta
// row goes blank until the NEXT HTTP round-trip lands — a visible blink
// plus a layout shift of the whole chat area, once per tool call.
//
// The loop: the FIRST git-info fetch resolves (the chip mounts); every
// later fetch stays deferred, mimicking real backend latency. A status
// flip must NOT blank the row — the readout survives with its data.
//
// Run: npx vitest run src/issueStatusStripFlicker.test.tsx

import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen } from '@testing-library/react'

const { getGitInfo, getContext, getConfig, ttsStatus } = vi.hoisted(() => ({
  getGitInfo: vi.fn(),
  getContext: vi.fn(),
  getConfig: vi.fn(),
  ttsStatus: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return { ...actual, getGitInfo, getContext, getConfig, ttsStatus }
})

import { ChatPanel } from './components'
import { useAgent } from './store'
import { useTts } from './speech'
import type { GitInfo } from './api'

const GIT_INFO: GitInfo = {
  branch: 'master',
  upstream: 'origin/master',
  local_hash: 'a2a2e68',
  remote_hash: 'a2a2e68',
  ahead: 0,
  behind: 0,
  added: 0,
  deleted: 0,
  dirty: false,
  untracked: 0,
  changed: 0,
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.useRealTimers()
  useAgent.setState({
    conversationId: null,
    messagesByConv: {},
    statusByConv: {},
    contextByConv: {},
  })
  useTts.setState({ ready: false, enabled: false, speaking: false, error: null })
})

describe('composer meta row stability across run status flips', () => {
  it('a tool-call boundary never blanks the git readout while a fetch is in flight', async () => {
    // First fetch resolves (chip mounts); every later fetch stays deferred
    // until the test releases it — the real app's round-trip latency.
    let release: ((info: { info: GitInfo }) => void) | null = null
    let calls = 0
    getGitInfo.mockImplementation(
      () =>
        new Promise<{ info: GitInfo }>((resolve) => {
          calls += 1
          if (calls === 1) {
            resolve({ info: GIT_INFO })
          } else {
            release = resolve
          }
        }),
    )
    getContext.mockResolvedValue({
      context_tokens: 132400,
      context_window: 200000,
      context_model: 'test-model',
      cost_spent: null,
      completion_tokens_total: null,
    })
    getConfig.mockResolvedValue({ access_mode: 'ask' })
    ttsStatus.mockResolvedValue({ available: false, tts_enabled: false, kokoro: false })

    useAgent.setState({
      conversationId: 7,
      messagesByConv: { '7': [{ id: 'm1', role: 'user', content: 'hi' }] },
      statusByConv: { '7': 'thinking' },
    })

    render(<ChatPanel />)
    // First poll resolves: the git cluster is on screen.
    await act(async () => {})
    expect(screen.getByLabelText('Workspace branch; switch branch')).toBeTruthy()
    expect(screen.queryByText('132.4k')).toBeTruthy()

    // The run keeps going: each tool call flips the status. The effect
    // re-runs and (pre-fix) clears the readout while the refresh fetch is
    // still in flight — the blank frame the user sees between tool calls.
    for (const next of ['running-tool', 'thinking'] as const) {
      await act(async () => {
        useAgent.getState().setStatus('7', next)
      })
      expect(
        screen.getByLabelText('Workspace branch; switch branch'),
        `git chip blanked on status flip -> ${next}`,
      ).toBeTruthy()
      expect(screen.queryByText('132.4k')).toBeTruthy()
    }

    // Release the deferred fetches; the readout stays healthy.
    await act(async () => {
      release?.({ info: GIT_INFO })
    })
    expect(screen.getByLabelText('Workspace branch; switch branch')).toBeTruthy()
  })
})