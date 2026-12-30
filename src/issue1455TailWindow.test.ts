// #1455: the transcript window - tail-only open, the scroll-up prepend
// merge, and the poll merge into a windowed buffer.
//
// The store contract: a windowed loadHistory marks the buffer (older rows
// exist server-side); prependHistory merges one older page at the head
// without duplicating rows or dropping the fold marker; a full load clears
// the mark. The scroll-up effect's cursor derivation (oldest persisted row
// id) is exercised through the same buffer shapes.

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

describe('tail window state (#1455)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, statusByConv: {}, hasMoreByConv: {}, persistedRowsByConv: {} })
  })

  it('a windowed load marks the buffer; an explicit full load clears it', () => {
    useAgent.getState().loadHistory(7, [row(1, 'user', 'a'), row(2, 'assistant', 'b')], { windowed: true })
    expect(useAgent.getState().hasMoreByConv['7']).toBe(true)
    // An explicit full load (windowed === false) of the same conversation
    // clears the stale mark.
    useAgent.getState().loadHistory(7, [row(1, 'user', 'a'), row(2, 'assistant', 'b'), row(3, 'user', 'c')], { windowed: false })
    expect(useAgent.getState().hasMoreByConv['7']).toBe(false)
  })

  it('an unwindowed load leaves the mark untouched (merge callers)', () => {
    useAgent.getState().loadHistory(7, [row(1, 'user', 'a')], { windowed: true })
    // A merge load (preserveIds) with no windowed flag must NOT clear the
    // mark - the buffer is still a window.
    useAgent.getState().loadHistory(7, [row(1, 'user', 'a'), row(2, 'assistant', 'b')], { preserveIds: [] })
    expect(useAgent.getState().hasMoreByConv['7']).toBe(true)
  })
})

describe('prependHistory: the scroll-up page merge (#1455)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, statusByConv: {}, hasMoreByConv: {}, persistedRowsByConv: {} })
  })

  it('prepends an older page at the head, no duplicates', () => {
    // The window: rows 101-103 (the newest three).
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a'), row(102, 'assistant', 'b'), row(103, 'user', 'c')], { windowed: true })
    // The older page: rows 98-100.
    useAgent.getState().prependHistory(9, [row(98, 'user', 'x'), row(99, 'assistant', 'y'), row(100, 'user', 'z')], true)
    const buf = useAgent.getState().messagesByConv['9']
    const ids = buf.map((m) => m.id)
    expect(ids).toEqual(['db98', 'db99', 'db100', 'db101', 'db102', 'db103'])
    expect(useAgent.getState().hasMoreByConv['9']).toBe(true)
  })

  it('a page overlapping the window does not duplicate rows', () => {
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a'), row(102, 'assistant', 'b')], { windowed: true })
    // An overlapping page (row 102 already in the buffer).
    useAgent.getState().prependHistory(9, [row(100, 'user', 'z'), row(102, 'assistant', 'b')], true)
    const ids = useAgent.getState().messagesByConv['9'].map((m) => m.id)
    expect(ids).toEqual(['db100', 'db101', 'db102'])
  })

  it('the fold marker stays at the head across a prepend', () => {
    // A windowed load WITH fold metadata: the marker is reconstructed at
    // the head.
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a'), row(102, 'assistant', 'b')], {
      windowed: true,
      compaction: { watermark: 50, summary: '<summary>x</summary>' },
    })
    expect(markerRows(useAgent.getState().messagesByConv['9'])).toHaveLength(1)
    useAgent.getState().prependHistory(9, [row(98, 'user', 'x'), row(99, 'assistant', 'y')], true)
    const buf = useAgent.getState().messagesByConv['9']
    expect(buf[0].id).toBe('compaction-50')
    expect(buf.map((m) => m.id)).toEqual(['compaction-50', 'db98', 'db99', 'db101', 'db102'])
  })

  it('an empty final page clears the mark, keeps the buffer', () => {
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a')], { windowed: true })
    useAgent.getState().prependHistory(9, [], false)
    expect(useAgent.getState().hasMoreByConv['9']).toBe(false)
    expect(useAgent.getState().messagesByConv['9'].map((m) => m.id)).toEqual(['db101'])
  })
})

describe('poll merge into a windowed buffer (#1455)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, statusByConv: {}, hasMoreByConv: {}, persistedRowsByConv: {} })
  })

  it('a windowed tail poll keeps the window and appends new rows', () => {
    // The window: rows 101-103.
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a'), row(102, 'assistant', 'b'), row(103, 'user', 'c')], { windowed: true })
    // The poll returns the same tail plus a new row (the run streamed).
    useAgent.getState().loadHistory(
      9,
      [row(101, 'user', 'a'), row(102, 'assistant', 'b'), row(103, 'user', 'c'), row(104, 'assistant', 'd')],
      { preserveIds: [], windowed: true },
    )
    const buf = useAgent.getState().messagesByConv['9']
    expect(buf.map((m) => m.id)).toEqual(['db101', 'db102', 'db103', 'db104'])
    expect(useAgent.getState().hasMoreByConv['9']).toBe(true)
  })

  it('the window never shrinks: a shorter tail poll keeps the old rows', () => {
    // The window holds rows 98-103 (after a scroll-up prepend).
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a'), row(102, 'assistant', 'b'), row(103, 'user', 'c')], { windowed: true })
    useAgent.getState().prependHistory(9, [row(98, 'user', 'x'), row(99, 'assistant', 'y'), row(100, 'user', 'z')], true)
    // The production poll shape (components.tsx: the live-follow pull):
    // tail-only rows AND preserveIds carrying ONLY the mirror-owned
    // placeholder ids - an idle conversation preserves nothing, so the
    // poll's rows are the ONLY rows the caller states. The store must
    // union them with the window's already-loaded rows: the tail 102-104
    // stops before the window's head (98-101) and must not drop it.
    useAgent.getState().loadHistory(
      9,
      [row(102, 'assistant', 'b'), row(103, 'user', 'c'), row(104, 'assistant', 'd')],
      { preserveIds: [], windowed: true },
    )
    const ids = useAgent.getState().messagesByConv['9'].map((m) => m.id)
    // The EXACT ordered array: no row lost (98-103 all kept), no row
    // placed after the tail it precedes (chronological order preserved),
    // 104 appended. Membership-only assertions would accept the wrong
    // order - e.g. the tail rows appended AFTER the older ones.
    expect(ids).toEqual(['db98', 'db99', 'db100', 'db101', 'db102', 'db103', 'db104'])
    expect(useAgent.getState().hasMoreByConv['9']).toBe(true)
  })
})

describe('page prepend reconciles raw rows (#1455 review)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, statusByConv: {}, hasMoreByConv: {}, persistedRowsByConv: {} })
  })

  it('an overlapping coalesced emission is not duplicated across pages', () => {
    // The window: assistant emissions 101-102 coalesce into one block
    // (db101 = 'B\nC').
    useAgent.getState().loadHistory(9, [row(101, 'assistant', 'B'), row(102, 'assistant', 'C')], { windowed: true })
    // An older page containing emission 100 ('A') plus the OVERLAPPING
    // 101-102: the raw rows merge by id first, so the rebuild coalesces
    // 100-102 into ONE block - not a duplicated 'B\nC'.
    useAgent.getState().prependHistory(9, [row(100, 'assistant', 'A'), row(101, 'assistant', 'B'), row(102, 'assistant', 'C')], true)
    const buf = useAgent.getState().messagesByConv['9']
    expect(buf.map((m) => m.id)).toEqual(['db100'])
    expect(buf[0].content).toBe('A\nB\nC')
  })

  it('a tool result finds its assistant caller across a page boundary', () => {
    const caller = (id: number) =>
      ({
        id,
        role: 'assistant',
        content: 'running it',
        images: null,
        sub_agent_transcript: null,
        tool_call_id: null,
        tool_calls: [{ id: 'c1', function: { name: 'bash' } }],
      }) as unknown as StoredMessage
    const result = (id: number) =>
      ({
        id,
        role: 'tool',
        content: '"ok"',
        images: null,
        sub_agent_transcript: null,
        tool_call_id: 'c1',
        tool_calls: null,
      }) as unknown as StoredMessage
    // The newer page holds only the tool result: rendered standalone it
    // would be an orphan (its caller is not in the buffer yet).
    useAgent.getState().loadHistory(9, [row(100, 'user', 'go'), result(101)], { windowed: true })
    expect(useAgent.getState().messagesByConv['9'].map((m) => m.id)).toEqual(['db100', 'db101'])
    // The older page carries the assistant caller row: the rebuild pairs
    // them - the tool result is ABSORBED into the caller's block, not a
    // second standalone row.
    useAgent.getState().prependHistory(9, [caller(99)], true)
    const buf = useAgent.getState().messagesByConv['9']
    expect(buf.map((m) => m.id)).toEqual(['db99', 'db100'])
    expect(buf[0].toolCalls?.[0].id).toBe('c1')
  })
})

describe('terminal settle keeps the scroll-up window (#1455 review round 2)', () => {
  beforeEach(() => {
    useAgent.setState({ messagesByConv: {}, statusByConv: {}, hasMoreByConv: {}, persistedRowsByConv: {} })
  })

  it('a releaseProtected tail settle unions with the loaded window, never replaces it', () => {
    // The window: rows 98-103 (the user scrolled up into older pages).
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a'), row(102, 'assistant', 'b'), row(103, 'user', 'c')], { windowed: true })
    useAgent.getState().prependHistory(9, [row(98, 'user', 'x'), row(99, 'assistant', 'y'), row(100, 'user', 'z')], true)
    // The production terminal-settle shape (components.tsx: the mirror's
    // terminal frame and the reconnect reconcile): a tail-only read PLUS
    // releaseProtected - the release is the MIRRORED-row verdict, not a
    // persisted-row replace. The settle's tail (102-105) must UNION with
    // the window: rows 98-101 survive, 104-105 append.
    useAgent.getState().loadHistory(
      9,
      [row(102, 'assistant', 'b'), row(103, 'user', 'c'), row(104, 'assistant', 'd'), row(105, 'user', 'e')],
      { releaseProtected: true, windowed: true },
    )
    const ids = useAgent.getState().messagesByConv['9'].map((m) => m.id)
    expect(ids).toEqual(['db98', 'db99', 'db100', 'db101', 'db102', 'db103', 'db104', 'db105'])
    // The window stays marked: older rows still exist server-side.
    expect(useAgent.getState().hasMoreByConv['9']).toBe(true)
  })

  it('an explicit full load still replaces the tracked rows', () => {
    // The replace contract survives for the caller that carries everything.
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a'), row(102, 'assistant', 'b')], { windowed: true })
    useAgent.getState().prependHistory(9, [row(98, 'user', 'x')], true)
    useAgent.getState().loadHistory(9, [row(101, 'user', 'a'), row(102, 'assistant', 'b'), row(103, 'user', 'c')], { windowed: false })
    const ids = useAgent.getState().messagesByConv['9'].map((m) => m.id)
    expect(ids).toEqual(['db101', 'db102', 'db103'])
    expect(useAgent.getState().hasMoreByConv['9']).toBe(false)
  })
})
