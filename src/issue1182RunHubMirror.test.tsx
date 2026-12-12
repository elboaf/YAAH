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

// Controllable hub feed; each test programs it.
type Frame = { type: string; conversation_id: number; event: Record<string, unknown> }
let feed: Frame[] = []
let listeners: Array<(f: Frame) => void> = []
let subscribeCalls: number[] = []
let unsubscribeCalls: number[] = []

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
  hubResetForTests: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const orig = await importOriginal<typeof import('./api')>()
  return {
    ...orig,
    getMessages: vi.fn(async () => []),
  }
})

/** Push one run_event frame into every registered mirror listener. */
function emit(conversationId: number, event: Record<string, unknown>) {
  for (const l of [...listeners]) {
    l({ type: 'run_event', conversation_id: conversationId, event })
  }
}

describe('RunHubMirror (#1182)', () => {
  beforeEach(() => {
    feed = []
    listeners = []
    subscribeCalls = []
    unsubscribeCalls = []
  })

  afterEach(() => {
    cleanup()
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
      runLiveByConv: {},
      tapeByConv: {},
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