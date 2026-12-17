// Regression (#460): queued messages handed back at run end must land in the
// conversation THAT RAN — never open a new chat, never ride into whatever
// chat the composer has switched to.
//
// The production sequence this pins:
//  1. The user types into the DRAFT (new-chat screen) and sends. `send`
//     creates the conversation, adopts it, and POSTs the turn (#1203:
//     the POST returns immediately; the run's events arrive on the hub).
//  2. The run ends with items still queued; the backend emits
//     `queued_autosend` on the hub, and send's `finally` hands them to
//     `drainQueueOnEnd`.
//  3. The drain re-enters `send` — but through the closure captured by the
//     FIRST render (where `conversationId` was still null, because the
//     composer sat on the draft when the component mounted). Before the fix,
//     that closure resolved its destination from render-time state and took
//     the `createConversation` branch: a SECOND chat was born with the
//     queued message as its first turn.
//
// The fix pins an explicit `target` (the drained conversation id) onto the
// hand-off send, and resolves the target's workspace from the conversation's
// own row (via the convWorkspaceCache the sidebar feeds) instead of the
// active workspace at drain time.
//
// #1203: the turn script is hub-driven — each POST is recorded and answered
// immediately; the test delivers the run's events on the hub feed, ending
// with the queued_autosend hand-off (then a done, mirroring the backend's
// run-end order).
//
// Run: npx vitest run src/queueDrainTarget.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const turnCalls: Array<{ cid: number; message: string; workspace: string }> = []
let createConversationCalls = 0

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  // #1203: the turn POST itself is REAL (postAgentTurn) — the fetch spy
  // below records its body; the hub feed drives the run's events.
  return {
    ...actual,
    getConfig: vi.fn(async () => ({})),
    getContext: vi.fn(async () => ({ context_tokens: null, context_window: null, context_model: null })),
    getGitInfo: vi.fn(async () => ({ info: {} })),
    getConversation: vi.fn(async (id: number) => ({
      id,
      title: 'first',
      workspace: 'C:/w/a',
      created_at: '',
      updated_at: '',
    })),
    listConversations: vi.fn(async () => []),
    updateAgentModelEffort: vi.fn(async () => ({})),
    updateConversation: vi.fn(async () => ({})),
    createConversation: vi.fn(async (title: string) => {
      createConversationCalls += 1
      // The queued drain must never file a new conversation: record EVERY
      // call and return 7. The second call IS the regression (asserted
      // below) — #1203: the drain's send runs BEFORE the first turn's
      // finally unsubscribes (followRunToTerminal is still waiting), so a
      // thrown error here would be swallowed by that race; the count
      // assertion is the honest signal.
      return { id: 7 }
    }),
  }
})

import { getConversation } from './api'
import { ChatPanel } from './components'
import { convWorkspaceCache, useAgent } from './store'
import { hubResetForTests, hubDeliverForTests } from './runHub'
import { typeIntoComposer } from './composer/testUtils'

/** Deliver one run's hub frames for conversation 7, one macrotask apart. */
const scriptRun = async (events: Array<Record<string, unknown>>) => {
  for (const ev of events) {
    await new Promise((r) => setTimeout(r, 0))
    hubDeliverForTests({ type: 'run_event', conversation_id: 7, event: ev })
  }
}

/** Send the draft turn, then script the run that hands an item back. */
const sendFirstTurn = async (box: HTMLElement) => {
  await typeIntoComposer(box, 'first')
  fireEvent.keyDown(box, { key: 'Enter' })
  await waitFor(() => expect(turnCalls.length).toBe(1))
  void scriptRun([
    { type: 'queued_autosend', items: [{ id: 1, text: 'follow up' }] },
    { type: 'done' },
  ])
  await waitFor(() => expect(turnCalls.length).toBe(2))
}

beforeEach(() => {
  turnCalls.length = 0
  createConversationCalls = 0
  convWorkspaceCache.clear()
  convWorkspaceCache.set('7', 'C:/w/a')
  hubResetForTests()
  vi.mocked(getConversation).mockReset()
  useAgent.setState({
    conversationId: null,
    messagesByConv: { draft: [] },
    statusByConv: {},
    queueEchoByConv: {},
    pendingQuestions: {},
    pendingApprovals: {},
    pendingPlanApprovals: {},
    errorByConv: {},
    draftDestination: null,
    draftScope: null,
    // #1229 review round 12: the live listener claims each frame's
    // sequence in the shared tape lane - a stale lane from a previous
    // test would make the gap check fire on this test's unstamped
    // frames (the catch-up would wait on a tape that never arrives).
    tapeDeliveredSeqs: {},
    runLiveByConv: {},
  })
  vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const u = String(input)
    // #1229 review round 16 (CodeRabbit minor): the custody-accept
    // guard below covers BOTH accept routes - the blanket
    // handoff-accept AND the round-16 batch-matched
    // handoff-accept-batch (its body carries the drained items;
    // recording it as a turn would masquerade a drained follow-up as
    // this test's own send). 'handoff-accept' is a PREFIX of
    // 'handoff-accept-batch', so the single includes() already
    // excludes both.
    if (u.includes('/api/agent/') && !u.includes('handoff-accept') && !u.includes('/agents/tape')) {
      // #1203: record the turn's destination, answer immediately. The
      // caller (the real postAgentTurn) only needs a 2xx. The custody
      // accept (#1229) rides the same prefix but is NOT a turn - the
      // round-8 singular route fix made it match this spy, and its
      // empty-body record masqueraded as a drained turn.
      const m = u.match(/\/api\/agent\/(\d+)/)
      const cid = m ? Number(m[1]) : -1
      const body = JSON.parse(String(init?.body ?? '{}'))
      turnCalls.push({ cid, message: body.message ?? '', workspace: body.workspace ?? '' })
      return new Response(JSON.stringify({ run_started: true }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    }
    if (u.includes('/agents/tape')) {
      // #1229 review round 12: the terminal catch-up polls the tape;
      // an unmocked answer fails the shape check and the reconcile
      // retries forever (the wait never resolves, the drain never
      // fires). Answer the settled shape the backend returns for a
      // finished run with nothing retained. The turn POST answers
      // run_started - the wait then resolves on the first poll.
      return new Response(JSON.stringify({
        running: false, offset: 0, events: [], outcome: { type: 'done' },
        pending_question: null, handoff_items: [],
      }), { status: 200, headers: { 'content-type': 'application/json' } })
    }
    if (u.includes('/api/conversations/')) {
      // #1229 review round 12: the terminal catch-up's reconcile reads
      // the persisted rows; an unmocked answer fails the JSON check and
      // the reconcile retries for the full 5s window (the drain fires
      // late). Answer the empty-row shape.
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
  convWorkspaceCache.clear()
})

describe('end-of-run queue drain targets the conversation that ran (#460)', () => {
  it('a drain from a draft-born run never opens a second chat — it continues conversation 7', async () => {
    render(<ChatPanel />)
    const box = await screen.findByLabelText('Message the agent')
    await sendFirstTurn(box)

    expect(createConversationCalls).toBe(1)
    // The draft turn uses the active workspace (historical #94 behavior);
    // in this test the store's active workspace is the '' default.
    expect(turnCalls[0]).toEqual({ cid: 7, message: 'first', workspace: '' })
    // The drained item: same conversation, its own message and workspace —
    // not the active workspace (which the user may have switched mid-run).
    expect(turnCalls[1].cid).toBe(7)
    expect(turnCalls[1].message).toBe('follow up')
    expect(turnCalls[1].workspace).toBe('C:/w/a')
  })

  it('the drain resolves the workspace from the conversation row, not the active workspace', async () => {
    render(<ChatPanel />)
    const box = await screen.findByLabelText('Message the agent')
    await sendFirstTurn(box)
    // convWorkspaceCache holds C:/w/a for conversation 7 while the store's
    // active workspace sat elsewhere (untouched default here) — the drained
    // turn must use the conversation's own workspace.
    expect(turnCalls[1].workspace).toBe('C:/w/a')
  })

  it('a cache MISS awaits the conversation row before draining (never the active workspace)', async () => {
    // CodeRabbit nitpick: the miss path (getConversation fetch) ran in no
    // test. Empty the cache; resolveSendTargetAsync must await the row and
    // resolve the conversation's OWN workspace — not fall back to the
    // active workspace while the fetch is in flight.
    convWorkspaceCache.clear()
    render(<ChatPanel />)
    const box = await screen.findByLabelText('Message the agent')
    await sendFirstTurn(box)
    expect(turnCalls[1].cid).toBe(7)
    expect(turnCalls[1].workspace).toBe('C:/w/a')
  })

  it('a STALLED row lookup times out — the drain proceeds, it never hangs', async () => {
    // CodeRabbit major on a1d0199: a cache miss awaited getConversation
    // unbounded — a stalled request would park queued sends and echo
    // clearing forever. The lookup is capped (4s); the drained turn then
    // carries the active-workspace fallback and the backend re-resolves
    // the authoritative workspace from its own conversation row anyway.
    // The inner waitFor allows the full 4 s stall cap; the test timeout
    // must exceed it (8 s) or a slower worker fails a passing test
    // (#964 round: +2 settings-card tests pushed this over 5 s on CI).
    convWorkspaceCache.clear()
    // Stall EVERY lookup: an earlier scope fetch consumes a once-mock, so
    // the drain's own call must be the stalled one regardless of ordering.
    vi.mocked(getConversation).mockImplementation(() => new Promise(() => {}))
    render(<ChatPanel />)
    const box = await screen.findByLabelText('Message the agent')
    await typeIntoComposer(box, 'first')
    fireEvent.keyDown(box, { key: 'Enter' })
    await waitFor(() => expect(turnCalls.length).toBe(1))
    void scriptRun([
      { type: 'queued_autosend', items: [{ id: 1, text: 'follow up' }] },
      { type: 'done' },
    ])
    await waitFor(() => expect(turnCalls.length).toBe(2), { timeout: 8000 })
    expect(turnCalls[1].cid).toBe(7)
    expect(turnCalls[1].workspace).toBe('')
    // #1229 review round 16 (CodeRabbit minor): the drain is
    // SINGLE-cUSTODY - the batch accept + the drain ref's
    // delete-then-fire mean a second batch install (a snapshot still
    // carrying the same items) cannot re-fire the prompts. After a
    // quiet period past the stall cap, the count must still be 2.
    await new Promise((r) => setTimeout(r, 300))
    expect(turnCalls.length).toBe(2)
  }, 12000)
})
