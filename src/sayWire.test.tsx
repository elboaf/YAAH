// Regression (#226): the say wire contract. Since #66 the backend emits
// `{"type": "say", "text": "<briefing>"}` on the agent stream, but the
// Composer's stream handler read `ev.say` — a field that never existed on
// the wire — so every briefing was captured as '' and (a) the #207
// "show <say> emissions in chat" line could never render and (b) live TTS
// always fell back to the heuristic first/last-sentence read. This test
// drives the REAL Composer handler against the REAL wire shape (#1203:
// the events arrive as hub frames, not a response stream) and pins the
// contract: the briefing lands on the message, the tag stays out of the
// chat body.
//
// Run: npx vitest run src/sayWire.test.tsx
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, fireEvent, screen, waitFor } from '@testing-library/react'
import { useAgent } from './store'
import { Composer } from './components'
import { hubResetForTests, hubDeliverForTests } from './runHub'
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
  // The real /api/skills fetch answers the test's generic JSON page
  // ({run_started:...}), whose body has no .skills array - pin the list.
  listSkills,
  // Same reason as listSkills: pin the model probe to a real shape so
  // the picker's byProvider map is never undefined.
  listAvailableModels,
}))

describe('say wire contract (#226)', () => {
  beforeEach(() => {
    hubResetForTests()
    getConfig.mockResolvedValue({})
    createConversation.mockResolvedValue({ id: 42 })
    listSkills.mockResolvedValue({ skills: [] })
    listAvailableModels.mockResolvedValue({ providers: {}, active_provider: null })
    useAgent.setState({
      conversationId: null,
      statusByConv: {},
      messagesByConv: {},
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
    })
    // #1203: the turn POST answers immediately; the events arrive on the
    // hub. Only /api/agent/<id> is touched by this test — everything else
    // answers an empty page.
    vi.spyOn(window, 'fetch').mockImplementation(async () => {
      return new Response(JSON.stringify({ run_started: true }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    })
  })

  it('captures the briefing from {"type":"say","text":...} onto the message', async () => {
    render(<Composer />)

    const box = screen.getByLabelText('Message the agent') as HTMLDivElement
    await typeIntoComposer(box, 'do the thing')
    fireEvent.keyDown(box, { key: 'Enter' })

    // The draft is adopted as conversation 42 before the POST resolves;
    // the hub listener subscribes on that path. Deliver the run's frames
    // on the next ticks so the subscription is live by then.
    const frames = [
      { type: 'text', text: 'Visible answer.' },
      { type: 'say', text: 'Fixed the wire, tests next.' },
      { type: 'done' },
    ]
    void (async () => {
      for (const ev of frames) {
        await new Promise((r) => setTimeout(r, 0))
        hubDeliverForTests({ type: 'run_event', conversation_id: 42, event: ev })
      }
    })()

    // The handler captured the re-homed key, so the live buffer lives
    // there. The send path is async (createConversation resolves first),
    // so wait for the hub frames to have been applied.
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      const asst = msgs.find((m) => m.role === 'assistant')
      expect(asst?.say).toBe('Fixed the wire, tests next.')
    })
    // Text deltas ride the rAF-coalesced buffer (#279): give the 'done'
    // flush a frame so the content read below sees the settled text.
    await waitFor(() => {
      const msgs = useAgent.getState().messagesByConv['42'] ?? []
      const asst = msgs.find((m) => m.role === 'assistant')
      expect(asst?.content).toBe('Visible answer.')
    })
    const asst = (useAgent.getState().messagesByConv['42'] ?? []).find(
      (m) => m.role === 'assistant',
    )
    expect(asst?.content).toBe('Visible answer.')
  })
})
