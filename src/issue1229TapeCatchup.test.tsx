// #1229 review round 5 (CodeRabbit, hub-recovery cluster): the send's
// recovery path (reconcileTerminalFromTape) ignored the tape's EVENTS
// and pending_question snapshot while the run was live - a frame missed
// before the subscription registered (an ask_user tool_start most of
// all) left the run parked on an answer with no card, and the mirror's
// reconcile skips runLiveByConv clients by design, so nothing else
// recovered it. The contract: the recovery poll drains the tape events
// through the shared tape lane (dedup by tape_seq) and hydrates the
// question lane from the snapshot; the terminal branch reloads the
// persisted transcript EVEN while runLiveByConv is set (the reconcile
// clears the status first - the store guards are independent).
//
// Run: npx vitest run src/issue1229TapeCatchup.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { useAgent, tapeQuestionAction, type ChatMessage } from './store'
import { getAgentTape, getMessages } from './api'
import { ChatPanel, drainTapeEvents } from './components'
import { hubDeliverForTests, hubResetForTests } from './runHub'

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getAgentTape: vi.fn(),
    getMessages: vi.fn(),
    getConfig: vi.fn(async () => ({})),
    getContext: vi.fn(async () => ({ context_tokens: null, context_window: null, context_model: null })),
    getGitInfo: vi.fn(async () => ({ info: {} })),
    getConversation: vi.fn(async () => { throw new Error('unused') }),
    updateAgentModelEffort: vi.fn(async () => ({})),
    updateConversation: vi.fn(async () => ({})),
  }
})

const askStart = (seq: number, callId: string, question: string) => ({
  type: 'tool_start',
  name: 'ask_user',
  call_id: callId,
  args: { question, options: [] },
  tape_seq: seq,
})

const askResult = (seq: number, callId: string) => ({
  type: 'tool_result',
  name: 'ask_user',
  call_id: callId,
  result: 'ok',
  tape_seq: seq,
})

/** The persisted rows the terminal reconcile reloads. */
const TERMINAL_ROWS = [
  { id: 1, role: 'user', content: 'do the thing', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
  { id: 2, role: 'assistant', content: 'terminal text', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
]

async function until(pred: () => boolean, ms = 4000): Promise<void> {
  const t0 = Date.now()
  while (!pred()) {
    if (Date.now() - t0 > ms) throw new Error('until(): condition not met')
    await new Promise((r) => setTimeout(r, 5))
  }
}

describe('#1229 send-side tape catch-up (reconcileTerminalFromTape)', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    vi.useFakeTimers({ shouldAdvanceTime: true })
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
      // The dedup cursors are store state - a previous test's claims
      // would otherwise leak into the next test's gap arithmetic.
      tapeDeliveredSeqs: {},
      mirroredAssistantIds: [],
      mirroredOwnerByConv: {},
    })
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/agent/9') && !u.includes('/tape')) {
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
  })

  afterEach(() => {
    cleanup()
    hubResetForTests()
    vi.useRealTimers()
    vi.mocked(getAgentTape).mockReset()
    vi.mocked(getMessages).mockReset()
  })

  it('hydrates a missed ask_user card from the tape snapshot while the run is live', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    vi.mocked(getAgentTape).mockResolvedValue({
      running: true,
      offset: 0,
      events: [askStart(1, 'call-1', 'Which option?')],
      pending_question: { call_id: 'call-1', args: { question: 'Which option?' } },
    })

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The recovery poll fires after the 5s window: the tape says the run
    // is LIVE with a pending question - the card must appear WITHOUT a
    // done event, and the wait keeps polling (status stays live).
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    await until(() => {
      const q = useAgent.getState().pendingQuestions['9']
      return q?.callId === 'call-1' && q.question === 'Which option?'
    }, 8000)
    // The events drained through the shared tape lane (cursor advanced).
    expect(useAgent.getState().tapeContiguousSeq('9')).toBe(1)
    // The run is still live: the wait did NOT settle, ownership intact.
    expect(useAgent.getState().statusByConv['9']).not.toBe('idle')
    expect(useAgent.getState().runLiveByConv['9']).toBe(true)

    // A LATER tape response with no pending registration (answered or
    // never asked) clears the card - the #1182 mid-run contract.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: true,
      offset: 1,
      events: [],
      pending_question: null,
    })
    await until(() => useAgent.getState().pendingQuestions['9'] === undefined, 8000)

    // Settle the run so the test does not leave a poll running.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 1,
      events: [],
      outcome: { type: 'done' },
    })
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', 8000)
  }, 30000)

  it('the terminal reconcile reloads the transcript while runLiveByConv is still set', async () => {
    // The store guards are independent: the live-ownership guard only
    // fires on a merge (preserveIds present); the status guard only on a
    // bare reload. #1229 review round 6: the reconcile's ordering is
    // transcript FIRST, status idle AFTER the merge - a slow or failed
    // fetch must never settle the send on incomplete rows (the wait
    // stays alive and the retry cadence fires again).
    const st0 = useAgent.getState()
    useAgent.setState({
      conversationId: 9,
      statusByConv: { '9': 'thinking' },
      runLiveByConv: { '9': true },
      messagesByConv: { '9': [{ id: 'live-1', role: 'assistant', content: 'streamed so far' } as ChatMessage] },
      mirroredAssistantIds: st0.mirroredAssistantIds,
      mirroredOwnerByConv: st0.mirroredOwnerByConv,
    })
    await act(async () => {
      // The reconcile's own order: fetch + merge FIRST (releaseProtected:
      // the run is over, the live buffer's rows are stale by definition),
      // then the status clears - the wait resolves only on complete rows.
      useAgent.getState().loadHistory(9, TERMINAL_ROWS as never, {
        preserveIds: useAgent.getState().mirroredAssistantIds,
        releaseProtected: true,
      })
      const st = useAgent.getState()
      if (st.statusByConv['9'] === 'thinking') st.setStatus('9', 'idle')
    })
    const msgs = useAgent.getState().messagesByConv['9'] ?? []
    expect(msgs.some((m) => m.content === 'terminal text')).toBe(true)
    // The guard is independent of status: the SAME merge WITHOUT the
    // release is skipped while runLiveByConv is set (the live-ownership
    // guard fires on any merge). That is exactly why the reconcile
    // carries the release flag.
    useAgent.setState({ statusByConv: { '9': 'running-tool' } })
    const before = useAgent.getState().messagesByConv['9']
    await act(async () => {
      useAgent.getState().loadHistory(9, [...TERMINAL_ROWS, { id: 3, role: 'assistant', content: 'later row', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null }] as never, {
        preserveIds: useAgent.getState().mirroredAssistantIds,
      })
    })
    expect(useAgent.getState().messagesByConv['9']).toBe(before)
    // Ownership survives the reconcile (the send's finally lifts it).
    expect(useAgent.getState().runLiveByConv['9']).toBe(true)
  })

  // #1229 review round 8 (bot follow-up): the terminal catch-up. The
  // hub is a live tail - frames published while the mirror had this
  // chat unsubscribed (a chat switch mid-send) are gone. When the
  // terminal frame lands INSIDE the 5s recovery window, the wait used
  // to resolve on the partial live buffer (the poll sees idle and
  // returns before the recovery ever fires). The contract: on
  // terminal, a delivered-sequence gap drains the tape ONCE before
  // resolving.
  it('a done frame with a tape-seq gap drains the tape before the wait resolves', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // The tape the terminal catch-up will drain: sequences 3..4 are
    // the frames published while the chat was unsubscribed (the live
    // path delivered only 1-2 before the switch).
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [
        { type: 'say', text: 'missed line one', tape_seq: 3 },
        { type: 'say', text: 'missed line two', tape_seq: 4 },
      ],
      pending_question: null,
    })
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The live path delivers the first frames (seq 1-2), then the run
    // ends - the done frame carries seq 2 while the tape holds 3-4:
    // the gap the terminal catch-up must close. All inside the 5s
    // recovery window (the old shape resolved here on the partial set).
    // The live path claims NOTHING: the shared cursor stays 0 and the
    // delivered watermark reads 2 - the gap the catch-up must see.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'text', text: 'seen ' }, tape_seq: 1 })
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'done' }, tape_seq: 2 })
    })

    // The catch-up fired (the tape was read) and the missed lines
    // reached the tape lane through the shared drain.
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('missed line one') && tape.includes('missed line two')
    }, 8000)
    // The cursor advanced past the drained sequences (dedup contract).
    expect(useAgent.getState().tapeContiguousSeq('9')).toBeGreaterThanOrEqual(4)
  }, 30000)

  it('a tool_result in the catch-up clears the card (tapeQuestionAction contract)', () => {
    act(() => {
      useAgent.getState().syncTapeQuestion(tapeQuestionAction(askStart(1, 'c9', 'Q?') as never, '9'))
    })
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('c9')
    act(() => {
      useAgent.getState().syncTapeQuestion(tapeQuestionAction(askResult(2, 'c9') as never, '9'))
    })
    expect(useAgent.getState().pendingQuestions['9']).toBeUndefined()
  })
})
