// Regression: the live stream handler must create the ToolCall row on
// tool_start. b1f4629 (ponytail #539, 2026-10-28) accidentally dropped the
// startToolCall() call from the tool_start branch: every auto-approved tool
// result then arrived with no matching call row, finishToolCall matched
// nothing, and the result was silently dropped — live chips, results, and
// the #401 inline generate_image artwork all vanished mid-run (only the
// model's plain-text narration of "saved to ai-images/…" remained). Reload
// from history still worked, which is why the #401 DOM tests kept passing.
//
// #1203: the run's events arrive on the hub (the POST returns
// immediately), so the runs are scripted through the hub's test feed
// (sayNdjsonSeam pattern) and the finished generate_image call is
// asserted to render inline in the live buffer.
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, fireEvent, waitFor, cleanup } from '@testing-library/react'
import { useAgent } from './store'
import { Composer, MessageView } from './components'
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

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getConfig,
  createConversation,
  listConversations,
  getMessages,
  getAgentTape,
}))

/** Deliver one run's hub frames for conversation 77, one macrotask apart
 *  (the send subscribes after the POST resolves; the frames land after). */
const scriptRun = async (events: Array<Record<string, unknown>>) => {
  for (const ev of events) {
    await new Promise((r) => setTimeout(r, 0))
    hubDeliverForTests({ type: 'run_event', conversation_id: 77, event: ev })
  }
}

const genResult = {
  images: ['generate_image/regression-test.png'],
  path: 'ai-images/regression-test.png',
  saved_to: 'ai-images/regression-test.png',
  display: 'inline',
  width: 1024,
  height: 1024,
}

describe('live tool_start creates the call row (b1f4629 regression)', () => {
  let fetchMock: ReturnType<typeof vi.spyOn>

  beforeEach(() => {
    cleanup()
    vi.restoreAllMocks()
    hubResetForTests()
    getConfig.mockResolvedValue({})
    createConversation.mockResolvedValue({ id: 77 })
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
    fetchMock = vi.spyOn(window, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const u = String(input)
      if (u.includes('/api/agent/')) {
        // #1203: the turn POST answers immediately; the run's events
        // arrive on the hub (scripted per test).
        return new Response(JSON.stringify({ run_started: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      }
      return new Response(JSON.stringify([]), { status: 200 })
    })
  })

  it('a generate_image result lands on a live call and renders inline', async () => {
    render(<Composer />)
    const box = document.querySelector('[role="textbox"]') as unknown as HTMLElement
    await typeIntoComposer(box, 'make an image')
    fireEvent.keyDown(box, { key: 'Enter' })
    void scriptRun([
      { type: 'text', text: 'Rendering your image.' },
      { type: 'tool_start', name: 'generate_image', call_id: 'call_gen1', args: { prompt: 'test card' } },
      { type: 'tool_result', name: 'generate_image', call_id: 'call_gen1', result: genResult },
      { type: 'text', text: 'Here it is.' },
      { type: 'done' },
    ])

    // The result must attach to the live call row (finishToolCall matches
    // by call id — no started row, no result).
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['77'] ?? []
      const asst = msgs.find((m) => m.role === 'assistant')
      const tc = asst?.toolCalls?.find((t) => t.id === 'call_gen1')
      expect(tc?.result).toBeTruthy()
    })

    // #401 contract: the finished inline call renders the artwork in the
    // live buffer, not just after a history reload.
    const msgs = useAgent.getState().messagesByConv['77'] ?? []
    const asst = msgs.find((m) => m.role === 'assistant')!
    const { container } = render(<MessageView msg={asst} />)
    const img = container.querySelector('img[alt="generated image"]')
    expect(img).toBeTruthy()
    expect(img!.getAttribute('src')).toContain(
      '/api/images/generate_image/regression-test.png',
    )
    void fetchMock
  })

  it('renders a FAILED spawn_agent as a tool row, not an answered question', async () => {
    // Backend errors a spawn before emitting sub_agent_spawned (unknown
    // agent type, empty prompt): the call row never grows a subAgent, and
    // the message-level anchor branch used to fall through to
    // QuestionAnchor — rendering the error as an "answered question" card.
    render(<Composer />)
    const box = document.querySelector('[role="textbox"]') as unknown as HTMLElement
    await typeIntoComposer(box, 'delegate nothing')
    fireEvent.keyDown(box, { key: 'Enter' })
    void scriptRun([
      { type: 'tool_start', name: 'spawn_agent', call_id: 'call_sp1', args: { agent_type: 'bogus', prompt: '' } },
      { type: 'tool_result', name: 'spawn_agent', call_id: 'call_sp1', result: { error: 'unknown agent type: bogus' } },
      { type: 'done' },
    ])

    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['77'] ?? []
      const asst = msgs.find((m) => m.role === 'assistant')
      const tc = asst?.toolCalls?.find((t) => t.id === 'call_sp1')
      expect(tc?.result).toBeTruthy()
      expect((tc!.result as { error?: string }).error).toContain('bogus')
    })

    const msgs = useAgent.getState().messagesByConv['77'] ?? []
    const asst = msgs.find((m) => m.role === 'assistant')!
    const { container } = render(<MessageView msg={asst} />)
    // The error text must be reachable via the audit expander, and no
    // question card may render for a spawn call.
    const expander = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('spawn_agent'),
    )
    expect(expander).toBeTruthy()
    fireEvent.click(expander!)
    expect(container.textContent).toContain('unknown agent type')
    expect(container.textContent).not.toContain('✓ answered')
    void fetchMock
  })
})
