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
    // The REAL event order: the tape carries every event INCLUDING the
    // terminal one - the tape's done frame is what tells a catch-up
    // client the run ended (the tapeResponseIsTerminal contract), and a
    // terminal event's question-clear is the correct lane write. 3-4
    // are the frames published while the chat was unsubscribed.
    // #1229 review round 12 (bot follow-up): the REAL event order the
    // bot demanded - the tape holds the missed events AT OR BELOW the
    // live done frame (the old fixtures parked them above it, which no
    // real run produces: the terminal frame is published last). The
    // live path delivered 1 and 3; the tape carries 2 (missed), 3
    // (delivered live - claimed without re-draining) and the terminal
    // frame at 4.
    vi.mocked(getAgentTape).mockImplementation(async () => ({
      running: false,
      offset: 0,
      events: [
        { type: 'say', text: 'missed line one', tape_seq: 2 },
        { type: 'say', text: 'delivered live line', tape_seq: 3 },
        { type: 'done', tape_seq: 4 },
      ],
      outcome: { type: 'done' },
      pending_question: null,
    }))
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The live path delivers the first frames (seq 1, then 3 - seq 2 is
    // the frame published while the chat was unsubscribed), then the run
    // ends with the done frame at 4: the gap the terminal catch-up must
    // close. All inside the 5s recovery window (the old shape resolved
    // here on the partial set).
    // #1229 review round 10: the frames carry their sequence BESIDE the
    // event (hub.py pops it out of the payload) - the wire shape.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'text', text: 'seen ' }, tape_seq: 1 })
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'thinking', text: 'live considered it' }, tape_seq: 3 })
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'done' }, tape_seq: 4 })
    })

    // The catch-up fired (the tape was read) and the missed line
    // reached the tape lane through the shared drain.
    // The catch-up fired (the tape was read) and the missed lines
    // reached the tape lane through the shared drain.
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('missed line one')
    }, 8000)
    // The cursor advanced past every drained sequence (dedup contract):
    // the live-delivered frames (1, 3) were CLAIMED without re-draining,
    // so the contiguous run covers 1 through the tape's terminal frame.
    expect(useAgent.getState().tapeContiguousSeq('9')).toBeGreaterThanOrEqual(4)
    // The live-delivered thinking event was NOT re-appended by the
    // catch-up drain (claim-only contract), and the missed line landed
    // exactly once.
    const tape = useAgent.getState().tapeByConv['9'] ?? ''
    expect(tape.split('live considered it').length - 1).toBe(1)
    expect(tape.split('missed line one').length - 1).toBe(1)
  }, 30000)

  // #1229 review round 10 (CodeRabbit, terminal-recovery failure): the
  // terminal catch-up resolved the wait even when the reconcile FAILED -
  // the wait released ownership on a possibly-empty transcript with no
  // retry. Contract: an unsettled catch-up on a still-terminal
  // conversation keeps the wait alive and the cadence retries.
  it('a failed terminal catch-up keeps the wait alive and retries', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [
        { type: 'say', text: 'missed line one', tape_seq: 2 },
        { type: 'done', tape_seq: 3 },
      ],
      outcome: { type: 'done' },
      pending_question: null,
    })

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'text', text: 'seen ' }, tape_seq: 1 })
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'done' }, tape_seq: 3 })
    })

    // The first catch-up fires and the TAPE fetch fails: the wait must
    // stay alive - the retry fires on the cadence.
    vi.mocked(getAgentTape).mockRejectedValueOnce(new Error('tape fetch down'))
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)

    // The retry succeeds: the missed line lands and the wait settles.
    // (The drain itself is the pin: the old shape resolved on the
    // failed catch-up and NEVER retried - the line could not appear.)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('missed line one')
    }, 12000)
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', 12000)
    expect(vi.mocked(getAgentTape).mock.calls.length).toBeGreaterThanOrEqual(2)
  }, 30000)

  // #1229 review round 10 (CodeRabbit, duplicate telemetry): the live
  // path delivered a thinking frame but claimed nothing in the shared
  // lane - a later drain re-appended the same chunk to the tape.
  // Contract: a live-delivered sequence is CLAIMED (cursor advances)
  // without re-draining, so the drain skips it.
  it('a live-delivered event is claimed and never re-appended by a drain', async () => {
    const liveThinking = { type: 'thinking', text: 'considering the approach', tape_seq: 1 }
    act(() => {
      // The live path's own write: the delivered frame flows onto the
      // tape (the UI-only append) - this is the copy that exists.
      drainTapeEvents('9', [liveThinking], () => true)
      // The lane's state at send time: the mirror claims delivered
      // sequences as they flow (claimTapeSeq is the only writer of the
      // cursor) - so the cursor already reads 1.
      useAgent.getState().claimTapeSeq('9', 1)
    })
    const afterLive = useAgent.getState().tapeByConv['9'] ?? ''
    expect(afterLive.includes('considering the approach')).toBe(true)
    act(() => {
      // The overlapping drain (live + tape events) sees the sequence
      // already delivered and must skip it - no second chunk.
      drainTapeEvents('9', [{ type: 'say', text: 'fresh line', tape_seq: 2 }, liveThinking], (seq) =>
        useAgent.getState().claimTapeSeq('9', seq),
      )
    })
    const tape = useAgent.getState().tapeByConv['9'] ?? ''
    expect(tape.split('considering the approach').length - 1).toBe(1)
    expect(tape.includes('fresh line')).toBe(true)
    expect(useAgent.getState().tapeContiguousSeq('9')).toBe(2)
  })

  // #1229 review round 10 (CodeRabbit, real event order for resume):
  // the RESUME wait carries the same terminal catch-up - a done frame
  // inside the recovery window with a tape-seq gap must drain the tape
  // (and reload the persisted rows) before the wait resolves.
  it('a resumed turn with a done-frame gap drains the tape before resolving', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')

    // First turn: send, then fail - the banner latches.
    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'error', message: 'stream died mid-turn', fatal: true } })
    })
    await until(() => useAgent.getState().statusByConv['9'] === 'error', 8000)

    // Resume: the REAL resumeTurn path (the button the banner renders).
    const resumeBtn = [...document.querySelectorAll('button')].find(
      (b) => b.textContent?.includes('Resume turn'),
    )
    expect(resumeBtn).toBeDefined()
    vi.mocked(getAgentTape).mockImplementation(async () => ({
      running: false,
      offset: 0,
      events: [
        { type: 'say', text: 'missed resume line', tape_seq: 2 },
        { type: 'done', tape_seq: 3 },
      ],
      outcome: { type: 'done' },
      pending_question: null,
    }))
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)
    // #1229 review round 16 (CodeRabbit minor): the click must land
    // on an ENABLED button - the first send's cleanup (its stalled
    // terminal catch-up, now settleable against the mocks above)
    // clears 'sending'; a disabled click does nothing and the later
    // frames would satisfy the assertions through the ORIGINAL send,
    // never exercising resumeTurn. Re-query INSIDE the predicate:
    // React's re-render replaces the node.
    await until(() => {
      const btn = [...document.querySelectorAll('button')].find(
        (b) => b.textContent?.includes('Resume turn'),
      ) as HTMLButtonElement | undefined
      return btn !== undefined && !btn.disabled
    }, 15000)
    fireEvent.click(resumeBtn as Element)

    // The live path delivers text (seq 1) then the done frame (seq 3)
    // while the tape holds 2: the gap the resume's catch-up must close.
    // (The FIRST turn's error frame above carries no sequence - the
    // watermark only ever advances on stamped frames.)
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'text', text: 'resumed ' }, tape_seq: 1 })
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'done' }, tape_seq: 3 })
    })
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('missed resume line')
    }, 8000)
    // The OVER branch's transcript reload landed: the persisted rows are
    // in the buffer (the terminal rows, not just the live tail).
    await until(() => {
      const msgs = useAgent.getState().messagesByConv['9'] ?? []
      return msgs.some((m) => m.content === 'terminal text')
    }, 8000)
  }, 30000)

  // #1229 review round 12 (bot follow-up, watermark honesty): the
  // watermark claimed every sequence at or below the highest LIVE frame
  // as delivered - a missed frame below the watermark could never be
  // restored (no row path for thinking). The contract: the cursor rides
  // ONLY the contiguous claim lane; a drain with a watermark re-appends
  // a missed event below it.
  it('a missed event below the live watermark is re-appended by a drain, never silently claimed', () => {
    const missedThinking = { type: 'thinking', text: 'the missed thought', tape_seq: 1 }
    const liveThinking = { type: 'thinking', text: 'the delivered thought', tape_seq: 2 }
    act(() => {
      // The live path delivered seq 2 (claimed in the lane) - the
      // watermark reads 2 while seq 1 was never delivered.
      useAgent.getState().claimTapeSeq('9', 2)
    })
    act(() => {
      // The catch-up drain reads the watermark: seq 2 is claim-only
      // (no re-append), seq 1 is BELOW it but NOT delivered - the drain
      // must still append it (the old shape silently claimed it).
      drainTapeEvents('9', [missedThinking, liveThinking], (seq) =>
        useAgent.getState().claimTapeSeq('9', seq),
        true,
        () => 2,
        () => {},
      )
    })
    const tape = useAgent.getState().tapeByConv['9'] ?? ''
    expect(tape.includes('the missed thought')).toBe(true)
    expect(tape.split('the delivered thought').length - 1).toBe(0)
    // The cursor is honest: seq 2 claimed, seq 1 parked ahead - the
    // contiguous run stops at 1 only after the drain claims it... the
    // drain DID claim 1, so the run covers 1-2.
    expect(useAgent.getState().tapeContiguousSeq('9')).toBe(2)
  })

  // #1229 review round 12 (bot follow-up, late live frame): a tape
  // catch-up delivered an event (claimed in the lane); the SAME event's
  // frame lands late from the hub. The send's listener claims the
  // frame's sequence in the shared lane; the lane already holds it and
  // the event writes telemetry - the frame is dropped (no second
  // append). A NON-telemetry event for the same held sequence still
  // applies (the bot's "without losing other live event effects").
  it('a late live frame for a catch-up-claimed event is dropped, other events still apply', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [
        { type: 'thinking', text: 'delivered by catch-up', tape_seq: 1 },
        { type: 'done', tape_seq: 2 },
      ],
      outcome: { type: 'done' },
      pending_question: null,
    })
    // The first getMessages FAILS: the wait stays alive (the cadence
    // retries) while the late frames land through the listener - the
    // send is still in flight, its listener still registered.
    // The first TWO getMessages fail: the wait stays alive (the cadence
    // retries) through the late-frame delivery - the send is still in
    // flight, its listener still registered. The third attempt lands
    // the rows and settles the wait.
    vi.mocked(getMessages)
      .mockRejectedValueOnce(new Error('history fetch down'))
      .mockRejectedValueOnce(new Error('history fetch down'))
      .mockRejectedValueOnce(new Error('history fetch down'))
      .mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // #1229 review round 15 (bot follow-up): the FULL scenario up front
    // - the catch-up delivers the held events and the tape carries
    // every chunk. The held frames are then asserted as the complete
    // contract: the live effect AND the telemetry count (the old shape
    // counted only the thinking text and delivered a DIFFERENT event
    // at the held sequence - the bot's point).
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [
        { type: 'thinking', text: 'delivered by catch-up', tape_seq: 1 },
        {
          type: 'tool_start',
          name: 'bash',
          call_id: 'late-call',
          args: { command: 'echo late' },
          tape_seq: 2,
        },
        { type: 'say', text: 'catch-up briefing', tape_seq: 3 },
        { type: 'done', tape_seq: 4 },
      ],
      outcome: { type: 'done' },
      pending_question: null,
    })

    // The catch-up fires and delivers the events (the lane claims each
    // sequence, every chunk lands on the tape).
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('delivered by catch-up')
    }, 8000)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('bash echo late')
    }, 8000)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('catch-up briefing')
    }, 8000)
    const afterCatchUp = useAgent.getState().tapeByConv['9'] ?? ''
    expect(afterCatchUp.split('delivered by catch-up').length - 1).toBe(1)

    // The SAME events' frames land LATE through the listener (the wire
    // shape: the sequence rides the frame beside the event). The lane
    // holds the sequences and the events write telemetry - the
    // listener suppresses the appends: still exactly ONE copy each.
    await act(async () => {
      hubDeliverForTests({
        type: 'run_event',
        conversation_id: 9,
        event: { type: 'thinking', text: 'delivered by catch-up' },
        tape_seq: 1,
      })
    })
    const tape = useAgent.getState().tapeByConv['9'] ?? ''
    expect(tape.split('delivered by catch-up').length - 1).toBe(1)

    // A held tool_start keeps its live effect: the catch-up already
    // claimed its sequence, so the listener suppresses ONLY the
    // telemetry append (skipTape) - the live tool row still applies
    // (the tape drain does not create it; dropping the whole event
    // would lose the row).
    await act(async () => {
      hubDeliverForTests({
        type: 'run_event',
        conversation_id: 9,
        event: {
          type: 'tool_start',
          name: 'bash',
          call_id: 'late-call',
          args: { command: 'echo late' },
        },
        tape_seq: 2,
      })
    })
    const msgsT = useAgent.getState().messagesByConv['9'] ?? []
    expect(msgsT.some((m: any) => (m.toolCalls ?? []).some((t: any) => t.id === 'late-call'))).toBe(true)
    // The held tool_start's telemetry landed EXACTLY ONCE (the
    // catch-up's append; the listener's skipTape suppressed the twin).
    const tapeT = useAgent.getState().tapeByConv['9'] ?? ''
    expect(tapeT.split('bash echo late').length - 1).toBe(1)

    // The same contract for a held SAY frame: the live effect (the
    // briefing lands on its message for read-aloud) AND the tape count
    // - the chunk is on the tape exactly once, the earlier chunks
    // stayed single.
    await act(async () => {
      hubDeliverForTests({
        type: 'run_event',
        conversation_id: 9,
        event: { type: 'say', text: 'catch-up briefing' },
        tape_seq: 3,
      })
    })
    const sayMsgs = useAgent.getState().messagesByConv['9'] ?? []
    expect(sayMsgs.some((m: any) => m.say === 'catch-up briefing')).toBe(true)
    const tapeS = useAgent.getState().tapeByConv['9'] ?? ''
    expect(tapeS.split('catch-up briefing').length - 1).toBe(1)
    expect(tapeS.split('delivered by catch-up').length - 1).toBe(1)

    // A NON-telemetry event for a held sequence still applies in full:
    // a text frame at the catch-up's claimed sequence (1) lands its
    // row (a text frame can never be telemetry, so the claim's
    // suppression never gates it).
    await act(async () => {
      hubDeliverForTests({
        type: 'run_event',
        conversation_id: 9,
        event: { type: 'text', text: 'late row' },
        tape_seq: 1,
      })
    })
    // The text delta is coalesced behind a rAF buffer (#279) - flush
    // before asserting (the send's own flush runs at run end).
    await act(async () => {
      await new Promise((r) => requestAnimationFrame(() => r(null)))
    })
    const msgs = useAgent.getState().messagesByConv['9'] ?? []
    expect(msgs.some((m) => typeof m.content === 'string' && m.content.includes('late row'))).toBe(true)
  }, 30000)

  // #1229 review round 12 (bot follow-up, the failed history fetch):
  // the OVER branch drains the tape and advances the cursor BEFORE
  // fetching the transcript - a failed getMessages used to leave the
  // next attempt with no visible gap (the watermark said "delivered",
  // the cursor had advanced) and the wait could resolve on rows that
  // never landed. The contract: the catch-up is complete only when the
  // transcript landed AND the lane is whole - a failed fetch keeps the
  // wait alive and the cadence retries.
  it('a failed history fetch keeps the wait alive until the rows land', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    vi.mocked(getAgentTape).mockImplementation(async () => ({
      running: false,
      offset: 0,
      events: [
        { type: 'say', text: 'missed line one', tape_seq: 2 },
        { type: 'done', tape_seq: 3 },
      ],
      outcome: { type: 'done' },
      pending_question: null,
    }))
    // #1229 review round 16 (CodeRabbit minor): the history read is
    // ARMED - the old shape left it unmocked, buildMessages threw,
    // and the reconcile failed silently while the status pin passed
    // (done had already set idle). Recovery completion, not just the
    // terminal status, is the contract.
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)
    // The first getMessages FAILS (the rows never land); the retry
    // succeeds.
    vi.mocked(getMessages)
      .mockRejectedValueOnce(new Error('history fetch down'))
      .mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'text', text: 'seen ' }, tape_seq: 1 })
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'done' }, tape_seq: 3 })
    })

    // The tape drain fired (the missed line is on the tape) but the
    // wait did NOT resolve on the failed fetch: the cadence retried and
    // the rows eventually landed. (The pin: the old shape's first
    // attempt could resolve here with no rows and no retry - the tape
    // drain alone advanced the lane past the gap.)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('missed line one')
    }, 8000)
    await until(() => {
      const msgs = useAgent.getState().messagesByConv['9'] ?? []
      return msgs.some((m) => m.content === 'terminal text')
    }, 12000)
    expect(vi.mocked(getMessages).mock.calls.length).toBeGreaterThanOrEqual(2)
  }, 30000)

  // #1229 review round 12 (bot follow-up, repeated failure): the
  // bounded window must not release ownership while the catch-up keeps
  // failing - the wait stays alive past the 5s mark and settles only
  // when a retry lands.
  it('repeated failed recoveries past the 5s window keep the wait alive', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // Every attempt fails for the FIRST SIX SECONDS (past the 5s
    // recovery window), then succeeds. The wait must NOT resolve while
    // the catch-up keeps failing - ownership stays - and must settle
    // once a retry lands. (The old shape resolved at the 5s mark on a
    // failed catch-up: the pin is the wait's survival past 5s.)
    const start = Date.now()
    let tapeCalls = 0
    vi.mocked(getAgentTape).mockImplementation(async () => {
      tapeCalls += 1
      if (Date.now() - start < 6000) {
        throw new Error('backend unreachable')
      }
      return {
        running: false,
        offset: 0,
        events: [
          { type: 'say', text: 'missed line one', tape_seq: 2 },
          { type: 'done', tape_seq: 3 },
        ],
        outcome: { type: 'done' },
        pending_question: null,
      }
    })
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'text', text: 'seen ' }, tape_seq: 1 })
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'done' }, tape_seq: 3 })
    })

    // Past the 5s recovery window the periodic cadence keeps firing and
    // FAILING - the wait must still be alive (ownership intact, the
    // send has not returned). The retry past 6s lands and settles.
    // #1229 review round 16: failed terminal attempts retry on the 5s
    // cadence, NOT every 100ms tick - by the 5s mark only ~2 attempts
    // can have fired (the old shape racked up ~50). The wait SURVIVES
    // past the 5s mark with failures on the board (ownership intact).
    await until(() => Date.now() - start >= 5000, 15000)
    expect(tapeCalls).toBeLessThanOrEqual(4)
    expect(useAgent.getState().runLiveByConv['9']).toBe(true)
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('missed line one')
    }, 12000)
    await until(() => {
      const msgs = useAgent.getState().messagesByConv['9'] ?? []
      return msgs.some((m) => m.content === 'terminal text')
    }, 12000)
    // Ownership released only after the rows landed.
    await until(() => useAgent.getState().runLiveByConv['9'] !== true, 12000)
  }, 40000)

  // #1229 review round 15 (bot follow-up): the held-frame contract
  // through the RESUME path. resumeTurn's listener is the twin of the
  // send's (same claim + skipTape seam) but had no test over it. The
  // real resume path: the first turn fails (error frame), the banner
  // latches, the user clicks Resume turn - then a held tool_start frame
  // (a tape_seq the catch-up already claimed) must keep its live effect
  // (the tool row) with its telemetry appended exactly once.
  it('a held tool_start through resume keeps its row with single telemetry', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // The first turn fails mid-run: the error event latches the banner.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [],
      outcome: { type: 'done' },
      pending_question: null,
    })
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)
    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })
    await act(async () => {
      hubDeliverForTests({
        type: 'run_event',
        conversation_id: 9,
        event: { type: 'text', text: 'partial work before the failure' },
        tape_seq: 1,
      })
    })
    await act(async () => {
      hubDeliverForTests({
        type: 'run_event',
        conversation_id: 9,
        event: { type: 'error', message: 'stream died', fatal: true },
        tape_seq: 2,
      })
    })
    await until(() => useAgent.getState().statusByConv['9'] === 'error', 8000)
    await until(() => document.body.textContent?.includes('The turn failed mid-stream') ?? false, 8000)
    // #1203: the error event is a HUB event - the send's wait is still
    // in flight (the cadence holds it open) and `sending` is still set,
    // so the banner's button stays disabled until the send's finally
    // lands. Wait for the enable (the real user clicks after it).
    await until(() => {
      const b = [...document.querySelectorAll('button')].find((x) => x.textContent?.includes('Resume turn'))
      return Boolean(b && !(b as HTMLButtonElement).disabled)
    }, 8000)

    // The resume: the REAL resumeTurn path (the banner's button).
    const resumeBtn = [...document.querySelectorAll('button')].find(
      (b) => b.textContent?.includes('Resume turn'),
    )
    expect(resumeBtn).toBeDefined()

    // The resumed turn's tape: LIVE (the run keeps going) - the
    // catch-up claims the held tool_start's sequence (2) and its chunk
    // lands on the tape exactly once, while the wait stays open.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: true,
      offset: 0,
      events: [
        {
          type: 'tool_start',
          name: 'bash',
          call_id: 'resume-held-call',
          args: { command: 'echo resumed' },
          tape_seq: 2,
        },
        { type: 'say', text: 'resumed briefing', tape_seq: 3 },
      ],
      outcome: null,
      pending_question: null,
    })
    // The first turn's frames claimed their sequences in the shared
    // lane and left their chunks on the tape - the resumed turn's tape
    // starts clean (a fresh run's sequences start at 1).
    useAgent.setState({ tapeDeliveredSeqs: {}, tapeByConv: {} })
    fireEvent.click(resumeBtn as Element)
    // The catch-up fires and claims the held sequences (the chunks land
    // on the tape) - a LIVE run's catch-up rides the 5s recovery
    // window's cadence, so the wait outlasts it.
    await until(() => {
      const tape = useAgent.getState().tapeByConv['9'] ?? ''
      return tape.includes('bash echo resumed') && tape.includes('resumed briefing')
    }, 12000)
    // The resume is still IN FLIGHT (the tape says the run is live, the
    // wait keeps polling): the listener is registered. The frames land
    // LATE through it: the lane holds the sequences and the events
    // write telemetry - skipTape suppresses the appends, the live
    // effects (the tool row, the briefing on its message) still apply.
    expect(useAgent.getState().statusByConv['9']).toBe('thinking')
    expect(useAgent.getState().runLiveByConv['9']).toBe(true)
    await act(async () => {
      hubDeliverForTests({
        type: 'run_event',
        conversation_id: 9,
        event: {
          type: 'tool_start',
          name: 'bash',
          call_id: 'resume-held-call',
          args: { command: 'echo resumed' },
        },
        tape_seq: 2,
      })
      hubDeliverForTests({
        type: 'run_event',
        conversation_id: 9,
        event: { type: 'say', text: 'resumed briefing' },
        tape_seq: 3,
      })
    })
    const msgs = useAgent.getState().messagesByConv['9'] ?? []
    expect(msgs.some((m: any) => (m.toolCalls ?? []).some((t: any) => t.id === 'resume-held-call'))).toBe(true)
    expect(msgs.some((m: any) => m.say === 'resumed briefing')).toBe(true)
    const tape = useAgent.getState().tapeByConv['9'] ?? ''
    expect(tape.split('bash echo resumed').length - 1).toBe(1)
    expect(tape.split('resumed briefing').length - 1).toBe(1)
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

  // #1229 review round 16 (CodeRabbit, components.tsx:10738): the custody
  // record SURVIVES the run's retirement, so the SETTLED reconcile also
  // recovers a handoff frame the hub dropped - the old shape read
  // handoff_items only while the tape reported a live run, and a ws-only
  // drop across the terminal frames lost the batch forever. Installed
  // EXACTLY ONCE: the accept is batch-matched and deduped, so a later
  // snapshot that still carries the same batch must not re-fire it.
  it('recovers a drained handoff from the SETTLED snapshot exactly once', async () => {
    const fetchMock = vi.spyOn(window, 'fetch')
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [{ type: 'done', tape_seq: 2 } as never],
      outcome: { type: 'done' },
      handoff_items: [{ id: 11, text: 'survivor follow up' }],
    } as never)
    // The settle path reloads the persisted transcript BEFORE the
    // custody install - an unmocked history read throws and the
    // reconcile never reaches the handoff lane.
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The settle path reloads history, then installs the custody batch
    // exactly once and POSTs the batch-matched accept.
    await until(() => {
      const msgs = useAgent.getState().messagesByConv['9'] ?? []
      return msgs.some((m) => m.content === 'terminal text')
    }, 8000)
    await until(() => {
      const calls = fetchMock.mock.calls.filter((c) => String(c[0]).includes('handoff-accept-batch'))
      return calls.length >= 1
    }, 8000)
    // The drain fired the follow-up turn (a second turn POST) and the run
    // settled again. Every settled reconcile re-reads the same snapshot -
    // the batch accept must still have fired EXACTLY once.
    await until(() => {
      const turnPosts = fetchMock.mock.calls.filter((c) => {
        const u = String(c[0])
        return u.endsWith('/api/agent/9')
      })
      return turnPosts.length >= 2
    }, 8000)
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', 8000)
    await new Promise((r) => setTimeout(r, 150))
    expect(fetchMock.mock.calls.filter((c) => String(c[0]).includes('handoff-accept-batch')).length).toBe(1)
  }, 30000)


  // #1229 review round 16 (CodeRabbit, main.py:1775 + components.tsx:10726):
  // an approval gate missed during a hub gap hydrates from the snapshot's
  // pending_gate - the old shape restored only ask_user cards, so the run
  // parked in run_gate with no card to answer. The card retires with the
  // run's terminal reconcile (the decision frame drains through the same
  // lane; the settle-time retire is the backstop).
  it('hydrates a missed approval gate from the tape snapshot and retires it at the settle', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    vi.mocked(getAgentTape).mockResolvedValue({
      running: true,
      offset: 0,
      events: [
        { type: 'approval_request', name: 'bash', call_id: 'gate-1', args: { command: 'deploy.sh' }, tape_seq: 1 },
      ],
      pending_question: null,
      pending_gate: { call_id: 'gate-1', kind: 'approval', tool: 'bash', args: { command: 'deploy.sh' } },
    } as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The recovery poll hydrates the approval card WITHOUT a done event -
    // the drained approval_request installs through the same gate lane,
    // and the store's call-id guard keeps ONE seat.
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    await until(() => {
      const a = useAgent.getState().pendingApprovals['9']
      return a?.callId === 'gate-1' && a.tool === 'bash'
    }, 8000)
    expect(useAgent.getState().statusByConv['9']).not.toBe('idle')

    // The run settles: the decision + done drain through the lane, and
    // the settled reconcile retires any gate card the read can prove
    // over. No card may survive the run.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 1,
      events: [
        { type: 'approval_decision', name: 'bash', call_id: 'gate-1', approved: true, tape_seq: 2 },
        { type: 'done', tape_seq: 3 },
      ],
      outcome: { type: 'done' },
      pending_question: null,
      pending_gate: null,
    } as never)
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', 8000)
    await until(() => useAgent.getState().pendingApprovals['9'] === undefined, 8000)
    expect(useAgent.getState().pendingApprovals['9']).toBeUndefined()
  }, 30000)


  // #1229 review round 16 (CodeRabbit, components.tsx:10765): a fatal
  // error frame missed live must still restore the stored error AND the
  // Resume action after the history merge - matching handleRunEvent's
  // live error branch. The old shape reloaded rows and settled idle.
  it('restores the error and Resume action from the tape outcome', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [{ type: 'error', message: 'provider exploded mid-run', fatal: true, tape_seq: 1 } as never],
      outcome: { type: 'error', message: 'provider exploded mid-run' },
    } as never)
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    await until(() => {
      const msgs = useAgent.getState().messagesByConv['9'] ?? []
      return msgs.some((m) => m.content === 'terminal text')
    }, 8000)
    // The stored error is restored (the strip) and the status reads
    // error (the Resume banner derives from it).
    await until(() => useAgent.getState().errorByConv['9'] === 'provider exploded mid-run', 8000)
    expect(useAgent.getState().statusByConv['9']).toBe('error')
  }, 30000)

  // #1229 review round 16 (CodeRabbit, components.tsx:10836): Stop ends a
  // stalled client recovery. The send's AbortController probe releases
  // the wait even when the backend never answers - the send's cleanup
  // runs, and the composer is usable again.
  it('releases a stalled recovery wait when the send is aborted', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // The reconcile's reads hang FOREVER: the terminal catch-up can
    // never settle on its own.
    vi.mocked(getAgentTape).mockImplementation(() => new Promise(() => {}))
    vi.mocked(getMessages).mockImplementation(() => new Promise(() => {}))

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })
    await waitFor(() => {
      const ac = useAgent.getState().abortByConv['9']
      expect(ac).toBeTruthy()
    }, { timeout: 8000 })

    // The user presses Stop (the client half - the same abort the
    // composer's stop button now triggers beside the server cancel).
    await act(async () => {
      useAgent.getState().abortByConv['9']?.abort()
    })
    // The wait released: the send's finally lifted ownership and the
    // status settled.
    await until(() => useAgent.getState().runLiveByConv['9'] !== true, 8000)
    await until(() => {
      const s = useAgent.getState().statusByConv['9']
      return s === 'idle' || s === 'error'
    }, 8000)
  }, 30000)


  // #1245 round 21 (CodeRabbit): the question lane's stale-read guard
  // compares against the REQUEST-START stamp (resReadAt, taken before
  // the tape request went out) - the old post-response Date.now()
  // capture could never see a mid-flight live write as newer, so a
  // stale read cleared the card the hub had just opened. Scenario:
  // the tape fetch is held open (deferred); a LIVE question-lane write
  // lands while the request is in flight; the read then lands wanting
  // to CLEAR (pending_question null). laneAt > resReadAt, so the read
  // is stale and the clear is skipped - the live card survives.
  it('a question written while the tape request is in flight survives a stale clearing read', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // The tape fetch HELD: the send's 5s recovery read parks here and
    // the wait stays alive (a failed/never-settling catch-up keeps it).
    let releaseTape: (v: unknown) => void = () => {}
    vi.mocked(getAgentTape).mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseTape = resolve
        }) as never,
    )

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // Wait until the recovery read has actually gone out (the request
    // STARTED - resReadAt is already behind us).
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)

    // The LIVE write lands while the request is in flight (the hub
    // opened a question the held snapshot cannot know about).
    act(() => {
      useAgent.getState().setPendingQuestion({
        callId: 'live-1',
        question: 'Which option?',
        options: [],
        convKey: '9',
      })
    })
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('live-1')

    // The held read resolves with a snapshot that wants to CLEAR the
    // lane (pending_question null), LIVE. The live write stamped
    // AFTER this request went out: laneAt > resReadAt, the read is
    // stale - both the replace and the clear are skipped.
    await act(async () => {
      releaseTape({
        running: true,
        offset: 0,
        events: [],
        pending_question: null,
        pending_gate: null,
      })
    })
    // The response WAS PROCESSED - not merely delivered: the async
    // consumer resumes in microtasks a sync act would not flush, so
    // the wait is a real processing signal. The run is still live (a
    // processed live-branch read never settles the send); a vacuous
    // read of the pre-processing state would pass even against the old
    // post-response implementation.
    await until(() => useAgent.getState().runLiveByConv['9'] === true, 8000)
    expect(useAgent.getState().runLiveByConv['9']).toBe(true)
    // The card SURVIVED because the read was stale, not because the
    // response never landed.
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('live-1')
    expect(useAgent.getState().statusByConv['9']).not.toBe('idle')

    // Settle the run so the test does not leave the wait ticking: the
    // next read is fresh (the lane write predates its request start).
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 1,
      events: [],
      outcome: { type: 'done' },
    } as never)
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', 8000)
    // Re-check once the run has SETTLED: the terminal retire (#1245,
    // the terminal branch's post-drain question-lane clear) retires the
    // card with the run - the round-21 pin is the MID-FLIGHT survival
    // assertions above (the stale live read never cleared it); at the
    // settle the run is over and no card may survive it.
    expect(useAgent.getState().pendingQuestions['9']).toBeUndefined()
  }, 30000)

  // #1245 round 21 (CodeRabbit): cancellation WINS over the settling
  // guard - a Stop pressed WHILE a settle is in flight releases the
  // wait immediately (the old shape returned on the settling flag and
  // stayed stuck until the in-flight reconcile finally answered).
  // Scenario: the run goes terminal (idle) and the tape read is held
  // open - the terminal branch set `settling = true` and parked in the
  // reconcile. Stop (the send's AbortController) aborts; the next
  // 100ms tick must release the wait NOW: the send's cleanup runs,
  // ownership lifts, status settles, composer usable - even though
  // the held read has still not answered.
  it('Stop during an in-flight settle releases the terminal wait immediately', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // The tape read HELD: the settle branch fires (status idle,
    // settling = true) and parks inside the reconcile forever.
    vi.mocked(getAgentTape).mockImplementation(
      () => new Promise(() => {}),
    )

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The run goes terminal without any tape ever answering: the
    // poll's terminal branch fires the settle attempt (the tape read
    // parks; settling stays true).
    act(() => {
      useAgent.getState().setStatus('9', 'idle')
    })
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    // The settle is genuinely in flight: nothing has settled the send.
    expect(useAgent.getState().runLiveByConv['9']).toBe(true)

    // Stop pressed mid-settle.
    await act(async () => {
      useAgent.getState().abortByConv['9']?.abort()
    })
    // The wait released DESPITE settling being true (the pin: the old
    // shape's `if (settling) return` blocked the cancel check until
    // the held read answered - which never happens).
    await until(() => useAgent.getState().runLiveByConv['9'] !== true, 8000)
    await until(() => {
      const s = useAgent.getState().statusByConv['9']
      return s === 'idle' || s === 'error'
    }, 8000)
  }, 30000)

  // CodeRabbit review of 1dad2906 (FIX B): the stale-read flag is
  // computed BEFORE the catch-up drain - the drain's own question-lane
  // clear (a missed decision event answers the question) stamps the
  // lane AFTER the request started, so the drain's clear must never
  // read as 'live write during the flight' and skip the snapshot's
  // install. Scenario: a LIVE card A is open when the read goes out;
  // the held tape carries A's decision frame (the drain clears the
  // lane) AND B's pending_question snapshot. B must install.
  it('a drain-time lane clear does not make the snapshot stale', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // The tape fetch HELD until the test releases it.
    let releaseTape: (v: unknown) => void = () => {}
    vi.mocked(getAgentTape).mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseTape = resolve
        }) as never,
    )

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // A LIVE card A is open BEFORE the read goes out: installed right
    // after the send, well inside the 5s window - its lane stamp
    // predates resReadAt.
    act(() => {
      useAgent.getState().setPendingQuestion({
        callId: 'live-A',
        question: 'Which option?',
        options: [],
        convKey: '9',
      })
    })
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('live-A')

    // The recovery read has gone out (resReadAt is behind the card).
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    // #1245 (CodeRabbit): advance the clock before releasing the held
    // read - if the drain-time lane clear and resReadAt land in the
    // same millisecond the strict '>' comparison cannot see the
    // regression the test pins.
    vi.advanceTimersByTime(10)

    // The snapshot carries A's DECISION frame (the drain clears the
    // lane) and B's registration. The clear lands during the catch-up
    // - AFTER the request started - and must not count as a mid-flight
    // live write: B installs from the snapshot.
    await act(async () => {
      releaseTape({
        running: true,
        offset: 0,
        events: [askResult(1, 'live-A')],
        pending_question: { call_id: 'snap-B', args: { question: 'Next option?' } },
        pending_gate: null,
      })
    })
    await until(() => useAgent.getState().pendingQuestions['9']?.callId === 'snap-B', 8000)
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('snap-B')
    expect(useAgent.getState().pendingQuestions['9']?.question).toBe('Next option?')

    // Settle the run so the test does not leave the wait ticking.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 2,
      events: [],
      outcome: { type: 'done' },
    } as never)
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', 8000)
  }, 30000)

  // #1245 (CodeRabbit): the terminal branch's question-lane clear must
  // run AFTER the catch-up drain - a missed ask drained while the run is
  // still LIVE installs a card (syncTapeQuestion), the card survives into
  // the terminal read (its tail is empty - the events already drained, so
  // nothing in the drain clears the lane), and the settle's post-drain
  // clear is the only thing that retires it. (A replayed ask INSIDE a
  // terminal read cannot strand a card either: the terminal branch drains
  // only the events AFTER the terminal frame, so that replay never
  // re-syncs.)
  it('the terminal drain cannot strand a replayed ask_user card', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // Each tape read HELD until the test releases it - a QUEUE of
    // resolvers (the pendingMsgReleases shape): read #1 answers the
    // recovery poll's first read while the run is LIVE, read #2 the
    // next read with the terminal snapshot.
    const tapeReleases: Array<(v: unknown) => void> = []
    vi.mocked(getAgentTape).mockImplementation(
      () =>
        new Promise((resolve) => {
          tapeReleases.push(resolve)
        }) as never,
    )

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The live path delivered the done frame FIRST - the send is in the
    // recovery poll with its first tape read still held.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'done' }, tape_seq: 1 })
    })
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)

    // A live question-lane write lands DURING the read's flight (the
    // request-start stamp reads newer than resReadAt), so the read's null
    // pending_question snapshot cannot clear the lane - the drain's own
    // install owns the card (the stale-read contract, components.tsx).
    vi.advanceTimersByTime(10)
    act(() => {
      useAgent.getState().setPendingQuestion({
        callId: 'live-probe',
        question: 'in flight',
        options: [],
        convKey: '9',
      })
    })

    // Read #1 answers while the tape still reports the run LIVE: its
    // drain replays the missed ask frame and syncTapeQuestion INSTALLS
    // the card - the drain-installed pin (no outcome, no terminal).
    await act(async () => {
      tapeReleases.shift()!({
        running: true,
        offset: 0,
        events: [askStart(2, 'missed-ask', 'Which option?')],
        pending_question: null,
        pending_gate: null,
      })
    })
    await until(() => useAgent.getState().pendingQuestions['9']?.callId === 'missed-ask', 8000)

    // Read #2 answers with the TERMINAL snapshot: an EMPTY tail (the
    // events already drained), so nothing the drain syncs clears the
    // lane - the settle's post-drain question-lane clear must retire
    // the card. The poll's cadence fires the second read after 5s.
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)
    vi.advanceTimersByTime(5100)
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 2, 8000)
    await act(async () => {
      tapeReleases.shift()!({
        running: false,
        offset: 0,
        events: [],
        outcome: { type: 'done' },
        pending_question: null,
        pending_gate: null,
      })
    })
    await until(() => useAgent.getState().runLiveByConv['9'] !== true, 8000)

    // The run settled through the terminal branch, and the question lane
    // for the key ends EMPTY: the clear runs AFTER the drain, so the
    // drain-installed card cannot survive the run.
    expect(useAgent.getState().pendingQuestions['9']).toBeUndefined()
  }, 30000)

  // #1245 (CodeRabbit review): the terminal branch's question-lane clear
  // runs AFTER the getConversation/getMessages awaits - a successor run
  // admitted during that window installs its ask_user card by LIVE frame
  // (a DIFFERENT callId), and the conversation-wide clear used to delete
  // it. The clear is identity-scoped to the card the drain left behind
  // (drainedQuestionCallId), so the successor's card survives.
  it("a successor's question survives the terminal reconcile", async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // The single tape read is HELD until the test releases it; the
    // history read is held too (the pendingMsgReleases shape) so the
    // successor's card can be installed INSIDE the reads window.
    let releaseTape: (v: unknown) => void = () => {}
    vi.mocked(getAgentTape).mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseTape = resolve
        }) as never,
    )
    const msgReleases: Array<(v: unknown) => void> = []
    vi.mocked(getMessages).mockImplementation(
      () =>
        new Promise((resolve) => {
          msgReleases.push(resolve)
        }) as never,
    )

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The live path delivered the done frame FIRST - the send is in the
    // recovery poll with its terminal tape read still held.
    await act(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 9, event: { type: 'done' }, tape_seq: 1 })
    })
    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)

    // The terminal snapshot: an EMPTY tail (the drain finds an empty
    // lane - the capture records undefined, matching nothing).
    await act(async () => {
      releaseTape({
        running: false,
        offset: 0,
        events: [],
        outcome: { type: 'done' },
        pending_question: null,
        pending_gate: null,
      })
    })

    // The history reads went out - the successor's ask_user card lands
    // LIVE by conversation while they are in flight (the live-frame
    // equivalent: another client admitted a new run and its card is
    // installed with a DIFFERENT callId).
    await until(() => vi.mocked(getMessages).mock.calls.length >= 1, 8000)
    act(() => {
      useAgent.getState().setPendingQuestion({
        callId: 'successor-1',
        question: 'Next?',
        options: [],
        convKey: '9',
      })
    })

    // Release the reads; the terminal branch settles.
    await act(async () => {
      msgReleases.shift()!(TERMINAL_ROWS)
    })
    await until(() => useAgent.getState().runLiveByConv['9'] !== true, 8000)

    // The successor's card SURVIVES the terminal reconcile: the clear
    // retires only the identity captured at drain time (undefined here -
    // the lane was empty), not the conversation's whole lane. Without
    // the identity scoping the conversation-wide clear deletes this card.
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('successor-1')
  }, 30000)
  // #1316 (recurrence): the park's registration drops INSTANTLY (#1263
  // contract) and the running flag clears in the run's finally - a
  // recovery poll whose read lands in that window carries pq null with
  // running STILL true. The live branch read that null as "answered"
  // and cleared the card the live tool_start had installed: the card
  // popped up and disappeared immediately. The parked stop frame in the
  // snapshot's window is the park's terminal truth - the response no
  // longer reads as non-terminal, and the terminal branch's parked-stop
  // guard keeps the card instead of clearing it.
  // #1320 review (Minor): the history read is mocked BEFORE the release
  // - unmocked, loadHistory threw on the undefined rows, the reconcile's
  // catch returned false and the parked-stop guards never ran (the
  // assertion passed on the drain's install alone). With the read
  // mocked the mid-park read IS a complete terminal reconcile: it
  // settles the run itself, and the card must survive THAT path.
  it('a mid-park snapshot (pq null, still live) keeps the parked card', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    // Read #1 answers the recovery poll's first read mid-park: the
    // registration is already dropped, the durable row is not hydrated
    // on this read, and the running flag has not cleared yet.
    const tapeReleases: Array<(v: unknown) => void> = []
    vi.mocked(getAgentTape).mockImplementation(
      () =>
        new Promise((resolve) => {
          tapeReleases.push(resolve)
        }) as never,
    )
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    await act(async () => {
      tapeReleases.shift()!({
        running: true,
        offset: 0,
        events: [
          askStart(1, 'call-1', 'Which option?'),
          {
            type: 'stopped',
            parked: true,
            reason: 'question parked (conv=9 call=call-1) - run ended mid-question',
            tape_seq: 2,
          },
        ],
        pending_question: null,
        outcome: { type: 'stopped', parked: true, reason: 'question parked (conv=9 call=call-1)' },
      })
    })
    // The drain installed the card from the missed tool_start...
    await until(() => useAgent.getState().pendingQuestions['9']?.callId === 'call-1', 8000)
    // ...and the mid-park read did NOT clear it: the snapshot's parked
    // stop makes the response terminal, so the pq-null live-branch
    // clear never runs. (The bug shape: the clear lands within the same
    // flush as the install - give it room.)
    await new Promise((r) => setTimeout(r, 150))
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('call-1')

    // The mid-park read completes the terminal reconcile: the run
    // settles (idle) and the card SURVIVES the parked-stop guards -
    // a regression that clears parked cards on a successful terminal
    // reconcile fails here.
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', 8000)
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('call-1')
  }, 30000)

  // #1320 review (Minor): the fixture above carries outcome: stopped,
  // which ALONE satisfies tapeResponseIsTerminal - a revert of the
  // parked-stop predicates (tapeOutcomeIsPark / tapeHasParkedStop)
  // would keep it green. This variant strips the outcome: only the
  // parked stopped event in the window classifies the read terminal,
  // so removing the new predicates fails THIS test (the live branch's
  // pq-null clear wipes the card the drain installed).
  it('classifies the parked stop from the events alone (no outcome)', async () => {
    render(<ChatPanel />)
    const { typeIntoComposer } = await import('./composer/testUtils')
    const tapeReleases: Array<(v: unknown) => void> = []
    vi.mocked(getAgentTape).mockImplementation(
      () =>
        new Promise((resolve) => {
          tapeReleases.push(resolve)
        }) as never,
    )
    vi.mocked(getMessages).mockResolvedValue(TERMINAL_ROWS as never)

    const box = document.querySelector('[role="textbox"]') as HTMLElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    await until(() => vi.mocked(getAgentTape).mock.calls.length >= 1, 8000)
    await act(async () => {
      tapeReleases.shift()!({
        running: true,
        offset: 0,
        events: [
          askStart(1, 'call-1', 'Which option?'),
          {
            type: 'stopped',
            parked: true,
            reason: 'question parked (conv=9 call=call-1) - run ended mid-question',
            tape_seq: 2,
          },
        ],
        pending_question: null,
        // NO outcome: the classification must come from the window
        // scan alone (tapeHasParkedStop).
      })
    })
    // The drain installed the card from the missed tool_start...
    await until(() => useAgent.getState().pendingQuestions['9']?.callId === 'call-1', 8000)
    // ...and the events-only park mark kept it: the response reads
    // terminal through tapeHasParkedStop, so the pq-null live-branch
    // clear never runs.
    await new Promise((r) => setTimeout(r, 150))
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('call-1')

    // The reconcile settles the run from the events-only classification.
    await until(() => useAgent.getState().statusByConv['9'] === 'idle', 8000)
    expect(useAgent.getState().pendingQuestions['9']?.callId).toBe('call-1')
  }, 30000)

})

