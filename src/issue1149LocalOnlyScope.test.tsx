/**
 * #1149 local-only scope: the ramp (and every rule it rides on) applies to
 * the LOCAL agent chat only. The RemoteTranscriptDialog reuses MessageView,
 * so every ramp rule must have an explicit cancel under the remote panel's
 * `.remote-transcript-panel` marker class - the spec guard "verify no
 * unintended family change there" is enforced at the source level (same
 * approach as issue1149HumanistRamp.test.tsx: jsdom applies no cascade).
 *
 * Run: npx vitest run src/issue1149LocalOnlyScope.test.tsx
 */
// eslint-disable-next-line @typescript-eslint/ban-ts-comment
// @ts-nocheck — node globals exist at runtime; the browser tsconfig has no @types/node.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8')
const components = readFileSync(resolve(process.cwd(), 'src/components.tsx'), 'utf8')

const CANCEL_START = '/* Local-only scope (#1149 spec guard)'
const CANCEL_END = '.remote-transcript-panel .mv-card em.say-line { color: revert; }'

function cancelBlock(): string {
  const start = css.indexOf(CANCEL_START)
  expect(start, 'the local-only cancel block must exist in src/index.css').toBeGreaterThan(-1)
  const end = css.indexOf(CANCEL_END, start)
  expect(end, 'the cancel block marker end must exist').toBeGreaterThan(start)
  // + len: the block ends AT the marker's close, so the marker itself stays
  // inside the slice and the marker-existence assertions below can match.
  return css.slice(start, end + CANCEL_END.length)
}

describe('#1149: ramp is local-only', () => {
  it('the remote transcript panel carries the cancel marker class', () => {
    // The dialog's DialogShell panel is the scope boundary for every cancel.
    expect(components).toMatch(/panelClassName="remote-transcript-panel /)
  })

  it('every ramp rule that can reach the remote viewer has a cancel', () => {
    const block = cancelBlock()
    // Each selector shape the ramp uses inside .mv-card .agent-md must be
    // neutralized under .remote-transcript-panel: the family pin, the prose
    // metrics, the heading ramp, the list markers/bullets, blockquote, hr,
    // the space-y-1 neutralization, and the bare em rules.
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.agent-md,[\s\S]*font-family: ui-sans-serif, system-ui, sans-serif;/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.agent-md p\s*\{[^}]*font-size: revert/ )
    expect(block).toMatch(/h1, .remote-transcript-panel[^{]*h6\s*\{[^}]*font-size: revert/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.agent-md ul\s*\{\s*list-style: revert;/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.agent-md ol\s*\{\s*list-style-type: revert;/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.agent-md ul > li::before\s*\{\s*content: revert;/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.agent-md blockquote\s*\{[^}]*border-left: revert/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.agent-md blockquote p\s*\{\s*color: revert/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.agent-md hr\s*\{[^}]*margin: revert/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card \.space-y-1\s*\{[^}]*row-gap: revert !important/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card em\s*\{\s*color: revert/)
    expect(block).toMatch(/\.remote-transcript-panel \.mv-card em\.say-line\s*\{\s*color: revert/)
  })

  it('the cancel block sits AFTER the ramp it cancels (source order decides ties)', () => {
    const rampStart = css.indexOf('#1149 transcript type ramp')
    const cancelStart = css.indexOf(CANCEL_START)
    expect(rampStart).toBeGreaterThan(-1)
    expect(cancelStart).toBeGreaterThan(rampStart)
  })

  it('the remote dialog renders MessageView through a panel scoped by the marker', () => {
    // The render path the bot flagged: RemoteTranscriptDialog -> MessageView.
    const dialog = components.slice(components.indexOf('export function RemoteTranscriptDialog'))
    const dialogBody = dialog.slice(0, dialog.indexOf('\n\}\n'))
    expect(dialogBody).toContain('remote-transcript-panel')
    expect(dialogBody).toContain('<MessageView')
  })
})
