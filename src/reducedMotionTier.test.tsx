/**
 * Issue #1027 (CodeRabbit round 2, corrections in rounds 3-4): under
 * prefers-reduced-motion the marquee mirror is hidden and the native
 * select label renders — it must keep the tier colors (green = known,
 * grey = blind), not fall back to the rail's neutral grey.
 *
 * Three layers of proof (jsdom applies no media queries and computes no
 * cascade, so each layer pins one link of the chain):
 *  1. block identity — the tier rules must live INSIDE the composer's
 *     reduced-motion block specifically, keyed by the marquee-hiding rule
 *     that identifies that block (an earlier reduced-motion block exists;
 *     slicing at the FIRST match would extract rules from the wrong block
 *     — round-4 review);
 *  2. cascade — within that block, every color rule on a tier-classed
 *     select must OUTSPECIFICITY the idle reset
 *     `.imp-scope-rail select:not(:hover):not(:focus-visible):not(:disabled)`
 *     (0,4,1). Specificity is computed from the selectors with the same
 *     arithmetic a browser uses (:not(...) counts its argument), after
 *     stripping comments so no comment text can ride into a selector;
 *  3. markup — the component must render the picker as
 *     `.imp-scope-rail ... .imp-picker > select` with exactly the tier
 *     classes those rules key on, so the selectors above actually match
 *     the rendered DOM.
 */
// eslint-disable-next-line @typescript-eslint/ban-ts-comment
// @ts-nocheck — node globals exist at runtime; the browser tsconfig has no @types/node.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8')
const component = readFileSync(resolve(process.cwd(), 'src/components.tsx'), 'utf8')

/** Strip CSS comments: a selector extracted across a comment boundary
 *  (or a comment body containing selector-like text) would compute the
 *  wrong specificity — round-3 review: the extraction included the
 *  preceding comment, so a stripped-`:not()` selector could still pass. */
function stripComments(text: string): string {
  return text.replace(/\/\*[\s\S]*?\*\//g, '')
}

/** Specificity tuple [a,b,c] for a CSS selector: :not(...) counts its
 *  argument; pseudo-elements and element selectors count as elements. */
function specificity(sel: string): [number, number, number] {
  let a = 0, b = 0, c = 0
  const re = /::[a-z-]+|[.#][\w-]+|\[[^\]]*\]|:[a-z-]+(?:\([^)]*\))?|[a-zA-Z][\w-]*/g
  for (let mm; (mm = re.exec(sel)); ) {
    const tok = mm[0]
    if (tok.startsWith('::')) c++
    else if (tok.startsWith('.') || tok.startsWith('[')) b++
    else if (tok.startsWith(':')) {
      if (tok.toLowerCase().startsWith(':not(')) {
        const [na, nb, nc] = specificity(tok.slice(5, -1))
        a += na; b += nb; c += nc
      } else b++
    } else c++ // bare element selector
  }
  return [a, b, c]
}

/** Balanced-brace extraction of one `{...}` block starting at `from`. */
function blockAt(text: string, from: number): { body: string; end: number } {
  const open = text.indexOf('{', from)
  let depth = 0
  for (let i = open; i < text.length; i++) {
    if (text[i] === '{') depth++
    else if (text[i] === '}') {
      depth--
      if (depth === 0) return { body: text.slice(open + 1, i), end: i }
    }
  }
  throw new Error(`unbalanced braces from offset ${from}`)
}

/** The composer's reduced-motion block: the one that hides the marquee
 *  overlay (`.imp-picker > .imp-marquee-wrap` + visibility) — the rule
 *  that identifies THIS block among the file's reduced-motion blocks
 *  (round-4 review: slicing at the first match could extract from the
 *  wrong block). */
function composerReducedMotionBlock(): string {
  const noComments = stripComments(css)
  const marker = '.imp-picker > .imp-marquee-wrap'
  let block: string | null = null
  const re = /@media \(prefers-reduced-motion: reduce\)/g
  for (let mm; (mm = re.exec(noComments)); ) {
    const { body } = blockAt(noComments, mm.index)
    if (body.includes(marker)) {
      expect(block, 'exactly one reduced-motion block hides the marquee overlay').toBeNull()
      block = body
    }
  }
  expect(block, 'the composer reduced-motion block exists').not.toBeNull()
  return block as string
}

describe('reduced-motion tier colors (#1027)', () => {
  const block = composerReducedMotionBlock()

  it('the block is the composer one — keyed by the marquee-overlay hide', () => {
    // The round-2 anchor rules must be inside THIS block, and the block
    // must be identified by the overlay rule, not by file position.
    expect(block).toContain('.imp-marquee--scroll')
    expect(block).toContain('.imp-marquee-wrap')
    expect(block).toContain('visibility: hidden')
  })

  it('the tier rules live in the composer block, not just anywhere in the file', () => {
    // Round-4 review: moving both tier rules OUT of the composer media
    // query must fail — the extraction reads only the identified block.
    expect(block).toContain('.imp-picker > select.text-green-400')
    expect(block).toContain('.imp-picker > select.text-zinc-500')
    expect(block).toContain('#4ade80')
  })

  it('the tier rules OUTSPECIFICITY the idle reset — the cascade winner is the tier color (round 3)', () => {
    // The reset the review flagged: `.imp-scope-rail
    // select:not(:hover):not(:focus-visible):not(:disabled)` — (0,4,1).
    const reset = specificity('.imp-scope-rail select:not(:hover):not(:focus-visible):not(:disabled)')
    expect(reset).toEqual([0, 4, 1])
    // Sanity-check the tokenizer on shapes with known specificity.
    expect(specificity('select')).toEqual([0, 0, 1])
    expect(specificity('.imp-picker > select.text-green-400')).toEqual([0, 2, 1])
    expect(specificity('.imp-picker > select.text-green-400:not(:hover):not(:focus-visible):not(:disabled)'))
      .toEqual([0, 5, 1])
    // The stripper really strips: comment text must not survive into the
    // block the assertions read (the round-3 review's exact gap).
    expect(stripComments('/* .imp-picker > select.text-green-400 { color: #4ade80; } */ .a {}')).not.toContain('imp-picker')
    const gt = (a: [number, number, number], b: [number, number, number]): boolean =>
      a[0] !== b[0] ? a[0] > b[0] : a[1] !== b[1] ? a[1] > b[1] : a[2] > b[2]
    // Every color rule on a tier-classed select INSIDE THE COMPOSER BLOCK
    // must beat the reset — that is the rule that WINS the cascade for a
    // green/blind pick ("which rule wins", not "which rules exist"). The
    // selector group is anchored to a rule boundary so a comment fragment
    // can never ride into the specificity calculation.
    const colorRules = [...block.matchAll(/(?:^|[};])\s*([^{}]+?)\s*\{\s*color:\s*(#[0-9a-f]{3,8})[^}]*\}/gm)]
      .map((m) => ({ sel: m[1].trim(), color: m[2] }))
      .filter((r) => r.sel.includes('.text-green-400') || r.sel.includes('.text-zinc-500'))
    expect(colorRules.length).toBe(2)
    for (const r of colorRules) {
      expect(gt(specificity(r.sel), reset), `${r.sel} must outrank the idle reset`).toBe(true)
    }
    // And the winners are the right colors: green for known, grey for blind.
    const green = colorRules.find((r) => r.sel.includes('text-green-400'))
    const grey = colorRules.find((r) => r.sel.includes('text-zinc-500'))
    expect(green?.color).toBe('#4ade80')
    expect(grey?.color).toBe('#a1a1aa')
  })

  it('the rendered markup matches the selectors: rail > picker > select with the tier classes', () => {
    // The cascade proof above assumes the rules MATCH the DOM. Pin the
    // shape: the effort picker renders inside `.imp-scope-rail` as
    // `.imp-picker > select`, and the component marks tiers with exactly
    // the classes the rules key on. (Phone pass 2026-12-13: the rail row
    // carries an extra `imp-rail-row` class + `data-scope-rail` hook — the
    // V2 pill re-flows it below the card under the small-screen gate — so
    // the pin matches the rail's opening tag by its stable class list.)
    expect(component).toMatch(/<div className="imp-scope-rail[^"]*"/)
    expect(component).toContain('<span className="imp-picker" data-picker-wrap="effort">')
    expect(component).toContain("'text-green-400'")
    expect(component).toContain("'imp-marquee--known'")
    expect(component).toContain("'text-zinc-500'")
    expect(component).toContain("'imp-marquee--blind'")
    // And the marquee's own known color matches the select's.
    expect(css).toContain('.imp-marquee--known { color: #4ade80; }')
  })
})