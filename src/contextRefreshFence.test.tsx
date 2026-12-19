// #1245 / CodeRabbit #768: the context re-reads must never let a LATE
// response overwrite a NEWER update.
//
// Three places re-read the context endpoint asynchronously: the `done`
// handler (settle the chip at turn end), the `error`/`stopped` handlers
// (same settle for a turn that did not complete), and the usage tick's
// window-resolution fallback. All are async, so a slow answer can resolve
// AFTER a newer turn's usage tick -- and the old code wrote it
// unconditionally, so the chip would jump back to a stale cost/token count.
//
// #1203: the run's events arrive on the hub (the POST returns
// immediately), so the turn is scripted through the hub's test feed. This
// drives the REAL Composer + real hub listener + real store, holds the
// context response open, then lets a newer usage tick land first and
// asserts the late response does NOT clobber it.
//
// Run: npx vitest run src/contextRefreshFence.test.tsx
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, fireEvent, waitFor } from '@testing-library/react'
import { useAgent } from './store'
import { Composer, ChatPanel } from './components'
import { hubResetForTests, hubDeliverForTests } from './runHub'
import { typeIntoComposer } from './composer/testUtils'

const { getConfig, createConversation, listConversations, getMessages, getAgentTape } =
  vi.hoisted(() => ({
    getConfig: vi.fn(),
    createConversation: vi.fn(),
    listConversations: vi.fn(),
    getMessages: vi.fn(),
    getAgentTape: vi.fn(),
  }))

// Mock everything EXCEPT streamAgentTurn (and getContext, which we control
// per-test by holding its response open) so the stream seam stays real.
vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getConfig,
  createConversation,
  listConversations,
  getMessages,
  getAgentTape,
}))

/** A JSON Response with the content-type the real API helper requires --
 * without it `api()` treats the body as a non-JSON page and throws. */
function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  })
}

function ndjsonResponse(chunks: string[]): Response {
  const encoder = new TextEncoder()
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const c of chunks) controller.enqueue(encoder.encode(c))
      controller.close()
    },
  })
  return new Response(stream, { status: 200 })
}

/** Deferred context responses: resolve them by hand, in any order. */
let pendingContext: Array<{
  resolve: (v: unknown) => void
  body: { context_tokens: number; context_window: number | null; context_model: string | null; cost_spent: number | null; completion_tokens_total: number | null }
}> = []

function screen_textarea(): HTMLElement {
  // The composer renders a Lexical contentEditable div ([role="textbox"]),
  // not a <textarea>. The fallback <textarea> only shows before the editor
  // mounts, so querySelector('textarea') would return null once mounted.
  return document.querySelector('[role="textbox"]') as unknown as HTMLElement
}

/** Script one run's hub frames: each event is delivered as a hub
 *  run_event frame for conversation 42, one macrotask apart (the send
 *  subscribes after the POST resolves; the frames land after that). */
const scriptRun = async (events: Array<Record<string, unknown>>) => {
  for (const ev of events) {
    await new Promise((r) => setTimeout(r, 0))
    hubDeliverForTests({ type: 'run_event', conversation_id: 42, event: ev })
  }
}

describe('#1245 context refresh is generation-fenced', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    hubResetForTests()
    pendingContext = []
    getConfig.mockResolvedValue({})
    createConversation.mockResolvedValue({ id: 42 })
    listConversations.mockResolvedValue([])
    getMessages.mockResolvedValue([])
    getAgentTape.mockResolvedValue({ events: [], next: 0 })
    useAgent.setState({
      conversationId: null,
      statusByConv: {},
      messagesByConv: {},
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
      contextByConv: {},
    })
    vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/agent/')) {
        // #1203: the turn POST answers immediately; the run's events
        // arrive on the hub (scripted per test).
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      if (u.includes('/context')) {
        // Hold this response open; the test resolves it by hand.
        return new Promise<Response>((resolve) => {
          pendingContext.push({
            resolve: (v) => resolve(jsonResponse(v)),
            body: {
              context_tokens: 0,
              context_window: null,
              context_model: null,
              cost_spent: null,
              completion_tokens_total: null,
            },
          })
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('a late context re-read does not overwrite a newer usage tick', async () => {
    // Turn 1: usage tick sets cost 0.50 and a known window, then done fires
    // the (held) context re-read. The frames follow the send (the send
    // subscribes on the adopted conversation), so they are scripted AFTER
    // the Enter - one macrotask each, so the subscription is live first.
    render(<Composer />)
    const box = screen_textarea()
    await typeIntoComposer(box, 'first')
    fireEvent.keyDown(box, { key: 'Enter' })
    void scriptRun([
      { type: 'usage', usage_tokens: 1000, model: 'm', cost_spent: 0.5 },
      { type: 'done' },
    ])

    await waitFor(() => {
      expect(useAgent.getState().contextByConv['42']?.cost).toBeCloseTo(0.5)
    })
    // Seed the sticky window so turn 2 takes the no-refetch path.
    await waitFor(() => expect(pendingContext.length).toBeGreaterThan(0))
    // Turn 1's own in-flight requests: these are the ones that will resolve
    // LATE, with the older total.
    const staleRequests = pendingContext.splice(0)

    // Turn 2: a newer usage tick raises the session total to 0.60.
    void scriptRun([
      { type: 'usage', usage_tokens: 2000, model: 'm', cost_spent: 0.6 },
      { type: 'done' },
    ])
    await typeIntoComposer(box, 'second')
    fireEvent.keyDown(box, { key: 'Enter' })

    await waitFor(() => {
      expect(useAgent.getState().contextByConv['42']?.cost).toBeCloseTo(0.6)
    })

    // Now turn 1's held responses finally resolve with the OLDER total.
    // They must be discarded: a late answer may never undo a newer update.
    for (const p of staleRequests) {
      p.resolve({
        context_tokens: 1000,
        context_window: 200000,
        context_model: 'm',
        cost_spent: 0.50,
        completion_tokens_total: 10,
      })
    }
    await new Promise((r) => setTimeout(r, 50))

    const ctx = useAgent.getState().contextByConv['42']
    expect(ctx?.cost).toBeCloseTo(0.6) // newer value survives
    expect(ctx?.tokens).toBe(2000)
  })

  it('the mount-time context load cannot overwrite a newer usage tick', async () => {
    // Open an EXISTING conversation whose window is already known: the
    // sticky-window path makes the turn's usage tick write through the
    // store without a second context read, so the only held read is the
    // mount effect's own.
    useAgent.setState({
      conversationId: 42,
      contextByConv: {
        '42': { tokens: 100, window: 200000, model: 'm', cost: 0.1, completionTokens: 0 },
      },
    })
    render(<ChatPanel />)
    await waitFor(() => expect(pendingContext.length).toBeGreaterThan(0))
    const staleMountReads = pendingContext.splice(0)

    // A turn lands while the mount read is still in flight: its usage tick
    // raises the session total to 0.60 in the store.
    const box = screen_textarea()
    void scriptRun([
      { type: 'usage', usage_tokens: 2000, model: 'm', cost_spent: 0.6 },
      { type: 'done' },
    ])
    await typeIntoComposer(box, 'hello')
    fireEvent.keyDown(box, { key: 'Enter' })
    await waitFor(() => {
      expect(useAgent.getState().contextByConv['42']?.cost).toBeCloseTo(0.6)
    })

    // The mount read finally answers with the OLDER total. It must be
    // discarded: the tick that landed while it was in flight is newer.
    for (const p of staleMountReads) {
      p.resolve({
        context_tokens: 100,
        context_window: 200000,
        context_model: 'm',
        cost_spent: 0.1,
        completion_tokens_total: 0,
      })
    }
    await new Promise((r) => setTimeout(r, 50))

    const ctx = useAgent.getState().contextByConv['42']
    expect(ctx?.cost).toBeCloseTo(0.6) // newer tick survives
    expect(ctx?.tokens).toBe(2000)
  })
})
