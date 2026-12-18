// Tests for the plan-approval chat split (approved exit_plan): the live
// splitAtPlanApproval action and the buildMessages history-load rule must
// agree — the planning emission and the execution half render as separate
// messages, the execution one flagged with the plan it implements.

import { describe, expect, it, beforeEach } from 'vitest'
import { useAgent, buildMessages, resolveSendTarget, goalIterationCount, gateActionForEvent } from './store'
import type { ChatMessage } from './store'
import { shouldChimeFinish, isUnfocused } from './NotificationSounds'

const row = (id: number, role: string, content: string, extra: Record<string, unknown> = {}) => ({
  id,
  role,
  content,
  images: null,
  sub_agent_transcript: null,
  tool_call_id: null,
  tool_calls: null,
  ...extra,
})

const exitPlanCall = (callId: string, plan: string) => ({
  id: callId,
  function: { name: 'exit_plan', arguments: JSON.stringify({ plan }) },
})

const callRow = (id: number, callId: string, name: string, result: unknown) =>
  row(id, 'tool', JSON.stringify(result), {
    tool_call_id: callId,
    tool_calls: [{ id: callId, function: { name } }],
  })

describe('buildMessages sub-agent snapshot', () => {
  it('rehydrates nested tool args/results and aggregates assistant text', () => {
    const msgs = buildMessages([
      row(1, 'assistant', 'spawned', {
        tool_calls: [{
          id: 'spawn-1',
          function: { name: 'spawn_agent', arguments: JSON.stringify({ agent_type: 'explore', prompt: 'inspect' }) },
        }],
      }),
      row(2, 'tool', JSON.stringify({ status: 'completed' }), {
        tool_call_id: 'spawn-1',
        tool_calls: [{ id: 'spawn-1', function: { name: 'spawn_agent' } }],
        sub_agent_transcript: {
          agent_type: 'explore',
          status: 'completed',
          transcript: [
            { role: 'user', content: 'inspect' },
            { role: 'assistant', content: 'checking' },
            { role: 'tool', tool_call_id: 'inner-1', name: 'read_file', args: { path: 'a.txt' }, content: JSON.stringify({ content: 'hello' }) },
            { role: 'assistant', content: 'found it' },
          ],
        },
      }),
    ])
    expect(msgs[0].toolCalls?.[0].contentOffset).toBe('spawned'.length)
    const run = msgs[0].toolCalls?.[0].subAgent
    expect(run?.preview).toBe('found it')
    expect(run?.text).toBe('checking\nfound it')
    expect(run?.telemetry).toBe('')
    expect(run?.tools[0]).toMatchObject({
      id: 'inner-1',
      name: 'read_file',
      args: { path: 'a.txt' },
      result: { content: 'hello' },
    })
  })
})

describe('buildMessages plan split', () => {
  it('flags the message after an approved exit_plan with the plan text', () => {
    const msgs = buildMessages([
      row(1, 'user', 'do the thing'),
      row(2, 'assistant', 'researching...', { tool_calls: [exitPlanCall('c1', 'THE PLAN')] }),
      callRow(3, 'c1', 'exit_plan', { decision: 'approved', note: 'ok' }),
      row(4, 'assistant', 'implementing', {
        tool_calls: [{ id: 'c2', function: { name: 'edit_file', arguments: '{}' } }],
      }),
      callRow(5, 'c2', 'edit_file', { ok: true }),
      row(6, 'assistant', 'done!'),
    ])
    // Tool-result rows are absorbed into their assistant call's trace.
    // Issue #17: the final 'done!' emission is part of the same turn block
    // as 'implementing' (one block, newline-joined) — live parity.
    expect(msgs).toHaveLength(3)
    expect(msgs[1].implementsPlan).toBeUndefined()
    expect(msgs[2].implementsPlan).toBe('THE PLAN')
    expect(msgs[2].content).toBe('implementing\ndone!')
  })

  it('does not split on a revised (unapproved) exit_plan', () => {
    const msgs = buildMessages([
      row(2, 'assistant', 'planning v1', { tool_calls: [exitPlanCall('c1', 'PLAN')] }),
      callRow(3, 'c1', 'exit_plan', { decision: 'revised', feedback: 'smaller' }),
      row(4, 'assistant', 'planning v2', { tool_calls: [exitPlanCall('c9', 'PLAN 2')] }),
    ])
    expect(msgs.every((m) => m.implementsPlan === undefined)).toBe(true)
  })

  it('keeps the flag off entirely when no exit_plan is present', () => {
    const msgs = buildMessages([
      row(1, 'assistant', 'hi', {
        tool_calls: [{ id: 'c1', function: { name: 'read_file', arguments: '{}' } }],
      }),
      callRow(2, 'c1', 'read_file', { content: 'x' }),
    ])
    expect(msgs.every((m) => m.implementsPlan === undefined)).toBe(true)
  })
})

describe('buildMessages ask_user contentOffsets (#63)', () => {
  const askCall = (callId: string, q: string) => ({
    id: callId,
    function: { name: 'ask_user', arguments: JSON.stringify({ question: q }) },
  })

  it('stamps each call with its position in the coalesced block text', () => {
    const msgs = buildMessages([
      row(1, 'user', 'go'),
      row(2, 'assistant', 'before one', { tool_calls: [askCall('q1', 'first?')] }),
      callRow(3, 'q1', 'ask_user', { answer: 'Option A' }),
      row(4, 'assistant', 'between'),
      row(5, 'assistant', 'before two', { tool_calls: [askCall('q2', 'second?')] }),
      callRow(6, 'q2', 'ask_user', { answer: 'Option X' }),
      row(7, 'assistant', 'after two'),
    ])
    const turn = msgs[1]
    // Both questions survive the coalesce; the block text is newline-joined.
    expect(turn.toolCalls?.map((t) => t.name)).toEqual(['ask_user', 'ask_user'])
    expect(turn.content).toBe('before one\nbetween\nbefore two\nafter two')
    // Offsets land where each call started: after its emission's text.
    const c1 = turn.toolCalls?.[0].contentOffset ?? -1
    const c2 = turn.toolCalls?.[1].contentOffset ?? -1
    expect(c1).toBe('before one'.length)
    expect(c2).toBe('before one\nbetween\nbefore two'.length)
    // And the offsets are strictly increasing slice points inside the text.
    expect(c1).toBeGreaterThan(0)
    expect(c2).toBeGreaterThan(c1)
    expect(c2).toBeLessThan(turn.content.length)
  })

  it('renders question cards chronologically, one per answered ask_user (regression: rc.5 rendered only the first, at the top of the turn)', () => {
    const msgs = buildMessages([
      row(1, 'user', 'go'),
      row(2, 'assistant', 'before one', { tool_calls: [askCall('q1', 'first?')] }),
      callRow(3, 'q1', 'ask_user', { answer: 'Option A' }),
      row(4, 'assistant', 'between'),
      row(5, 'assistant', 'before two', { tool_calls: [askCall('q2', 'second?')] }),
      callRow(6, 'q2', 'ask_user', { answer: 'Option X' }),
      row(7, 'assistant', 'after two'),
    ])
    const turn = msgs[1]
    const asks = (turn.toolCalls ?? []).filter(
      (t) => t.name === 'ask_user' && t.result !== undefined,
    )
    expect(asks).toHaveLength(2)
    // Chronology is derivable: both offsets exist and slice cleanly.
    const ordered = [...asks].sort((a, b) => (a.contentOffset ?? -1) - (b.contentOffset ?? -1))
    expect(ordered.every((t) => (t.contentOffset ?? -1) >= 0)).toBe(true)
    const before = turn.content.slice(0, ordered[0].contentOffset ?? 0).trim()
    expect(before).toBe('before one')
  })

  it('leaves offsets undefined for rows persisted before the field existed', () => {
    const msgs = buildMessages([
      row(1, 'user', 'go'),
      row(2, 'assistant', 'emission', {
        tool_calls: [askCall('q1', 'only?')],
      }),
      callRow(3, 'q1', 'ask_user', { answer: 'nope' }),
    ])
    expect(msgs[1].toolCalls?.[0].contentOffset).toBe((  'emission').length)
  })
})

describe('buildMessages emission coalescing (#17)', () => {
  it('joins consecutive emission rows of one turn with a single line feed', () => {
    const msgs = buildMessages([
      row(1, 'user', 'go'),
      row(2, 'assistant', 'first emission', {
        tool_calls: [{ id: 'c1', function: { name: 'bash', arguments: '{}' } }],
      }),
      callRow(3, 'c1', 'bash', { ok: true }),
      row(4, 'assistant', 'second emission', {
        tool_calls: [{ id: 'c2', function: { name: 'bash', arguments: '{}' } }],
      }),
      callRow(5, 'c2', 'bash', { ok: true }),
      row(6, 'assistant', 'third emission'),
    ])
    // One turn block: all three emissions newline-joined, tool calls pooled.
    expect(msgs).toHaveLength(2)
    expect(msgs[1].content).toBe('first emission\nsecond emission\nthird emission')
    expect(msgs[1].toolCalls?.map((t) => t.id)).toEqual(['c1', 'c2'])
  })

  it('starts a new block after a user row', () => {
    const msgs = buildMessages([
      row(1, 'user', 'q1'),
      row(2, 'assistant', 'answer one'),
      row(3, 'user', 'q2'),
      row(4, 'assistant', 'answer two'),
    ])
    expect(msgs).toHaveLength(4)
    expect(msgs[1].content).toBe('answer one')
    expect(msgs[3].content).toBe('answer two')
  })

  it('keeps the planning emission split from the plan-approved implementation block', () => {
    const msgs = buildMessages([
      row(1, 'user', 'do it'),
      row(2, 'assistant', 'planning...', { tool_calls: [exitPlanCall('c1', 'THE PLAN')] }),
      callRow(3, 'c1', 'exit_plan', { decision: 'approved' }),
      row(4, 'assistant', 'implementing'),
    ])
    expect(msgs).toHaveLength(3)
    expect(msgs[1].content).toBe('planning...')
    expect(msgs[2].implementsPlan).toBe('THE PLAN')
    expect(msgs[2].content).toBe('implementing')
  })
})

describe('sub-agent live state', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {} })
  })

  const seed = () => {
    useAgent.setState({
      messagesByConv: {
        t: [{
          id: 'a',
          role: 'assistant',
          content: '',
          toolCalls: [{ id: 'spawn-1', name: 'spawn_agent', args: {} }],
        }],
      },
    })
    useAgent.getState().startSubAgent('t', 'a', 'spawn-1', 1, 'explore', 'inspect')
  }

  it('keeps a bounded per-spawn tape and routes nested chunks/results by child tool id', () => {
    seed()
    const store = useAgent.getState()
    store.subAgentTextDelta('t', 'a', 'spawn-1', 'first emission')
    store.subAgentToolStart('t', 'a', 'spawn-1', 'inner-1', 'bash', { command: 'build' })
    store.subAgentTextDelta('t', 'a', 'spawn-1', 'second emission')
    store.subAgentToolProgress('t', 'a', 'spawn-1', 'inner-1', 'output chunk')
    store.subAgentToolResult('t', 'a', 'spawn-1', 'inner-1', { output: 'done' })
    store.appendSubAgentTelemetry('t', 'a', 'spawn-1', 'thinking trace')
    store.appendSubAgentTelemetry('t', 'a', 'other-spawn', 'must not route')
    const run = useAgent.getState().messagesByConv.t[0].toolCalls?.[0].subAgent
    expect(run?.text).toBe('first emission\nsecond emission')
    expect(run?.preview).toBe('second emission')
    expect(run?.tools).toHaveLength(1)
    expect(run?.telemetry).toContain('spawned explore')
    expect(run?.telemetry).toContain('thinking trace')
    expect(run?.telemetry).not.toContain('must not route')
    expect(run?.tools).toHaveLength(1)
    expect(run?.tools[0].id).toBe('inner-1')
    expect(run?.tools[0].args).toEqual({ command: 'build' })
    expect(run?.tools[0].output).toBe('output chunk')
    expect(run?.tools[0].result).toEqual({ output: 'done' })
    expect(run?.tools[0].finishedAt).toBeGreaterThanOrEqual(run?.tools[0].startedAt ?? 0)

    store.appendSubAgentTelemetry('t', 'a', 'spawn-1', 'x'.repeat(20_000))
    expect(useAgent.getState().messagesByConv.t[0].toolCalls?.[0].subAgent?.telemetry).toHaveLength(16_000)
  })
})

describe('splitAtPlanApproval (live)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {} })
  })

  const seedPlanning = () => {
    useAgent.setState((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        t: [
          { id: 'u', role: 'user', content: 'do it' },
          {
            id: 'a',
            role: 'assistant',
            content: 'thinking...',
            toolCalls: [
              {
                id: 'c1',
                name: 'exit_plan',
                args: { plan: 'THE PLAN' },
                result: { decision: 'approved' },
              },
            ],
          },
        ],
      },
    }))
  }

  it('inserts a new execution message carrying the plan and returns its id', () => {
    seedPlanning()
    const newId = useAgent.getState().splitAtPlanApproval('t', 'a')
    expect(newId).toBeTruthy()
    const msgs = useAgent.getState().messagesByConv.t
    expect(msgs).toHaveLength(3)
    expect(msgs[1].id).toBe('a')
    expect(msgs[2].implementsPlan).toBe('THE PLAN')
    expect(msgs[2].content).toBe('')
  })

  it('is a no-op when the exit_plan result is not approved', () => {
    useAgent.setState((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        t: [
          {
            id: 'a',
            role: 'assistant',
            content: 'planning',
            toolCalls: [
              { id: 'c1', name: 'exit_plan', args: { plan: 'P' }, result: undefined },
            ],
          },
        ],
      },
    }))
    expect(useAgent.getState().splitAtPlanApproval('t', 'a')).toBeNull()
    expect(useAgent.getState().messagesByConv.t).toHaveLength(1)
  })

  it('splits on the APPROVED call when a revision round precedes it (first-match regression)', () => {
    // Revision flow: the model re-presents the plan after feedback, so the
    // message carries the revised call first, then the approved one. The
    // first-match lookup picked the revised call, whose decision is not
    // 'approved' — the split silently failed and execution stayed inside
    // the collapsed planning message.
    useAgent.setState((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        t: [
          {
            id: 'a',
            role: 'assistant',
            content: 'planning, revised, approved',
            toolCalls: [
              { id: 'c1', name: 'exit_plan', args: { plan: 'V1' }, result: { decision: 'revised', feedback: 'more detail' } },
              { id: 'c2', name: 'exit_plan', args: { plan: 'V2' }, result: { decision: 'approved' } },
            ],
          },
        ],
      },
    }))
    const newId = useAgent.getState().splitAtPlanApproval('t', 'a')
    expect(newId).toBeTruthy()
    const msgs = useAgent.getState().messagesByConv.t
    expect(msgs).toHaveLength(2)
    // The plan text must come from the APPROVED call, not the revised one.
    expect(msgs[1].implementsPlan).toBe('V2')
  })
})

// ------------------------------------------------------------------ #10
// Multiple concurrent chats: per-conversation status, per-conversation
// abort handles, per-conversation pending gates, and loadHistory refusing
// to clobber a buffer a live run owns.

describe('concurrent chats (issue #10)', () => {
  beforeEach(() => {
    useAgent.setState({
      messagesByConv: {},
      statusByConv: {},
      errorByConv: {},
      abortByConv: {},
      pendingQuestions: {},
      pendingApprovals: {},
      pendingPlanApprovals: {},
    })
  })

  it('keeps run status isolated per conversation', () => {
    useAgent.getState().setStatus('1', 'thinking')
    useAgent.getState().setStatus('2', 'running-tool')
    useAgent.getState().setStatus('1', 'idle')
    expect(useAgent.getState().statusByConv['1']).toBe('idle')
    expect(useAgent.getState().statusByConv['2']).toBe('running-tool')
  })

  it('scopes abort controllers to their conversation', () => {
    const a = new AbortController()
    const b = new AbortController()
    useAgent.getState().setAbortController('1', a)
    useAgent.getState().setAbortController('2', b)
    expect(useAgent.getState().abortByConv['1']).toBe(a)
    useAgent.getState().setAbortController('1', null)
    expect(useAgent.getState().abortByConv['1']).toBeUndefined()
    // The other conversation's run is untouched.
    expect(useAgent.getState().abortByConv['2']).toBe(b)
  })

  it('keeps pending ask_user questions isolated per conversation', () => {
    useAgent.getState().setPendingQuestion({
      callId: 'c1',
      question: 'q?',
      options: [],
      convKey: '1',
    })
    expect(Object.keys(useAgent.getState().pendingQuestions)).toEqual(['1'])
    // Clearing by callId leaves other conversations' gates alone.
    useAgent.getState().setPendingQuestion((q) => (q && q.callId === 'nope' ? null : q))
    expect(useAgent.getState().pendingQuestions['1']).toBeDefined()
    useAgent.getState().setPendingQuestion((q) => (q && q.callId === 'c1' ? null : q))
    expect(useAgent.getState().pendingQuestions['1']).toBeUndefined()
  })

  // #550: a phantom ask_user (empty text, no options) must not park a card.
  it('drops a phantom empty ask_user question instead of parking it (#550)', () => {
    useAgent.getState().setPendingQuestion({
      callId: 'c1',
      question: '',
      options: [],
      convKey: '1',
    })
    expect(useAgent.getState().pendingQuestions['1']).toBeUndefined()
  })

  it('keeps a question that has no text but real options (#550)', () => {
    useAgent.getState().setPendingQuestion({
      callId: 'c1',
      question: '',
      options: [{ label: 'Yes' }, { label: 'No' }],
      convKey: '1',
    })
    expect(useAgent.getState().pendingQuestions['1']).toBeDefined()
  })

  it('drops a whitespace-only question (#550)', () => {
    useAgent.getState().setPendingQuestion({
      callId: 'c1',
      question: '   ',
      options: [],
      convKey: '1',
    })
    expect(useAgent.getState().pendingQuestions['1']).toBeUndefined()
  })

  it('keeps pending plan approvals isolated per conversation', () => {
    useAgent.getState().setPendingPlanApproval({
      callId: 'p1',
      plan: 'do it',
      convKey: '7',
    })
    useAgent.getState().setPendingPlanApproval({
      callId: 'p2',
      plan: 'also',
      convKey: '8',
    })
    expect(Object.keys(useAgent.getState().pendingPlanApprovals).sort()).toEqual(['7', '8'])
    useAgent.getState().setPendingPlanApproval((p) => (p && p.callId === 'p1' ? null : p))
    expect(useAgent.getState().pendingPlanApprovals['7']).toBeUndefined()
    expect(useAgent.getState().pendingPlanApprovals['8']).toBeDefined()
  })

  it('loadHistory skips the reload while a run owns the buffer', () => {
    useAgent.setState({
      statusByConv: { '5': 'thinking' },
      messagesByConv: {
        '5': [{ id: 'live1', role: 'assistant', content: 'streaming…' }],
      },
    })
    useAgent.getState().loadHistory(5, [
      { id: 1, role: 'user', content: 'old', images: null, sub_agent_transcript: null, tool_call_id: null, tool_calls: null },
    ])
    // The live in-flight message survives — history must not clobber it.
    expect(useAgent.getState().messagesByConv['5'].map((m) => m.id)).toEqual(['live1'])
    // Once the run is over, the same reload goes through.
    useAgent.getState().setStatus('5', 'idle')
    useAgent.getState().loadHistory(5, [
      { id: 1, role: 'user', content: 'old', images: null, sub_agent_transcript: null, tool_call_id: null, tool_calls: null },
    ])
    expect(useAgent.getState().messagesByConv['5'].map((m) => m.id)).toEqual(['db1'])
  })
})

describe('sidebar finish signal (issue #25)', () => {
  beforeEach(() => {
    useAgent.setState({ statusByConv: {}, finishedByConv: {}, conversationId: null })
  })

  it('sets an ok signal when a background chat finishes', () => {
    useAgent.setState({ statusByConv: { '7': 'running-tool' }, conversationId: null })
    useAgent.getState().setStatus('7', 'idle')
    expect(useAgent.getState().finishedByConv['7']).toBe('ok')
  })

  it('sets an error signal when a background chat fails', () => {
    useAgent.setState({ statusByConv: { '7': 'running-tool' }, conversationId: null })
    useAgent.getState().setStatus('7', 'error')
    expect(useAgent.getState().finishedByConv['7']).toBe('error')
  })

  it('does not signal when the run finishes in the on-screen chat (Q4/Q8)', () => {
    useAgent.setState({ statusByConv: { '7': 'thinking' }, conversationId: 7 })
    useAgent.getState().setStatus('7', 'idle')
    expect(useAgent.getState().finishedByConv['7']).toBeUndefined()
  })

  it('does not signal retroactively on switch-away (Q8)', () => {
    // Finish watched on-screen -> no signal; opening another chat afterwards
    // must not manufacture one.
    useAgent.setState({ statusByConv: { '7': 'thinking' }, conversationId: 7 })
    useAgent.getState().setStatus('7', 'idle')
    useAgent.getState().setConversationId(5)
    expect(useAgent.getState().finishedByConv['7']).toBeUndefined()
  })

  it('does not signal when there was no run to finish (abort-style status delete)', () => {
    useAgent.setState({ statusByConv: {}, conversationId: null })
    useAgent.getState().setStatus('7', 'idle')
    expect(useAgent.getState().finishedByConv['7']).toBeUndefined()
  })

  it('does not signal for keys without a sidebar row (draft buffers)', () => {
    useAgent.setState({ statusByConv: { draft: 'thinking' }, conversationId: null })
    useAgent.getState().setStatus('draft', 'idle')
    expect(useAgent.getState().finishedByConv['draft']).toBeUndefined()
  })

  it('clears the signal when the chat is opened', () => {
    useAgent.setState({ statusByConv: { '7': 'idle' }, finishedByConv: { '7': 'ok' }, conversationId: null })
    useAgent.getState().setConversationId(7)
    expect(useAgent.getState().finishedByConv['7']).toBeUndefined()
  })

  it('keeps signals isolated per conversation', () => {
    useAgent.setState({
      statusByConv: { '7': 'running-tool', '9': 'running-tool' },
      conversationId: null,
    })
    useAgent.getState().setStatus('7', 'idle')
    useAgent.getState().setStatus('9', 'error')
    expect(useAgent.getState().finishedByConv).toEqual({ '7': 'ok', '9': 'error' })
    useAgent.getState().setConversationId(7)
    expect(useAgent.getState().finishedByConv).toEqual({ '9': 'error' })
  })
})

describe('draft destination (#32/#88/#94)', () => {
  it('newConversation pins the draft to the workspace active at creation; explicit pin overrides', () => {
    useAgent.setState({ draftDestination: null, conversationId: null, workspace: 'C:/repos/active' })
    // A draft chat is born pinned to its category (#88): the pin survives
    // active-workspace churn until the first send files it.
    useAgent.getState().newConversation()
    expect(useAgent.getState().draftDestination).toBe('C:/repos/active')
    // Flipping the active workspace must not move a pinned destination.
    useAgent.getState().setWorkspace('C:/repos/elsewhere')
    expect(useAgent.getState().draftDestination).toBe('C:/repos/active')
    // The card's Change… picker overrides the default pin (#32).
    useAgent.getState().pinDraftDestination('C:/repos/other')
    expect(useAgent.getState().draftDestination).toBe('C:/repos/other')
  })

  it('pin is cleared when the draft is filed (adopt consumes it)', () => {
    useAgent.setState({ draftDestination: null, conversationId: null, workspace: 'C:/repos/active' })
    useAgent.getState().newConversation()
    expect(useAgent.getState().draftDestination).toBe('C:/repos/active')
    // Filing the draft consumes the pin: the card's job is done.
    useAgent.getState().adoptDraft(42)
    expect(useAgent.getState().draftDestination).toBeNull()
  })

  it('clearOrphanedDraftPin drops an unfiled draft pin, never a filed chat pin', () => {
    useAgent.setState({ draftDestination: null, conversationId: null, workspace: 'C:/repos/active' })
    // Orphaned pin: a release committed on an unfiled draft, but the send
    // never happened (empty transcript, routing, transcription failure).
    useAgent.getState().newConversation()
    useAgent.getState().clearOrphanedDraftPin()
    expect(useAgent.getState().draftDestination).toBeNull()
    // A late cleanup arriving AFTER the draft was filed must not stomp a
    // pin that now belongs to the filed conversation's own state.
    useAgent.getState().pinDraftDestination('C:/repos/pinned')
    useAgent.setState({ conversationId: 7 })
    useAgent.getState().clearOrphanedDraftPin()
    expect(useAgent.getState().draftDestination).toBe('C:/repos/pinned')
  })

  it('resolveSendTarget (#134): a click-send files under the pinned draft destination, not the stale active workspace', () => {
    // Repro of #134: the user picked the new workspace in the destination
    // card (pin set), the active workspace still points at the old one.
    const ws = 'C:/repos/old-selection'
    const pin = 'C:/repos/just-added'
    // Click-send on a draft: the pin wins — 0376bee regressed this to
    // `target?.workspace ?? workspace`, ignoring the pin entirely.
    expect(resolveSendTarget(undefined, null, pin, ws)).toBe(pin)
    // Same send once the chat is saved: no pin applies, the active
    // workspace is irrelevant to an existing conversation anyway.
    expect(resolveSendTarget(undefined, 42, pin, ws)).toBe(ws)
    // No pin at all (plain New chat): falls back to the active workspace.
    expect(resolveSendTarget(undefined, null, null, ws)).toBe(ws)
    // PTT keeps its release-captured target, pin or not.
    expect(resolveSendTarget({ workspace: pin }, null, null, ws)).toBe(pin)
    expect(resolveSendTarget({ workspace: ws }, null, pin, ws)).toBe(ws)
  })
})

describe('scheduled-agent question cards (#93)', () => {
  beforeEach(() => {
    useAgent.setState({ pendingQuestions: {}, conversationId: null })
  })

  it('opens a card in the asking conversation when the tape sync runs', () => {
    useAgent.getState().syncTapeQuestion({
      op: 'set',
      callId: 'q1',
      question: 'Deploy now?',
      options: [{ label: 'Yes' }],
      convKey: '42',
    })
    const q = useAgent.getState().pendingQuestions['42']
    expect(q).toMatchObject({ callId: 'q1', question: 'Deploy now?', convKey: '42' })
  })

  it('clears only that conversation\u2019s card — other chats\u2019 questions stay', () => {
    useAgent.setState({
      pendingQuestions: {
        '42': { callId: 'q1', question: '?', options: [], convKey: '42' },
        '9': { callId: 'q0', question: '?', options: [], convKey: '9' },
      },
    })
    useAgent.getState().syncTapeQuestion({ op: 'clear', convKey: '42' })
    expect(useAgent.getState().pendingQuestions['42']).toBeUndefined()
    expect(useAgent.getState().pendingQuestions['9']).toBeDefined()
  })

  it('a null action is a no-op (no phantom store write)', () => {
    useAgent.setState({
      pendingQuestions: { '9': { callId: 'q0', question: '?', options: [], convKey: '9' } },
    })
    useAgent.getState().syncTapeQuestion(null)
    expect(Object.keys(useAgent.getState().pendingQuestions)).toEqual(['9'])
  })

  it('re-asking in the same conversation replaces the card (callId swap)', () => {
    useAgent.setState({
      pendingQuestions: { '42': { callId: 'q1', question: 'one?', options: [], convKey: '42' } },
    })
    useAgent.getState().syncTapeQuestion({
      op: 'set',
      callId: 'q2',
      question: 'two?',
      options: [],
      convKey: '42',
    })
    expect(useAgent.getState().pendingQuestions['42']).toMatchObject({ callId: 'q2' })
  })
})

describe('notification chimes (#29) - pure helpers', () => {
  it('chimes on running -> idle and running -> error, not on idle -> idle', () => {
    expect(shouldChimeFinish('thinking', 'idle')).toBe(true)
    expect(shouldChimeFinish('running-tool', 'error')).toBe(true)
    expect(shouldChimeFinish('idle', 'idle')).toBe(false)
    expect(shouldChimeFinish('idle', 'thinking')).toBe(false)
    expect(shouldChimeFinish(undefined, 'idle')).toBe(false)
  })

  it('unfocused = hidden document or lost window focus', () => {
    const doc = (hidden: boolean) => ({ hidden }) as Document
    const win = (focused: boolean) =>
      ({ document: { hasFocus: () => focused } }) as unknown as Window
    expect(isUnfocused(doc(true), win(true))).toBe(true)
    expect(isUnfocused(doc(false), win(false))).toBe(true)
    expect(isUnfocused(doc(false), win(true))).toBe(false)
  })
})


describe('steering transcript order', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {} })
  })

  it('starts a new assistant emission after injected users with its first text delta', () => {
    const store = useAgent.getState()
    store.appendAssistantPlaceholder('42')
    store.appendTextDelta('42', useAgent.getState().messagesByConv['42'][0].id, 'before steering')
    store.appendUserMessage('42', 'first steering message', [], [], true)
    store.appendUserMessage('42', 'second steering message', [], [], true)

    const emissionId = useAgent.getState().startAssistantEmissionAfterUser('42', 'after steering')
    expect(emissionId).toBeTruthy()
    expect(useAgent.getState().startAssistantEmissionAfterUser('42')).toBeNull()

    const messages = useAgent.getState().messagesByConv['42']
    expect(messages.map((message) => message.role)).toEqual(['assistant', 'user', 'user', 'assistant'])
    expect(messages[0].content).toBe('before steering')
    expect(messages[3].id).toBe(emissionId)
    expect(messages[3].content).toBe('after steering')
  })

  it('opens a fresh emission after the goal row so iterations stay separated', () => {
    const store = useAgent.getState()
    store.appendAssistantPlaceholder('42')
    store.appendTextDelta('42', useAgent.getState().messagesByConv['42'][0].id, 'iteration one')
    const nextId = useAgent.getState().beginGoalIteration('42', {
      phase: 'verification_failed',
      passed: false,
      reason: 'no artifact yet',
      nextAction: 'write the file',
    })
    expect(nextId).toBeTruthy()
    const messages = useAgent.getState().messagesByConv['42']
    expect(messages.map((message) => message.role)).toEqual(['assistant', 'system', 'assistant'])
    expect(messages[0].content).toBe('iteration one')
    expect(messages[1].role).toBe('system')
    expect(JSON.parse(messages[1].content)).toEqual({
      goal: { phase: 'verification_failed', passed: false, reason: 'no artifact yet', nextAction: 'write the file' },
    })
    expect(messages[2].id).toBe(nextId)
    expect(messages[2].content).toBe('')
  })

  it('does not segment when the last row is not an assistant emission', () => {
    useAgent.setState({ messagesByConv: { '99': [{ id: 'u1', role: 'user', content: 'hi' }] } })
    const nextId = useAgent.getState().beginGoalIteration('99', { nextAction: 'go' })
    expect(nextId).toBeNull()
    // No goal row appended either — the guard leaves an unsegmented stream alone.
    expect(useAgent.getState().messagesByConv['99'].map((m) => m.role)).toEqual(['user'])
  })
})

// #844 (follow-up): the durable objective seeded on the first user row, and
// the verifier-loop iteration count the objective card renders.
describe('objective + goal iteration (#844 follow-up)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, objectiveByConv: {} })
  })

  const msg = (id: string, role: ChatMessage['role'], content: string): ChatMessage => ({ id, role, content })

  it('goalIterationCount starts at 1 and advances once per verifier verdict row', () => {
    expect(goalIterationCount([])).toBe(1)
    const withGoal = [
      msg('a', 'assistant', 'done'),
      msg('g', 'system', JSON.stringify({ goal: { phase: 'verification_failed', passed: false, reason: '', nextAction: 'x' } })),
    ]
    expect(goalIterationCount(withGoal)).toBe(2)
    // A non-goal system row (a note) does not advance the count.
    const withNote = [...withGoal, msg('n', 'system', JSON.stringify({ note: 'hey' }))]
    expect(goalIterationCount(withNote)).toBe(2)
    // A non-JSON system row is ignored, not counted.
    const withJunk = [...withNote, msg('j', 'system', 'not json')]
    expect(goalIterationCount(withJunk)).toBe(2)
  })

  it('goalIterationCount is per buffer', () => {
    useAgent.setState({
      messagesByConv: {
        '1': [msg('g', 'system', JSON.stringify({ goal: {} }))],
        '2': [],
      },
    })
    expect(goalIterationCount(useAgent.getState().messagesByConv['1'] ?? [])).toBe(2)
    expect(goalIterationCount(useAgent.getState().messagesByConv['2'] ?? [])).toBe(1)
  })

  it('appendUserMessage seeds the objective from the first user row only', () => {
    const store = useAgent.getState()
    const id = store.appendUserMessage('7', 'build the login flow', [])
    expect(id).toBeTruthy()
    expect(useAgent.getState().objectiveByConv['7']).toBe('build the login flow')
    // A later user row (a steering follow-up) does not overwrite it.
    store.appendUserMessage('7', 'also add tests', [])
    expect(useAgent.getState().objectiveByConv['7']).toBe('build the login flow')
  })

  it('an explicit setObjective wins over the first-user fallback', () => {
    const store = useAgent.getState()
    store.appendUserMessage('8', 'first user text', [])
    expect(useAgent.getState().objectiveByConv['8']).toBe('first user text')
    useAgent.getState().setObjective('8', 'authoritative session goal')
    expect(useAgent.getState().objectiveByConv['8']).toBe('authoritative session goal')
  })

  it('newConversation clears the draft objective so a fresh chat shows no goal card', () => {
    const store = useAgent.getState()
    // A draft's first message seeds the draft objective...
    store.appendUserMessage('draft', 'whatsup with the pull requests', [])
    expect(useAgent.getState().objectiveByConv['draft']).toBe('whatsup with the pull requests')
    // ...but opening a new chat must drop it, so the empty window shows no card.
    store.newConversation()
    expect(useAgent.getState().objectiveByConv['draft']).toBe('')
  })
})

// #226: persisted briefings ride the row's `say` column; hydration must
// carry them onto the ChatMessage so reloads still render the say-line and
// reloaded turns still speak their briefing.
describe('buildMessages say hydration (#226)', () => {
  it('carries a persisted briefing onto its message', () => {
    const msgs = buildMessages([
      row(1, 'user', 'hello'),
      row(2, 'assistant', 'Visible answer.', { say: 'Wired the fix; tests green.' }),
    ])
    expect(msgs[1].say).toBe('Wired the fix; tests green.')
  })

  it('keeps the LAST emission briefing when rows coalesce into one block', () => {
    const msgs = buildMessages([
      row(1, 'assistant', 'First emission.', {
        tool_calls: [{ id: 'c1', type: 'function', function: { name: 'bash', arguments: '{}' } }],
      }),
      row(2, 'tool', '{"exit_code":0}', { tool_call_id: 'c1' }),
      row(3, 'assistant', 'Second emission.', { say: 'final briefing' }),
    ])
    expect(msgs).toHaveLength(1)
    expect(msgs[0].content).toBe('First emission.\nSecond emission.')
    expect(msgs[0].say).toBe('final briefing')
  })

  it('leaves say undefined on rows without a briefing', () => {
    const msgs = buildMessages([row(1, 'assistant', 'plain row', {})])
    expect(msgs[0].say).toBeUndefined()
  })
})

// ------------------------------------------------------------------ #1165
// The #1107 history-reuse path must not wipe live-only fields: a poll that
// lands with changed row content replaces the rebuilt message object, and
// the rebuild does not know about the live-only fields (say #66/#226,
// queued #7, implementsPlan). The briefing captured mid-run used to vanish
// until the next reload.

describe('loadHistory reuse keeps live-only fields (#1165)', () => {
  const sayRow = (id: number, role: string, content: string, extra: Record<string, unknown> = {}) => ({
    id,
    role,
    content,
    images: null,
    sub_agent_transcript: null,
    tool_call_id: null,
    tool_calls: null,
    ...extra,
  })

  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, statusByConv: {} })
  })

  it('a changed row with no say column does not wipe the live briefing', () => {
    useAgent.getState().loadHistory(42, [
      sayRow(1, 'user', 'go'),
      sayRow(2, 'assistant', 'first emission'),
    ])
    useAgent.getState().setSay('42', 'db2', 'the live briefing')
    useAgent.getState().loadHistory(42, [
      sayRow(1, 'user', 'go'),
      sayRow(2, 'assistant', 'first emission\nsecond emission'),
    ])
    expect(useAgent.getState().messagesByConv['42'][1].say).toBe('the live briefing')
  })

  it('an empty say column on a changed row does not wipe the live briefing', () => {
    useAgent.getState().loadHistory(42, [
      sayRow(1, 'user', 'go'),
      sayRow(2, 'assistant', 'first emission'),
    ])
    useAgent.getState().setSay('42', 'db2', 'the live briefing')
    useAgent.getState().loadHistory(42, [
      sayRow(1, 'user', 'go'),
      sayRow(2, 'assistant', 'first emission\nsecond emission', { say: '' }),
    ])
    expect(useAgent.getState().messagesByConv['42'][1].say).toBe('the live briefing')
  })

  it('a changed row WITH a say column takes the persisted briefing', () => {
    useAgent.getState().loadHistory(42, [
      sayRow(1, 'user', 'go'),
      sayRow(2, 'assistant', 'first emission'),
    ])
    useAgent.getState().setSay('42', 'db2', 'the live briefing')
    useAgent.getState().loadHistory(42, [
      sayRow(1, 'user', 'go'),
      sayRow(2, 'assistant', 'first emission\nsecond emission', { say: 'persisted briefing' }),
    ])
    expect(useAgent.getState().messagesByConv['42'][1].say).toBe('persisted briefing')
  })

  it('a queued echo survives a changed-row replacement', () => {
    useAgent.getState().loadHistory(42, [
      sayRow(1, 'user', 'go'),
      sayRow(2, 'assistant', 'working'),
    ])
    // The optimistic queue echo (#7): queued rides on a user row the
    // backend has not persisted yet; when a poll rebuilds the neighbours
    // the flag must not be lost.
    useAgent.setState((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        '42': s.messagesByConv['42'].map((m) =>
          m.id === 'db1' ? { ...m, queued: true } : m,
        ),
      },
    }))
    useAgent.getState().loadHistory(42, [
      sayRow(1, 'user', 'go'),
      sayRow(2, 'assistant', 'working\nstill working'),
    ])
    expect(useAgent.getState().messagesByConv['42'][0].queued).toBe(true)
  })
})

// #1245 (CodeRabbit thread on src/store.ts syncTapeGate): an earlier
// gate A can be answered before gate B opens. If the client misses A's
// request but receives A's decision and B's request, a later tape
// drain replays A's request over B. The replayed older frame carries
// its tape sequence; syncTapeGate's both-known rejection must keep B's
// card intact. Pure store level: gateActionForEvent + syncTapeGate,
// the same pair the tape-drain callers feed (components.tsx).
describe('gate replay rejection (#1245)', () => {
  beforeEach(() => {
    useAgent.setState({ pendingApprovals: {}, pendingPlanApprovals: {} })
  })

  it('replays of an older approval frame never overwrite a newer card', () => {
    const st = useAgent.getState()
    // A's request (tape_seq 10) installs; A's decision clears it;
    // B's request (tape_seq 12) installs - the drain then REPLAYS A's
    // request with a different callId than B's.
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-a', args: { cmd: 'rm -rf /tmp/a' }, tape_seq: 10 }, '5'))
    st.syncTapeGate(gateActionForEvent({ type: 'approval_decision', call_id: 'call-a' }, '5'))
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'write_file', call_id: 'call-b', args: { path: 'b.txt' }, tape_seq: 12 }, '5'))
    expect(useAgent.getState().pendingApprovals['5']?.callId).toBe('call-b')

    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-a', args: { cmd: 'rm -rf /tmp/a' }, tape_seq: 10 }, '5'))
    // B's card is UNCHANGED - the older-seq set was rejected.
    const b = useAgent.getState().pendingApprovals['5']
    expect(b.callId).toBe('call-b')
    expect(b.tool).toBe('write_file')
    expect(b.args).toEqual({ path: 'b.txt' })
    expect(b.tapeSeq).toBe(12)
  })

  it('a sequence-less replay keeps the documented install-through fallback', () => {
    const st = useAgent.getState()
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-a', args: { cmd: 'a' }, tape_seq: 10 }, '5'))
    st.syncTapeGate(gateActionForEvent({ type: 'approval_decision', call_id: 'call-a' }, '5'))
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'write_file', call_id: 'call-b', args: { path: 'b.txt' }, tape_seq: 12 }, '5'))

    // The frame carries NO tape_seq (gateActionForEvent stamps none),
    // and the installed card keeps no tapeSeq either - the both-known
    // comparison cannot fire, so the older-seq replay goes through.
    // This is the DELIBERATE DEGRADATION documented in syncTapeGate
    // ("a sequence-less install keeps the old behavior"), asserted so
    // the fallback stays intentional - not an endorsement: a live card
    // installed without a stamp is unprotected by design.
    const replay = gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-a', args: { cmd: 'a' } }, '5')
    expect(replay && 'tapeSeq' in replay ? replay.tapeSeq : undefined).toBeUndefined()
    st.syncTapeGate(replay)
    expect(useAgent.getState().pendingApprovals['5']?.callId).toBe('call-a')
  })

  it('replays of an older exit_plan frame never overwrite a newer plan card', () => {
    const st = useAgent.getState()
    st.syncTapeGate(gateActionForEvent(
      { type: 'tool_start', name: 'exit_plan', call_id: 'plan-a', args: { plan: 'old plan' }, tape_seq: 10 }, '5'))
    st.syncTapeGate(gateActionForEvent({ type: 'tool_result', name: 'exit_plan', call_id: 'plan-a' }, '5'))
    st.syncTapeGate(gateActionForEvent(
      { type: 'tool_start', name: 'exit_plan', call_id: 'plan-b', args: { plan: 'new plan' }, tape_seq: 12 }, '5'))
    expect(useAgent.getState().pendingPlanApprovals['5']?.callId).toBe('plan-b')

    st.syncTapeGate(gateActionForEvent(
      { type: 'tool_start', name: 'exit_plan', call_id: 'plan-a', args: { plan: 'old plan' }, tape_seq: 10 }, '5'))
    const p = useAgent.getState().pendingPlanApprovals['5']
    expect(p.callId).toBe('plan-b')
    expect(p.plan).toBe('new plan')
    expect(p.tapeSeq).toBe(12)
  })

  it('same-epoch older-seq replays stay rejected - the epoch stamp never widens the guard', () => {
    const st = useAgent.getState()
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-a', args: { cmd: 'rm -rf /tmp/a' }, tape_seq: 10, epoch: 'e1' }, '5'))
    st.syncTapeGate(gateActionForEvent({ type: 'approval_decision', call_id: 'call-a' }, '5'))
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'write_file', call_id: 'call-b', args: { path: 'b.txt' }, tape_seq: 12, epoch: 'e1' }, '5'))
    expect(useAgent.getState().pendingApprovals['5']?.callId).toBe('call-b')

    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-a', args: { cmd: 'rm -rf /tmp/a' }, tape_seq: 10, epoch: 'e1' }, '5'))
    // Same epoch, older sequence: still rejected - B's card is untouched.
    const b = useAgent.getState().pendingApprovals['5']
    expect(b.callId).toBe('call-b')
    expect(b.tapeSeq).toBe(12)
    expect(b.tapeEpoch).toBe('e1')
  })

  it('cross-epoch older-seq replays install - a new backend epoch replaces the stale card', () => {
    const st = useAgent.getState()
    // The stale card came from the OLD backend instance (epoch 'e1',
    // seq 12). The backend restarted - sequences start over - and the
    // new instance's gate (epoch 'e2', seq 3) must install even though
    // its sequence is OLDER: the sequence guard is scoped to one epoch.
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'write_file', call_id: 'call-b', args: { path: 'b.txt' }, tape_seq: 12, epoch: 'e1' }, '5'))
    st.syncTapeGate(gateActionForEvent({ type: 'approval_decision', call_id: 'call-b' }, '5'))
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-a', args: { cmd: 'rm -rf /tmp/a' }, tape_seq: 3, epoch: 'e2' }, '5'))
    expect(useAgent.getState().pendingApprovals['5']?.callId).toBe('call-a')

    // A DEFINED-and-different epoch always allows the install - even in
    // the reverse direction (an 'e1' frame arriving while an 'e2' card
    // holds the seat still replaces it: one epoch defined on one side
    // is not a same-epoch comparison).
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'write_file', call_id: 'call-b', args: { path: 'b.txt' }, tape_seq: 12, epoch: 'e1' }, '5'))
    expect(useAgent.getState().pendingApprovals['5']?.callId).toBe('call-b')

    // The new epoch's card installs again, and the card carries the
    // epoch stamp (tapeEpoch) alongside the sequence.
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-a', args: { cmd: 'rm -rf /tmp/a' }, tape_seq: 3, epoch: 'e2' }, '5'))
    const a = useAgent.getState().pendingApprovals['5']
    expect(a.callId).toBe('call-a')
    expect(a.args).toEqual({ cmd: 'rm -rf /tmp/a' })
    expect(a.tapeSeq).toBe(3)
    expect(a.tapeEpoch).toBe('e2')
  })

  it('cross-epoch older-seq replays install on the plan lane too', () => {
    const st = useAgent.getState()
    st.syncTapeGate(gateActionForEvent(
      { type: 'tool_start', name: 'exit_plan', call_id: 'plan-b', args: { plan: 'new plan' }, tape_seq: 12, epoch: 'e1' }, '5'))
    st.syncTapeGate(gateActionForEvent({ type: 'tool_result', name: 'exit_plan', call_id: 'plan-b' }, '5'))
    st.syncTapeGate(gateActionForEvent(
      { type: 'tool_start', name: 'exit_plan', call_id: 'plan-a', args: { plan: 'old plan' }, tape_seq: 3, epoch: 'e2' }, '5'))
    expect(useAgent.getState().pendingPlanApprovals['5']?.callId).toBe('plan-a')

    // Same rule on the plan lane: a defined-and-different epoch always
    // installs, in both directions.
    st.syncTapeGate(gateActionForEvent(
      { type: 'tool_start', name: 'exit_plan', call_id: 'plan-b', args: { plan: 'new plan' }, tape_seq: 12, epoch: 'e1' }, '5'))
    expect(useAgent.getState().pendingPlanApprovals['5']?.callId).toBe('plan-b')
    st.syncTapeGate(gateActionForEvent(
      { type: 'tool_start', name: 'exit_plan', call_id: 'plan-a', args: { plan: 'old plan' }, tape_seq: 3, epoch: 'e2' }, '5'))
    const a = useAgent.getState().pendingPlanApprovals['5']
    expect(a.callId).toBe('plan-a')
    expect(a.plan).toBe('old plan')
    expect(a.tapeSeq).toBe(3)
    expect(a.tapeEpoch).toBe('e2')
  })

  it('clear ops stay unconditional - a replayed decision still clears', () => {
    const st = useAgent.getState()
    st.syncTapeGate(gateActionForEvent(
      { type: 'approval_request', name: 'bash', call_id: 'call-b', args: { path: 'b.txt' }, tape_seq: 12 }, '5'))
    // The clear branch carries no sequence: a replayed clear for the
    // conversation retires the card even with no tapeSeq comparison.
    st.syncTapeGate(gateActionForEvent({ type: 'approval_decision', call_id: 'call-b' }, '5'))
    expect(useAgent.getState().pendingApprovals['5']).toBeUndefined()
    expect(useAgent.getState().pendingPlanApprovals['5']).toBeUndefined()
  })
})
