import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MessageView } from './components'
import type { ChatMessage } from './store'

afterEach(() => cleanup())

describe('compaction system row (#1213)', () => {
  it('renders a compaction system row as a plain fold marker', () => {
    const msg: ChatMessage = {
      id: 'compaction-1',
      role: 'system',
      content: JSON.stringify({
        compaction: {
          phase: 'mid_turn',
          prompt_tokens: 120000,
          watermark: 42,
        },
      }),
    }
    render(<MessageView msg={msg} />)
    expect(screen.getByText(/context folded/)).toBeTruthy()
    // #1217: the count is the measured pre-fold request size, not the
    // folded-token count - the wording must not overstate the fold.
    expect(screen.getByText(/120k tokens before fold/)).toBeTruthy()
    expect(screen.getByText(/mid_turn/)).toBeTruthy()
    // Not raw JSON.
    expect(screen.queryByText(/prompt_tokens/)).toBeNull()
  })

  it('renders a minimal compaction row without the detail bits', () => {
    const msg: ChatMessage = {
      id: 'compaction-2',
      role: 'system',
      content: JSON.stringify({ compaction: { phase: 'reactive' } }),
    }
    render(<MessageView msg={msg} />)
    expect(screen.getByText(/context folded: reactive/)).toBeTruthy()
  })

  it('note rows still render (no compaction-key collision)', () => {
    const msg: ChatMessage = {
      id: 'note-1',
      role: 'system',
      content: JSON.stringify({ note: 'the turn continued' }),
    }
    render(<MessageView msg={msg} />)
    expect(screen.getByText(/the turn continued/)).toBeTruthy()
    expect(screen.queryByText(/context folded/)).toBeNull()
  })
})
