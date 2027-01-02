// #1456 review round 3: the PTT release-time router drives a REAL
// ChatPanel against a round card with SHARED labels ("Yes" on two rows).
// The router must carry the matched PAIR (question + label) in the
// answer, so the card resolves the row the user meant - a bare-label
// re-find collapsed the shared label to the first matching row.
//
// Run: npx vitest run src/askRoundPttSharedLabel.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'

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
import { typeIntoComposer } from './composer/testUtils'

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

async function until(pred: () => boolean, ms = 120000, signal?: AbortSignal): Promise<void> {
  const t0 = Date.now()
  // Vitest marks a timed-out test failed but does NOT stop its body: a
  // stale poll can resume and mutate shared state under the next test.
  // The test signal aborts at the timeout - check it BEFORE pred() and
  // throw, so a poll never outlives its test AND a predicate that turns
  // true after the timeout can never release the poll (the abort check
  // guards every iteration, including the loop-exit one).
  while (true) {
    if (signal?.aborted) throw new Error('until(): test ended (timed out)')
    if (pred()) return
    if (Date.now() - t0 > ms) throw new Error('until(): condition not met')
    await new Promise((r) => setTimeout(r, 4))
  }
}

/** The composer editor root: Lexical renders a contentEditable div
 *  ([role="textbox"]), not a <textarea> - see composer/testUtils.ts. */
function composerBox(): HTMLElement {
  return document.querySelector('[role="textbox"]') as unknown as HTMLElement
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

  it('the release dispatches the matched pair; approving submits row 2 as changed', async ({ signal }) => {
    render(<ChatPanel />)

    // Press, then release: the real window-event handlers (the tauri
    // bridge maps the hotkey onto these), mic + transcriber mocked.
    window.dispatchEvent(new CustomEvent('ptt-press'))
    await until(() => document.title.includes('Recording'), undefined, signal)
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
  }, 130000)

  // #1456 review round 5: the bot asked for a REAL composer-Enter test -
  // not an event dispatched straight at the card, but the composer's own
  // Enter path against a shared bare label. Rows carry NO recommendations
  // (picks start null), so the only way a submission can happen at all is
  // the handshake wrongly approving after an ambiguous dictation.
  it('an ambiguous bare "No" typed in the composer and pressed Enter submits nothing', async () => {
    const SHARED_NO_REC = {
      ...ROUND,
      callId: 'r-ambiguous',
      round: ROUND.round.map(({ recommended: _rec, ...q }) => q),
    }
    useAgent.setState({
      pendingQuestions: { '7': SHARED_NO_REC },
    })

    render(<ChatPanel />)
    await waitFor(() => expect(composerBox()).toBeTruthy())

    // Drive the composer the way a user does: type the bare shared label,
    // then press Enter (the composer's real key handler dispatches
    // yaah-round-dictate and only approves after the card reports applied).
    const box = composerBox()
    await typeIntoComposer(box, 'No')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The card reports the shared label ambiguous: wait past the
    // handshake's approve macrotask, then a settle window - nothing may
    // reach the answer endpoint.
    await waitFor(() =>
      expect(document.body.textContent).toContain('answers more than one question'),
    )
    await new Promise((r) => setTimeout(r, 50))
    expect(submittedBody).toBeUndefined()
    // No pick was staged either: the badge only appears on a swap.
    expect(document.body.textContent).not.toContain('picked')
  })
})