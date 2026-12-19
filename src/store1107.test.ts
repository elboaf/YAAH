// #1107: per-delta store-write guards and history object reuse.
// 1. setModelCall must not write the store when the stored value is already
//    equal (the run-event feed calls onModelCall(null) for every
//    non-model_call event - the per-delta hot path).
// 2. loadHistory must keep the previous message objects when the rebuilt
//    transcript is unchanged, so memoised MessageViews skip the 2.5 s
//    agent live-follow poll re-render.

import { describe, expect, it, beforeEach } from 'vitest'
import { useAgent } from './store'
import type { StoredMessage } from './api'

const row = (id: number, role: string, content: string, extra: Record<string, unknown> = {}) =>
  ({
    id,
    role,
    content,
    images: null,
    sub_agent_transcript: null,
    tool_call_id: null,
    tool_calls: null,
    ...extra,
  }) as unknown as StoredMessage

describe('setModelCall same-value guard (#1107)', () => {
  beforeEach(() => {
    useAgent.setState({ modelCallByConv: {} })
  })

  it('does not write the store when clearing an already-null slot', () => {
    const store = useAgent.getState()
    store.setModelCall('9', null) // first clear: a write happens
    const mapAfterFirst = useAgent.getState().modelCallByConv
    // Every subsequent per-delta null write must be a no-op (same map ref).
    store.setModelCall('9', null)
    store.setModelCall('9', null)
    store.setModelCall('9', null)
    expect(useAgent.getState().modelCallByConv).toBe(mapAfterFirst)
  })

  it('does not write the store when re-setting the identical call object', () => {
    const store = useAgent.getState()
    const mc = { provider: 'anthropic', model: 'claude-x', startedAt: 1234 }
    store.setModelCall('9', mc)
    const mapAfterFirst = useAgent.getState().modelCallByConv
    // A repeated event for the same provider/model (new startedAt, same
    // identity fields) must not re-render subscribers.
    store.setModelCall('9', { provider: 'anthropic', model: 'claude-x', startedAt: 5678 })
    expect(useAgent.getState().modelCallByConv).toBe(mapAfterFirst)
  })

  it('still writes on a real change: null -> call, call -> null, call -> different model', () => {
    const store = useAgent.getState()
    store.setModelCall('9', { provider: 'anthropic', model: 'claude-x', startedAt: 1 })
    const afterSet = useAgent.getState().modelCallByConv
    expect(afterSet['9']).toEqual({ provider: 'anthropic', model: 'claude-x', startedAt: 1 })
    store.setModelCall('9', null)
    expect(useAgent.getState().modelCallByConv['9']).toBeNull()
    store.setModelCall('9', { provider: 'openai', model: 'gpt-y', startedAt: 2 })
    expect(useAgent.getState().modelCallByConv['9']).toEqual({ provider: 'openai', model: 'gpt-y', startedAt: 2 })
    // The null-clear above must have produced a NEW map (real writes are not
    // swallowed by the guard).
    expect(afterSet).not.toBe(useAgent.getState().modelCallByConv)
  })

  it('leaves other conversations untouched when guarding', () => {
    const store = useAgent.getState()
    store.setModelCall('1', null)
    const map = useAgent.getState().modelCallByConv
    store.setModelCall('2', { provider: 'p', model: 'm', startedAt: 1 })
    // A guard no-op for key 1 must not disturb key 2's write.
    store.setModelCall('1', null)
    const now = useAgent.getState().modelCallByConv
    expect(now['2']).toEqual({ provider: 'p', model: 'm', startedAt: 1 })
    expect(now).not.toBe(map)
  })
})

describe('loadHistory object reuse (#1107)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, statusByConv: {} })
  })

  it('keeps identical message identities across a repeated poll', () => {
    const rows = [row(1, 'user', 'hello'), row(2, 'assistant', 'hi')]
    useAgent.getState().loadHistory(42, rows)
    const first = useAgent.getState().messagesByConv['42']
    // The live-follow poll re-pulls the same rows every 2.5 s: the store
    // must keep the same objects so memoised MessageViews skip re-render.
    useAgent.getState().loadHistory(42, rows)
    useAgent.getState().loadHistory(42, rows.map((r) => ({ ...r })))
    const last = useAgent.getState().messagesByConv['42']
    // Every message keeps its object identity across the poll - that is
    // what the memoised MessageView compares.
    expect(last.length).toBe(first.length)
    last.forEach((m, i) => expect(m).toBe(first[i]))
  })

  it('replaces identities when a message changes (new row, edited content)', () => {
    const rows = [row(1, 'user', 'hello'), row(2, 'assistant', 'hi')]
    useAgent.getState().loadHistory(42, rows)
    const first = useAgent.getState().messagesByConv['42']
    useAgent.getState().loadHistory(42, [...rows, row(3, 'user', 'there')])
    const grown = useAgent.getState().messagesByConv['42']
    expect(grown).not.toBe(first)
    // The third row is a user row: a new message, no coalescing with the
    // assistant block above it.
    expect(grown).toHaveLength(3)
    // Unchanged prefix keeps its identity within the new array.
    expect(grown[0]).toBe(first[0])
    expect(grown[1]).toBe(first[1])
    // A content edit gives the edited message a fresh identity.
    useAgent.getState().loadHistory(42, [row(1, 'user', 'hello'), row(2, 'assistant', 'hi!')])
    const edited = useAgent.getState().messagesByConv['42']
    expect(edited[1]).not.toBe(first[1])
    expect(edited[0]).toBe(first[0])
  })

  it('still skips the reload while a live run owns the buffer (issue #10)', () => {
    useAgent.setState({ statusByConv: { '42': 'thinking' } })
    useAgent.getState().loadHistory(42, [row(1, 'user', 'hello')])
    expect(useAgent.getState().messagesByConv['42']).toBeUndefined()
  })

  it('a changed tool result lands (duration_ms change is not swallowed)', () => {
    const mk = (dur: number) => [
      row(1, 'assistant', 'ran it', {
        tool_calls: [{ id: 'c1', function: { name: 'bash' } }],
      }),
      row(2, 'tool', 'ok', { tool_call_id: 'c1', duration_ms: dur }),
    ]
    useAgent.getState().loadHistory(42, mk(100))
    const first = useAgent.getState().messagesByConv['42']
    useAgent.getState().loadHistory(42, mk(250))
    const next = useAgent.getState().messagesByConv['42']
    expect(next).not.toBe(first)
  })
})
