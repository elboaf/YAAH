// #1146: chat-surface emoji glyph swap. The ugly ❓/➡️ markers from stale
// vendored skill templates must never reach the screen as color-emoji
// bitmaps; known glyphs become text twins, unknown ones are stripped, and
// code stays byte-identical.

import { describe, expect, it } from 'vitest'
import { render } from '@testing-library/react'
import { swapChatEmoji } from './chatEmoji'
import { AgentMarkdown } from './markdown'

describe('swapChatEmoji', () => {
  it('translates the reported grill markers (❓ question, ➡️ reco)', () => {
    expect(swapChatEmoji('\u{2753} **Q6** - where the fix lands')).toBe(
      '? **Q6** - where the fix lands',
    )
    // ➡️ is arrow + FE0F; the twin map keys on the full sequence.
    expect(swapChatEmoji('\u{27A1}\u{FE0F} I recommend a branch')).toBe(
      '-> I recommend a branch',
    )
  })

  it('strips unknown emoji with a space repair', () => {
    // 🎉 is not in the twin map -> stripped; no double space, no tofu.
    expect(swapChatEmoji('done \u{1F389} ship it')).toBe('done ship it')
    expect(swapChatEmoji('ship it\u{2728}')).toBe('ship it')
    expect(swapChatEmoji('ok\u{FE0F}')).toBe('ok')
  })

  it('keeps code byte-identical', () => {
    const fenced = '```bash\nnpm test \u{2705}\n```'
    expect(swapChatEmoji(fenced)).toBe(fenced)
    const inline = 'run `ls \u{1F44D}` now'
    expect(swapChatEmoji(inline)).toBe('run `ls \u{1F44D}` now')
    // The space repair closes the gap a stripped twin leaves (same rule as
    // speech.ts stripEmoji: "text ?" -> "text?"); the indented line keeps
    // its bytes verbatim.
    const indented = 'text \u{2753}\n\n    indented \u{2753} line'
    expect(swapChatEmoji(indented)).toBe('text?\n\n    indented \u{2753} line')
  })

  it('leaves prose arrows and plain text untouched', () => {
    // U+2190-21FF (→, ⇒) is deliberate technical prose, not emoji.
    const arrows = 'A \u{2192} B, fix \u{21D2} green'
    expect(swapChatEmoji(arrows)).toBe(arrows)
    const plain = 'plain message, no glyphs'
    expect(swapChatEmoji(plain)).toBe(plain)
    expect(swapChatEmoji('')).toBe('')
  })

  it('survives a multi-question grill round', () => {
    const round = [
      '\u{2753} **Q6** - **Where the fix lands**: master or branch?',
      '',
      '\u{27A1}\u{FE0F} I recommend a branch and a PR.',
      '',
      '---',
      '',
      '\u{2753} **Q7** - **What the sanity-check compares**?',
      '',
      '\u{27A1}\u{FE0F} I recommend the loose rule.',
    ].join('\n')
    const out = swapChatEmoji(round)
    expect(out).not.toMatch(/\u{2753}|\u{27A9}|\u{FE0F}/u)
    expect(out).toContain('? **Q6**')
    expect(out).toContain('-> I recommend a branch and a PR.')
    expect(out).toContain('? **Q7**')
    expect(out).toContain('---')
  })
})

describe('AgentMarkdown emoji swap (#1146)', () => {
  it('renders a grill round with text twins, never color emoji', () => {
    render(
      <AgentMarkdown
        content={'\u{2753} **Q6** - where the fix lands\n\n\u{27A1}\u{FE0F} branch + PR'}
      />,
    )
    // Both twins live inside StreamText spans (remark-breaks joins the
    // two lines with a <br>, splitting the text nodes) - assert the whole
    // rendered text instead.
    expect(document.body.textContent).toContain('? ')
    expect(document.body.textContent).toContain('-> branch + PR')
    expect(document.body.textContent).not.toMatch(
      /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}]/u,
    )
  })

  it('keeps fenced code verbatim through the full render', () => {
    const { container } = render(
      <AgentMarkdown content={'```bash\necho \u{2705}\n```\n\ud83d\udd25 done'} />,
    )
    expect(container.textContent).toContain('echo \u{2705}')
    expect(container.textContent).toContain('! done')
  })
})