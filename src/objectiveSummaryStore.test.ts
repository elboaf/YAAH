// #893 (part 2): the store's fire-and-forget model summary. setObjective
// keeps the verbatim objective untouched (the #893 contract), clears a
// stale cached line when the objective changes, stores the model's line
// when the call lands, and never surfaces a call failure.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

type Result = { summary: string; fallback: boolean }
type Impl = (
  text: string,
  providerModel: string,
  conversationId: number | null,
) => Promise<Result>

// Shared mock state — hoisted so the factory below can close over it.
const mockState = vi.hoisted(() => ({
  calls: [] as Array<{ text: string; providerModel: string; conversationId: number | null }>,
  impl: null as Impl | null,
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    summarizeObjectiveText: (
      text: string,
      providerModel = '',
      conversationId: number | null = null,
    ) => {
      mockState.calls.push({ text, providerModel, conversationId })
      const impl =
        mockState.impl ??
        (() => Promise.resolve({
          summary: 'Verify open issues: fixed vs. still open',
          fallback: false,
        }))
      return impl(text, providerModel, conversationId)
    },
  }
})

const { useAgent } = await import('./store')

const calls = mockState.calls

afterEach(() => {
  calls.length = 0
  mockState.impl = null
})

beforeEach(() => {
  // Reset the goal state the tests touch.
  useAgent.setState({
    objectiveByConv: {},
    objectiveSummaryByConv: {},
    objectiveSummaryOfByConv: {},
    runLiveByConv: {},
  })
})

const flush = async () => {
  await new Promise((r) => setTimeout(r, 0))
}

describe('setObjective (#893 part 2)', () => {
  it('fires the summary call for a conversation objective, with the conv id', async () => {
    useAgent.getState().setObjective('7', 'a long prompt that needs summarizing')
    expect(calls).toEqual([
      { text: 'a long prompt that needs summarizing', providerModel: '', conversationId: 7 },
    ])
  })

  it('does NOT fire for the draft key or non-numeric keys', async () => {
    useAgent.getState().setObjective('draft', 'a goal')
    useAgent.getState().setObjective('remote:12', 'a goal')
    expect(calls.length).toBe(0)
  })

  it('stores the model line when the call lands', async () => {
    useAgent.getState().setObjective('7', 'a long prompt that needs summarizing')
    // The objective-change clear set it to '' (cap renders) until the call
    // lands.
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe(
      'Verify open issues: fixed vs. still open',
    )
  })

  it('never alters the verbatim objective (the #893 contract)', async () => {
    const verbatim =
      'can you take a look through the open issues and verify which have ' +
      'been fixed and which still need work across the whole tracker?'
    useAgent.getState().setObjective('7', verbatim)
    await flush()
    expect(useAgent.getState().objectiveByConv['7']).toBe(verbatim)
  })

  it('clears a stale summary when the objective changes (the cap shows in the gap)', async () => {
    useAgent.getState().setObjective('7', 'first goal')
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe(
      'Verify open issues: fixed vs. still open',
    )
    // A new goal: the previous line must not render under it.
    useAgent.getState().setObjective('7', 'second goal entirely different')
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
  })

  it('keeps the current line on a same-objective re-seed and skips the call (dedupe)', async () => {
    useAgent.getState().setObjective('7', 'the goal')
    await flush()
    const line = useAgent.getState().objectiveSummaryByConv['7']
    // The row re-seed at run-end sets the SAME objective: the line must
    // survive (no stale-clear, no cap gap) AND no second model call is
    // fired — a completed summary for the same objective + model is
    // already displayed (CodeRabbit round 1).
    useAgent.getState().setObjective('7', 'the goal')
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe(line)
    expect(calls.length).toBe(1)
  })

  it('reuses an in-flight request for a same-objective re-set (dedupe)', async () => {
    // CodeRabbit round 1: TodoWrite / row re-seeds re-set the same
    // objective while the first call is still pending — the second
    // setObjective must NOT start another request.
    mockState.impl = () => Promise.resolve({ summary: 'Summarized goal', fallback: false })
    useAgent.getState().setObjective('7', 'the goal')
    useAgent.getState().setObjective('7', 'the goal')
    expect(calls.length).toBe(1)
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('Summarized goal')
  })

  // Defer ONLY the objective named `deferText`; every other call resolves
  // with the default line. Lets one call be held back while the rest land.
  const deferOne = (deferText: string) => {
    const deferred: Array<{ text: string; resolve: (v: Result) => void }> = []
    mockState.impl = (text) =>
      text === deferText
        ? new Promise<Result>((resolve) => deferred.push({ text, resolve }))
        : Promise.resolve({
            summary: 'Verify open issues: fixed vs. still open',
            fallback: false,
          })
    return deferred
  }

  it('discards an out-of-order completion for an older objective (guard)', async () => {
    // CodeRabbit round 1: objective A's response must not land under
    // objective B. A is held back; B lands first; A arrives after and is
    // dropped.
    const deferred = deferOne('objective A')
    useAgent.getState().setObjective('7', 'objective A')
    useAgent.getState().setObjective('7', 'objective B')
    await flush()
    // B's line is displayed (A is still in flight)...
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe(
      'Verify open issues: fixed vs. still open',
    )
    // ...then A's stale response arrives: it must be discarded.
    deferred[0]?.resolve({ summary: 'STALE LINE FOR A', fallback: false })
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe(
      'Verify open issues: fixed vs. still open',
    )
  })

  it('does not restore a line after the objective was blanked (guard)', async () => {
    const deferred = deferOne('the goal')
    useAgent.getState().setObjective('7', 'the goal')
    useAgent.getState().setObjective('7', '') // blank
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
    deferred[0]?.resolve({ summary: 'LATE LINE', fallback: false })
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
  })

  it('clears the summary when the objective blanks', async () => {
    useAgent.getState().setObjective('7', 'the goal')
    await flush()
    useAgent.getState().setObjective('7', '')
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
  })

  it('swallows a failed call (the cap stays, no throw)', async () => {
    mockState.impl = () => Promise.reject(new Error('Backend is unreachable'))
    expect(() => useAgent.getState().setObjective('7', 'the goal')).not.toThrow()
    await flush()
    // The objective-change clear left '' — the cap renders.
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
  })

  it('ignores an empty model line from the backend', async () => {
    mockState.impl = () => Promise.resolve({ summary: '   ', fallback: true })
    useAgent.getState().setObjective('7', 'the goal')
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
  })

  it('passes an explicit model hint through', async () => {
    useAgent.getState().setObjective('7', 'the goal', { model: 'llama.cpp::qwen3-8b' })
    expect(calls[0].providerModel).toBe('llama.cpp::qwen3-8b')
  })
})
