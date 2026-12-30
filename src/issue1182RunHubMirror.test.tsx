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
type Frame = { type: string; conversation_id: number; event: Record<string, unknown>; tape_seq?: number }
let feed: Frame[] = []
let listeners: Array<(f: Frame) => void> = []
let subscribeCalls: number[] = []
let unsubscribeCalls: number[] = []

let reconcileCalls: Array<() => void> = []
// #1182 review round 11: the subscribe-ack feed (hubOnAck). Each test
// programs it; `emitAck` pushes an ack frame into every listener.
let ackListeners: Array<(f: { type: string; conversation_id: number; tape_cursor?: number }) => void> = []
function emitAck(frame: { type: string; conversation_id: number; tape_cursor?: number; epoch?: string }) {
  for (const l of [...ackListeners]) l(frame)
}
// What the mocked getAgentTape reports as `running` (per-conversation,
// covering interactive runs the agent rows never see).
let tapeRunning = false
// #1182 review round 14: the snapshot's pending ask_user registration
// (the mid-run subscriber's hydration source) - programmed per test.
let tapePendingQuestion: { call_id: string; args: Record<string, unknown> } | null = null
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
  hubIsSubscribed: vi.fn(() => false),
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
  hubOnAck: vi.fn((fn: (f: { type: string; conversation_id: number; tape_cursor?: number }) => void) => {
    ackListeners.push(fn)
    return () => {
      ackListeners = ackListeners.filter((f) => f !== fn)
    }
  }),
  // #1204 round 2: the mirror imports this wake-settle hook - the stub
  // must carry the FULL runHub surface the component graph pulls in
  // (a missing export surfaces as a throw inside startReconcile, not
  // as an import error).
  hubWakeSettled: vi.fn(),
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
    // #1455: the tail-only read the components use rides the same fixture
    // rows - the page fetch resolves the conversation's full fixture set
    // (the fixtures are small; the bound is invisible to them).
    getMessagePage: vi.fn(async (id: number) => historyRowsByConv[id] ?? []),
    // #1182 review round 2: the reconnect reconciler asks the tape poll
    // for the conversation's authoritative running flag. Each test
    // programs it via tapeRunning below.
    syncAgentMode: vi.fn(async () => ({})),
    getAgentTape: vi.fn(async (_cid: number, after = 0) => {
      tapeAttempts += 1
      tapeCalls.push(after)
      if (tapeFail) throw new Error('tape down')
      // #1182 review round 14: every served event rides its tape
      // sequence (scheduler._tape_append stamps tape_seq into the
      // stored event) - the client's drain records it into the
      // delivered-sequence dedup state. Fixtures that predate the
      // stamp get their sequence derived from the window's position,
      // exactly like the backend's clamp below.
      const windowStart = Math.max(
        0,
        Math.min(after, tapeOffset) - Math.max(0, tapeOffset - tapeEvents.length),
      )
      const served = tapeEvents.slice(windowStart)
      return {
        running: tapeRunning,
        offset: tapeOffset,
        pending_question: tapePendingQuestion,
        // #1182 review round 8: honor the resume offset - the backend
        // returns only events appended after `after`. A mock that
        // always returned the full array could never pin the offset
        // contract (a reconnect re-pulling from 0 would look identical
        // to a correct resume).
        // #1182 review round 11 (CodeRabbit): the backend's window is
        // CUMULATIVE - `after` indexes the sequence, not the array.
        // slice(after) on a 2-event array with after=3 returned
        // NOTHING, while the backend serves both events (its window
        // is [seq - len, seq), and after clamps into it).
        // #1182 review round 12 (CodeRabbit): the sequence is
        // tapeOffset (the cumulative counter the backend reports),
        // NOT tapeEvents.length - the retained window can be SHORTER
        // than the sequence (trimmed or partial fixtures), and the
        // window start is seq - len exactly like scheduler.py's
        // clamp. A fixture whose events stop before the sequence still
        // serves the events it retains (the backend serves its window
        // [seq - len, seq); the mock's fixtures keep the tail shape).
        events: served.map((ev, i) =>
          typeof (ev as { tape_seq?: unknown }).tape_seq === 'number'
            ? (ev as { tape_seq: number })
            : // #1182 review round 14: the sequence is CUMULATIVE (the
              // backend's counter never resets with the window) - a
              // fixture whose window starts mid-sequence must stamp
              // from the window's position, not from 1.
              { ...ev, tape_seq: tapeOffset - served.length + i + 1 },
        ),
      }
    }),
  }
})

/** Push one run_event frame into every registered mirror listener. */
function emit(
  conversationId: number,
  event: Record<string, unknown>,
  frameExtra?: { tape_seq?: number; epoch?: string },
) {
  for (const l of [...listeners]) {
    // #1182 review round 12: the tape sequence rides the FRAME (the
    // backend stamps it beside the event in the fan-out payload), not
    // inside the event object.
    l({ type: 'run_event', conversation_id: conversationId, event, ...frameExtra })
  }
}

describe('RunHubMirror (#1182)', () => {
  beforeEach(async () => {
    vi.mocked((await import('./runHub')).hubIsSubscribed).mockReturnValue(false)
    feed = []
    listeners = []
    subscribeCalls = []
    unsubscribeCalls = []
    reconcileCalls = []
    tapeRunning = false
    tapePendingQuestion = null
    tapeFail = false
    tapeAttempts = 0
    tapeEvents = []
    tapeOffset = 0
    tapeCalls = []
    ackListeners = []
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
      // #1182 review round 15: the shared delivered-sequence set - a
      // sequence claimed in one test must not refuse frames in the next.
      tapeDeliveredSeqs: {},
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

  it.each([true, false])('recovers interrupted text exactly once (later frame first: %s)', async (laterFirst) => {
    const useAgent = await mount()
    emit(42, { type: 'text', text: 'one ' }, { tape_seq: 1 })
    tapeRunning = true
    tapeOffset = 2
    tapeEvents = [{ type: 'text', text: 'one ' }, { type: 'text', text: 'two ' }]
    const third = () => emit(42, { type: 'text', text: 'three' }, { tape_seq: 3 })
    if (laterFirst) third()
    reconcileCalls[0]()
    await waitFor(() => expect(useAgent.getState().tapeContiguousSeq('42')).toBe(laterFirst ? 3 : 2))
    if (!laterFirst) third()
    const reply = () => useAgent.getState().messagesByConv['42'].map((m) => m.content).join('')
    expect(reply()).toBe('one two three')
    emit(42, { type: 'text', text: 'two ' }, { tape_seq: 2 })
    expect(reply()).toBe('one two three')
  })

  it('recovers a live tool and approval before the next socket event', async () => {
    const useAgent = await mount()
    tapeRunning = true
    tapeEvents = [
      { type: 'tool_start', name: 'read_file', call_id: 't' },
      { type: 'approval_request', name: 'read_file', call_id: 't', args: { path: 'x' } },
    ]
    tapeOffset = 2
    reconcileCalls[0]()
    await waitFor(() => expect(useAgent.getState().pendingApprovals['42']?.callId).toBe('t'))
    expect(useAgent.getState().messagesByConv['42'][0].toolCalls).toHaveLength(1)
  })

  it('renders a scheduled fire from the socket without waiting for a poll', async () => {
    const useAgent = await mount()
    useAgent.setState({ agents: [{ running: true, conversation_id: 42 }] as never })
    emit(42, { type: 'thinking', text: 'socket-first' }, { tape_seq: 1 })
    expect(useAgent.getState().tapeByConv['42']).toContain('socket-first')
    expect(tapeCalls).toEqual([])
  })

  it('mirrors a peer-note injection into a labeled user row (no echo)', async () => {
    // #1333 review round 5 (CodeRabbit): the mirror had no user_injected
    // handling - a peer note delivered mid-run rendered only after a
    // reload. The event lands with the peer stamp and NO local echo:
    // the mirror must append the labeled row itself.
    const useAgent = await mount()
    emit(42, {
      type: 'user_injected',
      id: 7,
      text: "[peer note from 'chat A'] schema changed",
      peer_note: { sender_conv_id: 3, sender_name: 'chat A' },
    })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      const row = msgs.find((m) => m.role === 'user')
      if (!row) throw new Error('peer-note row not appended yet')
      if (!row.meta?.peer_note) throw new Error('row lacks peer meta')
    })
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    const row = msgs.find((m) => m.role === 'user')
    expect(row?.content).toContain('schema changed')
    expect(row?.meta?.peer_note?.sender_name).toBe('chat A')
    // A plain (non-peer) injection carries no row on the mirror: the
    // queued-echo promotion is the initiating client's path.
    const before = msgs.length
    emit(42, { type: 'user_injected', id: 8, text: 'plain queued msg' })
    await new Promise((r) => setTimeout(r, 50))
    expect((useAgent.getState().messagesByConv['42'] ?? []).length)
      .toBe(before)
  })

  it('opens a new emission after a mid-run peer note (text -> note -> text)', async () => {
    // #1333 review round 6 (CodeRabbit): the mirror appended the peer-note
    // row but left curId on the pre-note emission - later text landed
    // ABOVE the note until a history reload. Event-level sequence:
    const useAgent = await mount()
    emit(42, { type: 'text', text: 'before ' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (msgs.map((m) => m.content).join('') !== 'before ') {
        throw new Error('first text not mirrored yet')
      }
    })
    emit(42, {
      type: 'user_injected',
      id: 9,
      text: "[peer note from 'chat A'] schema changed",
      peer_note: { sender_conv_id: 3, sender_name: 'chat A' },
    })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.role === 'user' && m.meta?.peer_note)) {
        throw new Error('peer-note row not appended yet')
      }
    })
    emit(42, { type: 'text', text: 'after' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('after'))) {
        throw new Error('post-note text not mirrored yet')
      }
    })
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    const noteIdx = msgs.findIndex((m) => m.role === 'user' && m.meta?.peer_note)
    const textIdx = msgs.findIndex((m) => m.content.includes('after'))
    // The response text lands BELOW the note, never on the pre-note row.
    expect(textIdx).toBeGreaterThan(noteIdx)
    expect(msgs[noteIdx - 1]?.content).toBe('before ')
    // The new emission row carries the narration-silence marker - the
    // initiating client owns the voice, the mirror never narrates.
    const marked = useAgent.getState().mirroredAssistantIds
    expect(marked).toContain(msgs[textIdx].id)
    expect(useAgent.getState().mirroredOwnerByConv[msgs[textIdx].id]).toBe('42')
  })

  it('uses mode-only sync while subscribed and recovers text after a fallback poll', async () => {
    const useAgent = await mount()
    const { AgentChatLiveFollow } = await import('./components')
    const { hubIsSubscribed } = await import('./runHub')
    const { syncAgentMode } = await import('./api')
    useAgent.setState({ agents: [{ running: true, conversation_id: 42 }] as never })
    vi.mocked(hubIsSubscribed).mockReturnValue(true)
    tapeRunning = true
    tapeOffset = 1
    tapeEvents = [{ type: 'text', text: 'during outage' }]
    vi.useFakeTimers()
    try {
      render(<AgentChatLiveFollow />)
      await vi.advanceTimersByTimeAsync(1000)
      expect(syncAgentMode).toHaveBeenCalled()
      expect(tapeCalls).toEqual([])
      vi.mocked(hubIsSubscribed).mockReturnValue(false)
      await vi.advanceTimersByTimeAsync(500)
      expect(tapeCalls).toEqual([0])
      vi.mocked(hubIsSubscribed).mockReturnValue(true)
      reconcileCalls[0]()
      await vi.advanceTimersByTimeAsync(0)
      expect(useAgent.getState().messagesByConv['42'].map((m) => m.content).join('')).toBe('during outage')
    } finally {
      vi.useRealTimers()
    }
  })

  it.each([false, true])('does not replay text already committed to history (live first: %s)', async (live) => {
    const useAgent = await mount()
    if (live) emit(42, { type: 'text', text: 'persisted' }, { tape_seq: 1 })
    historyRowsByConv[42] = [{ id: 11, role: 'assistant', content: 'persisted' }]
    const { getAgentTape } = await import('./api')
    vi.mocked(getAgentTape).mockResolvedValueOnce({
      running: true, offset: 2, persisted_text: { row_id: 11, seq: 1 },
      events: [{ type: 'text', text: 'persisted', tape_seq: 1 }, { type: 'text', text: 'tail', tape_seq: 2 }],
    })
    reconcileCalls[0]()
    await waitFor(() => expect(useAgent.getState().tapeContiguousSeq('42')).toBe(2))
    expect(useAgent.getState().messagesByConv['42'].map((m) => m.content).join('')).toBe('persistedtail')
  })

  it('restores a pending question and the running status for a mid-run subscriber', async () => {
    // #1182 review round 14 (CodeRabbit, "Restore an unanswered question
    // when a client subscribes mid-run"): the run was ALREADY waiting on
    // ask_user when this client subscribed - its cursor seeds past the
    // question's tool_start, the reducer never sees it, the server waits
    // for an answer this client cannot give, and the status reads idle.
    // The snapshot's pending_question hydrates the card (and the
    // running status) on the reconcile.
    const useAgent = await mount()
    tapeRunning = true
    tapePendingQuestion = {
      call_id: 'q1',
      args: { question: 'Deploy?', options: [{ label: 'Yes' }, { label: 'No' }] },
    }
    // The question's tool_start predates the subscription: the client
    // never saw it live. The reconcile is the only path that can know.
    reconcileCalls[0]()
    await waitFor(() => {
      const q = useAgent.getState().pendingQuestions['42']
      if (!q || q.callId !== 'q1') {
        throw new Error('the pending question was not restored')
      }
    })
    const q = useAgent.getState().pendingQuestions['42']
    expect(q.question).toBe('Deploy?')
    expect(q.options?.map((o) => o.label)).toEqual(['Yes', 'No'])
    // The fresh viewer's status reads the run's state, not idle.
    expect(useAgent.getState().statusByConv['42']).toBe('running-tool')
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
    // #1182 round 14: the frames carry their tape sequences (the
    // backend stamps every fanned-out event) - the delivered
    // watermark follows them, which is what the drain's dedup reads.
    emit(42, { type: 'thinking', text: 'mirror-written chunk' }, { tape_seq: 1 })
    emit(42, { type: 'tool_start', name: 'bash', call_id: 't1', args: { command: 'ls' } }, { tape_seq: 2 })
    const afterLive = useAgent.getState().tapeByConv['42'] ?? ''
    expect(afterLive).toContain('mirror-written chunk')
    expect(afterLive).toContain('bash ls')
    // The tape holds NOTHING the client has not seen (the backend
    // cursor equals what the socket delivered): the first drain pulls
    // with an empty answer. #1182 round 14: the backend's sequence is
    // 2 (the two events it recorded) - the empty response advances the
    // contiguous cursor only through the delivered run.
    tapeRunning = true
    tapeEvents = []
    tapeOffset = 2
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 50))
    const afterReconnect = useAgent.getState().tapeByConv['42'] ?? ''
    // The live-written chunks SURVIVED the first catch-up (the old
    // resetTape-while-pending would have erased them).
    expect(afterReconnect).toContain('mirror-written chunk')
    expect(afterReconnect).toContain('bash ls')
    expect(afterReconnect.split('mirror-written chunk').length - 1).toBe(1)
    expect(afterReconnect.split('bash ls').length - 1).toBe(1)
    // A second reconnect is resume-mode off the cursor: nothing new,
    // nothing appended, nothing lost. #1182 review round 15: the cursor is
    // the contiguous sequence this client DELIVERED - sequences 1 and 2
    // arrived on the socket BEFORE the first drain, so BOTH pulls ask for
    // after=2 ("last sequence consumed", sent as-is - never +1). This used
    // to pin [0, 3]: the first pull ignored what the socket had already
    // delivered, and the second asked for cursor+1, which told the backend
    // to skip sequence 3.
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 50))
    expect(tapeCalls).toEqual([2, 2])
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
    // it; the backend's sequence moved to 3). The frame CARRIES its
    // tape sequence (the backend stamps it at fan-out - #1182 review
    // round 12). #1182 round 14: the frame does NOT move the catch-up
    // cursor on its own - the cursor is the contiguous consumed offset,
    // and the second pull resumes from the first RESPONSE's offset.
    emit(42, { type: 'thinking', text: 'live between reconnects' }, { tape_seq: 3 })
    await new Promise((r) => setTimeout(r, 20))
    // The second reconnect: the retained window is the backend's own
    // shape - it INCLUDES the live event (the buffer is the append-only
    // ledger; the event the socket delivered is in it), and the
    // response reports the sequence PAST it.
    tapeEvents = [
      { type: 'thinking', text: 'first drain event' },
      { type: 'thinking', text: 'second drain event' },
      { type: 'thinking', text: 'live between reconnects' },
    ]
    tapeOffset = 3
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 50))
    // #1182 round 14: the second pull resumes from the cursor the
    // CONTIGUOUS rule set - the live frame's sequence (3) is the next
    // after the first drain's offset (2), so it extends the run and
    // the pull resumes from 4. The live event appears once regardless:
    // it was written from the socket, and any drain re-serving its
    // sequence would be dropped by the per-event dedup.
    expect(tapeCalls).toEqual([0, 3])
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    // The live event appears exactly once - the drain never re-delivered it.
    expect(tape.split('live between reconnects').length - 1).toBe(1)
    expect(tape.split('first drain event').length - 1).toBe(1)
    expect(tape.split('second drain event').length - 1).toBe(1)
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
    // The frame carries its tape sequence (the backend stamps it at
    // fan-out - #1182 review round 12). #1182 round 14: the frame
    // raises the DELIVERED watermark to 4 and the CONTIGUOUS cursor
    // follows it (4 is the sequence right after the first drain's
    // offset 3 - no gap), so the next pull resumes from 5 and the
    // window serves the new run's later events.
    emit(42, { type: 'thinking', text: 'new run opens' }, { tape_seq: 4 })
    await new Promise((r) => setTimeout(r, 20))
    // The second run's tape, in the backend's cumulative shape
    // (#1182 review round 11 + round 13, CodeRabbit): the retained
    // window is the NEW RUN's own events - the live event the socket
    // delivered ('new run opens', sequence 4) plus the two the buffer
    // recorded after it. The window is SHORTER than the sequence (3
    // events, offset 6), so the mock's cumulative clamp serves [4, 6)
    // for after=4 - exactly like scheduler.py's clamp shape.
    // #1182 review round 13 (CodeRabbit, "One part of the finding
    // remains"): the fixture is the NEW RUN's own window - rearm starts
    // the buffer fresh (scheduler.py keeps the cumulative sequence, the
    // events list is new), so the retained window holds ONLY the new
    // run's events. With the window SHORTER than the sequence (offset
    // 6, three retained events), the mock's clamp must serve the last
    // two events for after=4 - the exact shape the old fixture (which
    // kept the old run's three events too) never exercised.
    tapeEvents = [
      { type: 'thinking', text: 'new run opens' },
      { type: 'thinking', text: 'new run one' },
      { type: 'tool_start', name: 'bash', call_id: 't2', args: { command: 'pwd' } },
    ]
    tapeOffset = 6
    // #1182 round 14: the second run is LIVE again - the first run's
    // terminal frame settled the mirror, and a drain against a
    // running:false snapshot would take the FINISHED branch and drop
    // the new run's placeholder before its events drain.
    tapeRunning = true
    reconcileCalls[0]()
    await waitFor(() => {
      const tape = useAgent.getState().tapeByConv['42'] ?? ''
      if (!tape.includes('new run one')) {
        throw new Error('the new run events were starved by the stale offset')
      }
    })
    // #1182 round 14: the reconnect resumed from the CONTIGUOUS cursor
    // (4 - the live frame's sequence extended the run with no gap).
    // The window serves sequences 5-6; the response's offset (6, past
    // the new run's events) re-seeds the cursor for every later drain.
    expect(tapeCalls).toEqual([0, 4])
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    expect(tape).toContain('new run one')
    expect(tape).toContain('bash pwd')
    // #1182 review round 11: the chunk the mirror wrote LIVE (the
    // 'new run opens' frame above) appears exactly once - the drain
    // resumed from the response's cursor and never re-delivered it.
    expect(tape.split('new run opens').length - 1).toBe(1)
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
  // ---- #1182 review round 11 (CodeRabbit) -------------------------------


  it('the subscribe ack tip never seeds the catch-up cursor - a fresh client drains from 0 and dedup holds', async () => {
    // #1182 review round 14 (CodeRabbit, "Do not use the tape tip as a
    // new client's resume offset"): the ack's tape_cursor reports what
    // the SERVER recorded, not what this client received - seeding the
    // cursor from it skipped every event recorded before the
    // subscription. The ack is informational now: the first drain
    // pulls from 0, and the delivered-sequence dedup (the drained
    // events' tape_seq records join the live frames' watermark) keeps
    // the live-written chunk from being appended twice.
    const useAgent = await mount()
    // The backend already recorded the event BEFORE the subscription
    // (sequence 1): the mirror never saw it live - this is the
    // pre-subscription event the old tip-seed would have skipped.
    tapeRunning = true
    tapeEvents = [{ type: 'thinking', text: 'live before first drain' }]
    tapeOffset = 1
    // The subscribe ack arrives with the tip past the event - it must
    // NOT move the cursor.
    emitAck({ type: 'subscribed', conversation_id: 42, tape_cursor: 1 })
    // The ack triggers the reconcile: the drain pulls from 0 (the
    // contiguous cursor's start), recovers the event, and renders it.
    await waitFor(() => {
      const tape = useAgent.getState().tapeByConv['42'] ?? ''
      if (!tape.includes('live before first drain')) {
        throw new Error(`the pre-subscription event was skipped; tape: "${tape}"`)
      }
    })
    expect(tapeCalls).toContain(0)
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    expect(tape.split('live before first drain').length - 1).toBe(1)
  })

  it.each([
    ['unknown', 'original failure'],
    ['stopped', 'original failure'],
    ['error', 'latest failure'],
    ['done', null],
  ])('reconciles the error strip from outcome: %s', async (outcome, expected) => {
    const useAgent = await mount()
    emit(42, { type: 'error', message: 'original failure' })
    if (outcome !== 'unknown') {
      tapeEvents = [{ type: outcome, message: 'latest failure' }]
      tapeOffset = 1
    }
    reconcileCalls[0]()
    await waitFor(() => expect(useAgent.getState().statusByConv['42']).toBe('idle'))
    expect(useAgent.getState().errorByConv['42']).toBe(expected)
  })

  it('restores the latest failure even when only queued_autosend remains in the slice', async () => {
    const useAgent = await mount()
    const { getAgentTape } = await import('./api')
    vi.mocked(getAgentTape).mockResolvedValueOnce({
      running: false, offset: 2,
      outcome: { type: 'error', message: 'failure before handoff', tape_seq: 1 },
      events: [{ type: 'queued_autosend', tape_seq: 2 }],
    })
    useAgent.getState().claimTapeSeq('42', 1)
    useAgent.getState().setError('42', 'old failure')
    reconcileCalls[0]()
    await waitFor(() => expect(useAgent.getState().errorByConv['42']).toBe('failure before handoff'))
  })

  it('a mirrored error strip is cleared by the next run terminal frame', async () => {
    // #1182 review round 11 (CodeRabbit, "Clear the previous run's
    // error"): a mirrored error stores a message; the next run streams
    // and reaches idle WITHOUT clearing it - the local-send path that
    // clears the strip never runs on a mirror. The mirror's terminal
    // frame must clear the stored error on every non-error terminal.
    const useAgent = await mount()
    emit(42, { type: 'error', message: 'run one failed' })
    await waitFor(() => {
      if (useAgent.getState().errorByConv['42'] !== 'run one failed') {
        throw new Error('error not stored yet')
      }
    })
    // The next mirrored run streams and settles with done.
    emit(42, { type: 'text', text: 'run two working' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'thinking') {
        throw new Error('not thinking yet')
      }
    })
    emit(42, { type: 'done' })
    await waitFor(() => {
      if (useAgent.getState().errorByConv['42'] !== null) {
        throw new Error('the stale error strip survived the new run')
      }
    })
  })

  it('a mirrored model_call opens the row and clears a stale error', async () => {
    // #1182 review round 11 (CodeRabbit): a model_call can arrive
    // BEFORE the first row - it must open the mirrored placeholder
    // (marked for narration silence) and clear the previous run's
    // error strip, because the local-send clear never runs on a mirror.
    const useAgent = await mount()
    useAgent.setState({ errorByConv: { '42': 'stale error' } })
    emit(42, { type: 'model_call' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (msgs.length === 0) throw new Error('no row opened by model_call')
      if (!useAgent.getState().mirroredAssistantIds.includes(msgs[0].id)) {
        throw new Error('the model_call row is not mirror-marked')
      }
      if (useAgent.getState().errorByConv['42'] !== null) {
        throw new Error('the stale error survived the new run first frame')
      }
    })
  })

  it('a first-event frame that is NOT model_call also clears the stale error', async () => {
    // #1182 review round 12 (CodeRabbit, "the first-event case"): the
    // hub is a live tail - a subscriber can MISS the run's model_call
    // and receive text or tool_start FIRST. The first-live-event
    // branch must clear the previous run's error strip too (the
    // model_call branch's clear never runs), before any row settles.
    const useAgent = await mount()
    useAgent.setState({ errorByConv: { '42': 'stale error from run one' } })
    emit(42, { type: 'text', text: 'first frame of the new run' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (msgs.length === 0) throw new Error('no row opened by the first text frame')
      if (useAgent.getState().errorByConv['42'] !== null) {
        throw new Error('the stale error survived a non-model_call first frame')
      }
    })
    // The error was cleared BEFORE done: settle the run and re-check.
    emit(42, { type: 'done' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('not idle yet')
      }
      if (useAgent.getState().errorByConv['42'] !== null) {
        throw new Error('the stale error came back at done')
      }
    })
  })

  it('reconciles when the subscription becomes active without a drop', async () => {
    // #1182 review round 11 (CodeRabbit, "Reconcile when a conversation
    // is re-subscribed"): switching away from a chat whose run another
    // client finishes, then back, leaves a stale thinking status - the
    // socket never dropped, so the reconnect hook never fires. The
    // subscribe ack (the subscription becoming active) must reconcile.
    const useAgent = await mount()
    tapeRunning = false
    useAgent.setState({
      agents: [] as never,
      statusByConv: { '42': 'thinking' },
    })
    // The mount's own reconcile already settled this; re-establish the
    // stale state and fire the ack path (the re-subscribe case).
    useAgent.setState({ statusByConv: { '42': 'thinking' } })
    const placeholder = useAgent.getState().appendAssistantPlaceholder('42')
    expect(reconcileCalls.length).toBeGreaterThanOrEqual(1)
    emitAck({ type: 'subscribed', conversation_id: 42 })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('the ack reconcile did not settle the status')
      }
    })
    const msgs = useAgent.getState().messagesByConv['42'] ?? []
    expect(msgs.some((m) => m.id === placeholder)).toBe(false)
  })

  it('a stale settled snapshot never settles a newer mirrored run', async () => {
    // #1182 review round 11 (CodeRabbit, "Reject a settled snapshot"):
    // the tape request reports running:false for run A while the
    // history request is pending; another client starts run B and a
    // text frame opens B placeholder before the response applies.
    // Applying A snapshot would settle B as idle and loadHistory
    // would replace B row. The epoch fence must reject the stale
    // snapshot and reconcile again instead.
    const useAgent = await mount()
    tapeRunning = false
    // Hold the responses: resolve them only when the test says so.
    let releaseTape: (v: { running: boolean; offset: number; events: never[] }) => void
    const tapePromise = new Promise<{ running: boolean; offset: number; events: never[] }>((r) => {
      releaseTape = r
    })
    const { getAgentTape } = await import('./api')
    vi.mocked(getAgentTape).mockImplementationOnce(async () => tapePromise)
    // Fire the reconcile (the mount initial reconcile consumed the
    // first mock; this is a second, explicit attempt).
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 10))
    // While the snapshot is in flight, a NEW run text frame lands.
    emit(42, { type: 'text', text: 'new run B working' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'thinking') {
        throw new Error('run B not streaming yet')
      }
    })
    const bMsgs = useAgent.getState().messagesByConv['42'] ?? []
    const bRow = bMsgs[bMsgs.length - 1]
    expect(bRow).toBeDefined()
    // The production truth for the fence's re-reconcile: the tape now
    // reports the NEWER run as live (running:true). The stale snapshot
    // still answers running:false (run A finished) - that is the whole
    // point of the fence.
    tapeRunning = true
    // Now the stale snapshot answers: running:false (run A finished).
    releaseTape!({ running: false, offset: 0, events: [] })
    await new Promise((r) => setTimeout(r, 80))
    // The stale verdict was rejected: B is still streaming, its row
    // still in the buffer (loadHistory never replaced it). The fence's
    // re-reconcile asked the tape again and got running:true.
    expect(useAgent.getState().statusByConv['42']).toBe('thinking')
    expect((useAgent.getState().messagesByConv['42'] ?? []).some((m) => m.id === bRow!.id)).toBe(true)
  })

  it('a second reconcile cancels the first attempt retry loop', async () => {
    // #1182 review round 11 (CodeRabbit, "Cancel the previous
    // reconciliation"): the first reconnect schedules a retry (the
    // tape is down); a second reconcile starts before the retry
    // succeeds. The first loop must be cancelled - its pending
    // timer fires into a no-op and never writes to the store.
    // #1182 review round 14 (CodeRabbit, "Start two attempts in the
    // retry cancellation test"): the old shape never started the
    // FIRST attempt as a failing reconcile - mount() does not
    // reconcile, and the single reconcileCalls[0]() call was the
    // first attempt, not its replacement. The test now starts the
    // failing attempt, confirms it issued a request, starts its
    // replacement, and pins the exact request count across the
    // first timer's deadline.
    //
    // PURE fake timers: the wall-clock shape let real time leak into
    // the measurement window (waitFor polling burns ms), and the
    // replacement's own retry became indistinguishable from the
    // cancelled timer's fire. With the clock driven explicitly, every
    // pull is attributable to a named attempt.
    vi.useFakeTimers()
    try {
      const useAgent = await mount()
      tapeFail = true
      // Attempt 1: fails, schedules its retry (250 ms backoff).
      reconcileCalls[0]()
      await vi.advanceTimersByTimeAsync(0)
      expect(tapeAttempts).toBe(1)
      // Both attempts start at 250 ms backoff. Separate their deadlines
      // so a surviving obsolete timer cannot stand in for the replacement.
      await vi.advanceTimersByTimeAsync(100)
      reconcileCalls[0]()
      await vi.advanceTimersByTimeAsync(0)
      expect(tapeAttempts).toBe(2)
      await vi.advanceTimersByTimeAsync(150) // t=250: cancelled retry
      expect(tapeAttempts).toBe(2)
      await vi.advanceTimersByTimeAsync(100) // t=350: replacement retry
      expect(tapeAttempts).toBe(3)
      // The store never saw a write from a dead loop: the chat is
      // still unsettled (every attempt failed - unknown, never a
      // verdict).
      expect(useAgent.getState().statusByConv['42']).toBeUndefined()
    } finally {
      vi.useRealTimers()
    }
  })

  it('a live run keeps its mirrored placeholder across a reconcile merge', async () => {
    // #1182 review round 11 (CodeRabbit, "Preserve the current
    // placeholder when tape reports a live run"): a say-first mirror
    // holds a marked placeholder while the status is still idle. A
    // running:true reconcile used to wholesale-replace the buffer
    // (the store running-guard keys on the LOCAL status), drop the
    // placeholder, and orphan curId. The merge must carry the row.
    const useAgent = await mount()
    tapeRunning = true
    emit(42, { type: 'say', text: 'early briefing, run still live' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.say)) throw new Error('say not captured yet')
    })
    const rowId = (useAgent.getState().messagesByConv['42'] ?? [])
      .find((m) => m.say)!.id
    // Status still idle (a say-only mirror never sets one).
    expect(useAgent.getState().statusByConv['42']).toBeUndefined()
    tapeEvents = []
    tapeOffset = 0
    reconcileCalls[0]()
    await new Promise((r) => setTimeout(r, 50))
    // The row survived the merge, and the marker went with it.
    expect((useAgent.getState().messagesByConv['42'] ?? []).some((m) => m.id === rowId)).toBe(true)
    expect(useAgent.getState().mirroredAssistantIds).toContain(rowId)
    // And a later text frame still streams into it.
    emit(42, { type: 'text', text: 'late text after reconcile' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.id === rowId && m.content.includes('late text'))) {
        throw new Error('the late delta did not land on the preserved row')
      }
    })
  })

  it('a sidebar history load never drops a say-first mirrored placeholder', async () => {
    // #1182 review round 14 (CodeRabbit, "Preserve live mirrored rows
    // when the sidebar reloads history"): the store's running-guard
    // keys on the LOCAL status, and a say-first mirror sits at idle -
    // an ORDINARY sidebar history load (the poll's, not the mirror's)
    // replaced the buffer, dropped the marked placeholder, and every
    // later text frame targeted a removed id. The marked rows are
    // protected across every rebuild; the terminal settle releases
    // them (the releaseProtected load + the marker prune).
    const useAgent = await mount()
    emit(42, { type: 'say', text: 'early briefing, run still live' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.say)) throw new Error('say not captured yet')
    })
    const rowId = (useAgent.getState().messagesByConv['42'] ?? [])
      .find((m) => m.say)!
      .id
    expect(useAgent.getState().statusByConv['42']).toBeUndefined()
    // The sidebar's ordinary history load for 42 lands mid-run: its
    // rows carry the persisted user row but NOT the live placeholder.
    historyRowsByConv[42] = [
      { id: 7, role: 'user', content: 'the prompt that started the run', tool_calls: null },
    ]
    const { getMessages } = await import('./api')
    useAgent.getState().loadHistory(42, (await getMessages(42)) as never)
    // The placeholder survived the rebuild, marker and all.
    expect((useAgent.getState().messagesByConv['42'] ?? []).some((m) => m.id === rowId)).toBe(true)
    expect(useAgent.getState().mirroredAssistantIds).toContain(rowId)
    // And the live stream still reaches it.
    emit(42, { type: 'text', text: 'streamed after the sidebar load' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.id === rowId && m.content.includes('streamed after'))) {
        throw new Error('the delta did not land on the protected row')
      }
    })
    // The terminal settle releases the protection: the run's done frame
    // settles the status and its releaseProtected load replaces the tail
    // with the persisted rows; the marker goes with the removed row.
    emit(42, { type: 'done' })
    await waitFor(() => {
      if (useAgent.getState().mirroredAssistantIds.length !== 0) {
        throw new Error('marker not released by the terminal settle')
      }
    })
  })

  it('the finished reconcile does not clear another conversation marker', async () => {
    // #1182 review round 11 (CodeRabbit, "Do not clear another
    // conversation narration markers"): conversation 42 finished
    // reconcile used to clear the GLOBAL marker list - dropping the
    // marker of another conversation still mirroring a run, which
    // ChatPanel could then narrate. The clear is scoped to this
    // conversation markers.
    const useAgent = await mount()
    // Conversation 99 is mirroring a live run: its marker is registered.
    const foreignId = useAgent.getState().appendMirroredAssistantPlaceholder('99')
    useAgent.setState({
      messagesByConv: { '42': [], '99': [{ id: foreignId, role: 'assistant', content: 'B working' }] },
    })
    tapeRunning = false
    reconcileCalls[0]()
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'idle') {
        throw new Error('not settled yet')
      }
    })
    // 42 settle dropped only 42 markers (there are none); 99 marker survived.
    expect(useAgent.getState().mirroredAssistantIds).toContain(foreignId)
  })

  it('the owner map is pruned with the marker list on a history reload', async () => {
    // #1182 review round 11 (CodeRabbit, "Remove owner entries when
    // history removes their placeholders"): the old owner loop visited
    // only SURVIVING ids, so an id pruned from mirroredAssistantIds
    // kept its owner entry - and every later placeholder in the same
    // conversation copied the stale entry. Both collections are pruned
    // from the same retained-id set.
    const useAgent = await mount()
    const mirroredId = useAgent.getState().appendMirroredAssistantPlaceholder('42')
    expect(useAgent.getState().mirroredOwnerByConv[mirroredId]).toBe('42')
    // A history reload for 42 whose rows do not contain the placeholder:
    // the marker AND its owner entry go together.
    historyRowsByConv[42] = [
      { id: 1, role: 'user', content: 'hello', tool_calls: null },
      { id: 2, role: 'assistant', content: 'reply', tool_calls: null },
    ]
    const { getMessages } = await import('./api')
    const rows = (await getMessages(42)) as never
    // #1182 review round 14: the reload that REPLACES a mirrored tail
    // carries the mirror's settle verdict (releaseProtected) - the
    // marker and its owner entry go together. A plain reload keeps the
    // protection (a live mirror's tail survives every other load).
    useAgent.getState().loadHistory(42, rows, { releaseProtected: true })
    expect(useAgent.getState().mirroredAssistantIds).not.toContain(mirroredId)
    expect(useAgent.getState().mirroredOwnerByConv[mirroredId]).toBeUndefined()
    // The protection itself: a plain reload of the same conversation
    // keeps a live mirror's marked tail across the rebuild.
    const liveId = useAgent.getState().appendMirroredAssistantPlaceholder('42')
    useAgent.getState().loadHistory(42, rows)
    expect(useAgent.getState().mirroredAssistantIds).toContain(liveId)
    expect((useAgent.getState().messagesByConv['42'] ?? []).some((m) => m.id === liveId)).toBe(true)
  })

  it('a mirrored model_call does not narrate the previous run row', async () => {
    // #1182 review round 11 (CodeRabbit, "Require initiating ownership
    // before starting run narration"): a mirrored model_call sets the
    // streaming status before any mirrored row exists. The narration
    // effect must not arm on the PREVIOUS run unmarked, settled row -
    // the ownership guard keys on who owns the live run, not on the
    // last row id.
    const { ChatPanel } = await import('./components')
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
        queueMicrotask(() => src.onended?.())
        return src
      }
      decodeAudioData = async () => ({}) as AudioBuffer
    }
    useTts.setState({ enabled: true, ready: true, speaking: false, speakingMsgId: null, error: null })
    const useAgent = await mount()
    // The previous run persisted row: unmarked (it settled), and a
    // briefing that a stray narration would speak.
    useAgent.setState({
      messagesByConv: {
        draft: [],
        '42': [
          { id: 'u1', role: 'user', content: 'go' },
          { id: 'a1', role: 'assistant', content: 'Previous reply.', say: 'Previous briefing, all green.' },
        ],
      },
      statusByConv: {},
      runLiveByConv: {},
    })
    render(<ChatPanel />)
    // The new mirrored run FIRST frame is a model_call: status
    // thinking. The narration effect must stay silent for the previous
    // run row - this client owns no live run here.
    emit(42, { type: 'model_call' })
    await waitFor(() => {
      if (useAgent.getState().statusByConv['42'] !== 'thinking') {
        throw new Error('model_call did not set the status')
      }
    })
    await new Promise((r) => setTimeout(r, 300))
    expect(synthCalls.some((t) => t.includes('Previous briefing'))).toBe(false)
    useTts.getState().stop()
  })

  // #1182 review round 14 (CodeRabbit, "Keep tape sequence IDs scoped
  // to a backend instance"): the tape sequences are process-memory, so
  // a backend restart starts them at 0. A client whose watermarks came
  // from the OLD instance must reset both cursors on the epoch change
  // (frame or ack) - otherwise the new run's frames at or below the old
  // watermark are discarded and the run renders dead until a reload.
  it('a frame from a new backend epoch resets the stale watermarks', async () => {
    const useAgent = await mount()
    // The old instance's run delivered sequence 5 (the client's
    // watermark) under epoch A.
    emit(42, { type: 'text', text: 'old run text' }, { tape_seq: 5, epoch: 'A' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('old run text'))) {
        throw new Error('old frame not mirrored')
      }
    })
    // The backend restarted: epoch B, sequences start at 0 again. A
    // frame at sequence 2 must RENDER (the old watermark of 5 would
    // have discarded it) - the epoch reset runs before the dedup.
    emit(42, { type: 'text', text: 'new run text' }, { tape_seq: 2, epoch: 'B' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('new run text'))) {
        throw new Error('the new epoch frame was discarded')
      }
    })
    // The reset is one-time per epoch: the SAME epoch's later frames
    // still ride the dedup normally (a re-delivered sequence is
    // skipped, not appended twice).
    const before = (useAgent.getState().messagesByConv['42'] ?? [])
      .map((m) => m.content).join('')
    emit(42, { type: 'text', text: 'dup' }, { tape_seq: 2, epoch: 'B' })
    await new Promise((r) => setTimeout(r, 50))
    const after = (useAgent.getState().messagesByConv['42'] ?? [])
      .map((m) => m.content).join('')
    expect(after.split('dup').length - 1).toBe(before.split('dup').length - 1)
  })

  it('a subscribe ack from a new backend epoch resets before the reconcile', async () => {
    const useAgent = await mount()
    // Old instance: sequence 7 delivered under epoch A.
    emit(42, { type: 'text', text: 'old run text' }, { tape_seq: 7, epoch: 'A' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('old run text'))) {
        throw new Error('old frame not mirrored')
      }
    })
    // The socket re-subscribed and the backend answered from a NEW
    // instance (epoch B). The ack's epoch resets the cursors BEFORE
    // the reconcile's first drain, so the retained tape (sequence 1
    // onward) is pulled from the start instead of skipped past.
    tapeEvents = [{ type: 'thinking', text: 'retained event' }]
    tapeOffset = 1
    emitAck({ type: 'subscribed', conversation_id: 42, tape_cursor: 1, epoch: 'B' })
    await waitFor(() => {
      if (tapeCalls.join() !== '0') {
        throw new Error('the reconcile did not pull from 0: ' + tapeCalls.join())
      }
    })
  })

  // #1182 review round 14 (CodeRabbit, "The mirrored reply shows
  // without its triggering prompt during the run"): a mirrored run's
  // rows stream from the hub, but the turn's persisted rows (the
  // triggering prompt) live only on REST. The mirror pulls them once
  // per run so a second client never sees the reply without its prompt.
  it('a fresh viewer sees an active run without a pending question', async () => {
    const useAgent = await mount()
    tapeRunning = true
    reconcileCalls[0]()
    await waitFor(() => expect(useAgent.getState().statusByConv['42']).toBe('thinking'))
    expect(useAgent.getState().pendingQuestions['42']).toBeFalsy()
  })

  it('a delayed prompt cannot replace a locally owned row', async () => {
    const useAgent = await mount()
    const { getMessagePage } = await import('./api')
    let release!: () => void
    vi.mocked(getMessagePage).mockImplementationOnce(async () => {
      await new Promise<void>((resolve) => { release = resolve })
      return []
    })
    emit(42, { type: 'text', text: 'mirror' })
    const local = useAgent.getState().appendAssistantPlaceholder('42')
    useAgent.setState({ runLiveByConv: { '42': true } })
    release()
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(useAgent.getState().messagesByConv['42'].some((m) => m.id === local)).toBe(true)
  })

  it.each(['model_call', 'text'])('a mirrored run merges its triggering prompt after %s', async (first) => {
    historyRowsByConv[42] = [
      { id: 1, role: 'user', content: 'the triggering prompt' },
    ]
    const useAgent = await mount()
    if (first === 'model_call') emit(42, { type: 'model_call' })
    emit(42, { type: 'text', text: 'mirrored reply text' })
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.content.includes('mirrored reply text'))) {
        throw new Error('reply not mirrored yet')
      }
    })
    // The mid-run prompt pull lands: the triggering prompt is in the
    // buffer NEXT TO the mirrored reply (not replacing it).
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      if (!msgs.some((m) => m.role === 'user' && m.content.includes('the triggering prompt'))) {
        throw new Error('the triggering prompt never merged')
      }
      if (!msgs.some((m) => m.content.includes('mirrored reply text'))) {
        throw new Error('the merge dropped the mirrored reply')
      }
    })
  })

  // ---- #1182 review round 15: the cursor protocol (shared delivery state) ----

  it('the catch-up cursor is sent AS-IS: consuming 4 never makes the backend skip 5', async () => {
    // Thread 4901184266 (re-check, the off-by-one): the backend's `after`
    // means "LAST sequence consumed". The mirror used to send cursor+1, so
    // after delivering 1..4 it asked for after=5 - and the backend, which
    // serves everything AFTER `after`, skipped sequence 5.
    const useAgent = await mount()
    tapeRunning = true
    // The drain delivers sequences 1..4.
    tapeEvents = [1, 2, 3, 4].map((i) => ({ type: 'thinking', text: `ev-${i}` }))
    tapeOffset = 4
    emitAck({ type: 'subscribed', conversation_id: 42, tape_cursor: 4 })
    await waitFor(() => {
      if (!(useAgent.getState().tapeByConv['42'] ?? '').includes('ev-4')) throw new Error('not drained')
    })
    expect(useAgent.getState().tapeContiguousSeq('42')).toBe(4)
    tapeCalls.length = 0
    // The next pull: sequence 5 now exists. It MUST be fetched.
    tapeEvents = [3, 4, 5].map((i) => ({ type: 'thinking', text: `ev-${i}` }))
    tapeOffset = 5
    reconcileCalls[0]()
    await waitFor(() => {
      if (!(useAgent.getState().tapeByConv['42'] ?? '').includes('ev-5')) throw new Error('ev-5 was skipped')
    })
    // Sent as-is (4), NOT 5 - and 5 and only 5 was newly delivered.
    expect(tapeCalls).toEqual([4])
    expect(useAgent.getState().tapeByConv['42']?.split('ev-5').length - 1).toBe(1)
    expect(useAgent.getState().tapeContiguousSeq('42')).toBe(5)
  })

  it('a REST-first drain does not consume live text or approvals', async () => {
    const useAgent = await mount()
    tapeRunning = true
    tapeEvents = [{ type: 'text' }, { type: 'approval_request' }]
    tapeOffset = 2
    reconcileCalls[0]()
    await waitFor(() => expect(useAgent.getState().tapeContiguousSeq('42')).toBe(2))
    for (let i = 0; i < 2; i++) {
      emit(42, { type: 'text', text: 'live-delta' }, { tape_seq: 1 })
      emit(42, { type: 'approval_request', call_id: 'a', name: 'read_file' }, { tape_seq: 2 })
    }
    expect(useAgent.getState().pendingApprovals['42']?.callId).toBe('a')
    expect(useAgent.getState().messagesByConv['42'].map((m) => m.content).join('')).toBe('live-delta')
  })

  it('a live frame during catch-up does not discard the last retained copy of a gap', async () => {
    const useAgent = await mount()
    for (let seq = 1; seq <= 4; seq++) useAgent.getState().claimTapeSeq('42', seq)
    const { getAgentTape } = await import('./api')
    let release!: () => void
    vi.mocked(getAgentTape).mockImplementationOnce(async () => {
      await new Promise<void>((resolve) => { release = resolve })
      return { running: false, offset: 5, events: [{ type: 'thinking', text: 'missed-five', tape_seq: 5 }] }
    })
    reconcileCalls[0]()
    emit(42, { type: 'text', text: 'six' }, { tape_seq: 6 })
    tapeRunning = true
    tapeOffset = 6
    release()
    await waitFor(() => expect(tapeCalls.length).toBe(1))
    expect(tapeCalls).toEqual([6])
    expect(useAgent.getState().tapeByConv['42']).toContain('missed-five')
    expect(useAgent.getState().statusByConv['42']).toBe('thinking')
  })

  it('recovers tool output when live progress arrives before the missed tool_start', async () => {
    const useAgent = await mount()
    const { getAgentTape } = await import('./api')
    const start = { type: 'tool_start', call_id: 'a', name: 'bash', args: { command: 'echo hello' }, tape_seq: 1 }
    const progress = { type: 'tool_progress', call_id: 'a', name: 'bash', chunk: 'hello' }
    let release!: () => void
    vi.mocked(getAgentTape).mockImplementationOnce(async () => {
      await new Promise<void>((resolve) => { release = resolve })
      return { running: true, offset: 1, events: [start] }
    })

    // The first snapshot contains only the start. Any retry sees both events.
    tapeRunning = true
    tapeOffset = 2
    tapeEvents = [start, { ...progress, tape_seq: 2 }]
    reconcileCalls[0]()
    emit(42, progress, { tape_seq: 2 })
    release()

    await waitFor(() => {
      const rows = useAgent.getState().messagesByConv['42']
      const calls = rows.flatMap((row) => row.toolCalls ?? []).filter((call) => call.id === 'a')
      expect(calls.map((call) => call.output)).toEqual(['hello'])
    })
  })

  it('orders missed and live tool chunks before the result without replaying duplicates', async () => {
    const useAgent = await mount()
    const tool = { call_id: 'a', name: 'bash' }
    tapeRunning = true
    tapeOffset = 2
    tapeEvents = [
      { ...tool, type: 'tool_start' },
      { ...tool, type: 'tool_progress', chunk: 'one ' },
    ]
    reconcileCalls[0]()
    const progress = { ...tool, type: 'tool_progress', chunk: 'two' }
    emit(42, progress, { tape_seq: 3 })
    emit(42, progress, { tape_seq: 3 })
    emit(42, { ...tool, type: 'tool_result', result: 'done' }, { tape_seq: 4 })
    await waitFor(() => {
      const calls = useAgent.getState().messagesByConv['42'].flatMap((row) => row.toolCalls ?? [])
      expect(calls).toMatchObject([{ id: 'a', output: 'one two', result: 'done' }])
    })
  })

  it('a live answer closes the recovered ask_user call without leaving a pending card', async () => {
    const useAgent = await mount()
    const flashed = vi.fn()
    const unsubscribe = useAgent.subscribe((state) => {
      if (state.pendingQuestions['42']) flashed()
    })
    const tool = { call_id: 'question', name: 'ask_user' }
    tapeRunning = true
    tapeOffset = 1
    tapeEvents = [{ ...tool, type: 'tool_start', args: { question: 'Ready?' } }]
    reconcileCalls[0]()
    emit(42, { ...tool, type: 'tool_result', result: 'yes' }, { tape_seq: 2 })
    await waitFor(() => {
      const state = useAgent.getState()
      expect(state.messagesByConv['42'][0]?.toolCalls?.[0]?.result).toBe('yes')
      expect(state.pendingQuestions['42']).toBeFalsy()
    })
    unsubscribe()
    expect(flashed).not.toHaveBeenCalled()
  })

  it('a buffered approval request whose decision already arrived never flashes a pending card', async () => {
    // The mirrored REST-first ordering (the request recovered from REST
    // after the decision arrived live) passes - only the socket-BUFFERED
    // ordering failed: the catch-up held a missed tool_start, the socket
    // delivered the request and its decision during catch-up, and the
    // flush replayed the request WITHOUT the "already answered" set
    // restoreTail carries - store subscribers observed a transient pending
    // card whose decision was already in hand.
    const useAgent = await mount()
    const flashed = vi.fn()
    const unsubscribe = useAgent.subscribe((state) => {
      if (state.pendingApprovals['42']) flashed()
    })
    tapeRunning = true
    tapeOffset = 1
    tapeEvents = [{ call_id: '42', name: 'bash', type: 'tool_start' }]
    reconcileCalls[0]()
    emit(42, { type: 'approval_request', call_id: '42', name: 'bash' }, { tape_seq: 2 })
    emit(42, { type: 'approval_decision', call_id: '42' }, { tape_seq: 3 })
    await waitFor(() => {
      expect(useAgent.getState().tapeContiguousSeq('42')).toBe(3)
    })
    unsubscribe()
    expect(flashed).not.toHaveBeenCalled()
    expect(useAgent.getState().pendingApprovals['42']).toBeFalsy()
  })

  it('a live frame that jumps a gap never makes the drain drop the missed event', async () => {
    // Thread 4901184275 (re-check) + 4901184266 ("consume 4, miss 5,
    // receive live 6"): a single high-water mark became 6 when the live
    // frame landed, and the drain then refused the still-unseen 5. The
    // shared SET keeps the cursor at 4 and still accepts 5.
    const useAgent = await mount()
    tapeRunning = true
    tapeEvents = [1, 2, 3, 4].map((i) => ({ type: 'thinking', text: `ev-${i}` }))
    tapeOffset = 4
    emitAck({ type: 'subscribed', conversation_id: 42, tape_cursor: 4 })
    await waitFor(() => {
      if (!(useAgent.getState().tapeByConv['42'] ?? '').includes('ev-4')) throw new Error('not drained')
    })
    // Sequence 5 is recorded on the backend, but this client was offline
    // for it; sequence 6 arrives live as soon as the socket is back.
    tapeOffset = 6
    emit(42, { type: 'thinking', text: 'ev-6' }, { tape_seq: 6 })
    await waitFor(() => {
      if (!(useAgent.getState().tapeByConv['42'] ?? '').includes('ev-6')) throw new Error('ev-6 not rendered')
    })
    // The cursor is STILL 4 - 5 has not been delivered.
    expect(useAgent.getState().tapeContiguousSeq('42')).toBe(4)
    // Catch-up: the window holds 5 and 6 (the mock serves after the cursor).
    tapeCalls.length = 0
    tapeEvents = [4, 5, 6].map((i) => ({ type: 'thinking', text: `ev-${i}` }))
    reconcileCalls[0]()
    await waitFor(() => {
      if (!(useAgent.getState().tapeByConv['42'] ?? '').includes('ev-5')) throw new Error('ev-5 was dropped')
    })
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    expect(tape.split('ev-5').length - 1).toBe(1)   // the missed event recovered
    expect(tape.split('ev-6').length - 1).toBe(1)   // and NOT appended twice
    expect(tapeCalls).toEqual([4])
    emit(42, { type: 'thinking', text: 'ev-5' }, { tape_seq: 5 })
    expect(useAgent.getState().tapeByConv['42']).toBe(tape)
    expect(tape.split('ev-4').length - 1).toBe(1)   // nor anything before the gap
    expect(useAgent.getState().tapeContiguousSeq('42')).toBe(6)
  })

  it('a tape response from a new epoch that was requested with the OLD cursor re-fetches from 0', async () => {
    // Thread 4901184262 (re-check at 02:24): frame and ack paths reset the
    // cursors, but a SNAPSHOT from the new instance - requested with the
    // previous instance's cursor - was applied as-is: an empty slice, and
    // the retained events were never fetched. Reproduced on b4904794: 1
    // request, cursor 6, 0 of 3 events rendered.
    const useAgent = await mount()
    // ---- Epoch A: the client is caught up through 5 via a REST drain ----
    tapeEvents = [1, 2, 3, 4, 5].map((i) => ({ type: 'thinking', text: `A-${i}` }))
    tapeOffset = 5
    tapeRunning = false
    emitAck({ type: 'subscribed', conversation_id: 42, tape_cursor: 5, epoch: 'epoch-A' })
    await waitFor(() => {
      if (!(useAgent.getState().tapeByConv['42'] ?? '').includes('A-5')) throw new Error('epoch A not drained')
    })
    expect(useAgent.getState().tapeContiguousSeq('42')).toBe(5)
    // ---- The backend restarts: epoch B's tape holds seq 1..3 ----
    tapeCalls.length = 0
    tapeEvents = [1, 2, 3].map((i) => ({ type: 'thinking', text: `B-${i}` }))
    tapeOffset = 3
    tapeRunning = true
    const api = await import('./api')
    const baseTape = vi.mocked(api.getAgentTape).getMockImplementation()!
    vi.mocked(api.getAgentTape).mockImplementation(async (cid: number, after = 0) => {
      const r = await baseTape(cid, after)
      return { ...r, epoch: 'epoch-B' } as never
    })
    // The socket reconnects BEFORE epoch B's ack: the request carries epoch
    // A's cursor (5) -> the new backend's short tape serves nothing.
    reconcileCalls[0]()
    await waitFor(() => {
      const tape = useAgent.getState().tapeByConv['42'] ?? ''
      for (const m of ['B-1', 'B-2', 'B-3']) if (!tape.includes(m)) throw new Error('epoch B events not rendered: ' + m)
    })
    // The stale-cursor request went out, AND a re-fetch from 0 followed.
    expect(tapeCalls[0]).toBe(5)
    expect(tapeCalls).toContain(0)
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    for (const m of ['B-1', 'B-2', 'B-3']) expect(tape.split(m).length - 1).toBe(1)
    // The delivered set was rebuilt for the new instance.
    expect(useAgent.getState().tapeContiguousSeq('42')).toBe(3)
  })

  it('scheduled history merges beside a live mirror but never replaces local rows', async () => {
    const useAgent = await mount()
    const { AgentChatLiveFollow } = await import('./components')
    useAgent.setState({ agents: [{ running: true, conversation_id: 42 }] as never })
    emit(42, { type: 'model_call' })
    await new Promise((resolve) => setTimeout(resolve, 0)) // first prompt pull finished
    const mirrored = useAgent.getState().mirroredAssistantIds[0]
    historyRowsByConv[42] = [{ id: 9, role: 'user', content: 'new scheduled history' }]
    const poll = render(<AgentChatLiveFollow />)
    const messages = () => useAgent.getState().messagesByConv['42']
    await waitFor(() => expect(messages().some((m) => m.content === 'new scheduled history')).toBe(true))
    expect(messages().some((m) => m.id === mirrored)).toBe(true)
    const local = useAgent.getState().appendAssistantPlaceholder('42')
    useAgent.setState({ runLiveByConv: { '42': true } })
    poll.unmount()
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(messages().some((m) => m.id === local)).toBe(true)
  })

  it.each(['poll', 'mirror'])('renders the scheduled final drain once when %s finishes first', async (first) => {
    const useAgent = await mount()
    const { AgentChatLiveFollow } = await import('./components')
    const api = await import('./api')
    const getTape = vi.mocked(api.getAgentTape)
    const base = getTape.getMockImplementation()!
    useAgent.setState({ agents: [{ running: true, conversation_id: 42 }] as never })
    tapeRunning = true
    const poll = render(<AgentChatLiveFollow />)
    await waitFor(() => expect(tapeAttempts).toBe(1))
    emit(42, { type: 'thinking', text: 'socket-first' }, { tape_seq: 1 })
    expect(useAgent.getState().tapeByConv['42']).toContain('socket-first')
    tapeEvents = [
      { type: 'thinking', text: 'socket-first' },
      { type: 'tool_result', name: 'bash', result: 'last-result' },
    ]
    tapeOffset = 2
    tapeRunning = false
    const releases: Array<() => void> = []
    const hold: typeof api.getAgentTape = async (...args) => {
      const response = base(...args)
      await new Promise<void>((resolve) => releases.push(resolve))
      return response
    }
    getTape.mockImplementationOnce(hold).mockImplementationOnce(hold)
    poll.unmount() // cleanup issues the final poll
    useAgent.setState({ agents: [] })
    reconcileCalls[0]()
    expect(releases).toHaveLength(2)
    const i = first === 'poll' ? 0 : 1
    releases[i]()
    await waitFor(() => expect(useAgent.getState().tapeByConv['42']).toContain('last-result'))
    releases[1 - i]()
    await new Promise((resolve) => setTimeout(resolve, 0))
    const tape = useAgent.getState().tapeByConv['42'] ?? ''
    expect(tape.split('socket-first')).toHaveLength(2)
    expect(tape.split('last-result')).toHaveLength(2)
  })
})
