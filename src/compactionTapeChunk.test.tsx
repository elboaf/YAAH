// The fold's tape line (#1213): the compact_history lifecycle chip must
// read as a context fold on the telemetry tape, not as a model tool call.

import { describe, expect, it } from 'vitest'

import { tapeChunkForEvent } from './components'

describe('compact_history tape chunks (#1213)', () => {
  it('names the fold on the tape, not the tool name', () => {
    const chunk = tapeChunkForEvent({
      type: 'tool_start',
      name: 'compact_history',
      call_id: 'compact-1-mid_turn',
      args: { phase: 'mid_turn', prompt_tokens: 120000 },
    } as never)
    expect(chunk).toContain('context fold')
    expect(chunk).toContain('mid_turn')
    expect(chunk).not.toContain('compact_history')
  })

  it('carries the fold result headline as plain text', () => {
    const chunk = tapeChunkForEvent({
      type: 'tool_result',
      name: 'compact_history',
      call_id: 'compact-1-mid_turn',
      result: { output: 'folded 3 rounds into the summary - watermark 42' },
    } as never)
    expect(chunk).toContain('folded 3 rounds into the summary')
    // No JSON braces around the headline.
    expect(chunk).not.toContain('{')
  })

  it('other tools keep their old tape shape', () => {
    const chunk = tapeChunkForEvent({
      type: 'tool_start',
      name: 'read_file',
      call_id: 'c1',
      args: { path: 'a.py' },
    } as never)
    expect(chunk).toContain('read_file a.py')
  })
})
