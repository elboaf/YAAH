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
    listAgents: vi.fn(async () => ({ agents: [], retry: { retry_count: 0, retry_backoff_minutes: 0 } })),
    listConversations,
    listWorkspaces,
  }
})

import { getMessagePage, getAgentTape, listAgents, submitAnswer } from './api'

const baseConv = { id: 7, title: 'Chat seven', updated_at: '2026-01-01T00:00:00Z' }
// #1375 round 1: the answer-target tests render a row for chat 31 while
// the selected conversation stays 7 - the two ids must differ for the
// "not the selected one" assertion to mean anything.
const conv31 = { id: 31, title: 'Chat 31', updated_at: '2026-01-01T00:00:00Z' }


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

// The store is a module singleton: reset the lanes the #1375 tests
// write so one test's signals never leak into the next.
afterEach(() => {
  useAgent.setState({
    statusByConv: {},
    finishedByConv: {},
    errorByConv: {},
    pendingQuestions: {},
    pendingApprovals: {},
    pendingPlanApprovals: {},
    conversationId: null,
  })
})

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
    // Round 1: the REAL transition, not a forced finishedError=false. A
    // background chat fails (the finish signal lands), then re-fires
    // without being opened: setStatus's confirmed run start retires the
    // stale signal in the store, and the derivation reads running.
    useAgent.setState({ conversationId: 7 })
    act(() => {
      const st = useAgent.getState()
      st.setStatus('31', 'thinking')
      st.setStatus('31', 'error')
    })
    expect(useAgent.getState().finishedByConv['31']).toBe('error')
    act(() => {
      useAgent.getState().setStatus('31', 'thinking')
    })
    const s = useAgent.getState()
    expect(s.finishedByConv['31']).toBeUndefined()
    expect(s.errorByConv['31']).toBeNull()
    const w = rowStateWord({
      question: null,
      approvalTool: null,
      planPending: false,
      activityLabel: null,
      running: s.statusByConv['31'] === 'thinking',
      finishedError: s.finishedByConv['31'] === 'error',
      errorText: s.errorByConv['31'],
      hasRun: true,
    })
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
    vi.mocked(submitAnswer).mockClear()
    useAgent.setState({ pendingQuestions: {}, conversationId: 7 })
  })

  // The component's own send path: submitAnswer(this row's convId, the
  // question's callId, the typed text) - the same endpoint the in-chat
  // card uses, but NEVER the globally selected conversation. The row
  // renders as chat 31 by default; pass conv to override.
  const renderAnswerableRow = (callId: string, question = 'Ship rc.7?', conv = conv31) =>
    render(
      <ConversationRow
        conv={conv}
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
        stateWord={{ kind: 'waiting', reason: question, callId, answerable: true }}
        onAnswer={() => {}}
      />,
    )

  it('Enter submits through the existing answer endpoint and clears the card', async () => {
    useAgent.setState({
      pendingQuestions: {
        '7': { callId: 'q1', question: 'Ship rc.7?', options: [], convKey: '7' },
      },
    })
    renderAnswerableRow('q1')
    const input = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    typeInto(input, 'yes')
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(submitAnswer).toHaveBeenCalledWith(31, 'q1', 'yes'))
    // The submitted card retires (the component's own onSubmitted).
    await waitFor(() => expect(useAgent.getState().pendingQuestions['7']).toBeUndefined())
  })

  it('a 409 retires the card (the asking run is gone)', async () => {
    vi.mocked(submitAnswer).mockRejectedValueOnce(new Error('409: no pending question'))
    useAgent.setState({
      pendingQuestions: {
        '7': { callId: 'q1', question: 'Ship rc.7?', options: [], convKey: '7' },
      },
    })
    renderAnswerableRow('q1')
    const input = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    typeInto(input, 'yes')
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(useAgent.getState().pendingQuestions['7']).toBeUndefined())
  })

  it('answers the ROW\u2019s conversation, not the selected one (round 1, major)', async () => {
    // Chat 31 is parked; chat 7 is the one on screen. The answer must
    // target 31 - the global conversationId must never receive it.
    useAgent.setState({ conversationId: 7 })
    renderAnswerableRow('q31')
    const input = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    typeInto(input, 'yes')
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(submitAnswer).toHaveBeenCalledWith(31, 'q31', 'yes'))
    expect(submitAnswer).not.toHaveBeenCalledWith(7, 'q31', 'yes')
  })

  it('answers even with no conversation selected (conversationId null)', async () => {
    useAgent.setState({ conversationId: null })
    renderAnswerableRow('q31')
    const input = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    typeInto(input, 'yes')
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(submitAnswer).toHaveBeenCalledWith(31, 'q31', 'yes'))
  })

  it('Enter while an IME composition is live does not submit (round 1)', () => {
    renderAnswerableRow('q1')
    const input = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    typeInto(input, 'yes')
    // keyCode 229 / isComposing: the composition is still live - the
    // Enter confirms the composed text, it must not submit.
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 229 })
    expect(submitAnswer).not.toHaveBeenCalled()
  })

  it('a question identity swap drops the old draft (round 1)', async () => {
    // The row keys the box by the question's callId: recovery swapping
    // q1 for q2 remounts it, and the draft typed for q1 never rides
    // into q2's submission.
    renderAnswerableRow('q1')
    const input = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    typeInto(input, 'draft-for-q1')
    expect(input.value).toBe('draft-for-q1')
    cleanup()
    renderAnswerableRow('q2')
    const next = screen.getByLabelText("Answer the agent's question from the sidebar") as HTMLInputElement
    expect(next.value).toBe('')
    typeInto(next, 'yes')
    fireEvent.keyDown(next, { key: 'Enter' })
    await waitFor(() => expect(submitAnswer).toHaveBeenCalledWith(31, 'q2', 'yes'))
    expect(submitAnswer).not.toHaveBeenCalledWith(31, 'q2', 'draft-for-q1')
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
    vi.mocked(getMessagePage).mockResolvedValue([])
    vi.mocked(getAgentTape).mockResolvedValue({ running: false, offset: 0, events: [] })
    vi.mocked(listAgents).mockResolvedValue({ agents: [], retry: { retry_count: 0, retry_backoff_minutes: 0 } })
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
    // Round 1 (major): the reload probe recovers the errored WORD itself
    // from the durable sources - no manually inserted finish signal. The
    // tape carries no terminal outcome (the mock's empty tape), so the
    // persisted failure-marker row is the recovery source.
    await waitFor(() => {
      const line = screen.getByTestId('row-state-errored')
      expect(line.textContent).toContain('errored:')
      expect(line.textContent).toContain('model server unreachable')
    })
    expect(vi.mocked(getMessagePage)).toHaveBeenCalledWith(31, expect.any(Number))
  })

  it('a multiline failure marker still recovers its first line (round 1)', async () => {
    vi.mocked(getMessagePage).mockResolvedValue([
      { id: 3, role: 'system', content: 'turn failed: model server unreachable\nmore detail\nstack...', images: [] },
    ] as never)
    await mountList()
    await waitFor(() => {
      const line = screen.getByTestId('row-state-errored')
      expect(line.textContent).toContain('errored:')
      expect(line.textContent).toContain('model server unreachable')
      expect(line.textContent).not.toContain('more detail')
    })
  })

  it('a reload recovers the errored word from the tape\u2019s terminal outcome', async () => {
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [],
      outcome: { type: 'error', message: 'model server unreachable' },
    } as never)
    await mountList()
    // No manually inserted signal: the tape's terminal outcome is the
    // durable source the startup probe reads.
    await waitFor(() => {
      const line = screen.getByTestId('row-state-errored')
      expect(line.textContent).toContain('errored:')
      expect(line.textContent).toContain('model server unreachable')
    })
  })

  it('a parked background ask_user is restored at startup (round 1, major)', async () => {
    // Chat 31 is parked on ask_user; the client reloads with NOTHING
    // selected and chat 7 open elsewhere. The startup probe reads the
    // tape registration and repopulates the pending-question map, so
    // the row shows its waiting word without the chat being opened.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: true,
      offset: 0,
      events: [],
      pending_question: {
        call_id: 'q31',
        args: { question: 'Which transcription provider?', options: [] },
      },
    } as never)
    await mountList()
    const line = await screen.findByTestId('row-state-waiting')
    expect(line.textContent).toContain('waiting:')
    expect(line.textContent).toContain('Which transcription provider?')
  })

  it('a parked background approval gate is restored at startup (round 1, major)', async () => {
    vi.mocked(getAgentTape).mockResolvedValue({
      running: true,
      offset: 0,
      events: [],
      pending_gate: { call_id: 'g31', kind: 'approval', tool: 'git push' },
    } as never)
    await mountList()
    const line = await screen.findByTestId('row-state-waiting')
    expect(line.textContent).toContain('waiting:')
    expect(line.textContent).toContain('git push')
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

  // #1375 review round 2 (CodeRabbit): the two owed reconnect gaps.
  it('a reconnect with NO subscription still re-probes the parked rows (round 2)', async () => {
    vi.mocked(getAgentTape).mockResolvedValue({ running: false, offset: 0, events: [] } as never)
    await mountList()
    expect(screen.queryByTestId('row-state-waiting')).toBeNull()
    // The chat parks on ask_user while the tab was closed. The hub
    // reconnects with NO active subscription - no 'subscribed' ack ever
    // arrives. The epoch must still bump (runHub's onopen), and the
    // bump alone re-fires the probe, which restores the row.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: true,
      offset: 0,
      events: [],
      pending_question: {
        call_id: 'q31b',
        args: { question: 'Which provider now?', options: [] },
      },
    } as never)
    // The socket reopened with an EMPTY wanted set: no subscribe frame,
    // no 'subscribed' ack - the ONLY signal that can fire is runHub's
    // onopen epoch bump (this run's fix). Drive the bump through the
    // epoch's own entry point (the seam the onopen path calls).
    const { noteHubEpochBump } = await import('./runHubEpoch')
    act(() => {
      noteHubEpochBump()
    })
    await waitFor(() => {
      const line = screen.getByTestId('row-state-waiting')
      expect(line.textContent).toContain('Which provider now?')
    })
  })

  it('a reconnect clears the pending card the tape no longer carries (round 2)', async () => {
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false, offset: 0, events: [], pending_question: null, pending_gate: null,
    } as never)
    await mountList()
    // The chat was parked when the socket dropped: seed the card the
    // client holds AFTER the startup probe ran (the probe itself
    // retired nothing - the tape already carried no registration).
    act(() => {
      useAgent.setState({
        pendingQuestions: {
          '31': { callId: 'q31c', question: 'Old question?', options: [], convKey: '31' },
        },
      })
    })
    await screen.findByTestId('row-state-waiting')
    // The question was answered while the socket was down: the
    // reconnect probe reads the same tape (no pending registration)
    // and must RETIRE the stale card - the row must not stay waiting.
    const { noteHubEpochBump } = await import('./runHubEpoch')
    act(() => {
      noteHubEpochBump()
    })
    await waitFor(() => expect(screen.queryByTestId('row-state-waiting')).toBeNull())
    expect(useAgent.getState().pendingQuestions['31']).toBeUndefined()
  })

  it('a failed run followed by a successful run recovers NO error word (round 2)', async () => {
    // The newest run SUCCEEDED: the tape's terminal outcome is 'done'.
    // The history still carries the OLDER 'turn failed:' marker. The
    // probe must use the latest run's outcome - the row shows no error.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [],
      outcome: { type: 'done' },
      pending_question: null,
      pending_gate: null,
    } as never)
    vi.mocked(getMessagePage).mockResolvedValue([
      { id: 3, role: 'system', content: 'turn failed: model server unreachable', images: [] },
    ] as never)
    await mountList()
    await new Promise((r) => setTimeout(r, 50))
    // The tape's terminal outcome is the latest run's truth: the probe
    // stops there and NEVER scans the history for the older marker.
    expect(screen.queryByTestId('row-state-errored')).toBeNull()
  })

  it('a stopped newest run does not fall through to the history marker scan (round 2)', async () => {
    // A 'stopped' tape outcome is a readable terminal tape: the history
    // failure scan must NOT run on it (an older marker would resurrect
    // a stale error word).
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [],
      outcome: { type: 'stopped' },
      pending_question: null,
      pending_gate: null,
    } as never)
    vi.mocked(getMessagePage).mockResolvedValue([
      { id: 3, role: 'system', content: 'turn failed: model server unreachable', images: [] },
    ] as never)
    await mountList()
    await new Promise((r) => setTimeout(r, 50))
    expect(screen.queryByTestId('row-state-errored')).toBeNull()
    // The history fallback never ran: the tape was readable and terminal.
    expect(vi.mocked(getMessagePage)).not.toHaveBeenCalledWith(31, expect.any(Number))
  })
  // #1375 review round 3 (CodeRabbit): the two owed demands from the
  // 05:49Z re-check replies.
  it('an older failure followed by a newer successful run shows NO error word (round 3)', async () => {
    // The tape is EMPTY (no terminal outcome - buffer gone after a
    // restart). The history carries an older 'turn failed' marker AND
    // a later assistant row from the successful re-run. The fallback
    // must use the latest run's outcome: the assistant row after the
    // marker proves the newer run succeeded, so no error word.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [],
      pending_question: null,
      pending_gate: null,
    } as never)
    vi.mocked(getMessagePage).mockResolvedValue([
      { id: 1, role: 'user', content: 'hello', images: [] },
      { id: 2, role: 'assistant', content: 'partial answer', images: [] },
      { id: 3, role: 'system', content: 'turn failed: model server unreachable', images: [] },
      { id: 4, role: 'user', content: 'try again', images: [] },
      { id: 5, role: 'assistant', content: 'full answer after re-run', images: [] },
    ] as never)
    await mountList()
    await new Promise((r) => setTimeout(r, 50))
    expect(screen.queryByTestId('row-state-errored')).toBeNull()
  })

  it('an older failure with NO newer assistant row still shows the error word (round 3)', async () => {
    // The tape is EMPTY (no terminal outcome). The history carries a
    // 'turn failed' marker and NO assistant row after it. The failure
    // is the newest event - the error word must show.
    vi.mocked(getAgentTape).mockResolvedValue({
      running: false,
      offset: 0,
      events: [],
      pending_question: null,
      pending_gate: null,
    } as never)
    vi.mocked(getMessagePage).mockResolvedValue([
      { id: 1, role: 'user', content: 'hello', images: [] },
      { id: 2, role: 'assistant', content: 'partial answer', images: [] },
      { id: 3, role: 'system', content: 'turn failed: model server unreachable', images: [] },
    ] as never)
    await mountList()
    await waitFor(() => {
      const line = screen.getByTestId('row-state-errored')
      expect(line.textContent).toContain('errored:')
      expect(line.textContent).toContain('model server unreachable')
    })
  })

  it('an unreadable tape falls through to the history fallback (round 3)', async () => {
    // The tape read throws (unreadable). The fallback must still run
    // and recover the error from the history marker.
    vi.mocked(getAgentTape).mockRejectedValue(new Error('tape unreadable'))
    vi.mocked(getMessagePage).mockResolvedValue([
      { id: 1, role: 'user', content: 'hello', images: [] },
      { id: 2, role: 'system', content: 'turn failed: model server unreachable', images: [] },
    ] as never)
    await mountList()
    await waitFor(() => {
      const line = screen.getByTestId('row-state-errored')
      expect(line.textContent).toContain('errored:')
      expect(line.textContent).toContain('model server unreachable')
    })
  })

  it('a conversation-scoped clear does not retire another chat\u2019s pending question (round 3)', async () => {
    // Two chats are parked: chat 31 and chat 7. The probe retires
    // chat 31's question (its tape carries no pending_question).
    // Chat 7's question must SURVIVE - the clear is scoped to the
    // probed chat only.
    listConversations.mockResolvedValue([convRow(31, 'chat 31'), convRow(7, 'chat 7')])
    listWorkspaces.mockResolvedValue([wsRow])
    vi.mocked(getAgentTape).mockImplementation(async (id: number) => {
      if (id === 31) {
        return {
          running: false,
          offset: 0,
          events: [],
          pending_question: null,
          pending_gate: null,
        } as never
      }
      // chat 7: still parked on ask_user
      return {
        running: true,
        offset: 0,
        events: [],
        pending_question: {
          call_id: 'q7',
          args: { question: 'Chat 7 question?', options: [] },
        },
        pending_gate: null,
      } as never
    })
    render(<ConversationList addingDevice={false} setAddingDevice={() => {}} />)
    await screen.findByText('chat 31')
    await act(async () => {})
    // Chat 7's question must be restored by the probe.
    await screen.findByText('chat 7')
    await waitFor(() => {
      expect(useAgent.getState().pendingQuestions['7']).toBeDefined()
    })
    // Chat 31 was seeded with a stale card AFTER the probe ran.
    act(() => {
      useAgent.setState({
        pendingQuestions: {
          '31': { callId: 'q31-stale', question: 'Stale?', options: [], convKey: '31' },
          '7': useAgent.getState().pendingQuestions['7'],
        },
      })
    })
    // Re-trigger the probe (epoch bump). Chat 31's tape carries no
    // pending_question -> its card is retired. Chat 7's card must
    // SURVIVE (the clear is conversation-scoped).
    const { noteHubEpochBump } = await import('./runHubEpoch')
    act(() => {
      noteHubEpochBump()
    })
    await waitFor(() => {
      expect(useAgent.getState().pendingQuestions['31']).toBeUndefined()
    })
    // Chat 7's question survived the scoped clear.
    expect(useAgent.getState().pendingQuestions['7']).toBeDefined()
    expect(useAgent.getState().pendingQuestions['7'].callId).toBe('q7')
  })
})
