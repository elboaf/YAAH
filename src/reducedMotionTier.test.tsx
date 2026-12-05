/**
 * Issue #1027 (CodeRabbit round 2, round 3 correction): under
 * prefers-reduced-motion the marquee mirror is hidden and the native
 * select label renders — it must keep the tier colors (green = known,
 * grey = blind), not fall back to the rail's neutral grey.
 *
 * Two layers of proof:
 *  1. structural — the CSS text (read with node:fs; vitest runs in node
 *     regardless of the repo's browser tsconfig) must contain the
 *     tier-preserving rules inside the reduced-motion block, and the
 *     component must set exactly the classes those rules key on;
 *  2. cascade — the rules must OUTSPECIFICITY the idle reset
 *     `.imp-scope-rail select:not(:hover):not(:focus-visible):not(:disabled)`
 *     (0,4,1) that the round-3 review flagged: a (0,2,1) rule loses the
 *     cascade and a known level renders grey when the picker is idle.
 *     jsdom computes no cascade, so the specificity is computed here from
 *     the selectors themselves (a class or pseudo-class adds 0-1-0, an
 *     element adds 0-0-1) — the same arithmetic a browser does.
 */
// eslint-disable-next-line @typescript-eslint/ban-ts-comment
// @ts-nocheck — node globals exist at runtime; the browser tsconfig has no @types/node.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8')
const component = readFileSync(resolve(process.cwd(), 'src/components.tsx'), 'utf8')

/** Specificity tuple [a,b,c] for a CSS selector: :not(...) counts its
 *  argument; pseudo-elements count as elements; element selectors too. */
function specificity(sel: string): [number, number, number] {
  let a = 0, b = 0, c = 0
  const re = /::[a-z-]+|[.#][\w-]+|\[[^\]]*\]|:[a-z-]+(?:\([^)]*\))?|[a-zA-Z][\w-]*/g
  for (let mm; (mm = re.exec(sel)); ) {
    const tok = mm[0]
    if (tok.startsWith('::')) c++
    else if (tok.startsWith('.') || tok.startsWith('[')) b++
    else if (tok.startsWith(':')) {
      // A pseudo-function: add the specificity of its argument.
      if (tok.toLowerCase().startsWith(':not(')) {
        const [na, nb, nc] = specificity(tok.slice(5, -1))
        a += na; b += nb; c += nc
      } else b++
    } else c++ // bare element selector
  }
  return [a, b, c]
}

/** Strip CSS comments: a selector extracted across a comment boundary
 *  (or a comment body containing selector-like text) would compute the
 *  wrong specificity — round-3 review: the extraction included the
 *  preceding comment, so a stripped-`:not()` selector could still pass. */
function stripComments(text: string): string {
  return text.replace(/\/\*[\s\S]*?\*\//g, '')
}

describe('reduced-motion tier colors (#1027)', () => {
  const start = css.indexOf('@media (prefers-reduced-motion: reduce)')
  const end = css.indexOf('/* ---- LAN thin client')
  const block = css.slice(start, end)
  const blockNoComments = stripComments(block)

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
    const gt = (a: [number, number, number], b: [number, number, number]): boolean =>
      a[0] !== b[0] ? a[0] > b[0] : a[1] !== b[1] ? a[1] > b[1] : a[2] > b[2]
    // The stripper really strips: comment text must not survive into the
    // block the assertions read (the round-3 review's exact gap).
    expect(stripComments('/* .imp-picker > select.text-green-400 { color: #4ade80; } */ .a {}')).not.toContain('imp-picker')
    // Every rule inside the reduced-motion block that sets `color` on a
    // tier-classed select must beat the reset — that is the rule that
    // WINS the cascade for a green/blind pick, which is the actual
    // computed-color question ("which rule wins", not "which rules exist").
    // Comments are stripped FIRST: a comment body must never contribute a
    // selector or a color, and a selector spanning a comment boundary must
    // not compute its specificity from comment text (round-3 review gap).
    // The selector group is anchored to the last `}` or `{` so a leading
    // comment fragment can never ride into the specificity calculation.
    const colorRules = [...blockNoComments.matchAll(/(?:^|[};])\s*([^{}]+?)\s*\{\s*color:\s*(#[0-9a-f]{3,8})[^}]*\}/gm)]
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