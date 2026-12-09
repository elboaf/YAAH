/** Read-aloud playback: queue the backend's WAV chunks through Web Audio,
 *  plus the tiny zustand store the header toggle, per-message stop, and
 *  Composer hooks share.
 *
 *  Division of labor: the backend turns prose into WAV (Kokoro via
 *  sherpa-onnx); this module owns playback with TWO lanes (#83): the speech
 *  queue is the chunk loop inside one utterance (one-chunk prefetch so long
 *  reads play gaplessly); the process queue serializes between-emissions
 *  handoffs - a new emission WAITS for the current utterance to drain
 *  instead of superseding it mid-word, and back-to-back emissions are
 *  narrated strictly in arrival order. User intent (mute, per-message
 *  stop, hard stop) still cuts instantly and drops the pending lane.
 *  Markdown â†’ prose and
 *  sentence chunking mirror backend/agent/speak.py (the frontend has the raw
 *  markdown; shipping it to the server for string munging would be a
 *  roundtrip with no upside). */

import { create } from 'zustand'

import { ttsStop, ttsSynthesize } from './api'

// ---------------------------------------------------------------- text prep

// Emoji: espeak-ng (Kokoro's text front-end) looks emoji up in its
// dictionary and SPEAKS THEIR NAMES (~0.8-1.7s each, probe-verified), so
// they are stripped before synthesis. Same ranges as speak.py; â†’/â†
// (U+2190-21FF) deliberately kept â€” legitimate technical prose.
const EMOJI =
  // eslint-disable-next-line no-misleading-character-class -- FE00-FE0F (variation selectors) + 200D (ZWJ) are the joiners multi-codepoint emoji are built from; stripping them whole is the point.
  /[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{FE00}-\u{FE0F}\u{200D}\u{20E3}]+/gu

/** Remove emoji and repair the spacing they leave behind. */
function stripEmoji(text: string): string {
  return text
    .replace(EMOJI, '')
    .replace(/\s+([,.!?;:])/g, '$1')
    .replace(/ {2,}/g, ' ')
    .trim()
}

/** Markdown â†’ speakable prose: code fences and indented blocks become
 *  pauses (dropped), tables drop, links keep their label, emphasis strips.
 *  Mirrors speak.prose_for_speech. */
export function proseForSpeech(md: string, _maxChars = 4000): string {  if (!md) return ''
  let t = md
  t = t.replace(/```[\s\S]*?```/g, '\n\n')
  t = t.replace(/^(?:    |\t).*(?:\n|$)+/gm, '\n\n')
  t = t.replace(/^[ \t]*\|.*\|[ \t]*$/gm, '')
  t = t.replace(/!\[[^\]]*\]\([^)]*\)/g, '')
  t = t.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
  t = t.replace(/`([^`]+)`/g, '$1')
  t = t.replace(/^#{1,6}\s+/gm, '')
  t = t.replace(/^\s*[-*+]\s+/gm, '')
  // Emphasis: pair delimiters only when not glued to word chars, so code
  // identifiers (tts_enabled, max_tokens) keep their underscores.
  t = t.replace(
    /\*\*([^*]+)\*\*|\*([^*]+)\*|__([^_]+)__|(?<![A-Za-z0-9_])_([^_]+)_(?![A-Za-z0-9_])/g,
    (_m, a, b, c, d) => a || b || c || d || '',
  )
  t = t.replace(/<[^>]+>/g, '')
  t = stripEmoji(t)
  t = t.replace(/[ \t]+/g, ' ')
  t = t.replace(/\n{3,}/g, '\n\n')
  t = t.trim()
  if (t.length <= 4000) return t
  const cut = t.slice(0, 4000)
  const last = Math.max(cut.lastIndexOf('. '), cut.lastIndexOf('! '), cut.lastIndexOf('? '))
  return (last > 2000 ? cut.slice(0, last + 1) : cut).trim()
}

/** Live-stream variant of proseForSpeech: a code fence still open in the
 *  stream (odd ``` count) is not speech-eligible yet \u2014 drop everything
 *  from the last fence opener on so the narrator never reads half a code
 *  block. At emission end the fence closes and proseForSpeech sees it. */
export function liveProse(md: string): string {
  if (!md) return ''
  const parts = md.split('```')
  if (parts.length % 2 === 0) md = parts.slice(0, -1).join('```')
  return proseForSpeech(md)
}
// ---------------------------------------------------------------- briefing
// Two-channel split (#66): the spoken line is a briefing, not a read-aloud.
// Keep transcript cleanup here as the frontend counterpart to speak.py; it is
// also applied at render time to protect historical rows and stream regressions.
const SAY_TAG_ANY = /<\s*say\s*>([\s\S]*?)<\/\s*say\s*>/gi
// Unclosed-opener source WITHOUT the '$' anchor: stripSay applies it
// length-gated (only when the swallowed tail is briefing-sized), so a stray
// opener can never delete an arbitrarily large message body. Mirrors
// speak.py's SAY_TAG_UNCLOSED minus its unconditional end-of-string behavior.
const SAY_TAG_UNCLOSED_SOURCE = '<\\s*say\\s*>([\\s\\S]*)'
const SAY_TAG_CLOSE = /<\/\s*say\s*>/gi
// Only a PARTIAL TAG FRAGMENT at the very end is stripped ('<', '<s', '<sa'):
// it is a stream-boundary artifact. A complete opener — even unclosed — must
// not delete the message body (be053e5 regression: a truncated briefing
// blanked the entire transcript row).
// Only a partial TAG FRAGMENT at the very end is stripped ('<', '<s', '<sa'):
// that is a stream cut mid-opener. A complete opener — even unclosed — must
// not delete the rest of the message at render time.
const SAY_TAG_PARTIAL = /<\s*(?:s(?:a(?:y)?)?)?$/i
// #1111 item 1: the unclosed-opener pattern as a MODULE CONSTANT. stripSay
// ran on every render of every message and built `new RegExp(...)` twice per
// call; a shared lastIndex-free constant removes the allocation. The regex
// carries no 'g' flag, so .exec/.test never mutate state and sharing is safe.
const SAY_TAG_UNCLOSED = new RegExp(SAY_TAG_UNCLOSED_SOURCE, 'i')
// A briefing is at most SAY_MAX_CHARS long (mirrors speak.py). If an unclosed
// opener has more than a briefing's worth of content after it, it cannot be a
// truncated briefing — it's a stray tag in real chat, and the text must show.
function looksLikeTruncatedBriefing(unclosed: string): boolean {
  return unclosed.length <= SAY_MAX_CHARS
}

/** Remove spoken-briefing markup and a trailing truncated tag fragment. */
export function stripSay(md: string): string {
  let out = md.replace(SAY_TAG_ANY, '')
  const unclosed = out.match(SAY_TAG_UNCLOSED)
  if (unclosed && looksLikeTruncatedBriefing(unclosed[1])) {
    out = out.replace(SAY_TAG_UNCLOSED, '')
  }
  return out.replace(SAY_TAG_CLOSE, '').replace(SAY_TAG_PARTIAL, '')
}
// Mirrors speak.py's SAY_MAX_CHARS / spoken_line / heuristic_briefing â€” the
// cap lives in one place per side and both sides stay in sync.

export const SAY_MAX_CHARS = 400

/** Last-resort sentence-boundary truncation at the briefing budget. */
function clip(text: string, maxChars = SAY_MAX_CHARS): string {
  if (text.length <= maxChars) return text
  const cut = text.slice(0, maxChars)
  let last = -1
  for (const m of cut.matchAll(/([.!?]+["')\]]?)\s+/g)) last = m.index + m[0].length
  return (last > maxChars / 2 ? cut.slice(0, last) : cut).trim()
}

/** Fallback briefing without a model call: first sentence of the first
 *  paragraph plus the final sentence, clipped to the budget. Mirrors
 *  speak.heuristic_briefing. */
export function heuristicBriefing(md: string, maxChars = SAY_MAX_CHARS): string {
  const prose = proseForSpeech(md, Number.MAX_SAFE_INTEGER)
  const paras = prose.split('\n').map((p) => p.trim()).filter(Boolean)
  if (!paras.length) return ''
  const first = paras[0]
  const openEnd = first.match(/^[^]*?([.!?]+["')\]]?)(\s+|$)/)
  // Opening = first sentence: the whole match ([0]) is content + punctuation
  // (+ trailing space); slicing by [1] alone collapsed it to punctuation.
  const opening = (
    openEnd && openEnd.index !== undefined ? first.slice(0, openEnd.index + openEnd[0].length) : first
  ).trim()
  const tail = paras[paras.length - 1]
  // Walk sentence boundaries; the LAST sentence starts where the previous
  // one's match ended. (Slicing from the last punctuation index alone
  // collapses the closing to bare punctuation like ".".)
  let closeStart = 0
  let closeEnd = -1
  let prevEnd = 0
  for (const m of tail.matchAll(/([.!?]+["')\]]?)(\s+|$)/g)) {
    closeStart = prevEnd
    closeEnd = m.index + m[1].length
    prevEnd = m.index + m[0].length
  }
  // Closing = the LAST sentence only. Slicing tail.slice(0, …) (from the
  // paragraph's START up to the last sentence end) spoke the whole
  // multi-sentence paragraph back — the read-aloud repeated the message.
  const closing = (closeEnd >= 0 ? tail.slice(closeStart, closeEnd) : tail).trim()
  if (closing && closing !== opening && opening.length + closing.length + 1 <= maxChars) {
    return `${opening} ${closing}`
  }
  return clip(opening.length >= closing.length ? opening : closing, maxChars)
}

/** The final TTS input for a turn: the model-emitted briefing when present,
 *  else the heuristic, else the old truncated verbatim prose. Mirrors
 *  speak.spoken_line â€” everything passes through proseForSpeech, the hard
 *  cap is enforced here, and (#206) the result passes the speech
 *  normalizer (re-clamped after â€” spelled-out numbers are longer). */
export function spokenLine(briefing: string | null | undefined, md: string): string {
  const finish = (text: string): string => {
    const out = normalizeForSpeech(text)
    return out.length > SAY_MAX_CHARS ? clip(out) : out
  }
  const prose = proseForSpeech(md, Number.MAX_SAFE_INTEGER)
  const source = (briefing ?? '').trim()
  if (source) {
    const line = proseForSpeech(source, Number.MAX_SAFE_INTEGER)
    if (line.length <= SAY_MAX_CHARS) return finish(line)
    return finish(heuristicBriefing(line) || clip(line))
  }
  return finish(heuristicBriefing(prose) || clip(prose))
}

const ABBREV = new Set([
  'e.g', 'i.e', 'etc', 'vs', 'cf', 'dr', 'mr', 'mrs', 'ms', 'prof', 'st',
  'sr', 'jr', 'fig', 'no', 'vol', 'ch', 'sec', 'approx', 'inc', 'ltd', 'co',
])

/** Prose â†’ synthesis chunks: sentences merged up to ~80 chars for natural
 *  prosody, hard-split at ~300 so first audio arrives fast. Mirrors
 *  speak.split_sentences. */
export function splitSentences(text: string, minLen = 80, maxLen = 300): string[] {
  const flat = text.replace(/[ \t]+/g, ' ').trim()
  if (!flat) return []
  const raw: string[] = []
  let start = 0
  const re = /([.!?]+["')\]]?)\s+/g
  let m: RegExpExecArray | null
  while ((m = re.exec(flat))) {
    const end = m.index + m[0].length
    const tail = flat.slice(end, end + 6)
    const nextWord = tail.match(/[A-Za-z]+/)
    const before = flat.slice(Math.max(0, m.index - 6), m.index + 1)
    const lastWord = before.match(/([A-Za-z.]+)$/)
    // A lowercase continuation ("e.g. config.json") or a known abbreviation
    // ("Dr.") does not end the sentence.
    if (nextWord && !nextWord[0][0].match(/[A-Z0-9]/) && nextWord[0].toLowerCase() !== 'i') continue
    if (lastWord && ABBREV.has(lastWord[1].replace(/\.$/, '').toLowerCase())) continue
    raw.push(flat.slice(start, end))
    start = end
    re.lastIndex = end
  }
  if (start < flat.length) raw.push(flat.slice(start))

  const out: string[] = []
  let buf = ''
  for (let s of raw) {
    if (buf && buf.length + s.length > maxLen) {
      out.push(buf.trim())
      buf = ''
    }
    while (s.length > maxLen) {
      let cut = s.lastIndexOf(' ', maxLen)
      if (cut < maxLen / 2) cut = maxLen
      out.push(s.slice(0, cut).trim())
      s = s.slice(cut)
    }
    buf += s
    if (buf.length >= minLen) {
      out.push(buf.trim())
      buf = ''
    }
  }
  if (buf.trim()) out.push(buf.trim())
  return out.filter(Boolean)
}

// ---------------------------------------------------------------- player

type Phase = { speaking: boolean; msgId: string | null }

/** Error shape from ttsSynthesize: `superseded` marks the benign 409 a
 *  replacement utterance causes (drop silently); `status` 409 otherwise
 *  means the model went missing. */
type SynthError = Error & { superseded?: boolean; status?: number; code?: string }

/** Safety cap on the process queue (#83): briefings are <=400 chars so the
 *  lane stays short, but a pathological run must not build unbounded speech
 *  latency. Drop-oldest beyond this many PENDING emissions; the newest
 *  (plus its later appends) always survives. */
const MAX_PENDING_EMISSIONS = 3

/** One emission waiting in the process queue. `chunks` holds everything
 *  announced before the utterance actually starts (deferral buffering);
 *  once it starts they are replayed through the same serialized queue the
 *  live feed appends onto. */
interface PendingUtterance {
  msgId: string
  onError?: (e: SynthError, status?: number) => void
  opts?: { voice?: string; speed?: number }
  /** Pre-start buffer (stream entries) or the full one-shot chunk list. */
  chunks: string[]
  /** Stream entries wait for feed end(); one-shots are done from birth. */
  isStream: boolean
  done: boolean
  /** The real feed handle, wired by startUtterance when the utterance
   *  begins. Null while still queued. */
  feed: { append: (chunk: string) => void; end: () => void } | null
}

export class SpeechPlayer {
  private ctx: AudioContext | null = null
  private sources: AudioBufferSourceNode[] = []
  private generation = 0
  /** Monotonic utterance generation, sent with every chunk request: chunks
   *  of one utterance share it, so concurrent prefetch never supersedes a
   *  live chunk â€” only stop(floor) raises the backend's floor past it. */
  private utteranceId = 0
  private listeners = new Set<(p: Phase) => void>()
  private phase: Phase = { speaking: false, msgId: null }
  /** Generation of the utterance currently playing (0 = none). The store's
   *  hard-stop paths floor the backend at this so the stopped utterance's
   *  own in-flight chunks abort too. */
  private activeEpoch = 0
  /** The process queue (#83): emissions waiting for the current utterance
   *  to drain, strictly in arrival order. */
  private pending: PendingUtterance[] = []

  subscribe(fn: (p: Phase) => void): () => void {
    this.listeners.add(fn)
    return () => this.listeners.delete(fn)
  }

  private set(speaking: boolean, msgId: string | null) {
    this.phase = { speaking, msgId }
    for (const fn of this.listeners) fn(this.phase)
  }

  get current(): Phase {
    return this.phase
  }

  private ensureCtx(): AudioContext {
    if (!this.ctx || this.ctx.state === 'closed') {
      this.ctx = new AudioContext()
    }
    if (this.ctx.state === 'suspended') void this.ctx.resume()
    return this.ctx
  }

  /** Fetch + decode one chunk. Public so the queue can prefetch the next
   *  chunk while the current one plays. */
  private async fetchBuffer(
    text: string,
    signal: AbortSignal | undefined,
    opts: { voice?: string; speed?: number } | undefined,
    epoch: number,
  ): Promise<AudioBuffer> {
    const blob = await ttsSynthesize(text, signal, { ...opts, epoch })
    const buf = await blob.arrayBuffer()
    return await this.ensureCtx().decodeAudioData(buf)
  }

  private play(buf: AudioBuffer, gen: number): Promise<void> {
    return new Promise((resolve) => {
      if (gen !== this.generation || !this.ctx) return resolve()
      const src = this.ctx.createBufferSource()
      src.buffer = buf
      src.connect(this.ctx.destination)
      src.onended = () => {
        this.sources = this.sources.filter((s) => s !== src)
        resolve()
      }
      this.sources.push(src)
      src.start()
    })
  }

  /** Create/resume the AudioContext inside a user gesture (the toggle
   *  click). Without this, Chromium may leave the context suspended and
   *  the first auto-spoken turn stays silent. */
  warm(): void {
    const ctx = this.ensureCtx()
    if (ctx.state === 'suspended') void ctx.resume()
  }

  /** Stop whatever is playing/queued right now (replace semantics). Pings
   *  the backend with `floor`: every utterance generation <= floor aborts
   *  at its next sentence boundary. Also drops the whole pending lane (#83
   *  point 4): nothing is more wrong than a queue that keeps talking after
   *  Stop — the lane is cleared BEFORE any drain could claim it. */
  stop(nextFloor = 0): void {
    this.generation++
    const hadAudio = this.sources.length > 0
    for (const s of this.sources) {
      try {
        s.stop()
      } catch {
        /* already stopped */
      }
    }
    this.sources = []
    for (const p of this.pending) p.done = true
    this.pending = []
    if (this.phase.speaking || hadAudio) ttsStop(nextFloor)
    if (this.phase.speaking) this.set(false, null)
  }

  /** Generation of the utterance currently playing (0 = none). */
  get currentEpoch(): number {
    return this.activeEpoch
  }

  /** Clear the active-utterance marker after a hard stop so a later stop
   *  never floors at a stale epoch. */
  clearActiveEpoch(): void {
    this.activeEpoch = 0
  }

  /** Speak a list of prose chunks in order, prefetching one chunk ahead so
 *  playback is gapless as long as synthesis keeps up (it does: per-chunk
 *  synthesis is faster than that chunk's playback). Resolves when the
 *  utterance finishes or is replaced/stopped. One-shot utterances QUEUE
 *  behind anything already playing (#83) instead of superseding it. */
  async speak(
    msgId: string,
    chunks: string[],
    onError?: (e: SynthError, status?: number) => void,
    opts?: { voice?: string; speed?: number },
  ): Promise<void> {
    if (!chunks.length) return
    this.enqueue({ msgId, onError, opts, chunks, isStream: false, done: false, feed: null })
  }

  /** Put an emission on the player: idle -> start now, busy -> process
   *  queue (FIFO, drop-oldest past the backlog cap). */
  private enqueue(p: PendingUtterance): void {
    if (!this.phase.speaking && this.pending.length === 0) {
      this.startUtterance(p)
      return
    }
    while (this.pending.length >= MAX_PENDING_EMISSIONS) this.pending.shift()
    this.pending.push(p)
  }

  /** Claim an epoch and run one utterance to completion, then pull the
   *  next pending emission. The ONLY place a generation is claimed: the
   *  finished previous utterance is floored away (kills nothing audible,
   *  it is done) rather than cut mid-word. */
  private startUtterance(p: PendingUtterance): void {
    const epoch = ++this.utteranceId
    ttsStop(epoch - 1)
    if (!p.chunks.length && p.done) {
      this.drain()
      return
    }
    const gen = ++this.generation
    this.activeEpoch = epoch
    this.set(true, p.msgId)
    // Live feed: appends chain onto a serialized promise queue that the
    // tail of the chunk loop awaits, so the pre-start buffer and live
    // appends stay strictly in order; end() lets the loop finish once the
    // chain drains.
    let chain: Promise<void> = Promise.resolve()
    const pushChunk = (text: string) => {
      chain = chain.then(async () => {
        let buf: AudioBuffer
        try {
          buf = await this.fetchBuffer(text, undefined, p.opts, epoch)
        } catch (e) {
          const err = e as SynthError
          if (err.name === 'AbortError' || gen !== this.generation) return
          if (err.superseded) return // replaced mid-fetch: benign, stay silent
          p.onError?.(err, err.status)
          return
        }
        if (gen !== this.generation) return
        await this.play(buf, gen)
      })
    }
    p.feed = {
      append: (chunk: string) => {
        if (p.done || gen !== this.generation || !chunk.trim()) return
        pushChunk(chunk)
      },
      end: () => {
        p.done = true
      },
    }
    void (async () => {
      try {
        // Replay the pre-start buffer with one-chunk prefetch.
        let prefetch: Promise<AudioBuffer> | null =
          p.chunks.length > 0 ? this.fetchBuffer(p.chunks[0], undefined, p.opts, epoch) : null
        for (let i = 0; i < p.chunks.length; i++) {
          const current = prefetch
          prefetch =
            i + 1 < p.chunks.length ? this.fetchBuffer(p.chunks[i + 1], undefined, p.opts, epoch) : null
          if (!current) break
          let buf: AudioBuffer
          try {
            buf = await current
          } catch (e) {
            const err = e as SynthError
            if (err.name === 'AbortError' || gen !== this.generation) return
            if (err.superseded) return
            p.onError?.(err, err.status)
            return
          }
          if (gen !== this.generation) return
          await this.play(buf, gen)
        }
        // Pre-start buffer done. Streams wait until end() + chain drain;
        // one-shots are already complete here. The sleep must come FIRST
        // and unconditionally: racing a settled `chain` against a timer
        // resolves in microtasks, so the timer never fires and the loop
        // spins — starving the event loop (timers, input, rendering) and
        // churning allocations until the renderer OOMs. Sleep on the
        // macrotask clock, then drain whatever the chain picked up.
        while (p.isStream && !p.done) {
          await new Promise((r) => setTimeout(r, 16))
          if (gen !== this.generation) return
          await chain
        }
        await chain
        if (gen !== this.generation) return
      } finally {
        this.activeEpoch = 0
        if (gen === this.generation) this.set(false, null)
        this.drain()
      }
    })()
  }

  /** Claim the next pending emission, if any. Natural end-of-utterance
   *  only — stop() clears the lane before this could hand one a claim. */
  private drain(): void {
    const next = this.pending.shift()
    if (!next) return
    if (next.done && !next.chunks.length) {
      this.drain()
      return
    }
    this.startUtterance(next)
  }

  /** Live narration: one appendable utterance per emission. When the player
   *  is busy the new emission's claim is DEFERRED into the process queue
   *  (#83): the returned feed buffers appends until the utterance actually
   *  starts, so the previous emission plays to natural completion first —
   *  no mid-word cut, no silent gap, strict arrival order. Appended chunks
   *  share the utterance's epoch so they never self-supersede; only a hard
   *  stop() (mute / per-message) kills a stream. */
  beginStream(msgId: string, onError?: (e: SynthError, status?: number) => void) {
    const p: PendingUtterance = {
      msgId,
      onError,
      opts: undefined,
      chunks: [],
      isStream: true,
      done: false,
      feed: null,
    }
    const busy = this.phase.speaking || this.pending.length > 0
    this.enqueue(p)
    const feed = {
      append: (chunk: string) => {
        if (busy && !p.feed) {
          // Still queued: buffer the chunk; startUtterance replays the
          // pre-start buffer before any live appends.
          if (chunk.trim() && !p.done) p.chunks.push(chunk)
          return
        }
        p.feed?.append(chunk)
      },
      end: () => {
        if (busy && !p.feed) {
          p.done = true
          return
        }
        p.feed?.end()
      },
    }
    return feed
  }
}

export const speechPlayer = new SpeechPlayer()

// ---------------------------------------------------------------- store

interface TtsState {
  /** Read-aloud enabled (persisted config voice.tts_enabled). */
  enabled: boolean
  /** Model downloaded and resolvable. */
  ready: boolean
  /** Live playback state (mirrored from the player). */
  speaking: boolean
  speakingMsgId: string | null
  /** Last playback error (shown as the toggle's tooltip; auto-clears). */
  error: string | null
  /** Hydrate from GET /api/tts/status. */
  syncFromServer: (s: { available: boolean; tts_enabled: boolean }) => void
  setEnabled: (on: boolean) => void
  setReady: (ready: boolean) => void
  setError: (e: string | null) => void
  /** Begin a live mid-run narration; returns the feed handle, or null when
   *  TTS is off/not ready (the narrate effect skips everything). */
  beginNarration: (msgId: string) => {
    append: (chunk: string) => void
    end: () => void
  } | null
  /** Speak an assistant message (queues behind a playing utterance, #83).
   *  `briefing`
   *  is the backend's spoken line (#66) when one arrived; the markdown is
   *  the fallback path (heuristic briefing, then truncated verbatim). */
  speakMessage: (msgId: string, markdown: string, briefing?: string | null) => void
  /** Speak an ask_user question; options stay visual. */
  speakQuestion: (callId: string, question: string) => void
  stop: () => void
  /** One-off preview of a voice (Settings); ignores the enabled flag. */
  previewVoice: (voice: string, speed: number) => void
}
export const useTts = create<TtsState>((set) => {
  // Wire the player's phase into the store once.
  speechPlayer.subscribe(({ speaking, msgId }) => {
    set({ speaking, speakingMsgId: msgId })
  })
  /** Shared playback-failure path: a superseded 409 is benign (a newer
   *  utterance replaced this one — stay silent, no error UI). Any other
   *  409 means the active engine has nothing to synthesize with: local
   *  mode = the model went missing (flip `ready` so the UI offers the
   *  download); remote mode (#205) = the endpoint field is empty — its
   *  code/`detail` says so, shown verbatim. */
  const fail = (e: SynthError, status?: number) => {
    if (e.superseded) return
    const notConfigured = status === 409 && e.code === 'not-configured'
    set({
      error: status === 409 && !notConfigured ? 'voice model missing — enable it in Settings' : e.message,
      ...(status === 409 && !notConfigured ? { ready: false } : {}),
    })
    setTimeout(() => set({ error: null }), 8000)
  }
  return {
    enabled: false,
    ready: false,
    speaking: false,
    speakingMsgId: null,
    error: null,
    syncFromServer: ({ available, tts_enabled }) =>
      set({ ready: available, enabled: tts_enabled }),
    setEnabled: (on) => {
      if (on) speechPlayer.warm()
      // Muting floors the backend at the playing utterance: its in-flight
      // chunks abort too (same path as the per-message stop).
      useTts.getState().stop()
      set({ enabled: on, error: null })
    },
    setReady: (ready) => set({ ready }),
    setError: (error) => set({ error }),
    speakMessage: (msgId, markdown, briefing) => {
      const { enabled, ready } = useTts.getState()
      if (!enabled || !ready) return
      const prose = spokenLine(briefing, markdown)
      const chunks = splitSentences(prose)
      if (!chunks.length) return
      void speechPlayer.speak(msgId, chunks, fail)
    },
    beginNarration: (msgId) => {
      const { enabled, ready } = useTts.getState()
      if (!enabled || !ready) return null
      return speechPlayer.beginStream(msgId, fail)
    },
    speakQuestion: (callId, question) => {
      const { enabled, ready } = useTts.getState()
      if (!enabled || !ready) return
      const chunks = splitSentences(proseForSpeech(question))
      if (!chunks.length) return
      void speechPlayer.speak(`q-${callId}`, chunks, fail)
    },
    stop: () => {
      // Hard stop (mute toggle, per-message stop): floor at the utterance
      // that is playing so its own in-flight chunks abort as well. The
      // player drops the pending lane too - the queue never outlives Stop.
      speechPlayer.stop(speechPlayer.currentEpoch)
      speechPlayer.clearActiveEpoch()
    },
    previewVoice: (voice, speed) => {
      speechPlayer.warm()
      void speechPlayer.speak(
        'preview',
        ['Hello. This is how I will read responses to you.'],
        fail,
        { voice, speed },
      )
    },
  }
})

// ---------------------------------------------------------------- normalize
// #206 — written-for-the-eye to written-for-the-ear, deterministically.
// EXACT mirror of backend speak.py normalize_for_speech; keep the shared
// parity cases identical (src/normalizeForSpeech.parity.test.ts vs
// backend/tests/test_speak.py SHARED_CASES).

const DIGITS: Record<string, string> = {
  '0': 'oh', '1': 'one', '2': 'two', '3': 'three', '4': 'four',
  '5': 'five', '6': 'six', '7': 'seven', '8': 'eight', '9': 'nine',
}
const ONES = ['', 'one', 'two', 'three', 'four', 'five', 'six', 'seven',
  'eight', 'nine', 'ten', 'eleven', 'twelve', 'thirteen', 'fourteen',
  'fifteen', 'sixteen', 'seventeen', 'eighteen', 'nineteen']
const TENS = ['', '', 'twenty', 'thirty', 'forty', 'fifty', 'sixty',
  'seventy', 'eighty', 'ninety']

// A number token NOT glued to letters and not part of a longer decimal;
// a trailing sentence period or comma is fine, "1999.5" / "2024s" are not.
const NOT_FRAG = '(?!\\.?\\d)(?![A-Za-z])'

// Versionish token: a dotted numeric group run (version or IP-like), with
// an optional v/version head and an end-attached suffix (-rc.7, +build21).
const VERSIONISH =
  /(?<![\w.])(v(?:er(?:sion)?)?\s?)?(\d{1,3}(?:\.\d{1,3})+)((?:[-+][A-Za-z][\w]*(?:\.[\w]+)*)?)/g

// Emotion markers / stage directions: only short all-word contents count,
// so bracketed technical prose — the documented IPA escape hatch — survives.
const EMOTION_WORDS = new Set([
  'excited', 'sad', 'happy', 'angry', 'sarcastic', 'whispers', 'whisper',
  'shouts', 'shouting', 'laughs', 'laughing', 'giggles', 'sighs', 'sigh',
  'pause', 'pauses', 'breath', 'excitedly', 'calmly', 'seriously',
  'dramatically', 'nervously', 'cheerful', 'cheerfully', 'tone', 'ironic',
])
const EMOTION_MARKER = /\[([^[\]]+)\]/g

// SSML fragments are stripped, never read as phonemes.
const SSML_TAG =
  /<\/?\s*(?:speak|break|prosody|say-?as|phoneme|sub|emphasis|voice|p|s|amazon:[\w-]+|google:[\w-]+)(?:\s[^>]*)?\/?>/gi

const isEmotionMarker = (inner: string): boolean => {
  const words = inner.split(/\s+/)
  return words.length >= 1 && words.length <= 3 &&
    words.every((w) => EMOTION_WORDS.has(w.toLowerCase().replace(/^['’-]+|['’-]+$/g, '')))
}

const underHundred = (n: number): string => {
  if (n < 20) return ONES[n]
  const t = Math.floor(n / 10)
  const o = n % 10
  return TENS[t] + (o ? '-' + ONES[o] : '')
}

/** 0-99 the way digits are said inside grouped runs. */
const twoDigit = (n: number): string => (n < 10 ? DIGITS[String(n)] : underHundred(n))

/** One dotted-group segment the way a human reads it: single digits as
 *  digit words (the 'oh' of one-point-oh), 10-99 natural (sixteen), and
 *  three-digit groups digit-by-digit (bytes in an address). */
const groupWords = (group: string): string => {
  const n = parseInt(group, 10)
  if (group.length === 1 || (group.length === 2 && n < 10)) {
    return DIGITS[group.replace(/^0+/, '') || '0']
  }
  if (group.length === 2) return underHundred(n)
  return group.split('').map((d) => DIGITS[d]).join(' ')
}

/** A four-digit year the way a human says it (1999, 2016, 1800). */
const yearWords = (d: string): string => {
  const hi = parseInt(d.slice(0, 2), 10)
  const lo = parseInt(d.slice(2), 10)
  if (hi < 10) return underHundred(parseInt(d, 10))
  if (hi === 10) return 'ten hundred'
  const hundreds = underHundred(hi)
  if (lo === 0) return `${hundreds} hundred`
  if (lo < 10) return `${hundreds} oh ${DIGITS[String(lo)]}`
  return `${hundreds} ${twoDigit(lo)}`
}

const digitRunWords = (run: string): string =>
  run.split('').map((d) => DIGITS[d]).join(' ')

/** Phone grouping with a spoken pause at group edges; hyphenated tokens
 *  split at their hyphens, bare 10-digit runs group 3+3+rest. */
const phoneWords = (token: string): string => {
  let groups: string[]
  if (token.includes('-')) {
    groups = token.split('-').filter(Boolean)
    if (groups[0] === '1' && groups.length > 3) groups = groups.slice(1)
  } else {
    const digits = token.replace(/\D/g, '')
    if (digits.length >= 10) groups = [digits.slice(0, 3), digits.slice(3, 6), digits.slice(6)]
    else groups = [digits]
  }
  return groups.map(digitRunWords).join(', ')
}

const isPhone = (token: string): boolean => {
  const digits = token.replace(/\D/g, '')
  if (token.includes('-')) return digits.length >= 7 && digits.length <= 11
  return digits.length === 10 || digits.length === 11
}

// Currency amounts (#292): $-glued only, optional thousands commas and
// optional two-digit cents. Runs before the year pass so "$1999" reads as
// money, not as a year with a surviving "$". The (?!\.?\d) tail mirrors
// NOT_FRAG: no glued letters ("$5th" is not an amount), no fragment
// cents ("$19.99" at a sentence end still matches; "$19.999" / "$19.9"
// do not), and at most three comma groups (the words stop at billions).
const CURRENCY =
  /(?<![\w.])\$([1-9]\d{0,2}(?:,\d{3}){1,3}|\d+)(?:\.(\d{2}))?(?!\.?\d)(?![A-Za-z])/g

const MAGNITUDE = ['', ' thousand', ' million', ' billion']

const underThousand = (n: number): string => {
  const hundreds = Math.floor(n / 100)
  const rest = n % 100
  if (!hundreds) return underHundred(rest)
  const out = ONES[hundreds] + ' hundred'
  return rest ? `${out} ${underHundred(rest)}` : out
}

/** Cardinal for the dollars part of an amount (1299 -> one thousand two
 *  hundred ninety-nine). Humans say twelve hundred too; the grouped written
 *  form decomposes by magnitude, so the words follow the commas. */
const cardinalWords = (n: number): string => {
  if (n === 0) return 'zero'
  const parts: string[] = []
  for (const mag of MAGNITUDE) {
    const chunk = n % 1000
    n = Math.floor(n / 1000)
    if (chunk) parts.push(underThousand(chunk) + mag)
    if (!n) break
  }
  return parts.reverse().join(' ')
}

/** The cents pair the way prices are said: plain two-digit (99 ->
 *  ninety-nine), oh-padded below ten (05 -> oh five). */
const centsPlain = (cc: string): string => {
  const n = parseInt(cc, 10)
  if (n === 0) return ''
  return n < 10 ? `oh ${DIGITS[String(n)]}` : underHundred(n)
}

const currencyWords = (_m: string, dollarsRaw: string, cc: string | undefined): string => {
  const dollars = parseInt(dollarsRaw.replace(/,/g, ''), 10)
  const centsVal = cc ? parseInt(cc, 10) : 0
  if (!dollars) {
    // Sub-dollar: read in cents with the unit (75 -> seventy-five cents).
    if (!centsVal) return 'zero dollars'
    return centsVal === 1 ? 'one cent' : underHundred(centsVal) + ' cents'
  }
  // With cents, units elide the way humans say prices: nineteen
  // ninety-nine, not nineteen dollars and ninety-nine cents. Whole
  // amounts keep the unit (five dollars).
  if (centsVal) return `${cardinalWords(dollars)} ${centsPlain(cc ?? '0')}`
  return cardinalWords(dollars) + (dollars === 1 ? ' dollar' : ' dollars')
}

const versionWords = (_m: string, head: string | undefined, dotted: string, suffix: string | undefined): string => {
  const groups = dotted.split('.')
  // A bare two-group decimal with a single-digit head (3.14, 1.3) is an
  // ordinary number: the engines already read it correctly.
  if (!head && groups.length === 2 && groups[0].length === 1) return (head ?? '') + dotted + (suffix ?? '')
  const joiner = groups.length >= 4 ? ' dot ' : ' point '
  let out = head ? 'version ' : ''
  out += groups.map(groupWords).join(joiner)
  if (suffix) {
    const bits: string[] = []
    for (const p of suffix.match(/\d+|[A-Za-z]+|\./g) ?? []) {
      if (p === '.') bits.push('point')
      else if (/\d/.test(p[0])) bits.push(p.length <= 2 ? twoDigit(parseInt(p, 10)) : digitRunWords(p))
      else if (p.length === 1 || p.toLowerCase() === 'rc') bits.push(p.split('').join(' ').toUpperCase())
      else bits.push(p) // beta, dev, rel — real words, keep them
    }
    out += ' ' + bits.join(' ')
  }
  return out
}

// #451 — the Kokoro-shaping gate. Mirrors speak.kokoro_voice: local is
// always kokoro; remote is one only when the model name says so. The
// frontend components push /api/tts/status's `kokoro` flag here at mount
// and whenever the Settings view probes; until then the default keeps
// today's kokoro-shaped behavior (safe for the local engine).
let kokoroShaping = true
export function setKokoroShaping(on: boolean): void {
  kokoroShaping = on
}
function kokoroShapingActive(): boolean {
  return kokoroShaping
}

/** Curated acronyms to letter-spell; unlisted words (Kokoro, ONNX) are
 *  left to the engine's lexicon. */
const acronyms = (text: string): string => {
  const known = new Set(['TLS', 'SSL', 'HTTP', 'HTTPS', 'API', 'CPU', 'GPU',
    'RAM', 'URL', 'URI', 'SQL', 'JSON', 'XML', 'HTML', 'CSS', 'WAV', 'PDF',
    'PNG', 'JWT', 'CLI', 'SDK', 'LLM', 'WSL', 'UI', 'UUID', 'SIP', 'SSH',
    'TCP', 'UDP', 'DNS', 'IP', 'CI', 'CD'])
  return text.split(' ').map((w) => (known.has(w) ? w.split('').join(' ') : w)).join(' ')
}

/** Deterministic written→spoken pass over TTS INPUT only (the chat
 *  transcript is untouched). Mirrors speak.normalize_for_speech — keep the
 *  two in sync via the shared parity cases. */
export function normalizeForSpeech(text: string, kokoro = kokoroShapingActive()): string {
  if (!text) return text

  // 1. SSML tags and emotion markers cannot survive into synthesis.
  let t = text.replace(SSML_TAG, ' ')
  t = t.replace(EMOTION_MARKER, (m, inner: string) => (isEmotionMarker(inner) ? '' : m))
  t = t.replace(/ {2,}/g, ' ').replace(/ ([,.!?;:])/g, '$1')

  // #451: everything below is Kokoro-shaping — non-espeak engines
  // (moss-tts) read the written forms natively and stutter on the
  // letter-spaced acronyms. Non-Kokoro voices stop after the cleanup.
  if (!kokoro) return t.trim()

  // 1.5 Currency amounts ($19.99, $1,299.50, $5) before the year pass:
  // money is never a year, and the $ must not survive into synthesis.
  t = t.replace(CURRENCY, currencyWords)

  // 2. Years (1000-2999) before generic digit-run rules.
  t = t.replace(new RegExp(`(?<![\\w.])([12]\\d{3})${NOT_FRAG}`, 'g'),
    (_m, y: string) => yearWords(y))

  // 3. Versionish dotted groups (v1.0.16-rc.7, 10.0.0.1).
  t = t.replace(VERSIONISH, versionWords as never)

  // 4. Long digit runs (and phones with hyphens): phones group, all else
  //    reads digit-by-digit (ports, IDs).
  t = t.replace(new RegExp(`(?<![\\w.])(\\d[\\d-]{3,})${NOT_FRAG}`, 'g'), (m, token: string) => {
    if (isPhone(token)) return phoneWords(token)
    return digitRunWords(token.replace(/\D/g, ''))
  })

  // 5. Remaining short numbers: two digits natural (sixteen), three digits
  //    digit-by-digit (443 is a port far more often than a quantity here);
  //    single digits stay.
  t = t.replace(new RegExp(`(?<![\\w.])(\\d{2,3})${NOT_FRAG}`, 'g'),
    (_m, n: string) => (n.length === 2 ? twoDigit(parseInt(n, 10)) : digitRunWords(n)))

  // 6. Acronyms letter-spelled.
  return acronyms(t).trim()
}
