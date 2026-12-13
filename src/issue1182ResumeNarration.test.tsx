// #1182 review round 13 (CodeRabbit, "resumeTurn ownership" follow-up):
// a RESUMED turn is this client's own local stream. resumeTurn must set
// runLiveByConv BEFORE the status (the narration ownership guard keys on
// it - streaming without local ownership IS the mirrored-run case) and
// clear it in its finally (the feed cleanup). The narration and PTT
// suites set ownership directly; this test exercises the REAL resumeTurn
// path end to end: the first turn fails mid-stream (the error event
// latches the turn-error banner), the user clicks Resume turn, and the
// resumed turn's briefing is narrated; at run end the ownership flag is
// lifted and the narration feed is closed.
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
import { useTts } from './speech'

async function until(pred: () => boolean, ms = 3000): Promise<void> {
  const t0 = Date.now()
  while (!pred()) {
    if (Date.now() - t0 > ms) throw new Error('until(): condition not met')
    await new Promise((r) => setTimeout(r, 4))
  }
}

const FAILED_BRIEFING = 'The first attempt failed.'
const RESUMED_BRIEFING = 'Resumed briefing works.'

/** An NDJSON Response from a scripted event list (the real stream seam
 *  parses it - the seam under test is real, only fetch is mocked). */
function ndjsonResponse(events: Array<Record<string, unknown>>): Response {
  const encoder = new TextEncoder()
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const ev of events) {
        controller.enqueue(encoder.encode(JSON.stringify(ev)))
        controller.enqueue(new Uint8Array([10])) // the newline separator
      }
      controller.close()
    },
  })
  return new Response(stream, { status: 200 })
}

describe('#1182 resumeTurn owns the stream: narration + feed cleanup', () => {
  let fetchMock: ReturnType<typeof vi.spyOn>
  let turnRequests: Array<{ resume: boolean }> = []

  beforeEach(() => {
    vi.restoreAllMocks()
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
      mirroredAssistantIds: [],
      mirroredOwnerByConv: {},
    })
    fetchMock = vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const u = String(input)
      if (u.includes('/api/agent/9')) {
        const body = JSON.parse(String(init?.body ?? '{}'))
        turnRequests.push({ resume: Boolean(body.resume) })
        if (turnRequests.length === 1) {
          // The FIRST turn dies mid-stream: text, then a fatal error.
          // The error event latches the turn-error banner (#39) and the
          // run-end narration effect settles the failed row silently.
          return ndjsonResponse([
            { type: 'text', text: 'Some partial work before the failure.' },
            { type: 'say', text: FAILED_BRIEFING },
            { type: 'error', message: 'stream died mid-turn', fatal: true },
          ])
        }
        // The RESUMED turn completes with its own briefing.
        return ndjsonResponse([
          { type: 'text', text: 'Continuing where it stopped.' },
          { type: 'say', text: RESUMED_BRIEFING },
          { type: 'done' },
        ])
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
  })

  afterEach(() => {
    cleanup()
    useTts.getState().stop()
  })

  it('resumeTurn sets ownership, narrates the resumed briefing, and clears ownership at run end', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')

    // The first turn: send, fail, banner latches.
    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })
    await until(() => turnRequests.length === 1)
    await until(() => useAgent.getState().statusByConv['9'] === 'error')
    // The banner is up; ownership was lifted at the failed run's end.
    await until(() => document.body.textContent?.includes('The turn failed mid-stream') ?? false)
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
    await until(() => turnRequests.length === 2)
    expect(turnRequests[1].resume).toBe(true)
    // The failed run's OWN briefing was spoken by the first run (it is
    // a local run - the narration guard arms on it). Snapshot that count:
    // the resumed turn must not re-speak it (the run-end latch holds).
    const failedCount = synthCalls.filter((t) => t.includes(FAILED_BRIEFING)).length
    expect(failedCount).toBeGreaterThanOrEqual(1)
    await until(() => synthCalls.some((t) => t.includes(RESUMED_BRIEFING)))
    expect(synthCalls.filter((t) => t.includes(FAILED_BRIEFING))).toHaveLength(failedCount)

    // Feed cleanup: the run-end transition closed the narration feed and
    // lifted the ownership flag, exactly like send()'s finally.
    await until(() => useAgent.getState().statusByConv['9'] === 'idle')
    await waitFor(() => {
      if (useAgent.getState().runLiveByConv['9']) {
        throw new Error('resumeTurn did not lift ownership in its finally')
      }
    })
    // No narration is left speaking after the feed closed.
    await new Promise((r) => setTimeout(r, 100))
    expect(useTts.getState().speaking).toBe(false)
  })
})
