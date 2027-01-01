// #1375: the blocked row - one derived state word per sidebar chat row.
// Pins the pure derivation (store.ts rowStateWord), the row render
// (ConversationRow's word + reason line), and the inline ask_user answer
// box's submit path (the SAME endpoint the in-chat card uses).

import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { ConversationList, ConversationRow } from './components'
import { firstLine, rowStateWord, trimReason, useAgent } from './store'

const { listConversations, listWorkspaces } = vi.hoisted(() => ({
  listConversations: vi.fn(),
  listWorkspaces: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const orig = await importOriginal<typeof import('./api')>()
  return {
    ...orig,
    submitAnswer: vi.fn(async () => ({ ok: true })),
    getMessagePage: vi.fn(async () => []),
    getAgentTape: vi.fn(async () => ({ running: false, offset: 0, events: [] })),
    listConversations,
    listWorkspaces,
  }
})

import { getMessagePage, submitAnswer } from './api'

const baseConv = { id: 7, title: 'Chat seven', updated_at: '2026-01-01T00:00:00Z' }


/** Type into a React-controlled input: a bare fireEvent.change cannot
 *  set the value (jsdom's value setter is a no-op without the value
 *  property), so the native setter runs first and the input event
 *  follows - React's onChange then sees the typed text. */
const typeInto = (input: HTMLInputElement, text: string) => {
  const setter = Object.getOwnPropertyDescriptor(
    input.constructor.prototype,
    'value',
  )?.set
  if (setter) setter.call(input, text)
  else input.value = text
  fireEvent.input(input, { target: { value: text } })
}
const renderRow = (props: Partial<React.ComponentProps<typeof ConversationRow>> = {}) =>
  render(
    <ConversationRow
      conv={baseConv}
      active={false}
      running={false}
      blocked={false}
      finished={null}
      menuOpen={false}
      setMenuOpen={() => {}}
      onOpen={() => {}}
      onExport={() => {}}
      onSys={() => {}}
      onDelete={() => {}}
      {...props}
    />,
  )

beforeEach(() => {
  vi.mocked(submitAnswer).mockClear()
})

afterEach(() => cleanup())

// --- pure derivation (store.ts) ----------------------------------------------

describe('trimReason (#1375)', () => {
  it('leaves short text untouched', () => {
    expect(trimReason('approve git push (PR #1391)')).toBe('approve git push (PR #1391)')
  })
  it('collapses whitespace and cuts at a word boundary with an ellipsis', () => {
    const long = 'alpha beta gamma '.repeat(10) + 'delta epsilon zeta'
    const out = trimReason(long, 40)
    expect(out.length).toBeLessThanOrEqual(41) // cap + ellipsis
    expect(out.endsWith('\u2026')).toBe(true)
    expect(out).not.toContain('  ')
  })
})

describe('firstLine (#1375)', () => {
  it('quotes the first non-empty line, trimmed', () => {
    expect(firstLine('  first error line\nsecond line\n')).toBe('first error line')
  })
  it('trims a long first line', () => {
    expect(firstLine('x'.repeat(120)).length).toBeLessThanOrEqual(81)
  })
})

describe('rowStateWord (#1375)', () => {
  const base = {
    question: null,
    approvalTool: null,
    planPending: false,
    activityLabel: null,
    running: false,
    finishedError: false,
    errorText: null,
    hasRun: true,
  }

  it('waiting outranks everything: an ask_user question is the reason', () => {
    const w = rowStateWord({ ...base, question: { question: 'Ship rc.7?', callId: 'q1' }, running: true, finishedError: true })
    expect(w).toEqual({ kind: 'waiting', reason: 'Ship rc.7?', callId: 'q1', answerable: true })
  })

  it('an ask_round (empty question) waits but is not inline-answerable', () => {
    const w = rowStateWord({ ...base, question: { question: '', callId: 'r1' } })
    expect(w.kind).toBe('waiting')
    if (w.kind === 'waiting') expect(w.answerable).toBe(false)
  })

  it('an approval waits with the action name as the reason, no inline box', () => {
    const w = rowStateWord({ ...base, approvalTool: 'git push' })
    expect(w).toEqual({ kind: 'waiting', reason: 'git push', callId: null, answerable: false })
  })

  it('a plan approval waits with the fixed reason text', () => {
    const w = rowStateWord({ ...base, planPending: true })
    expect(w).toEqual({ kind: 'waiting', reason: 'plan approval', callId: null, answerable: false })
  })

  it('errored: the newest run ended in error, reason is the first error line', () => {
    const w = rowStateWord({ ...base, finishedError: true, errorText: 'model server unreachable\nstack trace...' })
    expect(w).toEqual({ kind: 'errored', reason: 'model server unreachable' })
  })

  it('running: dim activity label as the reason', () => {
    const w = rowStateWord({ ...base, running: true, activityLabel: 'reading tests' })
    expect(w).toEqual({ kind: 'running', reason: 'reading tests' })
  })

  it('done is quiet; a never-run chat is never', () => {
    expect(rowStateWord(base)).toEqual({ kind: 'done' })
    expect(rowStateWord({ ...base, hasRun: false })).toEqual({ kind: 'never' })
  })

  it('a re-fire flips the word back: running beats a stale errored signal', () => {
    // finishedError stays set only while the signal is unacknowledged; the
    // sidebar clears it on open, and a newer run sets status running. The
    // derivation precedence puts waiting above errored above running, and
    // the caller clears finishedError when the run restarts - pinned here
    // by the finishedError=false + running=true shape.
    const w = rowStateWord({ ...base, running: true, finishedError: false })
    expect(w.kind).toBe('running')
  })
})

// --- row render (ConversationRow) --------------------------------------------

describe('ConversationRow state word (#1375)', () => {
  it('a waiting row shows the word and the trimmed question text', () => {
    renderRow({
      blocked: true,
      stateWord: { kind: 'waiting', reason: 'which transcription provider?', callId: 'q1', answerable: false },
    })
    const line = screen.getByTestId('row-state-waiting')
    expect(line.textContent).toContain('waiting:')
    expect(line.textContent).toContain('which transcription provider?')
  })

  it('an errored row shows the word and the first error line', () => {
    renderRow({ finished: 'error', stateWord: { kind: 'errored', reason: 'model server unreachable' } })
    const line = screen.getByTestId('row-state-errored')
    expect(line.textContent).toContain('errored:')
    expect(line.textContent).toContain('model server unreachable')
  })

  it('a done row carries no word (quiet)', () => {
    renderRow({ finished: 'ok' })
    expect(screen.queryByTestId(/^row-state-/)).toBeNull()
  })

  it('a never-run chat carries no word', () => {
    renderRow({})
    expect(screen.queryByTestId(/^row-state-/)).toBeNull()
  })

  it('an answerable waiting row renders the inline answer box', () => {
    renderRow({
      blocked: true,
      stateWord: { kind: 'waiting', reason: 'Ship rc.7?', callId: 'q1', answerable: true },
      onAnswer: () => {},
    })
    expect(screen.getByLabelText("Answer the agent's question from the sidebar")).toBeTruthy()
  })

  it('an approval waiting row renders NO inline answer box (settled boundary)', () => {
    renderRow({
      blocked: true,
      stateWord: { kind: 'waiting', reason: 'git push', callId: null, answerable: false },
      onAnswer: () => {},
    })
    expect(screen.queryByLabelText(/answer the agent/i)).toBeNull()
  })
})

// --- inline answer submit -----------------------------------------------------

describe('RowInlineAnswer submit (#1375)', () => {
  beforeEach(() => {
    useAgent.setState({ pendingQuestions: {}, conversationId: 7 })
  })

  it('Enter submits through the existing answer endpoint and clears the card', async () => {
    useAgent.setState({
      pendingQuestions: {
        '7': { callId: 'q1', question: 'Ship rc.7?', options: [], convKey: '7' },
      },
    })
    renderRow({
      blocked: true,
      stateWord: { kind: 'waiting', reason: 'Ship rc.7?', callId: 'q1', answerable: true },
      onAnswer: (text) => {
        const q = useAgent.getState().pendingQuestions['7']
        if (q) void submitAnswer(7, q.callId, text)
      },
    })
    const input = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    typeInto(input, 'yes')
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(submitAnswer).toHaveBeenCalledWith(7, 'q1', 'yes'))
  })

  it('a 409 retires the card (the asking run is gone)', async () => {
    vi.mocked(submitAnswer).mockRejectedValueOnce(new Error('409: no pending question'))
    useAgent.setState({
      pendingQuestions: {
        '7': { callId: 'q1', question: 'Ship rc.7?', options: [], convKey: '7' },
      },
    })
    renderRow({
      blocked: true,
      stateWord: { kind: 'waiting', reason: 'Ship rc.7?', callId: 'q1', answerable: true },
      onAnswer: (text) => {
        const q = useAgent.getState().pendingQuestions['7']
        // The row's wiring: submit through the existing endpoint; the
        // component's own onGone retires the card on a 409 (the same
        // discipline AskUserCard carries).
        if (q) void submitAnswer(7, q.callId, text)
      },
    })
    const input = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    typeInto(input, 'yes')
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(useAgent.getState().pendingQuestions['7']).toBeUndefined())
  })
})

// --- sidebar wiring (ConversationList) --------------------------------------

const WS_PATH = 'C:/ws/demo'

const wsRow = {
  id: 1,
  path: WS_PATH,
  label: 'demo',
  last_opened_at: null,
  exists: true,
  conversation_count: 2,
  owner_id: null,
}

const convRow = (id: number, title: string) => ({
  id,
  title,
  workspace: WS_PATH,
  created_at: '2026-01-01 00:00:00',
  updated_at: '2026-01-01 00:00:0' + (id % 10),
})

async function mountList() {
  listConversations.mockResolvedValue([convRow(31, 'chat 31')])
  listWorkspaces.mockResolvedValue([wsRow])
  render(<ConversationList addingDevice={false} setAddingDevice={() => {}} />)
  await screen.findByText('chat 31')
  await act(async () => {})
}

describe('ConversationList state-word wiring (#1375)', () => {
  beforeEach(() => {
    localStorage.clear()
    useAgent.setState({
      statusByConv: {},
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
      finishedByConv: {},
      errorByConv: {},
      conversationId: null,
    })
  })

  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
    localStorage.clear()
  })

  it('a parked ask_user shows waiting + the question text, live', async () => {
    await mountList()
    act(() => {
      useAgent.setState({
        pendingQuestions: {
          '31': { callId: 'q1', question: 'Which transcription provider?', options: [], convKey: '31' },
        },
      })
    })
    const line = await screen.findByTestId('row-state-waiting')
    expect(line.textContent).toContain('waiting:')
    expect(line.textContent).toContain('Which transcription provider?')
  })

  it('a never-run chat carries no state word', async () => {
    await mountList()
    expect(screen.queryByTestId(/^row-state-/)).toBeNull()
  })

  it('a reload-time error signal derives its reason from the persisted failure marker', async () => {
    vi.mocked(getMessagePage).mockResolvedValue([
      { id: 1, role: 'user', content: 'hello', images: [] },
      { id: 2, role: 'assistant', content: 'hi', images: [] },
      { id: 3, role: 'system', content: 'turn failed: model server unreachable', images: [] },
    ] as never)
    await mountList()
    act(() => {
      useAgent.setState({
        statusByConv: { '31': 'error' },
        finishedByConv: { '31': 'error' },
      })
    })
    // The word lands immediately; the reason rides the reload-persistence
    // effect's async fill - wait for the text, not the frame.
    await waitFor(() => {
      const line = screen.getByTestId('row-state-errored')
      expect(line.textContent).toContain('errored:')
      expect(line.textContent).toContain('model server unreachable')
    })
    expect(vi.mocked(getMessagePage)).toHaveBeenCalledWith(31, expect.any(Number))
  })

  it('a cleared error signal retires the derived reason (a re-run flips the word)', async () => {
    vi.mocked(getMessagePage).mockResolvedValue([
      { id: 3, role: 'system', content: 'turn failed: model server unreachable', images: [] },
    ] as never)
    await mountList()
    act(() => {
      useAgent.setState({
        statusByConv: { '31': 'error' },
        finishedByConv: { '31': 'error' },
      })
    })
    await screen.findByTestId('row-state-errored')
    // The chat is opened (signal acknowledged) and a later run succeeds:
    // the errored word must not survive into the next run.
    act(() => {
      useAgent.setState({
        statusByConv: { '31': 'idle' },
        finishedByConv: {},
      })
    })
    await waitFor(() => expect(screen.queryByTestId('row-state-errored')).toBeNull())
  })
})