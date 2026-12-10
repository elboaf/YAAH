// #1146: chat-surface emoji glyph policy.
//
// Vendored skills (and model prose) sprinkle color emoji into chat text -
// the old grilling template's ❓ / ➡️ markers being the reported case. On
// the dark terminal surface they read as clashing bitmap glyphs: their code
// points exist ONLY in the color-emoji unicode blocks, the UI font has no
// monochrome shape for them, so WebView2 falls back to Segoe UI Emoji,
// which paints by design (red 3-D question mark, white-on-blue arrow) and
// ignores every CSS color. A typeface tweak cannot fix that - the only
// lever is to swap the characters before they paint.
//
// Policy (owner decision, #1146): known glyphs are TRANSLATED to text
// twins, not deleted - the skill's structure (question marker, answer
// marker) survives, just in the app's own ink. Unknown emoji are stripped
// so no tofu boxes remain. Code is untouched: fenced/indented blocks and
// inline code keep their bytes byte-for-byte (a test report showing ✅
// is data, not decoration). Link destinations are protected too: a swap
// must never rewrite a URL (CR #1147).
//
// Applied at the single render choke point (AgentMarkdown's strip pass,
// next to stripSay) - every historical message, every streamed delta and
// every plan block goes through it, and it survives any future skill
// re-vendor bringing the old template back.

/** Characters that build emoji sequences: variation selectors (FE00-FE0F,
 *  including the emoji-presentation selector FE0F), ZWJ (200D), keycaps
 *  (20E3), regional indicators (flags), skin-tone modifiers, tag
 *  characters used by subdivision flags. */
const JOINERS =
  '[\\u{FE00}-\\u{FE0F}\\u{200D}\\u{20E3}\\u{1F1E6}-\\u{1F1FF}\\u{1F3FB}-\\u{1F3FF}\\u{E0020}-\\u{E007F}]'

/** Bases the swap can touch. U+203C (‼) and U+2049 (⁉) sit outside the
 *  emoji blocks but carry twins, so they are matched here too. U+2190-21FF
 *  (arrows like → and ⇒) stays deliberately excluded - legitimate
 *  technical prose, same carve-out as speech.ts's EMOJI. */
const EMOJI_BASE =
  '[\\u{1F000}-\\u{1FAFF}\\u{2600}-\\u{27BF}\\u{2B00}-\\u{2BFF}\\u{203C}\\u{2049}]'

/** One emoji sequence: a base with any joiner run glued to it, or a bare
 *  joiner run (a stray FE0F after a plain character must not survive as
 *  invisible noise). */
/** #1161: monochrome text symbols the sweep must NOT touch. The 2600-27BF
 *  and 2B00-2BFF blocks are mostly color-emoji, but they also hold a large
 *  family of ordinary monochrome symbols - check marks, stars, hearts,
 *  ballot boxes, dice - that the UI font renders fine and that carry no
 *  emoji-presentation default; sweeping them deleted real prose silently.
 *  The class is generated from unicode.org emoji-data.txt (Unicode 15.1):
 *  every code point in the two blocks whose Emoji_Presentation is NOT Yes,
 *  minus the twin-map bases 27A1/2B06/2B07/2714 that keep translating.
 *  EMOJI_SEQ opens with a negative lookahead over it, so a mono base is
 *  declined at the match start and survives in prose; a mono base with
 *  FE0F (forced emoji presentation) is declined too - the lookahead sees
 *  the base before the joiner run - and is stripped when it has no twin. */
const EMOJI_SEQ = new RegExp(
  '(?!' + '[\\u{2600}-\\u{2613}\\u{2616}-\\u{2647}\\u{2654}-\\u{267E}\\u{2680}-\\u{2692}\\u{2694}-\\u{26A0}\\u{26A2}-\\u{26A9}\\u{26AC}-\\u{26BC}\\u{26BF}-\\u{26C3}\\u{26C6}-\\u{26CD}\\u{26CF}-\\u{26D3}\\u{26D5}-\\u{26E9}\\u{26EB}-\\u{26F1}\\u{26F4}\\u{26F6}-\\u{26F9}\\u{26FB}-\\u{26FC}\\u{26FE}-\\u{2704}\\u{2706}-\\u{2709}\\u{270C}-\\u{2713}\\u{2715}-\\u{2727}\\u{2729}-\\u{274B}\\u{274D}\\u{274F}-\\u{2752}\\u{2756}\\u{2758}-\\u{2794}\\u{2798}-\\u{27A0}\\u{27A2}-\\u{27AF}\\u{27B1}-\\u{27BE}\\u{2B00}-\\u{2B05}\\u{2B08}-\\u{2B1A}\\u{2B1D}-\\u{2B4F}\\u{2B51}-\\u{2B54}\\u{2B56}-\\u{2BFF}]' + ')' + EMOJI_BASE + JOINERS + '*|' + JOINERS + '+',
  'gu',
)

/** Fast-path gate: does this string carry ANY character the swap could
 *  touch? The overwhelming majority of messages fail this one test and
 *  return untouched - no scan, no allocation. */
const HAS_EMOJI = new RegExp(EMOJI_BASE + '|' + JOINERS, 'u')

// Known glyph BASES -> text twin. The key is the bare base code point;
// presentation joiners (VS16 emoji selector, skin-tone modifiers) are
// ignored at lookup. EMOJI_SEQ matches the maximal base+joiner run, so an
// exact-sequence map would miss the common presentations - ➡ bare, ‼️
// with VS16, 👍 with a skin tone - and STRIP a twinned glyph instead of
// translating it (CR #1147 round 2 verification). Twins are chosen so
// they cannot be re-parsed as markdown syntax: a ⭐ pair must not become
// emphasis (CR #1147), so the star twin is literal, never `*`.
const GLYPH_TWINS: ReadonlyMap<string, string> = new Map([
  ['\u{2753}', '?'], // ❓ red question mark (the reported grill marker)
  ['\u{2754}', '?'], // ❔ white question mark
  ['\u{2755}', '!'], // ❕ white exclamation mark
  ['\u{203C}', '!!'], // ‼ double exclamation
  ['\u{2049}', '!?'], // ⁉ exclamation question
  ['\u{27A1}', '->'], // ➡ right arrow (the reported reco marker)
  ['\u{2B06}', '^'], // ⬆ up arrow
  ['\u{2B07}', 'v'], // ⬇ down arrow
  ['\u{2705}', 'ok'], // ✅ green check
  ['\u{274C}', 'x'], // ❌ cross mark
  ['\u{2714}', 'ok'], // ✔ heavy check mark
  ['\u{2B50}', '(star)'], // ⭐ star - literal, never `*` (CR #1147)
  ['\u{1F680}', '->'], // 🚀 rocket
  ['\u{1F525}', '!'], // 🔥 fire
  ['\u{1F44D}', '+1'], // 👍 thumbs up
  ['\u{1F44E}', '-1'], // 👎 thumbs down
])

/** One left-to-right tokenizer pass over the message. Code-shaped
 *  constructs (fenced blocks, inline code spans, indented block lines)
 *  and markdown link destinations are copied through verbatim; only the
 *  prose between them is emoji-transformed. A single pass means no pass
 *  can ever re-match inside something an earlier pass protected - the
 *  nested-placeholder loss CR #1147 flagged cannot occur by construction.
 *
 *  Fence semantics follow CommonMark where it matters: the closing run
 *  is the same character, at least as long as the opening run, on a line
 *  of its own (trailing whitespace allowed); an unclosed fence protects
 *  everything to the end of the message (mid-stream renders). Inline
 *  code spans need balanced backtick runs and may contain newlines. */
export function swapChatEmoji(md: string): string {
  if (!md || !HAS_EMOJI.test(md)) return md
  let out = ''
  let i = 0
  const n = md.length
  /** Source ranges copied through verbatim; their lines are exempt from
   *  the space repair (a code block's indent is structure, not an
   *  artifact - CR #1147). */
  const protectedRanges: Array<[number, number]> = []
  const protect = (from: number, to: number) => {
    protectedRanges.push([from, to])
    out += md.slice(from, to)
    i = to
  }
  const atLineStart = (k: number) => k === 0 || md[k - 1] === '\n'
  while (i < n) {
    // --- indented code block line (line start, 4 spaces or a tab). A
    // blank line between indented lines belongs to the block (CommonMark:
    // the block ends at the first non-blank line that is not indented).
    if (
      atLineStart(i) &&
      (md.startsWith('    ', i) || md[i] === '\t')
    ) {
      let j = i
      let pendingBlankStart = -1
      while (j < n) {
        const nl = md.indexOf('\n', j)
        const lineEnd = nl === -1 ? n : nl
        if (md.startsWith('    ', j) || md[j] === '\t') {
          pendingBlankStart = -1
        } else if (md.slice(j, lineEnd).trim() === '') {
          if (pendingBlankStart === -1) pendingBlankStart = j
        } else {
          break
        }
        if (nl === -1) {
          j = n
          break
        }
        j = nl + 1
      }
      // A trailing blank run with no indented line after it is prose, not
      // code: cut the block back before it.
      protect(i, pendingBlankStart !== -1 ? pendingBlankStart : j)
      continue
    }
    // --- fenced code block (line start, ``` or ~~~ run)
    if (atLineStart(i)) {
      const fm = /^( {0,3})(`{3,}|~{3,})([^\n]*)\n?/.exec(md.slice(i))
      if (fm && fm[2]) {
        const marker = fm[2]
        const ch = marker[0]
        // Content until a closing run (same char, >= length, own line,
        // trailing whitespace only) or end of string.
        const closeRe = new RegExp(
          '\\n[ \\t]*' + (ch === '`' ? '`' : '~') + '{' + marker.length + ',}[ \\t]*(?=\\n|$)',
        )
        const cm = closeRe.exec(md.slice(i + fm[0].length))
        protect(i, cm ? i + fm[0].length + cm.index + cm[0].length : n)
        continue
      }
    }
    // --- markdown link/image destination: [label](dest) - dest verbatim
    const lm = /^!?\[[^\]\n]*\]\([^)\s]*\)/.exec(md.slice(i))
    if (lm) {
      protect(i, i + lm[0].length)
      continue
    }
    // --- inline code span: balanced backtick runs, newlines allowed
    // (CommonMark). Scan forward for the next run of the SAME length that
    // is not glued to another backtick; a run of a different length is
    // not a closer.
    if (md[i] === '`') {
      const run = /^`+/.exec(md.slice(i))![0]
      let closeIdx = -1
      let scan = i + run.length
      while (scan < n) {
        const at = md.indexOf(run, scan)
        if (at === -1) break
        const after = md[at + run.length]
        const before = md[at - 1]
        if (after !== '`' && before !== '`') {
          closeIdx = at
          break
        }
        scan = at + 1
      }
      if (closeIdx !== -1) {
        protect(i, closeIdx + run.length)
        continue
      }
    }
    // --- prose run up to the next construct start; transform it
    let j = i
    while (j < n) {
      const atStart = j === 0 || md[j - 1] === '\n'
      const codeLine = atStart && (md.startsWith('    ', j) || md[j] === '\t')
      const fence = atStart && /^(`{3,}|~{3,})/.test(md.slice(j))
      const link = /^!?\[[^\]\n]*\]\([^)\s]*\)/.test(md.slice(j))
      const inline = md[j] === '`'
      if (j > i && (codeLine || fence || link || inline)) break
      j++
    }
    out += md
      .slice(i, j)
      .replace(
        EMOJI_SEQ,
        (seq) => GLYPH_TWINS.get(String.fromCodePoint(seq.codePointAt(0)!)) ?? '',
      )
    i = j
  }
  // Space repair, scoped to gaps a conversion just left: collapse only
  // INTERIOR double spaces on a PROSE line. A line that is part of a
  // protected code span must not be touched at all - its leading
  // whitespace is markdown structure (an indented code block) or content,
  // never a conversion artifact. Protected spans are tracked by their
  // start offsets and skipped line by line (CR #1147 round 2: the
  // blanket repair once ate a nested list's indent and a code block's).
  const protectedLines = new Set<number>()
  for (const [start, end] of protectedRanges) {
    const fromLine = md.slice(0, start).split('\n').length - 1
    const toLine = md.slice(0, end).split('\n').length - 1
    for (let l = fromLine; l <= toLine; l++) protectedLines.add(l)
  }
  out = out
    .split('\n')
    .map((line, idx) =>
      protectedLines.has(idx) ? line : line.replace(/(?<=.) {2,}(?=.)/g, ' '),
    )
    .join('\n')
  return out
}