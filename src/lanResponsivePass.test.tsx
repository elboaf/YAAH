/**
 * #1009 (LAN thin client, reactive optimization pass): the phone-sized
 * screen sweep lives in src/index.css under max-width 1023.5px, with the
 * same desktop-untouched contract as the #988 drawer pass. jsdom applies
 * no media queries and computes no cascade, so - like the reduced-motion
 * tier test - each link of the chain is pinned at the source level:
 *
 *  1. every sweep rule lives INSIDE the #1009 media block;
 *  2. the block is gated at max-width 1023.5px (the drawer pass's gate);
 *  3. the TSX-side pieces exist: the toast stack's viewport-width cap,
 *     the goal card's dvh-aware max height, and the picker row's
 *     data-picker-row hook the wrap rule keys on;
 *  4. the viewport meta opts into the safe areas (viewport-fit=cover) -
 *     without it the insets resolve to 0 and the padding is a no-op.
 */
// eslint-disable-next-line @typescript-eslint/ban-ts-comment
// @ts-nocheck — node globals exist at runtime; the browser tsconfig has no @types/node.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8')
const component = readFileSync(resolve(process.cwd(), 'src/components.tsx'), 'utf8')

/** Slice out the #1009 block: from its marker comment to end of file
 *  (the block is last), then assert the gate. */
function sweepBlock(): string {
  const marker = css.indexOf('#1009')
  expect(marker, 'the #1009 sweep marker comment must exist').toBeGreaterThan(-1)
  return css.slice(marker)
}

const indexHtml = readFileSync(resolve(process.cwd(), 'index.html'), 'utf8')

describe('#1009: the phone sweep is gated and complete', () => {
  it('the sweep block is gated at the drawer pass breakpoint', () => {
    const block = sweepBlock()
    expect(block).toContain('@media (max-width: 1023.5px)')
  })

  it('safe-area insets pad the app root', () => {
    const block = sweepBlock()
    expect(block).toContain('env(safe-area-inset-top)')
    expect(block).toContain('env(safe-area-inset-bottom)')
    expect(block).toMatch(/#root\s*\{[^}]*env\(safe-area-inset-top\)/)
  })

  it('the viewport meta opts into the safe areas (viewport-fit=cover)', () => {
    // Without this, iOS resolves every env(safe-area-inset-*) to 0 and the
    // whole safe-area pass above is a no-op on notched phones.
    expect(indexHtml).toContain('viewport-fit=cover')
  })

  it('the toast stack keeps its bottom offset clear of the home indicator', () => {
    const block = sweepBlock()
    expect(block).toMatch(/calc\(1rem \+ env\(safe-area-inset-bottom\)\)/)
  })

  it('tap targets grow the round composer glyphs to the 44px floor', () => {
    const block = sweepBlock()
    expect(block).toMatch(/\.imp-send,\s*\.imp-stop-square\s*\{\s*width:\s*44px;\s*height:\s*44px;/)
  })

  it('the scope-picker row may wrap at narrow widths', () => {
    const block = sweepBlock()
    expect(block).toMatch(/\[data-picker-row\]\s*\{\s*flex-wrap: wrap;/)
    // ...and the component actually renders the hook the rule keys on.
    expect(component).toContain('data-picker-row')
  })

  it('the small-type bump covers the 10px and 11px classes', () => {
    const block = sweepBlock()
    expect(block).toMatch(/\.text-\\\[10px\\\],\s*\.text-\\\[11px\\\]\s*\{\s*font-size:\s*12px;/)
  })
})

describe('#1009: the TSX-side viewport fixes', () => {
  it('the toast stack caps its width to the viewport', () => {
    expect(component).toContain('max-w-[calc(100vw-2rem)]')
  })

  it('the floating goal card is dvh-aware (dynamic URL bar)', () => {
    expect(component).toContain('max-h-[min(calc(100vh-7rem),calc(100dvh-7rem))]')
    // The bare vh form is gone from the goal card.
    expect(component).not.toContain('max-h-[calc(100vh-7rem)]')
  })
})

/** #1077: the 360px pass over the header + transport strip + composer row
 *  (#1009 follow-up). The block is gated like every pass before it, and
 *  the one TSX-side hook (the connected badge's class) exists. */
describe('#1077: the 360px pass is gated and complete', () => {
  /** Slice out the #1077 block: from its marker comment to end of file
   *  (the block is last), then assert the gate. */
  function pass1077Block(): string {
    const marker = css.indexOf('---- LAN thin client (#1077)')
    expect(marker, 'the #1077 pass marker comment must exist').toBeGreaterThan(-1)
    return css.slice(marker)
  }

  it('the pass block is gated at the drawer pass breakpoint', () => {
    expect(pass1077Block()).toContain('@media (max-width: 1023.5px)')
  })

  it('the header: the connected badge caps to the viewport and ellipsizes', () => {
    const block = pass1077Block()
    expect(block).toMatch(/\.yaah-connected-badge\s*\{[^}]*max-width:\s*calc\(100vw/)
    // ...and the component actually renders the hook the rule keys on.
    const gate = readFileSync(resolve(process.cwd(), 'src/lanPairGate.tsx'), 'utf8')
    expect(gate).toContain('yaah-connected-badge')
  })

  it('the transport strip: the rows reach the 44px tap-target floor', () => {
    const block = pass1077Block()
    expect(block).toMatch(/\.sw-strip-row\s*\{\s*height:\s*44px;/)
  })

  it('the composer row: the picker caps tighten for a 360px card', () => {
    const block = pass1077Block()
    expect(block).toMatch(/\.imp-scope-rail select\s*\{\s*max-width:\s*7rem;/)
    expect(block).toMatch(/\[data-picker-row\] select\s*\{\s*max-width:\s*8rem;/)
    expect(block).toMatch(/\.imp-composer-meta__right \.min-w-0\s*\{\s*max-width:\s*6rem;/)
  })
})
