// #1477 review (re-check, the bot's demand): the composer path of the
// dictate-before-approve handshake, with a DIFFERING pick. The card-level
// tests dispatch the approve themselves; this one drives the REAL
// Composer's Enter handler: it routes the dictated text to the card
// (yaah-round-dictate), waits for the applied report, and only then fires
// the approve on a setTimeout(0) macrotask - the post-commit synchronization
// point under test. The transcript is "Myself": a bare label that DIFFERS
// from row 1's recommendation ("VM harness"), so a stale (pre-dictation)
// approve listener would submit the OLD picks - the payload assertion
// below fails on exactly that regression.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useAgent } from './store'
import { AskRoundCard, Composer } from './components'
import { hubResetForTests } from './runHub'
import { typeIntoComposer } from './composer/testUtils'

const { getConfig, createConversation, listSkills, listAvailableModels } = vi.hoisted(() => ({
  getConfig: vi.fn(),
  createConversation: vi.fn(),
  listSkills: vi.fn(),
  listAvailableModels: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  getConfig,
  createConversation,
  listSkills,
  listAvailableModels,
}))

const fetchMock = vi.fn()

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

const ROUND = {
  callId: 'r1',
  question: '',
  options: [],
  round: [
    {
      question: 'Test on the VM harness?',
      options: [{ label: 'VM harness', description: 'isolated' }, { label: 'Myself', description: 'fast' }],
      recommended: 'VM harness',
    },
    {
      question: 'Commit directly?',
      options: [{ label: 'Yes' }, { label: 'No' }],
      recommended: '1',
    },
  ],
  convKey: '7',
}

afterEach(() => {
  vi.unstubAllGlobals()
  fetchMock.mockReset()
  hubResetForTests()
  useAgent.setState({
    conversationId: null,
    statusByConv: {},
    messagesByConv: {},
    pendingQuestions: {},
    pendingApprovals: {},
    pendingPlanApprovals: {},
  })
})

describe('composer handshake with a differing pick (#1477 re-check)', () => {
  it('Enter on a dictated differing pick submits the APPLIED answer through the composer path', async () => {
    getConfig.mockResolvedValue({})
    createConversation.mockResolvedValue({ id: 7 })
    listSkills.mockResolvedValue({ skills: [] })
    listAvailableModels.mockResolvedValue({ providers: {}, active_provider: null })
    useAgent.setState({ conversationId: 7, statusByConv: { '7': 'thinking' } })
    // A FRESH Response per call: the api() helper reads the body, and a
    // shared Response would be "already read" on a second POST.
    fetchMock.mockImplementation(async () => jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)

    // The store entry the Composer reads for the pending round; the card
    // retires it through setPendingQuestion on a successful submit.
    useAgent.setState({ pendingQuestions: { '7': ROUND } })

    render(<Composer />)
    render(<AskRoundCard pending={ROUND} />)

    // The composer's Enter path: type the differing pick, press Enter.
    // The Composer dispatches yaah-round-dictate and waits for the card's
    // applied report before firing the approve (setTimeout macrotask).
    const box = screen.getByLabelText('Message the agent') as HTMLDivElement
    await typeIntoComposer(box, 'Myself')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The submit lands through the composer's handshake - not a manual
    // approve dispatch. The Composer mounts probe fetches too (config,
    // skills), so the assertion targets the ANSWER endpoint: exactly ONE
    // answer POST fires.
    const answerCalls = () =>
      fetchMock.mock.calls.filter(([u]) => String(u).includes('/api/conversations/7/answer'))
    await waitFor(() => expect(answerCalls()).toHaveLength(1))
    const [url, init] = answerCalls()[0]
    const body = JSON.parse((init as RequestInit).body as string)
    expect(body.call_id).toBe('r1')
    // The APPLIED answer, not the pre-dictation picks: "Myself" differs
    // from row 1's recommendation, so a stale approve listener (the
    // setTimeout(0) firing before the React commit that re-subscribes)
    // would submit "VM harness" here and fail this assertion.
    expect(JSON.parse(body.answer)).toEqual([
      { question: 'Test on the VM harness?', answer: 'Myself', changed: true },
      { question: 'Commit directly?', answer: 'No', changed: false },
    ])
  })
})
