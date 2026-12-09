// Issue #1111 items 1-2: the streamed-answer render path paid avoidable
// costs on EVERY frame.
// 1. AgentMarkdown ran stripSay twice per render (path-token probe + markdown
//    body) over the full stream-growing text.
// 2. ToolCallRow built its result body (JSON.stringify of the full result)
//    with an always-run IIFE even while collapsed, where the body is not
//    rendered at all.
// Run: npx vitest run src/renderCostGuards.test.tsx
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

vi.mock('./speech', async (importOriginal) => {
  const orig = await importOriginal<typeof import('./speech')>()
  return { ...orig, stripSay: vi.fn(orig.stripSay) }
})

import { stripSay } from './speech'
import { AgentMarkdown } from './markdown'
import { ToolCallRow } from './components'
import type { ToolCall } from './store'

const stripSayMock = vi.mocked(stripSay)

describe('#1111 item 1: AgentMarkdown strips say-markup once per render', () => {
  beforeEach(() => {
    stripSayMock.mockClear()
  })

  it('calls stripSay exactly once for one render of one message', () => {
    render(<AgentMarkdown content={'hello **world**'} />)
    expect(stripSayMock).toHaveBeenCalledTimes(1)
    expect(screen.getByText('hello')).toBeInTheDocument()
    expect(screen.getByText('world').closest('strong')).toBeInTheDocument()
  })

  it('says nothing about a <say> block reaching the markdown body', () => {
    render(<AgentMarkdown content={'Visible. <say>private briefing</say>'} />)
    expect(screen.queryByText(/private briefing/)).not.toBeInTheDocument()
    expect(stripSayMock).toHaveBeenCalledTimes(1)
  })
})

describe('#1111 item 2: a collapsed ToolCallRow never formats its result', () => {
  const bigResult = { output: 'x'.repeat(5000), exit_code: 0 }
  const tc = {
    id: 'c1',
    name: 'bash',
    args: { command: 'ls' },
    result: bigResult,
    startedAt: 1,
    finishedAt: 2,
    durationMs: 1000,
  } as unknown as ToolCall

  it('does not JSON.stringify the result while collapsed', () => {
    const spy = vi.spyOn(JSON, 'stringify')
    try {
      const { container } = render(<ToolCallRow tc={tc} />)
      // The summary line (tool name) still renders.
      expect(screen.getByText('bash')).toBeInTheDocument()
      // The body is not rendered AND not computed.
      expect(container.textContent).not.toContain('xxxxx')
      expect(spy).not.toHaveBeenCalledWith(bigResult, null, 2)
    } finally {
      spy.mockRestore()
    }
  })

  it('formats the result once the row is opened', () => {
    const spy = vi.spyOn(JSON, 'stringify')
    try {
      const { container } = render(<ToolCallRow tc={tc} />)
      fireEvent.click(container.querySelector('button')!)
      expect(screen.getByText(/exit_code/)).toBeInTheDocument()
      expect(spy).toHaveBeenCalledWith(bigResult, null, 2)
    } finally {
      spy.mockRestore()
    }
  })
})
