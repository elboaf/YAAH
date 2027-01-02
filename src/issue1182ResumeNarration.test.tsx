// #1182 review round 13 (CodeRabbit, "resumeTurn ownership" follow-up):
// a RESUMED turn is this client's own local stream. resumeTurn must set
// runLiveByConv BEFORE the status (the narration ownership guard keys on
// it - streaming without local ownership IS the mirrored-run case) and
// clear it in its finally (the feed cleanup). The narration and PTT
// suites set ownership directly; this test exercises the REAL resumeTurn
// path end to end: the first turn fails mid-run (the error event
// latches the turn-error banner), the user clicks Resume turn, and the
// resumed turn's briefing is narrated; at run end the ownership flag is
// lifted and the narration feed is closed.
//
// #1203: the turn POST returns immediately; every event arrives on the
// hub WebSocket - the runs are scripted through the hub's test feed.
//
// Run: npx vitest run src/issue1182ResumeNarration.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { render, cleanup, fireEvent, waitFor } from '@testing-library/react'

const synthCalls: string[] = []

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    ttsSynthesize: vi.fn(async (text: string) => {
      synthCalls.push(String(text))
      return new Blob([new ArrayBuffer(8)])
    }),
    ttsStop: vi.fn(async () => {}),
    ttsStatus: vi.fn(async () => ({ available: true, tts_enabled: true })),
    getConfig: vi.fn(async () => ({})),
    getContext: vi.fn(async () => ({ context_tokens: null, context_window: null, context_model: null })),
    getGitInfo: vi.fn(async () => ({ info: {} })),
    getConversation: vi.fn(async () => { throw new Error('unused') }),
    updateAgentModelEffort: vi.fn(async () => ({})),
    updateConversation: vi.fn(async () => ({})),
  }
})

import { ChatPanel } from './components'
import { useAgent } from './store'
import { hubResetForTests, hubDeliverForTests } from './runHub'
import { useTts } from './speech'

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

const FAILED_BRIEFING = 'The first attempt failed.'
const RESUMED_BRIEFING = 'Resumed briefing works.'

/** Deliver one run's hub frames for conversation 9, one macrotask apart
 *  (the send subscribes after the POST resolves; the frames land after). */
const scriptRun = async (events: Array<Record<string, unknown>>) => {
  for (const ev of events) {
    await new Promise((r) => setTimeout(r, 0))
    hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: ev })
  }
}

describe('#1182 resumeTurn owns the stream: narration + feed cleanup', () => {
  let fetchMock: ReturnType<typeof vi.spyOn>
  let turnRequests: Array<{ resume: boolean }> = []

  beforeEach(() => {
    vi.restoreAllMocks()
    hubResetForTests()
    synthCalls.length = 0
    turnRequests = []
    // @ts-expect-error test stub
    globalThis.AudioContext = class {
      state = 'running'
      resume = async () => {}
      destination = {}
      createBufferSource() {
        const src: {
          buffer: null
          onended: (() => void) | null
          connect: () => void
          start: () => void
          stop: () => void
        } = {
          buffer: null,
          onended: null,
          connect: () => {},
          start: () => {},
          stop: () => {},
        }
        // Resolve immediately: chunks "play" instantly.
        queueMicrotask(() => src.onended?.())
        return src
      }
      decodeAudioData = async () => ({}) as AudioBuffer
    }
    useTts.setState({ enabled: true, ready: true, speaking: false, speakingMsgId: null, error: null })
    useAgent.setState({
      conversationId: 9,
      statusByConv: {},
      messagesByConv: { '9': [] },
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
      errorByConv: {},
      runLiveByConv: {},
      tapeByConv: {},
      // #1229 review round 12: the live listener claims each frame's
      // sequence in the shared tape lane - a stale lane would make the
      // gap check fire on this test's unstamped frames.
      tapeDeliveredSeqs: {},
      mirroredAssistantIds: [],
      mirroredOwnerByConv: {},
    })
    fetchMock = vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const u = String(input)
      if (u.includes('/api/agent/9')) {
        // #1203: the turn POST answers immediately; record the resume
        // flag and let the test script the run on the hub feed.
        const body = JSON.parse(String(init?.body ?? '{}'))
        turnRequests.push({ resume: Boolean(body.resume) })
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      if (u.includes('/agents/tape')) {
      // #1229 review round 12: the terminal catch-up polls the tape;
      // an unmocked answer fails the shape check and the reconcile
      // retries forever (the wait never resolves). Answer the settled
      // shape the backend returns for a finished run with nothing
      // retained.
      return new Response(JSON.stringify({
        running: false, offset: 0, events: [], outcome: { type: 'done' },
        pending_question: null, handoff_items: [],
      }), { status: 200, headers: { 'content-type': 'application/json' } })
    }
      if (u.includes('/api/conversations/')) {
        // #1229 review round 12: the terminal catch-up's reconcile
        // reads the persisted rows; answer the empty-row shape.
        return new Response(JSON.stringify([]), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
  })

  afterEach(() => {
    cleanup()
    useTts.getState().stop()
  })

  it('resumeTurn sets ownership, narrates the resumed briefing, and clears ownership at run end', async ({ signal }) => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')

    // The first turn: send, fail, banner latches.
    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })
    await until(() => turnRequests.length === 1, undefined, signal)
    // The FIRST turn dies mid-run: text, then a fatal error. The error
    // event latches the turn-error banner (#39) and the run-end
    // narration effect settles the failed row silently.
    void scriptRun([
      { type: 'text', text: 'Some partial work before the failure.' },
      { type: 'say', text: FAILED_BRIEFING },
      { type: 'error', message: 'stream died mid-turn', fatal: true },
    ])
    await until(() => useAgent.getState().statusByConv['9'] === 'error', undefined, signal)
    // The banner is up; ownership was lifted at the failed run's end.
    await until(() => document.body.textContent?.includes('The turn failed mid-stream') ?? false, undefined, signal)
    await waitFor(() => {
      if (useAgent.getState().runLiveByConv['9']) {
        throw new Error('ownership not lifted after the failed run')
      }
    })

    // Resume: the REAL resumeTurn path (the button the banner renders).
    const resumeBtn = [...document.querySelectorAll('button')].find(
      (b) => b.textContent?.includes('Resume turn'),
    )
    expect(resumeBtn).toBeDefined()
    fireEvent.click(resumeBtn as Element)

    // Ownership is set BEFORE the resumed status: the narration guard
    // (streaming without local ownership IS the mirrored-run case) must
    // NOT suppress the resumed turn's briefing.
    await until(() => turnRequests.length === 2, undefined, signal)
    expect(turnRequests[1].resume).toBe(true)
    // The RESUMED turn completes with its own briefing.
    void scriptRun([
      { type: 'text', text: 'Continuing where it stopped.' },
      { type: 'say', text: RESUMED_BRIEFING },
      { type: 'done' },
    ])
    // The failed run's OWN briefing was spoken by the first run (it is
    // a local run - the narration guard arms on it). Snapshot that count:
    // the resumed turn must not re-speak it (the run-end latch holds).
    const failedCount = synthCalls.filter((t) => t.includes(FAILED_BRIEFING)).length
    expect(failedCount).toBeGreaterThanOrEqual(1)
    await until(() => synthCalls.some((t) => t.includes(RESUMED_BRIEFING)), undefined, signal)
    expect(synthCalls.filter((t) => t.includes(FAILED_BRIEFING))).toHaveLength(failedCount)

    // Feed cleanup: the run-end transition closed the narration feed and
    // lifted the ownership flag, exactly like send()'s finally.
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', undefined, signal)
    await waitFor(() => {
      if (useAgent.getState().runLiveByConv['9']) {
        throw new Error('resumeTurn did not lift ownership in its finally')
      }
    })
    // No narration is left speaking after the feed closed.
    await new Promise((r) => setTimeout(r, 100))
    expect(useTts.getState().speaking).toBe(false)
  }, 130000)
})
