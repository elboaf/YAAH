/**
 * Issue #1027 (CodeRabbit round 2): under prefers-reduced-motion the
 * marquee mirror is hidden and the native select label renders — it must
 * keep the tier colors (green = known, grey = blind), not fall back to
 * the rail's neutral grey.
 *
 * jsdom applies no media queries, so the pin is structural: the CSS text
 * (read with node:fs — vitest runs in node regardless of the repo's
 * browser tsconfig) must contain the tier-preserving rules inside the
 * reduced-motion block, and the component must set exactly the classes
 * those rules key on.
 */
// eslint-disable-next-line @typescript-eslint/ban-ts-comment
// @ts-nocheck — node globals exist at runtime; the browser tsconfig has no @types/node.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8')
const component = readFileSync(resolve(process.cwd(), 'src/components.tsx'), 'utf8')

describe('reduced-motion tier colors (#1027)', () => {
  const start = css.indexOf('@media (prefers-reduced-motion: reduce)')
  const end = css.indexOf('/* ---- LAN thin client')
  const block = css.slice(start, end)

  it('the reduced-motion block exists and is the composer one', () => {
    expect(start).toBeGreaterThan(-1)
    expect(block).toContain('.imp-marquee--scroll')
  })

  it('preserves the known-tier green inside the media query', () => {
    expect(block).toContain('.imp-picker > select.text-green-400')
    expect(block).toContain('#4ade80')
  })

  it('preserves a readable blind-tier color inside the media query', () => {
    // The component marks blind picks with text-zinc-500; the rail's
    // reduced-motion reset would flatten it to the neutral #71717a —
    // the block must lift it back to a visible grey.
    expect(block).toContain('.imp-picker > select.text-zinc-500')
  })

  it('the component marks tiers with exactly these classes', () => {
    // Known pick -> text-green-400 / imp-marquee--known.
    expect(component).toContain("'text-green-400'")
    expect(component).toContain("'imp-marquee--known'")
    // Blind pick -> text-zinc-500 / imp-marquee--blind.
    expect(component).toContain("'text-zinc-500'")
    expect(component).toContain("'imp-marquee--blind'")
    // And the marquee's own known color matches the select's.
    expect(css).toContain('.imp-marquee--known { color: #4ade80; }')
  })
})
