// #893 (part 2): the store's fire-and-forget model summary. setObjective
// keeps the verbatim objective untouched (the #893 contract), clears a
// stale cached line when the objective changes, stores the model's line
// when the call lands, and never surfaces a call failure.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const calls: Array<{ text: string; providerModel: string; conversationId: number | null }> = []
let nextResult: { summary: string; fallback: boolean } = {
  summary: 'Verify open issues: fixed vs. still open',
  fallback: false,
}
let nextError: Error | null = null

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    summarizeObjectiveText: (
      text: string,
      providerModel = '',
      conversationId: number | null = null,
    ) => {
      calls.push({ text, providerModel, conversationId })
      if (nextError) return Promise.reject(nextError)
      return Promise.resolve(nextResult)
    },
  }
})

const { useAgent } = await import('./store')

afterEach(() => {
  calls.length = 0
  nextResult = { summary: 'Verify open issues: fixed vs. still open', fallback: false }
  nextError = null
})

beforeEach(() => {
  // Reset the goal state the tests touch.
  useAgent.setState({
    objectiveByConv: {},
    objectiveSummaryByConv: {},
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

  it('keeps the current line on a same-objective re-seed (row refresh at run-end)', async () => {
    useAgent.getState().setObjective('7', 'the goal')
    await flush()
    const line = useAgent.getState().objectiveSummaryByConv['7']
    // The row re-seed at run-end sets the SAME objective: the line must
    // survive (no stale-clear, no cap gap), and the re-seed's fresh call
    // resolves to the same line.
    useAgent.getState().setObjective('7', 'the goal')
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe(line)
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe(line)
  })

  it('clears the summary when the objective blanks', async () => {
    useAgent.getState().setObjective('7', 'the goal')
    await flush()
    useAgent.getState().setObjective('7', '')
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
  })

  it('swallows a failed call (the cap stays, no throw)', async () => {
    nextError = new Error('Backend is unreachable')
    expect(() => useAgent.getState().setObjective('7', 'the goal')).not.toThrow()
    await flush()
    // The objective-change clear left '' — the cap renders.
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
  })

  it('ignores an empty model line from the backend', async () => {
    nextResult = { summary: '   ', fallback: true }
    useAgent.getState().setObjective('7', 'the goal')
    await flush()
    expect(useAgent.getState().objectiveSummaryByConv['7']).toBe('')
  })

  it('passes an explicit model hint through', async () => {
    useAgent.getState().setObjective('7', 'the goal', { model: 'llama.cpp::qwen3-8b' })
    expect(calls[0].providerModel).toBe('llama.cpp::qwen3-8b')
  })
})
