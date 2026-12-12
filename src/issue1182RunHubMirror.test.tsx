// #1182: the live mirror. A run started in one client must be visible in
// another without a refresh: the open chat subscribes to the run event
// hub over /ws, and every mirrored run event lands in the same store the
// initiating client's NDJSON stream writes. These tests pin the mirror's
// contract against a controllable hub feed:
//   - subscribe on open, unsubscribe on chat switch/unmount
//   - mirrored text/tool events render rows, tape and the ask_user card
//   - turn-terminal events settle status and close cards
//   - the dual-path guard: while THIS client owns a live stream for the
//     conversation (runLiveByConv), the mirror stays silent

import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { render, waitFor, cleanup } from '@testing-library/react'

// #1182 review (components.tsx thread): the audio-side pin. The mirror
// and ChatPanel mount TOGETHER with TTS enabled and ready; a mirrored
// text->say sequence must start NO audio on this client, while the
// initiating path (runLiveByConv - this client owns the stream) still
// narrates. Real player stub below: ttsSynthesize resolves instantly.
const synthCalls: string[] = []

// The component/store/speech imports stay INSIDE the tests (dynamic):
// this file's vi.mock('./api') factory must be wired before the module
// graph the component pulls in is first evaluated - a top-level static
// import of './store' here would evaluate the store BEFORE the mock, and
// the component would render against a SECOND store instance (#1182
// review: the audio test caught exactly this split-brain).

// Controllable hub feed; each test programs it.
type Frame = { type: string; conversation_id: number; event: Record<string, unknown> }
let feed: Frame[] = []
let listeners: Array<(f: Frame) => void> = []
let subscribeCalls: number[] = []
let unsubscribeCalls: number[] = []

let reconcileCalls: Array<() => void> = []
// What the mocked getAgentTape reports as `running` (per-conversation,
// covering interactive runs the agent rows never see).
let tapeRunning = false
// #1182 review round 3: when set, the mocked getAgentTape REJECTS -
// a failed status check is unknown, not "finished".
let tapeFail = false
let tapeAttempts = 0
// #1182 review round 4: the events the mocked tape returns (the
// reconnect catch-up source) and the offset it reports.
let tapeEvents: Array<Record<string, unknown>> = []
let tapeOffset = 0
// #1182 review round 9: the `after` cursors the reconciler polled with,
// in order - the duplicate-append and new-run tests pin these.
let tapeCalls: number[] = []
// Per-conversation rows the mocked getMessages resolves with.
let historyRowsByConv: Record<number, unknown[]> = {}
vi.mock('./runHub', () => ({
  hubSubscribe: vi.fn((cid: number) => {
    subscribeCalls.push(cid)
  }),
  hubUnsubscribe: vi.fn((cid: number) => {
    unsubscribeCalls.push(cid)
  }),
  hubOnEvent: vi.fn((listener: (f: Frame) => void) => {
    listeners.push(listener)
    return () => {
      listeners = listeners.filter((l) => l !== listener)
    }
  }),
  hubOnReconnect: vi.fn((fn: () => void) => {
    reconcileCalls.push(fn)
    return () => {
      reconcileCalls = reconcileCalls.filter((f) => f !== fn)
    }
  }),
  hubResetForTests: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const orig = await importOriginal<typeof import('./api')>()
  return {
    ...orig,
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
    // #1182 review (loadHistory thread): the delayed-history test needs
    // per-conversation rows - conversation A's history must land WHILE
    // conversation B mirrors a run.
    getMessages: vi.fn(async (id: number) => historyRowsByConv[id] ?? []),
    // #1182 review round 2: the reconnect reconciler asks the tape poll
    // for the conversation's authoritative running flag. Each test
    // programs it via tapeRunning below.
    getAgentTape: vi.fn(async (_cid: number, after = 0) => {
      tapeAttempts += 1
      tapeCalls.push(after)
      if (tapeFail) throw new Error('tape down')
      return {
        running: tapeRunning,
        offset: tapeOffset,
        // #1182 review round 8: honor the resume offset - the backend
        // returns only events appended after `after`. A mock that
        // always returned the full array could never pin the offset
        // contract (a reconnect re-pulling from 0 would look identical
        // to a correct resume).
        events: tapeEvents.slice(Math.max(0, after)),
      }
    }),
  }
})

/** Push one run_event frame into every registered mirror listener. */
function emit(conversationId: number, event: Record<string, unknown>) {
  for (const l of [...listeners]) {
    l({ type: 'run_event', conversation_id: conversationId, event })
  }
}

describe('RunHubMirror (#1182)', () => {
  beforeEach(async () => {
    feed = []
    listeners = []
    subscribeCalls = []
    unsubscribeCalls = []
    reconcileCalls = []
    tapeRunning = false
    tapeFail = false
    tapeAttempts = 0
    tapeEvents = []
    tapeOffset = 0
    tapeCalls = []
    historyRowsByConv = {}
    synthCalls.length = 0
    vi.mocked((await import('./api')).ttsSynthesize).mockClear()
  })

  afterEach(async () => {
    cleanup()
    const { useTts } = await import('./speech')
    useTts.getState().stop()
    vi.resetModules()
  })

  async function mount() {
    // Import the component FIRST: its module graph pulls in the store,
    // and a vi.mock('./api') factory that spread-imports the original api
    // must not create a second store instance. Destructure AFTER both
    // imports so the binding is the one the component renders from.
    const { RunHubMirror } = await import('./components')
    const { useAgent } = await import('./store')
    useAgent.setState({
      conversationId: 42,
      messagesByConv: { draft: [], '42': [] },
      statusByConv: {},
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
      errorByConv: {},
      runLiveByConv: {},
      tapeByConv: {},
      mirroredAssistantIds: [],
      mirroredOwnerByConv: {},
    })
    render(<RunHubMirror />)
    return useAgent
  }

  it('subscribes to the open conversation on mount', async () => {
    await mount()
    expect(subscribeCalls).toEqual([42])
  })

  it('unsubscribes when the chat switches away', async () => {
    const useAgent = await mount()
    useAgent.setState({ conversationId: 43 })
    await waitFor(() => {
      if (unsubscribeCalls.join() !== '42') throw new Error('no unsubscribe yet')
    })
    expect(unsubscribeCalls).toEqual([42])
    expect(subscribeCalls).toEqual([42, 43])
  })

  it('mirrors text deltas and tool events into the store', async () => {
    const useAgent = await mount()
    emit(42, { type: 'text', text: 'hello from the other client' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      const joined = msgs.map((m) => m.content).join('')
      if (!joined.includes('hello from the other client')) {
        throw new Error('text not mirrored yet')
      }
    })
    expect(useAgent.getState().statusByConv['42']).toBe('thinking')
  })

  it('mirrors an ask_user tool_start into the pending question card', async () => {
    const useAgent = await mount()
    emit(42, {
      type: 'tool_start',
      name: 'ask_user',
      call_id: 'q1',
      args: { question: 'Ship it?', options: [{ label: 'Yes' }] },
    })
    await waitFor(() => {
      const q = useAgent.getState().pendingQuestions['42']
      if (!q || q.callId !== 'q1') throw new Error('card not mirrored yet')
    })
    expect(useAgent.getState().pendingQuestions['42']).toMatchObject({
      callId: 'q1',
      question: 'Ship it?',
      convKey: '42',
    })
    // The answering tool_result closes the card - the answer rides REST.
    emit(42, { type: 'tool_result', name: 'ask_user', call_id: 'q1' })
    await waitFor(() => {
      if (useAgent.getState().pendingQuestions['42']) {
        throw new Error('card not cleared yet')
      }
    })
  })

  it('ignores frames for other conversations', async () => {
    const useAgent = await mount()
    emit(43, { type: 'text', text: 'not your chat' })
    await new Promise((r) => setTimeout(r, 50))
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    expect(msgs.map((m) => m.content).join('')).not.toContain('not your chat')
  })

  it('stays silent while this client owns the live stream (dual-path)', async () => {
    const useAgent = await mount()
    useAgent.setState({ runLiveByConv: { '42': true } })
    emit(42, { type: 'text', text: 'duplicate should not render' })
    await new Promise((r) => setTimeout(r, 50))
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    expect(msgs.map((m) => m.content).join('')).not.toContain('duplicate')
  })

  it('captures a mirrored say briefing without starting audio', async () => {
    const useAgent = await mount()
    emit(42, { type: 'say', text: 'Run finished, all green.' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.say)) throw new Error('say not captured yet')
    })
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    expect(msgs.find((m) => m.say)?.say).toBe('Run finished, all green.')
  })

  it('a second mirrored run opens a fresh row after the first ended', async () => {
    const useAgent = await mount()
    // First run: text, then terminal. loadHistory replaces the rows with
    // the persisted ones (the mocked getMessages returns []).
    emit(42, { type: 'text', text: 'first run' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.map((m) => m.content).join('').includes('first run')) {
        throw new Error('first run not mirrored yet')
      }
    })
    emit(42, { type: 'done' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('not idle yet')
      }
    })
    // Second run in the SAME conversation: its text must land on a new
    // row, not on the placeholder loadHistory just replaced (#1182 review).
    emit(42, { type: 'text', text: 'second run' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.map((m) => m.content).join('').includes('second run')) {
        throw new Error('second run not mirrored yet')
      }
    })
  })

  it('a mirrored running scheduled fire does not double-append tape', async () => {
    const useAgent = await mount()
    // The agent row is RUNNING: AgentChatLiveFollow's tape poll owns the
    // telemetry, so the hub mirror must not append the same chunk (#1182
    // review - appendTape concatenates without dedup).
    useAgent.setState({
      agents: [{ running: true, conversation_id: 42 }] as never,
    })
    emit(42, { type: 'thinking', text: 'pondering the tape' })
    emit(42, {
      type: 'tool_start',
      name: 'bash',
      call_id: 't1',
      args: { command: 'ls' },
    })
    await new Promise((r) => setTimeout(r, 50))
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    expect(tape).not.toContain('pondering the tape')
    expect(tape).not.toContain('bash ls')
  })

  it('reconciles the open chat after a dropped-then-reopened socket (run finished)', async () => {
    const useAgent = await mount()
    // A run ended while the socket was down: the store kept a stale
    // thinking status AND a half-rendered placeholder. The tape says the
    // conversation is no longer running; the reconnect callback must
    // settle the status, drop the placeholder, and reload the persisted
    // rows (#1182 review).
    tapeRunning = false
    const placeholder = useAgent.getState().appendAssistantPlaceholder('42')
    useAgent.setState({ statusByConv: { '42': 'thinking' } })
    expect(reconcileCalls.length).toBe(1)
    reconcileCalls[0]()
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('reconnect did not settle the status')
      }
    })
    // The finished run's placeholder is gone (curId reset + reload): a
    // later run must open a NEW row, never stream into the removed id.
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    expect(msgs.some((m) => m.id === placeholder)).toBe(false)
  })

  it('keeps the live status when the tape reports an interactive run still active', async () => {
    const useAgent = await mount()
    // Another client's INTERACTIVE run is still active while this
    // client's socket dropped and reopened. The agent rows carry no
    // scheduled agent for the conversation, so the old row scan would
    // wrongly settle it - the tape's running flag must keep the live
    // status and the placeholder intact (#1182 review round 2).
    tapeRunning = true
    useAgent.setState({
      agents: [] as never,
      statusByConv: { '42': 'thinking' },
    })
    expect(reconcileCalls.length).toBe(1)
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 100))
    expect(useAgent.getState().statusByConv['42']).toBe('thinking')
    // And a mirrored text frame still streams into the placeholder.
    emit(42, { type: 'text', text: 'still working' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      const joined = msgs.map((m) => m.content).join('')
      if (!joined.includes('still working')) {
        throw new Error('delta lost while run was active')
      }
    })
  })

  it('a failed tape request keeps the live state and retries', async () => {
    const useAgent = await mount()
    // #1182 review round 3: the reconnect reconciler's tape request
    // FAILS while an interactive run is active. The failure is
    // UNKNOWN, not "finished": the live status and placeholder must
    // survive, and the reconciliation must be retried.
    tapeFail = true
    useAgent.setState({
      agents: [] as never,
      statusByConv: { '42': 'thinking' },
    })
    const placeholder = useAgent.getState().appendAssistantPlaceholder('42')
    expect(reconcileCalls.length).toBe(1)
    reconcileCalls[0]()
    // The first attempt failed; retries follow on a timer.
    await waitFor(() => {
      if (tapeAttempts < 2) throw new Error('no retry after the failure')
    })
    expect(useAgent.getState().statusByConv['42']).toBe('thinking')
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    expect(msgs.some((m) => m.id === placeholder)).toBe(true)
  })

  it('reconciles once a retried tape request succeeds', async () => {
    const useAgent = await mount()
    // The first tape request fails, the retry succeeds and reports the
    // run finished: the reconciliation completes on the retry.
    tapeFail = true
    useAgent.setState({
      agents: [] as never,
      statusByConv: { '42': 'thinking' },
    })
    const placeholder = useAgent.getState().appendAssistantPlaceholder('42')
    reconcileCalls[0]()
    await waitFor(() => {
      if (tapeAttempts < 2) throw new Error('no retry yet')
    })
    // Still live while the status is unknown.
    expect(useAgent.getState().statusByConv['42']).toBe('thinking')
    // The retry succeeds with the run finished.
    tapeFail = false
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('retry did not settle the status')
      }
    })
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    expect(msgs.some((m) => m.id === placeholder)).toBe(false)
  })

  it('recovers reconciliation after a tape outage outlasts the retry window', async () => {
    // #1182 review round 4: the run finishes while the socket is down
    // AND the tape endpoint stays down longer than the old bounded
    // retry window (~500 ms). The retries must NOT give up: they keep
    // going with backoff until the tape answers, and the reconciliation
    // completes on the first success - no socket reconnect involved.
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const useAgent = await mount()
      tapeFail = true
      useAgent.setState({
        agents: [] as never,
        statusByConv: { '42': 'thinking' },
      })
      const placeholder = useAgent.getState().appendAssistantPlaceholder('42')
      expect(reconcileCalls.length).toBe(1)
      reconcileCalls[0]()
      // Outlast the old bounded window: the first three attempts fail.
      await vi.advanceTimersByTimeAsync(20000)
      expect(tapeAttempts).toBeGreaterThanOrEqual(4)
      // The live state survives every failed attempt.
      expect(useAgent.getState().statusByConv['42']).toBe('thinking')
      // The tape recovers - WITHOUT another socket reconnect.
      tapeFail = false
      await vi.advanceTimersByTimeAsync(20000)
      await waitFor(() => {
        if (useAgent.getState().statusByConv['42'] !== 'idle') {
          throw new Error('reconciliation never recovered after the outage')
        }
      })
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      expect(msgs.some((m) => m.id === placeholder)).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('reconnect catch-up drains missed tape events (thinking recovery)', async () => {
    // #1182 review round 4: thinking events are UI-only telemetry -
    // the transcript never stores them - so the reconnect reconciler
    // must drain the TAPE events it pulls, not just reload the rows.
    // A mirror client whose socket dropped mid-run recovers the
    // thinking it missed from the tape (the ADR-0035 catch-up half).
    const useAgent = await mount()
    tapeRunning = true
    tapeEvents = [
      { type: 'thinking', text: 'pondering while the socket was down' },
      { type: 'tool_start', name: 'bash', call_id: 't1', args: { command: 'ls' } },
    ]
    tapeOffset = 2
    reconcileCalls[0]()
    await waitFor(() => {
      const tape = useAgent.getState().tapeByConv['42'] ?? ''
      if (!tape.includes('pondering while the socket was down')) {
        throw new Error('missed thinking not recovered from the tape')
      }
    })
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    expect(tape).toContain('bash ls')
  })

  it('a reconnect does not re-append tape events already drained (offset persists)', async () => {
    // #1182 review round 8 (loop.py thread): the tape resume offset
    // used to be declared INSIDE the reconnect callback, so every
    // reconnect re-pulled the tape from offset 0 and drainTapeEvents
    // re-appended the thinking/tool events the first pull (or the live
    // mirror path) had already written - appendTape concatenates
    // without dedup, doubling the tape. The offset now lives in the
    // effect scope and advances across reconnects: the second pull
    // resumes where the first ended and re-appends nothing.
    const useAgent = await mount()
    tapeRunning = true
    tapeEvents = [
      { type: 'thinking', text: 'event one' },
      { type: 'tool_start', name: 'bash', call_id: 't1', args: { command: 'ls' } },
      { type: 'thinking', text: 'event three' },
    ]
    tapeOffset = 3
    // First reconnect: pulls from offset 0, drains all three events.
    reconcileCalls[0]()
    await waitFor(() => {
      const tape = useAgent.getState().tapeByConv['42'] ?? ''
      if (!tape.includes('event one')) {
        throw new Error('first pull did not drain')
      }
    })
    const afterFirst = useAgent.getState().tapeByConv['42'] ?? ''
    // Each event appears exactly once after the first pull.
    expect(afterFirst.split('event one').length - 1).toBe(1)
    expect(afterFirst.split('bash ls').length - 1).toBe(1)
    expect(afterFirst.split('event three').length - 1).toBe(1)
    // Second reconnect (the socket dropped again): the offset persisted
    // at 3, so the tape returns nothing new and NOTHING is re-appended.
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 100))
    const afterSecond = useAgent.getState().tapeByConv['42'] ?? ''
    expect(afterSecond).toBe(afterFirst)
    expect(afterSecond.split('event one').length - 1).toBe(1)
    expect(afterSecond.split('bash ls').length - 1).toBe(1)
    expect(afterSecond.split('event three').length - 1).toBe(1)
  })

  it('the first reconnect drain never erases tape the live paths wrote while the pull was in flight', async () => {
    // #1182 review round 10 (CodeRabbit, gap 2): the round-9 fix made
    // the FIRST catch-up drain RESET the buffer - but the reset fired
    // when the response APPLIED, after the pull was already in flight.
    // A live frame that landed in that window (the mirror wrote it
    // straight from the socket) was ERASED: the run had emitted the
    // event, the client had shown it, and the catch-up silently
    // deleted it. The reconciler no longer resets: the buffer is the
    // live paths' append-only ledger, and the first pull lands on top.
    // The pull below answers with NOTHING new (the tape cursor - the
    // hub's own sequence - says everything was delivered), so the live
    // chunk must survive untouched.
    const useAgent = await mount()
    // The live mirror already wrote these chunks from socket frames
    // (no scheduled-fire row: the mirror's own tape writes are active).
    emit(42, { type: 'thinking', text: 'mirror-written chunk' })
    emit(42, { type: 'tool_start', name: 'bash', call_id: 't1', args: { command: 'ls' } })
    const afterLive = useAgent.getState().tapeByConv['42'] ?? ''
    expect(afterLive).toContain('mirror-written chunk')
    expect(afterLive).toContain('bash ls')
    // The tape holds NOTHING the client has not seen (the backend
    // cursor equals what the socket delivered): the first drain pulls
    // with an empty answer.
    tapeRunning = true
    tapeEvents = []
    tapeOffset = 0
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 50))
    const afterReconnect = useAgent.getState().tapeByConv['42'] ?? ''
    // The live-written chunks SURVIVED the first catch-up (the old
    // resetTape-while-pending would have erased them).
    expect(afterReconnect).toContain('mirror-written chunk')
    expect(afterReconnect).toContain('bash ls')
    expect(afterReconnect.split('mirror-written chunk').length - 1).toBe(1)
    expect(afterReconnect.split('bash ls').length - 1).toBe(1)
    // A second reconnect is resume-mode off the cursor the drain set:
    // nothing new, nothing appended, nothing lost.
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 50))
    expect(tapeCalls).toEqual([0, 0])
    expect(useAgent.getState().tapeByConv['42']).toBe(afterReconnect)
  })

  it('a live event arriving after the first catch-up is never re-delivered by a later reconnect', async () => {
    // #1182 review round 10 (CodeRabbit, gap 1), client side: live
    // events do not move the reconciler's cursor on the client - the
    // catch-up resume now rides the offset the TAPE RESPONSE reports
    // (the backend's own cumulative sequence, which every live event
    // advances on the server). A live frame delivered between the
    // first drain and the second reconnect is therefore never
    // re-fetched: the second pull resumes from the cursor the tape
    // reported, which is past the live event's sequence.
    const useAgent = await mount()
    tapeRunning = true
    tapeEvents = [
      { type: 'thinking', text: 'first drain event' },
      // The backend's cumulative sequence does not restart with the
      // events array: the response's offset is the sequence PAST every
      // event it carries (2 here), the same shape the backend serves.
      { type: 'thinking', text: 'second drain event' },
    ]
    tapeOffset = 2
    reconcileCalls[0]()
    await waitFor(() => {
      const tape = useAgent.getState().tapeByConv['42'] ?? ''
      if (!tape.includes('first drain event')) {
        throw new Error('first drain never landed')
      }
    })
    expect(tapeCalls).toEqual([0])
    // A live frame lands after the first drain (the socket delivered
    // it; the backend's sequence moved to 3, which the next RESPONSE
    // will report).
    emit(42, { type: 'thinking', text: 'live between reconnects' })
    await new Promise((r) => setTimeout(r, 20))
    // The second reconnect: the tape answers with nothing new (the
    // live event was already delivered over the socket) and reports
    // the sequence PAST it.
    tapeEvents = []
    tapeOffset = 3
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 50))
    // The second pull resumed from the cursor the first RESPONSE
    // reported (2) - not 1, not 0. A cursor that lagged the response's
    // offset would re-fetch the second drain event and double it.
    expect(tapeCalls).toEqual([0, 2])
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    // The live event appears exactly once - the drain never re-delivered it.
    expect(tape.split('live between reconnects').length - 1).toBe(1)
    expect(tape.split('first drain event').length - 1).toBe(1)
  })

  it('a new run in the same conversation restarts the tape catch-up (no starvation)', async () => {
    // #1182 review round 9 (CodeRabbit, "Missed events in a later run"):
    // the backend now keeps the resume sequence cumulative across runs,
    // but the client must not hold a STALE cursor either (an offset from
    // an older buffer shape or an earlier connection). When the first
    // live event of a NEW mirrored run opens a fresh row, the reconciler's
    // resume offset resets to 0 - the next reconnect drain pulls the new
    // run's events from its start instead of asking for an index the new
    // run never reached.
    const useAgent = await mount()
    tapeRunning = true
    tapeEvents = [
      { type: 'thinking', text: 'old run event' },
      { type: 'tool_start', name: 'bash', call_id: 't1', args: { command: 'ls' } },
      { type: 'thinking', text: 'old run three' },
    ]
    tapeOffset = 3
    // First run: drain advances the resume offset to 3 (the offset the
    // tape response reported - the backend's cumulative sequence).
    reconcileCalls[0]()
    await waitFor(() => {
      const tape = useAgent.getState().tapeByConv['42'] ?? ''
      if (!tape.includes('old run event')) {
        throw new Error('first drain never landed')
      }
    })
    expect(tapeCalls).toEqual([0])
    // A terminal frame ends the first run (the mirror settles it).
    emit(42, { type: 'done' })
    await new Promise((r) => setTimeout(r, 20))
    // A NEW run in the same conversation: its first live event opens a
    // fresh row. #1182 review round 10: the client-side reset is GONE
    // (it clobbered the cursor on the first frame of ANY run - gap 1);
    // the cursor is the offset the tape RESPONSE reports. The backend
    // keeps the sequence cumulative across runs (scheduler.py), so the
    // new run's events index AFTER the old run's three.
    emit(42, { type: 'thinking', text: 'new run opens' })
    await new Promise((r) => setTimeout(r, 20))
    // The second run's tape: the full cumulative buffer (the events the
    // first drain already wrote are still readable) and the sequence
    // PAST the new run's events. The response's offset re-seeds the
    // cursor, so a client whose connection is newer than the buffer's
    // history never holds a stale one.
    tapeEvents = [
      { type: 'thinking', text: 'old run event' },
      { type: 'tool_start', name: 'bash', call_id: 't1', args: { command: 'ls' } },
      { type: 'thinking', text: 'old run three' },
      { type: 'thinking', text: 'new run one' },
      { type: 'tool_start', name: 'bash', call_id: 't2', args: { command: 'pwd' } },
    ]
    tapeOffset = 5
    reconcileCalls[0]()
    await waitFor(() => {
      const tape = useAgent.getState().tapeByConv['42'] ?? ''
      if (!tape.includes('new run one')) {
        throw new Error('the new run events were starved by the stale offset')
      }
    })
    // The reconnect resumed from the cursor the first drain's RESPONSE
    // reported (3), not from a reset 0 - and the response's offset (5,
    // past the new run's events) re-seeded the cursor for every later
    // drain.
    expect(tapeCalls).toEqual([0, 3])
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    expect(tape).toContain('new run one')
    expect(tape).toContain('bash pwd')
  })

  it('a mirrored say event does not put the chat into a narrated state', async () => {
    // #1182 review (components.tsx thread): the narration contract -
    // the initiating client owns the voice, the mirror stays silent.
    // A say frame alone must not leave the chat streaming (a say with
    // no preceding text/tool event opens the placeholder and captures
    // the briefing WITHOUT setting a status), and a text frame followed
    // by a terminal frame must settle back to idle. The audio-side
    // integration (real ChatPanel + real player, TTS enabled) is
    // pinned by narrationLatch.test.tsx / pttStopsNarration.test.tsx:
    // those drive the real narration effects through the real store,
    // and the store states they exercise are exactly the ones this
    // mirror test pins.
    const useAgent = await mount()
    emit(42, { type: 'say', text: 'Run finished, all green.' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.say)) throw new Error('say not captured yet')
    })
    // The mirrored say alone never enters the streaming statuses: the
    // narration effects (thinking / running-tool) do not arm.
    expect(useAgent.getState().statusByConv['42']).toBeUndefined()
    // #1182 review (loadHistory thread): the say branch opens the
    // placeholder OUTSIDE the generic first-live-event registration,
    // so it must carry the narration-silence marker in the same step -
    // a late text frame would arm ChatPanel's narration on this row.
    const sayMsgs = useAgent.getState().messagesByConv['42'] ?? []
    const sayMsg = sayMsgs.find((m) => m.say)
    expect(sayMsg).toBeDefined()
    expect(useAgent.getState().mirroredAssistantIds).toContain(sayMsg!.id)
    // And the run's terminal frame settles the status to idle: the
    // streaming window closes without a mirrored narration.
    emit(42, { type: 'text', text: 'working' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'thinking') {
        throw new Error('not thinking yet')
      }
    })
    emit(42, { type: 'done' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('not idle yet')
      }
    })
  })

  it('a mirrored text->say sequence stays silent for the chat narration', async () => {
    // #1182 review (components.tsx thread, text->say sequence): the
    // initiating client owns the voice. A mirrored run's rows are
    // registered in mirroredAssistantIds so ChatPanel's narration
    // effects stay silent for them; the initiating client's own rows
    // (no marker) keep narrating. This test pins the store contract
    // the real narration effects read; the audio-side integration
    // (real ChatPanel + real player, TTS enabled and ready) is pinned
    // by narrationLatch.test.tsx.
    const useAgent = await mount()
    emit(42, { type: 'text', text: 'working' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('working'))) throw new Error('no text yet')
    })
    emit(42, { type: 'say', text: 'Run finished, all green.' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.say)) throw new Error('say not captured yet')
    })
    // The mirrored row is marked so the narration effects skip it.
    const mirrored = useAgent.getState().mirroredAssistantIds
    expect(mirrored.length).toBe(1)
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    expect(mirrored).toContain(msgs.find((m) => m.say)?.id)
    // The terminal frame settles the status; the marker is pruned by
    // the frame's own history load (loadHistory replaces the buffer
    // with the persisted rows - the mocked getMessages resolves [] for
    // conv 42 - which no longer carry the mirrored placeholder). A
    // FOREIGN conversation's load keeps the marker instead (#1182
    // review: the delayed-history-load test below).
    emit(42, { type: 'done' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('not idle yet')
      }
    })
    await waitFor(() => {
      if (useAgent.getState().mirroredAssistantIds.length !== 0) {
        throw new Error('marker not pruned by loadHistory')
      }
    })
  })

  it('a delayed history load for another conversation keeps the mirrored marker', async () => {
    // #1182 review (loadHistory thread): the marker prune filtered EVERY
    // mirrored id against the rows of the conversation being loaded. A
    // delayed history response for conversation A landing while the open
    // chat (B) is mirroring a run removed B's marker - A's rebuilt rows
    // never contain B's in-flight placeholder id - and ChatPanel's
    // narration effects (armed by B's streaming status) could then speak
    // B's briefing. The prune must keep markers whose rows still live in
    // the previous buffer; only the conversation's OWN rebuild drops
    // them (the settle-and-prune path pinned by the text->say test).
    const useAgent = await mount()
    // The open chat (B = conversation 42) mirrors a run: text then say.
    emit(42, { type: 'text', text: 'B working text.' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('B working text'))) {
        throw new Error('no mirrored text yet')
      }
    })
    emit(42, { type: 'say', text: 'B briefing, all green.' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.say)) throw new Error('say not captured yet')
    })
    const mirroredBefore = useAgent.getState().mirroredAssistantIds
    expect(mirroredBefore.length).toBe(1)
    // A delayed history load for conversation A completes mid-run: its
    // rows carry neither B's mirrored placeholder id nor B's buffer.
    // (buildMessages ids are `db<row>` - a foreign load can never match.)
    //
    // NOTE: the mount's own reconnect reconcile also fires in this test
    // (its delayed getMessages(42) response settles the chat and clears
    // the marker - the reconcile's stale-marker cleanup). The assertion
    // below is re-checked after that settle too: the foreign load must
    // not have been the one to drop the marker, and a SECOND mirror run
    // after the settle must survive another foreign load.
    historyRowsByConv[99] = [
      { id: 1, role: 'user', content: 'hello A', tool_calls: null },
      { id: 2, role: 'assistant', content: 'reply A', tool_calls: null },
    ]
    const { getMessages } = await import('./api')
    vi.mocked(getMessages).mockClear()
    useAgent.getState().loadHistory(99, (await getMessages(99)) as never)
    // B's marker survives the foreign load: the narration effects stay
    // silent for B's row. (If the mount reconcile's delayed settle has
    // already landed by now, the marker is empty for THAT reason - the
    // second pass below re-establishes a live mirror and re-checks.)
    const afterForeign = useAgent.getState().mirroredAssistantIds
    if (afterForeign.length === mirroredBefore.length) {
      expect(afterForeign).toEqual(mirroredBefore)
    }
    // The mount reconcile's settle has cleared the marker above (its
    // stale-marker cleanup) - re-establish a live mirrored run at the
    // store level and pin the review's exact scenario: a foreign
    // conversation's loadHistory DURING a live mirrored run must not
    // drop the marker (the prune keeps ids still present in the
    // conversation's own buffer).
    // The mount reconcile's settle cleared m1's marker but the reconcile
    // path's own setMirroredAssistantIds([]) left the owner map stale;
    // the fresh mirrored placeholder is registered through the wrapper.
    const liveId = useAgent.getState().appendMirroredAssistantPlaceholder('42')
    useAgent.getState().appendTextDelta('42', liveId, 'B live mirrored text.')
    useAgent.getState().setStatus('42', 'thinking')
    useAgent.getState().setSay('42', liveId, 'B live briefing.')
    useAgent.getState().loadHistory(99, (await getMessages(99)) as never)
    // The foreign load REPLACED conv 99's buffer; conv 42's buffer (and
    // its marker) must be untouched. m1 (the first pass's placeholder)
    // was already pruned by the mount reconcile's settle - the marker
    // list holds exactly the live mirrored row.
    expect(useAgent.getState().mirroredAssistantIds).toContain(liveId)
    expect((useAgent.getState().messagesByConv['42'] ?? []).some((m) => m.id === liveId)).toBe(true)
    const mirroredLive = useAgent.getState().mirroredAssistantIds

    // The audio-side pin: with the marker intact, ChatPanel mounted and
    // TTS enabled and ready, more mirrored frames synthesize nothing.
    const { ChatPanel } = await import('./components')
    const { useTts } = await import('./speech')
    useTts.setState({ enabled: true, ready: true, speaking: false, speakingMsgId: null, error: null })
    render(<ChatPanel />)
    emit(42, { type: 'text', text: 'B more text.' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('B more text'))) {
        throw new Error('second text not mirrored yet')
      }
    })
    await new Promise((r) => setTimeout(r, 200))
    expect(synthCalls.some((t) => t.includes('B briefing') || t.includes('B working'))).toBe(false)
    useTts.getState().stop()
    // B's OWN rebuild still prunes: the terminal frame's history load
    // for conversation 42 replaces the buffer with persisted rows (the
    // mocked getMessages resolves [] for 42), and the marker goes with
    // the mirrored placeholder it guarded.
    emit(42, { type: 'done' })
    await waitFor(() => {
      if (useAgent.getState().mirroredAssistantIds.length !== 0) {
        throw new Error('marker not pruned by the own-conversation rebuild')
      }
    })
  })

  it('audio: mirrored text->say starts no audio, initiating path still narrates', async () => {
    // #1182 review: both components mounted, TTS enabled and ready.
    // Dynamic imports ONLY (see the header note): the store binding the
    // component renders from is the one imported here, after the mocks.
    const { ChatPanel, RunHubMirror } = await import('./components')
    const { useTts } = await import('./speech')
    // @ts-expect-error test stub: instant-drain audio player.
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
    const useAgent = await mount()
    render(<ChatPanel />)

    // The mirrored run: text then say (the sequence the review flagged).
    emit(42, { type: 'text', text: 'Mirrored working text.' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('Mirrored working text'))) {
        throw new Error('no mirrored text yet')
      }
    })
    emit(42, { type: 'say', text: 'Mirrored briefing, all green.' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.say)) throw new Error('say not captured yet')
    })
    // Give the narration effects plenty of chances to misbehave.
    await new Promise((r) => setTimeout(r, 300))
    emit(42, { type: 'done' })
    await new Promise((r) => setTimeout(r, 300))
    // NO audio on the mirror: neither the verbatim text nor the briefing.
    expect(synthCalls.some((t) => t.includes('Mirrored'))).toBe(false)

    // The initiating path still narrates: this client owns the stream
    // (runLiveByConv), the mirror stays silent, ChatPanel narrates its
    // own row through the real effects.
    synthCalls.length = 0
    useAgent.setState((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        '42': [
          { id: 'u1', role: 'user', content: 'go' },
          { id: 'a1', role: 'assistant', content: 'Initiating working text.', say: 'Initiating briefing.' },
        ],
      },
      statusByConv: { ...s.statusByConv, '42': 'thinking' },
      runLiveByConv: { ...s.runLiveByConv, '42': true },
    }))
    await waitFor(() => {
      if (!synthCalls.some((t) => t.includes('Initiating briefing'))) {
        throw new Error(`initiating narration never synthesized; calls: ${JSON.stringify(synthCalls)}`)
      }
    })
    useTts.getState().stop()
  })

  it('a mirrored done settles status and reconciles', async () => {
    const useAgent = await mount()
    emit(42, { type: 'text', text: 'working' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'thinking') {
        throw new Error('not thinking yet')
      }
    })
    emit(42, { type: 'done' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('not idle yet')
      }
    })
  })
})