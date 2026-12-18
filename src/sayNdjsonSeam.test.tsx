// Issue #230, re-pinned on the hub channel (#1203): the say event's
// pass-through from the wire to the component/state layer. The turn POST
// returns immediately; every event arrives on the hub WebSocket, so this
// drives the REAL send path against a fake fetch + a scripted hub feed and
// asserts say events arrive intact. The NDJSON reader (line parsing,
// malformed-line propagation, chunk reassembly) died with the response
// stream - the hub delivers parsed frames, so those pins are gone with
// it; what remains is the say pass-through itself.
//
// Run: npx vitest run src/sayNdjsonSeam.test.tsx
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, fireEvent, waitFor } from '@testing-library/react'
import { useAgent } from './store'
import { Composer } from './components'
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

// Mock everything EXCEPT the hub feed machinery — the send path under
// test is real; the hub socket is stubbed (the test script drives it).
vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getConfig,
  createConversation,
  listConversations,
  getMessages,
  getAgentTape,
}))

describe('say pass-through on the hub channel (#230, #1203)', () => {
  let fetchMock: ReturnType<typeof vi.spyOn>

  beforeEach(() => {
    vi.restoreAllMocks()
    hubResetForTests()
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
    })
    // #1203: the turn POST answers immediately; the run's events arrive
    // on the hub (scripted below, after the send subscribes).
    fetchMock = vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/agent/')) {
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
  })

  /** Script one run's hub frames: each frame is delivered as a hub
   *  run_event frame for the conversation, in order. */
  const scriptRun = async (events: Array<Record<string, unknown>>, convId = 42) => {
    // The send subscribes AFTER the POST resolves; deliver the frames on
    // the next ticks so the subscription is live by then.
    for (const ev of events) {
      await new Promise((r) => setTimeout(r, 0))
      const frame = { type: 'run_event', conversation_id: convId, event: ev }
      // Drive the hub's listener registry directly: the socket layer is
      // stubbed in tests (no real WebSocket), so the feed is the frame
      // dispatch itself.
      hubDeliverForTests(frame)
    }
  }

  it('delivers a say event through the hub to the component layer', async () => {
    render(<Composer />)

    const box = screen_textarea()
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The send is in flight (POST answered, following the hub). Feed the
    // run's events; the say pass-through must land intact.
    void scriptRun([
      { type: 'text', text: 'Visible answer.' },
      { type: 'say', text: 'Briefing through the wire.' },
      { type: 'done' },
    ])

    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      const asst = msgs.find((m) => m.role === 'assistant')
      expect(asst?.say).toBe('Briefing through the wire.')
    })
    // The tag-free chat body must not gain the briefing as text. Text
    // deltas ride the rAF-coalesced buffer (#279): give one frame so the
    // 'done' flush below lands in the store before the read.
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      const asst0 = msgs.find((m) => m.role === 'assistant')
      expect(asst0?.content).toBe('Visible answer.')
    })
    const asst = (useAgent.getState().messagesByConv['42'] ?? []).find(
      (m) => m.role === 'assistant',
    )
    expect(asst?.content).toBe('Visible answer.')
    expect(fetchMock).toHaveBeenCalled()
  })
})

function screen_textarea(): HTMLElement {
  // The composer renders a Lexical contentEditable div ([role="textbox"]),
  // not a <textarea>. querySelector('textarea') returns null once mounted.
  return document.querySelector('[role="textbox"]') as unknown as HTMLElement
}
