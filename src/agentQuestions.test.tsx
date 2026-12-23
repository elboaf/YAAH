// #93: scheduled agents that ask. A scheduled run streams inside the backend
// and reaches the UI only as tape events — these tests pin (a) the pure
// mapping from tape event to pending-question card state and (b) the store
// action that applies it; the integration test drives the real
// AgentChatLiveFollow poll with a mocked tape feed (the card can never
// render — or route its answer — without this channel).

import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { render, waitFor, cleanup } from '@testing-library/react'
import { tapeQuestionAction, gateActionForEvent, tapeHasParkedStop, tapeOutcomeIsPark } from './store'

// --- pure mapping: tape event -> card action ---------------------------------

describe('tapeQuestionAction', () => {
  it('opens a card from an ask_user tool_start with the question payload', () => {
    const act = tapeQuestionAction(
      {
        type: 'tool_start',
        name: 'ask_user',
        call_id: 'q1',
        args: { question: 'Ship rc.7?', options: [{ label: 'Yes' }, { label: 'No' }] },
      },
      '42',
    )
    expect(act).toEqual({
      op: 'set',
      callId: 'q1',
      question: 'Ship rc.7?',
      options: [{ label: 'Yes' }, { label: 'No' }],
      convKey: '42',
    })
  })

  it('clears the card on the ask_user tool_result (answer or not-answered)', () => {
    expect(
      tapeQuestionAction({ type: 'tool_result', name: 'ask_user', call_id: 'q1' }, '42'),
    ).toEqual({ op: 'clear', convKey: '42' })
  })

  it('clears on turn-terminal events — a crashed run leaves no stale card', () => {
    for (const type of ['done', 'stopped', 'error']) {
      expect(tapeQuestionAction({ type, name: 'ask_user', call_id: 'q1' }, '42')).toEqual({
        op: 'clear',
        convKey: '42',
      })
    }
  })

  it('#1263 review: a PARKED stopped keeps the card - only a genuine stop clears', () => {
    // A stopped whose reason says the run parked a question is not a
    // cancellation: the durable parked row is the truth.
    expect(
      tapeQuestionAction(
        { type: 'stopped', name: 'ask_user', call_id: 'q1',
          reason: 'question parked - run ended' },
        '42',
      ),
    ).toBeNull()
    // A genuine cancel stop still clears.
    expect(
      tapeQuestionAction(
        { type: 'stopped', name: 'ask_user', call_id: 'q1',
          reason: 'cancelled by user' },
        '42',
      ),
    ).toEqual({ op: 'clear', convKey: '42' })
    // done/error always clear (a parked run never ends on them).
    expect(tapeQuestionAction({ type: 'done', name: 'ask_user' }, '42')).toEqual({
      op: 'clear', convKey: '42',
    })
  })

  it('ignores non-question events and other tools', () => {
    expect(tapeQuestionAction({ type: 'text', text: 'hi' }, '42')).toBeNull()
    expect(
      tapeQuestionAction({ type: 'tool_start', name: 'bash', call_id: 'b1', args: {} }, '42'),
    ).toBeNull()
    expect(tapeQuestionAction({ type: 'tool_progress', name: 'ask_user' }, '42')).toBeNull()
  })
})

// --- integration: the live-follow poll feeds the card store ------------------

// Controllable tape feed; the describe block below programs it per test.
let tapePages: Array<{
  running: boolean
  offset: number
  events: Array<Record<string, unknown>>
  /** Terminal event of the run, independent of the resume cursor
   *  (#1288 round 4: the outcome the final pull consults past its cursor). */
  outcome?: Record<string, unknown>
}> = []

vi.mock('./api', async (importOriginal) => {
  const orig = await importOriginal<typeof import('./api')>()
  return {
    ...orig,
    getAgentTape: vi.fn(async (_cid: number, after: number) => {
      const page = tapePages[Math.min(after, tapePages.length - 1)]
      if (!page) return { running: false, offset: after, events: [] }
      // #1288 review round 5 (CodeRabbit, thread 8): mirror the real
      // backend's cursor semantics - the events slice carries only the
      // events AFTER `after` (scheduler.tape_snapshot's clamped resume
      // window), while the terminal `outcome` rides every page
      // independent of the cursor. A cursor past the last event returns
      // an EMPTY slice with the outcome intact - the exact shape the
      // final-pull guard must survive.
      const events = (page.events ?? []).filter(
        (ev) => (ev as { tape_seq?: number }).tape_seq !== undefined
          ? (ev as { tape_seq: number }).tape_seq > after
          : true,
      )
      // The real backend echoes the BUFFER's sequence as the offset
      // (scheduler.tape_snapshot: offset = buf["seq"]), not the caller's
      // cursor - the fixtures declare their true offsets.
      return { ...page, events }
    }),
    getMessages: vi.fn(async () => []),
  }
})

describe('AgentChatLiveFollow question sync (#93)', () => {
  beforeEach(() => {
    tapePages = []
  })

  afterEach(() => {
    cleanup()
    vi.resetModules()
  })

  it('a taped ask_user lands in pendingQuestions with the question payload', async () => {
    tapePages = [
      {
        running: true,
        offset: 1,
        events: [
          {
            type: 'tool_start',
            name: 'ask_user',
            call_id: 'q1',
            args: { question: 'Ship it?', options: [{ label: 'Yes' }] },
          },
        ],
      },
    ]
    vi.resetModules()
    const { useAgent } = await import('./store')
    const { AgentChatLiveFollow } = await import('./components')
    useAgent.setState({
      agents: [{ running: true, conversation_id: 42 }] as never,
      conversationId: 42,
      pendingQuestions: {},
    })
    render(<AgentChatLiveFollow />)
    await waitFor(() => {
      const q = useAgent.getState().pendingQuestions['42']
      if (!q || q.callId !== 'q1') throw new Error('card not synced yet')
    })
    expect(useAgent.getState().pendingQuestions['42']).toMatchObject({
      callId: 'q1',
      question: 'Ship it?',
      convKey: '42',
    })
  })

  it('an answered tape tool_result clears the card', async () => {
    tapePages = [
      {
        running: true,
        offset: 1,
        events: [
          {
            type: 'tool_result',
            name: 'ask_user',
            call_id: 'q1',
            result: { answer: 'Yes' },
          },
        ],
      },
    ]
    vi.resetModules()
    const { useAgent } = await import('./store')
    const { AgentChatLiveFollow } = await import('./components')
    useAgent.setState({
      agents: [{ running: true, conversation_id: 42 }] as never,
      conversationId: 42,
      pendingQuestions: {
        '42': { callId: 'q1', question: 'Ship it?', options: [], convKey: '42' },
      },
    })
    render(<AgentChatLiveFollow />)
    await waitFor(() => {
      if (useAgent.getState().pendingQuestions['42']) throw new Error('card still pending')
    })
  })
})

describe('gateActionForEvent (#1263 review: parked stops keep the gate card)', () => {
  it('a parked stopped does NOT clear the plan gate; a genuine stop does', () => {
    expect(
      gateActionForEvent(
        { type: 'stopped', name: 'exit_plan', call_id: 'p1',
          reason: 'plan parked - run ended' },
        '42',
      ),
    ).toBeNull()
    expect(
      gateActionForEvent(
        { type: 'stopped', name: 'exit_plan', call_id: 'p1',
          reason: 'cancelled by user' },
        '42',
      ),
    ).toEqual({ op: 'clear', convKey: '42' })
  })
})

// --- #1263 review round 2: the done tail of a parked stop -------------

describe('tapeHasParkedStop (#1263 review round 2: stopped+done parks)', () => {
  it('detects a parked stop in the terminal event window', () => {
    // The remote park's sequence: stopped (park reason) then done.
    expect(tapeHasParkedStop([
      { type: 'tool_start', name: 'ask_user', call_id: 'q1' },
      { type: 'stopped', reason: 'question parked - run ended' },
      { type: 'done' },
    ])).toBe(true)
    expect(tapeHasParkedStop([
      { type: 'stopped', reason: 'plan parked - run ended' },
      { type: 'done' },
    ])).toBe(true)
    // A genuine stop window is not a park.
    expect(tapeHasParkedStop([
      { type: 'stopped', reason: 'cancelled by user' },
      { type: 'done' },
    ])).toBe(false)
    // Non-arrays and empty windows are safe.
    expect(tapeHasParkedStop(undefined)).toBe(false)
    expect(tapeHasParkedStop([])).toBe(false)
  })

  it('the pure reducers keep the card on the parked stopped frame', () => {
    // The parked stop frame itself already keeps both lanes (round 1);
    // round 2 pins the WINDOW scan the send/reconcile closures use to
    // skip their terminal clears for the done tail that follows.
    expect(tapeQuestionAction(
      { type: 'stopped', reason: 'question parked - run ended' }, '42',
    )).toBeNull()
    const window = [
      { type: 'stopped', reason: 'question parked - run ended' },
      { type: 'done' },
    ]
    // The closure guards: window scanned -> skip the done-tail clear.
    expect(tapeHasParkedStop(window)).toBe(true)
    // A genuine window still clears (the done reducer contract stays).
    expect(tapeHasParkedStop([{ type: 'done' }])).toBe(false)
  })
})

// #1288 review round 3 (CodeRabbit, thread 8): the CONSUMER paths the
// pure-reducer tests missed - a parked stop's done tail must not wipe
// the card through the tape drain that replays the terminal window.
describe('drainTapeEvents (#1288 review round 3: parked cards survive the done tail)', () => {
  beforeEach(() => {
    tapePages = []
  })

  afterEach(() => {
    cleanup()
    vi.resetModules()
  })

  it('a parked stopped frame keeps the card through the real drain', async () => {
    vi.resetModules()
    const { useAgent } = await import('./store')
    useAgent.setState({
      conversationId: 42,
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
    })
    const { drainTapeEvents } = await import('./components')
    // The park window replays through the real drain: the ask installs
    // the card, and the parked stopped frame (the run's terminal) must
    // NOT clear it - the durable parked row is the truth.
    drainTapeEvents(
      '42',
      [
        { type: 'tool_start', name: 'ask_user', call_id: 'q1',
          args: { question: 'Ship it?', options: [] }, tape_seq: 1 },
        { type: 'stopped', reason: 'question parked - run ended', tape_seq: 2 },
      ] as never,
      (seq) => useAgent.getState().claimTapeSeq('42', seq),
      true,
    )
    expect(useAgent.getState().pendingQuestions['42']).toMatchObject({
      callId: 'q1',
      convKey: '42',
    })
  })

  // #1288 review round 3 (CodeRabbit, thread 8 follow-up): the final
  // tape pull (the unmount drain) must not clear a parked card - the
  // tape's terminal window carries the park.
  // #1288 review round 5 (CodeRabbit, thread 8): the fixture carries
  // the terminal `outcome` the real backend stamps (scheduler._tape_append
  // keeps the latest terminal frame); the cursor-aware mock returns an
  // empty slice once the cursor passes the stop, so the final pull is
  // guarded by the outcome alone.
  it('the final tape pull keeps a parked card (AgentChatLiveFollow)', async () => {
    tapePages = [
      {
        running: false,
        offset: 3,
        events: [
          {
            type: 'tool_start',
            name: 'ask_user',
            call_id: 'q1',
            args: { question: 'Ship it?', options: [{ label: 'Yes' }] },
            tape_seq: 1,
          },
          { type: 'stopped', reason: 'question parked - run ended', tape_seq: 2 },
          { type: 'done', tape_seq: 3 },
        ],
        outcome: { type: 'stopped', reason: 'question parked - run ended' },
      },
    ]
    vi.resetModules()
    const { useAgent } = await import('./store')
    const { AgentChatLiveFollow } = await import('./components')
    useAgent.setState({
      agents: [{ running: true, conversation_id: 42 }] as never,
      conversationId: 42,
      pendingQuestions: {},
    })
    const { unmount } = render(<AgentChatLiveFollow />)
    // The card hydrates from the tape while the follow loop runs.
    await waitFor(() => {
      const q = useAgent.getState().pendingQuestions['42']
      if (!q || q.callId !== 'q1') throw new Error('card not synced yet')
    })
    // The unmount fires the FINAL tape pull: the run is over, but the
    // tape's window carries the parked stop - the card must survive.
    unmount()
    await new Promise((r) => setTimeout(r, 100))
    expect(useAgent.getState().pendingQuestions['42']).toMatchObject({
      callId: 'q1',
      convKey: '42',
    })
  })

  // #1288 review round 3 (CodeRabbit, thread 8 follow-up): the bot asked
  // for the done tail AFTER the parked stop in the window test.
  it('a parked stop followed by done keeps the card through the drain', async () => {
    vi.resetModules()
    const { useAgent } = await import('./store')
    useAgent.setState({
      conversationId: 42,
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
    })
    const { drainTapeEvents } = await import('./components')
    // The full park window: ask, parked stopped, done tail. The done
    // tail is the park's own sequence end - the card survives.
    drainTapeEvents(
      '42',
      [
        { type: 'tool_start', name: 'ask_user', call_id: 'q1',
          args: { question: 'Ship it?', options: [] }, tape_seq: 1 },
        { type: 'stopped', reason: 'question parked - run ended', tape_seq: 2 },
        { type: 'done', tape_seq: 3 },
      ] as never,
      (seq) => useAgent.getState().claimTapeSeq('42', seq),
      true,
    )
    expect(useAgent.getState().pendingQuestions['42']).toMatchObject({
      callId: 'q1',
      convKey: '42',
    })
  })

  // #1288 review round 4 (CodeRabbit, thread 8 follow-up): the first
  // pull consumes the parked stop and advances the cursor; the FINAL
  // pull then returns an EMPTY slice (cursor past the stop) while the
  // tape's terminal outcome still identifies the park. The card must
  // survive - the guard consults the outcome, not just the slice.
  // #1288 review round 5 (CodeRabbit, thread 8): the fixture is the
  // LOCAL run's real terminal shape - the park handler's `stopped`
  // (park reason) is the run's LAST frame (no done tail: the backend
  // test pins "done not in types"), so `_tape_append` stores it as the
  // buffer's latest terminal outcome. The mock is cursor-aware, so the
  // final pull genuinely returns an empty slice.
  it('the final pull past the parked stop keeps the card on the outcome', async () => {
    tapePages = [
      {
        running: false,
        offset: 2,
        events: [
          {
            type: 'tool_start',
            name: 'ask_user',
            call_id: 'q1',
            args: { question: 'Ship it?', options: [{ label: 'Yes' }] },
            tape_seq: 1,
          },
          { type: 'stopped', reason: 'question parked - run ended', tape_seq: 2 },
        ],
        // The backend's terminal event, carried on every page: the
        // parked stopped frame is the run's latest terminal frame.
        outcome: { type: 'stopped', reason: 'question parked - run ended' },
      },
    ]
    vi.resetModules()
    const { useAgent } = await import('./store')
    const { AgentChatLiveFollow } = await import('./components')
    useAgent.setState({
      agents: [{ running: true, conversation_id: 42 }] as never,
      conversationId: 42,
      pendingQuestions: {},
    })
    const { unmount } = render(<AgentChatLiveFollow />)
    // The first pull hydrates the card from the tape and claims the
    // window's sequences - the cursor now sits PAST the parked stop.
    await waitFor(() => {
      const q = useAgent.getState().pendingQuestions['42']
      if (!q || q.callId !== 'q1') throw new Error('card not synced yet')
    })
    await waitFor(() => {
      if (useAgent.getState().tapeContiguousSeq('42') < 2) {
        throw new Error('cursor has not passed the parked stop yet')
      }
    })
    // The unmount fires the FINAL pull: the cursor is past the stop, so
    // the slice is EMPTY and only the outcome names the park. The card
    // must survive.
    unmount()
    await new Promise((r) => setTimeout(r, 100))
    expect(useAgent.getState().pendingQuestions['42']).toMatchObject({
      callId: 'q1',
      convKey: '42',
    })
  })
})

// #1316: the parked-stop guards read the backend's STRUCTURED park flag
// (#1295's "parked": true), not just the reason wording - a reworded
// park reason must never turn the park's own stop into a cancellation
// that wipes the card. The reason substring stays as the fallback for
// frames an older backend emitted without the flag.

describe('parked-stop detection (#1316: structured flag, not wording)', () => {
  it('detects the park from the structured flag with any reason wording', () => {
    expect(tapeHasParkedStop([
      { type: 'stopped', parked: true, reason: 'run ended mid-question' },
      { type: 'done' },
    ])).toBe(true)
    // A reworded reason WITH the flag is still the park.
    expect(tapeHasParkedStop([
      { type: 'stopped', parked: true, reason: 'awaiting your answer' },
    ])).toBe(true)
    // The flag alone decides even when the reason says nothing.
    expect(tapeHasParkedStop([
      { type: 'stopped', parked: true },
    ])).toBe(true)
    // Without the flag, the reason substring fallback still works
    // (older backends).
    expect(tapeHasParkedStop([
      { type: 'stopped', reason: 'question parked - run ended' },
    ])).toBe(true)
    // A genuine stop is never a park - flag absent or false.
    expect(tapeHasParkedStop([
      { type: 'stopped', parked: false, reason: 'cancelled by user' },
    ])).toBe(false)
  })

  it('the question reducer keeps the card on a flagged park with a reworded reason', () => {
    expect(tapeQuestionAction(
      { type: 'stopped', parked: true, reason: 'run ended mid-question' }, '42',
    )).toBeNull()
    // A genuine stop still clears (the flag does not lie about parks).
    expect(tapeQuestionAction(
      { type: 'stopped', parked: false, reason: 'cancelled by user' }, '42',
    )).toEqual({ op: 'clear', convKey: '42' })
  })

  it('the gate reducer keeps the gate card on a flagged park', () => {
    expect(gateActionForEvent(
      { type: 'stopped', parked: true, reason: 'run ended mid-question' }, '42',
    )).toBeNull()
    expect(gateActionForEvent(
      { type: 'stopped', parked: false, reason: 'cancelled by user' }, '42',
    )).toEqual({ op: 'clear', convKey: '42' })
  })

  it('tapeOutcomeIsPark reads the snapshot outcome the same way', () => {
    expect(tapeOutcomeIsPark({ type: 'stopped', parked: true })).toBe(true)
    expect(tapeOutcomeIsPark(
      { type: 'stopped', parked: true, reason: 'run ended mid-question' },
    )).toBe(true)
    // The older-backend fallback.
    expect(tapeOutcomeIsPark(
      { type: 'stopped', reason: 'question parked - run ended' },
    )).toBe(true)
    // Non-park outcomes are not parks.
    expect(tapeOutcomeIsPark({ type: 'stopped', reason: 'cancelled by user' })).toBe(false)
    expect(tapeOutcomeIsPark({ type: 'done' })).toBe(false)
    expect(tapeOutcomeIsPark(null)).toBe(false)
    expect(tapeOutcomeIsPark(undefined)).toBe(false)
  })
})
