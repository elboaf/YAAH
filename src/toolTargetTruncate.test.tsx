// Issue #924: toolTarget can emit 49 chars for a single long token.
//
// toolTarget truncates the call target at 48 chars. For a single long token
// with no space to cut at (a long file path, URL, or query) the old code
// produced t.slice(0, 48) + '…' = 49 chars, over the budget. The fix caps the
// head at 47 when there is no space, so the rendered body stays within 48.
//
// toolTarget is not exported, so this drives ToolChip (rendered inside
// ToolCallRow) and asserts the rendered target text length.
// Run: npx vitest run src/toolTargetTruncate.test.tsx
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { ToolCallRow } from './components'
import type { ToolCall } from './store'

const longToken = 'a'.repeat(80)

// The target text renders in the span with className "text-zinc-500" inside the
// chip. Grab it by content.
function targetText(node: HTMLElement | null): string | null {
  const span = node?.querySelector('span.text-zinc-500')
  return span?.textContent ?? null
}

describe('ToolChip truncates tool target within 48 chars (#924)', () => {
  it('single long token renders at most 48 chars total (head + ellipsis)', () => {
    const tc: ToolCall = {
      id: 'c1',
      name: 'bash',
      args: { command: longToken },
      result: { ok: true },
    }
    const { container } = render(<ToolCallRow tc={tc} />)
    const el = targetText(container)
    expect(el).not.toBeNull()
    // The target text is the rendered head + ellipsis, within budget.
    expect(el!.length).toBeLessThanOrEqual(48)
    // The body is a prefix of the original token (nothing invented), minus the
    // ellipsis.
    expect(el!.endsWith('…')).toBe(true)
    expect(longToken.startsWith(el!.slice(0, -1))).toBe(true)
  })

  it('multi-word target still cuts at the last space before 48', () => {
    const multi = Array.from({ length: 40 }, (_, i) => `word${i + 1}`).join(' ')
    const tc: ToolCall = {
      id: 'c1',
      name: 'bash',
      args: { command: multi },
      result: { ok: true },
    }
    const { container } = render(<ToolCallRow tc={tc} />)
    const el = targetText(container)
    expect(el!.length).toBeLessThanOrEqual(48)
    expect(el!.endsWith('…')).toBe(true)
    const body = el!.slice(0, -1)
    expect(multi.startsWith(body)).toBe(true)
    // Cut at a word boundary: no trailing partial word.
    expect(body.endsWith(' ')).toBe(false)
  })

  it('short target passes through unchanged', () => {
    const short = 'echo hi'
    const tc: ToolCall = {
      id: 'c1',
      name: 'bash',
      args: { command: short },
      result: { ok: true },
    }
    const { container } = render(<ToolCallRow tc={tc} />)
    expect(targetText(container)).toBe(short)
  })
})
