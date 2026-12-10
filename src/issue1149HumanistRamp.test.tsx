/**
 * #1149 transcript type ramp v2 ("humanist"): the agent card's markdown
 * roles gain the full ramp (headings, lists, blockquote, hr) and the body
 * family changes to bundled Source Sans 3. jsdom applies no cascade, so -
 * like the lanResponsivePass and reducedMotionTier tests - the ramp is
 * pinned at the source level:
 *
 *  1. the six @font-face blocks exist (400/600 normal + 400 italic, latin
 *     and latin-ext) and reference bundled woff2 files that are on disk;
 *  2. body prose (p, li) uses Source Sans 3 with the system fallback;
 *  3. headings h1-h4 carry the ramp sizes (h1 20px, h2 17px, h3 15.5px,
 *     h4 12.5px caps overline);
 *  4. the say-line guard exists: em.say-line keeps the dim zinc-500 ink
 *     against the bare .mv-card em rule;
 *  5. the markdown wrapper's space-y-1 utility is neutralized inside the
 *     card so the ramp's block rhythm wins.
 */
// eslint-disable-next-line @typescript-eslint/ban-ts-comment
// @ts-nocheck — node globals exist at runtime; the browser tsconfig has no @types/node.
import { existsSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8')

/** The ramp lives between the #1149 marker comment and the code-chip rule. */
function rampBlock(): string {
  const start = css.indexOf('#1149 transcript type ramp')
  expect(start, 'the #1149 ramp marker comment must exist').toBeGreaterThan(-1)
  const end = css.indexOf('.mv-card code', start)
  expect(end, 'the ramp block must end at the code-chip rule').toBeGreaterThan(start)
  return css.slice(start, end)
}

describe('#1149: humanist ramp v2', () => {
  it('bundles Source Sans 3 (400/600 normal + 400 italic, latin + latin-ext) as woff2', () => {
    const block = rampBlock()
    const faces = block.match(/@font-face\s*\{[^}]*\}/g) ?? []
    expect(faces).toHaveLength(6)
    const srcs = [...block.matchAll(/src:\s*url\("([^"]+)"\)/g)].map((m) => m[1])
    expect(srcs).toHaveLength(6)
    for (const rel of srcs) {
      expect(rel).toMatch(/\.woff2$/)
      expect(existsSync(resolve(process.cwd(), 'src', rel.replace(/^\.\//, '')))).toBe(true)
    }
    // No Google Fonts link anywhere: the desktop app renders offline.
    const indexHtml = readFileSync(resolve(process.cwd(), 'index.html'), 'utf8')
    expect(indexHtml).not.toMatch(/fonts\.googleapis|fonts\.gstatic/)
  })

  it('sets body prose (p, li) in Source Sans 3 with the system fallback', () => {
    const block = rampBlock()
    // Scoped to .agent-md (AgentMarkdown's wrapper), pinned on the wrapper
    // itself: the card also carries non-markdown paragraphs (ledger rows
    // p.lg-val--mono, say-line, the remote viewer's MessageView reuse) that
    // must stay out of the ramp.
    expect(block).toMatch(
      /\.mv-card \.agent-md\s*\{\s*font-family:\s*"Source Sans 3",\s*ui-sans-serif,\s*system-ui,\s*sans-serif;/,
    )
    // Body metrics: 15.5px / 1.6 with the humanist letter-spacing.
    expect(block).toMatch(/\.mv-card \.agent-md p\s*\{[^}]*font-size:\s*15\.5px/)
    expect(block).toMatch(/\.mv-card \.agent-md p\s*\{[^}]*line-height:\s*1\.6/)
    expect(block).toMatch(/\.mv-card \.agent-md p\s*\{[^}]*letter-spacing:\s*0\.004em/)
  })

  it('gives headings the ramp hierarchy (system sans stays)', () => {
    const block = rampBlock()
    expect(block).toMatch(/\.mv-card \.agent-md h1\s*\{\s*font-size:\s*20px/)
    expect(block).toMatch(/\.mv-card \.agent-md h2\s*\{\s*font-size:\s*17px/)
    expect(block).toMatch(/\.mv-card \.agent-md h3\s*\{\s*font-size:\s*15\.5px/)
    // h4 is the caps overline.
    expect(block).toMatch(/\.mv-card \.agent-md h4\s*\{[^}]*text-transform:\s*uppercase/)
    expect(block).toMatch(/\.mv-card \.agent-md h4\s*\{[^}]*letter-spacing:\s*0\.05em/)
    // Spec: headings keep the system stack. The wrapper rule gives every
    // .agent-md descendant Source Sans, so a heading must EXPLICITLY set the
    // system stack - otherwise a heading nested inside a list item inherits
    // Source Sans from its li parent.
    const headingRule = block.match(
      /\.mv-card \.agent-md h1,\s*[^{]*h6\s*\{[^}]*font-family:\s*ui-sans-serif,\s*system-ui,\s*sans-serif;/,
    )
    expect(headingRule, 'the shared heading rule must set the system font stack explicitly').not.toBeNull()
    // And no heading rule may ever name Source Sans.
    const headingRules = block.match(/\.mv-card \.agent-md h[1-6][^{]*\{[^}]*\}/g) ?? []
    expect(headingRules.length).toBeGreaterThan(0)
    for (const rule of headingRules) {
      expect(rule).not.toMatch(/Source Sans/)
    }
  })

  it('renders square bullets and restores ordered-list markers', () => {
    const block = rampBlock()
    // Square bullets: the 5px marker must carry NO border-radius (a 50%
    // radius renders a circle; #1149 requires squares).
    const bullet = block.match(/\.mv-card \.agent-md ul > li::before\s*\{[^}]*\}/)
    expect(bullet, 'the bullet rule must exist').not.toBeNull()
    expect(bullet![0]).not.toMatch(/border-radius/)
    expect(bullet![0]).toMatch(/width:\s*5px/)
    expect(bullet![0]).toMatch(/height:\s*5px/)
    expect(bullet![0]).toMatch(/background:\s*#8a8a8a/)
    // Ordered lists: preflight's list-style: none must be undone, or the
    // numerals never render.
    expect(block).toMatch(/\.mv-card \.agent-md ol\s*\{\s*list-style-type:\s*decimal;/)
    // Blockquote paragraphs keep the muted ink (the ramp's p color would
    // otherwise beat the blockquote's).
    expect(block).toMatch(/\.mv-card \.agent-md blockquote p\s*\{\s*color:\s*#a8a8a8/)
  })

  it('guards the say briefing line against the bare em rule', () => {
    const block = rampBlock()
    expect(block).toMatch(/\.mv-card em\s*\{\s*color:\s*#a8a8a8/)
    expect(block).toMatch(/\.mv-card em\.say-line\s*\{\s*color:\s*#8a8a8a/)
  })

  it('neutralizes the markdown wrapper spacing utility inside the card', () => {
    const block = rampBlock()
    expect(block).toMatch(/\.mv-card \.space-y-1\s*\{[^}]*row-gap:\s*0/)
  })

  it('ships the OFL license next to the font files', () => {
    expect(
      existsSync(resolve(process.cwd(), 'src/assets/fonts/OFL.txt')),
    ).toBe(true)
  })
})
