// Handoff-brief receipt chip tests (#1366 review): the receipt row is a
// SYSTEM row (role 'system', content 'wrote handoff brief', tagged
// meta.handoff_brief). The chip check must ride ABOVE the system-row
// branch - otherwise the receipt renders through the failure-marker path
// (a red machine line) instead of the labeled chip.
// Run: npx vitest run src/handoffBriefChip.test.tsx
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MessageView } from './components'

afterEach(() => {
  cleanup()
})

describe('handoff brief receipt chip (#1366)', () => {
  const receipt = {
    id: 'hb1',
    role: 'system' as const,
    content: 'wrote handoff brief',
    meta: { handoff_brief: { conversation_id: 7, goal: 'Ship the handoff brief.' } },
  }

  it('a system-role receipt renders the chip, not the failure line', () => {
    const { container } = render(<MessageView msg={receipt} />)
    expect(container.querySelector('[data-handoff-brief-chip]')).toBeTruthy()
    expect(screen.getByText(/Handoff brief/)).toBeTruthy()
    expect(container.textContent).toContain('Ship the handoff brief.')
    // the red failure-marker line of the system branch is NOT rendered
    expect(container.querySelector('.text-red-400\\/90')).toBeNull()
  })

  it('an ordinary system row still takes the system branch', () => {
    const sys = {
      id: 'hb2',
      role: 'system' as const,
      content: 'turn stopped: cancellation requested',
    }
    const { container } = render(<MessageView msg={sys} />)
    expect(container.querySelector('[data-handoff-brief-chip]')).toBeNull()
    expect(container.textContent).toContain('turn stopped')
  })
})
