// Phone pass (V2 pill composer + V3/V4 collapsible goal band, 2026-12-13).
// Pins the band variant's contract and the small-screen gate hooks. The
// visual layout itself is verified by the headless-Chrome DOM sheets
// (mockups/phone-compact/), not here — jsdom has no layout engine, so this
// file pins the STRUCTURE the CSS keys on, and the behavior (toggle,
// aria-expanded, meter) that no screenshot can show.
//
// Run: npx vitest run src/phonePass.test.tsx
// eslint-disable-next-line @typescript-eslint/ban-ts-comment
// @ts-nocheck — node globals exist at runtime; the browser tsconfig has no @types/node.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { resolve } from 'node:path'
import { cleanup, render, screen } from '@testing-library/react'
import { GoalOverlay } from './components'

afterEach(() => cleanup())

describe('goal band variant (phone pass V3/V4)', () => {
  const todos = [
    { content: 'bump version', status: 'completed' as const, priority: 'high' as const },
    { content: 'run tests', status: 'in_progress' as const, priority: 'high' as const },
    { content: 'cut rc', status: 'pending' as const, priority: 'low' as const },
  ]

  it('renders as a band, not a floating overlay', () => {
    const { container } = render(
      <GoalOverlay objective="ship it" iteration={1} todos={todos} variant="band" onToggle={() => {}} />,
    )
    const card = container.querySelector('.goals-card')
    expect(card?.classList.contains('goals-band')).toBe(true)
    // The floating-overlay classes must NOT be present on the band.
    expect(card?.className).not.toContain('fixed')
  })

  it('the header is the toggle, collapsed by default', () => {
    const onToggle = vi.fn()
    const { container } = render(
      <GoalOverlay objective="ship it" iteration={1} todos={todos} variant="band" onToggle={onToggle} />,
    )
    const head = container.querySelector('.goals-band-head') as HTMLButtonElement
    expect(head).toBeTruthy()
    expect(head.getAttribute('aria-expanded')).toBe('false')
    expect(head.getAttribute('aria-label')).toBe('Expand goal checklist')
    head.click()
    expect(onToggle).toHaveBeenCalledTimes(1)
  })

  it('open state flips aria-expanded and the label', () => {
    const { container } = render(
      <GoalOverlay
        objective="ship it"
        iteration={1}
        todos={todos}
        variant="band"
        open
        onToggle={() => {}}
      />,
    )
    const head = container.querySelector('.goals-band-head') as HTMLButtonElement
    expect(head.getAttribute('aria-expanded')).toBe('true')
    expect(head.getAttribute('aria-label')).toBe('Collapse goal checklist')
    expect(container.querySelector('.goals-band--open')).toBeTruthy()
  })

  it('the band head reports the tally and the meter fill matches it', () => {
    const { container } = render(
      <GoalOverlay objective="ship it" iteration={1} todos={todos} variant="band" onToggle={() => {}} />,
    )
    // Collapsed band still reports the count (the whole point of V3: the
    // transcript stays visible, progress reads from the band).
    expect(screen.getByText(/1\/3 done/)).toBeTruthy()
    // The meter fill width equals the done share (1/3 ≈ 33.33%).
    const fill = container.querySelector('.goals-meter-fill') as HTMLElement
    expect(fill).toBeTruthy()
    expect(parseFloat(fill.style.width)).toBeCloseTo(33.33, 1)
  })

  it('the expanded sheet carries the objective and every todo', () => {
    const { container } = render(
      <GoalOverlay
        objective="ship the phone pass"
        iteration={1}
        todos={todos}
        variant="band"
        open
        onToggle={() => {}}
      />,
    )
    const sheet = container.querySelector('.goals-band-sheet')
    expect(sheet).toBeTruthy()
    expect(sheet?.textContent).toContain('ship the phone pass')
    expect(sheet?.textContent).toContain('bump version')
    expect(sheet?.textContent).toContain('run tests')
    expect(sheet?.textContent).toContain('cut rc')
  })

  it('the band has no dismiss button — the toggle replaces dismissal', () => {
    const { container } = render(
      <GoalOverlay objective="ship it" iteration={1} todos={todos} variant="band" onToggle={() => {}} />,
    )
    // The overlay variant carries a dismiss ×; the band must not (V3/V4:
    // one control, two states — expand/collapse, not dismiss).
    expect(container.querySelector('button[aria-label="Dismiss goal checklist"]')).toBeNull()
  })
})

describe('composer phone-gate hooks (phone pass V2)', () => {
  it('the scope rail carries the imp-rail-row hook the pill CSS re-flows', async () => {
    // Read the source directly: the rail's opening tag must carry both the
    // stable class and the data hook, or the small-screen gate cannot find
    // it to re-flow it below the card. (Same pinning approach as
    // reducedMotionTier.test.tsx — the component file is the contract.)
    const { readFileSync } = await import('node:fs')
    const src = readFileSync(resolve(process.cwd(), 'src/components.tsx'), 'utf8')
    expect(src).toMatch(/<div className="imp-scope-rail imp-rail-row" data-scope-rail>/)
    // The rail actions wrapper carries the hook the send-dock CSS targets.
    expect(src).toContain('imp-rail-actions')
  })

  it('the composer zone carries the imp-composer-zone hook', async () => {
    const { readFileSync } = await import('node:fs')
    const src = readFileSync(resolve(process.cwd(), 'src/components.tsx'), 'utf8')
    expect(src).toContain('imp-composer-zone')
  })

  it('the editor wrapper carries the imp-ph hook the placeholder clamp keys on', async () => {
    const { readFileSync } = await import('node:fs')
    const src = readFileSync(resolve(process.cwd(), 'src/components.tsx'), 'utf8')
    expect(src).toContain('className="imp-ph"')
  })

  it('the placeholder ships as a styleable span, not a bare string', async () => {
    const { readFileSync } = await import('node:fs')
    const src = readFileSync(resolve(process.cwd(), 'src/composer/ComposerEditor.tsx'), 'utf8')
    // The theme's placeholder entry must render a span so the phone gate
    // can clamp it to one line. A bare string has no element to style.
    expect(src).toMatch(/placeholder:.*<span className="composer-placeholder">/)
  })
})