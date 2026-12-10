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
// is data, not decoration).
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

/** One emoji sequence: an emoji-block base with any joiner run glued to
 *  it, or a bare joiner run (a stray FE0F after a plain character must
 *  not survive as invisible noise). Deliberately EXCLUDES U+2190-21FF
 *  (arrows like → and ⇒ - legitimate technical prose, same carve-out as
 *  speech.ts's EMOJI). */
const EMOJI_SEQ = new RegExp(
  '[\\u{1F000}-\\u{1FAFF}\\u{2600}-\\u{27BF}\\u{2B00}-\\u{2BFF}]' +
    JOINERS +
    '*|' +
    JOINERS +
    '+',
  'gu',
)

const GLYPH_TWINS: ReadonlyMap<string, string> = new Map([
  ['\u{2753}', '?'], // ❓ red question mark (the reported grill marker)
  ['\u{2754}', '?'], // ❔ white question mark
  ['\u{2755}', '!'], // ❕ white exclamation
  ['\u{203C}', '!!'], // ‼ double exclamation
  ['\u{2049}', '!?'], // ⁉ exclamation question
  ['\u{27A1}\u{FE0F}', '->'], // ➡️ right arrow (the reported reco marker)
  ['\u{2B06}\u{FE0F}', '^'], // ⬆️ up arrow
  ['\u{2B07}\u{FE0F}', 'v'], // ⬇️ down arrow
  ['\u{2705}', 'ok'], // ✅ green check
  ['\u{274C}', 'x'], // ❌ cross mark
  ['\u{2714}\u{FE0F}', 'ok'], // ✔️ heavy check mark
  ['\u{2B50}', '*'], // ⭐ star
  ['\u{1F680}', '->'], // 🚀 rocket
  ['\u{1F525}', '!'], // 🔥 fire
  ['\u{1F44D}', '+1'], // 👍 thumbs up
  ['\u{1F44E}', '-1'], // 👎 thumbs down
])

const hasEmoji = (s: string) =>
  /[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{FE00}-\u{FE0F}\u{200D}\u{20E3}\u{E0020}-\u{E007F}]/u.test(
    s,
  )

/** Translate known emoji to text twins; strip the rest with a space
 *  repair. Fenced and indented code blocks and inline code spans pass
 *  through byte-identical (see module comment). */
export function swapChatEmoji(md: string): string {
  if (!md || !hasEmoji(md)) return md
  // Mark code regions out of the string, transform the prose, restore.
  // Order matters: fences first (their content may contain backticks and
  // indentation), then indented block lines, then inline code spans.
  const protectedSpans: string[] = []
  const protect = (m: string) => {
    protectedSpans.push(m)
    return `\u0000${protectedSpans.length - 1}\u0000`
  }
  let prose = md.replace(/(```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$))/g, protect)
  prose = prose.replace(/^(?: {4}|\t).*$/gm, protect)
  prose = prose.replace(/(`+)[^`\n]*\1/g, protect)
  // Translate known glyphs, strip unknown ones.
  prose = prose.replace(EMOJI_SEQ, (seq) => GLYPH_TWINS.get(seq) ?? '')
  // Space repair around the holes (mirrors speech.ts stripEmoji).
  prose = prose.replace(/ +([,.!?;:])/g, '$1').replace(/ {2,}/g, ' ')
  return prose.replace(/\u0000(\d+)\u0000/g, (_, i) => protectedSpans[Number(i)])
}