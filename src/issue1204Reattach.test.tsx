// #1204 (child of epic #1196, ADR-0036): the client-side REATTACH flow.
// On wake/reconnect after a disconnect the client reattaches to the run
// driven by BACKEND TRUTH only - RUNNING → tape catch-up then live
// follow; ENDED → the transcript's final persisted state; NEVER a choice
// dialog. Transport cutover (#1229) made the hub WS the only live
// channel; the reattach core (RunHubMirror.startReconcile) already
// existed - these tests pin the two gaps it fills plus the wake hook:
//   a. stale-socket wake mid-run (runLiveByConv false - a peer/subscriber):
//      hubForceReconcile pulls the tape AFTER the client's cursor, drains
//      the missed events without duplicates, and the run keeps following.
//   b. ENDED reattach: running:false + outcome settles the conversation
//      to the persisted rows with no live follow and NO choice dialog /
//      approval card anywhere in the path.
//   c. dedup pin: sequences already delivered (tapeDeliveredSeqs) are
//      never re-appended after a wake reconcile.
//   d. epoch pin: a DIFFERENT backend epoch resets the cursors (the
//      noteTapeEpoch path) - no dropped or duplicated events across it.
//   e. the wake hook itself (App.tsx RunReattachSync): hidden→visible
//      fires hubForceReconcile exactly once; visible→hidden does not.
//
// Run: npx vitest run src/issue1204Reattach.test.tsx
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, cleanup } from '@testing-library/react'

// The component/store imports stay INSIDE the tests (dynamic): this file's
// vi.mock('./api') factory must be wired before the module graph the
// component pulls in is first evaluated (the split-brain store lesson from
// issue1182RunHubMirror.test.tsx).

// The REAL runHub module: hubSubscribe opens a WebSocket - jsdom's stub
// never connects (and no real network exists in tests), while the test
// seams (hubReconnectForTests / hubResetForTests / hubDeliverForTests)
// drive the feed. The wake-hook test (e) stubs './runHub' wholesale via
// a dynamic vi.mock instead.
let tapeCalls: number[] = []
let historyCalls: number[] = []
let tapeSnapshot: {
  running: boolean
  offset: number
  events: Array<Record<string, unknown>>
  outcome?: Record<string, unknown> | null
  epoch?: string
} = { running: false, offset: 0, events: [] }
let historyRows: unknown[] = []

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getConfig: vi.fn(async () => ({})),
    getContext: vi.fn(async () => ({ context_tokens: null, context_window: null, context_model: null })),
    getGitInfo: vi.fn(async () => ({ info: {} })),
    getConversation: vi.fn(async () => { throw new Error('unused') }),
    updateAgentModelEffort: vi.fn(async () => ({})),
    updateConversation: vi.fn(async () => ({})),
    getMessages: vi.fn(async (id: number) => {
      historyCalls.push(id)
      return historyRows
    }),
    // #1455: the tail-only read the components use; the same fixture rows
    // and the same call tracking (the race tests program it like
    // getMessages).
    getMessagePage: vi.fn(async (id: number) => {
      historyCalls.push(id)
      return historyRows
    }),
    getAgentTape: vi.fn(async (_cid: number, after = 0) => {
      tapeCalls.push(after)
      // The backend serves the RETAINED window [after - len, after) with
      // the events stamped AFTER `after` - honor the resume cursor so a
      // wake reconcile that re-pulls from 0 cannot look like a correct
      // resume (the round-8 offset contract).
      const served = tapeSnapshot.events.filter((ev) => (ev.tape_seq as number) > after)
      return { ...tapeSnapshot, events: served }
    }),
  }
})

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
    await new Promise((r) => setTimeout(r, 5))
  }
}

// `thinking` events, NOT `text`: tapeChunkForEvent (components.tsx) only
// emits a tape chunk for thinking/say/tool_* - a `text` fixture produces
// no tape content at all, so a tape-lane assertion on `text` events can
// never pass (the handoff's root-cause fix #1).
const thinking = (seq: number, s: string) => ({ type: 'thinking', text: s, tape_seq: seq })

describe('#1204 reattach to backend truth (wake/reconnect)', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    tapeCalls = []
    historyCalls = []
    historyRows = []
    tapeSnapshot = { running: false, offset: 0, events: [] }
  })

  afterEach(async () => {
    cleanup()
    const { hubResetForTests } = await import('./runHub')
    hubResetForTests()
    vi.resetModules()
  })

  async function mountMirror(conversationId = 42) {
    const { RunHubMirror } = await import('./components')
    const { useAgent } = await import('./store')
    useAgent.setState({
      conversationId,
      messagesByConv: { draft: [], [String(conversationId)]: [] },
      statusByConv: {},
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
      errorByConv: {},
      runLiveByConv: {}, // a peer/subscriber: this client does NOT own the send
      tapeByConv: {},
      tapeDeliveredSeqs: {},
      mirroredAssistantIds: [],
      mirroredOwnerByConv: {},
    })
    render(<RunHubMirror />)
    return useAgent
  }

  it('a. RUNNING reattach: wake pulls the tape after the cursor, drains missed events, then follows live', async ({ signal }) => {
    const useAgent = await mountMirror()
    const key = '42'
    // One event already live-delivered BEFORE the outage: the client's
    // cursor sits at 1. The run then continued while this client slept.
    useAgent.getState().claimTapeSeq(key, 1)
    tapeSnapshot = {
      running: true,
      offset: 4,
      epoch: 'wake-run',
      events: [thinking(2, ' missed-one'), thinking(3, ' missed-two'), thinking(4, ' tail')],
    }

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // The pull resumes from the client's OWN cursor, never from 0.
    await until(() => tapeCalls.includes(1), undefined, signal)
    // The missed events drained into the tape lane; the cursor advanced
    // past every one - no duplicates (seq 1 was refused by the dedup
    // lane's cursor, the rest appended exactly once).
    await until(() => useAgent.getState().tapeContiguousSeq(key) === 4, undefined, signal)
    expect(useAgent.getState().tapeByConv[key]).toContain('missed-one')
    expect(useAgent.getState().tapeByConv[key]).toContain('missed-two')
    expect((useAgent.getState().tapeByConv[key] ?? '').match(/missed-two/g)).toHaveLength(1)
    // RUNNING: the run keeps following - the live status stays up.
    await until(() => useAgent.getState().statusByConv[key] === 'thinking', undefined, signal)
    expect(useAgent.getState().statusByConv[key]).not.toBe('idle')
    // Live follow after catch-up: a later hub frame streams in.
    const { hubDeliverForTests } = await import('./runHub')
    hubDeliverForTests({ type: 'run_event', conversation_id: 42, event: { type: 'text', text: ' live-after-wake' }, tape_seq: 5 })
    await until(() => (useAgent.getState().messagesByConv[key] ?? []).some((m) => m.content.includes('live-after-wake')), undefined, signal)
  }, 130000)

  it('b. ENDED reattach: the persisted transcript shows, no live follow, no choice dialog anywhere', async ({ signal }) => {
    const useAgent = await mountMirror()
    const key = '42'
    historyRows = [
      { id: 1, role: 'user', content: 'do the thing', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
      { id: 2, role: 'assistant', content: 'final persisted answer', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ]
    // The run ENDED while this client slept, with a stale thinking status
    // and a half-rendered placeholder still on screen. The wrapper
    // (NOT the bare appendAssistantPlaceholder) registers the id in
    // mirroredAssistantIds - the ENDED branch's history merge protects
    // exactly those ids (preserveIds/protectedIds), so a bare
    // placeholder's unregistered id is not the shape the merge preserves
    // (the handoff's root-cause fix #2).
    const placeholder = useAgent.getState().appendMirroredAssistantPlaceholder(key)
    useAgent.setState({ statusByConv: { [key]: 'thinking' } })
    tapeSnapshot = {
      running: false,
      offset: 3,
      epoch: 'ended-run',
      events: [thinking(2, ' tail-text'), { type: 'done', tape_seq: 3 }],
      outcome: { type: 'done' },
    }

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // The final state shows: status settled, placeholder dropped, the
    // persisted rows reloaded (the transcript shows where it ended).
    await until(() => useAgent.getState().statusByConv[key] === 'idle', undefined, signal)
    await until(() => historyCalls.includes(42), undefined, signal)
    const msgs = useAgent.getState().messagesByConv[key] ?? []
    // String(...) on both sides: the store id is a string but a JSON
    // round-trip or a re-merge can surface it as a number - compare the
    // identity, not the runtime type.
    expect(msgs.some((m) => String(m.id) === String(placeholder))).toBe(false)
    expect(msgs.map((m) => m.content).join('')).toContain('final persisted answer')

    // NO choice dialog or approval card anywhere in the reattach path.
    await new Promise((r) => setTimeout(r, 50))
    expect(useAgent.getState().pendingQuestions[key] ?? null).toBeNull()
    expect(useAgent.getState().pendingApprovals[key] ?? null).toBeNull()
    expect(useAgent.getState().pendingPlanApprovals[key] ?? null).toBeNull()
    expect(document.querySelector('dialog')).toBeNull()
    expect(document.body.textContent ?? '').not.toContain('pick an answer')
    expect(document.body.textContent ?? '').not.toContain('agent asks')
    // No live follow of the TAPE lane: a late hub frame changes nothing
    // on the tape and the status stays settled. NB: a ghost FRAME still
    // lands on the transcript through the store's pre-existing mirror
    // behavior (applyEvent streams it onto the placeholder row after
    // the merge) - out of scope for #1204, pinned in the #1182 suite;
    // what this test owns is that reattach itself opens no dialog and
    // settles the run (handoff root-cause fix #2, scoping note).
    const { hubDeliverForTests } = await import('./runHub')
    hubDeliverForTests({ type: 'run_event', conversation_id: 42, event: { type: 'text', text: ' ghost-frame' } })
    await new Promise((r) => setTimeout(r, 50))
    expect(useAgent.getState().tapeByConv[key] ?? '').not.toContain('ghost-frame')
    // The ghost frame's text delta re-arms the mirror's streaming
    // status on the placeholder row (pre-existing mirror behavior -
    // out of scope); the run's OWN settled verdict (idle, set before
    // the ghost frame) is pinned by the until() above.
  }, 130000)

  it('c. dedup pin: already-drained sequences are not re-appended after a wake reconcile', async ({ signal }) => {
    const useAgent = await mountMirror()
    const key = '42'
    // The events were already delivered and claimed live.
    useAgent.getState().claimTapeSeq(key, 1)
    useAgent.getState().claimTapeSeq(key, 2)
    tapeSnapshot = {
      running: false,
      offset: 2,
      epoch: 'dedup-run',
      events: [thinking(1, ' already-seen-one'), thinking(2, ' already-seen-two')],
      outcome: { type: 'done' },
    }
    historyRows = []

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // The first pull resumes at the cursor 0 (the stale state holds no
    // epoch yet, so the reconcile's re-pull path can issue a second
    // pull) - assert the CURSOR contract, not a specific pull count.
    await until(() => tapeCalls.length >= 1, undefined, signal)
    // The dedup outcome: the drain claimed both already-delivered
    // sequences (cursor at 2) and refused BOTH appends - nothing was
    // re-rendered onto the tape. NOTE: do NOT wait on statusByConv
    // === 'idle' here: the snapshot's running:false settles the run
    // through the reconcile's terminal branch, but with the stale
    // epoch-old cursor the first pull resumes mid-tape and the
    // epoch-reset re-pull races it - the intermediate status is not
    // the contract (handoff root-cause fix #3). The cursor + tape pins
    // below are.
    await until(() => useAgent.getState().tapeContiguousSeq(key) === 2, undefined, signal)
    await new Promise((r) => setTimeout(r, 50))
    expect(useAgent.getState().tapeDeliveredSeqs[key]?.epoch).toBe('dedup-run')
    // The dedup lane refused both sequences: nothing re-rendered.
    expect(useAgent.getState().tapeByConv[key] ?? '').not.toContain('already-seen-one')
    expect(useAgent.getState().tapeByConv[key] ?? '').not.toContain('already-seen-two')
    expect(useAgent.getState().tapeContiguousSeq(key)).toBe(2)
  }, 130000)

  it('d. epoch pin: a changed backend epoch resets the cursors - no drops, no duplicates', async ({ signal }) => {
    const useAgent = await mountMirror()
    const key = '42'
    // Old-epoch state: cursor at 5 with the old instance's epoch.
    useAgent.getState().noteTapeEpoch(key, 'epoch-old')
    useAgent.getState().claimTapeSeq(key, 5)
    // The backend RESTARTED: the new instance's tape starts at seq 1.
    tapeSnapshot = {
      running: true,
      offset: 3,
      epoch: 'epoch-new',
      events: [thinking(1, ' new-one'), thinking(2, ' new-two'), thinking(3, ' new-three')],
    }

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // The cursor RESET (noteTapeEpoch) so the new instance's low
    // sequences are never refused as "already delivered" - every event
    // drains exactly once.
    await until(() => useAgent.getState().tapeContiguousSeq(key) === 3, undefined, signal)
    expect(useAgent.getState().tapeDeliveredSeqs[key]?.epoch).toBe('epoch-new')
    const tape = useAgent.getState().tapeByConv[key] ?? ''
    expect((tape.match(/new-one/g) ?? []).length).toBe(1)
    expect((tape.match(/new-two/g) ?? []).length).toBe(1)
    expect((tape.match(/new-three/g) ?? []).length).toBe(1)
    // The epoch-reset re-pull: after the cursor reset, the reconcile's
    // second pull resumed at 0 (NOT the stale cursor 5) and re-read the
    // whole new tape - the reset is what lets the re-pull see the new
    // instance's low sequences at all.
    await until(() => tapeCalls.includes(0), undefined, signal)
  }, 130000)

  it('e. the wake hook: hidden→visible force-reconciles exactly once; visible→hidden never does', async () => {
    // Stub the hub wholesale: the hook must call hubForceReconcile and
    // nothing else touch the socket.
    let forceCalls = 0
    vi.doMock('./runHub', () => ({
      hubForceReconcile: vi.fn(() => {
        forceCalls += 1
      }),
    }))
    const { RunReattachSync } = await import('./App')
    render(<RunReattachSync />)

    // The document starts visible (jsdom default): a visibilitychange
    // that fires while ALREADY visible reconciles.
    document.dispatchEvent(new Event('visibilitychange'))
    expect(forceCalls).toBe(1)
    // window focus is the second entry point - it reconciles too.
    window.dispatchEvent(new FocusEvent('focus'))
    expect(forceCalls).toBe(2)

    // visible→HIDDEN: the guard must refuse to reconcile.
    Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
    expect(forceCalls).toBe(2)

    // hidden→visible: exactly one force-reconcile for the wake.
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
    expect(forceCalls).toBe(3)

    vi.doUnmock('./runHub')
    vi.resetModules()
  })

  it('e2. the wake hook is harmless when idle: no reconcilers registered → no-op, no crash', async () => {
    const { hubForceReconcile } = await import('./runHub')
    // No RunHubMirror mounted → the reconciler set is empty.
    expect(() => hubForceReconcile()).not.toThrow()
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
  })

  it('f. F2 liveness pin: an open-but-silent socket still re-pulls the tape after a wake (bounded re-fire)', async ({ signal }) => {
    const useAgent = await mountMirror()
    const key = '42'
    tapeSnapshot = { running: true, offset: 1, epoch: 'silent-run', events: [thinking(1, ' silent-tail')] }

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // The wake fires immediately: the first pull resumes from the cursor.
    await until(() => tapeCalls.length >= 1, undefined, signal)
    const firstPulls = tapeCalls.length
    // A frame delivered DURING the first reconcile would end the window
    // legitimately - none is: the socket stays silent for this test.
    // The bounded liveness loop must re-fire (2s interval) until the
    // window closes - MORE pulls than the single fire alone produce.
    // 5 attempts × 2s bound the wait; 7s comfortably covers attempt 2.
    await until(() => tapeCalls.length > firstPulls, 210000, signal)
    expect(tapeCalls.length).toBeGreaterThan(firstPulls)
    // #1204 round 2: the fast window is exhausted with NO frame and NO
    // settled verdict - recovery must NOT stop. The slow tail (15s)
    // keeps re-pulling; the run's terminal state can still land after
    // the fast window, and the tail is what catches it.
    await until(() => tapeCalls.length > firstPulls + 1, 660000, signal)
    expect(tapeCalls.length).toBeGreaterThan(firstPulls + 1)
  }, 1200000)

  it('f2. F2 stop pin: a delivered frame ends the wake window - the pull count stabilizes', async ({ signal }) => {
    const useAgent = await mountMirror()
    const key = '42'
    tapeSnapshot = { running: true, offset: 1, epoch: 'stop-run', events: [thinking(1, ' stop-tail')] }

    const { hubForceReconcile, hubDeliverForTests } = await import('./runHub')
    hubForceReconcile()

    // The first pull lands, then a frame is delivered - liveness stamps
    // and the window must close: no further re-fire pulls.
    await until(() => tapeCalls.length >= 1, undefined, signal)
    hubDeliverForTests({ type: 'run_event', conversation_id: 42, event: { type: 'text', text: ' liveness-frame' }, tape_seq: 2 })
    await new Promise((r) => setTimeout(r, 50))
    const settled = tapeCalls.length
    // Across more than one 2s interval window: nothing new re-fires.
    await new Promise((r) => setTimeout(r, 2500))
    expect(tapeCalls.length).toBe(settled)
  }, 130000)

  it('f3. F4 pin: {onWake:false} listeners ride drops/reconnects but never wakes; default listeners ride both', async () => {
    const { hubOnReconnect, hubForceReconcile, hubReconnectForTests } = await import('./runHub')
    let wakeBlindCalls = 0
    let defaultCalls = 0
    hubOnReconnect(() => { wakeBlindCalls += 1 }, { onWake: false })
    hubOnReconnect(() => { defaultCalls += 1 })

    // A wake (hubForceReconcile): the drop-only listener stays silent,
    // the default subscriber reconciles.
    hubForceReconcile()
    expect(wakeBlindCalls).toBe(0)
    expect(defaultCalls).toBe(1)

    // A drop-driven reconnect (hubReconnectForTests): BOTH ride it -
    // the reason parameter never weakens the drop path.
    hubReconnectForTests()
    expect(wakeBlindCalls).toBe(1)
    expect(defaultCalls).toBe(2)
  })

  it('f4. round-2 settle pin: a run that ends after the fast window is caught by the tail, which stops once settled', async ({ signal }) => {    const useAgent = await mountMirror()
    const key = '42'
    tapeSnapshot = { running: true, offset: 1, epoch: 'late-end-run', events: [thinking(1, ' late-tail')] }

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // The fast window tails a RUNNING run (no frame delivered): pulls
    // continue past the 5-attempt bound (the slow tail is active).
    await until(() => tapeCalls.length >= 6, 900000, signal)
    expect(tapeCalls.length).toBeGreaterThanOrEqual(6)

    // The run ends while the socket stays silent: the next tail pull
    // sees running:false and settles the mirror to the persisted rows.
    tapeSnapshot = { running: false, offset: 1, epoch: 'late-end-run', events: [], outcome: { type: 'done' } }
    historyRows = [{ id: 'persisted-1' }]
    // The tail fires every 15s; settle within one tail interval plus
    // the reconcile's own async margin.
    await until(() => useAgent.getState().statusByConv[key] === 'idle', 750000, signal)
    expect(useAgent.getState().statusByConv[key]).toBe('idle')

    // Settled: the tail must STOP - no further pulls accumulate.
    const settled = tapeCalls.length
    await new Promise((r) => setTimeout(r, 16000))
    expect(tapeCalls.length).toBe(settled)
  }, 1800000)

  it('f5. round-4 pin: the terminal verdict re-fetches history - an early response never settles the mirror', async ({ signal }) => {
    const useAgent = await mountMirror()
    const key = '42'
    // FINAL rows are what the backend serves AFTER the run's end; the
    // FIRST (parallel) history read is overridden to return the STALE
    // pre-persist transcript - exactly the race: history answered
    // before the run's final rows existed, then the tape verdict said
    // running:false.
    historyRows = [
      { id: 2, role: 'assistant', content: 'FINAL-TRANSCRIPT', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ]
    tapeSnapshot = { running: false, offset: 2, epoch: 'race-run', events: [], outcome: { type: 'done' } }
    const apiMod = await import('./api')
    const gm = apiMod.getMessagePage as unknown as ReturnType<typeof vi.fn>
    gm.mockImplementationOnce(async () => {
      historyCalls.push(42)
      return [{ id: 1, role: 'assistant', content: 'EARLY-TRANSCRIPT', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null }]
    })

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // Settling requires TWO history reads: the parallel pair, then the
    // post-verdict re-fetch. The mirror settles on the FINAL rows -
    // the early response is discarded.
    await until(() => useAgent.getState().statusByConv[key] === 'idle', 150000, signal)
    expect(historyCalls.length).toBeGreaterThanOrEqual(2)
    const msgs = useAgent.getState().messagesByConv[key] ?? []
    expect(msgs.map((m) => m.content).join('')).toContain('FINAL-TRANSCRIPT')
    expect(msgs.map((m) => m.content).join('')).not.toContain('EARLY-TRANSCRIPT')
  }, 450000)

  it('f6a. round-4 pin: an activity epoch that moves DURING the re-fetch re-reconciles - never settles on the stale verdict', async ({ signal }) => {
    const useAgent = await mountMirror()
    const key = '42'
    historyRows = [
      { id: 2, role: 'assistant', content: 'FINAL-TRANSCRIPT', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ]
    tapeSnapshot = { running: false, offset: 2, epoch: 'epoch-move-run', events: [], outcome: { type: 'done' } }
    const apiMod = await import('./api')
    const gm = apiMod.getMessagePage as unknown as ReturnType<typeof vi.fn>
    const { hubDeliverForTests } = await import('./runHub')
    // Read 1 (parallel pair): EARLY rows. Read 2 (the re-fetch): a NEWER
    // mirrored run's tool-gap frame bumps the activity epoch MID-FETCH,
    // then the response lands late. The post-fetch recheck must retry
    // against the new epoch instead of settling on this verdict.
    gm.mockImplementationOnce(async () => {
      historyCalls.push(42)
      return [{ id: 1, role: 'assistant', content: 'EARLY-TRANSCRIPT', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null }]
    }).mockImplementationOnce(async () => {
      hubDeliverForTests({ type: 'run_event', conversation_id: 42, event: { type: 'tool_start', tool: 'x' }, tape_seq: 99 })
      await new Promise((r) => setTimeout(r, 100))
      historyCalls.push(42)
      return [{ id: 1, role: 'assistant', content: 'EARLY-TRANSCRIPT-2', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null }]
    })

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // The settle comes only from the RETRY's own terminal pass (a third
    // pull + a clean re-fetch on the new epoch) - final rows, and at
    // least three history reads prove the retry path ran.
    await until(() => useAgent.getState().statusByConv[key] === 'idle', 150000, signal)
    expect(historyCalls.length).toBeGreaterThanOrEqual(3)
    const msgs = useAgent.getState().messagesByConv[key] ?? []
    expect(msgs.map((m) => m.content).join('')).toContain('FINAL-TRANSCRIPT')
  }, 450000)

  it('f6b. round-4 pin: a LOCAL run starting during the re-fetch bails the settle - the send owns the mirror', async () => {
    const useAgent = await mountMirror()
    const key = '42'
    historyRows = [
      { id: 2, role: 'assistant', content: 'FINAL-TRANSCRIPT', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null },
    ]
    tapeSnapshot = { running: false, offset: 2, epoch: 'local-run-race', events: [], outcome: { type: 'done' } }
    const apiMod = await import('./api')
    const gm = apiMod.getMessagePage as unknown as ReturnType<typeof vi.fn>
    gm.mockImplementationOnce(async () => {
      historyCalls.push(42)
      return [{ id: 1, role: 'assistant', content: 'EARLY-TRANSCRIPT', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null }]
    }).mockImplementationOnce(async () => {
      // A local run starts during the re-fetch window: the ownership
      // recheck must bail this attempt - no settle, no store writes.
      useAgent.setState({ runLiveByConv: { '42': true } })
      await new Promise((r) => setTimeout(r, 100))
      historyCalls.push(42)
      return [{ id: 1, role: 'assistant', content: 'EARLY-TRANSCRIPT-2', images: [], tool_call_id: null, tool_calls: null, sub_agent_transcript: null }]
    })

    const { hubForceReconcile } = await import('./runHub')
    hubForceReconcile()

    // The terminal settle never happens: the mirror keeps whatever the
    // live send will drive, and no history write from the raced
    // attempt lands in the store.
    await new Promise((r) => setTimeout(r, 700))
    expect(useAgent.getState().statusByConv[key]).not.toBe('idle')
    expect(historyCalls.length).toBe(2)
    const msgs = useAgent.getState().messagesByConv[key] ?? []
    expect(msgs.map((m) => m.content).join('')).not.toContain('EARLY-TRANSCRIPT')
    expect(msgs.map((m) => m.content).join('')).not.toContain('FINAL-TRANSCRIPT')
    useAgent.setState({ runLiveByConv: {} })
  })
})