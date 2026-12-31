// Watch-notice chip tests (#1334): a run-end watch notice lands in the
// transcript as a labeled watch chip - the target named and the end state
// shown in the chip line, the notice body visible. Same labeled-row family
// as the #1333 peer note; ordinary user messages render as normal bubbles.
// Run: npx vitest run src/watchNoticeChip.test.tsx
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MessageView } from './components'

afterEach(() => {
  cleanup()
})

describe('watch notice chip (#1334)', () => {
  const notice = {
    id: 'wn1',
    role: 'user' as const,
    content:
      "Watch: chat 'release-cut' finished (done) - Cut rc.12, all checks green.",
    meta: {
      watch_notice: { target_conv_id: 7, target_name: 'release-cut', end_state: 'done' },
    },
  }

  it('renders a labeled chip naming the target and state, body visible', () => {
    const { container } = render(<MessageView msg={notice} />)
    // "Watch" appears twice (the chip line + the body); getAllByText.
    expect(screen.getAllByText(/Watch/).length).toBeGreaterThan(0)
    // The target and the end state are named in the chip line; the
    // notice body is short by contract - shown, not collapsed.
    expect(container.textContent).toContain('release-cut')
    expect(container.textContent).toContain('done')
    expect(container.textContent).toContain('Cut rc.12, all checks green.')
    expect(container.querySelector('[data-watch-notice-chip]')).toBeTruthy()
  })

  it('falls back to neutral labels when the identity fields are missing', () => {
    const anon = {
      ...notice,
      id: 'wn2',
      meta: { watch_notice: { target_conv_id: null, target_name: '', end_state: '' } },
    }
    const { container } = render(<MessageView msg={anon} />)
    expect(container.textContent).toContain('another chat')
  })

  it('an ordinary user message renders as a bubble, no watch chip', () => {
    const typed = { id: 'wn3', role: 'user' as const, content: 'hello there' }
    const { container } = render(<MessageView msg={typed} />)
    expect(screen.queryByText(/Watch/)).toBeNull()
    expect(container.textContent).toContain('hello there')
  })
})