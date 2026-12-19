// #1217: the persistent fold marker survives a conversation reload.
// The engine persists a committed fold as conversation metadata (summary +
// watermark), never as a message row - the marker is a local buffer row.
// loadHistory reconstructs it from the durable fold metadata the caller
// carries, so reopening the conversation still shows "context folded".

import { describe, expect, it, beforeEach } from 'vitest'
import { useAgent } from './store'
import type { StoredMessage } from './api'

const row = (id: number, role: string, content: string) =>
  ({
    id,
    role,
    content,
    images: null,
    sub_agent_transcript: null,
    tool_call_id: null,
    tool_calls: null,
  }) as unknown as StoredMessage

const markerRows = (buf: readonly { id: string }[]) =>
  buf.filter((m) => m.id.startsWith('compaction-'))

describe('fold marker reconstruction on reload (#1217)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, statusByConv: {} })
  })

  it('reconstructs the marker at the buffer head from the fold metadata', () => {
    const rows = [row(10, 'user', 'hello'), row(11, 'assistant', 'hi')]
    useAgent
      .getState()
      .loadHistory(42, rows, { compaction: { watermark: 9, summary: '<summary>x</summary>' } })
    const buf = useAgent.getState().messagesByConv['42']
    expect(markerRows(buf)).toHaveLength(1)
    // The marker sits at the head: the fold covers everything at/below the
    // watermark, so the record opens the transcript.
    expect(buf[0].id).toBe('compaction-9')
    expect(buf[0].role).toBe('system')
    const parsed = JSON.parse(buf[0].content)
    expect(parsed.compaction.watermark).toBe(9)
  })

  it('adds no marker when the conversation has no committed fold', () => {
    const rows = [row(10, 'user', 'hello')]
    useAgent.getState().loadHistory(42, rows, { compaction: { watermark: null, summary: null } })
    expect(markerRows(useAgent.getState().messagesByConv['42'])).toHaveLength(0)
    // Absent metadata (older callers / remote paths) must not guess either.
    useAgent.getState().loadHistory(43, rows)
    expect(markerRows(useAgent.getState().messagesByConv['43'] ?? [])).toHaveLength(0)
  })

  it('a live marker in the buffer wins - no duplicate after the reload', () => {
    const rows = [row(10, 'user', 'hello'), row(11, 'assistant', 'hi')]
    // The live compaction event appended the marker this session...
    useAgent.getState().appendRawMessage('42', {
      id: 'compaction-9',
      role: 'system',
      content: JSON.stringify({ compaction: { phase: 'mid_turn', prompt_tokens: 120000, watermark: 9 } }),
    })
    // ...then a history rebuild lands carrying the same fold metadata.
    useAgent.getState().loadHistory(42, rows, { compaction: { watermark: 9, summary: 'x' } })
    const buf = useAgent.getState().messagesByConv['42']
    expect(markerRows(buf)).toHaveLength(1)
    // The live row (with its phase and measured size) survives, untouched.
    expect(JSON.parse(buf.find((m) => m.id === 'compaction-9')!.content).compaction.phase).toBe('mid_turn')
  })

  it('a same-id marker already in the buffer survives the rebuild exactly once', () => {
    // The live-marker check reads the PREVIOUS buffer; a marker that was
    // part of the previous buffer (however it got there) must not end up
    // twice after a rebuild that carries the same fold metadata.
    useAgent.getState().appendRawMessage('42', {
      id: 'compaction-9',
      role: 'system',
      content: JSON.stringify({ compaction: { phase: 'pre_request', watermark: 9 } }),
    })
    useAgent
      .getState()
      .loadHistory(42, [row(10, 'user', 'hello')], { compaction: { watermark: 9 } })
    expect(markerRows(useAgent.getState().messagesByConv['42'])).toHaveLength(1)
  })
})
