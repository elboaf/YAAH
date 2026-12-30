// #1456 review round 3: the PTT release-time router drives a REAL
// ChatPanel against a round card with SHARED labels ("Yes" on two rows).
// The router must carry the matched PAIR (question + label) in the
// answer, so the card resolves the row the user meant - a bare-label
// re-find collapsed the shared label to the first matching row.
//
// Run: npx vitest run src/askRoundPttSharedLabel.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, waitFor } from '@testing-library/react'

let submittedBody: string | undefined

vi.mock('./voice', () => ({
  VoiceRecorder: class {
    async start() { /* no mic in the test env */ }
    async stop() { return new Blob(['wav']) }
    metrics() { return { speechStarted: true, silenceMs: 0 } }
  },
}))
vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    transcribeAudio: vi.fn(async () => ({ text: 'Push after commit? \u2014 No', language: 'en' })),
  }
})

import { ChatPanel } from './components'
import { useAgent } from './store'
import { transcribeAudio } from './api'

const ROUND = {
  callId: 'r-ptt',
  question: '',
  options: [],
  round: [
    {
      question: 'Commit directly?',
      options: [{ label: 'Yes' }, { label: 'No' }],
      recommended: 'Yes',
    },
    {
      question: 'Push after commit?',
      options: [{ label: 'Yes' }, { label: 'No' }],
      recommended: 'Yes',
    },
  ],
  convKey: '7',
}

async function until(pred: () => boolean, ms = 3000): Promise<void> {
  const t0 = Date.now()
  while (!pred()) {
    if (Date.now() - t0 > ms) throw new Error('until(): condition not met')
    await new Promise((r) => setTimeout(r, 4))
  }
}

describe('#1456 round 3: PTT routes a shared label to the paired row', () => {
  beforeEach(() => {
    submittedBody = undefined
    vi.mocked(transcribeAudio).mockClear()
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: unknown, init?: RequestInit) => {
        if (String(init?.body ?? '').includes('"call_id"')) submittedBody = String(init?.body)
        // /api/skills must answer {skills: [...]} - the Composer reads it.
        const u = String(url)
        // The Composer and the model pickers read these on mount.
        const body = u.includes('/api/skills')
          ? { skills: [] }
          : u.includes('/api/models')
            ? { providers: {}, active_provider: '', model: '' }
            : u.includes('/api/processes')
              ? { processes: [] }
              : { ok: true }
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }),
    )
    useAgent.setState({
      conversationId: 7,
      statusByConv: { '7': 'thinking' },
      pendingQuestions: { '7': ROUND },
      pendingApprovals: {},
      pendingPlanApprovals: {},
      errorByConv: {},
    })
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    useAgent.setState({ conversationId: null, pendingQuestions: {} })
  })

  it('the release dispatches the matched pair; approving submits row 2 as changed', async () => {
    render(<ChatPanel />)

    // Press, then release: the real window-event handlers (the tauri
    // bridge maps the hotkey onto these), mic + transcriber mocked.
    window.dispatchEvent(new CustomEvent('ptt-press'))
    await until(() => document.title.includes('Recording'))
    window.dispatchEvent(new CustomEvent('ptt-release'))

    // The router matched "Push after commit? \u2014 No" against the prefixed
    // labels and dispatched the PAIR; the card applied it to row 2.
    await waitFor(() => expect(transcribeAudio).toHaveBeenCalled())
    await waitFor(() => expect(document.body.textContent).toContain('picked'))

    // Approve the way the composer's Enter does; the submitted payload
    // must carry row 2's swap, never a collapse onto row 1's "No".
    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: 'r-ptt' } }))
    await waitFor(() => expect(submittedBody).toBeTruthy())
    const payload = JSON.parse(String(JSON.parse(submittedBody!).answer))
    expect(payload).toEqual([
      { question: 'Commit directly?', answer: 'Yes', changed: false },
      { question: 'Push after commit?', answer: 'No', changed: true },
    ])
  })
})