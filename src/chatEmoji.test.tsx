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

  it('strips unknown emoji', () => {
    // 🎉 is not in the twin map -> stripped. The interior-double collapse
    // closes the gap its removal leaves; a single authored space stays
    // (conservative, CR #1147 round 2).
    expect(swapChatEmoji('ship it\u{2728}')).toBe('ship it')
    expect(swapChatEmoji('ok\u{FE0F}')).toBe('ok')
    expect(swapChatEmoji('a \u{1F389} b')).toBe('a b')
  })

  it('keeps code byte-identical', () => {
    const fenced = '```bash\nnpm test \u{2705}\n```'
    expect(swapChatEmoji(fenced)).toBe(fenced)
    const inline = 'run `ls \u{1F44D}` now'
    expect(swapChatEmoji(inline)).toBe('run `ls \u{1F44D}` now')
    // The ❓ twin keeps the authored space ("text ?"); the indented code
    // line keeps its bytes verbatim - indent AND content, emoji included
    // (it is code, CR #1147).
    const indented = 'text \u{2753}\n\n    indented line \u{2753}'
    expect(swapChatEmoji(indented)).toBe('text ?\n\n    indented line \u{2753}')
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

  // --- #1161: monochrome symbols must survive in prose ------------------

  it('keeps monochrome text symbols (check, star, heart, ballot box)', () => {
    // The #1146 sweep deleted every U+2600-27BF / U+2B00-2BFF member
    // without a twin - including ordinary monochrome symbols the UI font
    // renders fine. They must pass through untouched now.
    expect(swapChatEmoji('all tests pass \u{2713}')).toBe('all tests pass \u{2713}')
    expect(swapChatEmoji('see \u{2605} for details')).toBe('see \u{2605} for details')
    expect(swapChatEmoji('built with \u{2665}')).toBe('built with \u{2665}')
    expect(swapChatEmoji('option \u{2610} one')).toBe('option \u{2610} one')
    expect(swapChatEmoji('\u{2611} done')).toBe('\u{2611} done')
    expect(swapChatEmoji('a \u{2600} b')).toBe('a \u{2600} b')
  })

  it('still translates the twin-mapped bases inside the mono blocks', () => {
    // 27A1/2B06/2B07/2714 are NOT emoji-presentation-default but carry
    // twins: the carve-out keeps them translating, not surviving raw.
    expect(swapChatEmoji('go \u{27A1} now')).toBe('go -> now')
    expect(swapChatEmoji('\u{2B06} up \u{2B07} down')).toBe('^ up v down')
    expect(swapChatEmoji('\u{2714} done')).toBe('ok done')
  })

  it('strips the FE0F joiner but keeps a mono base as text', () => {
    // A monochrome base with VS16: the joiner rule strips the FE0F, the
    // mono base itself survives as text (the #1161 fix).
    expect(swapChatEmoji('a \u{2600}\u{FE0F} b')).toBe('a \u{2600} b')
    expect(swapChatEmoji('a \u{2614} b')).toBe('a b')
  })

  it('keeps color emoji stripping and twins unchanged', () => {
    expect(swapChatEmoji('ship it\u{2728}')).toBe('ship it')
    expect(swapChatEmoji('status \u{2705} green')).toBe('status ok green')
    expect(swapChatEmoji('watch out \u{203C} now')).toBe('watch out !! now')
  })

  // --- CodeRabbit round-1 regressions (PR #1147) -------------------------

  it('matches the punctuation twins outside the emoji blocks', () => {
    // ‼ (U+203C) and ⁉ (U+2049) carry twins but live outside U+2600+;
    // detection and matching must see them. No space surgery: authored
    // spaces stay (CR #1147 round 2).
    expect(swapChatEmoji('watch out \u{203C} now')).toBe('watch out !! now')
    expect(swapChatEmoji('really \u{2049} yes')).toBe('really !? yes')
  })

  it('translates presentation forms: VS16, skin tones, bare bases', () => {
    // EMOJI_SEQ matches the maximal base+joiner run, so the twin lookup
    // keys on the BASE code point. A VS16 presentation (‼️), a skin-tone
    // modifier (👍🏻) and a bare base (➡ with no FE0F) must all
    // translate - the exact-sequence map the first fix shipped silently
    // DELETED these instead (found re-verifying CR #1147 round 2).
    expect(swapChatEmoji('watch out \u{203C}\u{FE0F} now')).toBe('watch out !! now')
    expect(swapChatEmoji('really \u{2049}\u{FE0F} yes')).toBe('really !? yes')
    expect(swapChatEmoji('go \u{27A1} now')).toBe('go -> now')
    expect(swapChatEmoji('nice \u{1F44D}\u{1F3FB} work')).toBe('nice +1 work')
    expect(swapChatEmoji('Use \u{2B50}\u{FE0F}name\u{2B50} literally')).toBe(
      'Use (star)name(star) literally',
    )
  })

  it('never emits a twin that markdown would re-parse (star)', () => {
    // ⭐name⭐ must stay literal - a bare `*` twin would become emphasis.
    const out = swapChatEmoji('Use \u{2B50}name\u{2B50} literally')
    expect(out).toBe('Use (star)name(star) literally')
    expect(out).not.toContain('*')
  })

  it('a shorter fence cannot close a longer one', () => {
    const src = '~~~~\n~~~\n\u{2705}\n~~~~'
    expect(swapChatEmoji(src)).toBe(src)
  })

  it('protects multiline inline code spans', () => {
    // CommonMark allows newlines inside a code span.
    const src = 'a `b\nc\u{2705}` d'
    expect(swapChatEmoji(src)).toBe(src)
  })

  it('preserves nested-list indentation during space repair', () => {
    // The repair must not eat the two-space indent of a nested item.
    const src = '- parent\n  - child \u{2705}'
    expect(swapChatEmoji(src)).toBe('- parent\n  - child ok')
  })

  it('restores a fence nested inside an indented block without loss', () => {
    // The CR#1147 nested-placeholder repro: an indented block whose lines
    // look like fences; no NUL placeholders may leak and the bytes stay.
    const src = '    ~~~\n    \u{2705}\n    ~~~'
    const out = swapChatEmoji(src)
    expect(out).toBe(src)
    expect(out).not.toContain('\u0000')
  })

  it('never rewrites a link destination', () => {
    const src = '[docs](https://example.com/\u{2705})'
    expect(swapChatEmoji(src)).toBe(src)
    const img = '![pic](https://x.dev/a\u{2753}b.png)'
    expect(swapChatEmoji(img)).toBe(img)
  })

  it('transforms an emoji elsewhere without touching protected code', () => {
    const src = 'ship \u{2753} it\n\n```js\nconst s = "\u{2705}"\n```\ndone \u{1F525}'
    expect(swapChatEmoji(src)).toBe(
      'ship ? it\n\n```js\nconst s = "\u{2705}"\n```\ndone !',
    )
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