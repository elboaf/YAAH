import { useEscClose } from './useEscClose'
import { Fragment, memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from 'react'
import { useVoiceAnswer } from "./use-voice-answer"
import {
  listConversations,
  createConversation,
  getConversation,
  getMessages,
  getMessagePage,
  getConfig,
  updateConfig,
  listLanSessions,
  revokeLanSession,
  applyLanHosting,
  getLanStatus,
  type LanSessionRow,
  setActiveModel,
  getProviders,
  listAvailableModels,
  type ProviderModels,
  postAgentTurn,
  type AgentEvent,
  type AgentTapeEvent,
  cancelAgent,
  queueMessage,
  steerAgent,
  previewFile,
  exportConversationMarkdown,
  deleteConversation,
  moveConversation,
  updateConversation,
  submitAnswer,
  submitRemoteAnswer,
  listSkills,
  refreshSkills,
  getContext,
  getGitInfo,
  getGitBranches,
  selectConversationBranch,
  type GitInfo,
  listAgents,
  addAgent,
  updateAgent,
  updateAgentModelEffort,
  addSentinel,
  updateSentinel,
  deleteSentinel,
  type AgentSentinel,
  type AgentSentinelBody,
  deleteAgent,
  runAgentNow,
  getAgentTape,
  postAgentHandoffAccept,
  syncAgentMode,
  setAgentRetry,
  addAgentInstruction,
  updateAgentInstruction,
  deleteAgentInstruction,
  type ScheduledAgent,
  type AgentScheduleType,
  type AgentBody,
  type AgentInstruction,
  uploadAttachment,
  transcribeStatus,
  transcribeAudio,
  ttsStatus,
  ttsDownload,
  ttsTest,
  ttsVoices,
  imageUrl,
  listWorkspaces,
  getWorkspaceBranches,
  selectWorkspaceBranch,
  reorderWorkspaces,
  listLocalWorkspaces,
  addWorkspace,
  deleteWorkspace,
  setWorkspaceLabel,
  discoverHosts,
  localInstanceInfo,
  listRemoteDeviceConversations,
  getRemoteDeviceMessages,
  getRemoteDeviceTape,
  getRemoteDeviceRunning,
  listRemoteDevices,
  type RemoteRunning,
  remoteDeviceImageUrl,
  remoteMediaRef,
  addRemoteDevice,
  connectRemoteDevice,
  disconnectRemoteDevice,
  removeRemoteDevice,
  type RemoteDevice,
  type RemoteHostFound,
  type ProviderPreset,
  type SkillInfo,
  type WorkspaceRow,
  type RemoteConversation,
  type RemoteSnapshot,
  type StoredMessage,
  getRemoteDeviceSnapshot,
  acquireRemoteDeviceLease,
  renewRemoteDeviceLease,
  releaseRemoteDeviceLease,
  commitRemoteDeviceSnapshot,
  syncPendingRemoteDeviceCommits,
  postRemoteTurn,
  getSandboxStatus,
  type SandboxStatus,
  listProcesses,
  stopProcess,
  type DetachedProcess,
  probeImageProvider,
  saveImageFromUrl,
  copyImageFromUrl,
  getLoraCatalog,
  getInterceptorStatus,
  installInterceptor,
  type InterceptorStatus,
  type InterceptorInstallResult,
} from './api'
import { isWindowsPlatform } from './update'
import { IS_LAN_PAGE } from './lanPairGate'
import { hubIsSubscribed, hubSubscribe, hubUnsubscribe, hubOnEvent, hubOnReconnect, hubOnAck, hubWakeSettled, remoteHubKey } from './runHub'
import { useHubEpoch } from './runHubEpoch'
import { createDeltaBuffer } from './deltaBuffer'
import { normalizeAskOptions } from './askOptions'
import { buildMessages, type TapeGateAction, convWorkspaceCache, lastAssistantId, resolveSendTarget, resolveSendTargetAsync, tapeQuestionAction, gateActionForEvent, selectMessages, goalIterationCount, firstLine, rowStateWord, type RowStateWord, useAgent, useError, useStatus, type AccessMode, type ChatMessage, type Toast, type PendingApproval, type PendingPlanApproval, type PendingQuestion, type ToolCall, type SubAgentRun, type AgentStatus, type TodoItem } from './store'
import { normalizeRoundQuestions, resolveRecommended, type RoundQuestion } from './store'
import { useUpdateCheck } from './update'
import { remoteConversationKey, useRemoteConversations } from './remoteConversationStore'
import { useTts, splitSentences, liveProse, spokenLine, setKokoroShaping } from './speech'

import { setSoundsEnabled } from './NotificationSounds'
import { useRemote, nsWorkspace, parseNsWorkspace } from './remoteStore'
import { diffLines, langOf, type DiffLine } from './codeview'
import { tapeOffsetPx, quantizeUiScale } from './jitter'
import { summarizeObjective } from './summarizeObjective'
import { CodeBlock, AgentMarkdown } from './markdown'
import { emissionSegments, isInlineImageAnchor } from './emissionSegments'
import { VoiceRecorder } from './voice'
import { useStickToBottom } from './useStickToBottom'
import { classifyDrop } from './dropFiles'
import { parseModelScope } from './modelScope'
import {
  resolveThoughtLevels,
  thoughtLevelTier,
  type ResolvedThoughtLevels,
  type ThoughtLevelSource,
} from './thoughtLevels'
import { parseLegacyAttachments } from './legacyAttachments'
import { sortWorkspaceGroups } from './workspaceGroupOrder'
import { INLINE_LIMIT_BYTES, type Attachment } from './attachments'
import { nearestRowByY, reorderIds } from './workspaceReorder'
import { menuQuery, completeToken, deriveInvokedSkills, LEADING_SLASH_RE } from './skillTokens'
import { ComposerEditor, type ComposerHandle } from './composer/ComposerEditor'
import { stripProviderMarkup } from './providerMarkup'
import { createPortal } from 'react-dom'
import { transcriptSelection, googleSearchUrl } from './selectionSearch'
import { openExternal } from './openExternal'
import { ApprovalCardShell, FreeTextAnswer, useCardSubmit } from "./approvalCards"
import { SidebarSearch } from './components/SidebarSearch'
import { BoardTicker } from './components/BoardTicker'
import { SettingsCard } from './settingsShared'
// Tauri invoke rejections are plain strings, not Errors — `(e as Error).message`
// would print "undefined" and hide the real (permission) cause.
export function errorMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}


// Issue #255: true when a stored title still carries provider-injected
// `<system_*>` control text (captured by the title slice before the
// sanitize fix landed). The sidebar renders the dedicated warning triangle
// for these rows instead of letting the raw text occupy the title slot.
// Draft-vs-conversation buffer key: null => "draft" (the unsaved new-chat scope),
// otherwise the conversation ID as a string. Matches the store's bufferKey() impl.
function bufferKeyFor(conversationId: number | null): string {
  return conversationId === null ? "draft" : String(conversationId)
}

// #1223 review (Minor): the per-conversation send generation, MODULE
// level - the component's streamingRef resets on every remount, so a
// dialog close/reopen cannot see that a newer send started. An
// overflowed turn's saved-transcript reload is slow; when the user
// reopens the dialog and sends again, the OLDER reload's response can
// land after the new send and replace both the send buffer and the
// transcript cache with a snapshot taken before it - wiping the new
// turn's optimistic rows while its stream still writes to them. The
// generation is captured at send time and checked before any reload
// write: a reload from an older generation is skipped.

export function hasProviderMarkup(title: string): boolean {
  return /^<system_\w+>/.test(title)
}

// ---------------------------------------------------------------- code views

/** Old/new diff rendering for edit_file calls (Q43 diff view). */
function DiffBlock({ oldText, newText }: { oldText: string; newText: string }) {
  const lines: DiffLine[] = diffLines(oldText, newText)
  return (
    <div className="my-1 overflow-hidden rounded border border-zinc-700">
      <div className="  bg-zinc-900 px-2 py-1 font-mono text-[10px] text-zinc-500">
        diff
      </div>
      <pre className="max-h-72 overflow-auto p-1 font-mono text-[11px] leading-4">
        {lines.map((l, i) => (
          <div
            key={i}
            className={
              l.kind === 'add'
                ? 'bg-emerald-950/60 text-emerald-300'
                : l.kind === 'del'
                  ? 'bg-red-950/60 text-red-300'
                  : 'terminal-text'
            }
          >
            <span className="select-none opacity-60">{l.kind === 'add' ? '+ ' : l.kind === 'del' ? '- ' : '  '}</span>
            {l.text}
          </div>
        ))}
      </pre>
    </div>
  )
}

// ---------------------------------------------------------------- tool calls

/** One option row of an ask_user card: ledger keyed row (design sign-off
 *  2026-11-05) — mono number key + label + trade-off description; chosen
 *  rows carry the role hue in the key. */
function AskOptionRow({
  label,
  description,
  chosen,
  disabled,
  onClick,
}: {
  label: string
  description?: string
  chosen?: boolean
  disabled?: boolean
  onClick?: () => void
}) {
  return (
    <button
      className={`lg-row ${disabled ? '' : 'cursor-pointer'} disabled:cursor-default`}
      disabled={disabled}
      onClick={onClick}
    >
      <span aria-hidden="true" className={`lg-key ${chosen ? 'lg-key--chosen' : ''}`}>{chosen ? '✓' : '·'}</span>
      <span className="lg-val">
        <span className={`lg-opt-label ${chosen ? 'lg-opt-label--chosen' : ''}`}>{label}</span>
        {description && <span className="lg-opt-desc">{description}</span>}
      </span>
    </button>
  )
}

/** Live question waiting for the user's answer; rendered above the composer
 *  while the agent blocks on ask_user. Options submit directly; 'Something
 *  else…' reveals a free-text field. */

/** Route a dictated answer to an ask_user question. Returns the matched
 *  option label, null when nothing matches (transcript is the free-text
 *  answer), or false when the transcript is in a different language than
 *  the labels (a match would not mean what the user thinks it means).
 *
 *  Matching is deliberately forgiving — dictation is lossy: case and
 *  punctuation are ignored, a leading "the" is dropped, and a transcript
 *  that merely CONTAINS an option label counts ("I think option B" → B).
 *  A bare letter ("b", "option b") matches the option at that position.
 *  No substring matching: "no" must never match "Not now".
 *
 *  `whisperLang` (BCP-47-ish code from /api/transcribe) sharpens the gate:
 *  labels are UI strings in one script, so a transcript dictated in a
 *  clearly different language is rejected up front. When absent, the
 *  transcript's own character script stands in. */
export function matchOptionLabel(
  transcript: string,
  labels: string[],
  whisperLang?: string | null,
): string | null | false {
  // #1456 review: strip trailing punctuation and whitespace. The
  // character class must stay single-line: a literal newline inside a
  // regex class is a syntax error in some transforms, and the previous
  // form silently left the '?' on the transcript so an exact prefixed
  // match ("question — label") never fired.
  const t = transcript.trim().toLowerCase().replace(/[.!?,:;]+$/g, '').replace(/\s+$/, '').trim()
  if (!t || labels.length === 0) return null
  const langOf = (s: string) => {
    const letters = s.match(/\p{L}/gu) ?? []
    if (letters.length === 0) return null
    // eslint-disable-next-line no-control-regex -- deliberately coarse latin bucket; control chars in real prose are noise either way.
    const latin = letters.filter((ch) => /[\u0000-\u024F\u1E00-\u1EFF]/u.test(ch)).length
    return latin / letters.length >= 0.6 ? 'latin' : 'other'
  }
  // Languages whose script is decisively not Latin — a transcript in one of
  // these cannot be answering labels written in a Latin script.
  const NON_LATIN = /^(zh|ja|ko|ru|uk|be|bg|sr|mk|ar|he|fa|ur|hi|bn|ta|te|th|km|my|el|ka|hy|yi)/
  let tLang: string | null = null
  if (whisperLang) tLang = NON_LATIN.test(whisperLang) ? 'other' : 'latin'
  const labelLangs = labels.map(langOf)
  const labelsLatin = labelLangs.some((l) => l === 'latin')
  if (tLang === null) tLang = langOf(t) // fall back to the transcript's script
  if (tLang && ((tLang === 'other' && labelsLatin) || (tLang === 'latin' && labelLangs.every((l) => l === 'other'))))
    return false
  const norm = (s: string) =>
    s
      .trim()
      .toLowerCase()
      // #1456 review: keep the em dash - the round router's prefixed
      // labels ("question — label") normalize WITH it, and stripping it
      // here made an exact prefixed transcript fall through to the
      // fuzzy pass (where "? " noise broke the match).
      // #1456 review round 4: apostrophes are invisible to speech -
      // "Owner's choice?" dictated comes back as "the owners choice"
      // or "the owner's choice" alike. Strip them BEFORE the character
      // filter so an apostrophe never breaks the exact pass (the failure
      // routed the transcript through the ordinal pass onto the wrong row).
      .replace(/['\u2018\u2019\u02BC\u02BB\u0022\u201C\u201D]/gu, '')
      .replace(/[^\p{L}\p{N}\s—-]/gu, '')
      .replace(/\s+/g, ' ')
  const normed = labels.map((l) => ({ raw: l, norm: norm(l) }))
  // 1. Exact (normalized) match.
  const exact = normed.find((x) => x.norm === t)
  if (exact) return exact.raw
  // #1456 review: the transcript keeps its punctuation (stripping only
  // the TAIL left the "?" mid-string, e.g. a prefixed "question —
  // label" phrase), so compare against the punctuations-stripped
  // transcript before falling through to the fuzzy passes.
  // #1456 review round 4: tPlain must strip apostrophes too - norm() strips
  // them from the LABEL side, so a transcript keeping its apostrophe never
  // equals the label's normalized form ("owner's choice" vs "owners choice").
  const tPlain = t.replace(/['\u2018\u2019\u02BC\u02BB\u0022\u201C\u201D']/g, '').replace(/[.!?,:;]/g, '').replace(/\s+/g, ' ').trim()
  const exactPlain = normed.find((x) => x.norm === tPlain)
  if (exactPlain) return exactPlain.raw
  // 2. Bare letter / ordinal: "b", "option b", "the second one" → position.
  const ordinals = ['first', 'second', 'third', 'fourth', 'fifth', 'sixth']
  const mLetter = t.match(/^(?:option\s+)?([a-z])$/)
  if (mLetter) {
    const idx = mLetter[1].charCodeAt(0) - 97
    if (idx >= 0 && idx < normed.length) return normed[idx].raw
  }
  const mOrd = t.match(/^(?:the\s+)?(first|second|third|fourth|fifth|sixth)(?:\s+one)?$/)
  if (mOrd) {
    const idx = ordinals.indexOf(mOrd[1])
    if (idx >= 0 && idx < normed.length) return normed[idx].raw
  }
  // 3. Transcript contains a label (≥ 4 chars so "no" can't ride along).
  const contains = normed.find((x) => x.norm.length >= 4 && t.includes(x.norm))
  if (contains) return contains.raw
  // 4. Levenshtein ≤ 1 per word for a single-word label ("Continue" →
  //    "continue" misheard as "continues").
  // #1456 review: exact matches for short words still win - step 3's
  // floor (≥4) skips a short label like "Yes", so the fuzzy pass runs
  // first over the EXACT candidates ("yes" must not become "no" at
  // edit distance 1).
  const exactShort = normed.find((x) => x.norm === t && x.norm.length > 0)
  if (exactShort) return exactShort.raw
  for (const x of normed) {
    if (x.norm.split(' ').length !== 1) continue
    for (const w of t.split(' ')) {
      // #911: a short transcript word can ride along at edit distance 1
      // inside a longer utterance ("now write the file" -> "No"), exactly
      // what step 3's length floor was written to prevent. Keep exact
      // matches for short words ("no" said plainly); drop only the fuzzy
      // ones from short noisy words so they fall through to the free-text
      // answer path.
      if (w.length < 4 && w !== x.norm) continue
      if (levenshtein(w, x.norm) <= 1) return x.raw
    }
  }
  return null
}

/** #1456 review round 4: parse the router's serialized pair ("row:<n>|label:<text>")
 *  back into {row, label}. Returns null for a plain transcript (the card
 *  then resolves it itself through resolveRoundHit). */
export function parseRoundPair(s: string): { row: number; label: string } | null {
  const m = /^row:(\d+)\|label:(.*)$/.exec(s)
  if (!m) return null
  const row = Number(m[1])
  if (!Number.isInteger(row) || row < 0) return null
  return { row, label: m[2] }
}

/** #1456 review round 4: resolve a dictated transcript to a ROW + LABEL
 *  pair for a round card. Two passes:
 *  - the prefixed pass ("question — label"): the question prefix up to
 *    the FIRST em dash names the row, so a shared label pins its row
 *    exactly and a question that CONTAINS " — " never breaks a split;
 *  - the bare pass ("Myself"): pins the row only when the label is unique
 *    across the round - a shared label is ambiguous and resolves to null.
 *  Returns null when the transcript is not a clean pick; the caller
 *  decides between staging it as free text or refusing to approve.
 *
 *  #1456 review round 5: an ORDINAL transcript ("the fourth one") names a
 *  POSITION across the round's flattened (question, label) pairs, not a
 *  label text. matchOptionLabel returns only label TEXT, which collapses
 *  repeated labels onto their first occurrence - so the ordinal is
 *  resolved from the transcript directly, never by re-finding the matched
 *  label text. */
export function resolveRoundHit(
  text: string,
  rows: Array<{ question: string; options: Array<{ label: string; description?: string }> }>,
): { row: number; label: string } | null {
  const allLabels = rows.flatMap((q) => q.options.map((o) => `${q.question} — ${o.label}`))
  const prefixed = matchOptionLabel(text, allLabels)
  if (typeof prefixed === 'string' && prefixed.includes(' — ')) {
    // #1456 review round 4: split at the LAST em dash - a question that
    // CONTAINS " — " would break the first-dash split (the label half
    // would carry the rest of the question).
    const sep = prefixed.lastIndexOf(' — ')
    const qPrefix = prefixed.slice(0, sep)
    const label = prefixed.slice(sep + 3)
    // #1456 review round 5: an ordinal ("the fourth one") names a POSITION
    // across the round's flattened (question, label) pairs, not a label
    // text - and matchOptionLabel only returns label TEXT, which collapses
    // repeated labels onto their first occurrence (findIndex), routing the
    // counted position to the wrong row. The position is resolved directly
    // from the transcript here; the row identity is exact.
    // #1456 review round 6: the same position grammar covers the bare
    // letter / "option X" form ("option d" = position 4). matchOptionLabel's
    // bare-letter pass returns label TEXT too, so the letter is re-read
    // from the transcript and resolved by counted position here - never by
    // re-finding the matched label text.
    const tOrd = text.trim().toLowerCase().replace(/[.!?,:;]+$/g, '').replace(/\s+$/, '').trim()
    const mOrdinal = tOrd.match(/^(?:the\s+)?(first|second|third|fourth|fifth|sixth)(?:\s+one)?$/)
    const mLetterPos = tOrd.match(/^(?:option\s+)?([a-z])$/)
    const ordinals = ['first', 'second', 'third', 'fourth', 'fifth', 'sixth']
    let pos = -1
    if (mOrdinal) pos = ordinals.indexOf(mOrdinal[1])
    else if (mLetterPos) pos = mLetterPos[1].charCodeAt(0) - 97
    if (pos >= 0 && pos < allLabels.length) {
      // Map the counted position to its row through each row's OWN
      // option count (rows may carry different option counts - a flat
      // pos/2 would miscount).
      let row = -1
      let acc = 0
      for (let i = 0; i < rows.length; i++) {
        acc += rows[i].options.length
        if (pos < acc) { row = i; break }
      }
      if (row >= 0) {
        // #1456 review round 7: recover the label from the row's OWN
        // option list. Slicing the flattened string at its first — breaks
        // when the QUESTION contains an em dash ("Test — the
        // harness?" + "No" -> "the harness? — No"); the row's options
        // carry the label verbatim.
        const inRowPos = pos - (acc - rows[row].options.length)
        return { row, label: rows[row].options[inRowPos].label }
      }
    }
    // Non-positional: the pair's row identity by text. #1456 review
    // round 6: the split is only trusted when the label half is an actual
    // label of the named row - a question CONTAINING " — " (e.g.
    // "Test — the harness?" + label "No") splits into a label that is no
    // row's label ("the harness? — No"); such a split is rejected and the
    // bare pass below decides (a unique bare label pins its row, an
    // ambiguous one resolves to null), instead of the card submitting the
    // question fragment.
    const idx = rows.findIndex(
      (q) => q.question === qPrefix && q.options.some((o) => o.label === label),
    )
    if (idx >= 0) return { row: idx, label }
  }
  const allBare = rows.flatMap((q) => q.options.map((o) => o.label))
  const bare = matchOptionLabel(text, allBare)
  if (typeof bare === 'string') {
    const hits = rows
      .map((q, i) => (q.options.some((o) => o.label === bare) ? i : -1))
      .filter((i) => i >= 0)
    if (hits.length === 1) return { row: hits[0], label: bare }
  }
  return null
}

function levenshtein(a: string, b: string): number {
  if (a === b) return 0
  const m = a.length
  const n = b.length
  if (!m || !n) return Math.max(m, n)
  let prev = Array.from({ length: n + 1 }, (_, i) => i)
  for (let i = 1; i <= m; i++) {
    const cur = [i]
    for (let j = 1; j <= n; j++) {
      cur[j] = Math.min(
        prev[j] + 1,
        cur[j - 1] + 1,
        prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1),
      )
    }
    prev = cur
  }
  return prev[n]
}

// AskUserCard: uses shared useCardSubmit with custom remote send
function AskUserCard({ pending, remote }: { pending: PendingQuestion; remote?: { hostId: string; conversationId: string } }) {
  const conversationId = useAgent((s) => s.conversationId)
  const setPendingQuestion = useAgent((s) => s.setPendingQuestion)
  const sendAnswer = (text: string): Promise<unknown> => {
    return remote
      ? submitRemoteAnswer(remote.hostId, remote.conversationId, pending.callId, text)
      : conversationId === null
        ? Promise.reject(new Error('no conversation'))
        : submitAnswer(conversationId, pending.callId, text)
  }

  const { customOpen, setCustomOpen, custom, setCustom, submitting, err, respond } = useCardSubmit(
    pending.callId,
    () => setPendingQuestion((q) => (q && q.callId === pending.callId ? null : q)),
    sendAnswer,
    // #1056: a 409 means the asking run is gone - retire the card.
    () => setPendingQuestion((q) => (q && q.callId === pending.callId ? null : q))
  )
  const [voiceSeeded, setVoiceSeeded] = useState(false)

  useVoiceAnswer('yaah-answer-ask', pending.callId, submitting, (ans) => {
    const labels = pending.options.map((o) => o.label)
    const picked = matchOptionLabel(ans, labels)
    if (picked) {
      respond(picked)
    } else {
      setCustomOpen(true)
      setCustom(ans)
      setVoiceSeeded(true)
    }
  })

  return (
    <ApprovalCardShell color="orange" icon="▾" title="agent asks" sub="#live · pick an answer" err={err}>
      <div className="lg-sheet" style={{ maxHeight: '40vh', overflowY: 'auto' }}>
        {/* Question annotation lives only on the remote card: the local
            transcript already renders pending.question above the composer
            (#113), and the remote transcript carries no annotation — one
            question surface per transcript (ledger redesign, 2026-11-05). */}
        {remote && (
          <div className="lg-row">
            <span aria-hidden="true" className="lg-key">Q</span>
            <p className="lg-val lg-val--q">{pending.question}</p>
          </div>
        )}
        {pending.options.map((o, i) => (
          <AskOptionRow
            key={i}
            label={o.label}
            description={o.description}
            disabled={submitting}
            onClick={() => respond(o.label)}
          />
        ))}
        {!customOpen && (
          <button
            className="lg-row lg-row--else"
            disabled={submitting}
            onClick={() => setCustomOpen(true)}
          >
            <span aria-hidden="true" className="lg-key lg-key--faint">…</span>
            <span className="lg-val lg-else">Something else…</span>
          </button>
        )}
        {customOpen && (
          <FreeTextAnswer
            custom={custom}
            setCustom={setCustom}
            submitting={submitting}
            submit={respond}
            placeholder={voiceSeeded ? 'Voice answer staged — edit or Send' : 'Type your own answer…'}
            sendColor="orange"
            inputClassName={voiceSeeded ? 'qa-voice-staged' : ''}
            onEdit={() => setVoiceSeeded(false)}
          />
        )}
      </div>
    </ApprovalCardShell>
  )
}

/** #1456 (ez-grill, Variation C): the whole grilling round on ONE card.
 *  Every question row shows only the recommended answer (label + trade-off);
 *  clicking a row pushes its options open INLINE under it (no flyout); a
 *  swapped pick carries the amber `picked` badge and moves the row tick;
 *  the footer counts changed rows and Enter approves the whole round - one
 *  submit returns every answer (the backend's ask_round wait). */
export function AskRoundCard({ pending, remote }: { pending: PendingQuestion; remote?: { hostId: string; conversationId: string } }) {
  const conversationId = useAgent((s) => s.conversationId)
  const setPendingQuestion = useAgent((s) => s.setPendingQuestion)
  const sendAnswer = (text: string): Promise<unknown> => {
    return remote
      ? submitRemoteAnswer(remote.hostId, remote.conversationId, pending.callId, text)
      : conversationId === null
        ? Promise.reject(new Error('no conversation'))
        : submitAnswer(conversationId, pending.callId, text)
  }
  // One submit state for the whole card (the round submits once).
  const [submitting, setSubmitting] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const rows = pending.round ?? []
  // Per-row state: the chosen answer label (pre-filled with the
  // recommendation), the expanded row index, and the free-text rows.
  const [picks, setPicks] = useState<Array<string | null>>(() =>
    rows.map((q) => resolveRecommended(q) ?? null),
  )
  const [openIdx, setOpenIdx] = useState<number | null>(null)
  // #1456 review: custom drafts are PER QUESTION (a Map keyed by row
  // index), not card-wide - a draft typed under question 1 must not
  // follow focus to question 2 and get Set onto the wrong row.
  const [customFor, setCustomFor] = useState<Map<number, string>>(new Map())
  // #1456 review round 4: the router's resolved PAIR (row index + label)
  // for the voice answer it dispatched - the card pins the row DIRECTLY
  // from it and never re-matches the transcript. Cleared whenever the
  // user edits that row by hand (the pin is stale then).
  const [roundPin, setRoundPin] = useState<{ row: number; label: string } | null>(null)
  // #1477 review re-check: the stale-picks race closed at the listener.
  // The approve listener re-subscribes only after the React commit (its
  // effect deps carry `picks`); the composer's setTimeout(0) macrotask
  // can fire BEFORE that commit, so a stale subscription used to read
  // the pre-dictation picks and submit them. picksRef is written IN the
  // dictate pass (setPicksApplied), so even an approve dispatched inside
  // the applied report's own tick reads the FRESH picks. Render still
  // reads `picks` state; the ref is the listener's source of truth.
  const picksRef = useRef<Array<string | null>>(picks)
  const setPicksApplied = (next: Array<string | null>) => {
    picksRef.current = next
    setPicks(next)
  }
  // #1456 review round 4: an ambiguous shared bare label sets this - the
  // round refuses to approve until the user disambiguates (a hand pick,
  // a prefixed dictation, or a typed answer clears it).
  const [ambiguousFor, setAmbiguousFor] = useState<string | null>(null)
  const custom = openIdx !== null ? customFor.get(openIdx) : undefined

  const changedCount = rows.reduce(
    (n, q, i) => {
      const rec = resolveRecommended(q)
      const pick = picks[i]
      return n + (pick !== null && pick !== rec ? 1 : 0)
    },
    0,
  )

  const approve = () => {
    if (submitting) return
    // #1477 review re-check: read the picks through the ref (written in
    // the dictation's own pass), so even a stale-subscription approve
    // submits the applied answer - the race window is closed at the
    // listener, not just bridged by the composer's macrotask.
    const cur = picksRef.current
    // Every row must carry an answer; an untouched row without a
    // recommendation blocks the approve (the model should always
    // recommend, so this is the model-failure path).
    for (let i = 0; i < rows.length; i++) {
      if (cur[i] === null) {
        setErr(`question ${i + 1} has no answer yet - pick one`)
        setOpenIdx(i)
        return
      }
    }
    // #1456 review round 4: a pinned voice answer whose row still shows
    // no pick means the round never resolved it - never approve past it.
    if (roundPin !== null && cur[roundPin.row] === null) {
      setErr(`"${roundPin.label}" needs a row - pick one or say the question and the answer`)
      setOpenIdx(roundPin.row)
      return
    }
    // #1456 review round 4: an ambiguous shared label was dictated - the
    // round does not know which row it answered; refuse until the user
    // disambiguates (the composer's Enter must not submit the picks).
    if (ambiguousFor !== null) {
      setErr(`"${ambiguousFor}" answers more than one question - say the question and the answer, or pick a row`)
      return
    }
    setErr(null)
    setSubmitting(true)
    const payload = JSON.stringify(
      rows.map((q, i) => {
        const rec = resolveRecommended(q)
        const answer = cur[i] as string
        return { question: q.question, answer, changed: answer !== rec }
      }),
    )
    sendAnswer(payload)
      .then(() => {
        setSubmitting(false)
        setRoundPin(null)
        setPendingQuestion((q) => (q && q.callId === pending.callId ? null : q))
      })
      .catch((e) => {
        const msg = e instanceof Error ? e.message : String(e)
        // #1056 discipline: a 409 means the asking run is gone - retire.
        if (/^409\s*:/.test(msg)) {
          setSubmitting(false)
          setRoundPin(null)
          setPendingQuestion((q) => (q && q.callId === pending.callId ? null : q))
          return
        }
        setErr(msg)
        setSubmitting(false)
      })
  }

  // Voice: the router resolves the transcript to a ROW + LABEL pair and
  // dispatches the pair (#1456 review round 4); the card pins that pair
  // directly - no re-matching in the card (an em-dash question or an
  // apostrophe in either text can never break a split). A transcript
  // that matched nothing stages into row 0's free-text draft.
  useVoiceAnswer('yaah-answer-ask', pending.callId, submitting, (ans) => {
    const pair = parseRoundPair(ans) ?? resolveRoundHit(ans, rows)
    if (pair) {
      setRoundPin(pair)
      setAmbiguousFor(null)
      // #1477: the voice-apply path is a picks writer too - it must go
      // through setPicksApplied so the ref stays fresh for the approve
      // listener (a raw setPicks left the ref at the pre-voice picks and
      // a later approve submitted them).
      setPicksApplied(picksRef.current.map((p, i) => (i === pair.row ? pair.label : p)))
      setCustomFor((prev) => { const m = new Map(prev); m.delete(pair.row); return m })
      setOpenIdx(pair.row)
      return
    }
    // Unmatched transcript: stage into row 0's draft (the voice
    // answer carries no row identity; the user sees it under the
    // first row and can Set it there).
    setRoundPin(null)
    setOpenIdx(0)
    setCustomFor((prev) => new Map(prev).set(0, ans))
  })

  // #1456 review: a dictated transcript can only ever match ONE row,
  // so the card owns applying it (per-question drafts + the matched
  // pick), then reports back so the composer's Enter path can approve
  // only once the card actually reflects the answer. Returns false when
  // the transcript is NOT a resolved pick (no match, or a shared label
  // that names more than one row) - the caller must NOT approve then:
  // the existing picks would submit in the transcript's place.
  const applyDictated = (text: string): boolean => {
    // #1456 review round 4: the router carries the matched PAIR as a row
    // index + label (resolveRoundHit), so the card pins the row directly
    // and never re-matches a transcript string.
    const pair = parseRoundPair(text) ?? resolveRoundHit(text, rows)
    if (pair) {
      setRoundPin(pair)
      setAmbiguousFor(null)
      setPicksApplied(picksRef.current.map((p, i) => (i === pair.row ? pair.label : p)))
      setCustomFor((prev) => { const m = new Map(prev); m.delete(pair.row); return m })
      setOpenIdx(pair.row)
      return true
    }
    // A bare label that names MORE THAN ONE row is ambiguous: the round
    // cannot know which row the user meant, so nothing is applied and
    // the composer must not approve (#1456 review round 4 - staging it
    // as row 1's draft would submit the existing picks as the answer).
    const allBare = rows.flatMap((q) => q.options.map((o) => o.label))
    const bare = matchOptionLabel(text, allBare)
    if (typeof bare === 'string' && allBare.filter((l) => l === bare).length > 1) {
      setErr(`"${bare}" answers more than one question - say the question and the answer, or pick a row`)
      setAmbiguousFor(bare)
      return false
    }
    // Nothing matched: the transcript stays in the composer untouched
    // and Enter does not approve (the composer keeps it visible so the
    // user can edit it into an option label or a question).
    return false
  }

  // The composer's Enter dispatches this while the round card is up
  // (the composer owns the global key handling; the card owns the
  // approve). A focus inside the free-text input keeps its own Enter.
  useEffect(() => {
    const onDictate = (e: Event) => {
      const { callId, text, requestId } =
        (e as CustomEvent<{ callId: string; text: string; requestId: number }>).detail ?? {}
      if (callId !== pending.callId) return
      const applied = applyDictated(text)
      // Report back on the next tick: the composer's approve listener
      // re-subscribes with fresh picks only after this render.
      queueMicrotask(() => {
        window.dispatchEvent(
          new CustomEvent('yaah-round-dictated', {
            detail: { callId: pending.callId, requestId, applied },
          }),
        )
      })
    }
    window.addEventListener('yaah-round-dictate', onDictate)
    return () => window.removeEventListener('yaah-round-dictate', onDictate)
    // eslint-disable-next-line react-hooks/exhaustive-deps
    // rows is a fresh array identity per render - depending on it would
    // re-subscribe (and churn) every render; the listener reads the
    // closure fresh each subscribe anyway.
  }, [pending.callId])
  useEffect(() => {
    const onApprove = (e: Event) => {
      const { callId } = (e as CustomEvent<{ callId: string }>).detail ?? {}
      if (callId === pending.callId) approve()
    }
    window.addEventListener('yaah-round-approve', onApprove)
    return () => window.removeEventListener('yaah-round-approve', onApprove)
    // approve closes over the current picks/rows; re-subscribing on
    // every state change keeps the listener honest. ambiguousFor is in
    // the deps too: the ambiguous dictation's guard must be live by the
    // time the composer's approve arrives (#1456 review round 4).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pending.callId, picks, rows, submitting, ambiguousFor])

  return (
    <ApprovalCardShell
      color="orange"
      icon="▾"
      title="grill round"
      sub={`#live · ${rows.length} question${rows.length === 1 ? '' : 's'} · pick, then approve`}
      err={err}
    >
      {/* #1456 review: card-level Enter approves the round - Enter on a
          focused question row otherwise only toggles that row. The
          free-text input stops propagation (its Enter sets the typed
          answer); button rows keep their native activation (focusing a
          row to open its options is a deliberate user action). Enter
          approves from anywhere else in the card. */}
      <div
        className="lg-sheet"
        style={{ maxHeight: '40vh', overflowY: 'auto' }}
        onKeyDown={(e) => {
          if (e.key !== 'Enter' || submitting) return
          const t = e.target as HTMLElement
          if (t.closest('.lg-inputrow') || t.closest('button')) return
          e.preventDefault()
          approve()
        }}
      >
        {rows.map((q, i) => {
          const rec = resolveRecommended(q)
          const pick = picks[i]
          const changed = pick !== null && pick !== rec
          return (
            <div key={i}>
              <button
                className={`lg-row ${disabledCls(submitting)}`}
                disabled={submitting}
                onClick={() => setOpenIdx(openIdx === i ? null : i)}
                aria-expanded={openIdx === i}
              >
                <span aria-hidden="true" className={`lg-key ${pick !== null ? 'lg-key--chosen' : ''}`}>
                  {pick !== null ? '✓' : '·'}
                </span>
                <span className="lg-val">
                  <span className="lg-opt-label">{q.question}</span>
                  {pick !== null && (
                    <span className="lg-opt-desc">
                      {pick}
                      {changed && <span className="lg-picked-badge">picked</span>}
                    </span>
                  )}
                </span>
                {openIdx !== i && q.options.length > 0 && (
                  <span aria-hidden="true" className="lg-round-more">+{q.options.length} ›</span>
                )}
              </button>
              {openIdx === i && (
                <div className="lg-round-options">
                  {q.options.map((o, j) => (
                    <AskOptionRow
                      key={j}
                      label={o.label}
                      description={o.description}
                      chosen={picks[i] === o.label}
                      disabled={submitting}
                      onClick={() => {
                        // #1477 review re-check: through the ref writer so a
                        // hand pick is also fresh to a same-tick approve.
                        setPicksApplied(picksRef.current.map((p, k) => (k === i ? o.label : p)))
                        setCustomFor((prev) => { const m = new Map(prev); m.delete(i); return m })
                        // #1456 review round 4: a hand pick supersedes the voice pin
                        // and resolves any ambiguous dictation.
                        setRoundPin((pin) => (pin && pin.row === i ? null : pin))
                        setAmbiguousFor(null)
                      }}
                    />
                  ))}
                  {custom === undefined && (
                    <button
                      className="lg-row lg-row--else"
                      disabled={submitting}
                      onClick={() => setCustomFor((prev) => new Map(prev).set(i, ''))}
                    >
                      <span aria-hidden="true" className="lg-key lg-key--faint">…</span>
                      <span className="lg-val lg-else">Type your own answer…</span>
                    </button>
                  )}
                  {custom !== undefined && (
                    <div className="lg-inputrow">
                      <span aria-hidden="true" className="lg-key lg-key--faint">✎</span>
                      <input
                        autoFocus
                        className="lg-input"
                        placeholder="Type your own answer…"
                        value={custom}
                        onChange={(e) => {
                          const v = e.target.value
                          setCustomFor((prev) => new Map(prev).set(i, v))
                        }}
                        onKeyDown={(e) => {
                          // The free-text input keeps its own Enter
                          // (set the typed answer); it must not bubble
                          // into the card-level approve.
                          e.stopPropagation()
                          if (e.key === 'Enter' && custom.trim()) {
                            e.preventDefault()
                            setPicksApplied(picksRef.current.map((p, k) => (k === i ? custom.trim() : p)))
                            setCustomFor((prev) => { const m = new Map(prev); m.delete(i); return m })
                            // #1456 review round 4: a hand-set answer supersedes the voice pin
                            // and resolves any ambiguous dictation.
                            setRoundPin((pin) => (pin && pin.row === i ? null : pin))
                            setAmbiguousFor(null)
                          }
                        }}
                      />
                      <button
                        className="lg-send lg-send--orange"
                        disabled={!custom.trim() || submitting}
                        onClick={() => {
                          setPicksApplied(picksRef.current.map((p, k) => (k === i ? custom.trim() : p)))
                          setCustomFor((prev) => { const m = new Map(prev); m.delete(i); return m })
                          // #1456 review round 4: a hand-set answer supersedes the voice pin
                          // and resolves any ambiguous dictation.
                          setRoundPin((pin) => (pin && pin.row === i ? null : pin))
                          setAmbiguousFor(null)
                        }}
                      >
                        Set
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>
          )
        })}
        <div className="lg-round-footer">
          <span className="lg-round-hint">
            {/* #1456 review round 4: the pinned voice answer names the row
                it waits on, so an unresolved dictation is visible, not silent. */}
            {roundPin !== null && picks[roundPin.row] === null
              ? `voice: "${roundPin.label}" needs a row - pick one or say the question and the answer`
              : changedCount > 0
                ? `${changedCount} of ${rows.length} changed · enter = approve round`
                : `enter = approve round`}
          </span>
          {/* Enter approves the round while the card is up, even with the
              focus in the composer or an option row (the mockup's contract:
              "enter = approve round"). A focus inside the free-text input
              keeps its own Enter (set the typed answer). */}
          <button
            className="lg-send lg-send--orange"
            disabled={submitting}
            onClick={approve}
          >
            {submitting ? '…' : `approve all ${rows.length}`}
          </button>
        </div>
      </div>
    </ApprovalCardShell>
  )
}

function disabledCls(submitting: boolean): string {
  return submitting ? '' : 'cursor-pointer'
}
/** Live approval card: a tool call blocked by the access-mode gate (ask
 *  mode). Approve executes it, Deny returns an error to the model; typed
 *  text denies with that text as guidance. Plan mode reuses this card with
 *  the plan-exit chip. Voice answers ride the same 'yaah-answer-ask' event
 *  (labels are option rows like any ask_user card). */
function ApprovalCard({ approval }: { approval: PendingApproval }) {
  const setPendingApproval = useAgent((s) => s.setPendingApproval)
  const { customOpen, setCustomOpen, custom, setCustom, submitting, err, respond } = useCardSubmit(
    approval.callId,
    () => setPendingApproval((a) => (a && a.callId === approval.callId ? null : a)),
    undefined,
    // #1056: a 409 means the asking run is gone - retire the card.
    () => setPendingApproval((a) => (a && a.callId === approval.callId ? null : a))
  )

  // Plan-mode exit lives in the status strip (PlanExitButton): plan mode
  // never holds a pending approval — blocked calls fail immediately and the
  // model presents its plan as text, so there is no card to hang the exit on.
  useVoiceAnswer('yaah-answer-ask', approval.callId, submitting, (ans) => {
    const norm = ans.trim().toLowerCase()
    if (norm === 'approve' || norm === 'yes' || norm === 'ok' || norm === 'approve it' || norm === 'allow') {
      respond('approve')
    } else if (norm === 'deny' || norm === 'no' || norm === 'deny it' || norm === 'reject' || norm === 'stop') {
      respond('deny')
    } else {
      respond(ans)
    }
  })

  const summary = (() => {
    const a = approval.args ?? {}
    switch (approval.tool) {
      case 'bash':
      case 'powershell':
        return pickArg(a, 'command')
      case 'write_file':
      case 'create_file':
        return pickArg(a, 'path', 'file_path')
      case 'edit_file':
        return pickArg(a, 'path', 'file_path')
      case 'delete_file':
      case 'move_file':
        return pickArg(a, 'path', 'src', 'dst')
      case 'git_commit':
        return pickArg(a, 'message')
      case 'git_push':
      case 'git_pull':
        return `${approval.tool === 'git_push' ? 'push' : 'pull'} ${pickArg(a, 'remote') || 'origin'}`
      default: {
        const kv = Object.entries(a)
          .filter(([, v]) => typeof v === 'string' && v.length < 80)
          .slice(0, 2)
          .map(([k, v]) => `${k}=${v}`)
          .join(' ')
        return kv
      }
    }
  })()

  const commandLike = approval.tool === 'bash' || approval.tool === 'powershell'
  const MUTATING_TOOLS = new Set(['bash', 'powershell', 'edit_file', 'write_file', 'git_push', 'delete_file', 'move_file'])
  const mutating = MUTATING_TOOLS.has(approval.tool)
  const approvalWorkspace = useAgent((s) => s.workspace)

  return (
    <ApprovalCardShell color="orange" icon="▾" title="approval needed" sub={`#${approval.tool}`} err={err}>
      <div className="lg-sheet">
        <div className="lg-row">
          <span aria-hidden="true" className="lg-key lg-key--faint">tool</span>
          <p className="lg-val lg-val--tool">
            {approval.tool}
            {summary && <span className="lg-val--mono"> · {summary}</span>}
          </p>
        </div>
        {approvalWorkspace && commandLike && (
          <div className="lg-row">
            <span aria-hidden="true" className="lg-key lg-key--faint">cwd</span>
            <p className="lg-val lg-val--mono">{approvalWorkspace || 'workspace root'}</p>
          </div>
        )}
        {commandLike && (
          <div className="lg-row">
            <span aria-hidden="true" className="lg-key lg-key--faint">$</span>
            <pre className="lg-pre terminal-text lg-val">{String(approval.args?.command ?? '')}</pre>
          </div>
        )}
      </div>
      <div className="lg-actions">
        <button
          className={`lg-btn ${mutating ? 'lg-btn--danger' : 'lg-btn--primary'}`}
          disabled={submitting}
          onClick={() => respond('approve')}
        >
          {submitting ? '…' : mutating ? '✚ Approve — runs shell / writes files' : '▶ Approve'}
        </button>
        <button
          className="lg-btn lg-btn--ghost"
          disabled={submitting}
          onClick={() => respond('deny')}
        >
          Deny
        </button>
      </div>
      {!customOpen ? (
        <button className="lg-inputrow" style={{ width: '100%' }} disabled={submitting} onClick={() => setCustomOpen(true)}>
          <span aria-hidden="true" className="lg-key lg-key--faint">…</span>
          <span className="lg-val lg-else">Deny with a note…</span>
        </button>
      ) : (
        <FreeTextAnswer
          custom={custom}
          setCustom={setCustom}
          submitting={submitting}
          submit={respond}
          placeholder="Why deny? Sent to the model as guidance…"
          sendColor="blue"
        />
      )}
    </ApprovalCardShell>
  )
}

/** Live exit_plan card: the agent's plan blocked the run under plan mode.
 *  Approve & run flips the access mode to full (the backend does the same
 *  save before resuming) and the SAME turn continues into execution; typed
 *  text is a change request — plan mode stays on and the model revises. */
function PlanApprovalCard({ pending }: { pending: PendingPlanApproval }) {
  const setPendingPlanApproval = useAgent((s) => s.setPendingPlanApproval)
  const setAccessMode = useAgent((s) => s.setAccessMode)

  const { customOpen, setCustomOpen, custom, setCustom, submitting, err, respond } = useCardSubmit(
    pending.callId,
    (answer) => {
      setPendingPlanApproval((p) => (p && p.callId === pending.callId ? null : p))
      if (answer !== 'approve') return
      // The backend already saved access_mode=full before unblocking the run;
      // mirror it into the store so the UI follows immediately. Approve-only
      // and success-only: a failed submit must not flip the mode (pre-#667
      // behavior, restored during review of #667).
      setAccessMode('full')
      window.dispatchEvent(new CustomEvent('yaah-access-mode-changed', { detail: { mode: 'full' } }))
    },
    undefined,
    // #1056: a 409 means the asking run is gone - retire the card.
    () => setPendingPlanApproval((p) => (p && p.callId === pending.callId ? null : p))
  )

  // Push-to-talk routing: PTT release dispatches 'yaah-answer-plan' (its own
  // event — the ask/approval cards answer a different vocabulary). "Approve"
  // wording approves; anything else becomes change-request feedback.
  useVoiceAnswer('yaah-answer-plan', pending.callId, submitting, (ans) => {
    if (ans === 'approve') respond('approve')
    else respond(ans)
  })

  return (
    <ApprovalCardShell color="sky" icon="▾" title="plan ready" sub="#exit_plan · approve to run" err={err}>
      <div className="lg-plan">
        <AgentMarkdown content={pending.plan} />
      </div>
      <div className="lg-actions">
        <button
          className="lg-btn lg-btn--primary"
          disabled={submitting}
          onClick={() => respond('approve')}
        >
          {submitting ? '…' : '▶ Approve & run'}
        </button>
        {!customOpen && (
          <button
            className="lg-btn lg-btn--ghost"
            disabled={submitting}
            onClick={() => setCustomOpen(true)}
          >
            Request changes
          </button>
        )}
      </div>
      {customOpen && (
        <FreeTextAnswer
          custom={custom}
          setCustom={setCustom}
          submitting={submitting}
          submit={respond}
          placeholder="What should change? Sent to the model as feedback…"
          sendColor="sky"
        />
      )}
    </ApprovalCardShell>
  )
}
/** Answered ask_user call as it appears in the trace/history. */
function AskUserTrace({ tc }: { tc: ToolCall }) {
  const args = (tc.args ?? {}) as {
    question?: string
    options?: unknown
  }
  const result = (tc.result ?? {}) as { answer?: string | null; note?: string }
  const answer = typeof result.answer === 'string' && result.answer ? result.answer : null
  // #564 follow-up: the SAVED path. #564 normalized the live pending-question
  // and tape ingestion points, but this renderer reads a call's args straight
  // from the transcript, where `?? []` only catches null/undefined. A model
  // that double-encodes the options as a JSON string sails into `.map` and
  // throws mid-render — and because the row is persisted, every reload threw
  // again: the ErrorBoundary's Reload button looped. Normalize here too.
  const options = normalizeAskOptions(args.options)
  return (
    <div>
      <div className="lg-row">
        <span aria-hidden="true" className="lg-key">Q</span>
        <p className="lg-val lg-val--q">{args.question ?? ''}</p>
      </div>
      {options.map((o, i) => (
        <AskOptionRow
          key={i}
          label={o.label}
          description={o.description}
          chosen={answer !== null && o.label === answer}
          disabled
        />
      ))}
      {answer !== null && !options.some((o) => o.label === answer) && (
        <AskOptionRow label={answer} chosen disabled />
      )}
      {answer === null && (
        <div className="lg-row">
          <span aria-hidden="true" className="lg-key lg-key--faint">…</span>
          <p className="lg-val lg-val--mono">{result.note ?? 'not answered'}</p>
        </div>
      )}
    </div>
  )
}

/** #1456: an answered ask_round call as it appears in the trace/history -
 *  one row per question, the answer carrying the amber `picked` badge when
 *  it differs from the model's recommendation. */
function AskRoundTrace({ tc }: { tc: ToolCall }) {
  const args = (tc.args ?? {}) as { questions?: unknown }
  const result = (tc.result ?? {}) as {
    answers?: Array<{ question?: string; answer?: string; changed?: boolean }> | null
    note?: string
    answer?: string | null
  }
  const questions = normalizeRoundQuestions(args.questions)
  const answers = Array.isArray(result.answers) ? result.answers : null
  if (answers === null) {
    // Not answered (run stopped / scheduled skip) - or a payload that did
    // not parse (the backend rode the raw string through as `answer`).
    const raw = typeof result.answer === 'string' && result.answer ? result.answer : null
    return (
      <div>
        {questions.map((q, i) => (
          <div className="lg-row" key={i}>
            <span aria-hidden="true" className="lg-key">Q</span>
            <p className="lg-val lg-val--q">{q.question}</p>
          </div>
        ))}
        <div className="lg-row">
          <span aria-hidden="true" className="lg-key lg-key--faint">…</span>
          <p className="lg-val lg-val--mono">{raw ?? result.note ?? 'not answered'}</p>
        </div>
      </div>
    )
  }
  return (
    <div>
      {questions.map((q, i) => {
        // #1456 review: associate by POSITION, not question text - the
        // schema and normalizer permit repeated question text, and a
        // find() by text would show the FIRST row's answer (and changed
        // badge) on every identical row. The submit payload is built
        // row-by-row, so positions always align.
        const row = answers[i]
        const answer = row && typeof row.answer === 'string' ? row.answer : null
        const changed = Boolean(row?.changed)
        const rec = resolveRecommended(q)
        return (
          <div key={i}>
            <div className="lg-row">
              <span aria-hidden="true" className={`lg-key ${answer !== null ? 'lg-key--chosen' : ''}`}>
                {answer !== null ? '✓' : '·'}
              </span>
              <p className="lg-val lg-val--q">
                {q.question}
                {answer !== null && (
                  <span className="lg-opt-desc">
                    {answer}
                    {changed && <span className="lg-picked-badge">picked</span>}
                  </span>
                )}
                {answer === null && rec !== undefined && (
                  <span className="lg-opt-desc">no answer (recommended: {rec})</span>
                )}
              </p>
            </div>
          </div>
        )
      })}
    </div>
  )
}

/** Icon + color identity per tool, so rows read at a glance. */
function toolGlyph(name: string): string {
  if (name === 'ask_user' || name === 'ask_round') return '?'
  if (name === 'exit_plan') return '▸'
  if (name === 'spawn_agent') return '⧉'
  if (name === 'read_file') return '▤'
  if (name === 'search_files') return '⌕'
  if (name === 'bash' || name === 'powershell') return '❯'
  if (name === 'edit_file') return '✎'
  if (name === 'write_file') return '✚'
  if (name === 'web_search') return '⌕'
  if (name === 'web_fetch') return '☰'
  if (name === 'view_image') return '▣'
  if (name.startsWith('memory_')) return '⌘'
  if (name === 'compact_history') return '⇥'
  return '⚙'
}

function toolGlyphColor(name: string): string {
  if (name === 'ask_user' || name === 'ask_round') return 'text-orange-400'
  if (name === 'exit_plan') return 'text-sky-400'
  if (name === 'spawn_agent') return 'text-fuchsia-400'
  if (name === 'read_file') return 'text-sky-400'
  if (name === 'search_files') return 'text-violet-400'
  if (name === 'bash') return 'text-emerald-400'
  if (name === 'powershell') return 'text-blue-400'
  if (name === 'web_search' || name === 'web_fetch') return 'text-cyan-400'
  if (name === 'view_image') return 'text-pink-400'
  if (name === 'edit_file' || name === 'write_file') return 'text-amber-400'
  if (name.startsWith('memory_')) return 'text-lime-400'
  if (name === 'compact_history') return 'text-violet-400'
  return 'text-zinc-400'
}

/** Pick the first truthy string value from obj among the given keys. */
function pickArg(obj: Record<string, unknown>, ...keys: string[]): string | undefined {
  for (const k of keys) {
    const v = obj[k]
    if (typeof v === 'string' && v && v.trim()) return v
  }
  return undefined
}

/** Short human target for a call: the file, query, or command it acts on. */
function toolTarget(tc: ToolCall): string {
  const a = (tc.args ?? {}) as Record<string, unknown>
  const t = (pickArg(a, 'path', 'file_path', 'query', 'pattern', 'command', 'url', 'question',
    ...(tc.name ?? '').startsWith('memory_') ? ['name'] : []) ?? '')
    .replace(/\s+/g, ' ')
    .trim()
  return t.length > 48 ? t.slice(0, 48) + '…' : t
}

/** One compact chip: glyph + name + target, counting while the call runs. */
type TickerToolCall = Pick<ToolCall, 'id' | 'name' | 'args' | 'result' | 'startedAt' | 'finishedAt' | 'durationMs'>

function ToolChip({ tc }: { tc: TickerToolCall }) {
  const done = tc.result !== undefined
  return (
    <span
      className={`inline-flex shrink-0 items-center gap-1.5 rounded px-1.5 py-0.5 font-mono text-[11px] ${
        done
            ? 'bg-zinc-800/40 terminal-text'
            : 'bg-zinc-800/70 terminal-text'
      }`}
    >
      <span className={toolGlyphColor(tc.name)}>{toolGlyph(tc.name)}</span>
      <span>{tc.name}</span>
      {toolTarget(tc) && <span className="text-zinc-500">{toolTarget(tc)}</span>}
      {!done && <ElapsedBadge startedAt={tc.startedAt} />}
      {/* #445: server-measured duration beats the client clock pair
          (correct across reload and tape replay); a finished call
          without one (pre-#445 row, malformed-args error) stays
          quiet rather than faking a duration. */}
      {done && tc.durationMs !== undefined && (
        <span className="tabular-nums text-zinc-500">
          {formatElapsed(tc.durationMs)}
        </span>
      )}
      {!done && <span className="run-pulse text-amber-300">●</span>}
    </span>
  )
}

// ---- in-flight save lease renewal -------------------------------------------
// #1395 review (Major, follow-up): a save can outlive the dialog's mounted
// renewal loop (the component unmounts mid-save, or the effect's 45s timer
// dies with it) while the host's proxy timeout lets a commit run up to 360s.
// A lease renewed once at unmount expires 120s in, and the host rejects the
// commit (lease_invalid_or_expired). The renewal therefore lives OUTSIDE the
// component: an in-flight save owns a module-level renewal loop that keeps
// renewing its held token until the save settles (success or failure). Keyed
// per conversation so two dialogs can never renew each other's token.

interface SaveLeaseRenewal {
  hostId: string
  conversationId: string
  token: string
  timer: ReturnType<typeof setInterval> | null
}

const saveLeaseRenewals = new Map<string, SaveLeaseRenewal>()

const saveLeaseKey = (hostId: string, conversationId: string) =>
  `${hostId}\u0000${conversationId}`

function startSaveLeaseRenewal(
  hostId: string, conversationId: string, token: string,
) {
  const key = saveLeaseKey(hostId, conversationId)
  const existing = saveLeaseRenewals.get(key)
  if (existing) {
    // Same save re-entered (or the effect replayed): just track the token.
    existing.token = token
    return
  }
  const renewal: SaveLeaseRenewal = { hostId, conversationId, token, timer: null }
  // Renew immediately (the lease was just acquired or handed
  // over at unmount), then every 45s until the save settles.
  void renewRemoteDeviceLease(hostId, conversationId, token).catch(() => {})
  renewal.timer = setInterval(() => {
    void renewRemoteDeviceLease(hostId, conversationId, renewal.token)
      .catch(() => {})
  }, 45_000)
  saveLeaseRenewals.set(key, renewal)
}

function stopSaveLeaseRenewal(hostId: string, conversationId: string) {
  const key = saveLeaseKey(hostId, conversationId)
  const existing = saveLeaseRenewals.get(key)
  if (!existing) return
  if (existing.timer !== null) clearInterval(existing.timer)
  saveLeaseRenewals.delete(key)
}

// ---- liveness clock --------------------------------------------------------
// One shared 100ms interval for every elapsed counter on screen. The timer
// exists only while at least one subscriber is mounted, so a settled UI
// (everything finished) costs zero timers.

const tickerListeners = new Set<() => void>()
let tickerTimer: ReturnType<typeof setInterval> | null = null

function subscribeTicker(cb: () => void) {
  tickerListeners.add(cb)
  if (!tickerTimer) tickerTimer = setInterval(() => tickerListeners.forEach((l) => l()), 100)
  return () => {
    tickerListeners.delete(cb)
    if (tickerListeners.size === 0 && tickerTimer) {
      clearInterval(tickerTimer)
      tickerTimer = null
    }
  }
}

/** Re-renders the caller on the shared 100ms clock. Only mount it under
 *  something that is actually running. */
function useNow(): number {
  return useSyncExternalStore(
    subscribeTicker,
    () => Date.now(),
    () => 0,
  )
}

function formatElapsed(ms: number): string {
  if (ms < 10_000) return `${(ms / 1000).toFixed(1)}s`
  if (ms < 60_000) return `${Math.floor(ms / 1000)}s`
  return `${Math.floor(ms / 60_000)}:${String(Math.floor((ms % 60_000) / 1000)).padStart(2, '0')}`
}

/** Client-clock duration for a finished live call: the startedAt/
    finishedAt pair the store stamps on completion, clamped nonnegative.
    Undefined when either half is missing - only complete pairs are worth
    rendering. */
function clientElapsedMs(startedAt?: number, finishedAt?: number): number | undefined {
  if (typeof startedAt !== 'number' || typeof finishedAt !== 'number') return undefined
  return Math.max(0, finishedAt - startedAt)
}

/** Live elapsed time since `startedAt`, tabular so digits don't jitter. */
function ElapsedBadge({ startedAt, className = 'text-zinc-500' }: { startedAt?: number; className?: string }) {
  const now = useNow()
  const ms = Math.max(0, now - (startedAt ?? now))
  return <span className={`tabular-nums ${className}`}>{formatElapsed(ms)}</span>
}

/** The telemetry tape: one borderless terminal line per conversation where
 *  every tool event of the session flows by — call, arguments, streamed
 *  output, response, timing — newest at the right edge, old text pushing
 *  out through a left fade. Lives in the store, so it survives tool calls,
 *  thinking gaps, and turn boundaries. Rendered in a narrow window under
 *  the ticker chips, right edge aligned with the newest chip's right edge.
 *  Not meant to be read; it is proof that output is occurring. */
function AgentTelemetry({ tape, compact = false }: { tape: string; compact?: boolean }) {
  const visibleTape = (compact ? tape.slice(-160) : tape).replace(/[\r\n]+/g, '    ')
  const wrapRef = useRef<HTMLDivElement>(null)
  const tapeRef = useRef<HTMLSpanElement>(null)
  const [offset, setOffset] = useState(0)
  // #1111 item 3: layout read in a useLayoutEffect (the translateX must not
  // paint a frame at the stale offset) and the setter fires ONLY on a change
  // - the tape updates on every tool event, and an unconditional setState
  // here meant a second render pass several times each second during a run.
  useLayoutEffect(() => {
    const w = wrapRef.current?.clientWidth ?? 0
    const t = tapeRef.current?.scrollWidth ?? 0
    const next = tapeOffsetPx(w, t)
    setOffset((prev) => (prev === next ? prev : next))
  }, [visibleTape])
  return (
    <div
      ref={wrapRef}
      data-agent-telemetry=""
      className={`overflow-hidden terminal-text rounded bg-zinc-800/50 px-1.5 py-0.5 ${compact ? 'mt-1' : ''}`}
      style={{
        maskImage:
          'linear-gradient(to right, transparent 0%, black 14%, black 100%)',
        WebkitMaskImage:
          'linear-gradient(to right, transparent 0%, black 14%, black 100%)',
      }}
    >
      <span
        ref={tapeRef}
        className="block whitespace-pre font-mono text-[10px] leading-4 terminal-text"
        style={{ transform: `translateX(${offset}px)` }}
      >
        {visibleTape}
      </span>
    </div>
  )
}

/** The "waiting for <provider>" readout (issue #43): renders in the in-flight
 *  assistant message while a chat call is pending — no tokens back at all,
 *  not even reasoning deltas — so a silent turn is answerable at a glance.
 *  A short grace period (5s) keeps the banner from flashing on for calls the
 *  provider answers quickly; elapsed ticks on the shared 100ms clock and
 *  turns amber past 30s ("still waiting") to distinguish a hung/slow
 *  provider from a paused run. */
const MODEL_CALL_GRACE_MS = 5_000

// #1455: the transcript window size — the newest N rows on open and each
// scroll-up page. A named constant (not a magic number): the backend bound
// and the UI window agree on this value.
const TRANSCRIPT_PAGE = 200

function ModelCallWaiting() {
  const mc = useAgent((s) => s.modelCallByConv[s.bufferKey()] ?? null)
  const now = useNow()
  if (!mc) return null
  const ms = Math.max(0, now - mc.startedAt)
  if (ms < MODEL_CALL_GRACE_MS) return null
  const slow = ms >= 30_000
  return (
    <div className={`my-1 font-mono text-[10px] ${slow ? 'text-amber-400' : 'text-zinc-500'}`}>
      waiting for {mc.provider || 'provider'}
      {mc.model ? ` · ${mc.model}` : ''} ·{' '}
      <span className="tabular-nums">{formatElapsed(ms)}</span>
      {slow ? ' · still waiting…' : ''}
    </div>
  )
}

/** Collapse a chunk of tool output to one flowing tape line: line endings
 *  become wide separators so the tape never wraps or stacks. */
/** Exported for the #1182 tape-catch-up drain helper; internal otherwise. */
export function oneLine(s: string): string {
  return s.replace(/[\r\n]+/g, '    ').replace(/\t/g, '  ')
}

/** The tape segment for one UI-stream event — shared by the interactive
 *  stream handler and the agent-chat live poll (which feeds the same
 *  events from the backend's tape buffer). `elapsed` is the client-measured
 *  tool duration when known; the polled path omits it. Returns null for
 *  events that carry no tape text. */
/** Exported for #296's tape-render test; internal otherwise. */
export function tapeChunkForEvent(ev: AgentEvent, elapsed?: string): string | null {  if (ev.type === 'thinking') {
    return ev.text ? oneLine(ev.text) + ' ' : null
  }
  if (ev.type === 'say') {
    // #296: a fire's spoken briefing reaches the tape with its text (the
    // backend relay keeps it; see test_issue_296_say_fire.py). Render it
    // — before this branch the event had no chunk and the tape showed
    // nothing at all for the one line the user is supposed to hear about.
    return ev.text ? oneLine(ev.text) + '    ' : null
  }
  if (ev.type === 'tool_start') {
    const a = (ev.args ?? {}) as Record<string, unknown>
    // #1213: the fold's lifecycle chip - name it "context fold" on the
    // tape so the line reads as what it is, not as a model tool call.
    if (ev.name === 'compact_history') {
      const phase = typeof a.phase === 'string' ? ` (${a.phase})` : ''
      return oneLine(`\n▸ context fold${phase}`) + '    '
    }
    const head =
      typeof a.command === 'string'
        ? `${ev.name} ${a.command}`
        : `${ev.name} ${toolTarget({ id: '', name: ev.name ?? '', args: a } as ToolCall) || JSON.stringify(a).slice(0, 100)}`
    return oneLine(`\n▸ ${head}`) + '    '
  }
  if (ev.type === 'tool_progress') {
    return ev.chunk ? oneLine(ev.chunk) : null
  }
  if (ev.type === 'tool_result') {
    const res = ev.result as { output?: unknown } | null
    let seg = ''
    if (typeof res?.output === 'string') seg += oneLine(res.output).slice(0, 600)
    else if (ev.result !== null && ev.result !== undefined) {
      const r = JSON.stringify(ev.result)
      if (r && r !== '{}') seg += '= ' + oneLine(r).slice(0, 200)
    }
    if (elapsed) seg += `  ✓ ${elapsed}`
    return seg ? oneLine(seg) + '    ' : ''
  }
  return null
}

/** Drain one tape response into the telemetry tape store and the ask_user
 *  card lane - the SAME writes AgentChatLiveFollow's poll and the live
 *  mirror make, from the catch-up source instead of the live socket.
 *
 *  #1182 review round 4: thinking events are UI-only telemetry - the
 *  transcript never stores them (loop.py: "Model reasoning stream:
 *  UI-only"), so a mirror client whose socket dropped mid-run could NOT
 *  recover missed thinking from the persisted rows; the reconnect
 *  reconciliation re-pulls the rows and the TAPE only. This drain is
 *  the catch-up half of the contract: the reconnect reconciler pulls
 *  the tape with the same offset the poll uses and feeds every event
 *  through here, so missed thinking/tool events land on the tape.
 *
 */
export function drainTapeEvents(
  convKey: string,
  events: AgentTapeEvent[],
  /** Return false for a sequence already delivered by another path. */
  onSeq?: (seq: number) => boolean,
  syncQuestions = true,
  /** #1229 review round 10: sequences AT OR BELOW this watermark were
   *  already delivered by the live path - claim them in the shared lane
   *  (the cursor must advance past them) WITHOUT re-draining. */
  liveDeliveredThrough?: () => number,
  onClaimOnly?: (seq: number) => void,
): void {
  const st = useAgent.getState()
  for (const ev of events) {
    const seq = typeof ev.tape_seq === 'number' ? ev.tape_seq : undefined
    if (seq !== undefined && liveDeliveredThrough && seq <= liveDeliveredThrough()) {
      // #1229 review round 12 (bot follow-up): the watermark branch
      // CLAIMS the sequence in the shared lane (the cursor must advance
      // past every sequence the live path delivered) and then CONTINUES
      // the normal drain - the old shape `continue`d here, so a missed
      // frame below the watermark was claimed as "delivered" and never
      // appended (no row path restores thinking). The claim is
      // idempotent (claimTapeSeq refuses a seq at or below the cursor),
      // so a genuinely live-delivered frame is claimed without
      // re-appending only when the lane already holds it; a missed
      // frame below the watermark falls through to onSeq, which the
      // lane refuses (already claimed) - and THAT is the old bug. The
      // honest split: claim-only for a sequence the lane already holds
      // (delivered live, claimed by the live path), append for one it
      // does not (missed below the watermark).
      const alreadyHeld = !useAgent.getState().claimTapeSeq(convKey, seq)
      if (alreadyHeld) {
        onClaimOnly?.(seq)
        continue
      }
      // The lane did NOT hold this sequence: it was missed below the
      // watermark. Claim it (the cursor advances) and fall through to
      // the append below - do NOT continue. The fall-through's onSeq
      // would re-claim the now-held sequence and refuse (false), so
      // the append happens HERE instead: the lane holds the claim, the
      // chunk lands on the tape.
      const chunk = tapeChunkForEvent(ev as AgentEvent)
      if (chunk) st.appendTape(convKey, chunk)
      if (syncQuestions) st.syncTapeQuestion(tapeQuestionAction(ev as AgentEvent, convKey))
      if (syncQuestions) st.syncTapeGate(gateActionForEvent(ev as AgentEvent, convKey))
      continue
    }
    if (seq !== undefined && onSeq && !onSeq(seq)) {
      continue
    }
    const chunk = tapeChunkForEvent(ev as AgentEvent)
    if (chunk) st.appendTape(convKey, chunk)
    if (syncQuestions) st.syncTapeQuestion(tapeQuestionAction(ev as AgentEvent, convKey))
    if (syncQuestions) st.syncTapeGate(gateActionForEvent(ev as AgentEvent, convKey))
  }
}

function drainSharedTape(key: string, events: AgentTapeEvent[], after: number, syncQuestions = true) {
  const st = useAgent.getState()
  // The backend returns every retained event after the requested cursor.
  // A later first sequence means the prefix expired (trim or new run),
  // not a gap that another request with the same cursor can recover.
  const first = events[0]?.tape_seq
  if (first !== undefined && first > after + 1) st.advanceTapeFloor(key, first - 1)
  drainTapeEvents(key, events, (seq) => st.claimTapeSeq(key, seq), syncQuestions)
}

/** Live, ephemeral stream of calls while the agent works. Newest chip appears
 *  at the left edge and older ones are pushed right, fading out at the right
 *  edge; the row never grows past the chat panel's width. The telemetry tape
 *  runs in a window directly below, whose right edge lines up with the
 *  newest chip's right edge — tape and chip read as one column. Renders even
 *  with zero tool calls (tape only): the tape must not depend on a tool
 *  call existing, or early-turn thinking has no strip. */
function ToolTicker({
  calls,
  telemetry,
}: {
  calls: ToolCall[]
  /** Optional per-run tape for nested agents; otherwise use the chat tape. */
  telemetry?: string
}) {
  const tape = useAgent((s) => telemetry ?? s.tapeByConv[s.bufferKey()] ?? '')
  const recent = calls.slice(-12)
  const rowRef = useRef<HTMLDivElement>(null)
  const [tapeWidth, setTapeWidth] = useState<number | null>(null)
  // #1111 item 3: change-gated setter + layout-phase read. `calls` is a new
  // array on every tool-progress event; the old effect set state
  // unconditionally, doubling render passes during a run.
  useLayoutEffect(() => {
    const align = rowRef.current?.querySelector('[data-tape-align]')
    if (align instanceof HTMLElement) {
      const next = align.offsetLeft + align.offsetWidth
      setTapeWidth((prev) => (prev === next ? prev : next))
    }
  }, [calls])
  const fade =
    'linear-gradient(to right, black 72%, rgba(0,0,0,0.35) 90%, transparent 100%)'
  if (!calls.length && !tape) return null
  return (
    <div className="my-1 w-full min-w-0">
      <div
        ref={rowRef}
        data-subagent-tool-ticker={telemetry !== undefined ? '' : undefined}
        className="relative flex items-center gap-1.5 overflow-hidden"
        style={{ maskImage: fade, WebkitMaskImage: fade }}
      >
        <span className="shrink-0 font-mono text-[10px] text-zinc-600">
          {calls.length > recent.length ? `${calls.length} calls` : 'working…'}
        </span>
        {[...recent].reverse().map((tc, i) => (
          <span
            key={tc.id}
            data-tape-align={i === 0 ? '' : undefined}
            className={`shrink-0 ${i === 0 ? 'chip-in' : ''}`}
          >
            <ToolChip tc={tc} />
          </span>
        ))}
      </div>
      {calls.length ? (
        tapeWidth !== null && tapeWidth > 0 && (
          <div className="-mt-px" style={{ width: tapeWidth }}>
            <AgentTelemetry tape={tape} />
          </div>
        )
      ) : (
        <AgentTelemetry tape={tape} />
      )}
    </div>
  )
}

/** Shared call-name counting + render (reused by TraceLine and QuestionAnchor). */
function CallNameCounts({ calls }: { calls: ToolCall[] }) {
  const byName = new Map<string, number>()
  for (const tc of calls) byName.set(tc.name, (byName.get(tc.name) ?? 0) + 1)
  return (
    <>
      {[...byName].map(([n, c], i) => (
        <span key={n}>
          {i > 0 && <span className="text-zinc-700"> · </span>}
          <span className={toolGlyphColor(n)}>{toolGlyph(n)}</span> {n}
          {c > 1 ? ` ×${c}` : ''}
        </span>
      ))}
    </>
  )
}

/** Finished turn's collapsed trace: one line, expandable to full detail. */
function TraceLine({ calls }: { calls: ToolCall[] }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="my-1">
      <button
        className="flex max-w-full items-center gap-2 font-mono text-[11px] terminal-text hover:text-zinc-300"
        onClick={() => setOpen((o) => !o)}
      >
        <span className="text-zinc-600">{open ? '▾' : '▸'}</span>
        <span className="shrink-0">
          {calls.length} call{calls.length === 1 ? '' : 's'}
        </span>
        <span className="truncate">
          <CallNameCounts calls={calls} />
        </span>
      </button>
      {open && (
        <div className="mt-1 space-y-0.5   pl-2">
          {calls.map((tc) => (
            <ToolCallRow key={tc.id} tc={tc} />
          ))}
        </div>
      )}
    </div>
  )
}

/** A single call: chip row, expandable to args/result detail. */
export function ToolCallRow({ tc }: { tc: ToolCall }) {
  const [open, setOpen] = useState(false)
  const args = (tc.args ?? {}) as Record<string, unknown>

  // Generated/enlarged/shown images (generate_image, upscale_image,
  // show_image): the image IS the message. Render it directly in the tape
  // instead of behind the [+] expander - the user should see the artwork
  // the moment it lands, not a collapsed tool row. Marker-driven: the
  // backend marks these results display:"inline"; the name fallback covers
  // generate_image results streamed before the marker existed.
  const resultObjInline = tc.result && typeof tc.result === 'object' ? (tc.result as Record<string, unknown>) : null
  const inlineTool =
    (resultObjInline?.display === 'inline') ||
    tc.name === 'generate_image' ||
    tc.name === 'upscale_image'
  if (inlineTool && resultObjInline && !resultObjInline.error) {
    const inlineRel = typeof resultObjInline.image === 'string' ? resultObjInline.image : ''
    const inlineRels = Array.isArray(resultObjInline.images) ? resultObjInline.images.filter((v): v is string => typeof v === 'string' && !!v) : []
    const inlineImages = inlineRel ? [inlineRel, ...inlineRels] : inlineRels
    if (inlineImages.length > 0) {
      const savedTo = typeof resultObjInline.saved_to === 'string' ? resultObjInline.saved_to : ''
      const inlineAlt = tc.name === 'show_image' ? 'shown image' : 'generated image'
      return (
        <div className="my-1 font-mono text-[11px] terminal-text">
          {/* Audit parity with every other tool row: the chip toggles an
              expander carrying the call's args (prompt, size, seed) and
              the full result - the image stays inline and untouched. */}
          <button
            className="flex w-full items-center gap-2 rounded px-1 py-0.5 text-left hover:bg-zinc-800/60"
            onClick={() => setOpen((o) => !o)}
          >
            <ToolChip tc={tc} />
            <span className="shrink-0 text-zinc-600">{open ? '[-]' : '[+]'}</span>
          </button>
          <div className="mt-1 flex flex-wrap gap-2">
            {inlineImages.map((imgRel, i) => (
              <img
                key={i}
                src={imageSrc(imgRel)}
                alt={inlineAlt}
                title="click to open full size"
                className="max-h-64 cursor-zoom-in rounded"
                onClick={() => useAgent.getState().setLightboxSrc(imgRel)}
              />
            ))}
          </div>
          {savedTo && <div className="mt-1 text-zinc-600">saved to {savedTo}</div>}
          {open && (
            <div className="rounded bg-zinc-800/60 px-2 py-1 terminal-text">
              <div className="whitespace-pre-wrap break-all">
                args: {JSON.stringify(tc.args ?? {}, null, 2)}
              </div>
              {tc.result !== undefined && (
                <div className="mt-1 whitespace-pre-wrap break-all">
                  result: {JSON.stringify(tc.result, null, 2)}
                </div>
              )}
            </div>
          )}
        </div>
      )
    }
  }

  // Rich rendering per tool (Q43). #1111 item 2: built ONLY while the row
  // is open - the collapsed row never renders the body, and the old
  // always-run IIFE paid JSON.stringify on every tool result of every
  // live message on every render frame.
  const body = open ? (() => {
    if (tc.name === 'ask_user') {
      return <AskUserTrace tc={tc} />
    }
    if (tc.name === 'ask_round') {
      // #1456: the answered round renders one row per question.
      return <AskRoundTrace tc={tc} />
    }
    if (tc.name === 'exit_plan') {
      const result = (tc.result ?? {}) as { decision?: string; feedback?: string; note?: string }
      return (
        <div>
          <div className="lg-row">
            <span aria-hidden="true" className="lg-key">Q</span>
            <p className="lg-val lg-val--q">{String(args.plan ?? '')}</p>
          </div>
          <div className="lg-row">
            <span aria-hidden="true" className="lg-key">✓</span>
            <p className={`lg-val lg-val--mono ${result.decision === 'approved' ? 'lg-val--a--sky' : ''}`}>
              {result.decision === 'approved'
                ? 'approved — plan mode off, executing'
                : result.decision === 'revised'
                  ? `↻ changes requested: ${result.feedback ?? ''}`
                  : (result.note ?? 'no decision')}
            </p>
          </div>
        </div>
      )
    }
    if (tc.name === 'edit_file' && typeof args.old_text === 'string' && typeof args.new_text === 'string') {
      return <DiffBlock oldText={args.old_text} newText={args.new_text} />
    }
    // #50: ANY tool result that carries a stored image renders it — not just
    // view_image. The backend stores webtool/MCP downloads the same way
    // ({image: rel} / {images: [rels]}), so the audit
    // trail can show what the agent actually saw. Falls through to the JSON
    // dump when the field is absent so error results keep their text.
    const resultObj = tc.result && typeof tc.result === 'object' ? (tc.result as Record<string, unknown>) : null
    if (resultObj) {
      const rel = resultObj.image
      const rels = Array.isArray(resultObj.images) ? resultObj.images.filter((v): v is string => typeof v === 'string' && !!v) : []
      const images = typeof rel === 'string' && rel ? [rel, ...rels] : rels
      if (images.length > 0) {
        return (
          <div className="flex flex-wrap gap-2">
            {images.map((imgRel, i) => (
              <img
                key={i}
                src={imageSrc(imgRel)}
                alt={`${tc.name} result`}
                title="click to open full size"
                className={`max-h-64 cursor-zoom-in rounded`}
                onClick={() => useAgent.getState().setLightboxSrc(imgRel)}
              />
            ))}
          </div>
        )
      }
    }
    if (tc.name === 'read_file' && tc.result && typeof tc.result === 'object') {
      const content = (tc.result as { content?: string }).content
      const path = (tc.result as { path?: string }).path
      if (typeof content === 'string' && content) {
        return <CodeBlock code={content} lang={langOf(String(path ?? ''))} />
      }
    }
    return (
      <div className="whitespace-pre-wrap break-all text-zinc-300">
        {JSON.stringify(tc.result, null, 2)}
      </div>
    )
  })() : null

  if (tc.subAgent) {
    return <SubAgentBlock run={tc.subAgent} />
  }

  return (
    <div className="my-1 font-mono text-[11px]">
      <button
        className="flex w-full items-center gap-2 rounded px-1 py-0.5 text-left terminal-text hover:bg-zinc-800/60"
        onClick={() => setOpen((o) => !o)}
      >
        <ToolChip tc={tc} />
        <span className="shrink-0 text-zinc-600">{open ? '[-]' : '[+]'}</span>
      </button>
      {open && (
        <div className="rounded bg-zinc-800/60 px-2 py-1 terminal-text">
          <div className="whitespace-pre-wrap break-all">
            args: {JSON.stringify(tc.args ?? {}, null, 2)}
          </div>
          {tc.result !== undefined && <div className="mt-1 max-h-96 overflow-auto">{body}</div>}
        </div>
      )}
    </div>
  )
}

/** Live nested transcript for one spawn_agent call: the sub-agent's own
 *  text deltas and tool chips, indented under the parent turn. Collapses
 *  to a status line when the run finishes; expands on click. The running
 *  transcript carries the streaming caret. */
function SubAgentBlock({ run }: { run: SubAgentRun }) {
  const [open, setOpen] = useState(false)
  const previewTape = run.preview ?? ''
  const previewRef = useRef<HTMLSpanElement>(null)
  const [previewOffset, setPreviewOffset] = useState(0)
  useEffect(() => {
    const tape = previewRef.current
    const viewport = tape?.parentElement
    if (!tape || !viewport) return
    // Issue #133: floor to a whole pixel — a fractional translateX puts the
    // line at a subpixel position the rasterizer resolves differently between
    // frames, reading as a ~1px dance of the whole client area.
    // #1111 item 3: change-gated setter - the preview updates on every
    // streamed chunk, and an unconditional setState here meant a second
    // render pass per chunk while a sub-agent runs.
    const updateOffset = () => {
      const next = tapeOffsetPx(viewport.clientWidth, tape.scrollWidth)
      setPreviewOffset((prev) => (prev === next ? prev : next))
    }
    updateOffset()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(updateOffset)
    observer.observe(viewport)
    return () => observer.disconnect()
  }, [previewTape])
  const running = run.status === 'running'
  const statusLabel =
    run.status === 'running'
      ? 'running'
      : run.status === 'completed'
        ? 'done'
        : run.status === 'error'
          ? 'error'
          : run.status === 'cancelled'
            ? 'stopped'
            : run.status === 'hung'
              ? 'no response'
              : 'max turns'
  const statusColor = running
    ? 'text-amber-300'
    : run.status === 'error'
      ? 'text-red-400'
      : run.status === 'hung'
        ? 'text-amber-400'
        : 'text-emerald-400'
  return (
    <div data-subagent-card="" className="my-1 rounded   bg-zinc-900/40">
      <button
        data-subagent-toggle=""
        aria-expanded={open}
        className="flex w-full items-center gap-2 px-2 py-1 text-left font-mono text-[10px]"
        onClick={() => setOpen((o) => !o)}
      >
        <span className="text-fuchsia-400">{'\u29c9'}</span>
        <span className="text-zinc-300">{run.agentType}</span>
        <span className="truncate text-zinc-600">{run.prompt}</span>
        <span className={`ml-auto shrink-0 ${statusColor}`}>
          {running && <span className="run-pulse mr-1">{'\u25cf'}</span>}
          {statusLabel}
        </span>
        <span className="shrink-0 text-zinc-600">{open ? '\u25be' : '\u25b8'}</span>
      </button>
      <div className="  px-3 py-1.5">
        {open ? (
          run.text ? (
            <div className="text-sm leading-relaxed text-zinc-200" data-subagent-full-text="">
              <AgentMarkdown content={run.text} />
              {running && <span className="stream-caret" />}
            </div>
          ) : null
        ) : run.preview ? (
          <div className="overflow-hidden text-sm leading-relaxed text-zinc-200" data-subagent-preview>
            <span className="relative block overflow-hidden whitespace-pre">
              <span
                className="block whitespace-pre"
                style={{ transform: `translateX(${previewOffset}px)` }}
                data-subagent-preview-line=""
              >
                {run.preview.replace(/[\r\n]+/g, ' ')}
                {running && <span className="stream-caret" />}
              </span>
              <span ref={previewRef} className="invisible absolute left-0 top-0 whitespace-pre" aria-hidden="true">
                {run.preview.replace(/[\r\n]+/g, ' ')}
              </span>
            </span>
          </div>
        ) : null}
        {running ? (
          <div className="min-w-0 pl-2">
            <ToolTicker calls={run.tools} telemetry={run.telemetry} />
          </div>
        ) : (
          <>
            {run.tools.length > 0 && <TraceLine calls={run.tools} />}
            {run.telemetry && <AgentTelemetry tape={run.telemetry} compact />}
          </>
        )}
      </div>
    </div>
  )
}

/** Live nested calls use the normal horizontal ticker; finished calls use the
 *  same expandable trace rows as the parent conversation. */

type FileChange = { path: string; added: number; deleted: number; binary?: boolean }
type FileChangeSummary = {
  files: FileChange[]
  added: number
  deleted: number
  /** Short sha of the latest commit made during the run, or null/"not committed". */
  commit?: string | null
  /** Commits made during the run beyond the latest one. */
  extra_commits?: number
  /** #1362: other conversations that wrote a file this run changed while
   *  their run was still in flight (the journal's live-writer signal).
   *  `title` is the chat's title when its row still exists, else null. */
  collisions?: { conversation_id: number; title?: string | null }[]
}

/** Collapsible per-turn file-change summary (files added/removed + counts). */
function FileChangesSummary({ summary }: { summary: FileChangeSummary }) {
  const [open, setOpen] = useState(false)
  const panelId = useId()
  const count = summary.files.length
  return (
    <div className="w-fit max-w-full overflow-hidden rounded-md   bg-zinc-900/70 font-mono text-[11px]">
      <button
        type="button"
        className="flex min-h-7 max-w-full items-center gap-2 px-2 py-1 text-left text-zinc-300 hover:bg-zinc-800/70 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-blue-500"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((value) => !value)}
      >
        <span className="w-2 text-zinc-500" aria-hidden="true">{open ? '\u2304' : '\u203a'}</span>
        <span className="whitespace-nowrap">{count} {count === 1 ? 'file changed' : 'files changed'}</span>
        <span className="whitespace-nowrap text-emerald-400">+{summary.added}</span>
        <span className="whitespace-nowrap text-red-400">-{summary.deleted}</span>
        {/* #1362: live-writer collision marker - another conversation
            wrote a file this run changed while its run was still in
            flight. Read-only information in v1; the witness line (in
            the writer's tool result) names the dead-writer case. */}
        {summary.collisions && summary.collisions.length > 0 && (
          <span
            className="whitespace-nowrap text-amber-400"
            title={`another chat's run wrote a file this run changed while still running. Tool writes only - shell-made changes are not journaled.`}
          >
            · live writer{summary.collisions.length === 1 ? '' : 's'}: {summary.collisions
              .map((col) => col.title || `chat ${col.conversation_id}`)
              .join(', ')} touched these files
          </span>
        )}
        {/* Commit provenance (issue #147): latest sha when the run committed,
            explicit "not committed" otherwise; absent on legacy rows. */}
        {summary.commit !== undefined && (
          <span className="whitespace-nowrap text-zinc-500">
            · {summary.commit || 'not committed'}
            {summary.commit && summary.extra_commits
              ? ` (+${summary.extra_commits} more)`
              : ''}
          </span>
        )}
      </button>
      {open && (
        <div id={panelId} className=" " role="list" aria-label="Changed files">
          {summary.files.map((file) => (
            <div key={file.path} role="listitem" className="flex min-h-7 max-w-full items-center gap-2   px-2 py-1 last:border-b-0">
              <span className="w-2 shrink-0 text-amber-400" aria-hidden="true">{'{}'}</span>
              <span className="min-w-0 flex-1 truncate text-zinc-300" title={file.path}>{file.path}</span>
              {file.binary ? (
                <span className="shrink-0 text-zinc-500">binary</span>
              ) : (
                <>
                  <span className="shrink-0 text-emerald-400">+{file.added}</span>
                  <span className="shrink-0 text-red-400">-{file.deleted}</span>
                </>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

/** Clickable attachment chip (#143): clicking toggles an inline, monospace,
 *  height-capped internally-scrolling expansion of the file's text. Chips
 *  with inline content render from the message's own stored data (no
 *  network); staged-path chips fetch via previewFile on first expand
 *  (cached thereafter) and show a graceful not-found state if the file is
 *  gone. */
const EXPAND_MAX_HEIGHT_CLASS = 'max-h-64'

// #198: a scheduled fire's persisted effective prompt renders as a collapsed
// chip instead of a full-text bubble; clicking expands the verbatim per-run
// prompt inline, clicking again collapses. Collapsed by default every run.
const AGENT_PROMPT_PREVIEW_CAP = 60

// #1382: a drained fire's chip is titled with its slot label
// ("scheduled fire 07:00") so the transcript shows which queued fire ran.
function AgentPromptChip({ prompt, fireLabel }: { prompt: string; fireLabel?: string }) {
  const [expanded, setExpanded] = useState(false)
  // Preview = the prompt's first line, capped — never the whole body, so the
  // collapsed chip doesn't leak the appended standing-instructions block.
  const firstLine = prompt.trim().split('\n', 1)[0].slice(0, AGENT_PROMPT_PREVIEW_CAP)
  return (
    <div className="flex justify-end">
      <div className="flex max-w-[85%] flex-col items-end">
        <button
          type="button"
          title="The exact prompt this scheduled run fired with (click to expand)"
          onClick={() => setExpanded((v) => !v)}
          className="rounded bg-zinc-800 px-2 py-0.5 font-mono text-[10px] text-zinc-300 hover:bg-zinc-700"
        >
          🤖 {fireLabel ? `scheduled fire ${fireLabel}` : 'Agent prompt'}
          {firstLine ? ` · ${firstLine}` : ''}
        </button>
        {expanded ? (
          <pre
            data-agent-prompt-expand
            className={`mt-0.5 w-full overflow-y-auto whitespace-pre-wrap break-words rounded bg-zinc-900 px-2 py-1 font-mono text-[11px] text-zinc-300 ${EXPAND_MAX_HEIGHT_CLASS}`}
          >
            {prompt}
          </pre>
        ) : null}
      </div>
    </div>
  )
}

// #1333: a peer-note row renders as a labeled chip - the sender named in
// the chip line, the note body visible by default (a note is short by
// contract: the 4,000-character cap). Same chip shape as AgentPromptChip;
// the label is what tells the owner this row crossed between agents.
function PeerNoteChip({
  note,
  body,
}: {
  note: { sender_conv_id?: number | null; sender_name?: string }
  body: string
}) {
  const sender = note?.sender_name || 'another chat'
  return (
    <div className="flex justify-start">
      <div className="flex max-w-[85%] flex-col items-start">
        <div
          data-peer-note-chip
          title={`Note from chat '${sender}' (peer content, not the owner's)`}
          className="rounded border border-emerald-500/30 bg-emerald-500/5 px-2 py-1 text-[11px] text-emerald-200"
        >
          <span className="font-mono text-[10px] uppercase tracking-widest text-emerald-400/80">
            💬 Peer note · {sender}
          </span>
          <div className="mt-0.5 whitespace-pre-wrap break-words">{body}</div>
        </div>
      </div>
    </div>
  )
}

// #1366: a handoff-brief receipt row renders as a labeled chip - the same
// labeled-row family as peer notes and watch notices. The write is the
// event; the brief itself lives in the store (read through the rescue
// tool), so the chip stays one line and never carries the body.
function HandoffBriefChip({ brief }: { brief: { conversation_id?: number | null; goal?: string } }) {
  const goal = (brief?.goal || '').trim()
  const preview = goal.length > 80 ? goal.slice(0, 80) + '…' : goal
  return (
    <div className="flex justify-start">
      <div className="flex max-w-[85%] flex-col items-start">
        <div
          data-handoff-brief-chip
          title="This chat wrote its handoff brief (a durable baton pass - read it through the rescue tool)"
          className="rounded border border-amber-500/30 bg-amber-500/5 px-2 py-1 text-[11px] text-amber-200"
        >
          <span className="font-mono text-[10px] uppercase tracking-widest text-amber-400/80">
            🧾 Handoff brief · wrote
          </span>
          {preview ? <div className="mt-0.5 whitespace-pre-wrap break-words">{preview}</div> : null}
        </div>
      </div>
    </div>
  )
}

function WatchNoticeChip({
  notice,
  body,
}: {
  notice: { target_conv_id?: number | null; target_name?: string; end_state?: string }
  body: string
}) {
  const target = notice?.target_name || 'another chat'
  const state = notice?.end_state || 'done'
  return (
    <div className="flex justify-start">
      <div className="flex max-w-[85%] flex-col items-start">
        <div
          data-watch-notice-chip
          title={`Watch notice: chat '${target}' run ended (${state}) - system event, not the owner's words`}
          className="rounded border border-sky-500/30 bg-sky-500/5 px-2 py-1 text-[11px] text-sky-200"
        >
          <span className="font-mono text-[10px] uppercase tracking-widest text-sky-400/80">
            ⏱ Watch · {target} · {state}
          </span>
          <div className="mt-0.5 whitespace-pre-wrap break-words">{body}</div>
        </div>
      </div>
    </div>
  )
}

function ExpandableAttachmentChip({
  a,
  workspaceOverride,
}: {
  a: { name: string; content?: string; path?: string; size: number }
  /** #1386 review: the conversation's OWN workspace (remote dialog: the
   *  owner-namespaced workspace) - the preview must read the file where it
   *  lives, not whatever workspace the local picker happens to show. */
  workspaceOverride?: string | null
}) {
  const [expanded, setExpanded] = useState(false)
  const [fetched, setFetched] = useState<string | null>(null)
  const [missed, setMissed] = useState(false)
  const localWorkspace = useAgent((s) => s.workspace)
  const workspace = workspaceOverride ?? localWorkspace

  const toggle = () => {
    if (expanded) {
      setExpanded(false)
      return
    }
    if (a.content === undefined && fetched === null && !missed) {
      // Lazy fetch for staged files (#143); the preview API proxies to
      // remote hosts already. A missing file degrades to not-found, not an
      // error toast.
      previewFile(workspace, a.path ?? '')
        .then((r) => setFetched(r.content))
        .catch(() => setMissed(true))
    }
    setExpanded(true)
  }

  return (
    <div className="flex flex-col items-end">
      <button
        type="button"
        title={a.path ?? a.name}
        onClick={toggle}
        className="rounded bg-zinc-800 px-2 py-0.5 font-mono text-[10px] text-zinc-300 hover:bg-zinc-700"
      >
        {a.name}
        <span className="text-zinc-500">
          {' '}· {Math.max(1, Math.round(a.size / 1_000))} KB
        </span>
      </button>
      {expanded ? (
        a.content === undefined && missed ? (
          <div className="mt-0.5 rounded bg-zinc-900 px-2 py-1 font-mono text-[10px] text-zinc-500">
            file no longer exists
          </div>
        ) : (
          <pre
            data-attachment-expand
            className={`mt-0.5 w-full max-w-[85%] overflow-y-auto whitespace-pre-wrap break-words rounded bg-zinc-900 px-2 py-1 font-mono text-[11px] text-zinc-300 ${EXPAND_MAX_HEIGHT_CLASS}`}
          >
            {a.content ?? fetched ?? '…'}
          </pre>
        )
      ) : null}
    </div>
  )
}

/** #844 (follow-up): the durable-session objective card. Sits at the top of a
 *  transcript whenever the conversation has an active objective, so the run
 *  always shows what it is working toward plus the current verifier-loop
 *  iteration (surfaced once the loop has run past the initial attempt). Reuses
 *  the shared `lg-card` shell so it reads as part of the same ledger band; the
 *  objective text and iteration count are read from the store so the card is
 *  identical on the local and thin-client transcript paths. */
export function ObjectiveCard({ objective, summary, iteration, todos }: {
  objective: string
  /** #893 (part 2): the model-produced summary line. Display-only — the
   *  verbatim objective is the source of truth. When absent (call still in
   *  flight, or the model call fell back), the deterministic 90-char cap
   *  (summarizeObjective) renders instead. */
  summary?: string
  iteration: number
  todos?: TodoItem[]
}) {
  // Design sign-off 2026-12-02: the remote twin mounts the SAME shell as the
  // local overlay (GoalOverlay, "Instrument" design) in its inline variant —
  // identical meter, checkbox rows, and state colors in both windows. No
  // close button in-flow; the transcript scroll owns the space.
  return (
    <GoalOverlay
      objective={objective}
      summary={summary}
      iteration={iteration}
      todos={todos ?? []}
      variant="inline"
    />
  )
}

/** Floating goal checklist overlay (the ycode/zcode multi-goal card).
 *
 * This is the single goal surface in the local chat (#892 removed the inline
 * `ObjectiveCard` that used to sit in the transcript alongside it — the two
 * drew the same objective + checklist, which was never the intent). It hovers
 * ABOVE the composer as a persistent, dismissable card that crosses items off
 * as the run progresses. It reads the live `todos` from the store, so it stays
 * in sync with every `TodoWrite` without its own state. It renders only when a
 * checklist exists, and the user can dismiss it with the ×.
 */
export function GoalOverlay({
  objective,
  summary,
  iteration,
  todos,
  onClose,
  onToggle,
  open = false,
  variant = 'overlay',
}: {
  objective: string
  /** #893 (part 2): the model-produced summary line (display-only; the
   *  verbatim objective is the source of truth). When absent — call in
   *  flight or model fallback — the deterministic 90-char cap renders. */
  summary?: string
  iteration: number
  todos: TodoItem[]
  /** Dismiss is an overlay affordance; the inline card (remote transcript)
   *  has no close. Omitting it drops the × button. */
  onClose?: () => void
  /** Band variant (phone pass): the header toggle flips the sheet open /
   *  collapsed. The overlay/inline shells ignore it. */
  onToggle?: () => void
  /** Band sheet visibility (phone pass only). */
  open?: boolean
  /** `overlay` = floating card top-right (local chat); `inline` = in-flow
   *  card at the top of the transcript (remote twin); `band` = phone pass
   *  (V3/V4 pick, 2026-12-13): a collapsible ledger band under the chat
   *  header — collapsed it reports the tally + a 2px meter, expanded it
   *  shows the objective and checklist over the transcript. Same shell,
   *  same state colors, one extra mount. */
  variant?: 'overlay' | 'inline' | 'band'
}) {
  const completedCount = todos.filter((t) => t.status === 'completed').length
  const doneShare = todos.length ? (completedCount / todos.length) * 100 : 0
  return (
    <div
      className={`goals-card ${
        variant === 'inline'
          ? 'mb-2'
          : variant === 'band'
            ? 'goals-band' + (open ? ' goals-band--open' : '')
            : 'fixed right-5 top-5 z-[60] w-[min(340px,90vw)] flex flex-col max-h-[min(calc(100vh-7rem),calc(100dvh-7rem))]'
      }`}
      role="status"
      aria-label="Goal checklist"
    >
      {/* Phone band (V3/V4): the header IS the toggle. The caret flips with
          the state; the count and the meter line report progress while the
          sheet below stays collapsed to zero. */}
      {variant === 'band' ? (
        <button
          type="button"
          className="goals-head goals-band-head"
          aria-expanded={open}
          aria-label={open ? 'Collapse goal checklist' : 'Expand goal checklist'}
          onClick={() => onToggle?.()}
        >
          <span aria-hidden="true" className="goals-caret">◆</span>
          <span className="goals-title">goal</span>
          {iteration > 1 && (
            <span className="goals-sub goals-sub--sky">iteration {iteration}</span>
          )}
          {todos.length > 0 && (
            <span className="goals-count">{completedCount}/{todos.length} done</span>
          )}
          <span aria-hidden="true" className="goals-chev">{open ? '▴' : '▾'}</span>
        </button>
      ) : (
      <div className="goals-head">
        <span aria-hidden="true" className="goals-caret">◆</span>
        <span className="goals-title">goal</span>
        {iteration > 1 && (
          <span className="goals-sub goals-sub--sky">iteration {iteration}</span>
        )}
        {todos.length > 0 && (
          <span className="goals-count">{completedCount}/{todos.length} done</span>
        )}
        {onClose && (
          <button
            onClick={onClose}
            aria-label="Dismiss goal checklist"
            title="Dismiss"
            className="text-zinc-600 hover:text-zinc-300 ml-1"
          >
            ×
          </button>
        )}
      </div>
      )}
      {/* Band variants carry the objective + checklist in a collapsible
          sheet; the meter stays in the band head as the 2px bottom line.
          The overlay/inline shell keeps the original meter markup. */}
      {variant === 'band' ? (
        <div className="goals-band-sheet">
          <div className="goals-band-obj">{summary ? summarizeObjective(summary) : summarizeObjective(objective)}</div>
          <ul className="goals-band-list">
            {todos.map((t, i) => (
              <li key={i} className="goals-row">
                <span aria-hidden="true" className={`goals-box goals-box--${t.status === 'completed' ? 'done' : t.status === 'in_progress' ? 'work' : 'pend'}`} />
                <span
                  className={`min-w-0 break-words ${
                    t.status === 'completed'
                      ? 'goals-text--done'
                      : t.status === 'in_progress'
                        ? 'goals-text--work'
                        : 'goals-text--pend'
                  }`}
                >
                  {t.content}
                </span>
              </li>
            ))}
          </ul>
          <div className="goals-meter goals-band-meter" aria-hidden="true">
            <div className="goals-meter-fill" style={{ width: `${doneShare}%` }} />
            {completedCount < todos.length && (
              <div className="goals-meter-tip" style={{ left: `calc(${doneShare}% - 2px)` }} />
            )}
          </div>
        </div>
      ) : (
      <>
      {/* Design sign-off 2026-12-02 ("Instrument"): the 2px meter reports the
          same tally the header counts — fill = done share in the done-state
          emerald, tip = work in progress in working amber. Hueless when the
          checklist is empty or complete. */}
      {todos.length > 0 && (
        <div className="goals-meter" aria-hidden="true">
          <div
            className="goals-meter-fill"
            style={{ width: `${todos.length ? (completedCount / todos.length) * 100 : 0}%` }}
          />
          {completedCount < todos.length && (
            <div
              className="goals-meter-tip"
              style={{ left: `calc(${(completedCount / todos.length) * 100}% - 2px)` }}
            />
          )}
        </div>
      )}
      {/* #893: display-only summary — the verbatim objective stays in the
          store / message history / agent context; only the rendered text is
          shortened. #893 part 2: the model line (summary) wins when present;
          the deterministic cap is the pending + fallback state. The objective
          is the machine's target, so it sets in machine ink. */}
      {/* #1387: nothing to state as objective (fire-only remote chat, #1372's
          skip leaves both empty) renders NO objective line - the checklist
          still shows; the empty line above it was the #1365 leak's hollow
          sibling. */}
      {(summary || objective) && (
        <div className="goals-obj">{summary ? summarizeObjective(summary) : summarizeObjective(objective)}</div>
      )}
      <ul className="goals-list">
        {todos.map((t, i) => (
          <li key={i} className="goals-row">
            {/* checkbox row (design sign-off 2026-12-02): filled emerald box
                = done, pulsing amber box = working, hairline box = pending.
                Text ink follows state: struck ghost, bright, machine. */}
            <span aria-hidden="true" className={`goals-box goals-box--${t.status === 'completed' ? 'done' : t.status === 'in_progress' ? 'work' : 'pend'}`} />
            <span
              className={`min-w-0 break-words ${
                t.status === 'completed'
                  ? 'goals-text--done'
                  : t.status === 'in_progress'
                    ? 'goals-text--work'
                    : 'goals-text--pend'
              }`}
            >
              {t.content}
            </span>
          </li>
        ))}
      </ul>
      </>
      )}
    </div>
  )
}

/** Issue #279: memoized — a streaming delta only ever mutates ONE message
 *  object in the store (appendTextDelta clones just the touched message), so
 *  untouched rows keep reference identity and memo skips their re-render.
 *  Without this every delta re-rendered (and re-parsed markdown for) the
 *  whole transcript, compounding with stream rate. `live` stays in the
 *  compare: it flips independently of msg identity. */
const MessageView = memo(function MessageView({ msg, live, workspaceOverride }: { msg: ChatMessage; live?: boolean; workspaceOverride?: string | null }) {
  // Persisted failure markers (backend writes role='system' when a turn
  // dies): a slim machine line, not a fake agent message.
  // #1366: a handoff-brief receipt row (meta.handoff_brief) renders as a
  // labeled chip - the write is the event, the brief lives in the store.
  // The check rides ABOVE the system-row branch: the receipt is a system
  // row, and the branch below returns before any later check would run.
  if (msg.meta?.handoff_brief) {
    return <HandoffBriefChip brief={msg.meta.handoff_brief} />
  }
  if (msg.role === 'system') {
    if (!msg.content) return null
    let fileChanges: FileChangeSummary | undefined
    try {
      const parsed: unknown = JSON.parse(msg.content)
      if (
        parsed &&
        typeof parsed === 'object' &&
        'file_changes' in parsed &&
        parsed.file_changes &&
        typeof parsed.file_changes === 'object'
      ) {
        fileChanges = parsed.file_changes as FileChangeSummary
      }
    } catch {
      // not JSON — a genuine failure marker
    }
    if (fileChanges) {
      return (
        <div className="space-y-1 pl-3">
          <FileChangesSummary summary={fileChanges} />
        </div>
      )
    }
    // System notice mid-run (issue #428): a transient condition the turn
    // survived - rendered plainly, not as an error.
    try {
      const parsed: unknown = JSON.parse(msg.content)
      if (parsed && typeof parsed === 'object' && 'note' in (parsed as object)) {
        const note = (parsed as { note: string }).note
        return (
          <div className="pl-3">
            <div className="font-mono text-[11px] text-sky-300/90">◆ {note}</div>
          </div>
        )
      }
    } catch {
      // not JSON - fall through
    }
    // #1213: a context fold - the persistent marker of what the model can
    // still see after the history was compacted into a summary. The chip
    // pair (compact_history) shows the fold AS it happens; this row keeps
    // the record after the turn ends.
    try {
      const parsed: unknown = JSON.parse(msg.content)
      if (parsed && typeof parsed === 'object' && 'compaction' in (parsed as object)) {
        const c = (parsed as { compaction: { phase?: string; prompt_tokens?: number; rounds_folding?: number } }).compaction
        const bits: string[] = []
        if (c.rounds_folding) bits.push(`${c.rounds_folding} round${c.rounds_folding === 1 ? '' : 's'} folded`)
        // #1217: the engine stamps the MEASURED REQUEST size - the whole
        // pre-fold prompt, including the context the fold KEEPS (the keep
        // budget). Saying "tokens folded" overstated the fold; the honest
        // wording is the size the fold acted on.
        if (c.prompt_tokens) bits.push(`${(c.prompt_tokens / 1000).toFixed(0)}k tokens before fold`)
        if (c.phase) bits.push(c.phase)
        return (
          <div className="pl-3">
            <div className="font-mono text-[11px] text-violet-300/90">
              ◆ context folded{bits.length ? `: ${bits.join(' · ')}` : ''}
            </div>
          </div>
        )
      }
    } catch {
      // not JSON - fall through
    }
    // #844: post-turn completion verifier verdict. On failure the loop
    // surfaces the reason and the verifier's steer for the next iteration.
    try {
      const parsedGoal: unknown = JSON.parse(msg.content)
      if (parsedGoal && typeof parsedGoal === 'object' && 'goal' in (parsedGoal as object)) {
        const goal = ((parsedGoal as { goal: Record<string, unknown> }).goal) as {
          phase?: string
          passed?: boolean
          reason?: string
          nextAction?: string
        }
        const failed = goal.phase === 'verification_failed' || goal.passed === false
        return (
          <div className="pl-3 space-y-1">
            <div className={`font-mono text-[11px] ${failed ? 'text-amber-300/90' : 'text-sky-300/90'}`}>
              ◆ {failed ? 'Goal not verified' : 'Iteration'}{goal.reason ? ` — ${goal.reason}` : ''}
            </div>
            {goal.nextAction ? (
              <div className="font-mono text-[11px] text-zinc-400">→ {goal.nextAction}</div>
            ) : null}
          </div>
        )
      }
    } catch {
      // not JSON - fall through
    }
    // Invoked skill the backend registry doesn't know (chip rendered from the
    // UI list which can drift from the backend cache): say so plainly.
    try {
      const parsed: unknown = JSON.parse(msg.content)
      if (parsed && typeof parsed === 'object' && 'skill_not_found' in (parsed as object)) {
        const names = ((parsed as { skill_not_found: { skills?: string[] } }).skill_not_found.skills) ?? []
        return (
          <div className="pl-3">
            <div className="font-mono text-[11px] text-amber-300/90">
              ◆ Skill not found{names.length > 1 ? 's' : ''}: {names.join(', ')} — the skill was
              not loaded this turn. Refresh skills in Settings if it should exist.
            </div>
          </div>
        )
      }
    } catch {
      // not JSON — fall through
    }
    return (
      <div className="font-mono text-[11px] text-red-400/90">
        <span className="mr-1.5 text-zinc-600">⚠</span>
        {msg.content}
      </div>
    )
  }

  // Persisted tool-role messages (history load) render as one slim call row.
  if (msg.role === 'tool') {
    const tc = msg.toolCalls?.[0]
    if (!tc) return null
    return (
      <div className="pl-3">
        <ToolCallRow tc={tc} />
      </div>
    )
  }

  const isUser = msg.role === 'user'
  // #198: a scheduled fire's persisted effective prompt arrives tagged;
  // collapse it to a chip instead of the full-text bubble. The tag is the
  // source of truth (not chat type): only the scheduler's fire path ever
  // sets it, so hand-typed messages render unchanged in any chat.
  if (isUser && msg.meta?.agent_prompt) {
    return (
      <AgentPromptChip
        prompt={msg.content}
        fireLabel={msg.meta.fire_label}
      />
    )
  }
  // #1334: a watch-notice row (meta.watch_notice) renders as a labeled
  // chip - the same labeled-row family as peer notes: the owner reads
  // exactly what woke the chat and why.
  if (isUser && msg.meta?.watch_notice) {
    return (
      <WatchNoticeChip
        notice={msg.meta.watch_notice}
        body={msg.content}
      />
    )
  }
  // #1333: a peer-note row (meta.peer_note) renders as a labeled chip -
  // the note's body with the sender named, so the owner can read exactly
  // what crossed between agents without opening the raw row.
  if (isUser && msg.meta?.peer_note) {
    return (
      <PeerNoteChip
        note={msg.meta.peer_note}
        body={msg.content}
      />
    )
  }
  if (isUser) {
    return (
      <div className="flex justify-end">
        <div
          className={`max-w-[85%] rounded-lg border px-3 py-2 text-sm ${
            msg.queued
              ? 'border-dashed border-zinc-600 bg-zinc-800/60 text-zinc-100'
              : ' border-blue-500/45 bg-[rgba(74,144,217,0.08)] text-[#e6eef7]'
          }`}
        >
          {msg.queued && (
            <div className="mb-1 text-right font-mono text-[10px] uppercase tracking-widest text-zinc-500">
              queued · lands next boundary
            </div>
          )}
          {msg.images?.length ? (
            <div className="mb-1.5 flex flex-wrap justify-end gap-1.5">
              {msg.images.map((rel, i) => (
                <img
                  key={i}
                  src={imageSrc(rel)}
                  alt="attachment"
                  title="click to open full size"
                  className="max-h-40 cursor-zoom-in rounded border border-zinc-700"
                  onClick={() => useAgent.getState().setLightboxSrc(rel)}
                />
              ))}
            </div>
          ) : null}
          {(() => {
            // Chips from structured records (#142), or — display-only — from
            // exact-match legacy parsing of old raw-concatenated rows (#144).
            // Legacy rows strip the attachment text from the displayed copy;
            // rows that already carry structured records keep msg.content
            // verbatim (replay sends it as-is, so nothing may be hidden).
            const legacy =
              msg.attachments?.length
                ? null
                : parseLegacyAttachments(msg.content)
            const chips = msg.attachments ?? legacy?.attachments
            const text = legacy ? legacy.text : msg.content
            return (
              <>
                {chips?.length ? (
                  <div className="mb-1.5 flex flex-wrap justify-end gap-1">
                    {chips.map((a, i) => (
                      <ExpandableAttachmentChip key={i} a={a} workspaceOverride={workspaceOverride} />
                    ))}
                  </div>
                ) : null}
                <div className="whitespace-pre-wrap break-words">{text}</div>
              </>
            )
          })()}
          {msg.skills?.length ? (
            <div className="mt-1.5 flex flex-wrap justify-end gap-1">
              {msg.skills.map((name) => (
                <span
                  key={name}
                  title={`Skill loaded for this turn: ${name}`}
                  className="inline-flex items-center gap-1.5 rounded border border-zinc-700 px-1.5 py-px font-mono text-[10px] leading-[1.4] text-indigo-300"
                >
                  <span aria-hidden="true" className="h-1 w-1 flex-none rounded-full bg-indigo-400" />
                  <span className="text-[10px] uppercase tracking-[0.1em] text-zinc-500">Skill</span>
                  {name}
                </span>
              ))}
            </div>
          ) : null}
        </div>
      </div>
    )
  }

  // Plan-approval boundary: this message is the planning emission when it
  // carries an APPROVED exit_plan call (a revised/rejected one keeps the
  // same message going — planning continues there). Once approved it folds
  // to a one-line header; the execution runs in the next message.
  const exitCalls = msg.toolCalls?.filter((t) => t.name === 'exit_plan') ?? []
  const planApproved = exitCalls.some(
    (c) => (c.result as { decision?: string } | undefined)?.decision === 'approved',
  )
  const inlineSubAgents = (msg.toolCalls ?? []).filter(
    (call) => call.name === 'spawn_agent' && call.subAgent,
  )

  // Say-only emission fallback: a model emission that carried ALL its text
  // inside the <say> briefing (no chat text before the tag) persisted as an
  // empty string — a blank row above the tool calls. The briefing is readable
  // prose; show it as the chat body rather than a blank line. Speech still
  // reads the same line (msg.say is unchanged).
  const chatText = msg.content || msg.say || ''
  // #207: the captured briefing as a reading aid — only on messages that
  // also carry chat text (a say-only emission's briefing IS the body; the
  // fallback above must not be duplicated). #226: briefings persist on the
  // row, so reloaded turns render their say-line too.
  const showSayLine = useAgent((s) => s.sayInChat) && !!msg.content && !!msg.say
  const body = (
    <>
      {chatText ? (
        <div className="text-sm leading-relaxed text-zinc-200">
          <AgentMarkdown content={chatText} />
        </div>
      ) : null}
      {showSayLine ? (
        <em className="say-line mt-1.5 block text-xs italic text-zinc-500">
          {msg.say}
        </em>
      ) : null}
      {!inlineSubAgents.length && live ? (
        <ToolTicker calls={msg.toolCalls ?? []} />
      ) : !inlineSubAgents.length && msg.toolCalls?.length ? (
        <TraceLine calls={msg.toolCalls} />
      ) : null}
      {!chatText && !msg.toolCalls?.length && (
        <span className="run-pulse font-mono text-sm text-zinc-500">▊</span>
      )}
      {/* Issue #43: live "waiting for <provider> · <elapsed>s" while the
          chat call is pending (the dots above stop being the whole story). */}
      {live && <ModelCallWaiting />}
    </>
  )

  if (planApproved) {
    return <PlanningFold msg={msg} body={body} />
  }

  // Issue #63: answered ask_user questions render as anchor cards in
  // chronological order, interleaved with the turn's emission text at the
  // call's contentOffset (where the question was asked relative to the
  // block's text). Every answered question gets its own card - a turn with
  // two questions renders two cards. Rows recorded before offsets existed
  // fall back to card(s) above the body, preserving the old top-anchor look.
  const allCalls = msg.toolCalls ?? []
  const asks = allCalls.filter((t) => t.name === 'ask_user' && t.result !== undefined)
  const ordered = [...asks].sort(
    (a, b) => (a.contentOffset ?? -1) - (b.contentOffset ?? -1),
  )
  const chronological =
    ordered.length > 0 && ordered.every((t) => (t.contentOffset ?? -1) >= 0)
  const anchorFor = (t: ToolCall) => (
    <QuestionAnchor key={t.id} tc={t} after={allCalls.slice(allCalls.indexOf(t) + 1)} />
  )
  // ONE segmentation decides the render (#275): every agent message — plain
  // streaming or anchor-interleaved — goes through emissionSegments, whose
  // keys are stable across mid-stream boundary insertions (keyed by each
  // segment's starting cursor offset). But keys alone were not enough:
  // the text INSIDE each segment also has to survive a delta, which is
  // AgentMarkdown's job (StreamText append-only text commit, #275). Legacy
  // rows whose answered asks lack offsets fall back to the chronological
  // (qa-seg) render below.
  const canInterleave = emissionSegments(msg) !== null
  const interleaved: ReactNode[] = []
  if (canInterleave) {
    for (const seg of emissionSegments(msg)!) {
      if (seg.anchor) {
        interleaved.push(
          seg.anchor.name === 'spawn_agent' && seg.anchor.subAgent ? (
            <SubAgentBlock key={seg.key} run={seg.anchor.subAgent} />
          ) : seg.anchor.name === 'spawn_agent' ? (
            // Failed spawn (unknown agent type / empty prompt): the backend
            // errors before emitting sub_agent_spawned, so this call never
            // grows a subAgent — render its error as a plain tool row, not
            // an answered question (and not the QuestionAnchor fallback).
            <ToolCallRow key={seg.key} tc={seg.anchor} />
          ) : isInlineImageAnchor(seg.anchor) ? (
            // #401: the generated image IS the message - ToolCallRow's
            // inline branch shows the artwork with its audit chip + [+]
            // expander (prompt/args), at the spot the turn emitted it.
            <ToolCallRow key={seg.key} tc={seg.anchor} />
          ) : (
            <QuestionAnchor
              key={seg.key}
              tc={seg.anchor}
              after={allCalls.slice(allCalls.indexOf(seg.anchor) + 1)}
            />
          ),
        )
      } else {
        interleaved.push(
          <div key={seg.key} data-agent-emission="" className="text-sm leading-relaxed text-zinc-200">
            {/* Say-only emission fallback: empty content + a captured
                briefing renders the briefing as the body (not a blank row). */}
            <AgentMarkdown content={seg.content || chatText} />
          </div>,
        )
      }
    }
    // Parity with the old fallback (#275): a live spawn_agent whose run has
    // no recorded offset yet renders after the body, as before.
    for (const call of inlineSubAgents) {
      if (typeof call.contentOffset !== 'number') {
        interleaved.push(<SubAgentBlock key={`subagent-${call.id}`} run={call.subAgent!} />)
      }
    }
  }
  const segments: ReactNode[] = []
  if (chronological) {
    let cursor = 0
    for (const t of ordered) {
      const cut = Math.min(Math.max(t.contentOffset ?? 0, cursor), msg.content.length)
      if (cut > cursor) {
        segments.push(
          <div key={`qa-seg-${cursor}`} className="text-sm leading-relaxed text-zinc-200">
            <AgentMarkdown content={msg.content.slice(cursor, cut)} />
          </div>,
        )
        cursor = cut
      }
      segments.push(anchorFor(t))
    }
    if (cursor < msg.content.length) {
      segments.push(
        <div key={`qa-seg-${cursor}`} className="text-sm leading-relaxed text-zinc-200">
          <AgentMarkdown content={msg.content.slice(cursor)} />
        </div>,
      )
    }
  }

  return (
        <div data-agent-card="" className="mv-card">
          <div className="mb-0.5 flex items-center gap-2 select-none font-mono text-[10px] uppercase tracking-widest text-zinc-500 mv-label">
            agent
            {/* Stop control on the message currently being read aloud. */}
            <MessageStopButton msgId={msg.id} />
          </div>
          {msg.implementsPlan && <PlanBanner plan={msg.implementsPlan} />}
          {canInterleave ? (
            <>
              {interleaved}
              {/* #275: the unified segmentation owns the emission text; the say
                  briefing line and the empty-content caret keep body parity. */}
              {showSayLine ? (
                <em className="say-line mt-1.5 block text-xs italic text-zinc-500">
                  {msg.say}
                </em>
              ) : null}
              {!msg.content && !(msg.toolCalls ?? []).length && (
                <span className="run-pulse font-mono text-sm text-zinc-500">▊</span>
              )}
              {live && (
                <ToolTicker calls={(msg.toolCalls ?? []).filter((call) => call.name !== 'spawn_agent')} />
              )}
              {!live && allCalls.some((call) => call.name !== 'spawn_agent') && (
                <TraceLine calls={allCalls.filter((call) => call.name !== 'spawn_agent')} />
              )}
              {live && <ModelCallWaiting />}
            </>
          ) : chronological ? (
            <>
              {segments}
              {allCalls.some((call) => call.name !== 'spawn_agent') ? (
                live
                  ? <ToolTicker calls={allCalls.filter((call) => call.name !== 'spawn_agent')} />
                  : <TraceLine calls={allCalls.filter((call) => call.name !== 'spawn_agent')} />
              ) : null}
              {live && <ModelCallWaiting />}
            </>
          ) : (
            <>
              {ordered.map((call) => (
                <QuestionAnchor key={call.id} tc={call} after={allCalls.slice(allCalls.indexOf(call) + 1)} />
              ))}
              {body}
            </>
          )}
        </div>
  )
})

// Tests import MessageView by name; the memo wrapper keeps the identity.
export { MessageView }

/** Collapsed planning emission: everything the model said/did before its
 *  exit_plan call was approved, behind one sky header. Expandable for the
 *  full reasoning trail (text + trace, exactly the normal message body). */
function PlanningFold({ msg, body }: { msg: ChatMessage; body: ReactNode }) {
  const [open, setOpen] = useState(false)
  const n = msg.toolCalls?.length ?? 0
  return (
    <div className="lg-card mb-2">
      <button
        className="lg-head"
        onClick={() => setOpen((o) => !o)}
      >
        {planHeader(open, `${n} call${n === 1 ? '' : 's'} · approved`)}
      </button>
      {open && <div className="mt-0.5">{body}</div>}
    </div>
  )
}

/** QuestionAnchor header (ledger): "▾ question #ask · answered … hide/show". */
function qaHeader(open: boolean) {
  return (
    <>
      <span aria-hidden="true" className="lg-caret">{open ? '▾' : '▸'}</span>
      <span className="lg-title">question</span>
      <span className="lg-sub">#ask · answered</span>
      <span className="ml-auto lg-sub">{open ? 'hide' : 'show'}</span>
    </>
  )
}
/** exit_plan trace header (ledger): "▾ plan #exit_plan · <status> … hide/show". */
function planHeader(open: boolean, status: string) {
  return (
    <>
      <span aria-hidden="true" className="lg-caret">{open ? '▾' : '▸'}</span>
      <span className="lg-title">plan</span>
      <span className="lg-sub">#exit_plan · {status}</span>
      <span className="ml-auto lg-sub">{open ? 'hide' : 'show'}</span>
    </>
  )
}

/** Issue #63: persistent anchor for an answered mid-run ask_user question.
 *  The live AskUserCard above the composer vanishes the moment the answer
 *  arrives, and the Q&A then hides inside the collapsed trace — so every
 *  answered question renders as an inline card at its chronological spot
 *  (the caller slices the turn text at the call's contentOffset): the
 *  question + the chosen answer (AskUserTrace), and a one-line summary of
 *  what the agent did next (the calls after it in the same turn).
 *  Open by default, collapsible; works live and after reload. */
function QuestionAnchor({ tc, after }: { tc: ToolCall; after: ToolCall[] }) {
  const [open, setOpen] = useState(true)
  return (
    <div className="lg-card mb-2">
      <button
        className="lg-head"
        onClick={() => setOpen((o) => !o)}
      >
        {qaHeader(open)}
      </button>
      {open && (
        <div className="lg-sheet">
          <AskUserTrace tc={tc} />
          {/* The calls after the question, as a real expandable trace. The
              old "→ did next" line was CallNameCounts text that mimicked the
              turn's trace summary (same glyphs, same ×N counts) but had no
              click target — it read as the chip row while never expanding.
              spawn_agent calls stay out: they render as their own block in
              the flow, matching the turn-level trace's filter. The guard
              tests the FILTERED list — an ask followed only by spawns would
              otherwise render a "0 calls" toggle that expands to nothing
              (CodeRabbit #692). */}
          {(() => {
            const trace = after.filter((call) => call.name !== 'spawn_agent')
            return trace.length > 0 ? <TraceLine calls={trace} /> : null
          })()}
        </div>
      )}
    </div>
  )
}

/** Header on the execution half of a plan turn: the approved plan sits
 *  above the tool calls so what the model is implementing stays visible.
 *  Plan body collapsible; open by default, scrolled if long. */
function PlanBanner({ plan }: { plan: string }) {
  const [open, setOpen] = useState(true)
  return (
    <div className="lg-card mb-2">
      <button className="lg-head" onClick={() => setOpen((o) => !o)}>
        <span aria-hidden="true" className="lg-caret">{open ? '▾' : '▸'}</span>
        <span className="lg-title">plan</span>
        <span className="lg-sub">#approved · implementing</span>
        <span className="ml-auto lg-sub">{open ? 'hide plan' : 'show plan'}</span>
      </button>
      {open && (
        <div className="max-h-64 overflow-y-auto">
          <AgentMarkdown content={plan} />
        </div>
      )}
    </div>
  )
}

/** Stop control for the message currently being read aloud: a small square
 *  next to the "agent" label while that message's audio plays. */
function MessageStopButton({ msgId }: { msgId: string }) {
  const speakingMsgId = useTts((s) => s.speakingMsgId)
  const stop = useTts((s) => s.stop)
  if (speakingMsgId !== msgId) return null
  return (
    <button
      className="rounded border border-amber-600/70 px-1 leading-none text-amber-300 hover:bg-zinc-800"
      title="Stop reading aloud"
      aria-label="Stop reading aloud"
      onClick={stop}
    >
      <svg width="8" height="8" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true">
        <rect x="1" y="1" width="6" height="6" rx="1" />
      </svg>
    </button>
  )
}
// ---------------------------------------------------------------- preview modal (Q44)

/** File preview as a modal overlay over the chat; Esc or backdrop closes. */
export function PreviewModal() {
  // #1107: field selectors instead of the full store - an unrelated write
  // (model call, tape, another conversation's status) must not re-render
  // the idle modal's host component.
  const workspace = useAgent((s) => s.workspace)
  const previewPath = useAgent((s) => s.previewPath)
  const setPreviewPath = useAgent((s) => s.setPreviewPath)
  const [file, setFile] = useState<{
    path: string
    content: string
    total_lines: number
    end_line: number
    truncated: boolean
  } | null>(null)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    if (!previewPath) {
      setFile(null)
      return
    }
    setErr(null)
    previewFile(workspace, previewPath)
      .then(setFile)
      .catch((e) => setErr(String(e)))
  }, [workspace, previewPath])

  if (!previewPath) return null
  return (
    <DialogShell
      onClose={() => setPreviewPath(null)}
      panelClassName="flex max-h-[90%] w-full max-w-3xl flex-col overflow-hidden rounded-lg   bg-zinc-900 shadow-2xl"
      panelRole="dialog"
      panelLabel={`Preview: ${previewPath}`}
    >
      <div className="flex items-center justify-between   px-3 py-2">
        <h2 className="truncate font-mono text-xs text-zinc-300">{previewPath}</h2>
        <button
          className="ml-2 text-[10px] text-zinc-500 hover:text-zinc-300"
          onClick={() => setPreviewPath(null)}
        >
          close
        </button>
      </div>
      {err && <p className="p-2 text-[10px] text-red-400">{err}</p>}
      {file && (
        <div className="flex-1 overflow-auto">
          <CodeBlock code={file.content} lang={langOf(file.path)} />
          {file.truncated && (
            <p className="px-2 pb-2 text-[10px] text-zinc-500">
              Showing lines 1-{file.end_line} of {file.total_lines}.
            </p>
          )}
        </div>
      )}
    </DialogShell>
  )
}

// ---------------------------------------------------------------- image viewer (#50)

/** Zoom factors cycled by the +/- buttons (1x = fit). */
const LIGHTBOX_ZOOMS = [1, 2, 4]

/** Toolbar button chrome shared by the close, save and zoom controls. */
const LIGHTBOX_BTN =
  'rounded px-1.5 text-sm leading-6 text-zinc-300 hover:bg-[#2e2e2e]'

/** Clamp a pan offset to ±max so a zoomed image can't be dragged clean out
 *  of view (max 0 = no overflow on that axis = no panning there). */
const clampPan = (v: number, max: number) => Math.min(max, Math.max(-max, v))

/**
 * Full-resolution image viewer (#50): a lightbox that opens IN-APP instead of
 * the previous external-browser hop. Two entry points feed it via the global
 * `lightboxSrc` store field:
 *  - chat attachment thumbnails (data: URL or stored rel path)
 *  - any tool-result image rendered in the audit trail (screenshot /
 *    observe-crop / view_image / fetch_image / MCP images)
 * One shared instance is mounted in App, exactly like PreviewModal.
 *
 * Save (#50 follow-up, the dad-session gap): the webview's native context
 * menu had no usable save/open affordance on the Linux webview, so the
 * lightbox carries an explicit Save button and a right-click menu with the
 * same actions plus Copy (paste the image into chat/mail/editor). The bytes
 * come back through the same image URL the <img> renders, so the LAN token
 * is handled by imageUrl/remoteDeviceImageUrl.
 */
export function ImageLightbox() {
  // #1107: field selectors, same rule as PreviewModal.
  const lightboxSrc = useAgent((s) => s.lightboxSrc)
  const setLightboxSrc = useAgent((s) => s.setLightboxSrc)
  const [zoom, setZoom] = useState(0) // index into LIGHTBOX_ZOOMS; 0 = fit-to-screen
  const [pan, setPan] = useState({ x: 0, y: 0 })
  const drag = useRef<{ sx: number; sy: number; ox: number; oy: number; maxX: number; maxY: number; moved: boolean } | null>(null)
  const [menuOpen, setMenuOpen] = useState(false)
  const [menuAt, setMenuAt] = useState({ x: 0, y: 0 })
  const [saveNote, setSaveNote] = useState<string | null>(null)
  const saveNoteTimer = useRef<number | null>(null)
  // Copy shares the note line and the generation guard with save: a late
  // "copied" result must not surface under a different image either.
  const [copyBusy, setCopyBusy] = useState(false)
  // Busy-state cleanup gets its OWN identity (CodeRabbit #1277): Save
  // advancing the shared saveGeneration must not strand the toolbar Copy
  // button disabled - the note ordering stays on the shared generation.
  const copyGeneration = useRef(0)
  // Late save results belong to the image they started on: bumped on image
  // switch and unmount so an in-flight save can never write its note under
  // a different image (CodeRabbit #1266 round).
  const saveGeneration = useRef(0)
  // The menu's measured height for the viewport clamp (#1277): three rows
  // exceed the 80px reservation, so the Close row could clip off-screen.
  const menuRef = useRef<HTMLDivElement | null>(null)
  const [menuHeight, setMenuHeight] = useState(80)

  // Any (re)open resets to fit — a stale zoom from a previous image must not
  // carry into the next one. The menu and save note are per-image state too.
  useEffect(() => {
    setZoom(0)
    setPan({ x: 0, y: 0 })
    setMenuOpen(false)
    if (saveNoteTimer.current) window.clearTimeout(saveNoteTimer.current)
    setSaveNote(null)
    setCopyBusy(false)
    saveGeneration.current++
    copyGeneration.current++
  }, [lightboxSrc])

  // Unmount cleanup for the save-note auto-clear timer.
  useEffect(
    () => () => {
      saveGeneration.current++
      copyGeneration.current++
      if (saveNoteTimer.current) window.clearTimeout(saveNoteTimer.current)
    },
    [],
  )

  // Back at fit there is no overflow, so a stale pan offset from a previous
  // zoom level would visibly re-apply on the next zoom-in. Zero it here —
  // covers both the − button reaching 1x and the + cycle wrapping.
  useEffect(() => {
    if (zoom === 0) setPan({ x: 0, y: 0 })
  }, [zoom])

  // Measure the open menu's real height for the viewport clamp (#1277):
  // the three rows render taller than the old 80px reservation, and the
  // body cannot scroll to expose a clipped Close row.
  useLayoutEffect(() => {
    if (menuOpen && menuRef.current) {
      setMenuHeight(menuRef.current.offsetHeight || 80)
    }
  }, [menuOpen])

  // Esc closes (menu first if it is open), matching PreviewModal and the
  // dialog shells. The callback lives above the early return so hook order
  // stays constant between open and closed renders.
  const closeOrDismissMenu = useCallback(() => {
    if (menuOpen) {
      setMenuOpen(false)
      return
    }
    setLightboxSrc(null)
  }, [menuOpen, setLightboxSrc])
  useEscClose(!!lightboxSrc, closeOrDismissMenu)
  if (!lightboxSrc) return null
  const src = imageSrc(lightboxSrc)
  const zoomed = zoom > 0

  // Save: fetch the bytes the <img> already renders and re-save them from a
  // blob URL — the `download` attribute is ignored cross-origin under Tauri
  // (same story as exportConversationMarkdown), so a plain <a download> link
  // would not work. Remote-device refs resolve through remoteDeviceImageUrl.
  const save = async () => {
    setMenuOpen(false)
    const gen = ++saveGeneration.current
    try {
      let saveSrc = src
      if (!src.startsWith('data:')) {
        const m = lightboxSrc.startsWith('remote-image:')
          ? lightboxSrc.split(':')
          : null
        saveSrc = m
          ? remoteDeviceImageUrl(m[1], m.slice(2).join(':'))
          : imageUrl(lightboxSrc)
      }
      // A data URL carries no usable basename (the split would land mid
      // base64) - fall back to a plain name for those only.
      const name = src.startsWith('data:') ? 'image.png' : lightboxSrc
      await saveImageFromUrl(saveSrc, name)
      if (gen !== saveGeneration.current) return
      if (saveNoteTimer.current) window.clearTimeout(saveNoteTimer.current)
      setSaveNote('saved to your downloads')
      saveNoteTimer.current = window.setTimeout(() => setSaveNote(null), 2500)
    } catch (e) {
      if (gen !== saveGeneration.current) return
      if (saveNoteTimer.current) window.clearTimeout(saveNoteTimer.current)
      setSaveNote(`save failed — ${(e as Error).message}`)
      saveNoteTimer.current = window.setTimeout(() => setSaveNote(null), 5000)
    }
  }

  // Copy: same URL resolution as save, but the bytes land on the clipboard
  // (ClipboardItem) instead of a download. Failures surface on the shared
  // note line, behind the same generation guard.
  const copy = async () => {
    setMenuOpen(false)
    setCopyBusy(true)
    // The note guard stays shared with save; the busy cleanup uses the
    // copy's own identity so a Save click cannot strand the button.
    const gen = ++saveGeneration.current
    const copyGen = ++copyGeneration.current
    try {
      let copySrc = src
      if (!src.startsWith('data:')) {
        const m = lightboxSrc.startsWith('remote-image:')
          ? lightboxSrc.split(':')
          : null
        copySrc = m
          ? remoteDeviceImageUrl(m[1], m.slice(2).join(':'))
          : imageUrl(lightboxSrc)
      }
      // The generation guard runs at the clipboard boundary too (CodeRabbit
      // #1277): a copy superseded by a newer one must not land on the
      // clipboard after the newer one, even if it finishes later.
      await copyImageFromUrl(copySrc, () => copyGen === copyGeneration.current)
      if (gen !== saveGeneration.current) return
      if (saveNoteTimer.current) window.clearTimeout(saveNoteTimer.current)
      setSaveNote('copied to clipboard')
      saveNoteTimer.current = window.setTimeout(() => setSaveNote(null), 2500)
    } catch (e) {
      if (gen !== saveGeneration.current) return
      if (saveNoteTimer.current) window.clearTimeout(saveNoteTimer.current)
      setSaveNote(`copy failed — ${(e as Error).message}`)
      saveNoteTimer.current = window.setTimeout(() => setSaveNote(null), 5000)
    } finally {
      if (copyGen === copyGeneration.current) setCopyBusy(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex flex-col items-center justify-center overflow-hidden bg-[#1e1e1e]/95 p-6"
      onPointerDown={(e) => {
        if (menuOpen) {
          setMenuOpen(false)
          return
        }
        // A right-click's button-down must not close the lightbox - the
        // contextmenu that follows it should open the menu.
        if (e.button !== 0) return
        if (e.target === e.currentTarget) setLightboxSrc(null)
        else e.stopPropagation()
      }}
      // The scrim owns the whole viewport; right-click anywhere on it opens
      // the save menu instead of the (often empty) native webview menu.
      // contextmenu bubbles from the image, so one handler covers both.
      onContextMenu={(e) => {
        e.preventDefault()
        setMenuAt({ x: e.clientX, y: e.clientY })
        setMenuOpen(true)
      }}
    >
      {/* Spotlight staging: the image is the floating artifact - console-toned
          scrim, hairline frame, the modal shadow (#1260 variants, V3). */}
      <div
        className="flex min-h-0 w-full flex-1 items-center justify-center"
        onPointerDown={(e) => {
          if (e.button !== 0) return
          // The wrapper fills the viewport above the pill, so empty space
          // here is backdrop - the scrim's target check alone would miss
          // it. With the menu open, the first press only dismisses it.
          if (menuOpen) {
            setMenuOpen(false)
            return
          }
          if (e.target === e.currentTarget) setLightboxSrc(null)
        }}
      >
        <img
          src={src}
          alt="full-size image"
          draggable={false}
          className={`max-h-full max-w-full select-none rounded-lg border border-[#444444] shadow-[0_25px_50px_-12px_rgba(0,0,0,0.25)] ${zoomed ? 'max-w-none cursor-grab' : 'cursor-zoom-in'}`}
          style={
            zoomed
              ? { transform: `translate(${pan.x}px, ${pan.y}px) scale(${LIGHTBOX_ZOOMS[zoom]})` }
              : undefined
          }
          onPointerDown={(e) => {
            // Non-primary buttons do nothing here (#1289): the scrim and the
            // stage wrapper guard the same way, so a right-click's pointer-down
            // flows through to the scrim's onContextMenu instead of zooming
            // the image or arming a pan drag under the menu.
            if (e.button !== 0) return
            e.stopPropagation()
            if (!zoomed) {
              setZoom(1)
              return
            }
            // Pan range: how far the scaled image may translate before its
            // far edge meets the viewport edge (the flex centers it, so each
            // direction gets half the total overflow). translate() runs
            // POST-scale in screen pixels - its argument needs no /factor.
            const factor = LIGHTBOX_ZOOMS[zoom]
            const el = e.currentTarget
            const box = el.parentElement
            const overflow = (axis: 'clientWidth' | 'clientHeight') =>
              box ? Math.max(0, el[axis] * factor - box[axis]) / 2 : 0
            // Pointer capture keeps the drag tracking even when the cursor
            // outruns the image - no janky mid-pan tracking loss. Guarded:
            // jsdom and older webviews may not implement it.
            try {
              el.setPointerCapture(e.pointerId)
            } catch {
              /* per-element drag still works */
            }
            drag.current = {
              sx: e.clientX,
              sy: e.clientY,
              ox: pan.x,
              oy: pan.y,
              maxX: overflow('clientWidth'),
              maxY: overflow('clientHeight'),
              moved: false,
            }
          }}
          onPointerMove={(e) => {
            const d = drag.current
            if (!d) return
            // Latch once the gesture is a real drag: a release that lands
            // near its own start after a drag must not toggle to fit.
            if (Math.hypot(e.clientX - d.sx, e.clientY - d.sy) >= 4) d.moved = true
            setPan({
              x: clampPan(d.ox + (e.clientX - d.sx), d.maxX),
              y: clampPan(d.oy + (e.clientY - d.sy), d.maxY),
            })
          }}
          onPointerUp={(e) => {
            const d = drag.current
            drag.current = null
            // A click that never dragged toggles back to fit - the zoom-in
            // click's inverse (#1260 follow-up). Primary button only, so a
            // right-click's release never resets the zoom.
            if (d && e.button === 0 && !d.moved) {
              setZoom(0)
              setPan({ x: 0, y: 0 })
            }
          }}
          onPointerCancel={() => (drag.current = null)}
        />
      </div>
      {/* One control pill, docked under the artifact. */}
      {/* relative z-10: the zoomed image is a transformed element with its own stacking context - unlayered chrome would paint under it. */}
      <div className="relative z-10 mt-3 flex items-center gap-0.5 rounded-lg border border-zinc-700 bg-zinc-800/95 px-2 py-1 shadow-[0_20px_25px_-5px_rgba(0,0,0,0.1),0_8px_10px_-6px_rgba(0,0,0,0.1)]">
        <button
          title="Zoom in (at max, cycles back to fit)"
          aria-label="Zoom in"
          className={LIGHTBOX_BTN}
          onClick={() => setZoom((z) => (z + 1) % LIGHTBOX_ZOOMS.length)}
        >
          +
        </button>
        <span className="min-w-10 text-center font-mono text-[11px] text-zinc-400">
          {LIGHTBOX_ZOOMS[zoom]}x
        </span>
        <button
          title="Zoom out"
          aria-label="Zoom out"
          className={LIGHTBOX_BTN}
          onClick={() => setZoom((z) => (z > 0 ? z - 1 : z))}
        >
          −
        </button>
        <button
          title="Reset zoom and pan"
          className="ml-1 rounded px-1.5 font-mono text-[11px] leading-6 text-zinc-400 hover:bg-[#2e2e2e] hover:text-zinc-200"
          onClick={() => {
            setZoom(0)
            setPan({ x: 0, y: 0 })
          }}
        >
          reset
        </button>
        <span className="mx-0.5 h-4 w-px bg-zinc-700" aria-hidden="true" />
        <button
          title="Save a copy to your downloads (or right-click the image)"
          aria-label="Save image"
          className="rounded bg-blue-600 px-2.5 text-sm leading-6 text-white hover:bg-blue-500 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-500"
          onClick={() => void save()}
        >
          save
        </button>
        <button
          title="Copy the image to the clipboard (or right-click the image)"
          aria-label="Copy image"
          className="rounded bg-zinc-600 px-2.5 text-sm leading-6 text-white hover:bg-zinc-500 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-500 disabled:opacity-60"
          disabled={copyBusy}
          onClick={() => void copy()}
        >
          copy
        </button>
        <button
          title="Close (esc)"
          aria-label="Close"
          className={LIGHTBOX_BTN}
          onClick={() => setLightboxSrc(null)}
        >
          ✕
        </button>
      </div>
      {saveNote ? (
        <p
          className={`relative z-10 mt-2 shrink-0 text-center text-[11px] ${saveNote.startsWith('save failed') ? 'text-red-400' : 'text-amber-300'}`}
          role="status"
        >
          {saveNote}
        </p>
      ) : (
        <p className="relative z-10 mt-2 shrink-0 text-center font-mono text-[10px] text-zinc-400">
          {zoomed
            ? 'click to fit · drag to pan · right-click to save or copy · esc to close'
            : 'click to zoom · right-click to save or copy · esc to close'}
        </p>
      )}
      {menuOpen &&
        createPortal(
          <>
            {/* #282 (search-menu precedent): inside #root the UiScale CSS zoom
                makes left/top resolve in zoomed units, so an at-cursor menu
                drifts by (zoom-1) x cursor and its clamp misses. As a body
                child it shares the viewport space clientX/clientY report. */}
            <div
              className="fixed inset-0 z-40"
              onPointerDown={() => setMenuOpen(false)}
              onContextMenu={(e) => {
                // Right-click elsewhere moves the menu to the new cursor
                // instead of dismissing it (native context-menu behavior).
                e.preventDefault()
                setMenuAt({ x: e.clientX, y: e.clientY })
                setMenuOpen(true)
              }}
            />
            <div
              ref={menuRef}
              role="menu"
              aria-label="Image actions"
              className="fixed z-50 min-w-32 rounded border border-zinc-700 bg-zinc-800 py-1 shadow-[0_20px_25px_-5px_rgba(0,0,0,0.1),0_8px_10px_-6px_rgba(0,0,0,0.1)]"
              style={{
                left: Math.min(menuAt.x, (typeof window !== 'undefined' ? window.innerWidth : 1024) - 160),
                // Clamp against the menu's FULL rendered height (CodeRabbit
                // #1277): three rows exceed the old 80px reservation, so the
                // Close row could clip off-screen near the bottom edge. The
                // measured height (useLayoutEffect below) keeps the first
                // render's 80px fallback for the unmounted case.
                top: Math.min(
                  menuAt.y,
                  (typeof window !== 'undefined' ? window.innerHeight : 768) - menuHeight,
                ),
              }}
            >
              <button
                type="button"
                role="menuitem"
                className="block w-full px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-[#2e2e2e]"
                onClick={() => void save()}
              >
                Save image…
              </button>
              <button
                type="button"
                role="menuitem"
                className="block w-full px-3 py-1.5 text-left text-xs text-zinc-200 hover:bg-[#2e2e2e]"
                onClick={() => void copy()}
              >
                Copy image
              </button>
              <button
                type="button"
                role="menuitem"
                className="block w-full px-3 py-1.5 text-left text-xs text-zinc-400 hover:bg-[#2e2e2e]"
                onClick={() => {
                  setMenuOpen(false)
                  setLightboxSrc(null)
                }}
              >
                Close
              </button>
            </div>
          </>,
          document.body,
        )}
    </div>
  )
}

// ---------------------------------------------------------------- dialogs

/** Shared modal chrome: scrim, Esc, backdrop click. All in-app dialogs
 *  build on this so Esc/backdrop behavior matches PreviewModal. */
function DialogShell({ children, onClose, panelClassName, panelRole, panelLabel }: { children: React.ReactNode; onClose: () => void; panelClassName?: string; panelRole?: 'dialog' | 'alertdialog'; panelLabel?: string }) {
  useEscClose(true, onClose)
  // Focus trap: Tab cycles inside the panel so keyboard focus can't wander
  // to controls hidden under the scrim.
  const trapRef = useRef<HTMLDivElement | null>(null)
  const trapTab = (e: React.KeyboardEvent) => {
    if (e.key !== 'Tab' || !trapRef.current) return
    const focusables = trapRef.current.querySelectorAll<HTMLElement>(
      'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
    )
    if (focusables.length === 0) return
    const first = focusables[0]
    const last = focusables[focusables.length - 1]
    const active = document.activeElement
    if (e.shiftKey && (active === first || !trapRef.current.contains(active))) {
      e.preventDefault()
      last.focus()
    } else if (!e.shiftKey && (active === last || !trapRef.current.contains(active))) {
      e.preventDefault()
      first.focus()
    }
  }
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-8"
      onClick={onClose}
    >
      <div
        ref={trapRef}
        onKeyDown={trapTab}
        className={panelClassName ?? "w-full max-w-sm rounded-lg   bg-zinc-900 shadow-2xl"}
        role={panelRole}
        aria-label={panelLabel}
        aria-modal={panelRole ? true : undefined}
        onClick={(e) => e.stopPropagation()}
      >
        {children}
      </div>
    </div>
  )
}

/** Destructive confirmation, replacing native confirm(). */
export function ConfirmDialog({
  title,
  body,
  confirmLabel = 'Delete',
  confirmDisabled = false,
  confirmHint,
  onConfirm,
  onCancel,
}: {
  title: string
  body: string
  confirmLabel?: string
  /** #1460 review: a destructive action whose precondition is not yet met
   *  (e.g. the pinned agent's name is still loading) cannot run. */
  confirmDisabled?: boolean
  /** Why the confirm is disabled - shown above the buttons. */
  confirmHint?: string
  onConfirm: () => void
  onCancel: () => void
}) {
  return (
    <DialogShell onClose={onCancel}>
      <div className="p-4">
        <h2 className="mb-1 text-sm font-semibold text-zinc-100">{title}</h2>
        <p className="mb-4 break-words text-xs leading-relaxed text-zinc-400">{body}</p>
        {confirmHint && (
          <p className="mb-3 break-words text-xs leading-relaxed text-amber-300">{confirmHint}</p>
        )}
        <div className="flex justify-end gap-2">
          <button
            // autoFocus lands on Cancel, never on the destructive button:
            // Enter on an open confirm must be the safe action. Reaching
            // Delete is a deliberate Tab, not an absent-minded keystroke.
            autoFocus
            className="rounded   px-3 py-1.5 text-xs text-zinc-300 hover:bg-zinc-800"
            onClick={onCancel}
          >
            Cancel
          </button>
          <button
            className="rounded border border-red-700 px-3 py-1.5 text-xs text-red-300 hover:bg-red-950 disabled:opacity-40 disabled:hover:bg-transparent"
            disabled={confirmDisabled}
            onClick={onConfirm}
          >
            {confirmLabel}
          </button>
        </div>
      </div>
    </DialogShell>
  )
}

/** Single-value input dialog, replacing native prompt() — multi-line, since
 *  a system prompt is prose, not one line. */
function PromptDialog({
  title,
  label,
  initial,
  placeholder,
  onOK,
  onCancel,
}: {
  title: string
  label: string
  initial: string
  placeholder?: string
  onOK: (value: string) => void
  onCancel: () => void
}) {
  const [value, setValue] = useState(initial)
  return (
    <DialogShell onClose={onCancel}>
      <div className="p-4">
        <h2 className="mb-1 text-sm font-semibold text-zinc-100">{title}</h2>
        <label className="mb-1 block text-[10px] text-zinc-500">{label}</label>
        <textarea
          rows={5}
          autoFocus
          value={value}
          placeholder={placeholder}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
              e.preventDefault()
              onOK(value)
            }
          }}
          className="w-full resize-y rounded   bg-zinc-800 px-2 py-1.5 font-mono text-xs text-zinc-100 focus:border-zinc-500 focus:outline-none"
        />
        <div className="mt-3 flex justify-end gap-2">
          <button
            className="rounded   px-3 py-1.5 text-xs text-zinc-300 hover:bg-zinc-800"
            onClick={onCancel}
          >
            Cancel
          </button>
          <button
            className="rounded bg-blue-600 px-3 py-1.5 text-xs text-white hover:bg-blue-500"
            onClick={() => onOK(value)}
          >
            Save
          </button>
        </div>
      </div>
    </DialogShell>
  )
}

/** Failure notice, replacing native alert(). */
function NoticeDialog({
  title,
  message,
  onClose,
}: {
  title: string
  message: string
  onClose: () => void
}) {
  return (
    <DialogShell onClose={onClose}>
      <div className="p-4">
        <h2 className="mb-1 text-sm font-semibold text-red-300">{title}</h2>
        <p className="mb-4 break-all text-xs leading-relaxed text-zinc-400">{message}</p>
        <div className="flex justify-end">
          <button
            autoFocus
            className="rounded   px-3 py-1.5 text-xs text-zinc-300 hover:bg-zinc-800"
            onClick={onClose}
          >
            OK
          </button>
        </div>
      </div>
    </DialogShell>
  )
}

// ---------------------------------------------------------------- sidebar

/** Move chat to another workspace (issue #8). The backend re-files the
 *  conversation row — and every future turn derives its working directory
 *  from that row — so picking a target here genuinely redirects where the
 *  chat's next messages run. Refusals (run active, messages queued) come
 *  back as 409s and surface in the failure NoticeDialog. */
function MoveChatDialog({
  convId,
  chatTitle,
  currentWorkspace,
  onDone,
  onError,
  onCancel,
}: {
  convId: number
  chatTitle: string
  currentWorkspace: string | null
  /** Called after a successful move with the destination path (null =
   *  Default), so the parent can re-adopt the open chat's workspace. */
  onDone: (target: string | null) => void
  /** 409s (run active, messages queued) and network failures land here. */
  onError: (title: string, message: string) => void
  onCancel: () => void
}) {
  const [rows, setRows] = useState<WorkspaceRow[] | null>(null)
  const [picked, setPicked] = useState<string | null>(currentWorkspace)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let alive = true
    listWorkspaces()
      .then((ws) => {
        if (alive) setRows(ws)
      })
      .catch(() => {
        if (alive) setRows([])
      })
    return () => {
      alive = false
    }
  }, [])

  const move = async () => {
    if (picked === currentWorkspace) {
      onCancel()
      return
    }
    setBusy(true)
    try {
      await moveConversation(convId, picked)
      onDone(picked)
    } catch (e) {
      onError(
        'Move failed',
        String((e as { message?: string }).message ?? e),
      )
    } finally {
      setBusy(false)
    }
  }

  return (
    <DialogShell onClose={onCancel}>
      <div className="p-4">
        <h2 className="mb-1 text-sm font-semibold text-zinc-100">Move “{chatTitle}”</h2>
        <p className="mb-3 text-xs leading-relaxed text-zinc-400">
          The chat keeps its history; its next message will run inside the
          workspace you pick.
        </p>
        <div className="mb-3 max-h-56 space-y-1 overflow-y-auto">
          {rows === null && <p className="px-1 py-2 text-xs text-zinc-500">Loading…</p>}
          {rows?.map((w) => (
            <button
              key={w.id}
              disabled={!w.exists}
              title={w.exists ? w.path ?? 'No root directory' : 'Folder not found on disk'}
              className={`flex w-full items-center justify-between rounded   px-2 py-1.5 text-left text-xs ${
                picked === w.path
                  ? 'border-blue-500 bg-blue-950/40 text-zinc-100'
                  : ' bg-zinc-800/40 text-zinc-300 hover:bg-zinc-800'
              } ${!w.exists ? 'cursor-not-allowed opacity-40' : ''}`}
              onClick={() => setPicked(w.path)}
            >
              <span className="truncate">{w.label}</span>
              <span className="ml-2 shrink-0 font-mono text-[9px] text-zinc-500">
                {w.path === null ? 'no directory' : w.exists ? '' : 'missing'}
              </span>
            </button>
          ))}
          {rows !== null && rows.length === 0 && (
            <p className="px-1 py-2 text-xs text-zinc-500">No workspaces registered.</p>
          )}
        </div>
        <div className="flex justify-end gap-2">
          <button
            className="rounded   px-3 py-1.5 text-xs text-zinc-300 hover:bg-zinc-800"
            onClick={onCancel}
          >
            Cancel
          </button>
          <button
            autoFocus
            disabled={busy}
            className="rounded bg-blue-600 px-3 py-1.5 text-xs text-white hover:bg-blue-500 disabled:opacity-50"
            onClick={() => void move()}
          >
            {busy ? 'Moving…' : 'Move'}
          </button>
        </div>
      </div>
    </DialogShell>
  )
}

/** Relative timestamp for a conversation row ("2h", "3d", "May 2"). */
function relTime(iso: string | null): string {
  if (!iso) return ''
  const t = new Date(iso.includes('T') ? iso : iso.replace(' ', 'T') + 'Z').getTime()
  if (Number.isNaN(t)) return ''
  const mins = Math.round((Date.now() - t) / 60000)
  if (mins < 1) return 'now'
  if (mins < 60) return `${mins}m`
  const hours = Math.round(mins / 60)
  if (hours < 24) return `${hours}h`
  const days = Math.round(hours / 24)
  if (days < 30) return `${days}d`
  return new Date(t).toLocaleDateString([], { month: 'short', day: 'numeric' })
}

/** Basename of a workspace path for group headers. */
const wsBasename = (path: string) => {
  const norm = path.replace(/[\\/]+$/, '')
  const idx = Math.max(norm.lastIndexOf('\\'), norm.lastIndexOf('/'))
  return idx >= 0 ? norm.slice(idx + 1) : norm
}

/** localStorage key for a group's expanded (chats visible) state. */
const expandKey = (path: string | null) =>
  `yaah.group.expanded.${path ?? 'default'}`

// #855/#856: hydrate the remote checklist (todosByConv[key]) from the loaded
// transcript. After a frontend restart the store is empty, but the transcript
// carries the last accepted TodoWrite result in the tool_result row's `content`
// (a parsed object with a `todos` array) — mirror the live-update path so the
// remote card renders the checklist the same way the local path does.
//
// #856 follow-up: apply only results matched to accepted TodoWrite calls. A
// TodoRead fallback result ({"todos": []}) is also a tool result with a
// `todos` array and must NOT overwrite the live checklist; an explicit
// TodoWrite([]) clear is preserved because it is still a TodoWrite result.
//
// #856 follow-up (revision guard): only apply the hydrated list when no live
// TodoWrite was accepted after the request began. Capture the conversation's
// checklist revision before issuing the request; when the response arrives,
// apply the hydrated list only if the revision is unchanged, so a late
// transcript cannot clobber a newer live update. After a restart the store is
// empty and no live update has occurred, so the revision is unchanged and the
// hydrate still applies.
function hydrateRemoteTodos(
  rows: StoredMessage[] | null,
  key: string,
  snapshotRevision: number,
): void {
  if (!rows) return
  if ((useAgent.getState().checklistRevisionByConv[key] ?? 0) !== snapshotRevision) return
  for (const row of rows) {
    if (row.role !== 'tool') continue
    const name = row.tool_calls?.[0]?.function?.name
    if (name !== 'TodoWrite') continue
    const content = row.content
    if (!content || typeof content !== 'string') continue
    try {
      const parsed = JSON.parse(content) as { todos?: TodoItem[]; objective?: string }
      if (Array.isArray(parsed?.todos)) {
        useAgent.getState().setTodos(key, parsed.todos)
      }
      // #868: a remote TodoWrite objective refreshes the summary too.
      if (typeof parsed?.objective === 'string' && parsed.objective.trim()) {
        useAgent.getState().setObjective(key, parsed.objective.trim())
      }
    } catch {
      // not a JSON result — leave it, the live TodoWrite path repopulates
    }
  }
}

export function RemoteTranscriptDialog({
  hostId,
  conversationId,
  title,
  online,
  deviceName,
  workspace: remoteConversationWorkspace,
  onClose,
}: {
  hostId: string
  conversationId: string
  title: string
  online: boolean
  deviceName: string
  /** Remote-namespaced workspace of this conversation (turn dispatch target). */
  workspace?: string | null
  onClose: () => void
}) {
  const messages = useRemoteConversations((state) => state.transcripts[remoteConversationKey(hostId, conversationId)] ?? null)
  const setTranscript = useRemoteConversations((state) => state.setTranscript)
  const [loading, setLoading] = useState(!messages)
  const [error, setError] = useState<string | null>(null)
  const [retry, setRetry] = useState(0)
  const [editing, setEditing] = useState(false)
  const [leaseToken, setLeaseToken] = useState<string | null>(null)
  // #1395: the token the renewal effect currently considers held - the
  // unmount cleanup compares against it to avoid a double release. The
  // ref is written SYNCHRONOUSLY at every token change (not on render),
  // so an unmount between an explicit release and the state commit never
  // sees a stale token and double-releases (#1395 review, Minor).
  const leaseTokenRef = useRef<string | null>(null)
  leaseTokenRef.current = leaseToken
  const holdLease = (token: string | null) => {
    leaseTokenRef.current = token
    setLeaseToken(token)
  }
  // #1395 review (Major): a save in flight owns the lease through its
  // commit - the unmount cleanup must NOT release it mid-save (the host
  // rejects a commit whose lease row is already gone); save settlement
  // releases it once instead.
  const savingRef = useRef(false)
  // #1395 review (Minor): acquisition can land AFTER unmount (the promise
  // outlives the component); without this check the token would strand
  // until expiry because no effect would ever release it. Setup RESETS the
  // ref to true so a React.StrictMode dev remount (effect cleanup + setup
  // replay) does not leave the component permanently marked unmounted -
  // otherwise a lease acquired on the second mount would be released
  // immediately and editing would never start.
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  const [revision, setRevision] = useState<string | null>(null)
  const [draftMessages, setDraftMessages] = useState<ChatMessage[] | null>(null)
  // #1386 review (Major): the commit serializes THESE rows, not the
  // coalesced display model - buildMessages pools consecutive assistant
  // emissions and absorbs matched tool-result rows, so committing the
  // display model would delete the absorbed rows and pooled emissions.
  // startEditing keeps the snapshot's rows lossless; saveEditing applies
  // each display block's edited text back onto its source rows.
  const [snapshotRows, setSnapshotRows] = useState<StoredMessage[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [syncMessage, setSyncMessage] = useState<string | null>(null)
  // #1183: live-follow (poll-bridge). 'live' = the /running poll works;
  // 'unavailable' = this backend has no run-state route (old peer) - the
  // dialog degrades to the refresh-required behavior with a visible hint.
  const [liveState, setLiveState] = useState<'live' | 'unavailable'>('live')

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError(null)
    // Capture the conversation's checklist revision BEFORE issuing the
    // request so we can reject a late transcript response that would clobber
    // a newer live TodoWrite accepted while this request was pending.
    const snapshotRevision = useAgent.getState().checklistRevisionByConv[remoteKey] ?? 0
    getRemoteDeviceMessages(hostId, conversationId)
      .then((rows) => {
        if (!cancelled) {
          setTranscript(hostId, conversationId, buildMessages(rows).map((message) => scopeRemoteMedia(message, hostId)))
          // #855/#856: after a frontend restart todosByConv[remoteKey] is
          // empty, but the transcript carries the last accepted TodoWrite
          // result. Hydrate the checklist from that result so the remote card
          // renders the checklist the same way the local path does (which
          // seeds from the conversation row's session_todos).
          hydrateRemoteTodos(rows, remoteKey, snapshotRevision)
        }
      })
      .catch((e) => {
        if (!cancelled) setError(errorMessage(e))
      })
      .finally(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [hostId, conversationId, retry, setTranscript])

  useEffect(() => {
    const token = leaseToken
    if (!token) return
    const renew = () => {
      void renewRemoteDeviceLease(hostId, conversationId, token).catch((error) => {
        // #1409 review (Major): clearing the held token disarms the interval,
        // but a renewal request already IN FLIGHT when the token was released
        // (e.g. the failed-commit settlement cleared it) can still reject
        // afterwards. The teardown must not fire for a stale rejection:
        // holdLease(null) cleared the ref synchronously, so comparing the ref
        // against this request's token drops the late rejection instead of
        // wiping a draft that was deliberately retained.
        if (leaseTokenRef.current !== token) return
        setLeaseToken(null)
        setEditing(false)
        setDraftMessages(null)
        setSnapshotRows(null)
        setSyncMessage(`Edit lease lost: ${errorMessage(error)}`)
      })
    }
    const timer = window.setInterval(renew, 45_000)
    // #1395 review (Major, follow-up): a long save stops the component's
    // renewal loop once it unmounts, and a lease that expires mid-save is
    // rejected by the host's commit (lease_invalid_or_expired) - the host's
    // proxy timeout lets a commit run up to 360s while a renewal only buys
    // 120s. An unmount during an in-flight save therefore hands the lease
    // to a module-level renewal loop (startSaveLeaseRenewal) that keeps
    // renewing the held token until the save settles; the save's settlement
    // stops it. The renewal responses are deliberately not consumed: if the
    // lease is already gone, the host rejects the commit and the save's
    // failure path takes over.
    return () => {
      window.clearInterval(timer)
      // A save in flight owns the lease through its commit: hand it to the
      // save-owned renewal loop so a long save keeps its lease even though
      // this component's interval just died with the unmount.
      if (savingRef.current && leaseTokenRef.current === token) {
        startSaveLeaseRenewal(hostId, conversationId, token)
      }
      // #1395: release on unmount - a parent-driven close (the dialog is
      // dropped without onClose) must release the held lease exactly like
      // Cancel edit, or the lease strands every host-local write on the
      // conversation until its expiry. Only release when `token` is still
      // the component's held lease, so a token change or a user-action
      // release (cancel/save already released and cleared it) never
      // double-releases. A save in flight owns the lease through its
      // commit (#1395 review, Major): cleanup skips it and save
      // settlement releases it once.
      if (!savingRef.current && leaseTokenRef.current === token) {
        void releaseRemoteDeviceLease(hostId, conversationId, token).catch(() => {})
      }
    }
  }, [hostId, conversationId, leaseToken])

  const startEditing = async () => {
    setBusy(true)
    setSyncMessage(null)
    try {
      const snapshot: RemoteSnapshot = await getRemoteDeviceSnapshot(hostId, conversationId)
      const lease = await acquireRemoteDeviceLease(hostId, conversationId, snapshot.revision, `yaah-${Date.now()}`)
      if (!mountedRef.current) {
        // #1395 review (Minor): the dialog unmounted while acquisition was
        // in flight - nobody would ever release this token (the renewal
        // effect never runs for it), so release it here and skip edit mode.
        void releaseRemoteDeviceLease(hostId, conversationId, lease.lease_token).catch(() => {})
        return
      }
      setRevision(snapshot.revision)
      holdLease(lease.lease_token)
      // #1386 review (Major): the raw rows ride alongside the display
      // model - saveEditing serializes the commit from these rows, so
      // buildMessages' coalescing/absorption can never drop stored data.
      setSnapshotRows(snapshot.messages)
      setDraftMessages(buildMessages(snapshot.messages).map((message) => scopeRemoteMedia(message, hostId)))
      setEditing(true)
    } catch (error) {
      setSyncMessage(`Could not acquire edit lease: ${errorMessage(error)}`)
    } finally { setBusy(false) }
  }

  const cancelEditing = async () => {
    // #1395 review (Major, follow-up): Cancel edit / the dialog Close
    // button stay clickable while a save is in flight (only busy disables
    // the Edit/Cancel/Save buttons). Releasing the lease now would make
    // the in-flight commit fail with a stale token - the save owns the
    // lease through its settlement and releases it once there.
    if (savingRef.current) return
    const token = leaseToken
    holdLease(null)
    setEditing(false)
    setDraftMessages(null)
    setRevision(null)
    setSnapshotRows(null)
    if (token) await releaseRemoteDeviceLease(hostId, conversationId, token).catch(() => {})
  }

  const saveEditing = async () => {
    // #1409 review (Major): after a failed commit the settlement clears the
    // held token but RETAINS edit mode and the draft (the pending-commit
    // message promises a retry path). Reaching Save changes with no token is
    // that retry: acquire a fresh lease and save the retained edits, instead
    // of returning silently. If the revision moved while the draft was
    // pending, preserve the draft and surface the conflict - never commit
    // against a stale revision. Cancel edit stays the explicit discard path.
    if (!revision || !draftMessages) return
    let token = leaseToken
    if (!token) {
      savingRef.current = true
      setBusy(true)
      setSyncMessage(null)
      try {
        const snapshot = await getRemoteDeviceSnapshot(hostId, conversationId)
        if (snapshot.revision !== revision) {
          throw new Error('the device changed since these edits - cancel and re-edit to reload its latest version')
        }
        const lease = await acquireRemoteDeviceLease(hostId, conversationId, snapshot.revision, `yaah-${Date.now()}`)
        if (!mountedRef.current) {
          void releaseRemoteDeviceLease(hostId, conversationId, lease.lease_token).catch(() => {})
          return
        }
        holdLease(lease.lease_token)
        token = lease.lease_token
      } catch (error) {
        setSyncMessage(`Could not acquire edit lease for retry: ${errorMessage(error)}`)
        savingRef.current = false
        setBusy(false)
        return
      }
    }
    savingRef.current = true
    // #1395 review (Major, follow-up): the save-owned renewal loop covers
    // the whole save window, mounted or not - an unmount mid-save hands the
    // lease over instead of renewing it once (see startSaveLeaseRenewal).
    startSaveLeaseRenewal(hostId, conversationId, token)
    setBusy(true)
    setSyncMessage(null)
    try {
      const commitId = crypto.randomUUID()
      const snapshot = await getRemoteDeviceSnapshot(hostId, conversationId)
      if (snapshot.revision !== revision) throw new Error('stale revision; refresh before editing')
      // #1386: the commit carries the row's structured columns so an edit
      // round-trips them unchanged except the edited content.
      // #1386 review: the edit is ROW-LOCAL - a coalesced block renders
      // one textarea per pooled emission (block.emissionTexts, indexed
      // against block.emissionRowIds), so each row's edited text commits
      // to ITS OWN row and an edit that changes the length of one
      // emission can never shift characters between rows. An untouched
      // emission has no entry and commits its snapshot row verbatim, so
      // an unedited transcript commits byte-identical rows. Absorbed tool
      // rows are never display messages: they commit their snapshot row
      // untouched.
      const textByRowId = new Map<number, string>()
      for (const block of draftMessages) {
        // buildMessages ids are `db<rowId>` for stored rows; drafts come
        // only from snapshot rows, so a non-db id cannot occur.
        const sourceId = block.id.startsWith('db') ? Number(block.id.slice(2)) : NaN
        if (!Number.isFinite(sourceId)) continue
        const texts = block.emissionTexts
        const rowIds = block.emissionRowIds
        if (rowIds?.length) {
          // The block was rendered as per-emission textareas: each
          // edited emission commits to its OWN row. An untouched
          // emission (no edit entry) is NOT in textByRowId, so the
          // row serialization keeps its snapshot content verbatim.
          for (let i = 0; i < rowIds.length; i++) {
            const text = texts?.[i]
            if (text !== undefined) textByRowId.set(rowIds[i], text)
          }
        } else {
          textByRowId.set(sourceId, block.content)
        }
      }
      const stored = (snapshotRows ?? []).map((row) => {
        const edited = textByRowId.has(row.id)
        // #1386 review: undo scopeRemoteMedia on the commit boundary - the
        // host persists host-LOCAL image rel paths, and the scoped
        // `remote-image:<host>:<rel>` string would be stored verbatim and
        // then re-routed to a remote device URL by imageSrc.
        const images = (row.images ?? []).map((image) => unscopeRemoteImage(image, hostId))
        return {
          ...row,
          content: (edited ? textByRowId.get(row.id) : row.content) ?? row.content,
          images,
          // The backend collapses say_is_fallback to its 1/0/None contract;
          // the snapshot read hands back the stored number unchanged.
          say_is_fallback: row.say_is_fallback ?? null,
        }
      })
      const result = await commitRemoteDeviceSnapshot(hostId, conversationId, {
        lease_token: token, revision, commit_id: commitId,
        conversation: { ...snapshot.conversation, title }, messages: stored,
      })
      setTranscript(hostId, conversationId, draftMessages)
      setRevision(result.revision)
      setSyncMessage('Changes saved to device.')
      await releaseRemoteDeviceLease(hostId, conversationId, token).catch(() => {})
      holdLease(null)
      setEditing(false)
      setDraftMessages(null)
      setSnapshotRows(null)
      // The commit landed: the save-owned renewal loop's job is done.
      stopSaveLeaseRenewal(hostId, conversationId)
    } catch (error) {
      // #1395 review (Major, follow-up): the failed commit never landed, so
      // the held token is no longer needed. Release it here (best effort -
      // the host tolerates an already-expired release) or the lease strands
      // host-local writes until expiry: the unmount cleanup has already
      // skipped it once for the in-flight save, and this is the settlement.
      void releaseRemoteDeviceLease(hostId, conversationId, token).catch(() => {})
      // #1409: release the component's held token too, not just the host's
      // lease row. The renewal effect keys on leaseToken state: a token
      // left held after the failure kept the 45s interval armed on the dead
      // token, and the host's next rejection tore down edit mode and wiped
      // the pending message 45s later - the teardown this message promises
      // will not happen. Clearing the state disarms the interval AND the
      // unmount cleanup (which compares leaseTokenRef), so the release
      // above stays the single settlement. The draft, edit mode, and this
      // message stay: retry re-acquires via Edit, Cancel exits cleanly.
      holdLease(null)
      setSyncMessage(`Changes remain pending locally. Retry sync when the device reconnects: ${errorMessage(error)}`)
      void syncPendingRemoteDeviceCommits(hostId, conversationId).catch(() => {})
      // The failed commit never landed: the held token is dead weight and
      // the save-owned renewal loop must not keep renewing it.
      stopSaveLeaseRenewal(hostId, conversationId)
    } finally { savingRef.current = false; setBusy(false) }
  }

  const renderedMessages = draftMessages ?? messages
  // #844 (follow-up): the remote objective — the replayed transcript's first
  // user message (the durable root prompt). The local path reads the
  // authoritative session_goal from the store; the thin-client replay carries
  // no row-level session_goal, so the first user row stands in.
  // #1365: a row tagged meta.agent_prompt is a scheduled fire's effective
  // prompt, NOT the user's objective (#1346 established the same rule on
  // the backend) — skip it so the goal banner never re-expands the
  // fire's collapsed #198 chip (standing-instructions leak).
  // #1388: ONE source of truth for the objective's own source row -- the
  // first UNTAGGED user row. The banner suppression below compares against
  // the SAME row. What the row selection changes: when the FIRST user row is
  // tagged and carries DIFFERENT text from the first untagged user row, the
  // pre-#1388 suppression compared the objective against that tagged row --
  // a fire prompt unrelated to the objective -- while the objective itself
  // came from the untagged row. The updated selection uses the untagged row
  // for BOTH the source row and the suppression comparison.
  // #1365/#1333/#1334: a row tagged meta.agent_prompt (a scheduled fire's
  // effective prompt), meta.peer_note (a note that crossed from another
  // chat) or meta.watch_notice (a run-end watch notice) is NOT the user's
  // objective — skip them so the goal banner never re-expands a system
  // event or a fire prompt as the chat's objective. #1366: the
  // handoff-brief receipt row is skipped too (a system event, and not a
  // user row anyway).
  const remoteObjectiveRow = (renderedMessages ?? []).find(
    (m) => m.role === 'user'
      && !m.meta?.agent_prompt
      && !m.meta?.peer_note
      && !m.meta?.watch_notice
      && !m.meta?.handoff_brief,
  )
  const remoteObjective = remoteObjectiveRow?.content ?? ''

  // ---- Remote turn composer (#110) ---------------------------------------
  // Streams an owner-qualified turn through the device turn endpoint and
  // appends the streamed transcript into this viewer's buffer. The remote
  // key keeps it collision-safe against same-ID local chats.
  const remoteKey = remoteConversationKey(hostId, conversationId)
  // #855: the durable multi-goal checklist for this viewer's buffer, so the
  // remote card shows the checklist the same way the local card does.
  const remoteTodos = useAgent(
    (s) => s.todosByConv[remoteKey],
  )
  const remoteStatus = useAgent((s) => s.statusByConv[remoteKey] ?? 'idle')
  // #308 follow-up: the remote ask_user card renders only while this chat is
  // the one asking (a hidden remote turn's question must not leak here).
  const pendingRemoteQuestion = useAgent((s) => s.pendingQuestions[remoteKey] ?? null)
  // Issue #308: this dialog IS the on-screen remote chat — tell the store so
  // the #25 finish-signal rule knows which remote chat is being watched, and
  // clear any stale signal from a turn that ended while it was closed.
  useEffect(() => {
    useAgent.getState().setActiveRemoteKey(remoteKey)
    return () => useAgent.getState().setActiveRemoteKey(null)
  }, [remoteKey])
  // The turn's workspace: the cached conversation row's workspace is resolved
  // by the backend when the body omits it, but sending the remote-namespaced
  // workspace here makes dispatch explicit (the runner fails closed without
  // one). It flows in from the conversation row via the device chat list.
  const [composerText, setComposerText] = useState('')
  const [sendNote, setSendNote] = useState<string | null>(null)
  const streamingRef = useRef(false)

  // #1229 review round 16 (CodeRabbit minor, components.tsx:3380):
  // the dialog OWNS the live-run subscription its sends create.
  // The send's finally leaves only the LISTENER (the run keeps going
  // server-side); the KEY itself stayed in the hub's reconnect set
  // otherwise - each remote chat used for a send stayed subscribed
  // forever and was re-requested on every reconnect. One consumer
  // seat per active send: released when the send ends or the dialog
  // unmounts.
  // #1229 review round 18 (CodeRabbit major, components.tsx:3684):
  // the release must be IDEMPOTENT PER SEND. The old boolean let the
  // dialog unmount and the send's finally each release the same key:
  // close the dialog mid-send and reopen + send again before the old
  // wait finishes, and the old finally's release took the NEW send's
  // seat to zero - the wire unsubscribe fired and the new run's live
  // frames stopped. Each send now installs ONE cleanup (invalidate
  // its listeners + release its seat at most once); both the unmount
  // and the finally run it through this ref, and only a send's OWN
  // cleanup releases (a stale check before install leaves a newer
  // send's seat untouched). The admitted server run keeps going.
  const sendSeatRef = useRef<(() => void) | null>(null)
  const sendInvalidateRef = useRef<(() => void) | null>(null)
  const releaseSendSeat = () => {
    const release = sendSeatRef.current
    if (!release) return
    sendSeatRef.current = null
    release()
  }
  // #1229 review round 18: the unmount releases the SEAT only - the
  // send's LISTENER stays until the send's own terminal/cleanup, so a
  // terminal event landing after the dialog closed still settles the
  // status (the #308 finished-signal rule keys on it).
  useEffect(() => () => releaseSendSeat(), [])

  // ---- #1183: live-follow (poll-bridge) ----------------------------------
  // A peer-started run (phone, another desktop) has no stream into this
  // dialog - the RemoteRunWatcher deliberately skips the ON-SCREEN remote
  // chat (its stream owns this key's status), and an idle transcript never
  // re-fetches. So the dialog follows the run itself: while the peer's
  // /running list carries this conversation, pull the transcript and mirror
  // the status; on the active->idle transition do ONE final pull, release
  // the status, and stop. Guards: the viewer's OWN turn is excluded (its
  // stream owns the buffer and the status), and an open edit lease pauses
  // the pull so the draft is never clobbered mid-edit. A /running poll that
  // fails (old peer without the route) flips the dialog to the visible
  // refresh-required hint instead of silently freezing.
  // The mirror the follow tick writes ('thinking') must not latch the
  // exclusion: the loop reads its own write back on the next tick and would
  // freeze mid-follow, never releasing 'idle' when the run ends. The loop
  // tracks its own mirror with a ref (set on write, cleared on release);
  // while the ref says the status is the loop's own, the exclusion ignores
  // it. Only a turn from ANOTHER source (the viewer's own send, a hub
  // mirror) or an open edit lease excludes. The ref is refreshed in a
  // layout effect - BEFORE passive effects (the follow loop) run - so the
  // loop never reads a stale value.
  const followMirrorRef = useRef(false)
  const followStatusOwn =
    useAgent((s) => s.statusByConv[remoteConversationKey(hostId, conversationId)]) === 'thinking' &&
    followMirrorRef.current
  const ownTurnActive = (remoteStatus === 'thinking' || remoteStatus === 'running-tool') && !followStatusOwn
  const followExcluded = ownTurnActive || editing
  const excludedRef = useRef(followExcluded)
  useLayoutEffect(() => {
    excludedRef.current = followExcluded
  }, [followExcluded])
  useEffect(() => {
    if (!online || liveState !== 'live') return
    let alive = true
    let timer: number | undefined
    // 'active' / 'idle' / undefined - the conversation's last seen state on
    // the peer. The final pull fires on the active -> idle transition only.
    let lastSeen: 'active' | 'idle' | undefined
    const followKey = remoteConversationKey(hostId, conversationId)

    const pullTranscript = () =>
      getRemoteDeviceMessages(hostId, conversationId)
        .then((rows) => {
          if (!alive) return
          setTranscript(
            hostId,
            conversationId,
            buildMessages(rows).map((message) => scopeRemoteMedia(message, hostId)),
          )
        })
        .catch(() => {
          // A failed pull is not a terminal state - the next tick retries.
        })

    const tick = async () => {
      let res: RemoteRunning
      try {
        res = await getRemoteDeviceRunning(hostId)
      } catch {
        // Old peer (no /running route) or unreachable device: degrade to the
        // visible hint once; the dialog keeps its loaded transcript.
        if (alive) setLiveState('unavailable')
        return
      }
      if (!alive) return
      const active =
        (res.running ?? []).includes(conversationId) ||
        (res.pending ?? []).includes(conversationId)
      if (!excludedRef.current && active) {
        await pullTranscript()
        if (!alive) return
        followMirrorRef.current = true
        useAgent.getState().setStatus(followKey, 'thinking')
      }
      // Only a run THIS dialog was following may release the status - a
      // turn the viewer itself started owns its status transition, and a
      // dialog that never followed must not idle it out (issue #279 shape
      // rules aside, writing 'idle' over a live local stream would be a
      // visible regression).
      const followed = !excludedRef.current && lastSeen === 'active' && !active
      if (followed) {
        // The run just finished (or parked out of the list): one final pull
        // catches the tail, then release the status and stop following.
        await pullTranscript()
        if (!alive) return
        followMirrorRef.current = false
        useAgent.getState().setStatus(followKey, 'idle')
        lastSeen = undefined
      } else {
        if (active) lastSeen = 'active'
        else if (lastSeen === undefined) lastSeen = 'idle'
      }
      // While the viewer's own turn or an edit lease is open, the loop keeps
      // ticking but pulls nothing - the guard above holds the buffer.
      timer = window.setTimeout(() => void tick(), 2000)
    }
    timer = window.setTimeout(() => void tick(), 2000)
    return () => {
      alive = false
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [hostId, conversationId, online, liveState, setTranscript])

  // Live transcript updates stream into the SAME buffer the viewer renders
  // from, so the optimistic rows are visible even before the backend cache
  // refreshes. During lease-editing the composer stays out of the way.
  const sendRemoteTurn = async () => {
    const text = composerText.trim()
    if (!text || streamingRef.current || editing || !online) return
    streamingRef.current = true
    setSendNote(null)
    const userId = `remote-user-${Date.now()}`
    let asstId = `remote-asst-${Date.now()}`
    // #1223 review round 3: the ask_user card this send OPENED (the
    // call id of its first ask_user tool_start). A saturated tap can
    // drop the matching tool_result, so a queued start drains AFTER
    // the turn closed and the card would stay open for a dead call -
    // the clean-completion path retires exactly this card below.
    // Cleared on answer/tool_result delivery, so a live question of a
    // NEWER turn is never touched (only this send's own card id).
    //
    // #1223 review round 3 (bot follow-up): a SET, not one id - one
    // turn can ask several questions, and tracking only the first
    // left the second card visible after completion when both
    // results were dropped. Every ask_user start this send delivers
    // joins the set; the completion path retires the whole set.
    // #1229 review round 16: the gate card (approval/plan) the
    // dialog's tape RECOVERY installed - the confirmed-closure retire
    // stays id-scoped to it (the dialog never opens gate cards live;
    // a card another surface installed for the same conversation
    // keeps its seat).
    let recoveredGateCallId: string | null = null
    const openedQuestionCallIds = new Set<string>()
    const workspace = remoteConversationWorkspace ?? ""
    useAgent.setState((s) => ({
      messagesByConv: {
        ...s.messagesByConv,
        [remoteKey]: [
          ...(s.messagesByConv[remoteKey] ?? renderedMessages ?? []),
          { id: userId, role: 'user', content: text },
          { id: asstId, role: 'assistant', content: '' },
        ],
      },
    }))
    useAgent.getState().setStatus(remoteKey, 'thinking')
    setComposerText('')
    const ac = new AbortController()
    const applyEvent = (ev: { type: string; text?: string; say?: string; name?: string; result?: unknown; args?: unknown; call_id?: string }) => {
      if (ev.type === 'text' && ev.text) {
        useAgent.getState().appendTextDelta(remoteKey, asstId, ev.text)
      } else if (ev.type === 'say') {
        // #226: the briefing rides the same wire shape as local turns;
        // captured on the message so MessageView's say-line can render.
        useAgent.getState().setSay(remoteKey, asstId, ev.text ?? ev.say ?? '')
      } else if (ev.type === 'thinking') {
        useAgent.getState().setStatus(remoteKey, 'thinking')
      } else if (ev.type === 'note') {
        // System notice mid-run (issue #428): system row, like local turns.
        useAgent.getState().appendRawMessage(remoteKey, {
          id: `remote-note-${Date.now()}`,
          role: 'system',
          content: JSON.stringify({ note: ev.text ?? '' }),
        })
      } else if (ev.type === 'goal') {
        // #844: post-turn completion verifier verdict — surface as a system
        // row (opening a fresh emission for the steered re-run) so the
        // iteration loop is visible on remote reads too, with the goal row
        // between the two iterations rather than after both.
        const g = ev as {
          phase?: string
          passed?: boolean
          reason?: string
          nextAction?: string
        }
        const nextId = useAgent.getState().beginGoalIteration(remoteKey, {
          phase: g.phase ?? 'verification_failed',
          passed: g.passed ?? false,
          reason: g.reason ?? '',
          nextAction: g.nextAction ?? '',
        })
        if (nextId) asstId = nextId
        else {
          // Guard failed (last row wasn't an assistant emission): still
          // surface the verdict, then open a fresh emission so the goal row
          // sits BETWEEN iterations and the steered re-run attaches to the new
          // emission, not the pre-goal one.
          useAgent.getState().appendRawMessage(remoteKey, {
            id: `remote-goal-${Date.now()}`,
            role: 'system',
            content: JSON.stringify({
              goal: {
                phase: g.phase ?? 'verification_failed',
                passed: g.passed ?? false,
                reason: g.reason ?? '',
                nextAction: g.nextAction ?? '',
              },
            }),
          })
          asstId = useAgent.getState().appendAssistantPlaceholder(remoteKey)
        }
      } else if (ev.type === 'tool_start') {
        useAgent.getState().startToolCall(remoteKey, asstId, ev.call_id ?? `tc-${Date.now()}`, ev.name ?? 'tool', ev.args)
        useAgent.getState().setStatus(remoteKey, 'running-tool')
        // #308 follow-up: a remote ask_user call parks the turn on the same
        // answer future the local loop uses; render the card against the
        // remote key so the user can answer and the row shows the yellow bar.
        if (ev.name === 'ask_user' || ev.name === 'ask_round') {
          const a = (ev.args ?? {}) as {
            question?: string
            options?: Array<{ label: string; description?: string }>
            questions?: unknown
          }
          openedQuestionCallIds.add(ev.call_id ?? '')
          useAgent.getState().setPendingQuestion({
            callId: ev.call_id ?? '',
            question: a.question ?? '',
            // #564: normalize the model-owned payload (see askOptions.ts).
            options: normalizeAskOptions(a.options),
            // #1456: an ask_round frame carries the round rows.
            ...(ev.name === 'ask_round'
              ? { round: normalizeRoundQuestions(a.questions) }
              : {}),
            convKey: remoteKey,
            // #1229 review round 6: the hub frame's tape sequence rides
            // the card - a later tape recovery must never regress it.
            // (undefined when the frame carries none - the store field
            // is optional and a deep-equal pin on the card must not
            // depend on a field that is ABSENT, not undefined.)
            ...(typeof (ev as { tape_seq?: number }).tape_seq === 'number'
              ? { tapeSeq: (ev as { tape_seq?: number }).tape_seq }
              : {}),
            openedAt: Date.now(),
          })
        }
      } else if (ev.type === 'tool_result') {
        // Pass the result through as an object: stringifying it broke every
        // rich result render (inline images, #401), and the '' call id never
        // matched the started call, leaving remote chips result-less. Image
        // rels inside the result are scoped to the OWNING device (same
        // treatment the history-load path applies via scopeRemoteMedia) -
        // unscoped refs would hit this viewer's local /api/images endpoint
        // and 404. Non-object results (plain strings) pass through untouched.
        const remoteResult =
          ev.result && typeof ev.result === 'object'
            ? scopeRemoteMedia(ev.result as Record<string, unknown>, hostId)
            : ev.result
        useAgent.getState().finishToolCall(remoteKey, asstId, ev.call_id ?? '', remoteResult)
        // #855: TodoWrite carries the updated checklist in its result. Keep
        // the store's todosByConv in sync on the thin-client viewer too.
        if (ev.name === 'TodoWrite' && remoteResult && typeof remoteResult === 'object') {
          const todos = (remoteResult as { todos?: TodoItem[] }).todos
          if (Array.isArray(todos)) {
            useAgent.getState().setTodos(remoteKey, todos)
            // #856 follow-up: bump the checklist revision so a late transcript
            // response (from a request that was pending when this write landed)
            // is rejected by the revision guard in hydrateRemoteTodos.
            useAgent.getState().bumpChecklistRevision(remoteKey)
          }
        }
        if (ev.name === 'ask_user' || ev.name === 'ask_round') {
          openedQuestionCallIds.delete(ev.call_id ?? '')
          useAgent.getState().setPendingQuestion((q) => (q && q.convKey === remoteKey && q.callId === (ev.call_id ?? '') ? null : q))
        }
      } else if (ev.type === 'error') {
        useAgent.getState().setStatus(remoteKey, 'error')
        // #308 follow-up: a question parked when the turn died can never
        // be answered - clear it here, at the terminal event. The old
        // shape cleared it in the stream-rejection path; with the hub
        // transport an in-run error is a normal EVENT (not a rejected
        // POST), so the clear rides the event itself.
        useAgent.getState().setPendingQuestion((q) => (q && q.convKey === remoteKey ? null : q))
        // #1229 review round 16: a gate card parked when the turn
        // died can never be answered - same terminal-clear discipline
        // as the question card above.
        useAgent.getState().setPendingApproval((a) => (a && a.convKey === remoteKey ? null : a))
        useAgent.getState().setPendingPlanApproval((pl) => (pl && pl.convKey === remoteKey ? null : pl))
      } else if (ev.type === 'done' || ev.type === 'stopped') {
        // #1203: the terminal event IS the confirmed closure marker -
        // the hub delivers every event the run emitted (there is no
        // saturated tail to drop one), so the stale-card retire below
        // fires on it. The tap-era remote_turn_closed / overflow
        // markers are gone with the tap.
        turnClosedCleanly = true
        // #1229 review round 18 (CodeRabbit major): the CONFIRMED terminal event
        // releases this send's seat directly and settles the status - with the
        // dialog unmounted the wait loop is gone; the store must not strand at
        // 'thinking' (the #308 finished-signal rule keys on it).
        useAgent.getState().setStatus(remoteKey, 'idle')
        releaseSendSeat()
        sendInvalidateRef.current?.()
      }
      setTranscript(hostId, conversationId, useAgent.getState().messagesByConv[remoteKey] ?? [])
    }
    // Issue #308 (CodeRabbit): distinguish a rejected send from a failed
    // turn. Once the POST is admitted the turn started; a later failure
    // keeps its rows and signals error instead of rolling back.
    let turnStarted = false
    // #1203: set ONLY by the terminal (done/stopped) event - the
    // confirmed closure marker. The question retire below fires on it
    // and never on a rejection (the failure path clears the card).
    let turnClosedCleanly = false
    // #1229 review round 5: the recovery path reloaded the transcript
    // from the owner (terminal frame missed) - the send tail must NOT
    // overwrite the cache with the incomplete live buffer.
    let recoveredFromTape = false
    // #1203 (ADR-0036): the turn POST returns immediately ("run
    // started"); every event arrives on the hub under the
    // owner-qualified key. Subscribe FIRST (the socket re-subscribes on
    // every reconnect), then POST, then follow the hub until the
    // terminal event - the run belongs to the server; this viewer only
    // watches. A disconnect mid-turn cannot touch the run (#1202).
    const hubKey = remoteHubKey(hostId, conversationId)
    // #1229 review (Major, quick win): ONE applier per send - the
    // closure's event state (the emission cursor, the text buffer) must
    // survive across frames; rebuilding it per frame resets that state.
    const applyFrame = (ev: {
      type: string; text?: string; say?: string; name?: string
      result?: unknown; args?: unknown; call_id?: string
      /** #1229 review round 6: the hub frame's tape sequence (the hub
       *  stamps it BESIDE the event) - an ask_user frame's sequence
       *  rides onto the card so a delayed tape recovery can never
       *  regress it to an older question. */
      tape_seq?: number
    }) => {
      turnStarted = true
      applyEvent(ev)
    }
    const offHub = hubOnEvent((frame) => {
      if (frame.conversation_id !== hubKey) return
      // #1229 review round 6: the frame's tape_seq rides through to the
      // applier (the hub puts it on the FRAME, not the event).
      applyFrame({
        ...(frame.event as Parameters<typeof applyFrame>[0]),
        tape_seq: typeof (frame as { tape_seq?: number }).tape_seq === 'number'
          ? (frame as { tape_seq?: number }).tape_seq
          : undefined,
      })
    })
    // #1229 review (Major): wait for the server's subscription ACK
    // before POSTing - the hub is a live tail and never replays what a
    // subscription missed; a run finishing before the registration
    // would leave the dialog waiting on a frame that already happened.
    // Bounded: a backend that never answers the subscribe must not
    // block the send forever.
    await new Promise<void>((resolve) => {
      const ackTimeout = window.setTimeout(() => {
        offAck()
        resolve()
      }, 3000)
      const offAck = hubOnAck((frame) => {
        if (frame.type === 'subscribed' && frame.conversation_id === hubKey) {
          window.clearTimeout(ackTimeout)
          offAck()
          resolve()
        }
      })
      // #1229 review round 16: the DIALOG owns this subscription
      // (one consumer seat per active send; released on close).
      hubSubscribe(hubKey)
    })
      // #1229 review round 16 (CodeRabbit, components.tsx:3409): a
      // socket drop-and-reconnect during this send means frames may
      // have been missed - the terminal exit must RECONCILE before it
      // releases the send (finding #3), or the incomplete live buffer
      // overwrites the owner's transcript.
      let hubDroppedDuringSend = false
      const offReconnect = hubOnReconnect(() => { hubDroppedDuringSend = true }, { onWake: false })
    // #1229 review round 18 (CodeRabbit major): this send's ONE
    // cleanup - invalidate its listeners, release its seat at most
    // once. The unmount and the finally both route through
    // releaseSendSeat; the ref is only nulled by THIS send's cleanup
    // (installed after the listeners, checked before any release), so
    // an unmount ending this send's wait can never release a newer
    // send's seat.
    sendSeatRef.current = () => hubUnsubscribe(hubKey)
    sendInvalidateRef.current = () => {
      offHub()
      offReconnect()
    }
    try {
      await postRemoteTurn(hostId, conversationId, text, workspace ?? '', ac.signal)
      turnStarted = true
      // Follow the hub until the terminal event. The dialog closing
      // (streamingRef released) ends the wait - the RUN keeps going on
      // the server either way.
      // #1229 review (Major): the wait carries a BACKEND-TRUTH recovery
      // path - a socket drop before the terminal frame (or a run that
      // finished before the subscription registered) would otherwise
      // strand the dialog at "Running..." forever: the transcript poll
      // excludes this dialog's own send (ownTurnActive) and the wait
      // only ever sees the live status.
      const POLL_MS = 100
      const RECOVER_AFTER_MS = 5000
      const started = Date.now()
      let lastRecover = 0
      let reconciling = false
      await new Promise<void>((resolve) => {
        const check = window.setInterval(() => {
          if (!streamingRef.current) {
            window.clearInterval(check)
            resolve()
            return
          }
          const status = useAgent.getState().statusByConv[remoteKey]
          if (turnClosedCleanly || status === 'error' || status === 'idle') {
            // #1229 review round 16 (finding #3): a CLEAN delivery
            // (no drop during this send) releases immediately. After
            // a drop, the terminal exit RECONCILES first - the send
            // must not save an incomplete live buffer over the
            // owner's transcript. A failed read keeps the wait alive
            // (the next cadence tick retries); a tape that still
            // reports a running run (a successor owns the
            // conversation now) releases this send - its live frames
            // drive the dialog from here.
            if (!hubDroppedDuringSend) {
              window.clearInterval(check)
              offReconnect()
              resolve()
              return
            }
            // #1229 review round 19 (CodeRabbit minor, 4969709059): a
            // FAILED terminal read must not reset the retry cadence -
            // the old shape cleared `reconciling` in its catch and the
            // next 100ms tick fired another tape request immediately,
            // hammering a down peer while the 5s recovery lane honored
            // its deadline. The first terminal attempt stays immediate;
            // every retry rides the SHARED `lastRecover` deadline the
            // recovery lane below uses (one clock for both paths).
            if (reconciling) return
            if (lastRecover !== 0 && Date.now() - lastRecover < RECOVER_AFTER_MS) return
            reconciling = true
            void (async () => {
              try {
                const tape = await getRemoteDeviceTape(hostId, conversationId, 0)
                if (!streamingRef.current) { reconciling = false; return }
                // #1229 review round 19 (CodeRabbit major): `running:`
                // true` ALONE is not proof of a successor. The driver
                // records the terminal outcome BEFORE its finally
                // settles the tape, so a client that reads the tape
                // inside that window sees running:true WITH the
                // outcome recorded. A successor cannot exist yet
                // either: the claim registry holds the key until the
                // driver's finally released it (admit refuses while
                // the claim lives), and the rearm replaces the buffer
                // object - clearing the recorded outcome - only after
                // that. A recorded outcome therefore belongs to THIS
                // send's run: reconcile the committed transcript
                // instead of taking the early exit and saving the
                // partial live buffer. Only a running tape WITHOUT an
                // outcome (a confirmed successor re-arming the key)
                // releases.
                if (tape.running && !tape.outcome) {
                  reconciling = false
                  hubDroppedDuringSend = false
                  window.clearInterval(check)
                  offReconnect()
                  resolve()
                  return
                }
                const rows = await getRemoteDeviceMessages(hostId, conversationId)
                if (!streamingRef.current) { reconciling = false; return }
                const fetched = buildMessages(rows).map((message) => scopeRemoteMedia(message, hostId))
                setTranscript(hostId, conversationId, fetched)
                // #1229 review round 19 (CodeRabbit minor, 4969709077):
                // a SUCCESSFUL history read does not make the run
                // successful. A known `error` status (a live error frame
                // this send delivered before the drop) survives the
                // reload; a tape outcome of error/stopped - the hub
                // MISSED the frame, the tape did not - restores it the
                // same way the local lane restores it from the outcome.
                // Only a non-failure read settles to idle.
                if (useAgent.getState().statusByConv[remoteKey] === 'error'
                    || tape.outcome?.type === 'error') {
                  // Keep/restore the failure. NB: the live error frame
                  // (the one that carries the message) already fired the
                  // #308 finish signal when it landed - a restored error
                  // here must NOT re-signal.
                  useAgent.getState().setStatus(remoteKey, 'error')
                } else {
                  useAgent.getState().setStatus(remoteKey, 'idle')
                }
                recoveredFromTape = true
                turnClosedCleanly = true
                reconciling = false
                hubDroppedDuringSend = false
                window.clearInterval(check)
                offReconnect()
                resolve()
              } catch {
                reconciling = false
                // The failed attempt counts against the shared deadline:
                // the next retry waits out the same window as the
                // recovery lane's.
                lastRecover = Date.now()
              }
            })()
            return
          }
          const elapsed = Date.now() - started
          if (elapsed >= RECOVER_AFTER_MS && Date.now() - lastRecover >= RECOVER_AFTER_MS) {
            lastRecover = Date.now()
            // #1229 review round 5: the recovery reads the OWNER's tape
            // (the same retained buffer the hub frames come from) - it
            // carries the events this send missed AND the pending
            // ask_user registration. Two branches:
            //  - still running: hydrate the missed question card (a
            //    frame missed before the subscription registered left
            //    the run parked on an answer with no card); keep waiting.
            //  - run over: the terminal frame was missed; reload the
            //    persisted transcript and settle.
            // #1229 review round 6 (bot follow-up): the read's start
            // time - a card the hub delivered AFTER this read began is
            // newer than anything the read can carry (a null
            // registration carries no sequence of its own).
            const readStartedAt = Date.now()
            void getRemoteDeviceTape(hostId, conversationId, 0)
              .then((tape) => {
                if (!streamingRef.current) return
                // #1229 review round 19 (CodeRabbit major, the reconcile
                // exit's twin): the 5s recovery read has the same blind
                // spot - `running: true` alone. The driver records the
                // terminal outcome before its finally settles the tape,
                // and a successor cannot exist in that window (the claim
                // registry holds the key until the finally released it;
                // the rearm that replaces the buffer - clearing the
                // outcome - follows the release). A recorded outcome is
                // this send's terminal: reload the committed transcript
                // and settle instead of treating the read as "still
                // running" and waiting for a frame that already
                // happened. Only a running tape WITHOUT an outcome (a
                // confirmed successor) keeps the wait alive.
                if (tape.running && !tape.outcome) {
                  const pq = tape.pending_question
                  const existing = useAgent.getState().pendingQuestions[remoteKey]
                  if (pq && typeof pq.call_id === 'string' && pq.call_id) {
                    // #1229 review round 6: a DELAYED tape response must
                    // never regress the card to an OLDER question than
                    // the one the hub already delivered - the tape read
                    // can land after a newer ask_user frame. The store
                    // carries the hub frame's tape_seq on the card
                    // (PendingQuestion.tapeSeq); the tape snapshot's
                    // pending_question carries its own tape_seq.
                    const tapeSeq = (pq as { tape_seq?: number }).tape_seq
                    const existingSeq = existing?.tapeSeq
                    if (existing && typeof tapeSeq === 'number' && typeof existingSeq === 'number'
                        && tapeSeq <= existingSeq) {
                      // The hub's question is newer: keep it.
                    } else if (!existing || existing.callId !== pq.call_id) {
                      // #1456: a round registration (kind "ask_round")
                      // hydrates the round card from its questions.
                      const isRound = (pq as { kind?: string }).kind === 'ask_round'
                      useAgent.getState().setPendingQuestion({
                        callId: pq.call_id,
                        question: pq.args?.question ?? '',
                        options: normalizeAskOptions(pq.args?.options),
                        ...(isRound
                          ? { round: normalizeRoundQuestions((pq.args as { questions?: unknown })?.questions) }
                          : {}),
                        convKey: remoteKey,
                        // (omitted, not undefined, when the tape
                        // registration carries no sequence - a
                        // deep-equal pin must not depend on an absent
                        // field.)
                        ...(typeof tapeSeq === 'number' ? { tapeSeq } : {}),
                        openedAt: Date.now(),
                      })
                      // #1229 review round 6: a question RESTORED from
                      // tape joins this send's opened set - the
                      // confirmed-closure sweep retires it (a missed
                      // tool_result must not leave the card after the
                      // run ends).
                      openedQuestionCallIds.add(pq.call_id)
                    }
                  } else if (existing) {
                    // #1229 review round 6 (bot follow-up): a null
                    // registration clears the card ONLY when the tape
                    // read is not stale - a DELAYED response (the hub
                    // delivered a newer question while this read was in
                    // flight) must not clear the newer card. A null
                    // registration carries no sequence of its own, so
                    // the guard is the card's own recency: a card the
                    // hub delivered AFTER this read started is newer by
                    // definition - keep it; the next recovery poll
                    // re-reads the current state. A card WITHOUT a
                    // recency (set before openedAt existed - every
                    // current set site stamps it) is treated as newer:
                    // clearing it is exactly the stale behavior this
                    // guard exists to stop.
                    if ((existing.openedAt ?? Infinity) >= readStartedAt) {
                      // The card is newer than this read: keep it.
                    } else {
                      useAgent.getState().setPendingQuestion((q) => (q && q.convKey === remoteKey ? null : q))
                    }
                  }
                  // #1229 review round 16: the remote tape snapshot
                  // hydrates the approval/plan gate the same way - the
                  // dialog's recovery must not stop at questions. Installs
                  // carry openedAt; a newer LIVE card is never regressed.
                  const gate = tape.pending_gate
                  // #1245 round 21 (CodeRabbit): the read's OWN start
                  // time - a card a later poll hydrates is not this
                  // read's to regress (the question lane's readStartedAt,
                  // the same read).
                  const gateReadStartedAt = readStartedAt
                  const stg = useAgent.getState()
                  const liveGateNewer = (stg.pendingApprovals[remoteKey] ? (stg.pendingApprovals[remoteKey].openedAt ?? Infinity) : 0) > gateReadStartedAt || (stg.pendingPlanApprovals[remoteKey] ? (stg.pendingPlanApprovals[remoteKey].openedAt ?? Infinity) : 0) > gateReadStartedAt
                  if (gate && typeof gate.call_id === 'string' && gate.call_id && !liveGateNewer) {
                    recoveredGateCallId = gate.call_id
                    // #1245 re-review: the registration's tape sequence
                    // rides the card - a replayed older snapshot must
                    // not stamp the recovered card as the newest one.
                    const gateTapeSeq = (gate as { tape_seq?: number }).tape_seq
                    const seqField = typeof gateTapeSeq === 'number' ? { tapeSeq: gateTapeSeq } : {}
                    // #1245 epoch scoping: the registration carries no epoch,
                    // so an epoch-less recovered card rejects epoch-less live
                    // cards on sequence but LOSES against epoch-stamped ones.
                    if (gate.kind === 'plan') {
                      if (stg.pendingPlanApprovals[remoteKey]?.callId !== gate.call_id) {
                        stg.setPendingPlanApproval({
                          callId: gate.call_id,
                          plan: ((gate.args ?? {}) as { plan?: string }).plan ?? '',
                          convKey: remoteKey,
                          ...seqField,
                        })
                      }
                    } else if (stg.pendingApprovals[remoteKey]?.callId !== gate.call_id) {
                      stg.setPendingApproval({
                        callId: gate.call_id,
                        tool: gate.tool ?? 'tool',
                        args: (gate.args ?? {}) as Record<string, unknown>,
                        convKey: remoteKey,
                        ...seqField,
                      })
                    }
                  }
                  return
                }
                return getRemoteDeviceMessages(hostId, conversationId)
                  .then((rows) => {
                    if (!streamingRef.current) return
                    const fetched = buildMessages(rows).map((message) => scopeRemoteMedia(message, hostId))
                    setTranscript(hostId, conversationId, fetched)
                    // #1229 review round 6: the status settles only
                    // AFTER the fetched rows land (the old order let the
                    // 100ms poll resolve the wait on a possibly-empty
                    // transcript when this fetch was slow).
                    // #1245 round 21 (CodeRabbit major, periodic twin of
                    // the reconcile exit above): a successful history read
                    // does not make the run successful - a tape outcome of
                    // error (the hub MISSED the frame) restores the
                    // failure the same way the terminal reconcile does;
                    // only a non-failure read settles to idle.
                    if (useAgent.getState().statusByConv[remoteKey] === 'error'
                        || tape.outcome?.type === 'error') {
                      // Keep/restore the failure. NB: the live error frame
                      // (the one that carries the message) already fired
                      // the #308 finish signal when it landed - a restored
                      // error here must NOT re-signal.
                      useAgent.getState().setStatus(remoteKey, 'error')
                    } else {
                      useAgent.getState().setStatus(remoteKey, 'idle')
                    }
                    // #1229 review round 5: the fetched transcript is the
                    // truth now - the send tail must NOT overwrite it with
                    // the (incomplete) live buffer.
                    recoveredFromTape = true
                    turnClosedCleanly = true
                  })
                  // #1229 review round 6: a failed fetch keeps the wait
                  // alive - the recovery cadence fires again instead of
                  // the send settling on incomplete rows.
                  .catch(() => {})
              })
              .catch(() => {})
          }
        }, POLL_MS)
      })
      // Issue #308: through setStatus so the #25 finish signal can fire.
      if (useAgent.getState().statusByConv[remoteKey] !== 'error') {
        useAgent.getState().setStatus(remoteKey, 'idle')
      }
      // The CONFIRMED closure (the terminal event) retires ONLY this
      // send's own ask_user cards. Call-id scoped (the SET of ids this
      // send opened): a live question of a newer turn (a different call
      // id) survives; an answered card (deleted from the set on
      // tool_result delivery) is a no-op.
      if (turnClosedCleanly && openedQuestionCallIds.size > 0) {
        useAgent.getState().setPendingQuestion((q) => (q && q.convKey === remoteKey && openedQuestionCallIds.has(q.callId) ? null : q))
      }
      // #1229 review round 16: a gate card the recovery installed
      // retires with the run's confirmed closure (id-scoped).
      // #1245 round 21 (CodeRabbit minor): the retire runs whenever a
      // recovered card exists - a gate-only run (no question lanes
      // opened) must not strand it behind the question-set block.
      if (turnClosedCleanly && recoveredGateCallId !== null) {
        useAgent.getState().setPendingApproval((a) => (a && a.convKey === remoteKey && a.callId === recoveredGateCallId ? null : a))
        useAgent.getState().setPendingPlanApproval((pl) => (pl && pl.convKey === remoteKey && pl.callId === recoveredGateCallId ? null : pl))
        recoveredGateCallId = null
      }
      // Persist the streamed rows into the viewer's own transcript cache.
      // #1229 review round 5: skipped when the recovery already reloaded
      // the fetched transcript - the live buffer is incomplete there.
      if (!recoveredFromTape) {
        setTranscript(hostId, conversationId, useAgent.getState().messagesByConv[remoteKey] ?? [])
      }
    } catch (error) {
      if (turnStarted) {
        // The turn failed mid-flight: preserve what was streamed and mark
        // the row with an error signal instead of silently going idle.
        useAgent.getState().setStatus(remoteKey, 'error')
        // A question parked when the turn died can never be answered.
        useAgent.getState().setPendingQuestion((q) => (q && q.convKey === remoteKey ? null : q))
        setTranscript(hostId, conversationId, useAgent.getState().messagesByConv[remoteKey] ?? [])
        setSendNote(`Turn failed — ${errorMessage(error)}`)
      } else {
        // The turn never started (offline/409/503): roll the optimistic
        // rows back and restore the draft so nothing is lost.
        useAgent.setState((s) => {
          const remaining = (s.messagesByConv[remoteKey] ?? []).filter((m) => m.id !== userId && m.id !== asstId)
          return {
            messagesByConv: { ...s.messagesByConv, [remoteKey]: remaining },
            statusByConv: { ...s.statusByConv, [remoteKey]: 'idle' },
          }
        })
        setTranscript(hostId, conversationId, useAgent.getState().messagesByConv[remoteKey] ?? [])
        setComposerText(text)
        setSendNote(`Message could not be sent — ${errorMessage(error)}`)
      }
    } finally {
      // #1229 review round 18: ONE cleanup per send - this finally
      // releases this send's seat exactly once (the unmount takes the
      // same path through the ref; whoever arrives second is a no-op).
      // The admitted server run keeps going either way.
      releaseSendSeat()
      sendInvalidateRef.current?.()
      sendInvalidateRef.current = null
      streamingRef.current = false
    }
  }
  return (
    <DialogShell onClose={editing ? () => void cancelEditing() : onClose} panelClassName="remote-transcript-panel flex max-h-[85%] w-full max-w-3xl flex-col rounded-lg   bg-zinc-900 shadow-2xl" panelRole="dialog" panelLabel={`Remote transcript: ${title}`}>
      <header className="flex items-start justify-between gap-4   px-4 py-3">
          <div className="min-w-0">
            <h2 className="truncate text-sm font-semibold text-zinc-100">{title}</h2>
            <p className="mt-1 font-mono text-[10px] text-zinc-500">{deviceName} <span className="px-1 text-zinc-700">·</span> {online ? 'remote transcript · read-only' : 'cached transcript · read-only offline'}</p>
          </div>
          <div className="flex shrink-0 gap-2">
            {!editing && <button disabled={!online || busy} className="rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800 disabled:opacity-40" onClick={() => void startEditing()}>Edit transcript</button>}
            {editing && <><button disabled={busy} className="rounded px-2 py-1 text-xs text-zinc-400 hover:bg-zinc-800" onClick={() => void cancelEditing()}>Cancel edit</button><button disabled={busy} className="rounded bg-blue-600 px-2 py-1 text-xs text-white hover:bg-blue-500 disabled:opacity-40" onClick={() => void saveEditing()}>{busy ? 'Saving…' : 'Save changes'}</button></>}
            <button className="rounded px-2 py-1 text-xs text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-blue-500" onClick={() => editing ? void cancelEditing() : onClose()} aria-label="Close remote transcript">Close</button>
          </div>
        </header>
      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
          {error && <div role="alert" className="flex items-center gap-2 py-4 text-xs text-red-400"><span>Could not load this transcript. {online ? 'Check the device connection and retry.' : 'Reconnect to this device to refresh its cached copy.'}</span><button className="shrink-0 rounded   px-2 py-1 text-[10px] text-zinc-300 hover:bg-zinc-800 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-blue-500" onClick={() => setRetry((value) => value + 1)}>Retry</button></div>}
          {(loading && messages === null) && !error && <div aria-label="Loading remote transcript" className="space-y-3 py-2"><div className="h-3 w-1/3 animate-pulse rounded bg-zinc-800"/><div className="h-12 w-2/3 animate-pulse rounded bg-zinc-800/70"/><div className="h-8 w-1/2 animate-pulse rounded bg-zinc-800/50"/></div>}
          {syncMessage && <p role="status" className="mb-2 text-xs text-amber-300">{syncMessage}</p>}
          {/* #1183: old-peer degrade - the /running poll failed (no run-state
              route on this peer's backend), so live-follow is off. Say so
              instead of freezing silently; the Reload button re-pulls the
              transcript by hand. */}
          {liveState === 'unavailable' && (
            <p role="status" className="mb-2 text-xs text-amber-300">
              Live updates unavailable on this device - it may be running an older version. Use Reload to refresh the transcript.
            </p>
          )}
          {editing && draftMessages && <p className="mb-2 font-mono text-[10px] text-emerald-400">EDIT LEASE HELD · transcript-only changes; composer disabled while editing</p>}
          {!editing && sendNote && <p role="status" className="mb-2 text-xs text-red-400">{sendNote}</p>}
          {renderedMessages?.length === 0 && <p className="py-4 text-xs text-zinc-500">This device chat has no messages yet.</p>}
          // #844 follow-up: the remote objective is the root prompt (first user
          // message), which is also rendered as the first transcript row. Show the
          // goal banner only when it carries something beyond that row, so the root
          // prompt isn't duplicated (banner + bubble). The first row stays intact,
          // so any images/media it carries still render.
          // #856: a nonempty remote checklist still shows the card even when the
          // objective matches the first user message (the suppression above only
          // applies when there is no checklist to display).
          {((remoteTodos && remoteTodos.length > 0) || (remoteObjective && remoteObjective !== (remoteObjectiveRow?.content ?? ''))) && (
            <ObjectiveCard objective={remoteObjective} iteration={goalIterationCount(renderedMessages ?? [])} todos={remoteTodos} />
          )}
          {renderedMessages && renderedMessages.length > 0 && <div className="space-y-4">{renderedMessages.map((message, index) => editing ? <RemoteEditBlock key={message.id} message={message} index={index} onEdit={(text, emissionIndex) => setDraftMessages((current) => current?.map((item, itemIndex) => {
              if (itemIndex !== index) return item
              // #1386 review: row-local edit state - a coalesced block edits
              // ONE emission textarea at a time (emissionTexts[emissionIndex]);
              // a single-textarea block edits `content` directly. The commit
              // maps each edited emission onto its own source row.
              if (emissionIndex === undefined || !item.emissionRowIds) return { ...item, content: text }
              const texts = item.emissionTexts ?? item.emissionRowIds.map(() => undefined)
              texts[emissionIndex] = text
              return { ...item, emissionTexts: texts }
            }) ?? null)} /> : <MessageView key={message.id} msg={message} workspaceOverride={remoteConversationWorkspace} /> )}</div>}
        </div>
      {/* #308 follow-up: the remote ask_user card — answers route to the
          device turn answer endpoint so the blocked runner resumes. The
          transcript itself carries no duplicate annotation: one question
          surface (ledger redesign, 2026-11-05). */}
      {pendingRemoteQuestion && (
        <div className="border-t border-orange-800/60 px-4 pb-3 pt-3">
          {pendingRemoteQuestion.round && pendingRemoteQuestion.round.length > 0 ? (
            // #1456: the remote viewer has no round card - fall back to
            // the single-question card so the run never dead-ends (the
            // issue's out-of-scope call: remote surface revisited later).
            <AskUserCard
              key={pendingRemoteQuestion.callId}
              pending={{
                ...pendingRemoteQuestion,
                question: 'Grill round - answer each question below, one at a time.',
                round: undefined,
                options: pendingRemoteQuestion.round.flatMap((q) =>
                  q.options.map((o) => ({
                    label: `${q.question} — ${o.label}`,
                    description: o.description,
                  })),
                )
              }}
              remote={{ hostId, conversationId }}
            />
          ) : (
            <AskUserCard key={pendingRemoteQuestion.callId} pending={pendingRemoteQuestion} remote={{ hostId, conversationId }} />
          )}
        </div>
      )}
      {!editing && (
        <footer className="flex items-end gap-2 border-t border-zinc-700 px-4 py-2">
          <textarea
            aria-label="Message this device chat"
            className="min-h-9 flex-1 resize-none rounded bg-zinc-950 px-2 py-1.5 text-sm text-zinc-200 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-40"
            placeholder={online ? 'Message this device chat…' : 'Device offline — reconnect to send'}
            rows={1}
            disabled={!online}
            value={composerText}
            onChange={(event) => setComposerText(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault()
                void sendRemoteTurn()
              }
            }}
          />
          <button
            className="shrink-0 rounded bg-blue-600 px-3 py-1.5 text-xs text-white hover:bg-blue-500 disabled:opacity-40"
            disabled={!online || !composerText.trim() || remoteStatus !== 'idle'}
            onClick={() => void sendRemoteTurn()}
          >
            {remoteStatus !== 'idle' ? 'Running…' : 'Send'}
          </button>
        </footer>
      )}
      {editing && <footer className="  px-4 py-2 font-mono text-[10px] text-zinc-600">LEASED TRANSCRIPT EDIT</footer>}
    </DialogShell>
  )
}

/** #1386 review: the edit surface for ONE transcript block. A coalesced
 *  assistant block (emissionRowIds) renders one textarea per pooled
 *  emission, each seeded from that emission's slice of the block text -
 *  so editing (or lengthening) one emission can never shift characters
 *  onto another row. A single-row block renders one textarea over the
 *  whole content. `onEdit(text, emissionIndex?)` routes the change into
 *  the draft's row-local edit state. */
function RemoteEditBlock({ message, index, onEdit }: {
  message: ChatMessage
  index: number
  onEdit: (text: string, emissionIndex?: number) => void
}) {
  const rowIds = message.emissionRowIds
  if (!rowIds?.length) {
    return (
      <label className="block">
        <span className="mb-1 block font-mono text-[10px] text-zinc-500">{message.role}</span>
        <textarea
          aria-label={`Edit ${message.role} message ${index + 1}`}
          className="min-h-20 w-full rounded   bg-zinc-950 p-2 text-sm text-zinc-200"
          value={message.content}
          onChange={(event) => onEdit(event.target.value)}
        />
      </label>
    )
  }
  // Slice each pooled emission's ORIGINAL text out of the block content
  // at the recorded offsets (separator-aware, same rule as the display
  // join: a slice ends just before the next emission's separator). The
  // slices are only seeds - once an emission is edited its own textarea
  // carries the edited text, independent of the other rows.
  const offsets = message.emissionOffsets ?? []
  const texts = message.emissionTexts
  return (
    <div className="block space-y-1">
      <span className="mb-1 block font-mono text-[10px] text-zinc-500">
        {message.role} · {rowIds.length} joined emissions — edited separately
      </span>
      {rowIds.map((rowId, i) => {
        const from = Math.min(offsets[i] ?? 0, message.content.length)
        let to
        if (i + 1 < rowIds.length) {
          const next = Math.min(Math.max(offsets[i + 1] ?? message.content.length, from), message.content.length)
          to = next > from && message.content[next - 1] === '\n' ? next - 1 : next
        } else {
          to = message.content.length
        }
        const value = texts?.[i] ?? message.content.slice(from, to)
        return (
          <textarea
            key={rowId}
            aria-label={`Edit ${message.role} message ${index + 1}, emission ${i + 1} of ${rowIds.length}`}
            className="min-h-20 w-full rounded   bg-zinc-950 p-2 text-sm text-zinc-200"
            value={value}
            onChange={(event) => onEdit(event.target.value, i)}
          />
        )
      })}
    </div>
  )
}

/** Reverse of scopeRemoteMedia for one image entry: strip the owner prefix
 *  so a committed row stores the host-local rel path (non-string entries and
 *  un-prefixed strings pass through unchanged). */
function unscopeRemoteImage(image: string, hostId: string): string {
  const prefix = `remote-image:${hostId}:`
  return image.startsWith(prefix) ? image.slice(prefix.length) : image
}

/** Bind image paths in cached transcript records to their conversation owner. */
function scopeRemoteMedia<T>(value: T, hostId: string): T {
  if (Array.isArray(value)) return value.map((item) => scopeRemoteMedia(item, hostId)) as T
  if (!value || typeof value !== 'object') return value
  const entries = Object.entries(value as Record<string, unknown>).map(([key, item]) => {
    if (key === 'image' && typeof item === 'string') return [key, remoteMediaRef(hostId, item)]
    if (key === 'images' && Array.isArray(item)) {
      return [key, item.map((image) => typeof image === 'string' ? remoteMediaRef(hostId, image) : scopeRemoteMedia(image, hostId))]
    }
    return [key, scopeRemoteMedia(item, hostId)]
  })
  return Object.fromEntries(entries) as T
}

export function DeviceGroups({
  devices,
  workspaces,
  conversations,
  onChange,
  onOpenConversation,
  adding,
  setAdding,
}: {
  devices: RemoteDevice[]
  workspaces: WorkspaceRow[]
  conversations: Array<{ id: number; title: string; workspace: string | null; updated_at: string }>
  onChange: () => void
  onOpenConversation: (conversation: { id: number; workspace: string | null }) => void
  /** Controlled by the sidebar's unified Add… menu (local folder / remote device). */
  adding: boolean
  setAdding: (value: boolean) => void
}) {
  const [url, setUrl] = useState('')
  const [passphrase, setPassphrase] = useState('')
  const [scanning, setScanning] = useState(false)
  const [hosts, setHosts] = useState<RemoteHostFound[]>([])
  const [error, setError] = useState<string | null>(null)
  const [working, setWorking] = useState<string | null>(null)
  const [passByDevice, setPassByDevice] = useState<Record<string, string>>({})
  // Devices that need passphrase input (saved credential was rejected)
  const [passRequired, setPassRequired] = useState<Record<string, boolean>>({})
  const [removeConfirmId, setRemoveConfirmId] = useState<string | null>(null)
  const [disconnectConfirmId, setDisconnectConfirmId] = useState<string | null>(null)
  const [refreshingDevices, setRefreshingDevices] = useState(false)
  const [expandedDevices, setExpandedDevices] = useState<Record<string, boolean>>({})
  const [deviceChats, setDeviceChats] = useState<Record<string, RemoteConversation[]>>({})
  const [deviceChatStatus, setDeviceChatStatus] = useState<Record<string, 'online' | 'cached'>>({})
  const [loadingDeviceChats, setLoadingDeviceChats] = useState<Record<string, boolean>>({})
  const [deviceChatErrors, setDeviceChatErrors] = useState<Record<string, string | null>>({})
  // Per-device operation errors (connect/remove), rendered next to the device
  // row that caused them instead of orphaned at the section's bottom.
  const [deviceErrors, setDeviceErrors] = useState<Record<string, string | null>>({})
  const deviceChatRequestRef = useRef<Record<string, number>>({})
  // Issue #308: liveness for the remote device chat rows (working dots,
  // finished bar/pill) reads the same per-conversation status maps the local
  // rows use — remote keys live in statusByConv/finishedByConv too.
  const statusByConv = useAgent((s) => s.statusByConv)
  const finishedByConv = useAgent((s) => s.finishedByConv)
  // #308 follow-up: the blocked (needs-you) yellow bar keys off pending
  // questions too — a remote ask_user parks its turn on an answer future.
  const pendingQuestions = useAgent((s) => s.pendingQuestions)
  const [remoteConversation, setRemoteConversation] = useState<{
    hostId: string
    conversationId: string
    title: string
    online: boolean
    workspace?: string | null
  } | null>(null)
  const [addingFolderFor, setAddingFolderFor] = useState<string | null>(null)

  const refreshDeviceChats = useCallback(async (hostId: string) => {
    const requestId = (deviceChatRequestRef.current[hostId] ?? 0) + 1
    deviceChatRequestRef.current[hostId] = requestId
    const isCurrent = () => deviceChatRequestRef.current[hostId] === requestId
    setLoadingDeviceChats((current) => ({ ...current, [hostId]: true }))
    setDeviceChatErrors((current) => ({ ...current, [hostId]: null }))
    try {
      const result = await listRemoteDeviceConversations(hostId)
      if (!isCurrent()) return
      setDeviceChats((current) => ({ ...current, [hostId]: result.conversations }))
      setDeviceChatStatus((current) => ({ ...current, [hostId]: result.status }))
    } catch (e) {
      if (isCurrent()) setDeviceChatErrors((current) => ({ ...current, [hostId]: errorMessage(e) }))
    } finally {
      if (isCurrent()) setLoadingDeviceChats((current) => ({ ...current, [hostId]: false }))
    }
  }, [])

  useEffect(() => {
    const hostIds = new Set(devices.map((device) => device.host_id))
    for (const device of devices) void refreshDeviceChats(device.host_id)
    for (const hostId of Object.keys(deviceChatRequestRef.current)) {
      if (!hostIds.has(hostId)) deviceChatRequestRef.current[hostId] = (deviceChatRequestRef.current[hostId] ?? 0) + 1
    }
  }, [devices, refreshDeviceChats])
  // Typed connect/add errors: name the problem and the recovery instead of
  // dumping a raw backend string at the user.
  const connectError = (raw: string): string => {
    const message = raw.replace(/^\d+:\s*/, '')
    const lower = message.toLowerCase()
    if (lower.includes('passphrase') || lower.includes('auth') || lower.includes('401') || lower.includes('403'))
      return 'Wrong passphrase. Check the passphrase set on that device’s YAAH instance, then retry.'
    if (lower.includes('econnrefused') || lower.includes('timeout') || lower.includes('unreachable') || lower.includes('network') || lower.includes('fetch'))
      return `Device unreachable. Make sure YAAH is running on that machine, then retry. (${message})`
    return message
  }
  const [folderPath, setFolderPath] = useState('')
  const askToConnect = async (device: RemoteDevice, secret?: string) => {
    const passphrase = secret ?? passByDevice[device.host_id] ?? ''
    setWorking(device.host_id)
    setDeviceErrors((current) => ({ ...current, [device.host_id]: null }))
    try {
      await connectRemoteDevice(device.host_id, passphrase)
      setPassByDevice((current) => ({ ...current, [device.host_id]: '' }))
      setPassRequired((current) => ({ ...current, [device.host_id]: false }))
      await useRemote.getState().refreshDevices()
      onChange()
    } catch (e) {
      const msg = connectError(errorMessage(e))
      setDeviceErrors((current) => ({ ...current, [device.host_id]: msg }))
      // If this looks like an auth failure, mark the device as needing a passphrase
      const lower = errorMessage(e).toLowerCase()
      if (lower.includes('passphrase') || lower.includes('auth') || lower.includes('401') || lower.includes('403')) {
        setPassRequired((current) => ({ ...current, [device.host_id]: true }))
      }
    } finally {
      setWorking(null)
    }
  }
  const scan = async () => {
    setScanning(true)
    setError(null)
    try {
      const [found, me] = await Promise.all([discoverHosts(), localInstanceInfo()])
      setHosts(found.hosts.filter((host) => host.iid && host.iid !== me.instance_id))
    } catch (e) {
      setError(errorMessage(e))
    } finally {
      setScanning(false)
    }
  }
  const add = async (deviceUrl = url, secret = passphrase) => {
    if (!deviceUrl.trim()) return
    setWorking('add')
    setError(null)
    try {
      const device = await addRemoteDevice(deviceUrl.trim(), secret)
      // Adding and connecting are one task in the user's mind: connect
      // immediately instead of dropping the new row into offline limbo.
      if (secret.trim() || device.status !== 'online') {
        try {
          await connectRemoteDevice(device.host_id, secret)
        } catch {
          // Best-effort; the offline row's Connect... affordance picks it up
          // with a typed error rather than a dead end.
        }
      }
      setPassphrase('')
      setUrl('')
      setAdding(false)
      await useRemote.getState().refreshDevices()
      onChange()
    } catch (e) {
      setError(errorMessage(e).replace(/^\d+:\s*/, ''))
    } finally {
      setWorking(null)
    }
  }
  const remove = async (device: RemoteDevice) => {
    setWorking(device.host_id)
    setDeviceErrors((current) => ({ ...current, [device.host_id]: null }))
    try {
      await removeRemoteDevice(device.host_id)
      await useRemote.getState().refreshDevices()
      onChange()
    } catch (e) {
      setDeviceErrors((current) => ({ ...current, [device.host_id]: `Could not remove ${device.name}: ${errorMessage(e)}` }))
    } finally {
      setWorking(null)
    }
  }
  const refreshDeviceList = async () => {
    if (refreshingDevices) return
    setRefreshingDevices(true)
    setError(null)
    const ok = await useRemote.getState().refreshDevices()
    if (ok) onChange()
    else setError('Could not refresh devices. Check the backend connection and try again.')
    setRefreshingDevices(false)
  }
  const selectDeviceWorkspace = (workspacePath: string) => {
    useAgent.getState().setWorkspace(workspacePath)
    useAgent.getState().newConversation()
  }
  return (
    <section className="mb-2   pb-2" aria-label="Remote devices">
      {devices.length > 0 && (
      <div className="flex items-center justify-between px-1 py-1">
        <h2 className="font-mono text-[10px] font-semibold uppercase tracking-wider text-zinc-500">Remote devices</h2>
        <div className="flex items-center gap-1">
          <button className="rounded px-1.5 py-0.5 text-[10px] text-zinc-500 hover:bg-zinc-800 hover:text-zinc-200 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-blue-500 disabled:opacity-50" onClick={() => void refreshDeviceList()} disabled={refreshingDevices || working !== null} aria-label="Refresh devices" title="Refresh device status and workspace lists">
            {refreshingDevices ? 'Refreshing…' : '↻ Refresh'}
          </button>
        </div>
      </div>
      )}
      {adding && (
        <div className="space-y-1.5 px-1 pb-2">
          <input aria-label="Device URL" className="w-full rounded   bg-zinc-800 px-2 py-1 font-mono text-[11px] text-zinc-200 placeholder:text-zinc-500 focus:border-zinc-500 focus:outline-none" placeholder="http://192.168.1.10:8765" value={url} onChange={(event) => setUrl(event.target.value)} />
          <input aria-label="Device passphrase" type="password" autoComplete="new-password" className="w-full rounded   bg-zinc-800 px-2 py-1 font-mono text-[11px] text-zinc-200 placeholder:text-zinc-500 focus:border-zinc-500 focus:outline-none" placeholder="Passphrase (saved in device profile)" value={passphrase} onChange={(event) => setPassphrase(event.target.value)} />
          <div className="flex items-center justify-between">
            <button className="rounded px-1 py-0.5 text-[10px] text-zinc-500 hover:text-zinc-200 disabled:opacity-50" disabled={scanning || working !== null} onClick={() => void scan()}>{scanning ? 'Scanning…' : 'Scan network'}</button>
            <div className="flex gap-1.5"><button className="rounded px-2 py-1 text-[10px] text-zinc-400 hover:bg-zinc-800" onClick={() => setAdding(false)}>Cancel</button><button className="rounded bg-blue-600 px-2 py-1 text-[10px] text-white hover:bg-blue-500 disabled:opacity-50" disabled={working !== null || !url.trim()} onClick={() => void add()}>{working === 'add' ? 'Verifying…' : 'Save device'}</button></div>
          </div>
          {hosts.length > 0 && <div className="max-h-24 overflow-auto   pt-1">{hosts.map((host) => <button key={`${host.host}:${host.port}`} className="block w-full truncate px-1 py-1 text-left text-[10px] text-zinc-300 hover:bg-zinc-800" onClick={() => { const discovered = `http://${host.host}:${host.port}`; setUrl(discovered); if (!host.auth) void add(discovered, '') }}>{host.name} · {host.host}:{host.port}</button>)}</div>}
          {error && <p role="alert" className="text-[10px] text-red-400">{error}</p>}
        </div>
      )}
      {devices.map((device) => {
        const deviceWorkspaces = workspaces.filter((row) => row.owner_id === device.host_id)
        const localDeviceConversations = conversations.filter((conversation) => parseNsWorkspace(conversation.workspace)?.hostId === device.host_id).sort((a, b) => b.updated_at.localeCompare(a.updated_at))
        const ownedConversations = deviceChats[device.host_id] ?? []
        const connected = device.status === 'online'
        const statusLabel = device.status === 'online' ? 'online' : device.status === 'error' ? 'connection error' : 'offline · cached'
        const expanded = expandedDevices[device.host_id] ?? true
        const addFolder = async () => {
          const raw = folderPath.trim()
          if (!raw || !connected) return
          setWorking(device.host_id)
          setError(null)
          try {
            const namespaced = nsWorkspace(device.host_id, raw)
            await addWorkspace(namespaced, device.host_id)
            setFolderPath('')
            setAddingFolderFor(null)
            await useRemote.getState().refreshDevices()
            onChange()
          } catch (e) {
            setDeviceErrors((current) => ({ ...current, [device.host_id]: `Could not add folder on ${device.name}: ${errorMessage(e)}` }))
          } finally {
            setWorking(null)
          }
        }
        return (
          <div key={device.host_id} className="group/device">
            <div className="flex items-center gap-1 rounded px-1 py-1 hover:bg-zinc-800/50">
              <button className="rounded px-1 text-[10px] text-zinc-600 hover:text-zinc-200" aria-label={`${expanded ? 'Collapse' : 'Expand'} ${device.name}`} aria-expanded={expanded} onClick={() => setExpandedDevices((current) => ({ ...current, [device.host_id]: !expanded }))}>{expanded ? '⌄' : '›'}</button>
              <button className="min-w-0 flex-1 truncate text-left text-xs text-zinc-300" title={`${device.url} · ${statusLabel}`} onClick={() => setExpandedDevices((current) => ({ ...current, [device.host_id]: true }))}>{device.name}</button>
              <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${connected ? 'bg-emerald-500' : device.status === 'error' ? 'bg-red-500' : 'bg-zinc-600'}`} title={statusLabel} aria-label={statusLabel} />
              <button className="rounded px-1 text-[10px] text-zinc-500 hover:bg-zinc-800 hover:text-zinc-200 disabled:opacity-50" aria-label={connected ? `Disconnect ${device.name}` : `Disconnect ${device.name} (currently offline)`} title={connected ? 'Disconnect device' : 'Disconnect (device is offline)'} disabled={working !== null || !connected} onClick={() => setDisconnectConfirmId(device.host_id)}>{working === device.host_id ? '…' : '−'}</button>
              {!connected && <span className="shrink-0 text-[10px] text-zinc-500" title={`Full status: ${statusLabel}`}>{device.status === 'error' ? 'connection error' : 'offline · cached'}</span>}
              <button className="rounded px-1 text-[10px] text-zinc-600 opacity-0 hover:text-red-400 group-hover/device:opacity-100 focus:opacity-100" aria-label={`Remove ${device.name}`} title={`Remove ${device.name}`} disabled={working !== null} onClick={() => setRemoveConfirmId(device.host_id)}>×</button>
            </div>
            {/* Reconnect lives on its own sub-row (not wedged into the header):
                a labelled passphrase field with a visible Connect action. The
                button no longer requires a passphrase, so auth-less devices can
                reconnect too. Enter submits. */}
            {!connected && (
              <div className="flex items-center gap-1 px-6 pb-1 pt-0.5">
                {passRequired[device.host_id] && (
                  <input
                    className="min-w-0 flex-1 rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[10px] text-zinc-200 placeholder:text-zinc-500 focus:border-zinc-500 focus:outline-none"
                    type="password"
                    autoComplete="new-password"
                    aria-label={`Passphrase for ${device.name}`}
                    placeholder="Passphrase (set on that device’s YAAH instance)"
                    value={passByDevice[device.host_id] ?? ''}
                    onChange={(event) => setPassByDevice((current) => ({ ...current, [device.host_id]: event.target.value }))}
                    onKeyDown={(event) => { if (event.key === 'Enter' && working === null) void askToConnect(device) }}
                  />
                )}
                <button className="shrink-0 rounded bg-zinc-700 px-2 py-0.5 text-[10px] text-zinc-100 hover:bg-zinc-600 disabled:opacity-50" disabled={working !== null} onClick={() => void askToConnect(device)}>{working === device.host_id ? 'Connecting…' : 'Connect…'}</button>
              </div>
            )}
            {deviceErrors[device.host_id] && (
              <div role="alert" className="flex items-center justify-between gap-2 px-6 py-1 text-[10px] text-red-400">
                <span className="min-w-0">{deviceErrors[device.host_id]}</span>
                <button className="shrink-0 rounded px-1 text-zinc-300 hover:bg-zinc-800 hover:text-zinc-100 disabled:opacity-50" disabled={working !== null} onClick={() => void askToConnect(device)}>Retry</button>
              </div>
            )}
            {expanded && <>
              {deviceWorkspaces.map((row) => (
                <div key={row.path ?? `${device.host_id}:default`}>
                  <button className="flex w-full items-center gap-1.5 truncate rounded py-1 pl-6 pr-1 text-left font-mono text-[10px] text-zinc-500 hover:bg-zinc-800/60 hover:text-zinc-200 disabled:opacity-50" disabled={!connected} title={connected ? row.path ?? 'Device home folder' : 'Offline — cached workspace name; reconnect to use'} onClick={() => selectDeviceWorkspace(row.path ?? '')}><span className="truncate">{row.label}</span><span className="ml-auto shrink-0 text-[10px] text-zinc-600" aria-hidden="true">›</span></button>
                  {localDeviceConversations.filter((conversation) => conversation.workspace === row.path).slice(0, 3).map((conversation) => {
                    // #482 (owner repro): a locally-owned chat on a device's workspace is
                    // still a sidebar chat - its turn streams through the local loop into
                    // the same numeric-keyed statusByConv/finishedByConv/pendingQuestions
                    // maps every other row reads. Render the same #25 status slot with the
                    // same precedence (blocked > finished > running), so the yellow tracer
                    // shows while it works and orange/green on question/finish.
                    const localKey = String(conversation.id)
                    const localFinished = finishedByConv[localKey] ?? null
                    const localRunning = statusByConv[localKey] === 'thinking' || statusByConv[localKey] === 'running-tool'
                    const localBlocked = pendingQuestions[localKey] != null
                    const localSlot = localBlocked
                      ? <span aria-hidden="true" className="run-bar run-bar-orange mr-1.5 shrink-0" title="Waiting for you — a question is pausing this run" />
                      : localFinished === 'error'
                        ? <span aria-hidden="true" className="run-bar run-bar-red mr-1.5 shrink-0" title="Run failed" />
                        : localFinished === 'ok'
                          ? <span aria-hidden="true" className="run-bar run-bar-green mr-1.5 shrink-0" title="Run finished" />
                          : localRunning
                            ? <span aria-hidden="true" className="run-dots mr-1.5 shrink-0" title="Working…"><i /><i /><i /></span>
                            : null
                    return (
                      <button key={`local:${conversation.id}`} className="flex w-full items-center truncate rounded py-1 pl-10 pr-2 text-left text-[11px] text-zinc-500 hover:bg-zinc-800/60 hover:text-zinc-200" title={`${conversation.title} · locally owned chat using this device's workspace`} onClick={() => onOpenConversation(conversation)}>{localSlot}{conversation.title}<span className="ml-1 font-mono text-[10px] text-zinc-600">local chat</span></button>
                    )
                  })}
                </div>
              ))}
              {!connected && deviceWorkspaces.length === 0 && <p className="px-6 py-1 text-[10px] text-zinc-500">No cached workspaces</p>}
              <div className="mt-1   pt-1">
                <div className="flex items-center justify-between px-6 py-0.5">
                  <span className="font-mono text-[10px] uppercase tracking-wider text-zinc-500">Device chats</span>
                  <button className="rounded px-1 text-[10px] text-zinc-600 hover:bg-zinc-800 hover:text-zinc-300 disabled:opacity-50" aria-label={`Refresh chats from ${device.name}`} title="Refresh cached transcripts from this device" disabled={loadingDeviceChats[device.host_id] || working !== null} onClick={() => void refreshDeviceChats(device.host_id)}>{loadingDeviceChats[device.host_id] ? '…' : '↻'}</button>
                </div>
                {loadingDeviceChats[device.host_id] && ownedConversations.length === 0 && <p className="px-6 py-1 text-[10px] text-zinc-500">Loading device chats…</p>}
                {deviceChatErrors[device.host_id] && ownedConversations.length === 0 && <div role="alert" className="flex items-center justify-between gap-2 px-6 py-1 text-[10px] text-red-400"><span>Could not load device chats</span><button className="rounded px-1 text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200 disabled:opacity-50" disabled={working !== null} onClick={() => void refreshDeviceChats(device.host_id)}>Retry</button></div>}
                {ownedConversations.map((conversation) => {
                  const transcriptOnline = connected && deviceChatStatus[device.host_id] === 'online'
                  // Issue #308: liveness signals for remote rows, same slot
                  // and precedence as ConversationRow (blocked > finished >
                  // running). Blocked needs remote ask_user cards — out of
                  // scope here (dependency noted in the issue).
                  const rowKey = remoteConversationKey(device.host_id, conversation.conversation_id)
                  const finished = finishedByConv[rowKey] ?? null
                  const running = statusByConv[rowKey] === 'thinking' || statusByConv[rowKey] === 'running-tool'
                  // Same precedence as ConversationRow (#25): blocked > finished > running.
                  const blocked = pendingQuestions[rowKey] != null
                  const statusSlot = blocked
                    ? <span aria-hidden="true" className="run-bar run-bar-orange mr-1.5 shrink-0" title="Waiting for you — a question is pausing this run" />
                    : finished === 'error'
                    ? <span aria-hidden="true" className="run-bar run-bar-red mr-1.5 shrink-0" title="Run failed" />
                    : finished === 'ok'
                      ? <span aria-hidden="true" className="run-bar run-bar-green mr-1.5 shrink-0" title="Run finished" />
                      : running
                        ? <span aria-hidden="true" className="run-dots mr-1.5 shrink-0" title="Working…"><i /><i /><i /></span>
                        : null
                  return <button key={`remote:${device.host_id}:${conversation.conversation_id}`} className="block w-full truncate rounded py-1 pl-6 pr-2 text-left text-[11px] text-zinc-400 hover:bg-zinc-800/60 hover:text-zinc-200" title={`${conversation.title} · ${transcriptOnline ? 'remote chat' : 'cached · read-only offline'}`} onClick={() => setRemoteConversation({ hostId: device.host_id, conversationId: conversation.conversation_id, title: conversation.title, online: transcriptOnline, workspace: conversation.workspace })}>{statusSlot}{conversation.title}<span className={`ml-1 font-mono text-[10px] ${transcriptOnline ? 'text-zinc-600' : 'text-zinc-500'}`}>{transcriptOnline ? 'remote' : 'cached · read-only'}</span></button>
                })}
                {!loadingDeviceChats[device.host_id] && !deviceChatErrors[device.host_id] && ownedConversations.length === 0 && <p className="px-6 py-1 text-[10px] text-zinc-500">No cached device chats</p>}
              </div>
              {connected && <button className="ml-6 mt-0.5 rounded px-1 py-0.5 text-[10px] text-zinc-600 hover:bg-zinc-800 hover:text-zinc-300" onClick={() => { setAddingFolderFor(addingFolderFor === device.host_id ? null : device.host_id); setFolderPath('') }}>+ Add folder</button>}
              {addingFolderFor === device.host_id && connected && <div className="ml-6 mt-1   pl-2"><input autoFocus className="w-full rounded   bg-zinc-800 px-1.5 py-1 font-mono text-[10px] text-zinc-200 focus:border-zinc-500 focus:outline-none" aria-label={`Folder path on ${device.name}`} placeholder="path on device" value={folderPath} onChange={(event) => setFolderPath(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter') void addFolder(); if (event.key === 'Escape') setAddingFolderFor(null) }} /><button className="mt-1 rounded bg-blue-600 px-2 py-0.5 text-[10px] text-white hover:bg-blue-500 disabled:opacity-50" disabled={!folderPath.trim() || working !== null} onClick={() => void addFolder()}>{working === device.host_id ? 'Adding…' : 'Add folder'}</button></div>}
            </>}
          </div>
        )
      })}
      {!adding && error && <p role="alert" className="px-2 py-1 text-[10px] text-red-400">{error}</p>}
      {disconnectConfirmId && (
        <ConfirmDialog title={`Disconnect ${devices.find((device) => device.host_id === disconnectConfirmId)?.name ?? 'device'}?`} body="Chats and device metadata stay here. Any open remote conversation will stop working until you reconnect with the device passphrase. Local workspaces and chats are unaffected." confirmLabel="Disconnect" onCancel={() => setDisconnectConfirmId(null)} onConfirm={() => {
          const hostId = disconnectConfirmId;
          setDisconnectConfirmId(null);
          void disconnectRemoteDevice(hostId).then(() => { void useRemote.getState().refreshDevices(); onChange() }).catch((e) => setError(String(e)));
        }} />
      )}
      {removeConfirmId && (
        <ConfirmDialog title={`Remove ${devices.find((device) => device.host_id === removeConfirmId)?.name ?? 'device'}?`} body="This removes the saved device and its cached workspace list from this sidebar. It does not delete data on the remote machine." confirmLabel="Remove device" onCancel={() => setRemoveConfirmId(null)} onConfirm={() => {
          const device = devices.find((item) => item.host_id === removeConfirmId);
          setRemoveConfirmId(null);
          if (device) void remove(device);
        }} />
      )}
      {remoteConversation && <RemoteTranscriptDialog key={`${remoteConversation.hostId}:${remoteConversation.conversationId}`} {...remoteConversation} deviceName={devices.find((device) => device.host_id === remoteConversation.hostId)?.name ?? remoteConversation.hostId} onClose={() => setRemoteConversation(null)} />}
    </section>
  )
}
// Exported for the collapsed-live-chats tests (issue #310) — same pattern as
// #1375: the reload-persistence derivation. A chat whose sidebar signals
// say 'errored' must still show its word AFTER a reload - the in-memory
// error lane dies with the tab, so the reason is re-derived from the two
// durable sources that outlive it: the persisted failure marker (the
// backend writes a role='system' 'turn failed: ...' row when a turn dies)
// and the tape's terminal outcome (the backend keeps the latest terminal
// event per buffer, and the buffer survives until the conversation is
// purged or the process restarts). Both are trimmed existing text; a
// failed read never crashes the derivation - it just leaves the word
// without a reason.
async function deriveErroredReason(convId: number): Promise<string> {
  try {
    const rows = await getMessagePage(convId, TRANSCRIPT_PAGE)
    for (let i = rows.length - 1; i >= 0; i--) {
      const r = rows[i]
      if (r.role !== 'system') continue
      let content = r.content
      try {
        const parsed: unknown = JSON.parse(content)
        // Structural system rows (file changes, notes) are not failure
        // markers - skip them. A genuine marker is PLAIN text: a parse
        // that SUCCEEDS is a structural row; a parse failure is the
        // marker case (and a JSON scalar like 42 is not an object).
        if (parsed && typeof parsed === 'object') continue
      } catch {
        // not JSON - a genuine failure marker
      }
      // #1375 review round 1: `[\s\S]*` matches the COMPLETE remaining
      // text - a model-error `str(e)` can carry newlines (the backend
      // persists it verbatim), and `$` without the `m` flag only ever
      // matched the first line, so a multiline marker fell through and
      // an OLDER marker won. firstLine trims what follows.
      const m = /^turn failed:\s*([\s\S]*)$/.exec(content)
      if (m) return firstLine(m[1])
    }
  } catch {
    // history unreadable - fall through to the tape source
  }
  try {
    const tape = await getAgentTape(convId, 0)
    const outcome = tape.outcome as { type?: string; message?: string } | null | undefined
    if (outcome?.type === 'error') return firstLine(outcome.message ?? 'Unknown agent error')
  } catch {
    // tape unreadable - the word stays without a reason
  }
  return ''
}

/** #1375: the sidebar's inline answer box. A plain ask_user parked in a
 *  chat the owner is NOT watching can be answered right from the row:
 *  Enter submits through the SAME endpoint the in-chat card's submit uses
 *  (submitAnswer -> /api/conversations/<id>/answer), so the answer lands
 *  as a normal user message. ask_round cards and approval gates never
 *  render this - they open the chat (settled #1375 boundary). */
function RowInlineAnswer({ convId, pending }: { convId: number; pending: PendingQuestion }) {
  const setPendingQuestion = useAgent((s) => s.setPendingQuestion)
  const [draft, setDraft] = useState('')
  const { submitting, err, respond } = useCardSubmit(
    pending.callId,
    () => {
      setDraft('')
      setPendingQuestion((q) => (q && q.callId === pending.callId ? null : q))
    },
    // #1375 review round 1 (major): the CUSTOM sender submits to THIS
    // row's conversation. The default path submits to the globally
    // selected conversationId (approvalCards' useCardSubmit) - answering
    // chat 31's parked question while chat 7 is open would target chat
    // 7, get a 409 from the backend's conv/call mismatch, and retire
    // chat 31's VALID card. The retire callback stays the fourth slot.
    (text) => submitAnswer(convId, pending.callId, text),
    // #1056 discipline (mirrored from AskUserCard): a 409 means the
    // asking run is gone - retire the card instead of showing the raw
    // refusal (an unanswerable box is the locked-up-chat UX).
    () => setPendingQuestion((q) => (q && q.callId === pending.callId ? null : q)),
  )
  // #1375 review round 1: keyed by the question identity (the caller
  // keys this component by pending.callId), so tape recovery swapping
  // question A for B remounts with an empty draft - a typed answer to
  // A can never be submitted against B.
  return (
    <div className="lg-row-answer flex items-center gap-1 px-2 pb-1" onClick={(e) => e.stopPropagation()}>
      <input
        className="min-w-0 flex-1 rounded border border-zinc-700 bg-zinc-900 px-1.5 py-0.5 text-[11px] text-zinc-200 placeholder-zinc-600 focus:outline-none focus-visible:ring-1 focus-visible:ring-orange-400"
        placeholder="Answer…"
        aria-label="Answer the agent's question from the sidebar"
        disabled={submitting}
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            // #1375 review round 1: IME safety, mirrored from the
            // composer - Enter confirming a CJK composition must not
            // submit; isComposing (or keyCode 229) means the composition
            // is still live, so the key confirms the text instead.
            if (e.nativeEvent.isComposing || e.keyCode === 229) return
            e.preventDefault()
            const text = draft.trim()
            if (text) respond(text)
          }
        }}
      />
      {err && <span className="shrink-0 text-[10px] text-red-400" title={err}>!</span>}
    </div>
  )
}
// ConversationRow: the sidebar's list is a testable seam.
export function ConversationList({
  addingDevice,
  setAddingDevice,
}: {
  addingDevice: boolean
  setAddingDevice: (value: boolean) => void
}) {
  // #1107: per-field selectors - only conversationId/workspace changes
  // re-render the list; actions are stable store identities.
  const conversationId = useAgent((s) => s.conversationId)
  const setConversationId = useAgent((s) => s.setConversationId)
  const loadHistory = useAgent((s) => s.loadHistory)
  const setWorkspace = useAgent((s) => s.setWorkspace)
  const newConversation = useAgent((s) => s.newConversation)
  const workspace = useAgent((s) => s.workspace)
  // Per-conversation run status: rows with an in-flight turn show a spinner
  // (issue #10). Reference-stable selector — only re-renders on status writes.
  const statusByConv = useAgent((s) => s.statusByConv)
  // #1376: the busy collision notice rides the info toast (the Agents
  // dialog does the same); NoticeDialog is the error presentation only.
  const pushToast = useAgent((s) => s.pushToast)
  // Scheduled runs (issue #41) never write statusByConv — they stream inside
  // the backend — so the row spinner also keys off the agents poller's live
  // `running` flag, mapped by pinned conversation.
  const agents = useAgent((s) => s.agents)
  const agentRunningConvs = new Set(
    agents.filter((a) => a.running).map((a) => a.conversation_id),
  )
  // Row start/stop: conversation id -> agent, so the toggle can reach the
  // agent API without a lookup per click.
  const refreshAgents = useAgent((s) => s.refreshAgents)
  const agentByConv = new Map(agents.map((a) => [a.conversation_id, a]))
  // Conversations whose run the user just asked to stop: the row dims its
  // "working" signal right away (the click registered) and the toggle re-polls
  // agents fast until the backend settles, instead of waiting out the 5s poll.
  const [stoppingConvs, setStoppingConvs] = useState<Set<number>>(new Set())
  const clearStopping = (id: number) =>
    setStoppingConvs((prev) => {
      if (!prev.has(id)) return prev
      const next = new Set(prev)
      next.delete(id)
      return next
    })
  // Issue #81: pause/resume the agent's schedule straight from the row menu —
  // same full-record PATCH (agentToBody + enabled flipped) the AgentsDialog's
  // pause/resume button uses, then refresh so the row label flips.
  // #81/#199: one PATCH-and-refresh shape for every schedule enable/disable
  // from the sidebar (row menu, stop button) — the same full-record PATCH
  // (agentToBody + enabled) the AgentsDialog's pause/resume uses.
  const patchAgentEnabled = (
    a: ScheduledAgent,
    enabled: boolean,
    errorTitle: string,
  ) => {
    updateAgent(a.id, agentToBody(a, enabled))
      .then(() => refreshAgents())
      .catch((e) =>
        setNotice({
          title: errorTitle,
          message: String((e as { message?: string }).message ?? e),
        }),
      )
  }
  const toggleAgentEnable = (c: { id: number }) => {
    const a = agentByConv.get(c.id)
    if (!a) return
    patchAgentEnabled(a, !a.enabled, `Could not update "${a.name}"`)
  }
  // #199: the row's one-shot — runs the agent exactly once, immediately,
  // regardless of enabled/paused state. Enabled agents get the dialog-
  // identical "run now" (the schedule advances from this fire); paused
  // agents get the ?one_shot=true fire, which leaves the parked slot alone
  // and the agent paused.
  const runAgentOnce = (c: { id: number }) => {
    const a = agentByConv.get(c.id)
    if (!a) return
    runAgentNow(a.id, { oneShot: a.enabled === false })
      .then((r) => {
        // #1376: a mid-turn collision on a one-shot is not a failed run --
        // surface it as an info notice, not a hard error. #1382 review:
        // a queued response (202) reads the same way as a busy one.
        if (r?.busy || r?.queued) {
          pushToast({ kind: 'info', title: `"${a.name}" is mid-turn`, body: r.detail ?? 'Press again once the turn finishes.' })
          return
        }
        void refreshAgents()
      })
      .catch((e) =>
        setNotice({
          title: `Could not run "${a.name}"`,
          message: String((e as { message?: string }).message ?? e),
        }),
      )
  }
  // #199: stop — cancel any in-flight run AND disable (pause) the schedule.
  // An idle agent just pauses; a running one gets the same immediate cancel
  // as before (the backend settles it through the pause-mid-run path, which
  // also drops pending retries), then the enable PATCH pauses the schedule.
  const stopAgentAndPause = (c: { id: number }) => {
    const a = agentByConv.get(c.id)
    if (!a) return
    if (a.running) {
      setStoppingConvs((prev) => new Set(prev).add(c.id))
      cancelAgent(c.id).catch(() => {})
      const started = Date.now()
      const settle = async () => {
        await refreshAgents()
        const still = useAgent
          .getState()
          .agents.some((x) => x.conversation_id === c.id && x.running)
        if (!still || Date.now() - started > 10000) clearStopping(c.id)
        else window.setTimeout(() => void settle(), 400)
      }
      window.setTimeout(() => void settle(), 400)
    }
    if (!a.enabled) return
    patchAgentEnabled(a, false, `Could not pause "${a.name}"`)
  }
  // Issue #25 sidebar signals: needs-you (any user-blocking gate) and the
  // finished-but-unacknowledged map (set by setStatus, cleared on open).
  const pendingQuestions = useAgent((s) => s.pendingQuestions)
  const pendingApprovals = useAgent((s) => s.pendingApprovals)
  const pendingPlanApprovals = useAgent((s) => s.pendingPlanApprovals)
  const finishedByConv = useAgent((s) => s.finishedByConv)
  const errorByConv = useAgent((s) => s.errorByConv)
  // #1375: the reload-persistence reason cache. Keyed by conv id; the
  // value is the derived first error line ('' = derived, none found).
  // Entries are dropped when the chat's error signal clears, so a later
  // successful run never keeps a stale reason.
  const [erroredReasonByConv, setErroredReasonByConv] = useState<Record<string, string>>({})
  const [convs, setConvs] = useState<Array<{ id: number; title: string; workspace: string | null; updated_at: string; chat_type?: 'chat' | 'agent' }>>([])
  const [workspaces, setWorkspaces] = useState<WorkspaceRow[]>([])
  // Expanded groups show their chats (capped, with show-more stepping);
  // collapsed groups show the header only. Persisted per workspace.
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  // Session-only show-more stepping: +5 visible chats per click, resets on
  // restart (deliberate tightness persists; casual browsing doesn't).
  const [extra, setExtra] = useState<Record<string, number>>({})
  const [notice, setNotice] = useState<{ title: string; message: string } | null>(null)
  const [sysTarget, setSysTarget] = useState<{ id: number; title: string } | null>(null)
  // #1460 review: the target carries the row's own chat_type, and the
  // dialog's agent-lookup status ('loading' until the pre-delete refresh
  // settles, 'failed' when /api/agents refuses) - an agent chat's Delete
  // cannot run until the pinned agent's name is known.
  const [deleteTarget, setDeleteTarget] = useState<
    { id: number; title: string; isAgent: boolean } | null
  >(null)
  const [deleteAgentLookup, setDeleteAgentLookup] = useState<'loading' | 'ok' | 'failed'>('ok')
  // Move chat (issue #8): the row being relocated — the picker dialog reads
  // the workspace registry and POSTs /move, then this list refreshes.
  const [moveTarget, setMoveTarget] = useState<{ id: number; title: string; workspace: string | null } | null>(null)
  const [removeWsTarget, setRemoveWsTarget] = useState<WorkspaceRow | null>(null)
  // #1472: inline workspace label editor — the workspace id being renamed, or null.
  const [editingWsId, setEditingWsId] = useState<number | null>(null)
  const [editingWsLabel, setEditingWsLabel] = useState('')
  const [menuOpenId, setMenuOpenId] = useState<number | null>(null)
  // #42: pointer-event drag reordering of workspace groups. HTML5 DnD never
  // fires its drop in WebView2 (two attempts on the original branch), so the
  // drag runs on mousedown/mousemove/mouseup against the header rows.
  const [dragWs, setDragWs] = useState<{ id: number; y: number } | null>(null)
  const [dropTargetId, setDropTargetId] = useState<number | null>(null)
  const wsHeaderRefs = useRef(new Map<number, HTMLElement>())
  const dragMovedRef = useRef(false)
  const devices = useRemote((s) => s.devices)
  const refreshDevices = useRemote((s) => s.refreshDevices)

  const refresh = useCallback(() => {
    listConversations().then((rows) => {
      // #1466 review (stale list response): a manual rename stamps
      // manualTitleByConv; a list response that raced the rename keeps the
      // user-set title instead of restoring the pre-rename row.
      const manual = useAgent.getState().manualTitleByConv
      const merged = Object.keys(manual).length
        ? rows.map((r) =>
            manual[String(r.id)] != null ? { ...r, title: manual[String(r.id)] } : r,
          )
        : rows
      setConvs(merged)
      // Feed the send-target workspace cache (#460): a conversation drain
      // resolves the conversation's OWN workspace from these rows instead of
      // the active workspace at drain time.
      for (const r of rows) convWorkspaceCache.set(String(r.id), r.workspace ?? '')
      useAgent.setState({ titleByConv: {} })
    }).catch(() => setConvs([]))
    listWorkspaces().then(setWorkspaces).catch(() => setWorkspaces([]))
    void refreshDevices()
  }, [refreshDevices])
  useEffect(() => {
    refresh()
    // workspace too: adding a workspace (Sidebar) flips the active workspace,
    // and the new registry row must appear without any other refresh trigger.
  }, [conversationId, workspace, refresh])

  // Issue #388: re-sort the sidebar when a run finishes (the backend bumps
  // updated_at once per run now, so the refresh picks up the new position).
  // Uses a ref so the timer survives finishedByConv state changes — the user
  // clearing a finish signal mid-timer must not cancel the pending refresh.
  const sidebarRefreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => {
    const hasFinished = Object.keys(finishedByConv).length > 0
    if (!hasFinished) {
      if (sidebarRefreshTimerRef.current) {
        clearTimeout(sidebarRefreshTimerRef.current)
        sidebarRefreshTimerRef.current = null
      }
      return
    }
    sidebarRefreshTimerRef.current = setTimeout(refresh, 300)
    return () => {
      if (sidebarRefreshTimerRef.current) {
        clearTimeout(sidebarRefreshTimerRef.current)
        sidebarRefreshTimerRef.current = null
      }
    }
  }, [finishedByConv, refresh])
  // Expanded state persists per workspace (Q14); a group with no remembered
  // state starts expanded.
  useEffect(() => {
    const next: Record<string, boolean> = {}
    for (const w of workspaces) {
      const key = expandKey(w.path ?? '')
      try {
        next[key] = localStorage.getItem(key) !== '0'
      } catch {
        next[key] = true
      }
    }
    setExpanded(next)
  }, [workspaces])

  /** Name click: collapsed -> expand + start a new draft chat in this
   *  workspace; expanded -> collapse. No chevron — the name is the toggle. */
  const toggleGroup = (path: string | null) => {
    const key = expandKey(path ?? '')
    const wasExpanded = expanded[key] ?? true
    setExpanded((c) => ({ ...c, [key]: !wasExpanded }))
    // Re-expansion starts fresh at 5+active: show-more stepping is
    // session-scoped browsing state, dropped on collapse.
    setExtra((e) => ({ ...e, [key]: 0 }))
    try {
      localStorage.setItem(key, wasExpanded ? '0' : '1')
    } catch {
      /* non-persistent toggle is fine */
    }
    if (!wasExpanded) {
      setWorkspace(path ?? '')
      newConversation()
    }
  }

  // Esc closes an open row menu — the app-wide dialog contract (dialogs,
  // settings, preview all dismiss on Escape; the row menu is no exception).
  useEscClose(menuOpenId !== null, () => setMenuOpenId(null))
  // Conversations are local-owned even when their selected workspace belongs
  // to a remote. Keep the transcript under that device while preserving the
  // local conversation ID and local read/write APIs.
  const visibleConvs = convs.filter((conversation) => parseNsWorkspace(conversation.workspace) === null)
  const remoteConvs = convs.filter((conversation) => parseNsWorkspace(conversation.workspace) !== null)
  // Scheduled agents (issue #41): each agent chat is pinned under its own
  // workspace, above the workspace's normal chats. The composer gating map
  // comes from the AgentRunWatcher's store slice.
  const agentChatByConv = useAgent((s) => s.agentChatByConv)
  const [agentsDialog, setAgentsDialog] = useState<{ ws: string | null; agentId: string | null } | null>(null)

  /** Open a locally-owned conversation and adopt its workspace. */
  const openConversation = (c: { id: number; workspace: string | null }) => {
    setConversationId(c.id)
    setWorkspace(c.workspace ?? '')
    // #1217: carry the conversation row's durable fold metadata into the
    // history load so the persistent fold marker survives the reload (the
    // marker row itself is never persisted). The row read is best-effort -
    // a failure degrades to today's no-marker behavior, never blocks open.
    // #1455: the history read is TAIL-ONLY - the newest TRANSCRIPT_PAGE
    // rows; the fold watermark (when the row read succeeds) bounds the
    // window: the fold covers everything at/below the watermark, so a
    // tail window that reaches it holds every unfolded row. A failed row
    // read loads the plain tail (no marker reconstruction, as today).
    Promise.all([
      getMessagePage(c.id, TRANSCRIPT_PAGE),
      getConversation(c.id).catch(() => null),
    ])
      .then(([rows, conv]) =>
        loadHistory(
          c.id,
          rows,
          conv
            ? {
                compaction: { watermark: conv.compaction_watermark, summary: conv.compaction_summary },
                windowed: true,
              }
            : { windowed: true },
        ),
      )
      .catch(() => {})
  }

  // Group rows by workspace; Default (null path) first, then by the most
  // recent conversation activity in each group.
  const localWorkspaces = workspaces.filter((workspace) => !workspace.owner_id)
  const groups: Array<{ ws: WorkspaceRow; items: typeof convs }> = []
  // #382: a legacy row stored with workspace='' (not NULL) matched no
  // group and vanished from the sidebar. Backend writers normalize now,
  // but rows written before the fix must still render — map '' to null.
  const groupKeyOf = (ws: string | null | undefined) => (ws || null)
  for (const w of localWorkspaces) {
    groups.push({ ws: w, items: visibleConvs.filter((c) => groupKeyOf(c.workspace) === w.path) })
  }
  const knownPaths = new Set(localWorkspaces.map((w) => w.path))
  for (const c of visibleConvs) {
    const p = groupKeyOf(c.workspace)
    if (!knownPaths.has(p)) {
      // A conversation filed under a path the registry doesn't know yet
      // (created between registry refreshes) still gets its group.
      groups.push({
        ws: {
          id: -1,
          path: p,
          label: p === null ? 'Default (Home)' : wsBasename(p),
          last_opened_at: null,
          exists: p === null || true,
          conversation_count: 0,
        },
        items: [],
      })
      knownPaths.add(p)
    }
  }
  const orderedGroups = sortWorkspaceGroups(groups)

  // #42: manual order persistence + drag handling over the workspace headers.
  const orderedLocalIds = orderedGroups
    .filter((g) => g.ws.id !== -1 && !g.ws.owner_id)
    .map((g) => g.ws.id)
  const applyDragOrder = (targetId: number) => {
    if (dragWs === null || !dragMovedRef.current) return
    const next = reorderIds(orderedLocalIds, dragWs.id, targetId)
    if (next.join() === orderedLocalIds.join()) return
    // Optimistic: stamp positions locally so the sort switches to manual
    // order immediately, then persist.
    setWorkspaces((rows) =>
      rows.map((r) => {
        const idx = next.indexOf(r.id)
        return idx === -1 ? r : { ...r, position: idx }
      }),
    )
    reorderWorkspaces(next).catch(() => {})
  }

  const beginWorkspaceDrag = (e: React.PointerEvent, wsId: number) => {
    if (e.button !== 0) return
    dragMovedRef.current = false
    setDragWs({ id: wsId, y: e.clientY })
    // Issue #478: capture the pointer so the drag survives the cursor leaving
    // the header mid-drag — without it, the drag ends the moment the pointer
    // stream stops reaching the header.
    e.currentTarget.setPointerCapture(e.pointerId)
  }
  useEffect(() => {
    if (dragWs === null) return
    const onMove = (e: PointerEvent) => {
      dragMovedRef.current = true
      setDragWs((d) => (d ? { ...d, y: e.clientY } : d))
      const rects = new Map<number, { top: number; bottom: number }>()
      for (const [id, el] of wsHeaderRefs.current) {
        const r = el.getBoundingClientRect()
        rects.set(id, { top: r.top, bottom: r.bottom })
      }
      setDropTargetId(nearestRowByY(rects, e.clientY))
    }
    const onUp = () => {
      if (dropTargetId !== null) applyDragOrder(dropTargetId)
      setDragWs(null)
      setDropTargetId(null)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    return () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
    }
  })

  for (const g of orderedGroups) {
    g.items.sort((a, b) => b.updated_at.localeCompare(a.updated_at))
  }

  // Liveness atoms (issue #310): what makes a chat's run state visible in
  // the sidebar. renderRow turns them into row props; the collapsed-group
  // filter uses isLive to decide which rows survive collapse. One source of
  // truth, so the two can never disagree.
  // Issue #308: remote device chats have no numeric id — their status lives
  // under the `remote:<host>:<conv>` key, so the helpers take the row's key
  // shape and read both stores uniformly with the numeric local rows.
  const isRunning = (key: string, id: number) =>
    statusByConv[key] === 'thinking' ||
    statusByConv[key] === 'running-tool' ||
    agentRunningConvs.has(id)
  const isBlocked = (key: string) =>
    Boolean(
      pendingQuestions[key] ||
        pendingApprovals[key] ||
        pendingPlanApprovals[key],
    )
  const isFinished = (key: string) => Boolean(finishedByConv[key])
  const isLive = (key: string, id: number) => isRunning(key, id) || isBlocked(key) || isFinished(key)

  // #1375: derive each row's state word from the lanes above. Pure read of
  // state the client already holds - the derivation never fetches and never
  // writes (the reload-persistence reason comes from the cached map, filled
  // by the effect below).
  const stateWordFor = (c: { id: number }): RowStateWord | null => {
    const key = String(c.id)
    const q = pendingQuestions[key]
    const approval = pendingApprovals[key]
    const word = rowStateWord({
      question: q ? { question: q.question, callId: q.callId } : null,
      approvalTool: approval ? approval.tool : null,
      planPending: Boolean(pendingPlanApprovals[key]),
      activityLabel: null,
      running: isRunning(key, c.id),
      finishedError: finishedByConv[key] === 'error',
      errorText: errorByConv[key] ?? erroredReasonByConv[key] ?? null,
      // A chat with a live signal or a run status has run; a fresh chat
      // (no signals, no status) never had a run - it carries no word.
      hasRun:
        finishedByConv[key] !== undefined ||
        statusByConv[key] !== undefined ||
        q != null ||
        approval != null ||
        pendingPlanApprovals[key] != null,
    })
    return word.kind === 'done' || word.kind === 'never' ? null : word
  }

  // #1375 reload persistence: when a chat's error signal appears and the
  // in-memory error lane has no text for it (a reload killed the lane),
  // derive the reason from the durable sources once and cache it.
  useEffect(() => {
    const missing = Object.keys(finishedByConv).filter(
      (key) =>
        finishedByConv[key] === 'error' &&
        errorByConv[key] == null &&
        erroredReasonByConv[key] === undefined &&
        /^\d+$/.test(key),
    )
    if (missing.length === 0) return
    let alive = true
    void (async () => {
      for (const key of missing) {
        const reason = await deriveErroredReason(Number(key))
        if (!alive) return
        setErroredReasonByConv((m) => ({ ...m, [key]: reason }))
      }
    })()
    return () => {
      alive = false
    }
  }, [finishedByConv, errorByConv, erroredReasonByConv])

  // #1375: a cleared error signal retires its cached reason - the word
  // follows the newest event, so a successful re-run must not keep the
  // old failure's reason around.
  useEffect(() => {
    setErroredReasonByConv((m) => {
      const stale = Object.keys(m).filter((key) => finishedByConv[key] !== 'error')
      if (stale.length === 0) return m
      const next = { ...m }
      for (const key of stale) delete next[key]
      return next
    })
  }, [finishedByConv])

  // #1375 review round 1 (major): reload persistence of the errored WORD
  // itself. finishedByConv is in-memory - it starts empty after a reload,
  // so a chat that failed while the tab was closed rendered no word at
  // all (the reason cache above only fills for signals that exist). The
  // durable sources outlive the tab, so once per mount each local chat
  // is probed: the tape's terminal outcome first (the newest terminal
  // event, no history read), then the persisted failure-marker row.
  // statusByConv is empty after a reload, so hasRun derives from the
  // probe alone - no status write: writing one would make the row claim
  // a run state the client never observed.
  useEffect(() => {
    if (convs.length === 0) return
    let alive = true
    void (async () => {
      for (const c of convs) {
        if (!alive) return
        const key = String(c.id)
        if (useAgent.getState().finishedByConv[key] !== undefined) continue
        try {
          const tape = await getAgentTape(c.id, 0)
          if (!alive) return
          if (tape.running) continue
          const outcome = tape.outcome ?? [...(tape.events ?? [])].reverse().find(
            (ev) => ev.type === 'done' || ev.type === 'error' || ev.type === 'stopped',
          )
          if (outcome?.type === 'error') {
            useAgent.setState((s) => ({
              statusByConv: { ...s.statusByConv, [key]: 'error' },
              finishedByConv: { ...s.finishedByConv, [key]: 'error' },
              errorByConv: { ...s.errorByConv, [key]: outcome.message ?? null },
            }))
            continue
          }
          if (outcome?.type === 'done') {
            useAgent.setState((s) => ({
              statusByConv: { ...s.statusByConv, [key]: 'idle' },
              finishedByConv: { ...s.finishedByConv, [key]: 'ok' },
            }))
            continue
          }
          // #1375 review round 2 (CodeRabbit): a tape that carries a
          // terminal outcome IS the latest run's truth - a 'stopped'
          // outcome (or any non-error terminal one) must NOT fall
          // through to the history failure-marker scan below, or an
          // older 'turn failed:' row from an earlier run would
          // resurrect an error the newest run already moved past. The
          // scan only runs when the tape carries NO terminal outcome -
          // a buffer-less chat whose history is the only durable source.
          if (outcome) continue
        } catch {
          // tape unreadable - fall through to the failure-marker source
        }
        // No terminal outcome on the tape (buffer gone): the persisted
        // 'turn failed' marker row is the older durable source.
        try {
          const rows = await getMessagePage(c.id, TRANSCRIPT_PAGE)
          if (!alive) return
          // #1375 review round 3 (CodeRabbit): the history fallback
          // must use the LATEST run's outcome. Scan from the end for
          // the newest 'turn failed' marker, then check: is there any
          // ASSISTANT row AFTER it? A failed run never writes an
          // assistant row after its marker (the marker is the last
          // thing the error handler writes). A successful run writes
          // assistant rows and no marker. So an assistant row after
          // the newest marker proves a newer run succeeded - the old
          // failure must not resurrect.
          let markerIdx = -1
          for (let i = rows.length - 1; i >= 0; i--) {
            const r = rows[i]
            if (r.role !== 'system') continue
            if (!/^turn failed:/.test(r.content)) continue
            markerIdx = i
            break
          }
          if (markerIdx >= 0) {
            // Any assistant row after the marker = newer run succeeded.
            const newerRun = rows.slice(markerIdx + 1).some(
              (r) => r.role === 'assistant',
            )
            if (!newerRun) {
              const r = rows[markerIdx]
              const reason = firstLine(r.content.replace(/^turn failed:\s*/, ''))
              useAgent.setState((s) => ({
                statusByConv: { ...s.statusByConv, [key]: 'error' },
                finishedByConv: { ...s.finishedByConv, [key]: 'error' },
                errorByConv: { ...s.errorByConv, [key]: reason },
              }))
            }
          }
        } catch {
          // history unreadable - the chat carries no recovered word
        }
      }
    })()
    return () => {
      alive = false
    }
    // convs identity only: the probe is once-per-mount; a later refresh
    // must not re-probe chats the store already carries signals for.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [convs])

  // #1375 review round 1 (major): parked BACKGROUND chats must show their
  // waiting word after a reload and after a hub reconnect - RunHubMirror
  // reconciles only the SELECTED conversation, so a chat parked on
  // ask_user or an approval gate behind it renders no word until opened
  // (#1375 requires both). The tape's pending_question / pending_gate
  // registrations are the durable source (the same data the open-chat
  // reconcile hydrates from). Scheduled agents' pinned chats are covered
  // by the agent list: they park on their own fires and are the rows the
  // owner watches from the sidebar.
  const hubEpoch = useHubEpoch()
  useEffect(() => {
    if (convs.length === 0) return
    let alive = true
    const probes: Array<Promise<void>> = []
    const probe = async (id: number) => {
      const key = String(id)
      try {
        const tape = await getAgentTape(id, 0)
        if (!alive) return
        // #1375 review round 2 (CodeRabbit): the probe also RETIRES.
        // A tape with no pending registration (question answered, gate
        // cleared, or run ended) must clear a card this client still
        // holds for that chat - otherwise the row stays `waiting`
        // forever after the reconnect that answered it. An UNREADABLE
        // tape keeps the card (the row's current state is the best
        // known truth).
        // Retire only on a tape that CARRIES the lane fields - a tape
        // shaped without them (a client stub, a legacy snapshot) proves
        // nothing about the registrations, so the held cards stay.
        if ('pending_question' in tape || 'pending_gate' in tape) {
          const stRetire = useAgent.getState()
          if (!tape.pending_question && stRetire.pendingQuestions[key]) {
            stRetire.setPendingQuestion((q) => (q && q.convKey === key ? null : q))
          }
          if (!tape.pending_gate && (stRetire.pendingApprovals[key] || stRetire.pendingPlanApprovals[key])) {
            stRetire.syncTapeGate({ op: 'clear', convKey: key })
          }
        }
        if (!tape.running) return
        const pq = tape.pending_question
        const st = useAgent.getState()
        if (pq && typeof pq.call_id === 'string' && pq.call_id) {
          if (!st.pendingQuestions[key] || st.pendingQuestions[key].callId !== pq.call_id) {
            const isRound = (pq as { kind?: string }).kind === 'ask_round'
            useAgent.getState().setPendingQuestion({
              callId: pq.call_id,
              question: pq.args?.question ?? '',
              options: normalizeAskOptions(pq.args?.options),
              ...(isRound ? { round: normalizeRoundQuestions((pq.args as { questions?: unknown })?.questions) } : {}),
              convKey: key,
            })
          }
        }
        const gate = tape.pending_gate
        if (gate && typeof gate.call_id === 'string' && gate.call_id) {
          const stg = useAgent.getState()
          if (gate.kind === 'plan') {
            if (stg.pendingPlanApprovals[key]?.callId !== gate.call_id) {
              stg.setPendingPlanApproval({
                callId: gate.call_id,
                plan: ((gate.args ?? {}) as { plan?: string }).plan ?? '',
                convKey: key,
              })
            }
          } else if (stg.pendingApprovals[key]?.callId !== gate.call_id) {
            stg.setPendingApproval({
              callId: gate.call_id,
              tool: gate.tool ?? 'tool',
              args: (gate.args ?? {}) as Record<string, unknown>,
              convKey: key,
            })
          }
        }
      } catch {
        // unreadable tape - the row keeps its current state
      }
    }
    void listAgents()
      .then((res) => {
        if (!alive) return
        for (const a of res.agents ?? []) {
          if (typeof a.conversation_id === 'number') probes.push(probe(a.conversation_id))
        }
      })
      .catch(() => {
        // agent list unreadable - the local-chat probes below still run
      })
    for (const c of convs) probes.push(probe(c.id))
    void Promise.all(probes)
    return () => {
      alive = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [convs, hubEpoch])

  const renderRow = (c: typeof convs[number], isAgent: boolean) => (
    <ConversationRow
      key={c.id}
      conv={c}
      active={c.id === conversationId}
      running={isRunning(String(c.id), c.id)}
      blocked={isBlocked(String(c.id))}
      finished={finishedByConv[String(c.id)] ?? null}
      stateWord={stateWordFor(c)}
      onAnswer={
        isAgent
          ? undefined
          : (text) => {
              const q = pendingQuestions[String(c.id)]
              if (q) submitAnswer(c.id, q.callId, text).catch(() => {})
            }
      }
      isAgent={isAgent}
      menuOpen={menuOpenId === c.id}
      setMenuOpen={(open) => setMenuOpenId(open ? c.id : null)}
      onOpen={() => openConversation(c)}
      onExport={() =>
        exportConversationMarkdown(c.id, c.title).catch((e) =>
          setNotice({ title: 'Export failed', message: String(e?.message ?? e) }),
        )
      }
      onSys={() => setSysTarget({ id: c.id, title: c.title })}
      onDelete={() => {
        // #1460 review: agent chats gate their confirm on the pinned
        // agent's name - open the dialog, then re-refresh the agent list
        // so a newly created agent (or a failed lookup) is caught before
        // Delete can run.
        setDeleteTarget({ id: c.id, title: c.title, isAgent })
        if (isAgent) {
          setDeleteAgentLookup('loading')
          void refreshAgents().then((ok) =>
            setDeleteAgentLookup(ok ? 'ok' : 'failed'),
          )
        }
      }}
      onMove={
        isAgent
          ? undefined
          : () => setMoveTarget({ id: c.id, title: c.title, workspace: c.workspace ?? null })
      }
      onRename={
        isAgent
          ? undefined
          : (title) => {
              // #1466: optimistic rename - the row shows the new name
              // instantly (conv list + the live-title override, so a
              // streaming chat's title events cannot clobber it), then the
              // cosmetic PATCH persists it (the backend skips the
              // updated_at bump for a title-only write, so the sidebar
              // does not re-sort). A failed write rolls back via refresh().
              setConvs((rows) =>
                rows.map((r) => (r.id === c.id ? { ...r, title } : r)),
              )
              // #1466 review: setManualTitle (not setTitle) records the
              // ownership so queued automatic title events cannot clobber
              // the optimistic write; a failed write drops the ownership
              // record (the rollback refresh then shows the true state).
              useAgent.getState().setManualTitle(c.id, title)
              updateConversation(c.id, { title }).catch(() => {
                useAgent.setState((s) => {
                  const next = { ...s.manualTitleByConv }
                  delete next[String(c.id)]
                  return { manualTitleByConv: next }
                })
                setNotice({ title: 'Rename failed', message: 'The chat kept its old name.' })
                void refresh()
              })
            }
      }
      onRunOnce={isAgent ? () => runAgentOnce(c) : undefined}
      onStopRun={isAgent ? () => stopAgentAndPause(c) : undefined}
      stopping={stoppingConvs.has(c.id)}
      onAgentSettings={
        isAgent
          ? () => {
              const aid = agentChatByConv[String(c.id)]
              if (aid) setAgentsDialog({ ws: c.workspace, agentId: aid })
            }
          : undefined
      }
      onToggleEnable={isAgent ? () => toggleAgentEnable(c) : undefined}
      agentEnabled={agentByConv.get(c.id)?.enabled}
      pendingFires={isAgent ? agentByConv.get(c.id)?.pending_fires ?? 0 : 0}
    />
  )

  return (
    <div className="flex-1 overflow-y-auto">
      {/* Remote devices render at the bottom of the sidebar so the local
          device's chats stay first — the local device is implied by default.
          The "This device" heading was dropped: the top groups ARE this
          device, and the heading only made sense as a separator from remote
          devices, which now sit below (issue: blank space above "This
          device"). */}
      {orderedGroups.map(({ ws, items }) => {
        const key = expandKey(ws.path ?? '')
        const isExpanded = expanded[key] ?? true
        const isActiveWs = (ws.path ?? '') === (workspace || '')
        const isDragging = dragWs?.id === ws.id
        const isDropTarget = dropTargetId === ws.id && dragWs !== null && dragWs.id !== ws.id
        // Agent chats pin above the workspace's normal chats (issue #41);
        // the 5-cap and show-more stepping apply to normal chats only.
        const wsAgents = items.filter((c) => c.chat_type === 'agent')
        const chats = items.filter((c) => c.chat_type !== 'agent')
        // Capped view: the 5 most recent chats, plus the open conversation
        // appended whenever it ranks older (the list never hides what you're
        // looking at); "show more" steps +5 per click, session-only.
        const activeIdx = chats.findIndex((c) => c.id === conversationId)
        const base = Math.min(5 + (extra[key] ?? 0), chats.length)
        const head = chats.slice(0, base)
        // The active chat sits outside the head block: append it (never a
        // duplicate — only when its index is past the head) so it stays
        // visible directly above the "show more" line.
        const visible =
          activeIdx >= base ? [...head, chats[activeIdx]] : head
        const hidden = chats.length - visible.length
        // Issue #310: a collapsed group must not hide chats with live run
        // state — working (streaming turn or scheduled-agent run), blocked
        // on the user, or finished-but-unacknowledged. isLive is shared
        // with renderRow above so the collapsed filter and the row props
        // cannot drift. Derived from the store on every render (never
        // snapshotted at collapse time), so a chat that gets blocked while
        // collapsed surfaces without user action and a live chat that goes
        // idle disappears again. Same rows, same status-slot precedence as
        // expanded rendering.
        const liveRows = isExpanded ? [] : [...wsAgents, ...chats].filter((c) => isLive(String(c.id), c.id))
        return (
          <div key={ws.path ?? 'default'} className={`mb-2.5 rounded-lg border p-1 ${
              isActiveWs ? 'border-[#3a3a3a]' : 'border-[#2e2e2e]'
            } bg-[#202020]`}>
            {/* Workspace section (#1474 V3 "Well"): the group wrapper is a
                contained well card; the header row carries no hover plate
                (the card is the plate). The name IS the toggle: click expands the group
                and starts a new chat there; click again collapses. The active
                workspace (the open conversation's workspace) carries the
                state marker — it survives collapse so a hidden active chat
                stays findable. */}
            <div className="group flex items-center gap-0.5 rounded px-1.5 pt-1 pb-1.5">
              <button
                ref={(el) => {
                  if (el && ws.id !== -1 && !ws.owner_id) wsHeaderRefs.current.set(ws.id, el)
                  else wsHeaderRefs.current.delete(ws.id)
                }}
                onPointerDown={(e) => {
                  if (ws.id !== -1 && !ws.owner_id) beginWorkspaceDrag(e, ws.id)
                }}
                className={`min-w-0 flex-1 truncate text-left font-mono text-[10px] font-semibold uppercase tracking-[0.1em] ${
                  isActiveWs ? 'text-zinc-200' : 'text-zinc-400'
                } hover:text-zinc-200 ${isDragging ? 'opacity-60' : ''} ${
                  isDropTarget ? 'ring-1 ring-blue-500' : ''
                } ${ws.id !== -1 && !ws.owner_id ? 'cursor-grab active:cursor-grabbing' : ''}`}
                title={
                  ws.path === null
                    ? 'No root directory — conversations without a workspace'
                    : parseNsWorkspace(ws.path)?.path || ws.path
                }
                aria-expanded={isExpanded}
                onClick={() => {
                  // A drag ends as pointerup on this button — don't also
                  // toggle collapse / start a new chat (#42).
                  if (dragMovedRef.current) return
                  toggleGroup(ws.path)
                }}
              >
                {editingWsId === ws.id ? (
                  <input
                    autoFocus
                    className="min-w-0 flex-1 truncate rounded border border-zinc-600 bg-zinc-900 px-1 font-mono text-[11px] font-semibold uppercase tracking-wider text-zinc-100 outline-none focus:border-blue-500"
                    value={editingWsLabel}
                    maxLength={64}
                    onChange={(e) => setEditingWsLabel(e.target.value)}
                    onClick={(e) => e.stopPropagation()}
                    onPointerDown={(e) => e.stopPropagation()}
                    onKeyDown={(e) => {
                      // IME safety: Enter confirming a CJK composition must
                      // never submit the label (same guard as the composer).
                      if (e.nativeEvent.isComposing || e.keyCode === 229) return
                      if (e.key === 'Enter') {
                        e.preventDefault()
                        const trimmed = editingWsLabel.trim()
                        if (trimmed && ws.id !== -1 && !ws.owner_id) {
                          setWorkspaceLabel(ws.id, trimmed)
                            .then(() => refresh())
                            .catch((err) => setNotice({ title: 'Rename failed', message: String(err?.message ?? err) }))
                        }
                        setEditingWsId(null)
                      } else if (e.key === 'Escape') {
                        e.preventDefault()
                        setEditingWsId(null)
                      }
                    }}
                    onBlur={() => {
                      const trimmed = editingWsLabel.trim()
                      if (trimmed && ws.id !== -1 && !ws.owner_id) {
                        setWorkspaceLabel(ws.id, trimmed)
                          .then(() => refresh())
                          .catch((err) => setNotice({ title: 'Rename failed', message: String(err?.message ?? err) }))
                      }
                      setEditingWsId(null)
                    }}
                  />
                ) : (
                  <span className="min-w-0 truncate">
                    {ws.label}
                    {ws.path !== null && !ws.exists && (
                      <span className="ml-1 text-amber-500" title="Folder not found on disk">
                        ⚠
                      </span>
                    )}
                  </span>
                )}
                <span
                  className="ml-1.5 shrink-0 font-mono text-[9px] max-lg:text-[12px] tracking-normal text-zinc-500"
                  title={`${items.length} conversation${items.length === 1 ? '' : 's'} in this workspace`}
                >
                  {items.length}
                </span>
              </button>
              {/* #1472: inline label editor — pencil on local, non-Default rows. */}
              {ws.path !== null && !ws.owner_id && ws.id !== -1 && (
                <button
                  className="rounded px-1 text-[10px] text-zinc-600 opacity-0 hover:text-zinc-200 group-hover:opacity-100 focus:opacity-100"
                  aria-label={`Rename workspace ${ws.label}`}
                  title="Rename this workspace (display label only)"
                  onClick={(e) => {
                    e.stopPropagation()
                    setEditingWsId(ws.id)
                    setEditingWsLabel(ws.label)
                  }}
                >
                  <PencilIcon />
                </button>
              )}
              {/* Agents dialogue (issue #41): on-hover silhouette on each
                  workspace — lists the workspace's agents + new agent. */}
              <button
                className="rounded px-1 text-[10px] text-zinc-600 opacity-0 hover:text-zinc-200 group-hover:opacity-100 focus:opacity-100"
                aria-label={`Agents for ${ws.label}`}
                title="Agents — scheduled recurring runs in this workspace"
                onClick={() => setAgentsDialog({ ws: ws.path, agentId: null })}
              >
                <PersonIcon />
              </button>
              {ws.path !== null && (
                <button
                  className="rounded px-1 text-[10px] text-zinc-600 opacity-0 hover:text-red-400 group-hover:opacity-100 focus:opacity-100"
                  aria-label={`Remove workspace ${ws.label}`}
                  title="Remove this workspace (its conversations move to Default)"
                  onClick={() => setRemoveWsTarget(ws)}
                >
                  ✕
                </button>
              )}
              {isActiveWs && (
                <span
                  aria-hidden="true"
                  className="h-1.5 w-1.5 shrink-0 rounded-full bg-blue-500"
                  title="Active workspace"
                />
              )}
            </div>
            {isExpanded ? (
              items.length > 0 ? (
                <>
                  {wsAgents.map((c) => renderRow(c, true))}
                  {visible.map((c) => renderRow(c, false))}
                  {hidden > 0 && (
                    <button
                      className="block w-full px-3 py-1 text-left text-[11px] text-zinc-600 hover:text-zinc-300"
                      onClick={() => setExtra((e) => ({ ...e, [key]: (e[key] ?? 0) + 5 }))}
                    >
                      Show more ({hidden} more)
                    </button>
                  )}
                </>
              ) : wsAgents.length > 0 ? (
                <>
                  {wsAgents.map((c) => renderRow(c, true))}
                  <p className="px-3 py-1 text-[10px] text-zinc-600">No conversations yet.</p>
                </>
              ) : (
                <p className="px-3 py-1 text-[10px] text-zinc-600">No conversations yet.</p>
              )
            ) : liveRows.length > 0 ? (
              // Issue #310: collapsed but something is live — surface those
              // chats under the header, exactly as they render expanded.
              liveRows.map((c) => renderRow(c, c.chat_type === 'agent'))
            ) : null}
          </div>
        )
      })}
      {convs.length === 0 && groups.length === 0 && (
        <p className="px-2 py-3 text-center text-[11px] text-zinc-600">No conversations yet.</p>
      )}

      {/* Remote devices at the bottom of the sidebar: only rendered when one
          is configured, so nothing reserves space otherwise. */}
      <DeviceGroups devices={devices} workspaces={workspaces} conversations={remoteConvs} onChange={refresh} onOpenConversation={openConversation} adding={addingDevice} setAdding={setAddingDevice} />

      {/* in-app dialogs (replace native confirm/prompt/alert) */}
      {agentsDialog && (
        <AgentsDialog
          wsPath={agentsDialog.ws}
          editAgentId={agentsDialog.agentId}
          onClose={() => {
            setAgentsDialog(null)
            // Renames sync the pinned chat's title server-side; re-pull so
            // the sidebar row shows it without a manual reload.
            refresh()
          }}
        />
      )}
      {notice && (
        <NoticeDialog
          title={notice.title}
          message={notice.message}
          onClose={() => setNotice(null)}
        />
      )}
      {sysTarget && (
        <PromptDialog
          title="System prompt override"
          label={`Applies to "${sysTarget.title}" only. Empty saves the default.`}
          initial=""
          placeholder="Leave empty to use the default system prompt…"
          onCancel={() => setSysTarget(null)}
          onOK={(value) => {
            updateConversation(sysTarget.id, { system_prompt_override: value || null }).catch(
              (e) => setNotice({ title: 'Save failed', message: String(e?.message ?? e) }),
            )
            setSysTarget(null)
          }}
        />
      )}
      {moveTarget && (
        <MoveChatDialog
          convId={moveTarget.id}
          chatTitle={moveTarget.title}
          currentWorkspace={moveTarget.workspace}
          onCancel={() => setMoveTarget(null)}
          onError={(title, message) => {
            setMoveTarget(null)
            setNotice({ title, message })
          }}
          onDone={(target) => {
            const movedId = moveTarget?.id
            setMoveTarget(null)
            // #460 (CodeRabbit): update the drain-workspace cache directly.
            // refresh()'s listConversations resolves later; a drain firing
            // in that window must see the NEW workspace, not the pre-move one.
            if (movedId !== undefined) convWorkspaceCache.set(String(movedId), target ?? '')
            // The core invariant, both ways: the open conversation's
            // workspace IS the active workspace. If the moved chat is the
            // one on screen, the panel adopts the destination so the very
            // next message (and any queued-drain autosend) streams there —
            // not just the row re-sorting under its new group.
            if (movedId !== undefined && movedId === conversationId) setWorkspace(target ?? '')
            refresh()
          }}
        />
      )}
      {deleteTarget && (
        <ConfirmDialog
          title="Delete conversation?"
          body={`"${deleteTarget.title}" and all its messages will be removed. This cannot be undone.${
            // #1415 (owner ruling): a silent agent loss was part of the bug -
            // an agent chat's confirm must NAME the pinned agent, because the
            // delete now removes the agent row with the conversation.
            agentByConv.get(deleteTarget.id)
              ? ` This chat is the pinned agent "${agentByConv.get(deleteTarget.id)!.name}" - deleting it deletes the agent too.`
              : ''
          }`}
          // #1460 review: on an agent chat, Delete stays disabled until the
          // pre-delete lookup succeeded AND the pinned agent is named -
          // a failed /api/agents read must not look like "no pinned agent".
          confirmDisabled={
            deleteTarget.isAgent &&
            (deleteAgentLookup !== 'ok' || !agentByConv.get(deleteTarget.id))
          }
          confirmHint={
            // #1460 review (CodeRabbit, minor): the gate covers BOTH
            // stuck states - a failed lookup AND a lookup that succeeded
            // but found no pinned agent (a stale row's chat_type, or an
            // agent removed since). Delete stays disabled, but the hint
            // must say why and offer the retry.
            deleteTarget.isAgent && (deleteAgentLookup !== 'ok' || !agentByConv.get(deleteTarget.id))
              ? deleteAgentLookup === 'loading'
                ? 'Checking the pinned agent - please wait a moment.'
                : deleteAgentLookup === 'failed'
                  ? 'Could not load the agent list. Close this dialog and retry once the connection is back.'
                  : 'No pinned agent is listed for this chat. Close this dialog and reopen it to re-check the agent list.'
              : undefined
          }
          onCancel={() => setDeleteTarget(null)}
          onConfirm={() => {
            deleteConversation(deleteTarget.id)
              .then(() => {
                // Drop the conversation's per-run state, if any survived.
                useAgent.setState((s) => {
                  const key = String(deleteTarget.id)
                  const statusByConv = { ...s.statusByConv }
                  delete statusByConv[key]
                  const abortByConv = { ...s.abortByConv }
                  abortByConv[key]?.abort()
                  delete abortByConv[key]
                  const errorByConv = { ...s.errorByConv }
                  delete errorByConv[key]
                  return { statusByConv, abortByConv, errorByConv }
                })
                if (deleteTarget.id === conversationId) {
                  newConversation()
                } else {
                  refresh()
                }
              })
              .catch((e) =>
                setNotice({ title: 'Delete failed', message: String(e?.message ?? e) }),
              )
            setDeleteTarget(null)
          }}
        />
      )}
      {removeWsTarget && (
        <ConfirmDialog
          title={`Remove workspace "${removeWsTarget.label}"?`}
          body={
            removeWsTarget.conversation_count > 0
              ? `${removeWsTarget.conversation_count} conversation${removeWsTarget.conversation_count === 1 ? '' : 's'} will move to Default. The folder on disk is not touched.`
              : 'The folder on disk is not touched.'
          }
          confirmLabel="Remove"
          onCancel={() => setRemoveWsTarget(null)}
          onConfirm={() => {
            deleteWorkspace(removeWsTarget.id, removeWsTarget.owner_id ?? undefined)
              .then(() => {
                // If the open conversation was relocated, follow it to Default.
                const moved =
                  conversationId !== null &&
                  !!convs.find(
                    (c) => c.id === conversationId && c.workspace === removeWsTarget.path,
                  )
                if (conversationId !== null) {
                  getMessages(conversationId)
                    .then((rows) => loadHistory(conversationId, rows))
                    .catch(() => {})
                }
                // Removing the selected workspace clears the selection: keeping
                // the stale path would re-persist it as last_workspace on the
                // next turn, and the backend re-seeds the deleted row from
                // that (issue #11).
                if (moved || workspace === removeWsTarget.path) setWorkspace('')
                refresh()
              })
              .catch((e) =>
                setNotice({ title: 'Remove failed', message: String(e?.message ?? e) }),
              )
            setRemoveWsTarget(null)
          }}
        />
      )}
    </div>
  )
}

/** One conversation row: title + relative timestamp, hover-revealed ⋯ menu
 *  with labeled actions (replaces the bare md↓/sys/✕ glyph strip). */
export function ConversationRow({
  conv,
  active,
  running,
  blocked,
  finished,
  stateWord,
  onAnswer,
  isAgent,
  onAgentSettings,
  onToggleEnable,
  agentEnabled,
  pendingFires,
  onRunOnce,
  onStopRun,
  stopping,
  menuOpen,
  setMenuOpen,
  onOpen,
  onExport,
  onSys,
  onDelete,
  onMove,
  onRename,
}: {
  conv: { id: number; title: string; updated_at: string }
  active: boolean
  /** A turn is streaming in this conversation right now (issue #10). */
  running: boolean
  /** The run is paused on the user: ask_user question, tool approval or plan
   *  approval (issue #25, grilling round 1: all three gates, orange beats
   *  the working dots since the run is frozen, not progressing). */
  blocked: boolean
  /** Finished-but-unacknowledged signal: 'ok' (green bar) | 'error' (red
   *  pill). Only set for background chats; cleared when the chat opens. */
  finished: 'ok' | 'error' | null
  /** #1375: the one derived state word under the title (waiting / running
   *  / errored; done and never-run chats carry none). Undefined when the
   *  caller does not derive it (test seams). */
  stateWord?: RowStateWord | null
  /** #1375: submit an inline ask_user answer from the row (the sidebar
   *  passes it only for answerable waiting rows). */
  onAnswer?: (text: string) => void
  /** A scheduled agent's pinned chat (issue #41) — silhouette badge. */
  isAgent?: boolean
  /** Open the agent settings dialogue (agent chats only). */
  onAgentSettings?: () => void
  /** Pause/resume the agent's schedule (agent chats only) — issue #81: same
   *  toggle the AgentsDialog row has, reachable without the full dialog. */
  onToggleEnable?: () => void
  /** Current enabled state, for the menu item's label (with onToggleEnable). */
  agentEnabled?: boolean
  /** #1382: pending fire-queue rows for this agent - the row shows the
   *  same one-word 'fire queued' marker the AgentsDialog row has. */
  pendingFires?: number
  /** #199: run the agent once, now — never touching the schedule. When the
   *  agent is enabled this is the dialog-identical "run now"; when paused it
   *  is a one-shot fire and the agent stays paused. */
  onRunOnce?: () => void
  /** #199: stop — cancels the in-flight run while it lasts; on an idle agent
   *  it disables (pauses) the schedule. */
  onStopRun?: () => void
  /** The user just clicked stop: dim the "working" signals until the
   *  backend settles, so the click visibly registered. */
  stopping?: boolean
  menuOpen: boolean
  setMenuOpen: (open: boolean) => void
  onOpen: () => void
  onExport: () => void
  onSys: () => void
  onDelete: () => void
  /** Offered for normal chats only: a scheduled agent's pinned chat is
   *  welded to the agent's workspace row, so it is not movable. */
  onMove?: () => void
  /** #1466: offered for normal chats only - start the inline title edit (the
   *  … menu's "Rename" item); the argument is the committed new name. */
  onRename?: (title: string) => void
}) {
  const liveTitle = useAgent((s) => s.titleByConv[String(conv.id)])
  // Issue #127: the open menu must close on any pointerdown outside it (the
  // toggle button keeps its own toggle behavior, so it is exempt). Document-
  // level listener, added only while open, cleaned up on close/unmount.
  const menuRef = useRef<HTMLDivElement>(null)
  const toggleRef = useRef<HTMLButtonElement>(null)
  // #1466: inline title edit (the deliberate inline pattern for the sidebar -
  // every other sidebar edit goes through a dialog). The input is
  // uncontrolled: editing starts from the displayed title, and only the
  // committed value leaves (Enter/blur commit, Esc cancels).
  // #1466 review: the title the row DISPLAYED when the edit STARTED, held in
  // a ref so it never recomputes. The uncontrolled input seeds its
  // defaultValue from this snapshot and commitRename's unchanged-check reads
  // the same ref, so a live title update re-rendering the row mid-edit cannot
  // turn an untouched blur into an unintended rename that restores the older
  // title (a render-time snapshot would move under the edit).
  const titleAtEditStartRef = useRef(stripProviderMarkup(liveTitle ?? conv.title) || 'New chat')
  const [renaming, setRenaming] = useState(false)
  useEffect(() => {
    if (!menuOpen) return
    const onPointerDown = (e: PointerEvent) => {
      const target = e.target as Node | null
      if (!target) return
      if (menuRef.current?.contains(target)) return
      if (toggleRef.current?.contains(target)) return
      setMenuOpen(false)
    }
    document.addEventListener('pointerdown', onPointerDown)
    return () => document.removeEventListener('pointerdown', onPointerDown)
  }, [menuOpen, setMenuOpen])

  // #1466: commit the inline rename. Empty/unchanged input is a cancel (the
  // old title stays - no silent empty string). The parent (Sidebar) owns the
  // optimistic row update + the API write; this only ends the edit and
  // forwards a real new name.
  const commitRename = (raw: string) => {
    const value = raw.trim()
    setRenaming(false)
    if (!value || value === titleAtEditStartRef.current) return
    onRename?.(value)
  }

  return (
    <div className="lg-row group relative flex items-center">
      <button
        className={`flex min-w-0 flex-1 flex-col rounded px-2 py-1.5 text-left text-xs group-focus-within:bg-zinc-800/60 ${
          active ? 'bg-zinc-800 text-zinc-100' : 'text-zinc-300 hover:bg-zinc-800/60'
        }`}
        onClick={onOpen}
        title={liveTitle ?? conv.title}
        aria-label={liveTitle ?? conv.title}
      >
        {/* #1375 line 1: the status slot, markers, title and time, exactly
            as before (the flex container became a column so the reason can
            sit under the name without moving the status slot). */}
        <div className="flex w-full min-w-0 items-center">
        {/* Issue #25: one status slot left of the title, same footprint for
            every state so the row never shifts. Precedence: needs-you (orange,
            pulsing) > finished (green bar / red pill) > working dots. */}
        {blocked ? (
          <span
            aria-hidden="true"
            className="run-bar run-bar-orange mr-1.5 shrink-0"
            title="Waiting for you — a question or approval is pausing this run"
          />
        ) : finished === 'error' ? (
          <span aria-hidden="true" className="run-bar run-bar-red mr-1.5 shrink-0" title="Run failed" />
        ) : finished === 'ok' ? (
          <span aria-hidden="true" className="run-bar run-bar-green mr-1.5 shrink-0" title="Run finished" />
        ) : running ? (
          <span
            aria-hidden="true"
            className={`run-dots mr-1.5 shrink-0 transition-opacity ${stopping ? 'stopping' : ''}`}
            title={stopping ? 'Stopping…' : 'Working…'}
          >
            <i />
            <i />
            <i />
          </span>
        ) : null}
        {/* Issue #255: the title still carries provider-injected `<system_*>`
            control text (the low-context warning captured by the title
            slice before the sanitize fix). Amber triangle in the #25 status
            slot, color-matched to the run-dots; the provider text itself
            stays out of the sidebar — the tooltip carries it plus the
            actionable /handoff suggestion. */}
        {hasProviderMarkup(liveTitle ?? conv.title) && (
          <span
            aria-hidden="true"
            className="mr-1.5 shrink-0 text-amber-400"
            title="Provider signalled low context. Run /handoff to write a handoff file, then start a new chat."
          >
            ⚠
          </span>
        )}
        {isAgent && (
          <span
            aria-hidden="true"
            className={`mr-1.5 shrink-0 ${active ? 'text-blue-200' : 'text-zinc-500'} ${agentEnabled === false ? 'opacity-50' : ''}`}
            title={
              agentEnabled === false
                ? 'Paused — the schedule is off; use ▶ to resume or ⚡ to run once'
                : 'Scheduled agent — runs on a repeating schedule'
            }
          >
            <PersonIcon />
          </span>
        )}
        {renaming ? (
          // #1466: the title slot becomes an inline input. autoFocus + the
          // row button's onClick stopPropagation keep the edit self-contained:
          // clicks/keys inside the input never reach the row's open handler.
          <input
            autoFocus
            defaultValue={titleAtEditStartRef.current}
            maxLength={120}
            aria-label="Rename conversation"
            className="min-w-0 flex-1 rounded border border-zinc-600 bg-zinc-900 px-1 text-xs text-zinc-100 outline-none focus:border-zinc-500"
            onClick={(e) => e.stopPropagation()}
            onPointerDown={(e) => e.stopPropagation()}
            onKeyDown={(e) => {
              // #1466 review: an IME confirmation can arrive as Enter while
              // composition is still active - committing then would eat the
              // user's in-flight characters. isComposing Enter is ignored;
              // the composition end follows with its own (non-Enter) events.
              if (e.nativeEvent.isComposing) return
              if (e.key === 'Enter') {
                e.preventDefault()
                commitRename((e.currentTarget as HTMLInputElement).value)
              } else if (e.key === 'Escape') {
                e.preventDefault()
                setRenaming(false)
              }
            }}
            onBlur={(e) => commitRename(e.currentTarget.value)}
          />
        ) : (
        <span
          className={`min-w-0 flex-1 truncate ${isAgent && agentEnabled === false ? 'italic text-zinc-500' : ''}`}
        >
          {/* #255: provider `<system_*>` control text never occupies the
              title slot — the triangle's tooltip carries it instead. */}
          {stripProviderMarkup(liveTitle ?? conv.title) || 'New chat'}
          {isAgent && agentEnabled === false && (
            <span className="ml-1.5 rounded bg-zinc-800 px-1 py-px font-mono text-[9px] not-italic text-zinc-400">
              paused
            </span>
          )}
          {/* #1382: the pending-fire marker - one word, same as the
              AgentsDialog row; a queued fire stays visible with the
              dialog closed. */}
          {isAgent && (pendingFires ?? 0) > 0 && (
            <span
              className="ml-1.5 text-amber-400"
              title="A fire is waiting for this agent to go idle"
            >
              &#183; fire queued
            </span>
          )}
        </span>
        )}
        <span
          className={`ml-1.5 shrink-0 font-mono text-[9px] ${active ? 'text-blue-200' : 'text-zinc-600'}`}
        >
          {relTime(conv.updated_at)}
        </span>
        </div>
        {/* #1375 line 2: the derived state word + its reason. Waiting and
            errored rows carry the trimmed existing text; running rows show
            the last activity label dimmed; done and never-run rows are
            quiet - no word, no noise. */}
        {stateWord && stateWord.kind !== 'done' && stateWord.kind !== 'never' && (
          <div
            className="mt-0.5 flex w-full min-w-0 items-center gap-1"
            data-testid={`row-state-${stateWord.kind}`}
          >
            <span
              className={`shrink-0 font-mono text-[9px] uppercase tracking-wide ${
                stateWord.kind === 'waiting'
                  ? 'text-orange-300'
                  : stateWord.kind === 'errored'
                    ? 'text-red-300'
                    : 'text-zinc-500'
              }`}
            >
              {stateWord.kind}:
            </span>
            {stateWord.reason && (
              <span
                className={`min-w-0 flex-1 truncate text-[10px] ${stateWord.kind === 'running' ? 'text-zinc-500' : 'text-zinc-400'}`}
                title={stateWord.reason}
              >
                {stateWord.reason}
              </span>
            )}
          </div>
        )}
      </button>
      {/* #1375: the inline answer box sits UNDER the row button (an input
          inside a button is invalid HTML). Only an answerable ask_user
          waiting row gets it; the submit rides the card's own endpoint. */}
      {stateWord?.kind === 'waiting' && stateWord.answerable && onAnswer && (
        <RowInlineAnswer
          // #1375 review round 1: keyed by the question identity - tape
          // recovery can swap one pending question for another without
          // an intervening clear, and the key remounts the box so its
          // draft never rides into the new question.
          key={stateWord.callId}
          convId={conv.id}
          pending={{
            callId: stateWord.callId ?? '',
            question: stateWord.reason,
            options: [],
            convKey: String(conv.id),
          }}
        />
      )}
      <div className={`absolute right-1 flex items-center gap-1 ${menuOpen || (onRunOnce && running) ? '' : 'opacity-0 group-hover:opacity-100 group-focus-within:opacity-100'}`}>
        {onRunOnce && (
          <button
            className={`flex h-[18px] w-[18px] items-center justify-center rounded transition-opacity ${
              stopping || running ? 'text-zinc-600 opacity-30' : 'text-zinc-600 hover:text-zinc-300'
            }`}
            aria-label="Run once now"
            title={
              agentEnabled === false
                ? 'Run once now — the paused schedule is unchanged'
                : 'Run now — the schedule advances from this fire'
            }
            disabled={running || stopping}
            onClick={(e) => {
              e.stopPropagation()
              onRunOnce()
            }}
          >
            <BoltIcon />
          </button>
        )}
        {onToggleEnable && !running && agentEnabled === false && (
          <button
            className="flex h-[18px] w-[18px] items-center justify-center rounded text-zinc-600 hover:text-zinc-300"
            aria-label="Resume schedule"
            title="Resume — the schedule continues from its saved slot (rolled forward if stale); nothing fires now"
            onClick={(e) => {
              e.stopPropagation()
              onToggleEnable()
            }}
          >
            <PlayIcon />
          </button>
        )}
        {onStopRun && (
          <button
            className={`flex h-[18px] w-[18px] items-center justify-center rounded transition-opacity ${
              stopping ? 'opacity-30' : running ? 'text-zinc-300 hover:text-zinc-100' : 'text-zinc-600 hover:text-zinc-300'
            }`}
            aria-label="Stop run and pause schedule"
            title={running ? 'Stop this run and pause the schedule' : 'Pause the schedule'}
            onClick={(e) => {
              e.stopPropagation()
              onStopRun()
            }}
          >
            <StopIcon />
          </button>
        )}
        <button
          ref={toggleRef}
          className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-300 hover:bg-zinc-800"
          aria-label="Conversation actions"
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          onClick={() => setMenuOpen(!menuOpen)}
        >
          ⋯
        </button>
        {menuOpen && (
          <div
            ref={menuRef}
            role="menu"
            aria-label="Conversation actions"
            className="absolute right-0 top-6 z-20 w-44 rounded border border-zinc-600/80 bg-zinc-800 py-1 shadow-xl"
          >
            <button
              className="block w-full px-3 py-1.5 text-left text-xs text-zinc-300 hover:bg-zinc-700"
              onClick={() => {
                setMenuOpen(false)
                onExport()
              }}
            >
              Export as Markdown
            </button>
            <button
              className="block w-full px-3 py-1.5 text-left text-xs text-zinc-300 hover:bg-zinc-700"
              onClick={() => {
                setMenuOpen(false)
                onSys()
              }}
            >
              System prompt override
            </button>
            {onMove && (
              <button
                className="block w-full px-3 py-1.5 text-left text-xs text-zinc-300 hover:bg-zinc-700"
                onClick={() => {
                  setMenuOpen(false)
                  onMove()
                }}
              >
                Move to workspace…
              </button>
            )}
            {onRename && (
              <button
                className="block w-full px-3 py-1.5 text-left text-xs text-zinc-300 hover:bg-zinc-700"
                onClick={() => {
                  setMenuOpen(false)
                  // Snapshot the DISPLAYED title at edit start (the ref is
                  // otherwise frozen from mount); this is the value the
                  // unchanged-check compares against for the whole edit.
                  titleAtEditStartRef.current = stripProviderMarkup(liveTitle ?? conv.title) || 'New chat'
                  setRenaming(true)
                }}
              >
                Rename
              </button>
            )}
            {onAgentSettings && (
              <button
                className="block w-full px-3 py-1.5 text-left text-xs text-zinc-300 hover:bg-zinc-700"
                onClick={() => {
                  setMenuOpen(false)
                  onAgentSettings()
                }}
              >
                Agent settings…
              </button>
            )}
            {onToggleEnable && (
              <button
                className="block w-full px-3 py-1.5 text-left text-xs text-zinc-300 hover:bg-zinc-700"
                onClick={() => {
                  setMenuOpen(false)
                  onToggleEnable()
                }}
              >
                {agentEnabled === false ? 'Resume agent' : 'Pause agent'}
              </button>
            )}
            <button
              className="block w-full px-3 py-1.5 text-left text-xs text-red-400 hover:bg-zinc-700"
              onClick={() => {
                setMenuOpen(false)
                onDelete()
              }}
            >
              Delete conversation
            </button>
          </div>
        )}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------- update chip (#16)

/** Sidebar "update available" chip: check-for-update runs inside the hook
 *  (on mount + every 5 min (#36), silent on failure). Clicking downloads the
 *  installer via Rust, then hands off to the shim and closes the app —
 *  the chip's last visible state is "installing…". */
function UpdateChip() {
  const { update, phase, progress, error, install } = useUpdateCheck()
  if (phase === 'idle' || !update) return null
  const pct = Math.round(progress * 100)
  const label =
    phase === 'ready'
      ? `⬆ update to v${update.version}`
      : phase === 'downloading'
        ? `downloading ${pct}%`
        : phase === 'installing'
          ? 'installing… YAAH will close'
          : 'update failed — click to retry'
  return (
    <button
      className="mb-2 w-full overflow-hidden rounded   bg-zinc-800/60 px-2 py-1 text-left font-mono text-[10px] text-zinc-300 hover:border-zinc-500 disabled:opacity-60"
      onClick={() => install()}
      disabled={phase === 'downloading' || phase === 'installing'}
      title={phase === 'error' && error ? `Update failed: ${error}` : `Install YAAH v${update.version} (github.com/elboaf/YAAH/releases/latest)`}
    >
      <span className="block truncate">{label}</span>
      {phase === 'downloading' && (
        <span className="mt-0.5 block h-0.5 w-full rounded bg-zinc-700">
          <span className="block h-0.5 rounded bg-amber-500" style={{ width: `${pct}%` }} />
        </span>
      )}
    </button>
  )
}

/** #51/#76 — shared select-option groups for every model picker. */
export function ModelOptions({
  byProvider,
  value,
}: {
  byProvider: Record<string, ProviderModels>
  value: string
}) {
  const [, modelId] = value.split('::')
  return (
    <>
      {Object.entries(byProvider).map(([name, pm]) => (
        <optgroup key={name} label={pm.error ? `${name} (${pm.error})` : name}>
          {pm.models.map((m) => (
            <option key={`${name}::${m}`} value={`${name}::${m}`}>
              {m}
            </option>
          ))}
        </optgroup>
      ))}
      {/* value isn't in any group (provider down / removed): keep it visible+selectable.
          #1264 review: the guard matches the COMPLETE provider::model pair - a stored
          'old::shared' pin must stay offered even when another provider lists 'shared',
          or the selector shows Auto while save still sends the old pin. */}
      {value !== '' &&
        !Object.entries(byProvider).some(([name, pm]) => pm.models.includes(modelId) && `${name}::${modelId}` === value) && (
          <option value={value}>{modelId}</option>
        )}
      {Object.keys(byProvider).length === 0 && (
        <option value={value}>No provider configured — open Settings</option>
      )}
    </>
  )
}

/** #51 — hook: the provider-grouped model list shared by both pickers.

  activeProvider: the configured active provider from config.json, or ''
  when none is configured. null = the backend hasn't answered yet (restart,
  unreachable) — "no provider configured" banners must NOT render on null,
  or a configured-but-slow local server (llama.cpp) would be told it has no
  provider (#51 regression: the banner keyed off the /models probe instead
  of the config). */
// #685: module-level "last model-list probe" clock shared by every mounted
// useModelList() consumer. Hover/focus/open on the rail selects refreshes
// only when the list is older than MODEL_LIST_TTL_MS — across ALL surfaces,
// not per component — so a hover right after closing Settings re-probes
// nothing. Explicit triggers (mount, providers-changed, Settings close)
// call refresh() directly and bypass the clock.
const MODEL_LIST_TTL_MS = 60_000
let modelListProbedAt = 0
// One request generation shared by EVERY hook instance: the old per-instance
// latestRefresh ref ordered responses only within one component, so a slow
// sidebar probe could still broadcast over a newer rail probe through the
// model-list-changed channel. Only the globally-newest request may apply.
let modelListProbeGen = 0
/** True when the shared model-list clock is older than the hover TTL. */
export function modelListStale(): boolean {
  return Date.now() - modelListProbedAt >= MODEL_LIST_TTL_MS
}

/** #51 — hook: the provider-grouped model list shared by every picker.

  activeProvider: the configured active provider from config.json, or ''
  when none is configured. null = the backend hasn't answered yet (restart,
  unreachable) — "no provider configured" banners must NOT render on null,
  or a configured-but-slow local server (llama.cpp) would be told it has no
  provider (#51 regression: the banner keyed off the /models probe instead
  of the config). */
export function useModelList() {
  const [byProvider, setByProvider] = useState<Record<string, ProviderModels>>({})
  const [activeProvider, setActiveProvider] = useState<string | null>(null)
  const refresh = useCallback(() => {
    const requestId = ++modelListProbeGen
    listAvailableModels()
      .then((r) => {
        // Reject any but the globally-newest request: an older response
        // (from any instance) must not clobber a newer list or broadcast it.
        if (requestId !== modelListProbeGen) return
        // Review (#685): freshness is stamped only AFTER a successful
        // response — a failed probe must stay retryable on the next
        // hover/focus/open, not lock the picker out for 60s (there is no
        // manual refresh button anymore).
        modelListProbedAt = Date.now()
        setByProvider(r.providers)
        setActiveProvider(r.active_provider)
        // #685: a probe landed — broadcast the payload so every OTHER
        // mounted consumer adopts the fresh list without probing again.
        // Silent by design: this is the always-refresh-on-hover path.
        window.dispatchEvent(
          new CustomEvent('model-list-changed', {
            detail: { providers: r.providers, active_provider: r.active_provider },
          }),
        )
      })
      .catch(() => {})
  }, [])
  // Adopt a fresh list probed by a sibling consumer (one shared payload,
  // no second network call).
  useEffect(() => {
    const onProbe = (e: Event) => {
      const detail = (
        e as CustomEvent<{ providers: Record<string, ProviderModels>; active_provider: string }>
      ).detail
      if (!detail) return
      setByProvider(detail.providers)
      setActiveProvider(detail.active_provider)
    }
    window.addEventListener('model-list-changed', onProbe)
    return () => window.removeEventListener('model-list-changed', onProbe)
  }, [])
  useEffect(() => {
    refresh()
  }, [refresh])
  // Issue #109: a Settings → Providers save changes credentials; every
  // mounted consumer must re-probe, or its "provider down" optgroups stay
  // stale after the key is fixed.
  useEffect(() => {
    const onProvidersChanged = () => refresh()
    window.addEventListener('providers-changed', onProvidersChanged)
    return () => window.removeEventListener('providers-changed', onProvidersChanged)
  }, [refresh])
  return { byProvider, activeProvider, refresh }
}

/** #76/#1027 — render the resolved thought levels for the selected model.
 *
 *  Known levels (server caps or the curated table) render plain; Blind
 *  levels (the ladder — neither source knows this model) get a "?" marker
 *  and stay pickable: a grey pick is a directive, not a guarantee. Off is
 *  a level; Default ("") is the absence of one and is never in a list. */
export function EffortOptions({ resolved }: { resolved: ResolvedThoughtLevels }) {
  return (
    <>
      <option value="">Default</option>
      {resolved.levels.map((effort) => (
        <option key={effort} value={effort}>
          {effort === 'off' ? 'Off' : effort.charAt(0).toUpperCase() + effort.slice(1)}
          {resolved.tier === 'blind' ? ' ?' : ''}
        </option>
      ))}
    </>
  )
}

/** #1027 (ADR 0029): resolve the thought levels for a scoped model —
 *  server caps > curated table > blind ladder. Shared by the composer
 *  rail and the scheduled-agent editor so both offer the same list.
 *
 *  `catalogReady` false (the probe has not answered, or a provider is
 *  down) means NO source has spoken yet — the resolution is empty so a
 *  stored pick is never falsely judged unconfirmed and reset on a cold
 *  mount. */
export function resolveModelThoughtLevels(
  byProvider: Record<string, ProviderModels>,
  model: string,
  catalogReady = true,
  /** #1032 review (round 3): the provider a BARE scope runs on — a bare
   *  id routes at the active provider at run time, so bare ids resolve
   *  against THAT provider's entry only. Without it (a call site that has
   *  no provider in hand) a bare id searches every provider — but two
   *  providers listing the same id with different levels would then show
   *  the wrong provider's metadata, so pass the scope's provider whenever
   *  one is known. */
  scopeProvider?: string | null,
): ResolvedThoughtLevels {
  const parsed = parseModelScope(model)
  if (!catalogReady) return { levels: [], tier: 'blind' }
  const candidates = parsed.provider
    ? [parsed.provider]
    : scopeProvider
      ? [scopeProvider]
      : Object.keys(byProvider)
  const sources: ThoughtLevelSource[] = []
  for (const provider of candidates) {
    const info = byProvider[provider]?.model_info?.find((entry) => entry.id === parsed.model)
    if (info) sources.push(info)
  }
  // The curated table keys off the model id alone; pass it even when the
  // catalog holds no entry for the model (llama.cpp catalogs are bare).
  return resolveThoughtLevels(sources.length > 0 ? sources : [{ id: parsed.model, reasoning_efforts: [], supports_reasoning: false }])
}

export const EFFORT_HINT = 'Levels the server or the build confirms render plain; "?" rungs are not advertised by this model — sent as a directive, not a guarantee.'

/** #1027: the levels a source CONFIRMS for a model — server caps or the
 *  curated table, never the blind ladder. A blind rung is offered to
 *  nobody in particular, so a pick resting only on the ladder is
 *  unconfirmed and resets on a model switch (the issue's acceptance
 *  criterion: "switching to a model that does not confirm the picked
 *  level resets it"). Empty when the catalog is not ready. */
export function confirmedLevelsFor(
  byProvider: Record<string, ProviderModels>,
  model: string,
  scopeProvider?: string | null,
): string[] {
  const resolved = resolveModelThoughtLevels(byProvider, model, true, scopeProvider)
  return resolved.tier === 'blind' ? [] : resolved.levels
}

/** #383: where this chat's spawn_agent delegations (sub-agents) run. */
export const SUBAGENT_AUTO_LABEL = 'sub-agent: auto'
export const SUBAGENT_SCOPE_HINT =
  'Model for sub-agents this chat spawns. Auto = the Settings sub-agent scope, or this chat\'s own model when none is set.'

/** #685 lockstep: the composer rail is the only model picker in the app.
 *  A pick in a normal chat or a fresh draft writes the chat's scope AND the
 *  global default (active provider + remembered model / default effort in
 *  config.json) — what new chats start on. Agent chats are the exception:
 *  their picks write through to the owning agent only. */
export const DEFAULT_LOCKSTEP_HINT = ' Also sets the default for new chats.'


export function Sidebar() {
  // #1107: per-field selectors - actions are stable identities, only
  // workspace/conversation switches re-render the sidebar.
  const newConversation = useAgent((s) => s.newConversation)
  const workspace = useAgent((s) => s.workspace)
  const setWorkspace = useAgent((s) => s.setWorkspace)
  const refreshGlobals = useAgent((s) => s.refreshGlobals)
  const setConversationId = useAgent((s) => s.setConversationId)
  const loadHistory = useAgent((s) => s.loadHistory)
  const [addMenuOpen, setAddMenuOpen] = useState(false)
  const [addingDevice, setAddingDevice] = useState(false)
  const [notice, setNotice] = useState<{ title: string; message: string } | null>(null)

  // The workspace is remembered across restarts: the store seeds itself from
  // localStorage, and config.json is the durable fallback for a fresh install,
  // cleared storage, or a first run on a new machine. A remote-namespaced
  // last workspace is meaningless locally — the store already rejects it.
  useEffect(() => {
    if (workspace && workspace !== '.') return
    getConfig()
      .then((c) => {
        if (c.last_workspace && !parseNsWorkspace(c.last_workspace)) setWorkspace(c.last_workspace)
      })
      .catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Registry and device flows are owned by ConversationList/DeviceGroups;
  // the sidebar footer only manages the workspace strip. Model and effort
  // defaults moved into the composer (#685): the rail's picks ARE the
  // default now, so the strip has no pickers of its own.

  useEffect(() => {
    // #51: keep globalModel/globalEffort fresh — the rail's lockstep picks
    // write the default, and fresh drafts seed from it.
    refreshGlobals()
  }, [refreshGlobals])

  /** Open a workspace from the list: its most recent conversation, or a
   *  fresh chat when it has none (Q2: the list is the conversation switcher). */
  const browseWorkspace = async () => {
    // Native folder picker when running inside Tauri (Q28)
    try {
      const { invoke } = await import('@tauri-apps/api/core')
      const picked = await invoke<string | null>('pick_workspace')
      if (picked) {
        await addWorkspace(picked).catch(() => null)
        setWorkspace(picked)
        newConversation()
      }
    } catch {
      setNotice({
        title: 'Add workspace unavailable',
        message: 'Folder picking needs the desktop app. Run YAAH via its installer to add workspaces.',
      })
    }
  }

  // #676: open a conversation from a search result (existing flow: switch to
  // the conversation, load its history, remember the workspace).
  // The search result doesn't carry workspace info — resolve it from the
  // conversation row and switch workspaces if needed (search is global).
  const openSearchResult = (convId: number) => {
    let foldMeta: { watermark?: number | null; summary?: string | null } | undefined
    getConversation(convId)
      .then((conv) => {
        setWorkspace(conv.workspace ?? '')
        setConversationId(convId)
        // #1217: carry the durable fold metadata for the marker rebuild
        // (same shape as openConversation; absent when the row is old).
        foldMeta = { watermark: conv.compaction_watermark, summary: conv.compaction_summary }
        return getMessagePage(convId, TRANSCRIPT_PAGE)
      })
      .then((rows) => loadHistory(convId, rows, { compaction: foldMeta ?? undefined, windowed: true }))
      .catch((e) =>
        setNotice({
          title: 'Failed to open conversation',
          message: String((e as { message?: string }).message ?? e),
        }),
      )
  }

  return (
    <>
      <aside className="lg-sidebar flex w-64 min-w-[220px] flex-col bg-zinc-900 p-2 text-sm border-r border-zinc-700">
        {/* #988 phone usability (minimal pass): on a small screen the rail
            overlays as a drawer instead of crushing the chat column. The
            button renders only under that breakpoint; the sidebar itself
            becomes fixed-overlay below lg, static beside the chat above. */}
        <button
          type="button"
          aria-label="Close navigation"
          onClick={() => window.dispatchEvent(new CustomEvent('yaah-sidebar-close'))}
          className="mb-1 hidden w-max rounded px-2 py-1 text-left text-xs text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200 max-lg:block"
        >
          &larr; close
        </button>
        {/* #1462: the board ticker - 2-line block above the search box;
            clicking it opens the board view (App owns the swap). */}
        <BoardTicker workspace={workspace ?? ''} />
        <SidebarSearch onOpenConversation={openSearchResult} />
        <ConversationList addingDevice={addingDevice} setAddingDevice={setAddingDevice} />
        <UpdateChip />
        {/* Compact defaults: existing chats retain their own selections. */}
        <div className="relative mt-auto pt-2">
          {/* No overflow-hidden here: it would clip the add-workspace menu,
              which opens upward out of the strip. Rows keep their own radii. */}
          <div className="sw-strip">
            <button
              className="sw-strip-row sw-strip-primary"
              onClick={() => {
                newConversation()

              }}
            >
              <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M8 3.2v9.6" />
                <path d="M3.2 8h9.6" />
              </svg>
              <span className="sw-strip-label">New chat</span>
            </button>
            <div className="sw-strip-rowwrap">
              <button
                className="sw-strip-row"
                aria-label="Add workspace"
                aria-haspopup="menu"
                aria-expanded={addMenuOpen}
                title="Add workspace…"
                onClick={() => setAddMenuOpen(!addMenuOpen)}
              >
                <FolderPlusIcon />
                <span className="sw-strip-label">Add workspace</span>
              </button>
              {addMenuOpen && (
                <>
                  <div className="fixed inset-0 z-30" onClick={() => setAddMenuOpen(false)} />
                  <div
                    className="absolute bottom-8 left-0 z-40 w-44 rounded bg-zinc-900 py-1 shadow-xl"
                    role="menu"
                    aria-label="Add workspace"
                  >
                    <button
                      className="block w-full px-3 py-1.5 text-left text-xs text-zinc-300 hover:bg-zinc-800"
                      role="menuitem"
                      onClick={() => {
                        setAddMenuOpen(false)
                        void browseWorkspace()
                      }}
                    >
                      Local folder…
                    </button>
                    <button
                      className="block w-full px-3 py-1.5 text-left text-xs text-zinc-300 hover:bg-zinc-800"
                      role="menuitem"
                      onClick={() => {
                        setAddMenuOpen(false)
                        setAddingDevice(true)
                      }}
                    >
                      Remote device…
                    </button>
                  </div>
                </>
              )}
            </div>
            <button
              className="sw-strip-row"
              aria-label="Settings"
              title="Settings"
              // #896: App owns the Settings page swap and listens for this
              // event — the local setShowSettings here was dead state
              // (App's own flag never turned on), so the page never opened.
              onClick={() => window.dispatchEvent(new CustomEvent('settings-opened'))}
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <circle cx="12" cy="12" r="3" />
                <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z" />
              </svg>
              <span className="sw-strip-label">Settings</span>
            </button>
          </div>
        </div>
      </aside>
      {notice && (
        <NoticeDialog
          title={notice.title}
          message={notice.message}
          onClose={() => setNotice(null)}
        />
      )}
    </>
  )
}

// ---------------------------------------------------------------- settings (Q4/Q10/Q31/Q35/Q41)

function PersonIcon({ className = '' }: { className?: string }) {
  return (
    <svg
      className={className}
      width="11"
      height="11"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      aria-hidden="true"
    >
      <circle cx="8" cy="4.5" r="2.8" />
      <path d="M2.5 14.5c0-3 2.5-5.2 5.5-5.2s5.5 2.2 5.5 5.2" />
    </svg>
  )
}

/** #1472: pencil glyph for the workspace rename affordance, drawn to match
 *  PersonIcon's stroke weight. */
function PencilIcon() {
  return (
    <svg
      width="11"
      height="11"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M11.5 1.5l3 3-9 9H2.5v-3l9-9z" />
      <path d="M9.5 3.5l3 3" />
    </svg>
  )
}

/** Add-workspace glyph for the sidebar's New chat row: folder with a plus,
 * drawn to match PersonIcon's stroke weight. */
function FolderPlusIcon() {
  return (
    <svg
      width="14"
      height="14"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M1.5 4.5a1.5 1.5 0 0 1 1.5-1.5h3l1.5 2h6a1.5 1.5 0 0 1 1.5 1.5v6a1.5 1.5 0 0 1-1.5 1.5H3a1.5 1.5 0 0 1-1.5-1.5z" />
      <path d="M8 6.8v4.4M5.8 9h4.4" />
    </svg>
  )
}

/** Run-now / stop glyphs for the agent row toggle: drawn, not unicode, so
 *  weight matches the row's icon voice at 8px. */
function PlayIcon() {
  return (
    <svg width="8" height="8" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true">
      <path d="M1.5 0.8 L7 4 L1.5 7.2 Z" />
    </svg>
  )
}

function StopIcon() {
  return (
    <svg width="7" height="7" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true">
      <rect x="0.8" y="0.8" width="6.4" height="6.4" rx="1" />
    </svg>
  )
}

/** #199: one-shot fire — a lightning bolt, deliberately unlike play (which
 *  now means only "resume the schedule"). */
function BoltIcon() {
  return (
    <svg width="8" height="11" viewBox="0 0 8 11" fill="currentColor" aria-hidden="true">
      <path d="M4.6 0.5 L0.8 6.2 H3.2 L2.6 10.5 L7.2 4.4 H4.4 Z" />
    </svg>
  )
}

export const agentInputCls =
  'rounded   bg-zinc-800 px-2 py-1 font-mono text-xs text-zinc-100 focus:border-zinc-500 focus:outline-none'

/** One standing instruction row: inline edit + delete (issue #41: the list
 *  is editable and individually deletable). */
function InstructionRow({ agentId, ins }: { agentId: string; ins: AgentInstruction }) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(ins.content)
  const [busy, setBusy] = useState(false)

  const save = async () => {
    setBusy(true)
    try {
      await updateAgentInstruction(agentId, ins.id, draft.trim())
      setEditing(false)
    } finally {
      setBusy(false)
    }
  }

  if (editing) {
    return (
      <li className="flex items-center gap-1.5">
        <input
          className={`min-w-0 flex-1 ${agentInputCls}`}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') void save()
            if (e.key === 'Escape') setEditing(false)
          }}
          autoFocus
        />
        <button
          className="shrink-0 rounded   px-1.5 py-0.5 text-[10px] text-zinc-300 hover:bg-zinc-800"
          disabled={busy}
          onClick={() => void save()}
        >
          save
        </button>
        <button
          className="shrink-0 rounded   px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
          onClick={() => {
            setDraft(ins.content)
            setEditing(false)
          }}
        >
          cancel
        </button>
      </li>
    )
  }
  return (
    <li className="flex items-start gap-1.5">
      <span className="min-w-0 flex-1 break-words text-[11px] text-zinc-300">{ins.content}</span>
      <button
        className="shrink-0 rounded   px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
        onClick={() => setEditing(true)}
      >
        edit
      </button>
      <button
        className="shrink-0 rounded   px-1.5 py-0.5 text-[10px] text-red-400 hover:bg-zinc-800"
        onClick={() => void deleteAgentInstruction(agentId, ins.id)}
      >
        ✕
      </button>
    </li>
  )
}

/** Standing instructions block: shown for a saved agent. */
// #1359: the sentinel section of the agent editor - a list of zero-token
// watch scripts. The trust pin is the save itself: the owner types and
// approves the exact script text in the form (the issue's approval ruling);
// editing the script requires a re-save, which re-arms a paused sentinel
// and resets its error count.
function SentinelsEditor({ agent }: { agent: ScheduledAgent }) {
  const refreshAgents = useAgent((s) => s.refreshAgents)
  const [rows, setRows] = useState<AgentSentinel[]>(agent?.sentinels ?? [])
  // #1359 review: a store refresh (the scheduler pausing a sentinel
  // mid-edit, another window's CRUD) updates the agent prop - keep the
  // displayed rows in step WITHOUT touching the separate edit draft.
  useEffect(() => {
    if (agent?.sentinels) setRows(agent.sentinels)
  }, [agent?.sentinels])
  const [draft, setDraft] = useState<AgentSentinelBody | null>(null)
  const [editId, setEditId] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const emptyDraft = (): AgentSentinelBody => ({
    name: '',
    schedule_type: 'interval',
    schedule_spec: { minutes: 60 },
    script: '',
    timeout_seconds: 60,
    state: 'armed',
    dampening: false,
  })

  const saveDraft = async () => {
    if (!draft) return
    if (!draft.name.trim() || !draft.script.trim()) {
      setErr('name and script are required')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      if (editId) {
        await updateSentinel(agent.id, editId, draft)
      } else {
        await addSentinel(agent.id, draft)
      }
      setDraft(null)
      setEditId(null)
      await refreshAgents()
      const fresh = await listAgents()
      const mine = fresh.agents.find((a) => a.id === agent.id)
      setRows(mine?.sentinels ?? [])
    } catch (e) {
      setErr(String((e as { message?: string }).message ?? e))
    } finally {
      setBusy(false)
    }
  }

  const startEdit = (s: AgentSentinel) => {
    setEditId(s.id)
    setDraft({
      name: s.name,
      schedule_type: s.schedule_type,
      schedule_spec: s.schedule_spec,
      script: s.script,
      timeout_seconds: s.timeout_seconds,
      state: s.state === 'paused' ? 'paused' : 'armed',
      dampening: s.dampening,
    })
    setErr(null)
  }

  const remove = async (s: AgentSentinel) => {
    setBusy(true)
    try {
      await deleteSentinel(agent.id, s.id)
      await refreshAgents()
      const fresh = await listAgents()
      const mine = fresh.agents.find((a) => a.id === agent.id)
      setRows(mine?.sentinels ?? [])
    } catch (e) {
      setErr(String((e as { message?: string }).message ?? e))
    } finally {
      setBusy(false)
    }
  }

  const togglePause = async (s: AgentSentinel) => {
    setBusy(true)
    try {
      await updateSentinel(agent.id, s.id, {
        name: s.name,
        schedule_type: s.schedule_type,
        schedule_spec: s.schedule_spec,
        script: s.script,
        timeout_seconds: s.timeout_seconds,
        state: s.state === 'paused' ? 'armed' : 'paused',
        dampening: s.dampening,
      })
      await refreshAgents()
      const fresh = await listAgents()
      const mine = fresh.agents.find((a) => a.id === agent.id)
      setRows(mine?.sentinels ?? [])
    } catch (e) {
      setErr(String((e as { message?: string }).message ?? e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between">
        <span className="text-[10px] uppercase tracking-wider text-zinc-500">Sentinels</span>
        {draft === null && (
          <button
            className="rounded px-1.5 py-0.5 text-[10px] text-zinc-300 hover:bg-zinc-800"
            onClick={() => { setDraft(emptyDraft()); setEditId(null); setErr(null) }}
          >
            + Add
          </button>
        )}
      </div>
      {rows.length === 0 && draft === null && (
        <p className="text-[10px] text-zinc-600">
          No sentinels - add one to wake this agent only on a signal.
        </p>
      )}
      {rows.map((s) => (
        <div key={s.id} className="rounded bg-zinc-900/60 p-2">
          <div className="flex items-center gap-2">
            <span
              className={`font-mono text-[10px] uppercase ${
                s.state === 'paused' ? 'text-zinc-500'
                  : s.last_state === 'signal' ? 'text-amber-400'
                  : s.last_state === 'error' ? 'text-red-400'
                  : 'text-emerald-400'
              }`}
            >
              {s.state === 'paused' ? 'paused' : s.last_state || 'armed'}
            </span>
            <span className="truncate font-mono text-xs text-zinc-200">{s.name}</span>
            <span className="flex-1 truncate font-mono text-[10px] text-zinc-600">
              {s.schedule_text}
              {s.next_fire_at && s.state === 'armed' ? ` · next ${relTime(s.next_fire_at)}` : ''}
              {s.last_run_at ? ` · last ran ${relTime(s.last_run_at)}` : ''}
              {s.error_count > 0 ? ` · ${s.error_count} error${s.error_count === 1 ? '' : 's'}` : ''}
              {s.suppressed_count > 0 ? ` · ${s.suppressed_count} suppressed` : ''}
            </span>
            <button
              className="rounded px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800 disabled:opacity-50"
              disabled={busy}
              onClick={() => void togglePause(s)}
              title={s.state === 'paused' ? 'Re-arm this sentinel' : 'Pause this sentinel'}
            >
              {s.state === 'paused' ? 'resume' : 'pause'}
            </button>
            <button
              className="rounded px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800 disabled:opacity-50"
              disabled={busy}
              onClick={() => startEdit(s)}
            >
              edit
            </button>
            <button
              className="rounded px-1.5 py-0.5 text-[10px] text-red-400 hover:bg-zinc-800 disabled:opacity-50"
              disabled={busy}
              onClick={() => void remove(s)}
            >
              delete
            </button>
          </div>
          {s.state === 'paused' && s.error_count >= 3 && (
            <p className="mt-1 text-[10px] text-amber-400">
              paused after 3 errors - fix the script and re-arm
            </p>
          )}
        </div>
      ))}
      {draft !== null && (
        <div className="space-y-1.5 rounded bg-zinc-900/60 p-2">
          <div className="flex gap-2">
            <label className="min-w-0 flex-1">
              <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Name</span>
              <input
                className={`w-full ${agentInputCls}`}
                value={draft.name}
                onChange={(e) => setDraft({ ...draft, name: e.target.value })}
              />
            </label>
            <label className="w-24 shrink-0">
              <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Timeout (s)</span>
              <input
                className={`w-full ${agentInputCls}`}
                inputMode="numeric"
                value={String(draft.timeout_seconds)}
                onChange={(e) => setDraft({ ...draft, timeout_seconds: parseInt(e.target.value, 10) || 60 })}
              />
            </label>
          </div>
          <div className="flex gap-2">
            <label className="w-32 shrink-0">
              <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Schedule</span>
              <select
                className={`w-full ${agentInputCls}`}
                value={draft.schedule_type}
                onChange={(e) => {
                  const t = e.target.value as AgentScheduleType
                  setDraft({
                    ...draft,
                    schedule_type: t,
                    schedule_spec: t === 'interval' ? { minutes: 60 } : t === 'daily' ? { time: '09:00' } : { weekday: 0, time: '09:00' },
                  })
                }}
              >
                <option value="interval">interval</option>
                <option value="daily">daily</option>
                <option value="weekly">weekly</option>
              </select>
            </label>
            {draft.schedule_type === 'interval' ? (
              <label className="w-28 shrink-0">
                <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Minutes</span>
                <input
                  className={`w-full ${agentInputCls}`}
                  inputMode="numeric"
                  value={String(draft.schedule_spec.minutes ?? 60)}
                  onChange={(e) => setDraft({
                    ...draft,
                    schedule_spec: { ...draft.schedule_spec, minutes: parseInt(e.target.value, 10) || 60 },
                  })}
                />
              </label>
            ) : (
              <>
                <label className="w-28 shrink-0">
                  <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Time</span>
                  <input
                    className={`w-full ${agentInputCls}`}
                    value={String(draft.schedule_spec.time ?? '09:00')}
                    onChange={(e) => setDraft({
                      ...draft,
                      schedule_spec: { ...draft.schedule_spec, time: e.target.value },
                    })}
                  />
                </label>
                {draft.schedule_type === 'weekly' && (
                  <label className="w-28 shrink-0">
                    <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Weekday</span>
                    <select
                      className={`w-full ${agentInputCls}`}
                      value={String(draft.schedule_spec.weekday ?? 0)}
                      onChange={(e) => setDraft({
                        ...draft,
                        schedule_spec: { ...draft.schedule_spec, weekday: parseInt(e.target.value, 10) || 0 },
                      })}
                    >
                      <option value={0}>Monday</option>
                      <option value={1}>Tuesday</option>
                      <option value={2}>Wednesday</option>
                      <option value={3}>Thursday</option>
                      <option value={4}>Friday</option>
                      <option value={5}>Saturday</option>
                      <option value={6}>Sunday</option>
                    </select>
                  </label>
                )}
              </>
            )}
            <label className="flex items-center gap-1.5 self-end pb-1 text-[11px] text-zinc-400">
              <input
                type="checkbox"
                checked={draft.dampening}
                onChange={(e) => setDraft({ ...draft, dampening: e.target.checked })}
              />
              Dampening
            </label>
          </div>
          <label className="block">
            <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Script</span>
            <textarea
              className={`w-full ${agentInputCls} font-mono`}
              rows={4}
              value={draft.script}
              onChange={(e) => setDraft({ ...draft, script: e.target.value })}
            />
          </label>
          <p className="text-[10px] text-zinc-600">
            Runs at the schedule; exit zero is silence (no model call). A non-zero exit wakes the
            agent with the output. Saving is the approval - the script runs verbatim.
          </p>
          {/* (the request-error line moved below the draft block: delete
              and pause/resume failures run with draft === null) */}
          <div className="flex justify-end gap-2">
            <button
              className="rounded px-2 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
              onClick={() => { setDraft(null); setEditId(null) }}
            >
              Cancel
            </button>
            <button
              className="rounded bg-blue-600 px-2 py-0.5 text-[10px] text-white hover:bg-blue-500 disabled:opacity-50"
              disabled={busy}
              onClick={() => void saveDraft()}
            >
              {editId ? 'Save sentinel' : 'Add sentinel'}
            </button>
          </div>
        </div>
      )}
      {err && <p className="text-xs text-red-400">{err}</p>}
    </div>
  )
}

function InstructionsEditor({ agent }: { agent: ScheduledAgent }) {
  const [draft, setDraft] = useState('')
  const refreshAgents = useAgent((s) => s.refreshAgents)
  const add = async () => {
    if (!draft.trim()) return
    await addAgentInstruction(agent.id, draft.trim())
    setDraft('')
    await refreshAgents()
  }
  return (
    <div>
      <p className="mb-1 font-mono text-[10px] uppercase tracking-wider text-zinc-500">
        Standing instructions — appended to the prompt at every fire
      </p>
      <ul className="mb-1.5 space-y-1">
        {agent.instructions.map((ins) => (
          <InstructionRow key={ins.id} agentId={agent.id} ins={ins} />
        ))}
        {agent.instructions.length === 0 && (
          <li className="text-[10px] text-zinc-600">
            None. Messages typed in the agent's chat also become standing instructions.
          </li>
        )}
      </ul>
      <div className="flex gap-1.5">
        <input
          className={`min-w-0 flex-1 ${agentInputCls}`}
          value={draft}
          placeholder="add an instruction…"
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') void add()
          }}
        />
        <button
          className="shrink-0 rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
          onClick={() => void add()}
        >
          Add
        </button>
      </div>
    </div>
  )
}

/** The create/edit form. `agent` null = new agent in workspace `wsPath`. */
export function AgentForm({
  agent,
  wsPath,
  onDone,
  onCancel,
}: {
  agent: ScheduledAgent | null
  wsPath: string | null
  onDone: (saved: ScheduledAgent) => void
  onCancel: () => void
}) {
  const [name, setName] = useState(agent?.name ?? '')
  const [prompt, setPrompt] = useState(agent?.prompt ?? '')
  const [scheduleType, setScheduleType] = useState<AgentScheduleType>(agent?.schedule_type ?? 'interval')
  const [minutes, setMinutes] = useState(String(agent?.schedule_spec?.minutes ?? 60))
  const [time, setTime] = useState(agent?.schedule_spec?.time ?? '09:00')
  const [weekday, setWeekday] = useState(String(agent?.schedule_spec?.weekday ?? 0))
  const [model, setModel] = useState(agent?.model ?? '')
  const [effort, setEffort] = useState(agent?.effort ?? '')
  // #1264: the agent's pinned sub-agent scope (ADR-0018: COMPLETE
  // "provider::model" or EMPTY = auto). The editor exposes the selector;
  // the API already accepts the field.
  const [subagentModel, setSubagentModel] = useState(agent?.subagent_model ?? '')
  // #1264 review: the draft only owns the pin once the user touches the
  // selector. An untouched save sends the LIVE stored pin (the record may
  // have been refreshed while the form stayed open), never the mount copy.
  const [subagentTouched, setSubagentTouched] = useState(false)
  const [notify, setNotify] = useState(agent?.notify_on_success ?? false)
  const [enabled, setEnabled] = useState(agent?.enabled ?? true)
  // #1342: the spend ceiling (tokens) for every fire of this schedule;
  // '' = unset (today's behavior, byte-identical).
  const [spendCeiling, setSpendCeiling] = useState(
    agent?.token_ceiling ? String(agent.token_ceiling) : '',
  )
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // Model list across every configured provider, grouped per provider for the
  // same provider-grouped select the sidebar footer uses. A per-agent override
  // may be a bare id (= active provider, unchanged behavior) or
  // "provider::model" to route the run at a specific provider — the backend
  // resolves both (model_client.chat swaps base/key/model as needed).
  const [byProvider, setByProvider] = useState<Record<string, ProviderModels>>({})
  // #1027: resolve the effort options for the model the agent ACTUALLY
  // runs with — never a hardcoded low/medium/high. An empty override
  // inherits the active default, so resolve against THAT (a blind ladder
  // for "" would grey the rungs of a model the agent never sees); the
  // override wins when set.
  const globalModel = useAgent((s) => s.globalModel)
  const agentModelScope = model || globalModel
  // Readiness is per provider (#1032 review): an unrelated provider being
  // down must not blank a healthy provider's levels, and a MISSING entry
  // (probe still pending) is pending, not ready. Qualified scope: ready
  // only when its provider's entry exists and is clean. Bare/empty scope
  // routes through the active provider: ready only when that provider's
  // entry exists and is clean (an unrelated failure says nothing).
  const [agentActiveProvider, setAgentActiveProvider] = useState<string | null>(null)
  /** The provider a scope routes at: qualified scope = its own prefix; a
   *  bare/empty scope = the active provider tracked from the probe. */
  const scopeProviderFor = (scope: string): string | null =>
    scope.includes('::') ? scope.split('::')[0] : agentActiveProvider
  const catalogReadyFor = (scope: string): boolean => {
    const name = scopeProviderFor(scope)
    if (!name) return false
    const entry = byProvider[name]
    return entry !== undefined && !entry.error
  }
  const agentCatalogReady = catalogReadyFor(agentModelScope)
  // #1032 review (round 3): a bare scope resolves against the ACTIVE
  // provider's entry — never a search across all providers, which could
  // show a different provider's levels for the same model id.
  const agentEffortResolved = resolveModelThoughtLevels(
    byProvider,
    agentModelScope,
    agentCatalogReady,
    scopeProviderFor(agentModelScope),
  )
  const refreshAgents = useAgent((s) => s.refreshAgents)

  useEffect(() => {
    let alive = true
    listAvailableModels()
      .then((r) => {
        if (!alive) return
        setByProvider(r.providers)
        setAgentActiveProvider(r.active_provider)
      })
      .catch(() => {})
    return () => {
      alive = false
    }
  }, [])

  const save = async () => {
    setErr(null)
    if (!name.trim() || !prompt.trim()) {
      setErr('name and prompt are required')
      return
    }
    setBusy(true)
    try {
      const body: AgentBody = {
        workspace: wsPath ?? '',
        name: name.trim(),
        prompt: prompt.trim(),
        schedule_type: scheduleType,
        schedule_spec:
          scheduleType === 'interval'
            ? { minutes: Math.max(5, parseInt(minutes, 10) || 60) }
            : scheduleType === 'daily'
              ? { time }
              : { weekday: parseInt(weekday, 10) || 0, time },
        model: model.trim(),
        effort,
        // #1264: the editor's sub-agent selector writes the stored scope
        // (#383's preserve-on-edit placeholder is gone). The backend
        // qualifies a bare id at the write (complete-or-empty, ADR-0018).
        // Untouched selector: send the live record's pin - a refresh while
        // the form was open must not reverse a newer routing decision.
        subagent_model: (subagentTouched ? subagentModel : agent?.subagent_model ?? '').trim(),
        // #1139: no approval-policy / voice / memory / retention /
        // ask-user knobs — v1 fires as a fixed profile; sending the old
        // fields would 400 (the API forbids extra fields).
        notify_on_success: notify,
        enabled,
        // #1342: the spend ceiling rides the fire definition; empty =
        // 0 = unset (fires run byte-identically). The backend rejects a
        // negative value at set time.
        token_ceiling: spendCeiling.trim() === '' ? 0 : Math.max(0, parseInt(spendCeiling.trim(), 10) || 0),
      }
      const saved = agent ? await updateAgent(agent.id, body) : await addAgent(body)
      await refreshAgents()
      onDone(saved)
    } catch (e) {
      setErr(String((e as { message?: string }).message ?? e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-2.5">
      <div className="flex gap-2">
        <label className="min-w-0 flex-1">
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Name</span>
          <input className={`w-full ${agentInputCls}`} value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="w-44 shrink-0">
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Workspace</span>
          <input
            className={`w-full ${agentInputCls} text-zinc-500`}
            value={wsPath ? wsBasename(wsPath) : 'Default (Home)'}
            disabled
          />
        </label>
      </div>
      <label className="block">
        <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">
          Prompt — what the agent does on every run
        </span>
        <textarea
          className={`w-full ${agentInputCls} min-h-[64px] resize-y`}
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
        />
      </label>
      <div className="flex flex-wrap items-end gap-2">
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Schedule</span>
          <select
            className={agentInputCls}
            value={scheduleType}
            onChange={(e) => setScheduleType(e.target.value as AgentScheduleType)}
          >
            <option value="interval">every N min</option>
            <option value="daily">daily</option>
            <option value="weekly">weekly</option>
          </select>
        </label>
        {scheduleType === 'interval' ? (
          <label>
            <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Minutes (min 5)</span>
            <input className={`w-24 ${agentInputCls}`} value={minutes} onChange={(e) => setMinutes(e.target.value)} />
          </label>
        ) : (
          <>
            <label>
              <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Time</span>
              <input className={`w-24 ${agentInputCls}`} value={time} onChange={(e) => setTime(e.target.value)} placeholder="09:00" />
            </label>
            {scheduleType === 'weekly' && (
              <label>
                <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Day</span>
                <select className={agentInputCls} value={weekday} onChange={(e) => setWeekday(e.target.value)}>
                  {['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map((d, i) => (
                    <option key={d} value={i}>
                      {d}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </>
        )}
        {/* #1139: approval policy, voice, memory, retention and ask-user
            knobs are gone — v1 fires as a fixed profile (autonomous,
            silent, fresh context, all runs kept, questions skipped). */}
      </div>
      <p className="text-[10px] leading-relaxed text-zinc-600">
        Every run is autonomous — shell commands and file edits auto-approve,
        questions are skipped with a note, and each fire starts from fresh
        context. All runs stay in the pinned chat.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Model</span>
          <select
            className={agentInputCls}
            value={model}
            onChange={(e) => {
              const next = e.target.value
              setModel(next)
              // #1032 review: reconcile the effort pick with the NEW model's
              // CONFIRMED levels (server caps or curated table — a blind
              // rung does not confirm). A level the new model does not
              // confirm resets so it can never ride stale into save().
              // Reset only when the destination catalog is ready; a
              // pending catalog holds the pick instead of guessing.
              // #1032 review (round 3): reconcile against the ACTIVE
              // provider's entry for a bare (inherited) destination, and
              // hold the pick while that catalog is still pending.
              const destScope = next || globalModel
              const confirmed = confirmedLevelsFor(byProvider, destScope, scopeProviderFor(destScope))
              if (catalogReadyFor(destScope) && effort && !confirmed.includes(effort)) {
                setEffort('')
              }
            }}
            aria-label="Model override"
            title={model || 'default (inherit active model)'}
          >
            {/* head option: this field is an override — blank = active model */}
            <option value="">default (inherit active model)</option>
            <ModelOptions byProvider={byProvider} value={model} />
          </select>
        </label>
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Effort</span>
          {/* #1027: the same resolution the composer rail uses — server
              caps > curated table > blind ladder — never a hardcoded
              low/medium/high. '' = the agent's Default (inherit global). */}
          <select
            className={`${agentInputCls} ${
              // Tier color rides the pick (same rule as the composer rail):
              // green for a known level, grey for a blind rung, neutral at
              // Default.
              !effort
                ? ''
                : agentEffortResolved.tier === 'blind'
                  ? 'text-zinc-500'
                  : 'text-green-400'
            }`}
            value={effort}
            onChange={(e) => setEffort(e.target.value)}
            title={EFFORT_HINT}
          >
            <option value="">Default (inherit)</option>
            {/* The tier marker rides the RESOLVED list, not the current
                pick: an unconfirmed stored pick must not strip the grey
                signal from the rungs it does not match. */}
            {agentEffortResolved.levels.map((level) => (
              <option key={level} value={level}>
                {level === 'off' ? 'Off' : level.charAt(0).toUpperCase() + level.slice(1)}
                {agentEffortResolved.tier === 'blind' ? ' ?' : ''}
              </option>
            ))}
          </select>
        </label>
        {/* #1264: the sub-agent selector rides the same surface (grill
            ruling 2: the agent editor form only; the row keeps its single
            inline model dropdown). Writes are complete "provider::model"
            or '' = sub-agent: auto (ADR-0018). No save-time validation:
            a dead pin fails loudly at fire, never silently (#1264 grill
            ruling 3), so the stored value stays visible via ModelOptions'
            orphan branch even when no provider hosts it. */}
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">Sub-agent</span>
          <select
            className={agentInputCls}
            value={subagentModel}
            onChange={(e) => {
              setSubagentModel(e.target.value)
              setSubagentTouched(true)
            }}
            aria-label="Sub-agent model override"
            title={
              subagentModel
                ? `Sub-agents this agent spawns run at ${subagentModel}.`
                : SUBAGENT_SCOPE_HINT
            }
          >
            <option value="">{SUBAGENT_AUTO_LABEL}</option>
            <ModelOptions byProvider={byProvider} value={subagentModel} />
          </select>
        </label>
        {/* #1342: the spend dial's token ceiling. Optional; empty =
            unset (today's behavior, byte-identical). The run parks at
            80% of it and refuses further calls at 100%. */}
        <label>
          <span className="mb-0.5 block text-[10px] uppercase tracking-wider text-zinc-500">
            Spend ceiling (tokens)
          </span>
          <input
            className={`${agentInputCls} w-32`}
            value={spendCeiling}
            onChange={(e) => setSpendCeiling(e.target.value)}
            placeholder="unset"
            inputMode="numeric"
            title="Optional token ceiling per run: parks at 80%, refuses further calls at 100%. Empty = no ceiling."
          />
        </label>
      </div>
      <div className="flex flex-wrap gap-4 text-[11px] text-zinc-400">
        <label className="flex items-center gap-1.5">
          <input type="checkbox" checked={notify} onChange={(e) => setNotify(e.target.checked)} />
          Notify on completion
        </label>
        <label className="flex items-center gap-1.5">
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
          Enabled
        </label>
      </div>
      {agent && <SentinelsEditor agent={agent} />}
      {agent && <InstructionsEditor agent={agent} />}
      {err && <p className="text-xs text-red-400">{err}</p>}
      <div className="flex justify-end gap-2   pt-2.5">
        <button
          className="rounded   px-3 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
          onClick={onCancel}
        >
          Cancel
        </button>
        <button
          className="rounded bg-blue-600 px-3 py-1 text-xs text-white hover:bg-blue-500 disabled:opacity-50"
          disabled={busy}
          onClick={() => void save()}
        >
          {agent ? 'Save agent' : 'Create agent'}
        </button>
      </div>
      {!agent && (
        <p className="text-[10px] text-zinc-600">
          The first fire is never immediate — an interval agent runs one interval after save, a
          daily/weekly agent at its next clock slot. Use "Run now" to test right away (a paused
          agent runs once without resuming). Missed fires
          while YAAH is closed are skipped.
        </p>
      )}
    </div>
  )
}

const AGENT_DLG_OVERLAY =
  'fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4'

/** The agents dialogue for one workspace: list of that workspace's agents +
 *  "New agent", each with run-now / pause / edit / delete (delete removes the
 *  pinned chat after a confirm). */
export function AgentsDialog({
  wsPath,
  editAgentId,
  onClose,
}: {
  wsPath: string | null
  editAgentId: string | null
  onClose: () => void
}) {
  const overlayPressed = useRef(false)
  useEffect(() => {
    const onWindowMouseup = () => { overlayPressed.current = false; };
    window.addEventListener('mouseup', onWindowMouseup);
    return () => window.removeEventListener('mouseup', onWindowMouseup);
  }, []);
  const agents = useAgent((s) => s.agents)
  const refreshAgents = useAgent((s) => s.refreshAgents)
  const pushToast = useAgent((s) => s.pushToast)
  const openConversationId = useAgent((s) => s.setConversationId)
  const loadHistory = useAgent((s) => s.loadHistory)
  const setWorkspace = useAgent((s) => s.setWorkspace)
  // null = list view; 'new' = creating; otherwise the agent id being edited.
  const [editing, setEditing] = useState<string | null>(editAgentId ?? null)
  const [deleteTarget, setDeleteTarget] = useState<ScheduledAgent | null>(null)
  const [busy, setBusy] = useState(false)
  // Issue #130: one model-list probe for the whole panel (not per row), shared
  // with the per-row inline model selectors via ModelOptions.
  const { byProvider } = useModelList()
  const [savingModelId, setSavingModelId] = useState<string | null>(null)

  useEffect(() => {
    void refreshAgents()
  }, [refreshAgents])
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !deleteTarget) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, deleteTarget])

  const wsAgents = agents
    .filter((a) => (a.workspace || '') === (wsPath || ''))
    .sort((a, b) => a.name.localeCompare(b.name))
  const editingAgent = editing && editing !== 'new' ? agents.find((a) => a.id === editing) ?? null : null

  const openChat = (a: ScheduledAgent) => {
    setConversationSafe(openConversationId, loadHistory, setWorkspace, a)
    onClose()
  }

  const runNow = async (a: ScheduledAgent) => {
    setBusy(true)
    try {
      // #199: same semantics as the sidebar's bolt — enabled agents get the
      // schedule-advancing "run now"; paused agents get a one-shot fire that
      // leaves the schedule parked.
      const r = await runAgentNow(a.id, { oneShot: a.enabled === false })
      // #1382: a mid-turn collision queues the run (202 queued) -- an
      // info toast, not a hard error; the drain starts it when idle.
      if (r?.queued || r?.busy) {
        pushToast({ kind: 'info', title: `"${a.name}" is mid-turn`, body: r.detail ?? 'The run starts when the turn finishes.' })
      }
      await refreshAgents()
    } catch (e) {
      pushToast({ kind: 'error', title: `Could not run "${a.name}"`, body: String((e as { message?: string }).message ?? e) })
    } finally {
      setBusy(false)
    }
  }

  const togglePause = async (a: ScheduledAgent) => {
    setBusy(true)
    try {
      await updateAgent(a.id, agentToBody(a, !a.enabled))
      await refreshAgents()
    } finally {
      setBusy(false)
    }
  }

  // Issue #130: inline per-row model write-through. Uses the targeted
  // /model-effort endpoint (added for #51/#76) so the schedule clock is NOT
  // reset — never the full-record PATCH that togglePause uses.
  const setRowModel = async (a: ScheduledAgent, value: string) => {
    if (value === a.model || savingModelId) return
    setSavingModelId(a.id)
    try {
      await updateAgentModelEffort(a.id, value, a.effort, a.subagent_model)
      await refreshAgents()
    } catch (e) {
      pushToast({ kind: 'error', title: `Could not change model for "${a.name}"`, body: String((e as { message?: string }).message ?? e) })
    } finally {
      setSavingModelId(null)
    }
  }

  /** Row label for an agent's model scope: '' = inherit the global default. */
  const rowModelLabel = (a: ScheduledAgent) => {
    if (!a.model) return 'default'
    const { model } = parseModelScope(a.model)
    return model || a.model
  }

  return (
    <div className={AGENT_DLG_OVERLAY} onMouseDown={(e) => { if (e.target === e.currentTarget) { overlayPressed.current = true; } } } onMouseUp={(e) => { if (e.target === e.currentTarget && overlayPressed.current) { onClose(); } overlayPressed.current = false; } }>
      {/* Percentage sizing only: the app root is zoomed (UiScale), so viewport
          units double-zoom and the panel outgrows the screen (its body is
          overflow-y-auto — the cap is what makes the scrollbar appear). */}
      <div className="flex max-h-[85%] w-full max-w-2xl flex-col rounded-lg   bg-zinc-900 shadow-2xl">
        <div className="flex shrink-0 items-center justify-between   px-4 py-3">
          <h2 className="font-mono text-xs uppercase tracking-wider text-zinc-400">
            Agents — {wsPath ? wsBasename(wsPath) : 'Default (Home)'}
          </h2>
          <button className="rounded px-2 text-zinc-500 hover:text-zinc-200" onClick={onClose} aria-label="Close">
            ✕
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-4">
          {editing === null ? (
            <div className="space-y-2">
              {wsAgents.length === 0 && (
                <p className="py-4 text-center text-xs text-zinc-600">
                  No agents in this workspace yet. An agent runs its prompt on a repeating
                  schedule, unattended, appending every run to its own pinned chat.
                </p>
              )}
              {wsAgents.map((a) => (
                <div key={a.id} className="rounded   bg-zinc-900/60 p-2.5">
                  <div className="flex items-center gap-2">
                    <span
                      className={`font-mono text-[10px] uppercase ${a.running ? 'text-blue-400' : a.enabled ? 'text-emerald-400' : 'text-zinc-500'}`}
                    >
                      {a.running ? 'running' : a.enabled ? 'on' : 'paused'}
                    </span>
                    <span className="truncate font-mono text-xs text-zinc-200">{a.name}</span>
                    <span className="flex-1 truncate font-mono text-[10px] text-zinc-600">
                      {/* #1139: schedule, model and effort only — the
                          approval policy (and the old say_mode piece) are
                          gone. #1264: the effort pick rides the label;
                          empty effort shows nothing extra (inherits). */}
                      {a.schedule_text} · <span title={a.model || 'default (inherit active model)'}>{rowModelLabel(a)}</span>
                      {(a.sentinels?.length ?? 0) > 0 ? ` · ${a.sentinels.length} watching` : ''}
                      {a.effort ? ` · ${a.effort === 'off' ? 'Off' : a.effort.charAt(0).toUpperCase() + a.effort.slice(1)}` : ''}
                      {a.next_fire_at && a.enabled ? ` · next ${relTime(a.next_fire_at)}` : ''}
                      {/* #1382: the pending-fire marker - one word on the
                          agent row, no new panel. */}
                      {a.pending_fires > 0 ? (
                        <span className="text-amber-400" title="A fire is waiting for this agent to go idle">
                          {` · fire queued`}
                        </span>
                      ) : null}
                    </span>
                  </div>
                  <p className="mt-1 line-clamp-2 text-[10px] text-zinc-500">{a.prompt}</p>
                  <div className="mt-1.5 flex items-center gap-1.5">
                    {/* Issue #130: inline model override — writes through
                        /model-effort immediately, no edit drill-down. */}
                    <select
                      className="max-w-40 rounded px-1.5 py-0.5 font-mono text-[10px] text-zinc-300 hover:bg-zinc-800 disabled:opacity-50"
                      value={a.model}
                      disabled={savingModelId === a.id}
                      onChange={(e) => void setRowModel(a, e.target.value)}
                      aria-label={`Model for ${a.name}`}
                      title={a.model || 'default (inherit active model)'}
                    >
                      <option value="">default</option>
                      <ModelOptions byProvider={byProvider} value={a.model} />
                    </select>
                    <button
                      className="rounded   px-1.5 py-0.5 text-[10px] text-zinc-300 hover:bg-zinc-800 disabled:opacity-50"
                      disabled={busy || a.running}
                      title={
                        a.enabled
                          ? 'Run now — the schedule advances from this fire'
                          : 'Run once now — the paused schedule is unchanged'
                      }
                      onClick={() => void runNow(a)}
                    >
                      run now
                    </button>
                    <button
                      className="rounded   px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
                      disabled={busy}
                      onClick={() => void togglePause(a)}
                    >
                      {a.enabled ? 'pause' : 'resume'}
                    </button>
                    <button
                      className="rounded   px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
                      onClick={() => setEditing(a.id)}
                    >
                      edit
                    </button>
                    <button
                      className="rounded   px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800"
                      onClick={() => openChat(a)}
                    >
                      open chat
                    </button>
                    <button
                      className="ml-auto rounded   px-1.5 py-0.5 text-[10px] text-red-400 hover:bg-zinc-800"
                      onClick={() => setDeleteTarget(a)}
                    >
                      delete
                    </button>
                  </div>
                </div>
              ))}
              <button
                className="w-full rounded border border-dashed border-zinc-700 px-3 py-2 text-xs text-zinc-400 hover:border-zinc-500 hover:text-zinc-200"
                onClick={() => setEditing('new')}
              >
                + New agent
              </button>
            </div>
          ) : (
            <AgentForm
              agent={editingAgent}
              wsPath={editingAgent ? editingAgent.workspace || null : wsPath}
              onDone={() => setEditing(null)}
              onCancel={() => setEditing(null)}
            />
          )}
        </div>
      </div>
      {deleteTarget && (
        <ConfirmDialog
          title={`Delete agent "${deleteTarget.name}"?`}
          body="The agent and its pinned chat (the full run transcript) will be removed. This cannot be undone."
          confirmLabel="Delete agent"
          onCancel={() => setDeleteTarget(null)}
          onConfirm={async () => {
            setDeleteTarget(null)
            await deleteAgent(deleteTarget.id)
            await refreshAgents()
          }}
        />
      )}
    </div>
  )
}

/** Shared helpers for dialog rows (kept tiny on purpose). */
function agentToBody(a: ScheduledAgent, enabled: boolean): AgentBody {
  return {
    workspace: a.workspace || '',
    name: a.name,
    prompt: a.prompt,
    schedule_type: a.schedule_type,
    schedule_spec: a.schedule_spec,
    model: a.model,
    effort: a.effort,
    subagent_model: a.subagent_model,
    notify_on_success: a.notify_on_success,
    enabled,
    // #1342: a row-level body keeps the stored ceiling (the field lives
    // in the full editor form, not the row controls).
    token_ceiling: a.token_ceiling ?? 0,
  }
}

async function setConversationSafe(
  setConversationId: (id: number) => void,
  loadHistory: (id: number, rows: Awaited<ReturnType<typeof getMessages>>) => void,
  setWorkspace: (ws: string) => void,
  a: ScheduledAgent,
) {
  setConversationId(a.conversation_id)
  setWorkspace(a.workspace || '')
  getMessages(a.conversation_id)
    .then((rows) => loadHistory(a.conversation_id, rows))
    .catch(() => {})
}

/** Bottom-right toast stack (issue #41): failure toasts for scheduled runs
 *  always; success only for agents with notify-on-success. Design sign-off
 *  2026-12-02 ("Ledger tint"): every toast gets the same solid deep-well
 *  shell — tinted border + mono micro-label carry the state (NOTICE / DONE /
 *  ERROR), body text tints from the sanctioned red/emerald families for
 *  error/done. The old mix (full red/green boxes, borderless neutral) is
 *  retired; a floating layer keeps its doctrine shadow. */
function ToastCard({ toast }: { toast: Toast }) {
  const dismiss = useAgent((s) => s.dismissToast)
  useEffect(() => {
    const t = window.setTimeout(() => dismiss(toast.id), 6000)
    return () => window.clearTimeout(t)
  }, [toast.id, dismiss])
  const label = toast.kind === 'error' ? 'error' : toast.kind === 'success' ? 'done' : 'notice'
  return (
    <div className={`toast-card toast-card--${toast.kind}`}>
      <div className="toast-head">
        <span className="toast-label">{label}</span>
        <button className="toast-x" onClick={() => dismiss(toast.id)} aria-label="Dismiss">
          ✕
        </button>
      </div>
      <div className="toast-title">{toast.title}</div>
      {toast.body && <div className="toast-body">{toast.body}</div>}
    </div>
  )
}

export function ToastStack() {
  const toasts = useAgent((s) => s.toasts)
  if (toasts.length === 0) return null
  return (
    <div className="pointer-events-none fixed bottom-4 right-4 z-[60] flex w-80 max-w-[calc(100vw-2rem)] flex-col gap-2">
      {toasts.map((t) => (
        <ToastCard key={t.id} toast={t} />
      ))}
    </div>
  )
}

/** Polls /api/agents: keeps the store's agent map fresh (the Composer gates
 *  on it) and raises run toasts — failures always, successes per-agent. The
 *  first pass after boot only marks, so old completions don't toast. */
export function AgentRunWatcher() {
  const refreshAgents = useAgent((s) => s.refreshAgents)
  useEffect(() => {
    let alive = true
    const poll = async () => {
      await refreshAgents()
      if (!alive) return
      const { agents, agentsToastedThrough, setAgentsToastedThrough, pushToast } =
        useAgent.getState()
      for (const a of agents) {
        if (!a.last_finished_at || a.last_status === 'running') continue
        const seen = agentsToastedThrough[a.id]
        if (seen === undefined) {
          setAgentsToastedThrough(a.id, a.last_finished_at)
          continue
        }
        if (a.last_finished_at === seen) continue
        setAgentsToastedThrough(a.id, a.last_finished_at)
        if (a.last_status === 'error') {
          pushToast({
            kind: 'error',
            title: `Agent "${a.name}" run failed`,
            body: 'Open its pinned chat for the transcript.',
          })
        } else if (a.last_status === 'ok' && a.notify_on_success) {
          // #1373: only a completed run toasts success. Non-'ok' statuses
          // that are not 'error' (e.g. 'busy_missed' - a fire the claim
          // race refused, which never ran) stay silent; a false-success
          // toast for a fire that never ran is the #1373 bug's twin.
          pushToast({ kind: 'success', title: `Agent "${a.name}" run finished` })
        }
      }
    }
    void poll()
    const t = window.setInterval(() => void poll(), 5000)
    return () => {
      alive = false
      window.clearInterval(t)
    }
  }, [refreshAgents])
  return null
}

/**
 * Issue #457: remote-device sidebar run-state parity. Local chats have the
 * AgentRunWatcher polling `/api/agents` every ~5s; remote chats had no
 * backend-truth equivalent, so a turn started on another window, after an app
 * restart, or with the transcript dialog closed showed nothing in the sidebar.
 * This component mirrors that watcher for remote devices: it polls each online
 * device's dedicated `/api/remote/devices/{host}/running` endpoint on the same
 * cadence and feeds the existing `remote:<host>:<conv>` keys the sidebar reads
 * (statusByConv / finishedByConv / pendingQuestions), so the #308 signal slot
 * for remote rows lights up for yellow-tracer-running, orange-parked-on-question,
 * and green-finished-unacknowledged exactly as it does for local rows.
 *
 * A device's running set is a superset of its pending set, so the derived
 * finished bar is computed here from the previous->current running transition
 * (backend need only report running + pending). The on-screen gate reuses
 * `activeRemoteKey`, the same mirror the local path uses: an on-screen remote
 * chat never emits its own finished signal. Cached/offline devices expose no
 * running state (AC 3), so they degrade to nothing.
 */
export function RemoteRunWatcher() {
  useEffect(() => {
    let alive = true
    let inFlight = false
    // Prev->now transitions derive the green finished bar per row.
    // Persisted across effect remounts so history survives active-chat changes.
    let prevRunning: Record<string, string[]> = {}
    // Keys this host previously reported as active (running or pending), so we
    // can clear stale ones — otherwise a conv that went running->idle would
    // leave a permanent yellow dot, and a cleared question an orange bar.
    let prevActive: Record<string, string[]> = {}
    // Hosts seen as online on the previous poll, so we can detect when they go
    // offline and clear their stale signals.
    let prevOnline: Record<string, boolean> = {}
    const clearHostSignals = (hostId: string) => {
      const clears: Record<string, AgentStatus> = {}
      const clearPq: Record<string, null> = {}
      for (const cid of prevActive[hostId] ?? []) {
        const key = remoteConversationKey(hostId, cid)
        clears[key] = 'idle'
        clearPq[key] = null
      }
      if (Object.keys(clears).length > 0) {
        useAgent.setState((s) => {
          const nextPq = { ...s.pendingQuestions }
          for (const k of Object.keys(clearPq)) {
            delete nextPq[k]
          }
          return {
            statusByConv: { ...s.statusByConv, ...clears },
            pendingQuestions: nextPq,
          }
        })
      }
      delete prevRunning[hostId]
      delete prevActive[hostId]
      delete prevOnline[hostId]
    }
    const fetchOne = async (hostId: string, devices: RemoteDevice[]) => {
      const device = devices.find((d) => d.host_id === hostId)
      // Cached/offline devices report nothing (AC 3); skip the request entirely.
      if (!device || device.status === 'offline' || device.status === 'cached') {
        return
      }
      let res: RemoteRunning
      try {
        res = await getRemoteDeviceRunning(hostId)
      } catch {
        return
      }
      if (!alive) return
      // Re-read the active key from state each poll so the on-screen gate
      // reflects the current chat even if the effect hasn't remounted.
      const currentActiveKey = useAgent.getState().activeRemoteKey
      const runningSet = new Set(res.running ?? [])
      const pendingSet = new Set(res.pending ?? [])
      const prev = prevRunning[hostId] ?? []
      // A row that was mid-turn last poll and is no longer running just
      // finished: the green bar fires only for off-screen rows (the on-screen
      // one already owns its finished signal via activeRemoteKey). finishedByConv
      // is self-clearing when the chat opens (setActiveRemoteKey deletes it), so
      // this poller only ever adds 'ok' here.
      const finishedByConv: Record<string, 'ok' | 'error'> = {}
      for (const cid of prev) {
        if (!runningSet.has(cid)) {
          const key = remoteConversationKey(hostId, cid)
          if (key !== currentActiveKey) {
            finishedByConv[key] = 'ok'
          }
        }
      }
      // The on-screen remote chat is owned by its own dialog stream, which
      // manages statusByConv/pendingQuestions for its key; the poller must not
      // clobber it (e.g. flatten a live 'thinking' into 'running-tool').
      const offscreen = (key: string) => key !== currentActiveKey
      const statusByConv: Record<string, AgentStatus> = {}
      const pendingQuestions: Record<string, PendingQuestion> = {}
      // Pending (orange bar) takes precedence in the row, so it wins in the
      // status map too. A parked question still counts as running (yellow
      // tracer) while it is parked.
      for (const cid of runningSet) {
        const key = remoteConversationKey(hostId, cid)
        if (!offscreen(key)) continue
        statusByConv[key] = pendingSet.has(cid) ? 'thinking' : 'running-tool'
      }
      for (const cid of pendingSet) {
        const key = remoteConversationKey(hostId, cid)
        if (!offscreen(key)) continue
        // A minimal but valid pending card; the sidebar reads the key presence
        // for the orange bar and the dialog (built for #308) renders the body.
        pendingQuestions[key] = {
          callId: '',
          question: 'Remote turn is waiting for your answer',
          options: [],
          convKey: key,
        }
      }
      // Clear any key that was active last poll but is not active now (off-screen
      // only), so the signal set tracks reality rather than only growing.
      const clears: Record<string, AgentStatus> = {}
      for (const cid of prevActive[hostId] ?? []) {
        const key = remoteConversationKey(hostId, cid)
        if (!offscreen(key)) continue
        if (!runningSet.has(cid) && !pendingSet.has(cid)) {
          clears[key] = 'idle'
        }
      }
      // Clear stale pending-question keys (orange bar) for convs that are no
      // longer pending, so a question that got answered doesn't leave a stuck
      // orange bar.
      const clearPq: Record<string, null> = {}
      for (const cid of prevActive[hostId] ?? []) {
        const key = remoteConversationKey(hostId, cid)
        if (!offscreen(key)) continue
        if (!pendingSet.has(cid)) {
          clearPq[key] = null
        }
      }
      useAgent.setState((s) => {
        const nextPq = { ...s.pendingQuestions, ...pendingQuestions }
        for (const k of Object.keys(clearPq)) {
          delete nextPq[k]
        }
        return {
          statusByConv: { ...s.statusByConv, ...statusByConv, ...clears },
          finishedByConv: { ...s.finishedByConv, ...finishedByConv },
          pendingQuestions: nextPq,
        }
      })
      // A key counts as "active" while running OR pending. Persist the snapshots
      // for next poll.
      const activeKeys = Array.from(new Set([...runningSet, ...pendingSet]))
      prevRunning = { ...prevRunning, [hostId]: Array.from(runningSet) }
      prevActive = { ...prevActive, [hostId]: activeKeys }
    }
    const poll = async () => {
      if (!alive || inFlight) return
      inFlight = true
      try {
        let devices: RemoteDevice[]
        try {
          devices = (await listRemoteDevices()).devices
        } catch {
          return
        }
        if (!alive) return
        const online = devices.filter((d) => d.status === 'online')
        // Detect hosts that were online last poll but are no longer online;
        // clear their stale signals so the sidebar doesn't show ghost dots.
        for (const [hostId] of Object.entries(prevOnline)) {
          if (!online.some((d) => d.host_id === hostId)) {
            clearHostSignals(hostId)
          }
        }
        for (const device of online) {
          await fetchOne(device.host_id, devices)
        }
        // Track which hosts are currently online for next poll's offline detection.
        const nowOnline: Record<string, boolean> = {}
        for (const device of online) {
          nowOnline[device.host_id] = true
        }
        prevOnline = nowOnline
      } finally {
        inFlight = false
      }
    }
    void poll()
    const t = window.setInterval(() => void poll(), 5000)
    return () => {
      alive = false
      window.clearInterval(t)
    }
    // Empty dependency array keeps this effect mounted for the app's lifetime;
    // activeRemoteKey is re-read from state each poll (not captured), so the
    // on-screen gate always reflects the current chat.
  }, [])
  return null
}

type TapeResponse = Awaited<ReturnType<typeof getAgentTape>>
type FallbackListener = (id: number, tape: TapeResponse) => void
const fallbackListeners = new Set<FallbackListener>()
function hubOnFallback(fn: FallbackListener) {
  fallbackListeners.add(fn)
  return () => fallbackListeners.delete(fn)
}
function deliverFallback(id: number, tape: TapeResponse) {
  for (const listener of fallbackListeners) listener(id, tape)
}

/**
 * #1182: the live mirror. The open chat subscribes to the run event hub
 * over the shared /ws socket and renders every run event of its
 * conversation that arrives from ANOTHER client (or a scheduled fire) -
 * transcript rows, telemetry tape, the ask_user card, and status. The
 * initiating client's own NDJSON stream is untouched (dual-path): events
 * it already owns are skipped via runLiveByConv, so the two paths never
 * double-render. Sending, steering, answering and cancelling stay on
 * the existing REST routes - the mirror is read-only. Rows reconcile
 * with the persisted transcript through the existing loadHistory path
 * (the tape poll in AgentChatLiveFollow keeps doing the catch-up).
 */
export function RunHubMirror() {
  const conversationId = useAgent((s) => s.conversationId)
  useEffect(() => {
    if (conversationId === null) return
    const key = String(conversationId)
    // Subscribe the open chat (idempotent; re-subscribes on reconnect).
    hubSubscribe(conversationId)
    let curId: string | null = null
    // #1182 review round 11 (CodeRabbit, "Reject a settled snapshot"):
    // the live-activity epoch. Every live frame that establishes or
    // feeds a run bumps it; a reconnect reconcile that requested its
    // snapshot BEFORE the bump is stale and must not apply its status
    // or history over the newer run (a `running:false` snapshot from a
    // finished run A would settle run B, which another client started
    // while the pull was in flight, and loadHistory would replace
    // B's placeholder row).
    let activityEpoch = 0
    // The telemetry cursor is shared with the fallback poll. UI effects
    // have their own dedup because a poll alone never renders a reply.
    const liveFrames = new Set<number>()
    const textLengths = new Map<number, number>()
    // A socket chunk can beat the REST response that creates its tool row.
    // Do not claim its sequence until the missing prefix has been applied.
    const pendingTools = new Map<number, AgentEvent>()
    // Calls whose result/decision already ran through applyEvent live:
    // the flush path must not reopen a gate whose answer has arrived
    // (the flush sees only the buffered request, never the decision).
    const answeredCalls = new Set<string>()
    let catchingUp = false
    const isToolEvent = (event: AgentTapeEvent | AgentEvent) => event.call_id &&
      ['tool_start', 'tool_progress', 'tool_result', 'approval_request', 'approval_decision'].includes(event.type)
    let mirrorPromptPulled = false
    const resetRow = () => {
      curId = null
      textLengths.clear()
      pendingTools.clear()
      answeredCalls.clear()
      mirrorPromptPulled = false
    }
    let liveEpoch = useAgent.getState().tapeDeliveredSeqs[key]?.epoch
    const noteEpoch = (epoch?: string) => {
      if (epoch && epoch !== liveEpoch) {
        if (liveEpoch) {
          liveFrames.clear()
          resetRow()
        }
        liveEpoch = epoch
      }
      return useAgent.getState().noteTapeEpoch(key, epoch)
    }
    // #1182 review round 14 (CodeRabbit, "The mirrored reply shows
    // without its triggering prompt during the run"): a mirrored run's
    // rows stream in from the hub, but the TURN's persisted rows (the
    // triggering prompt and everything before it) live only on the REST
    // side - a second client watching the run sees the reply without
    // its prompt until the terminal reload. One mid-run history pull
    // per mirrored run merges them: the pull rides the SAME loadHistory
    // path as every other history load, so the conversation's protected
    // mirrored tail rides across the merge (the round-11/14 protection)
    // and the run's live rows stay the tail. The bot's correction is
    // honored: the merge must not fight the store's running-guard - the
    // pull is the guard's own escape hatch (protected ids), never a
    // wholesale replace.
    const pullMirroredPrompt = () => {
      if (mirrorPromptPulled) return
      mirrorPromptPulled = true
      const promptRow = curId
      // #1455: tail-only - the triggering prompt is one of the newest rows
      // of a long transcript; the pull merges it into the window.
      getMessagePage(conversationId, TRANSCRIPT_PAGE)
        .then((rows) => {
          const st = useAgent.getState()
          if (st.runLiveByConv[key] || curId !== promptRow) return
          // The run may have settled while the pull was in flight:
          // the terminal path's own load already merged the persisted
          // rows - this one is redundant, skip it.
          const status = st.statusByConv[key]
          if (status !== 'thinking' && status !== 'running-tool') return
          // The merge rides the SAME protection every mid-run history
          // load carries: the conversation's marked mirrored rows ride
          // across the rebuild, so the pull ADDS the persisted rows
          // (the triggering prompt) without dropping the live tail.
          // (A bare loadHistory would trip the store's running-guard
          // and skip entirely - the guard's skip is the wholesale-
          // replace protection the merge must not fight.)
          const marked = st.mirroredAssistantIds.filter(
            (id) => st.mirroredOwnerByConv[id] === key
          )
          st.loadHistory(conversationId, rows, {
            preserveIds: marked,
            ...(st.hasMoreByConv[key] ? { windowed: true } : {}),
          })
        })
        .catch(() => {})
    }
    const applyEvent = (ev: AgentEvent, seq?: number, recovering = false, answered = false) => {
      const st = useAgent.getState()
      if (st.runLiveByConv[key]) return
      if (seq !== undefined) {
        if (liveFrames.has(seq)) return
        liveFrames.add(seq)
      }
      const writeTape = !recovering && (seq === undefined || st.claimTapeSeq(key, seq))
      if (ev.type === 'done' || ev.type === 'stopped' || ev.type === 'error') {
        activityEpoch += 1
        // Turn over: settle status, close any card, and reconcile the
        // rows with the persisted transcript (the mirror is a tail, not
        // a durable store).
        st.setStatus(key, ev.type === 'error' ? 'error' : 'idle')
        // #1182 review round 11 (CodeRabbit, "Clear the previous run's
        // error"): the mirror's terminal frame is the run-end signal -
        // it settles the conversation's stored error on EVERY terminal
        // frame, not only error frames. A previous run's error strip
        // must not survive into the next run: the local-send path
        // clears it on send, but a mirrored run never runs that path,
        // so without this the strip from run A still shows while run B
        // streams and settles to idle.
        if (ev.type === 'error') {
          st.setError(key, ev.message ?? 'Unknown agent error')
        } else {
          st.setError(key, null)
        }
        // (The reconcile's idle verdict clears the stored error too -
        // round 14, "Clear stale errors when reconciling a later
        // successful run" - a viewer who MISSED this terminal frame
        // must not keep the strip through the next run.)
        st.setPendingQuestion((q) => (q && q.convKey === key ? null : q))
        st.setPendingApproval((a) => (a && a.convKey === key ? null : a))
        st.setPendingPlanApproval((p) => (p && p.convKey === key ? null : p))
        // Reset the run-local placeholder BEFORE the reload: loadHistory
        // replaces the temporary row with the persisted ones, so a later
        // run in the same conversation must open a NEW row - streaming
        // into the removed id would be silently dropped (#1182 review).
        resetRow()
        // NOTE: the narration-silence marker is NOT cleared here. The
        // run-end narration effect (ChatPanel) fires on this same
        // terminal frame with the marker still set - clearing it here
        // would let the fallback read speak the mirrored briefing.
        // loadHistory (below) replaces the buffer with the persisted
        // rows, and the marker is pruned to the ids still in the buffer
        // by the reconciler / the next mirrored run.
        // #1182 review round 14: the terminal frame's history load
        // carries the mirror's settle verdict - the run ended, the
        // persisted rows replace the mirrored tail, and the marker
        // prune follows (the protection every other history load keeps).
        // #1455: tail-only - the terminal rows are the newest rows.
        getMessagePage(conversationId, TRANSCRIPT_PAGE)
          .then((rows) =>
            useAgent.getState().loadHistory(conversationId, rows, {
              releaseProtected: true,
              ...(useAgent.getState().hasMoreByConv[key] ? { windowed: true } : {}),
            }),
          )
          .catch(() => {})
        return
      }
      if (ev.type === 'model_call') {
        activityEpoch += 1
        st.setStatus(key, 'thinking')
        // #1182 review round 11 (CodeRabbit, "Clear the previous run's
        // error" / "model_call before the first row"): a model_call is
        // the FIRST event that establishes a run - it can arrive before
        // any text/tool frame. Open the mirrored row HERE (the generic
        // first-live-event block below never runs for this branch), so
        // the placeholder exists, carries the narration-silence marker,
        // and a stale error strip is cleared with the new run's first
        // signal.
        if (curId === null) {
          st.setError(key, null)
          curId = st.appendMirroredAssistantPlaceholder(key)
          pullMirroredPrompt()
        }
        return
      }
      if (ev.type === 'title') {
        // #1466 review: a manually renamed conversation rejects queued
        // automatic title events - the ownership map wins over the live one.
        if (ev.title && !st.manualTitleByConv[String(conversationId)]) {
          st.setTitle(conversationId, ev.title)
        }
        return
      }
      // #1182 review round 11: every live frame that feeds the run
      // bumps the activity epoch - a reconnect snapshot requested
      // before this frame is stale and must not settle the newer run.
      activityEpoch += 1
      // Mirror status while the run is live (a text/tool event without
      // its own status write below would leave the dot stale).
      if (curId === null) {
        // First live event of a mirrored run: open the assistant
        // placeholder the rows stream into, and register it as MIRROR-
        // OWNED so ChatPanel's narration effects stay silent for this
        // run - the initiating client owns the voice (#1182 review:
        // a text->say sequence must not narrate on the mirror).
        // One step: the placeholder AND its narration-silence marker
        // (and the owner map the scoped prune in loadHistory reads).
        //
        // #1182 review round 12 (CodeRabbit, "first-event case"): the
        // hub is a live tail - a subscriber can MISS the run's
        // model_call and receive text or tool_start first, so the
        // model_call branch's error clear never runs. This branch is
        // the run's first signal on EVERY path: clear the stale error
        // strip here too (the local-send clear never runs on a mirror).
        st.setError(key, null)
        curId = st.appendMirroredAssistantPlaceholder(key)
        // Round 14: the run's first frame on this client - merge the
        // turn's persisted rows (the triggering prompt) into the buffer
        // so the mirrored reply does not show without its prompt.
        if (!recovering) pullMirroredPrompt()
      }
      // NOTE: the mirror never sets runLiveByConv - that flag means
      // "THIS client owns the initiating NDJSON stream", and setting
      // it here would trip the dual-path guard above against the
      // mirror's own subsequent frames.
      if (ev.type === 'text' && ev.text) {
        st.setStatus(key, 'thinking')
        // A newer socket delta can beat the response containing the gap.
        // Insert before that suffix instead of appending out of order.
        let suffix = 0
        if (seq !== undefined) {
          if (recovering) {
            for (const [n, length] of textLengths) if (n > seq) suffix += length
          }
          textLengths.set(seq, ev.text.length)
        }
        st.appendTextDelta(key, curId, ev.text, suffix)
      } else if (ev.type === 'tool_start') {
        st.setStatus(key, 'running-tool')
        st.startToolCall(key, curId, ev.call_id ?? '', ev.name ?? 'tool', ev.args)
        if (writeTape) {
          const chunk = tapeChunkForEvent(ev)
          if (chunk) st.appendTape(key, chunk)
        }
        if (!answered && (ev.name === 'ask_user' || ev.name === 'ask_round')) {
          const a = (ev.args ?? {}) as {
            question?: string
            options?: Array<{ label: string; description?: string }>
            questions?: unknown
          }
          st.setPendingQuestion({
            callId: ev.call_id ?? '',
            question: a.question ?? '',
            options: normalizeAskOptions(a.options),
            // #1456: an ask_round frame carries the round rows.
            ...(ev.name === 'ask_round'
              ? { round: normalizeRoundQuestions(a.questions) }
              : {}),
            convKey: key,
          })
        }
        if (!answered && ev.name === 'exit_plan') {
          const a = (ev.args ?? {}) as { plan?: string }
          st.setPendingPlanApproval({
            callId: ev.call_id ?? '',
            plan: a.plan ?? '',
            convKey: key,
            // #1245: stamp the frame's tape sequence so a later tape
            // drain replaying an older set cannot overwrite this live
            // card (syncTapeGate's both-known rejection), plus the
            // frame's backend epoch - the sequence guard is only
            // valid within one epoch (epoch scoping, #1245).
            ...(typeof seq === 'number' ? { tapeSeq: seq } : {}),
            ...(liveEpoch ? { tapeEpoch: liveEpoch } : {}),
          })
        }
      } else if (ev.type === 'tool_progress') {
        if (ev.chunk) {
          st.appendToolOutput(key, curId, ev.call_id ?? '', ev.chunk)
          if (writeTape) {
            const chunk = tapeChunkForEvent(ev)
            if (chunk) st.appendTape(key, chunk)
          }
        }
      } else if (ev.type === 'tool_result') {
        if (ev.call_id) answeredCalls.add(ev.call_id)
        st.finishToolCall(key, curId, ev.call_id ?? '', ev.result, ev.duration_ms)
        if (writeTape) {
          const chunk = tapeChunkForEvent(ev)
          if (chunk) st.appendTape(key, chunk)
        }
        if (ev.name === 'ask_user' || ev.name === 'ask_round') {
          st.setPendingQuestion((q) => (q && q.callId === ev.call_id ? null : q))
        }
        if (ev.name === 'exit_plan') {
          st.setPendingPlanApproval((p) => (p && p.callId === ev.call_id ? null : p))
        }
      } else if (ev.type === 'thinking') {
        if (writeTape) {
          const chunk = tapeChunkForEvent(ev)
          if (chunk) st.appendTape(key, chunk)
        }
      } else if (ev.type === 'say') {
        // #1182 review: a say event carries the run's spoken briefing;
        // capture it on the mirrored placeholder so say-only output has
        // a body before terminal reconciliation - WITHOUT starting any
        // audio (the initiating client owns the voice; a mirrored
        // briefing is captured silently, like the store's setSay).
        // The placeholder must carry the narration-silence marker in
        // the same step: a say-only mirror leaves no streaming status,
        // but a LATE text frame would arm ChatPanel's narration on this
        // row - the wrapper registers the marker atomically.
        if (curId === null) curId = st.appendMirroredAssistantPlaceholder(key)
        st.setSay(key, curId, ev.text ?? '')
        if (writeTape) {
          const chunk = tapeChunkForEvent(ev)
          if (chunk) st.appendTape(key, chunk)
        }
      } else if (ev.type === 'approval_request' && !answered) {
        st.setStatus(key, 'running-tool')
        st.startToolCall(key, curId, ev.call_id ?? '', ev.name ?? 'tool', ev.args)
        st.setPendingApproval({
          callId: ev.call_id ?? '',
          tool: ev.name ?? 'tool',
          args: (ev.args ?? {}) as Record<string, unknown>,
          convKey: key,
          // #1245: stamp the frame's tape sequence (same guard as the
          // plan-lane install above) so a replayed older tape set
          // cannot overwrite this live card, plus the frame's backend
          // epoch (epoch scoping, #1245).
          ...(typeof seq === 'number' ? { tapeSeq: seq } : {}),
          ...(liveEpoch ? { tapeEpoch: liveEpoch } : {}),
        })
      } else if (ev.type === 'approval_decision') {
        if (ev.call_id) answeredCalls.add(ev.call_id)
        st.setPendingApproval((a) => (a && a.callId === ev.call_id ? null : a))
      } else if (ev.type === 'note') {
        st.appendRawMessage(key, {
          id: `note-${Date.now()}`,
          role: 'system',
          content: JSON.stringify({ note: ev.text ?? '' }),
        })
      } else if (ev.type === 'user_injected') {
        // #1333 review round 5 (CodeRabbit): the mirror had no injection
        // handling - a peer note delivered mid-run (no local echo exists
        // on this client) rendered only after a reload. Append the
        // labeled row; the queued-echo promotion is the initiating
        // client's path and never mirrors here.
        if (ev.watch_notice && typeof ev.watch_notice === 'object') {
          // #1334: the mirror twin of the initiating client's watch row.
          st.appendRawMessage(key, {
            id: `inj-${ev.id ?? `${key}-${Date.now()}`}`,
            role: 'user',
            content: ev.text ?? '',
            images: ev.images,
            skills: ev.skills,
            meta: { watch_notice: ev.watch_notice },
          })
          const nextId = st.appendMirroredAssistantEmissionAfterUser(key)
          // #1334 review (CodeRabbit, components.tsx:8558): the notice
          // boundary opens a NEW assistant row. textLengths still holds
          // the PREVIOUS row's committed lengths; the catch-up trim
          // (8888-8896) would sum them and eat the new row's text. Clear
          // the accounting at the boundary: the previous row's committed
          // text is already persisted (restoreTail handles it), and the
          // new row starts fresh. Narration suppression rides the new
          // row's marker (appendMirroredAssistantEmissionAfterUser
          // registers it in the same step).
          if (nextId) { curId = nextId; textLengths.clear() }
        } else if (ev.peer_note && typeof ev.peer_note === 'object') {
          st.appendRawMessage(key, {
            id: `inj-${ev.id ?? `${key}-${Date.now()}`}`,
            role: 'user',
            content: ev.text ?? '',
            images: ev.images,
            skills: ev.skills,
            meta: { peer_note: ev.peer_note },
          })
          // #1333 review round 6 (CodeRabbit): the note row ends the
          // current emission - later text/tool frames must land BELOW
          // it, not append to the mirrored row above. The fresh row
          // carries the narration-silence marker in the same step (the
          // initiating client owns the voice). A null return (buffer
          // does not end with the user row) leaves curId untouched -
          // no empty row is appended.
          // #1334 review (CodeRabbit, components.tsx:8558): same
          // textLengths clearing as the watch-notice branch above - the
          // boundary opens a new row, the catch-up trim must not eat it.
          const nextId = st.appendMirroredAssistantEmissionAfterUser(key)
          if (nextId) { curId = nextId; textLengths.clear() }
        }
      }

    }
    // Restore the row but never flash a gate whose answer already arrived:
    // the call is "answered" once its result or decision is known - from
    // the REST response, the socket-buffered tools, or a live frame that
    // already ran through applyEvent.
    const answeredCallIds = (events: AgentTapeEvent[]) => {
      const answered = new Set<string>(answeredCalls)
      for (const event of [...events, ...pendingTools.values()]) {
        if (event.call_id && (event.type === 'tool_result' || event.type === 'approval_decision')) {
          answered.add(event.call_id)
        }
      }
      return answered
    }
    const flushTools = () => {
      const answered = answeredCallIds([])
      for (const seq of [...pendingTools.keys()].sort((a, b) => a - b)) {
        if (seq > useAgent.getState().tapeContiguousSeq(key) + 1) break
        const event = pendingTools.get(seq)!
        pendingTools.delete(seq)
        applyEvent(event, seq, false, answered.has(event.call_id ?? ''))
      }
    }
    const restoreTail = (events: AgentTapeEvent[], committed: number, stale: boolean) => {
      const answered = answeredCallIds(events)
      for (const event of events) {
        const seq = event.tape_seq
        if (seq === undefined) continue
        if (event.type === 'text' && seq <= committed) {
          liveFrames.add(seq)
        } else if (event.type === 'text' && event.text) {
          applyEvent(event as AgentEvent, seq, true)
        } else if (isToolEvent(event) || (!stale && event.type === 'say' && event.text)) {
          // Prefer the untrimmed socket payload if the response overlaps it.
          const payload = pendingTools.get(seq) ?? (event as AgentEvent)
          applyEvent(payload, seq, true, answered.has(payload.call_id ?? ''))
          pendingTools.delete(seq)
        }
      }
    }
    const offFallback = hubOnFallback((id, tape) => {
      if (id !== conversationId || !tape.running || useAgent.getState().runLiveByConv[key]) return
      noteEpoch(tape.epoch)
      restoreTail(tape.events, tape.persisted_text?.seq ?? 0, false)
    })
    const off = hubOnEvent((frame) => {
      if (frame.conversation_id !== conversationId || useAgent.getState().runLiveByConv[key]) return
      noteEpoch(frame.epoch)
      const event = frame.event as unknown as AgentEvent
      const seq = frame.tape_seq
      if (catchingUp && seq !== undefined && isToolEvent(event) &&
          seq > useAgent.getState().tapeContiguousSeq(key) + 1) {
        pendingTools.set(seq, event)
        activityEpoch++
        return
      }
      applyEvent(event, seq)
      if (pendingTools.size) flushTools()
    })
    // A reconnect after a drop: the hub never replays, so a run that
    // ended while the socket was down would leave a stale thinking
    // status and a half-rendered placeholder. Re-pull the persisted
    // state once per dropped-then-reopened socket (#1182 review).
    //
    // #1182 review round 11 (CodeRabbit, "Cancel the previous
    // reconciliation"): the retry loop's state lives in a GENERATION
    // object, not in per-reconnect locals. A second reconnect before
    // the first attempt's retry succeeded used to replace the
    // cancellation closure, leaving the FIRST loop uncancelled - it
    // kept polling and could write to the old conversation. Every new
    // attempt bumps the generation; a loop whose generation is stale
    // cancels itself (its timer fires into a no-op).
    let reconcileGen = 0
    let cancelRetry: () => void = () => {}
    // #1204 (round 3): true while an attempt's tape+history pair is
    // in flight - the coalesce window above. Cleared at the first line
    // of the read's then/catch, so a finished or retrying attempt
    // never blocks a superseding start.
    let readInFlight = false
    // #1204 (round 3): when the in-flight window opened (performance.now,
    // monotonic). A read that outlives RECONCILE_COALESCE_MAX_MS is
    // presumed HUNG (neither then nor catch ever ran): the coalesce
    // expires and the next start supersedes it - recovery must not
    // dead-lock behind a read that never settles.
    let readStartedMs = 0
    // The active reconcile's cancel handle: the subscription path
    // cancels a still-running attempt before starting its own.
    let activeCancel: (() => void) | null = null
    // #1182 review round 14 (CodeRabbit, "Start two attempts in the
    // retry cancellation test"): the retry timers are OWNED by their
    // attempt. The old single effect-scope handle was overwritten by
    // every scheduling attempt, so a replacement attempt's cancel ran
    // on a stale/null handle and the FIRST attempt's pending timer
    // fired into the shared closure - an extra pull no live loop
    // scheduled. Each attempt keeps its OWN timer set; cancelling an
    // attempt clears every timer that attempt scheduled, and a disposed
    // attempt's late catch never schedules one.
    // #1204 (round 3): the coalesce window bound. Generous on purpose -
    // it must outlast the 15s wake tail (a slow-but-alive read keeps its
    // verdict), while a genuinely hung read is abandoned after 30s.
    const RECONCILE_COALESCE_MAX_MS = 30000
    const startReconcile = () => {
      // #1204 (round 3, CodeRabbit minor): COALESCE, don't supersede.
      // A wake tick (and App's focus/visibility hook can fire several
      // in a burst) used to bump the generation and cancel the attempt
      // this mirror already had in flight - a slow tape+history pair
      // could then be discarded forever (every tick invalidates every
      // result, so a prompt parked on the server was restored only if
      // a read happened to land between ticks; the viewer could never
      // answer a gate it never saw). While an attempt is in flight a
      // new start is a NO-OP: the in-flight read's own verdict (its
      // running:false settles the wake loop; its rows restore the
      // gate) is exactly what a new tick wanted. The coalesce applies
      // ONLY while a read is in flight: an attempt in its retry
      // backoff (tape outage) stays supersable, exactly as before.
      // The unmount and the chat-switch cancel still clear everything
      // through cancelRetry.
      if (activeCancel && readInFlight &&
          performance.now() - readStartedMs < RECONCILE_COALESCE_MAX_MS) return
      reconcileGen += 1
      const gen = reconcileGen
      // Round 14: each attempt owns its OWN timer set - the shared set
      // was cleared by a cancel that ran BEFORE the first attempt's
      // timer was scheduled (the replacement's cancel fired while the
      // first attempt's rejection was still in flight), and the first
      // attempt's timer then fired into the shared closure.
      const myTimers = new Set<ReturnType<typeof setTimeout>>()
      let disposed = false
      const cancel = () => {
        disposed = true
        for (const t of myTimers) clearTimeout(t)
        myTimers.clear()
      }
      activeCancel = cancel
      cancelRetry = () => {
        cancel()
        if (activeCancel === cancel) activeCancel = null
      }
      const s = useAgent.getState()
      if (s.runLiveByConv[key]) {
        // #1204 (round 2): this client owns the live run - the send's
        // own recovery path handles it, so active wake recovery is
        // satisfied; stop the wake loop.
        hubWakeSettled()
        catchingUp = false
        pendingTools.clear()
        return
      }
      // #1182 review round 2: the agent rows only carry SCHEDULED-agent
      // conversations - an interactive run another client started has no
      // row, so the row scan below could settle a still-running
      // interactive chat as idle and drop its live placeholder (later
      // deltas would target a removed id and be lost). The tape poll's
      // `running` covers every run in the conversation (interactive and
      // scheduled), so it is the authoritative completion check.
      // A FAILED tape request is UNKNOWN, not "finished": falling back
      // to the scheduled-agent rows could settle an active interactive
      // run as idle and drop its live placeholder (#1182 review round
      // 3). While the status stays unknown, leave the live state alone
      // rather than guess.
      // #1182 review round 4: the retries run with BACKOFF and do not
      // give up. A bounded retry window (~500 ms) could expire while a
      // run finished during a longer tape outage: the missed `done`
      // never re-triggers reconciliation (the hub never replays and the
      // socket stays open), leaving the chat stuck in `thinking`. So
      // the retry loop continues until the tape answers - every failure
      // is unknown, never a verdict - and the loop is cancelled when
      // the mirror unmounts or the chat switches away.
      const reconcile = (epochAtRequest: number, scheduledGen: number = gen) => {
        // Round 14: the generation check guards BOTH entry points. The
        // retry timer's fire passes the generation it was scheduled in;
        // a replacement attempt bumped reconcileGen while the timer was
        // pending, so the fire is stale - a fire already queued when
        // the clearTimeout ran would otherwise slip through and issue
        // a pull no live loop scheduled (the extra pull the
        // retry-cancellation test pins).
        if (disposed || scheduledGen !== reconcileGen) return
        // `after` is the last consumed sequence, not the next one.
        catchingUp = true
        const after = useAgent.getState().tapeContiguousSeq(key)
        // #1245 round 21 (CodeRabbit): the read's OWN start - the
        // question lane's stale-read guard below compares against it
        // (a stamp taken AFTER the response could never see a live
        // write as newer).
        const readStartedAt = Date.now()
        const pull = getAgentTape(conversationId, after)

        readInFlight = true
        readStartedMs = performance.now()
        // #1455: the reconcile's history read is TAIL-ONLY - the newest
        // TRANSCRIPT_PAGE rows. The buffer merge below (preserveIds /
        // releaseProtected) keeps the window's existing rows by id; the
        // tail rows land at the end. A terminal reconcile's full-transcript
        // need is covered by the same window (the newest rows are the
        // terminal ones); older rows ride in the buffer untouched.
        Promise.all([
          getMessagePage(conversationId, TRANSCRIPT_PAGE),
          pull,
        ])
          .then(async ([rows0, tape]) => {
            readInFlight = false
            if (disposed || gen !== reconcileGen) return
            const st2 = useAgent.getState()
            if (st2.runLiveByConv[key]) {
              catchingUp = false
              pendingTools.clear()
              return
            }
            const stale = epochAtRequest !== activityEpoch
            const currentEpoch = st2.tapeDeliveredSeqs[key]?.epoch
            // Never roll back to an older instance on a late response.
            if (stale && currentEpoch && currentEpoch !== tape?.epoch) {
              reconcile(activityEpoch)
              return
            }
            if (noteEpoch(tape?.epoch) && after > 0) {
              reconcile(activityEpoch)
              return
            }
            const stillRunning = tape?.running ?? st2.agents.some(
              (a) => a.running && a.conversation_id === conversationId,
            )
            let rows = rows0
            if (!stillRunning) {
              // #1204 (round 4, CodeRabbit): the run ENDED between the
              // requests going out and the tape verdict - the parallel
              // history read may predate the run's final persisted
              // rows, and loading it would settle the mirror on a
              // stale transcript. RE-FETCH now that the terminal
              // verdict is in hand; the existing stale-reconciliation
              // guards below (generation, activity epoch) recheck
              // AFTER this fetch and a superseding start aborts it.
              // #1455: the re-fetch is tail-only too - the terminal rows
              // are the newest rows.
              rows = await getMessagePage(conversationId, TRANSCRIPT_PAGE)
              if (disposed || gen !== reconcileGen) return
            }
            const events = tape?.events ?? []
            // restoreTail and pending_question own card state here. A telemetry
            // drain must not open a question before seeing its later answer.
            drainSharedTape(key, events, after, false)
            if (!stillRunning) {
              // Round 4 (CodeRabbit): the fetch window rechecked before
              // the TERMINAL store writes (the settle). The tape drain
              // above stays BEFORE these checks on purpose: its claims
              // are dedup-protected and the stale-epoch retry below
              // re-drains from the moved cursor - skipping the drain
              // here would regress the #1182 catch-up cursor contract.
              // A LOCAL run that started during the fetch means this
              // attempt's verdict is out of date - bail (the send's
              // own path owns the mirror now).
              if (useAgent.getState().runLiveByConv[key]) return
              // A NEWER mirrored run's frame moved the activity epoch
              // during the fetch: this terminal verdict is stale - RE-
              // CONCILE against the new epoch instead of settling.
              if (epochAtRequest !== activityEpoch) {
                reconcile(activityEpoch)
                return
              }
            }
            // Only restore the unpersisted live tail. A finished turn's
            // transcript comes from history, never a replay of old cards.
            // #1229 review round 16: the approval/plan gate hydrates for a
            // mid-run subscriber exactly like the question card.
            const gate = tape?.pending_gate
            // #1245 round 21 (CodeRabbit): the READ's start time - the
            // pull began before the request went out; a post-response
            // stamp could never see a mid-flight install as newer.
            const gateReadStartedAt = readStartedAt
            const liveGateNewer = (st2.pendingApprovals[key] ? (st2.pendingApprovals[key].openedAt ?? Infinity) : 0) > gateReadStartedAt || (st2.pendingPlanApprovals[key] ? (st2.pendingPlanApprovals[key].openedAt ?? Infinity) : 0) > gateReadStartedAt
            if (gate && typeof gate.call_id === 'string' && gate.call_id && !liveGateNewer) {
              // #1245 re-review: the registration's tape sequence rides
              // the card (mirrors the other two recovery lanes).
              const gateTapeSeq = (gate as { tape_seq?: number }).tape_seq
              const seqField = typeof gateTapeSeq === 'number' ? { tapeSeq: gateTapeSeq } : {}
              // #1245 epoch scoping: the snapshot carries the backend
              // epoch - the recovered card rides it so the sequence
              // guard stays epoch-scoped.
              const epochField = tape?.epoch ? { tapeEpoch: tape.epoch } : {}
              if (gate.kind === 'plan') {
                if (st2.pendingPlanApprovals[key]?.callId !== gate.call_id) {
                  st2.setPendingPlanApproval({
                    callId: gate.call_id,
                    plan: ((gate.args ?? {}) as { plan?: string }).plan ?? '',
                    convKey: key,
                    openedAt: gateReadStartedAt,
                    ...seqField,
                    ...epochField,
                  })
                }
              } else if (st2.pendingApprovals[key]?.callId !== gate.call_id) {
                st2.setPendingApproval({
                  callId: gate.call_id,
                  tool: gate.tool ?? 'tool',
                  args: (gate.args ?? {}) as Record<string, unknown>,
                  convKey: key,
                  openedAt: gateReadStartedAt,
                  ...seqField,
                  ...epochField,
                })
              }
            }
            if (stillRunning) {
              // #1204 (round 2): the pull saw the run ALIVE while the
              // wake loop keeps tailing - no signal here; recovery
              // continues by design (see hubWakeSettled's contract).
              const saved = tape?.persisted_text
              const committed = saved && rows.some((row) => row.id === saved.row_id) ? saved.seq : 0
              if (committed && curId && !stale) {
                let prefix = 0
                for (const [seq, length] of textLengths) {
                  if (seq <= committed) {
                    prefix += length
                    textLengths.delete(seq)
                  }
                }
                if (prefix) st2.trimMirroredPrefix(key, curId, prefix)
              }
              restoreTail(events, stale ? 0 : committed, stale)
              flushTools()
            }
            if (stale) {
              reconcile(activityEpoch)
              return
            }
            catchingUp = false
            // #1182 review round 14 (CodeRabbit, "Restore an unanswered
            // question when a client subscribes mid-run"): a client that
            // subscribed while the run was already waiting on ask_user
            // seeded its cursor past the question's tool_start - the
            // question reducer never saw it, the server waits for an
            // answer this client cannot give, and the fresh viewer's
            // status reads idle. The snapshot's pending_question is the
            // hydration source: restore the card (and the running
            // status) WITHOUT replaying a question that already has a
            // result - the backend drops the registration the moment
            // the wait ends, so a null here means answered or never
            // asked.
            const pq = tape?.pending_question
            // #1229 review round 16: a read that began before this
            // client's last question-lane write is stale - skip both
            // the replace and the clear. #1245 round 21 (CodeRabbit):
            // the threshold is the READ's start, not this response's
            // landing time.
            const qReadAt = readStartedAt
            const questionSnapshotStale = (useAgent.getState().questionLaneAt[key] ?? 0) > qReadAt
            if (pq === null) {
              st2.setPendingQuestion((q) => q?.convKey === key ? null : q)
            }
            if (pq && typeof pq.call_id === 'string' && pq.call_id) {
              const a = (pq.args ?? {}) as {
                question?: string
                options?: Array<{ label: string; description?: string }>
                questions?: unknown
              }
              const existing = useAgent.getState().pendingQuestions[key]
              if ((!existing || existing.callId !== pq.call_id) && !questionSnapshotStale) {
                // #1456: a round registration (kind "ask_round")
                // hydrates the round card from its questions.
                const isRound = (pq as { kind?: string }).kind === 'ask_round'
                st2.setPendingQuestion({
                  callId: pq.call_id,
                  question: a.question ?? '',
                  options: normalizeAskOptions(a.options),
                  ...(isRound ? { round: normalizeRoundQuestions(a.questions) } : {}),
                  convKey: key,
                })
              }
            }
            if (stillRunning) {
              // The run continues (or this client owns it): the mirrored
              // rows stay in the buffer, so keep the narration-silence
              // marker aligned with the ids still present.
              const alive = new Set(
                (useAgent.getState().messagesByConv[key] ?? []).map((m) => m.id),
              )
              // #1182 review round 13 (CodeRabbit, "Do not clear another
              // conversation's narration markers" - the live branch):
              // the prune is scoped to THIS conversation's markers -
              // the global list holds markers for every conversation
              // this client mirrors, and filtering it against only the
              // current buffer's ids dropped the OTHER conversations'
              // markers (their rows stay in the buffer, unmarked, and
              // ChatPanel could narrate them). A marker survives while
              // its own row is still present.
              const ownerNowLive = useAgent.getState().mirroredOwnerByConv
              const kept = useAgent.getState().mirroredAssistantIds.filter(
                (id) => ownerNowLive[id] !== key || alive.has(id),
              )
              if (kept.length !== useAgent.getState().mirroredAssistantIds.length) {
                st2.setMirroredAssistantIds(kept)
              }
              // #1182 review round 11 (CodeRabbit, "Preserve the current
              // placeholder when tape reports a live run"): a mirror that
              // received `say` before any status-setting frame holds a
              // marked placeholder while the status is still idle, and
              // the store's running-guard keys on the LOCAL status - a
              // `running:true` snapshot would wholesale-replace the
              // buffer, drop the placeholder, and leave curId pointing
              // at a removed row (every later text/tool update lost).
              // Carry the live mirrored rows across the merge instead.
              // #1455: the reconcile's read is tail-only; when the buffer
              // is already a windowed one the merge keeps it windowed.
              st2.loadHistory(conversationId, rows, {
                preserveIds: kept,
                ...(st2.hasMoreByConv[key] ? { windowed: true } : {}),
              })
              // Merge history before setting a fresh viewer active: the
              // running guard would otherwise reject its initial rows.
              if (pq?.call_id || useAgent.getState().pendingApprovals[key]) st2.setStatus(key, 'running-tool')
              else if (useAgent.getState().statusByConv[key] !== 'running-tool') st2.setStatus(key, 'thinking')
              return
            }
            // A finished run: settle the stale status and drop the
            // placeholder BEFORE the reload - loadHistory replaces the
            // temporary row with the persisted ones, and a later run in
            // this conversation must open a NEW row (streaming into the
            // removed id would be silently dropped).
            // #1182 review round 11 (CodeRabbit, "Do not clear another
            // conversation's narration markers"): the clear is SCOPED to
            // this conversation's markers - another conversation still
            // mirroring a run keeps its silence marker (the global
            // clear used to drop it, and ChatPanel could then narrate
            // that conversation's row).
            resetRow()
            // #1182 review round 13 (CodeRabbit, "Do not clear another
            // conversation's narration markers" - the finished branch):
            // the marker is RETAINED through the streaming-to-idle
            // transition - the narration-silence learning requires the
            // mirror to stay silent across it (the run-end narration
            // effect fires on the same terminal frame with the marker
            // still set; clearing it here let the fallback read speak
            // the mirrored briefing). The clear happens AFTER
            // loadHistory replaced the rows, scoped to markers whose
            // own row is gone - another conversation's marker is never
            // touched (the round-11 scoping stays).
            st2.setStatus(key, 'idle')
            // Idle does not imply success. Older servers may only supply
            // the event slice, with a handoff after the terminal event.
            const outcome = tape?.outcome ?? [...(tape?.events ?? [])].reverse().find(
              (ev) => ev.type === 'done' || ev.type === 'error' || ev.type === 'stopped',
            )
            if (outcome?.type === 'done') st2.setError(key, null)
            else if (outcome?.type === 'error' && outcome.message) st2.setError(key, outcome.message)
            // #1182 review round 11 (CodeRabbit, "Clear pending
            // approvals when reconnect finds a finished run"): the run
            // is over - the conversation's approval cards go with it
            // (the same conversation-scoped cleanup the live terminal
            // handler runs). A mirror that missed the decision AND the
            // terminal frame must not keep showing a gate for a
            // finished run.
            st2.setPendingQuestion((q) => (q && q.convKey === key ? null : q))
            st2.setPendingApproval((a) => (a && a.convKey === key ? null : a))
            st2.setPendingPlanApproval((p) => (p && p.convKey === key ? null : p))
            // #1182 review round 14: the finished verdict's load carries
            // the release - the run ended, the persisted rows replace
            // the mirrored tail, and the marker prune below follows.
            // #1455: the read is tail-only; a windowed buffer stays marked
            // windowed across the settle.
            st2.loadHistory(conversationId, rows, {
              releaseProtected: true,
              ...(st2.hasMoreByConv[key] ? { windowed: true } : {}),
            })
            // #1204 (rounds 2+3): terminal state is reconciled AND the
            // persisted rows have been issued - only NOW does the wake
            // loop's recovery goal count as met (round 3: the settle
            // signal must not precede the terminal restore; a stale
            // loadHistory losing that race would drop the mirrored
            // tail's replacement).
            hubWakeSettled()
          })
          .catch(() => {
            readInFlight = false
            if (disposed || gen !== reconcileGen) return
            // Bounded backoff, unbounded horizon: 250 ms doubling to a
            // 8 s cap, retrying for as long as the tape stays down.
            const attempt = retryCount++
            const delay = Math.min(250 * 2 ** attempt, 8000)
            // Round 14: a disposed attempt never schedules - the guard
            // above only saw the REJECTION's moment; the catch runs a
            // tick later, and a replacement attempt's cancel in between
            // left the dead loop's timer live (the extra pull the
            // retry-cancellation test pins).
            if (disposed) return
            // Round 14: the timer is registered with the attempt's own
            // set - cancelling the attempt clears it (the cancel above).
            const timer = setTimeout(() => {
              myTimers.delete(timer)
              // The fire carries the generation it was scheduled in: a
              // replacement attempt bumped reconcileGen while this
              // timer was pending, so its fire is stale even though
              // the clearTimeout ran - the fire can already be queued.
              reconcile(activityEpoch, gen)
            }, delay)
            myTimers.add(timer)
          })
      }
      let retryCount = 0
      reconcile(activityEpoch)
    }
    // #1182 review round 11 (CodeRabbit, "Reconcile when a conversation
    // is re-subscribed"): a run that finished while this client was
    // UNSUBSCRIBED leaves a stale thinking status and a half-rendered
    // placeholder, and the socket never dropped - the reconnect hook
    // alone never fires. The subscribe ACK (the subscription becoming
    // active, sent on every (re)connect and on a fresh subscribe) is
    // the signal: reconcile then, not only after a drop. The mount
    // itself does NOT reconcile - the mirror is a tail, and a fresh
    // subscribe's ack arrives through the socket moments later.
    const offReconnect = hubOnReconnect(() => startReconcile())
    const offAck = hubOnAck((frame) => {
      if (frame.type === 'subscribed' && frame.conversation_id === conversationId) {
        // #1182 review round 14 (CodeRabbit, "Keep tape sequence IDs scoped
        // to a backend instance"): the ack's epoch is the primary reset
        // signal - a subscribe answered by a DIFFERENT backend instance
        // (a restart) means this client's cursors are meaningless against
        // the new instance's sequences; reset both before the reconcile
        // so its first drain pulls the retained tape from the start.
        noteEpoch(frame.epoch)
        startReconcile()
      }
    })
    return () => {
      curId = null
      off()
      offFallback()
      offReconnect()
      offAck()
      cancelRetry()
      // The subscription follows the open chat: leaving the conversation
      // unsubscribes it (the socket itself stays for the next chat).
      hubUnsubscribe(conversationId)
    }
  }, [conversationId])
  return null
}

/** Scheduled-run fallback while the subscription is unavailable. Once
 * acknowledged, the socket owns live updates; only mode sync continues. */
export function AgentChatLiveFollow() {
  const conversationId = useAgent((s) => s.conversationId)
  const agents = useAgent((s) => s.agents)
  const running =
    conversationId !== null &&
    agents.some((a) => a.running && a.conversation_id === conversationId)
  useEffect(() => {
    if (!running || conversationId === null) return
    let alive = true
    const key = String(conversationId)
    const applyMode = (mode?: 'ask' | 'plan' | 'full') => {
      if (!mode || !alive) return
      useAgent.getState().setAccessMode(mode)
      window.dispatchEvent(new CustomEvent('yaah-access-mode-changed', { detail: { mode } }))
    }
    const drainTape = async (final = false) => {
      if (!final && hubIsSubscribed(conversationId)) {
        const mode = await syncAgentMode(conversationId, useAgent.getState().accessMode)
        applyMode(mode.pendingMode)
        return
      }
      let after = useAgent.getState().tapeContiguousSeq(key)
      let res = await getAgentTape(conversationId, after, useAgent.getState().accessMode)
      if (!alive && !final) return
      if (useAgent.getState().noteTapeEpoch(key, res.epoch) && after > 0) {
        after = 0
        res = await getAgentTape(conversationId, after, useAgent.getState().accessMode)
        if (!alive && !final) return
      }
      applyMode(res.pendingMode)
      if (useAgent.getState().runLiveByConv[key]) return
      deliverFallback(conversationId, res)
      drainSharedTape(key, res.events, after)
      // Run over: the final pull must still have cleared any card the run
      // left behind (the tape's closing events do this; belt-and-braces).
      if (!res.running) {
        useAgent.getState().setPendingQuestion((q) =>
          q && q.convKey === String(conversationId) ? null : q,
        )
      }
    }
    // #1455: the live-follow poll fetches TAIL-ONLY (the newest
    // TRANSCRIPT_PAGE rows) - the win that matters while a run streams.
    // The load is a MERGE (preserveIds): the store's reuse pass keeps the
    // window's existing rows by id, and the tail rows append at the end -
    // the user's scroll-up window never shrinks (no buffer-trim logic).
    // The final pull (unmount) keeps the same shape: a windowed buffer is
    // re-armed as windowed; the windowed flag is absent for full loads so
    // the store leaves the mark untouched.
    const pull = (final = false) =>
      getMessagePage(conversationId, TRANSCRIPT_PAGE)
        .then((rows) => {
          const st = useAgent.getState()
          if ((!alive && !final) || st.runLiveByConv[key]) return
          const preserveIds = st.mirroredAssistantIds.filter((id) => st.mirroredOwnerByConv[id] === key)
          const hasMore = st.hasMoreByConv[key] ?? false
          st.loadHistory(conversationId, rows, {
            preserveIds,
            ...(hasMore ? { windowed: true } : {}),
          })
        })
        .catch(() => {})
    void pull()
    void drainTape().catch(() => {})
    const t = window.setInterval(() => {
      if (!hubIsSubscribed(conversationId)) void pull()
    }, 2500)
    const tapeTimer = window.setInterval(() => void drainTape().catch(() => {}), 500)
    return () => {
      alive = false
      window.clearInterval(t)
      window.clearInterval(tapeTimer)
      void pull(true)
      void drainTape(true).catch(() => {})
    }
  }, [running, conversationId])
  return null
}

// #1139: the #296 fire-speech feature (AgentSayWatcher, the say ledger,
// and the parked-briefing holds) is REMOVED. Scheduled fires never speak;
// the briefing text still reaches the pinned chat as readable text through
// the tape relay. Interactive chat read-aloud is untouched.






/** One settings group: mono micro-label header, hairline frame, compact
 *  body. Cards are flat (no fill, no shadow) — hairlines do the grouping. */











// ---------------------------------------------------------------- chat

/** Message images are data URLs while live (just sent) and backend rel
 *  paths once loaded from history — render either. */
const imageSrc = (img: string) => {
  if (img.startsWith('data:')) return img
  if (img.startsWith('remote-image:')) {
    const [, hostId, ...parts] = img.split(':')
    return remoteDeviceImageUrl(hostId, parts.join(':'))
  }
  return imageUrl(img)
}

/** Compact token readout: 43,251 -> "43.3k" (sub-k values stay exact). */
function fmtTok(n: number): string {
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`
  return String(n)
}

/** (The context bar's color ramp lives in contextFillClass, next to
 *  ContextChip — threshold-aware, not window-fraction based.) */

/** Access-mode dropdown for the composer toolbar: ask / plan / full, each
 *  with a one-line description. Writes through to config so the backend's
 *  next tool call is gated under the new mode (the gate re-reads config
 *  per call — live for running turns). Ask is the default; plan blocks
 *  edits; full runs unsandboxed. */
function AccessModeControl() {
  const accessMode = useAgent((s) => s.accessMode)
  const setAccessMode = useAgent((s) => s.setAccessMode)
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const meta: Record<AccessMode, { short: string; label: string; desc: string; dot: string }> = {
    ask: {
      short: 'ask',
      label: 'Ask first',
      desc: 'Edits and shell commands prompt before running',
      dot: 'bg-amber-400',
    },
    plan: {
      short: 'plan',
      label: 'Plan',
      desc: 'Read-only — the agent plans, never edits',
      dot: 'bg-sky-400',
    },
    full: {
      short: 'full',
      label: 'Full access',
      desc: 'Tools run without confirmation',
      dot: 'bg-zinc-400',
    },
  }
  const m = meta[accessMode]
  const save = (mode: AccessMode) => {
    setAccessMode(mode)
    setOpen(false)
    updateConfig({ access_mode: mode })
      .then(() => {
        // Other windows follow live changes via this event (App.tsx).
        window.dispatchEvent(
          new CustomEvent('yaah-access-mode-changed', { detail: { mode } }),
        )
      })
      .catch(() => {
        // Revert on failure so the chip never lies about the real mode.
        setAccessMode(accessMode)
      })
  }
  // Click-outside closes the menu.
  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [open])
  return (
    <div ref={ref} className="relative">
      <button
        className="imp-mode-trigger"
        title="Access mode — what the agent may do without asking"
        aria-label="Access mode"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        <span className={`inline-block h-1.5 w-1.5 rounded-full ${m.dot}`} />
      </button>
      {open && (
        <div className="absolute bottom-9 left-0 z-20 w-64 rounded   bg-zinc-900 py-1 shadow-lg">
          {(Object.keys(meta) as AccessMode[]).map((mode) => (
            <button
              key={mode}
              className="flex w-full items-start gap-2 px-3 py-1.5 text-left hover:bg-zinc-800/60"
              onClick={() => save(mode)}
            >
              <span className={`mt-1 inline-block h-1.5 w-1.5 shrink-0 rounded-full ${meta[mode].dot}`} />
              <span className="min-w-0">
                <span className="block text-xs text-zinc-200">{meta[mode].label}</span>
                <span className="block text-[10px] leading-snug text-zinc-500">{meta[mode].desc}</span>
              </span>
              {mode === accessMode && (
                <svg className="ml-auto mt-1 shrink-0 text-blue-400" width="10" height="10" viewBox="0 0 10 10" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M1.5 5.5l2.5 2.5 4.5-5.5" />
                </svg>
              )}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

/** The status strip's git cluster: the workspace's branch chip (click =
 *  branch dropdown, picking one checks the ONE workspace tree out on it)
 *  + the sync readout (local/origin hashes, ahead/behind). Hidden entirely
 *  for non-repos.
 *
 *  Composer-condensation round: pass openUp={false} when the cluster sits
 *  on the composer card's TOP edge — the dropdown then opens DOWNWARD
 *  below the chip instead of upward off the app floor. The dirty dot is
 *  retired: the tooltip already carries the changed/untracked counts, and
 *  the amber dot read as a second working indicator beside the status
 *  line.
 *
 *  #361/#363: one tree, no per-chat branch identity. The checkout goes to
 *  the branch-select endpoint — a plain git checkout of the workspace, no
 *  stored state — and lands in the conversation as a synthetic tool row.
 *  Checkout is disabled while the agent is mid-turn. */
export function GitChipCluster({
  info,
  streaming,
  conversationId,
  onCommandDone,
  openUp = true,
}: {
  info: GitInfo | null
  streaming: boolean
  conversationId: number | null
  onCommandDone: () => void
  /** true = the app-floor strip (menu opens upward, default). false = the
   *  composer's top edge — the menu drops below the chip, right-aligned. */
  openUp?: boolean
}) {
  const [menuOpen, setMenuOpen] = useState(false)
  const [branches, setBranches] = useState<string[]>([])
  const [branchesLoaded, setBranchesLoaded] = useState(false)
  const [busyCheckout, setBusyCheckout] = useState(false)
  const [copied, setCopied] = useState<'local' | 'remote' | null>(null)
  const wrapRef = useRef<HTMLSpanElement>(null)
  const appendRawMessage = useAgent((s) => s.appendRawMessage)
  // Flip downward-opening menu upward when there isn't enough room below the
  // trigger (many branches, window too short). Re-measured fresh each open.
  const [flipUp, setFlipUp] = useState(false)
  // Scrollport max-height override (CSS px, null = use default max-h-56).
  // When the full menu doesn't fit on either side, cap the list height to
  // the available space so entries don't lie outside the viewport.
  const [listCapPx, setListCapPx] = useState<number | null>(null)

  // Fresh branch list per conversation; never reuse across sessions.
  useEffect(() => {
    setBranches([])
    setBranchesLoaded(false)
    setMenuOpen(false)
  }, [conversationId])
  // Close resets the list cap so next open re-measures.
  useEffect(() => {
    if (!menuOpen) setListCapPx(null)
  }, [menuOpen])
  // Click-outside closes the checkout dropdown.
  useEffect(() => {
    if (!menuOpen) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setMenuOpen(false)
      }
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [menuOpen])

  if (!info) return null

  // #333: a remote host that cannot be reached is an explicit state —
  // the chip says so instead of the whole cluster silently vanishing.
  if (info.offline) {
    return (
      <span
        className="inline-flex shrink-0 items-center gap-1 rounded   border-amber-700/60 bg-amber-950/40 px-1.5 py-0.5 font-mono text-[10px] text-amber-300"
        title="The workspace's remote host is unreachable — git state unavailable"
      >
        host offline
      </span>
    )
  }

  const lockMutations = streaming || busyCheckout

  // #361: the chip is the ONE workspace tree's checked-out branch
  // (info.branch); the dropdown's checkout moves that tree.

  const openMenu = () => {
    setMenuOpen((o) => {
      if (!o && wrapRef.current) {
        const rect = wrapRef.current.getBoundingClientRect()
        // Full menu estimate: max-h-56 (224px) + heading + outer padding
        // (~32px: py-1 = 8px, heading ~24px). getBoundingClientRect values
        // are in zoomed CSS pixels (UiScale), so multiply the estimate by
        // zoom to compare against window.innerHeight (unzoomed).
        const zoom = parseFloat(document.getElementById('root')?.style.zoom ?? '') || 1
        const estimatedHeight = (224 + 32) * zoom
        const below = window.innerHeight - rect.bottom
        const above = rect.top
        const HEADING_PX = 32 // heading + outer py-1, in CSS px (unzoomed)
        // When the full menu fits on one side, go that way. When neither
        // fits, pick the side with more room — cap the scrollport to the
        // available space so entries don't lie outside the viewport.
        if (below >= estimatedHeight) {
          setFlipUp(false)
          setListCapPx(null)
        } else if (above >= estimatedHeight) {
          setFlipUp(true)
          setListCapPx(null)
        } else {
          const chosenUp = above > below
          setFlipUp(chosenUp)
          const available = (chosenUp ? above : below) - HEADING_PX * zoom
          setListCapPx(Math.max(50, Math.round(available / zoom)))
        }
      }
      return !o
    })
    if (!branchesLoaded && conversationId !== null) {
      getGitBranches(conversationId)
        .then((r) => {
          setBranches(r.branches)
          setBranchesLoaded(true)
        })
        .catch(() => {})
    }
  }

  const run = async (branch: string) => {
    if (conversationId === null || busyCheckout) return
    setBusyCheckout(true)
    try {
      // #361: a plain checkout of the ONE workspace tree; git's own
      // refusals arrive as the error. Trace row kept so the action shows
      // in the transcript.
      const res = await selectConversationBranch(conversationId, branch)
      const callId = `ui-checkout-${Date.now()}-${Math.floor(Math.random() * 1e6)}`
      appendRawMessage(String(conversationId), {
        id: callId,
        role: 'tool',
        content: JSON.stringify(res),
        toolCalls: [{ id: callId, name: 'git checkout', args: { branch }, result: res }],
      })
    } catch {
      // HTTP-level failure (backend down/restarting): the banner owns that.
    } finally {
      setBusyCheckout(false)
      onCommandDone()
    }
  }

  const copyHash = (h: string, which: 'local' | 'remote') => {
    navigator.clipboard
      ?.writeText(h)
      .then(() => {
        setCopied(which)
        window.setTimeout(() => setCopied(null), 1200)
      })
      .catch(() => {})
  }

  // #350 sync readout: two hashes, each colored by its own divergence.
  // local = the checked-out branch's tip (neutral); upstream = its
  // upstream tip (blue when ahead of local, red when behind or diverged,
  // zinc in sync; unrelated histories stay zinc - no color claim we
  // cannot back). The counters keep magnitude.
  const upColor =
    info.behind > 0 ? 'text-red-400' : info.ahead > 0 ? 'text-blue-400' : 'text-zinc-400'
  const sep = <span className="px-0.5 text-zinc-700">·</span>
  type HashSlot = { which: 'local' | 'remote'; label: string; hash: string; title: string | null; color: string }
  const slots: HashSlot[] = [
    info.local_hash && {
      which: 'local' as const,
      label: 'local',
      hash: info.local_hash,
      title: copied === 'local' ? null : `local — copy ${info.local_hash}`,
      color: 'text-zinc-400',
    },
    info.remote_hash && {
      which: 'remote' as const,
      label: 'origin',
      hash: info.remote_hash,
      title: copied === 'remote' ? null : `${info.upstream ?? 'upstream'} — copy ${info.remote_hash}`,
      color: upColor,
    },
  ].filter((s): s is HashSlot => Boolean(s))

  return (
    <span ref={wrapRef} className="relative flex min-w-0 items-end gap-2">
      {/* The workspace's branch: the ONE tree's checked-out branch.
          Click = dropdown; picking a branch checks the workspace out. */}
      <button
        className="flex shrink-0 items-center gap-1 rounded   bg-zinc-800/60 px-1.5 py-0.5 font-mono text-[10px] text-zinc-300 hover:border-zinc-500"
        title={
          info.dirty
            ? `Workspace branch. ${info.changed} changed file${info.changed === 1 ? '' : 's'} (${info.untracked} untracked). Click to switch branch.`
            : 'Workspace branch — click to switch'
        }
        aria-label="Workspace branch; switch branch"
        aria-expanded={menuOpen}
        onClick={openMenu}
      >
        <span className="min-w-0 max-w-[10rem] truncate">{info.branch}</span>
        <svg width="8" height="8" viewBox="0 0 8 8" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" aria-hidden="true">
          <path d="M1.5 3l2.5 2.5L6.5 3" />
        </svg>
      </button>

      {/* checkout dropdown — opens upward off the app floor (default) or
          downward from the composer's top edge (openUp=false) */}
      {menuOpen && (
        <div
          className={`absolute z-30 w-56 rounded   bg-zinc-900 py-1 shadow-[0_20px_25px_-5px_rgba(0,0,0,0.1),0_8px_10px_-6px_rgba(0,0,0,0.1)] ${openUp || flipUp ? 'bottom-full left-0 mb-1' : 'left-0 top-full mt-1'}`}
        >
          <div className="px-3 pb-1 pt-1.5 font-mono text-[10px] uppercase tracking-wider text-zinc-600">
            branches
          </div>
          <div
            className="overflow-auto"
            style={listCapPx !== null ? { maxHeight: `${listCapPx}px` } : { maxHeight: '14rem' }}
          >
            {branches.length === 0 && (
              <div className="px-3 py-1.5 font-mono text-[11px] text-zinc-600">
                {branchesLoaded ? 'no local branches' : 'loading…'}
              </div>
            )}
            {branches.map((b) => (
              <button
                key={b}
                disabled={lockMutations}
                className={`flex w-full items-center gap-2 px-3 py-1 text-left font-mono text-[11px] hover:bg-zinc-800/60 ${
                  b === info.branch ? 'text-zinc-200' : 'text-zinc-400'
                } ${lockMutations ? 'cursor-not-allowed opacity-40' : ''}`}
                onClick={() => {
                  setMenuOpen(false)
                  if (b !== info.branch) run(b)
                }}
              >
                <span className="w-3 shrink-0 text-blue-400">{b === info.branch ? '✓' : ''}</span>
                <span className="truncate">{b}</span>
              </button>
            ))}
          </div>
          {lockMutations && (
            <div className="  px-3 py-1 font-mono text-[10px] text-zinc-600">
              {busyCheckout ? 'git is running…' : 'agent is working — wait for the turn to end'}
            </div>
          )}
        </div>
      )}
      {/* Sync readout (#350): two short hashes — the checked-out branch's
          tip, its upstream's tip — click = copy,
          each colored by its own divergence; directional sync indicator
          between hashes (#387): → when ahead (push rightward), ← when
          behind (pull leftward), both when diverged, dot when in sync. */}
      <span className="flex shrink-0 items-end font-mono text-[10px] text-zinc-400">
        {slots.map(({ which, label, hash, title, color }, idx) => (
          <Fragment key={which}>
            {idx > 0 && (
              info.ahead === 0 && info.behind === 0
                ? sep
                : (
                    <span className="mx-1 flex items-center gap-0.5">
                      {info.behind > 0 && <span>←{info.behind}</span>}
                      {info.ahead > 0 && <span>→{info.ahead}</span>}
                    </span>
                  )
            )}
            <span className="flex flex-col items-center leading-tight">
              <span className="text-[9px] leading-none tracking-wide text-zinc-500">{label}</span>
              <button
                className={`${color} hover:text-zinc-200`}
                title={title ?? 'copied'}
                onClick={() => copyHash(hash!, which)}
              >
                {copied === which ? '✓' : hash!.slice(0, 7)}
              </button>
            </span>
          </Fragment>
        ))}
      </span>

    </span>
  )
}

/** Context thresholds for the status-strip bar (mirrors the backend):
 *  - the "dumb zone": past ~120k tokens model quality measurably degrades
 *    on most families, independent of the hard window. */
const DUMB_ZONE_TOKENS = 120_000

/** Stepped color for the token-count text — distinct bands, no gradient:
 *  blue (send-button blue) under 100k, yellow past 100k, orange past 120k
 *  (the dumb zone), red past 200k. */
function tokenCountColor(tokens: number): string {
  if (tokens >= 200_000) return 'text-red-500'
  if (tokens >= DUMB_ZONE_TOKENS) return 'text-orange-500'
  if (tokens >= 100_000) return 'text-yellow-500'
  return 'text-blue-600'
}

/** Context readout (composer meta row): the bare token count, color-stepped
 *  by the bands above, no dial, no units. The circular dial was retired
 *  (composer-condensation round): the count plus its tooltip carry what the
 *  dial knew — the 120k dumb-zone guidance and the billed cost. Nothing
 *  renders until the first turn completes (the count comes from the API's
 *  usage report). */
export function DetachedProcessesChip() {
  const [open, setOpen] = useState(false)
  const [rows, setRows] = useState<DetachedProcess[]>([])
  // Each stop tracks its own PID so stops stay independent: clicking stop on
  // B while A runs disables only B, and when A finishes it clears only A.
  // A single "busy" flag would clear whichever stop last started.
  const [busyPids, setBusyPids] = useState<Set<number>>(new Set())
  const [error, setError] = useState<string | null>(null)
  const wrapRef = useRef<HTMLSpanElement>(null)
  // The chip polls every 2-10s AND refreshes after a stop. A stop's refresh
  // can return before the still-running poll, so an older response must never
  // overwrite the newer one and restore a process the user just stopped. The
  // latest request id stamps each poll; a response is dropped when its stamp
  // no longer matches (a ref, so refresh stays stable across render updates).
  const reqIdRef = useRef(0)

  const refresh = useCallback(async () => {
    const me = ++reqIdRef.current
    try {
      const r = await listProcesses()
      if (me !== reqIdRef.current) return // stale poll, drop it
      setRows(r.processes)
    } catch {
      /* transient backend hiccup - the poll retries */
    }
  }, [])

  // One poll, faster while the popover is open. The chip needs a count even
  // when closed (so the user can see something is running), but a 2s tick
  // running forever would be noise against the backend; 10s while closed,
  // 2s while the list is on screen.
  useEffect(() => {
    void refresh()
    const t = window.setInterval(() => void refresh(), open ? 2000 : 10000)
    return () => window.clearInterval(t)
  }, [open, refresh])

  // Click-outside closes the popover (GitChipCluster precedent).
  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [open])

  const stop = async (pid: number) => {
    setBusyPids((p) => new Set(p).add(pid))
    setError(null)
    try {
      await stopProcess(pid)
    } catch (e) {
      // The route refuses an unrecorded PID with a 400; surface why rather
      // than silently leaving the row on screen.
      setError((e as Error).message.replace(/^\d+:\s*/, ''))
    } finally {
      setBusyPids((p) => {
        const next = new Set(p)
        next.delete(pid)
        return next
      })
      // Invalidate any in-flight poll so this post-stop refresh wins, and a
      // stale poll cannot restore a just-stopped row.
      reqIdRef.current += 1
      void refresh()
    }
  }

  // The chip is invisible when nothing is running: a permanent "0 processes"
  // badge would be decoration, not information.
  if (rows.length === 0) return null

  return (
    <span ref={wrapRef} className="relative flex items-center">
      <button
        className="flex shrink-0 items-center gap-1 rounded border border-zinc-700 bg-zinc-800/60 px-1.5 py-0.5 font-mono text-[10px] text-zinc-300 hover:border-zinc-500"
        title={`${rows.length} detached process${rows.length === 1 ? '' : 'es'} started by YAAH - click for the list`}
        aria-label="Detached processes; open the list"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
      >
        <span className="inline-block h-1.5 w-1.5 rounded-full bg-emerald-500" />
        <span>{rows.length}</span>
      </button>

      {open && (
        <div className="absolute bottom-full right-0 z-30 mb-1 w-80 rounded border border-zinc-700 bg-zinc-900 py-1 shadow-xl">
          <div className="px-3 pb-1 pt-1.5 font-mono text-[10px] uppercase tracking-wider text-zinc-600">
            detached processes
          </div>
          {error && (
            <div className="px-3 py-1 text-[10px] leading-relaxed text-red-400">{error}</div>
          )}
          <div className="overflow-auto" style={{ maxHeight: '16rem' }}>
            {rows.map((p) => (
              <div key={p.pid} className="px-3 py-1.5">
                <div className="flex items-center gap-2">
                  <span
                    className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${
                      p.alive ? 'bg-emerald-500' : 'bg-zinc-600'
                    }`}
                  />
                  <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-zinc-300" title={p.command}>
                    {p.command}
                  </span>
                  <span className="shrink-0 font-mono text-[10px] text-zinc-600">{p.pid}</span>
                  <button
                    className="shrink-0 rounded border border-zinc-700 px-1.5 py-0.5 font-mono text-[10px] text-zinc-400 hover:border-red-700 hover:text-red-300 disabled:opacity-40"
                    disabled={busyPids.has(p.pid)}
                    onClick={() => void stop(p.pid)}
                    title="Stop this process and its whole tree"
                  >
                    {busyPids.has(p.pid) ? 'stopping' : 'stop'}
                  </button>
                </div>
                <div className="truncate pl-3.5 font-mono text-[10px] text-zinc-600" title={p.log_path}>
                  log: {p.log_path}
                </div>
              </div>
            ))}
          </div>
          <div className="px-3 pb-1 pt-1 text-[10px] leading-relaxed text-zinc-600">
            Only processes this YAAH backend started are listed. A detached
            process outlives a restart, so it can keep running without
            appearing here.
          </div>
        </div>
      )}
    </span>
  )
}

export function ContextChip({ info }: { info: { tokens: number; window: number | null; model: string | null; cost: number | null; spend?: { spent: number | null; ceiling: number | null; estimated: boolean } | null } | undefined }) {
  if (!info) return null
  // Cost display: authoritative billed amount from OpenRouter. Shows
  // nothing (no fake $0.00) when the provider doesn't report cost.
  const showCost = info.cost !== null && info.cost > 0
  // #1342: the spend chip - "162k / 200k" while the run lives, the same
  // spent-vs-budget line after it ends. A chat with no ceiling has no
  // slice: the chip stays hidden (unset means the dial does not exist).
  const spend = info.spend
  const showSpend = !!(spend && spend.ceiling)
  return (
    <span
      className={`font-mono text-[10px] ${tokenCountColor(info.tokens)}`}
      // The "120k" figure below must stay in sync with DUMB_ZONE_TOKENS.
      title={[
        'Context size — the recommended max tracker.',
        'Starting a new chat is recommended before this passes ~120k: past that, model behavior degrades and token usage climbs.',
        showCost ? `Session cost: $${info.cost!.toFixed(4)}` : undefined,
        showSpend
          ? `Spend: ${fmtTok(spend!.spent ?? 0)} of ${fmtTok(spend!.ceiling!)} tokens`
            + (spend!.estimated ? ' (estimated)' : '')
          : undefined,
      ].filter(Boolean).join('\n')}
    >
      {fmtTok(info.tokens)}
      {showCost && (
        <span className="ml-1 text-emerald-400">
          (${info.cost!.toFixed(4)})
        </span>
      )}
      {showSpend && (
        <span className="ml-1 text-sky-400">
          {fmtTok(spend!.spent ?? 0)}/{fmtTok(spend!.ceiling!)}
          {spend!.estimated ? '~' : ''}
        </span>
      )}
    </span>
  )
}

export /**
 * Draft destination picker (issue #90): keep the next chat's destination
 * directly selectable while preserving its draft-local pin until first send.
 * Disappears once the chat is saved — the sidebar grouping takes over.
 */
function DraftDestinationCard() {
  const workspace = useAgent((s) => s.workspace)
  const draftDestination = useAgent((s) => s.draftDestination)
  const pinDraftDestination = useAgent((s) => s.pinDraftDestination)
  const devices = useRemote((s) => s.devices)
  const [rows, setRows] = useState<WorkspaceRow[]>([])
  const [remoteAdd, setRemoteAdd] = useState(false)
  const [remotePath, setRemotePath] = useState('')
  const [err, setErr] = useState<string | null>(null)

  // The live destination: pinned value, else the active workspace ('' =
  // Default, the no-root pseudo-workspace).
  const dest = draftDestination ?? workspace
  const destRef = useRef(dest)
  destRef.current = dest
  useEffect(() => {
    let cancelled = false
    const load = parseNsWorkspace(dest) ? listWorkspaces() : listLocalWorkspaces()
    load
      .then((r) => {
        if (!cancelled) setRows(r)
      })
      .catch(() => {
        if (!cancelled) setRows([])
      })
    return () => {
      cancelled = true
    }
  }, [dest, devices])

  const pick = (path: string) => {
    if (path.startsWith('remote:')) {
      const hostId = parseNsWorkspace(path)?.hostId
      const device = devices.find((item) => item.host_id === hostId)
      if (!device || device.status !== 'online') {
        setErr('Reconnect this device in the sidebar before using its workspace.')
        return
      }
    }
    if (path === dest) {
      pinDraftDestination(path)
      return
    }
    pinDraftDestination(path)
    setErr(null)
  }

  const addFolder = async () => {
    if (parseNsWorkspace(dest)) {
      setRemoteAdd(true)
      return
    }
    try {
      const { invoke } = await import('@tauri-apps/api/core')
      const picked = await invoke<string | null>('pick_workspace')
      if (picked) {
        await addWorkspace(picked).catch(() => null)
        pick(picked)
        setRows((current) => current.some((w) => w.path === picked)
          ? current
          : [...current, { id: -1, path: picked, label: wsBasename(picked), last_opened_at: null, exists: true, conversation_count: 0 }])
      }
    } catch {
      setErr('Folder picking needs the desktop app.')
    }
  }

  const addRemote = async () => {
    const path = remotePath.trim()
    const ownerId = parseNsWorkspace(dest)?.hostId
    const device = devices.find((item) => item.host_id === ownerId)
    if (!path || !ownerId || device?.status !== 'online') {
      setErr('Reconnect this device before adding a workspace to it.')
      return
    }
    const namespacedPath = nsWorkspace(ownerId, path)
    try {
      await addWorkspace(namespacedPath, ownerId)
      pick(namespacedPath)
      setRows((current) => current.some((w) => w.path === namespacedPath)
        ? current
        : [...current, { id: -1, path: namespacedPath, label: wsBasename(path), last_opened_at: null, exists: true, conversation_count: 0, owner_id: ownerId, device_status: 'online' }])
      setRemoteAdd(false)
      setRemotePath('')
    } catch (e) {
      setErr(errorMessage(e).replace(/^\d+:\s*/, ''))
    }
  }

  const destinationInRows = rows.some((w) => w.path === dest)

  // Draft branch chip: the destination workspace's checked-out branch,
  // click = dropdown, picking one checks the ONE workspace tree out on
  // it (same truth as the status-strip chip on a saved chat). Local
  // destinations only - the backend refuses remote checkouts, and a
  // remote host's branches are not this machine's to move.
  const [gitBranch, setGitBranch] = useState<string | null>(null)
  const [gitBranches, setGitBranches] = useState<string[]>([])
  const [gitMenuOpen, setGitMenuOpen] = useState(false)
  const [gitBusy, setGitBusy] = useState(false)
  const [gitError, setGitError] = useState<string | null>(null)
  const isLocalDest = dest !== '' && !parseNsWorkspace(dest)

  useEffect(() => {
    let cancelled = false
    destRef.current = dest
    setGitBranch(null)
    setGitBranches([])
    setGitMenuOpen(false)
    setGitError(null)
    if (!isLocalDest) return
    getWorkspaceBranches(dest)
      .then((r) => {
        if (cancelled || destRef.current !== dest) return
        setGitBranch(r.branch)
        setGitBranches(r.branches)
        if (r.error) setGitError(r.error)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [dest, isLocalDest])

  const openGitBranches = () => {
    setGitMenuOpen((open) => !open)
  }

  const checkoutDraftBranch = async (branch: string) => {
    if (!dest || gitBusy) return
    setGitBusy(true)
    setGitError(null)
    try {
      const res = await selectWorkspaceBranch(dest, branch)
      if (destRef.current !== dest) return
      if (!res.ok) {
        setGitError(res.error ?? 'checkout failed')
      } else {
        setGitBranch(branch)
        setGitMenuOpen(false)
      }
    } catch (e) {
      if (destRef.current === dest) {
        setGitError(errorMessage(e).replace(/^\d+:\s*/, ''))
      }
    } finally {
      if (destRef.current === dest) setGitBusy(false)
    }
  }

  return (
    <div className="mx-auto mt-3 w-full max-w-md rounded   bg-zinc-900/60 px-3 py-2">
      <div className="flex items-center gap-2">
        <label htmlFor="draft-destination" className="shrink-0 text-xs text-zinc-400">
          This chat will be saved to
        </label>
        <select
          id="draft-destination"
          aria-label="Save this chat to"
          className="min-w-0 flex-1 truncate rounded   bg-zinc-800 px-2 py-1 text-xs text-zinc-200 focus:border-zinc-500 focus:outline-none"
          value={dest}
          onChange={(e) => pick(e.target.value)}
          title={dest || 'Default (no folder)'}
        >
          <option value="">Default (no folder)</option>
          {dest && !destinationInRows && (
            <option value={dest}>{wsBasename(parseNsWorkspace(dest)?.path ?? dest)}</option>
          )}
          {rows.filter((w) => w.path !== null && (!w.owner_id || w.device_status === 'online')).map((w) => (
            <option key={w.path} value={w.path!}>{w.owner_id ? `${devices.find((d) => d.host_id === w.owner_id)?.name ?? 'Device'} · ${w.label}` : w.label}</option>
          ))}
        </select>
        {isLocalDest && gitBranch && (
          <div className="relative shrink-0">
            <button
              type="button"
              aria-label={`Branch ${gitBranch}; switch branch`}
              title={`⎇ ${gitBranch} — picking a branch checks the workspace out on it`}
              disabled={gitBusy}
              aria-expanded={gitMenuOpen}
              onClick={openGitBranches}
              className="rounded   px-2 py-1 font-mono text-[10px] text-zinc-300 hover:bg-zinc-800 disabled:opacity-50"
            >
              ⎇ <span className="min-w-0 max-w-[10rem] truncate">{gitBranch}</span>
            </button>
            {gitMenuOpen && (
              <div role="menu" aria-label="Git branches" className="absolute right-0 top-full z-30 mt-1 max-h-48 min-w-36 overflow-auto rounded   bg-zinc-900 p-1 shadow-xl">
                {gitBranches.map((branch) => (
                  <button
                    key={branch}
                    type="button"
                    role="menuitem"
                    disabled={gitBusy || branch === gitBranch}
                    onClick={() => void checkoutDraftBranch(branch)}
                    className="flex w-full items-center justify-between gap-2 rounded px-2 py-1 text-left font-mono text-[10px] text-zinc-200 hover:bg-zinc-800 disabled:opacity-50"
                  >
                    <span>{branch}</span><span>{branch === gitBranch ? '✓' : ''}</span>
                  </button>
                ))}
                {gitBranches.length === 0 && <div className="px-2 py-1 text-[10px] text-zinc-500">No local branches</div>}
              </div>
            )}
          </div>
        )}
        {!remoteAdd && (
          <button
            className="shrink-0 rounded border border-dashed border-zinc-700 px-2 py-1 text-xs text-zinc-400 hover:border-zinc-500 hover:bg-zinc-800/60 hover:text-zinc-200"
            onClick={() => void addFolder()}
            aria-label={parseNsWorkspace(dest) ? `Add folder on ${devices.find((d) => d.host_id === parseNsWorkspace(dest)?.hostId)?.name ?? 'remote device'}` : 'Add workspace'}
            title={parseNsWorkspace(dest) ? 'Add folder on selected remote device' : 'Add workspace'}
          >
            <span aria-hidden="true" className="text-sm leading-none">+</span>
          </button>
        )}
      </div>
      {remoteAdd && (
        <div className="mt-1.5 rounded   bg-zinc-800 p-2">
          <input
            autoFocus
            className="mb-1.5 w-full rounded   bg-zinc-900 px-2 py-1 font-mono text-xs"
            placeholder="folder path on the host, e.g. C:/repos/proj"
            value={remotePath}
            onChange={(e) => setRemotePath(e.target.value)}
            onKeyDown={(e) => e.key === 'Escape' && setRemoteAdd(false)}
            aria-label="Folder path on the host"
          />
          <div className="flex justify-end gap-1.5">
            <button
              className="rounded   px-2 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-900"
              onClick={() => setRemoteAdd(false)}
            >
              Cancel
            </button>
            <button
              className="rounded bg-blue-600 px-2 py-0.5 text-[10px] text-white hover:bg-blue-500 disabled:opacity-50"
              disabled={!remotePath.trim()}
              onClick={() => void addRemote()}
            >
              Add
            </button>
          </div>
        </div>
      )}
      {err && <p className="mt-1 text-[10px] text-red-400">{err}</p>}
      {gitError && <p role="alert" className="mt-1 text-[10px] text-red-400">{gitError}</p>}
    </div>
  )
}

/** #51/#76 — the per-chat model + effort pickers, rendered in the ChatPanel
 *  header. One component for drafts and saved chats alike:
 *  - draft (conversationId null): edits go to the store's draftScope, which
 *    the first send writes into the new conversation row.
 *  - normal chat: edits PATCH /api/conversations/{id} (model/effort columns).
 *  - agent-pinned chat: edits write through to the owning agent
 *    (PATCH /api/agents/{id}/model-effort) — the chat cannot desync.
 *  Selectors disable while this chat streams (a turn always finishes on what
 *  it started with) or while a write is in flight. Provider-down turns fail
 *  visibly in the transcript; the down notes show right in the picker row. */
export function ChatScopePickers() {
  const conversationId = useAgent((s) => s.conversationId)
  const status = useStatus()
  const streaming = status === 'thinking' || status === 'running-tool'
  const agents = useAgent((s) => s.agents)
  const refreshAgents = useAgent((s) => s.refreshAgents)
  const owner = conversationId === null ? null : agents.find((a) => a.conversation_id === conversationId && a.id) ?? null
  const isAgentChat = owner !== null
  // Agent chats stay editable (write-through) — only a LIVE agent run locks.
  const agentRunLive = isAgentChat && Boolean(owner?.running)
  const locked = streaming || agentRunLive

  const draftScope = useAgent((s) => s.draftScope)
  const setDraftScope = useAgent((s) => s.setDraftScope)
  const globalModel = useAgent((s) => s.globalModel)
  const globalEffort = useAgent((s) => s.globalEffort)
  // #685 lockstep: the default-write for normal chats and drafts. Agent
  // chats are exempt (their picks write through to the owning agent only).
  const refreshGlobals = useAgent((s) => s.refreshGlobals)

  const { byProvider, activeProvider, refresh } = useModelList()
  // The conversation row's pinned scope, refreshed on chat switch and after
  // each turn (an agent run may have written through the agent).
  const [rowScope, setRowScope] = useState<{ model: string; effort: string; subagent_model: string } | null>(null)
  useEffect(() => {
    setRowScope(null)
    if (conversationId === null) return
    let cancelled = false
    getConversation(conversationId)
      .then((c) => {
        if (!cancelled) {
          setRowScope({ model: c.model || '', effort: c.effort || '', subagent_model: c.subagent_model || '' })
          // #895: NEVER seed the objective from the row while this chat has a
          // run live. This effect also runs on every streaming transition,
          // and at run-start the row still holds the PREVIOUS run's
          // session_goal (the backend resets it only once the turn starts),
          // so a mid-run read clobbers the live objective — the overlay
          // summary stayed on the old goal until the run ended (#895). The
          // run-start objective is owned by the send path now (it writes it
          // when the run begins, and clears runLive when the run ends); this
          // row seed stays authoritative for chat-switch and resume, where
          // no run is live and the client store is the laggard.
          if (!useAgent.getState().runLiveByConv[String(conversationId)]) {
            useAgent.getState().setObjective(String(conversationId), c.session_goal || '')
          }
          // #855: seed the durable multi-goal checklist from the conversation
          // row's session_todos (authoritative — survives resume/restart).
          // #867: guard on checklistRevision — a live TodoWrite already ran
          // (revision bumped) means the live update is newer than this persisted
          // snapshot, so a late conversation-row seed must NOT clobber it. The
          // remote live-hydrate path guards the same way (hydrateRemoteTodos).
          if ((useAgent.getState().checklistRevisionByConv[String(conversationId)] ?? 0) === 0) {
            const rawTodos = c.session_todos
            if (rawTodos) {
              try {
                const parsed = JSON.parse(rawTodos) as TodoItem[]
                if (Array.isArray(parsed)) {
                  useAgent.getState().setTodos(String(conversationId), parsed)
                }
              } catch {
                // malformed — leave it empty, TodoWrite will repopulate
              }
            }
          }
        }
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [conversationId, streaming])

  const model =
    conversationId === null
      ? draftScope?.model ?? globalModel
      : isAgentChat
        ? owner?.model ?? ''
        : rowScope?.model ?? globalModel
  const effort =
    conversationId === null
      ? draftScope?.effort ?? globalEffort
      : isAgentChat
        ? owner?.effort ?? ''
        : rowScope?.effort ?? globalEffort
  // #383: the chat's sub-agent pin. No global default seeds it — '' (auto)
  // is the resting value everywhere (drafts, rows, agents).
  const subagentModel =
    conversationId === null
      ? draftScope?.subagent_model ?? ''
      : isAgentChat
        ? owner?.subagent_model ?? ''
        : rowScope?.subagent_model ?? ''

  const activeProviderFor = (m: string) => {
    for (const [name, pm] of Object.entries(byProvider)) {
      if (pm.models.includes(m)) return name
    }
    return ''
  }
  const parsedModel = parseModelScope(model)
  // #132: bare stored values (a legacy row not yet repaired, or a draft
  // seeded before a qualified default arrived) show their effective routing
  // — but WRITES are always qualified, so the stored value stays complete.
  const shownProvider = parsedModel.provider || activeProviderFor(model) || activeProvider
  const shownModel = parsedModel.model
  // #1027 (ADR 0029): resolve the thought levels for the current model —
  // server caps > curated table > blind ladder. The picker is never
  // disabled for an unknown model anymore: the blind ladder is the
  // answer, rendered grey and pickable. While the catalog probe has not
  // answered yet the resolution would be a guess — keep it empty so a
  // stored pick is never falsely judged unconfirmed and reset.
  // Readiness is PER PROVIDER (#1032 review): one unrelated provider
  // being down must not blank a healthy provider's levels. Qualified
  // scope keys its own provider; a bare scope rides the active one.
  // #1032 review (round 4): a BARE scope keys the ACTIVE provider — never
  // a catalog-walk match. Bare ids route at the active provider at run
  // time, so both the readiness check and the metadata lookup must use
  // that same provider; an `activeProviderFor` match first would read a
  // DIFFERENT provider's entry when two providers list the same id (and
  // could call the catalog ready while the active provider is down).
  const scopeProviderFor = (scopedModel: string): string | null => {
    const parsed = parseModelScope(scopedModel)
    return parsed.provider || activeProvider
  }
  const catalogReadyFor = (scopedModel: string): boolean => {
    const name = scopeProviderFor(scopedModel)
    // #1032 review: a MISSING entry is pending, not ready — an unrelated
    // provider's failure says nothing about this provider's levels. Ready
    // only when the keyed provider's entry exists and is clean.
    if (!name) return false
    const entry = byProvider[name]
    return entry !== undefined && !entry.error
  }
  const catalogReady = catalogReadyFor(model)
  // #1032 review (round 3): a bare scope resolves against the ACTIVE
  // provider's entry (the same provider the readiness check keys), never a
  // search across all providers — two providers listing the same id with
  // different levels must not show the wrong provider's metadata.
  const scopeProvider = scopeProviderFor(model)
  const effortResolved = resolveModelThoughtLevels(byProvider, model, catalogReady, scopeProvider)
  // The grey signal rides the RESOLVED list's tier, not the current pick:
  // a stored pick outside the list (unconfirmed) must not strip the tier
  // signal from the rungs it does not match.
  const effortTier = effortResolved.tier

  const [savingModel, setSavingModel] = useState(false)
  const [savingEffort, setSavingEffort] = useState(false)
  const [savingSubagent, setSavingSubagent] = useState(false)

  const applyModel = (value: string) => {
    const idx = value.indexOf('::')
    if (idx < 0) return
    const provider = value.slice(0, idx)
    const m = value.slice(idx + 2)
    if (!m || (m === shownModel && provider === shownProvider)) return
    // #132: writes are always provider-qualified — a bare id would lose its
    // routing provider and drift with the default later.
    const newModel = `${provider}::${m}`
    // #1027 (ADR 0029): the reset rule extends to the grey tier — a pick
    // survives the switch only when the NEW model CONFIRMS it: server
    // caps or the curated table. A blind-rung pick is not confirmed (the
    // ladder offers it to nobody in particular), so it resets — the
    // acceptance criterion reads "a model that does not confirm the picked
    // level resets it". Readiness is the DESTINATION provider's: while
    // ITS catalog is not ready nothing is confirmed either way — hold the
    // pick instead of resetting on a guess.
    const nextEffort =
      !catalogReadyFor(newModel) || confirmedLevelsFor(byProvider, newModel).includes(effort)
        ? effort
        : ''
    // #685 lockstep: a pick in a draft or normal chat also MOVES THE DEFAULT
    // (active provider + remembered model in config.json) — the rail is the
    // sole default writer now that the sidebar picker is gone. Optimistic:
    // the store updates first so a "New chat" right after the pick inherits
    // the new default (review round); persistence reconciles on failure.
    // Only the default's own effort resets when the new model doesn't
    // advertise it; the chat's pinned effort already carries over via
    // nextEffort. Agent chats never move the default (Q5 exemption).
    if (conversationId === null) {
      setDraftScope({ model: newModel, effort: nextEffort })
      moveDefault(provider, m)
      return
    }
    if (!isAgentChat) {
      moveDefault(provider, m)
    }
    setSavingModel(true)
    const write = isAgentChat
      ? updateAgentModelEffort(owner.id, newModel, nextEffort, owner.subagent_model)
      : updateConversation(conversationId, { model: newModel, effort: nextEffort })
    write
      .then(() => {
        if (isAgentChat) {
          refreshAgents()
        } else {
          // Update rowScope so the picker reflects the change immediately
          // (without this the select keeps showing the old value until
          // you switch away and back, which re-triggers the useEffect).
          setRowScope((prev) =>
            prev
              ? {
                  ...prev,
                  model: newModel,
                  effort: nextEffort,
                  subagent_model: prev.subagent_model,
                }
              : prev,
          )
        }
      })
      .catch(() => {})
      .finally(() => setSavingModel(false))
  }

  const applyEffort = (e: string) => {
    if (e === effort) return
    // #685 lockstep: effort picks move the default effort too (Q6 — same
    // rule as the model), except in agent chats (Q5 exemption). Optimistic
    // store write first, same reasoning as moveDefault above.
    if (conversationId === null) {
      setDraftScope({ effort: e })
      moveDefaultEffort(e)
      return
    }
    if (!isAgentChat) {
      moveDefaultEffort(e)
    }
    setSavingEffort(true)
    const write = isAgentChat
      ? updateAgentModelEffort(owner.id, model, e, owner.subagent_model)
      : updateConversation(conversationId, { effort: e })
    write
      .then(() => {
        if (isAgentChat) {
          refreshAgents()
        } else {
          setRowScope((prev) =>
            prev
              ? { ...prev, effort: e, model: prev.model, subagent_model: prev.subagent_model }
              : prev,
          )
        }
      })
      .catch(() => {})
      .finally(() => setSavingEffort(false))
  }

  // #383: the chat's sub-agent pin. Same three write paths as model/effort;
  // the backend qualifies the scope complete-or-empty at every write.
  const applySubagentModel = (value: string) => {
    if (value === subagentModel) return
    if (conversationId === null) {
      setDraftScope({ subagent_model: value })
      return
    }
    setSavingSubagent(true)
    const write = isAgentChat
      ? updateAgentModelEffort(owner.id, model, effort, value)
      : updateConversation(conversationId, { subagent_model: value })
    write
      .then(() => {
        if (isAgentChat) {
          refreshAgents()
        } else {
          setRowScope((prev) =>
            prev
              ? { ...prev, subagent_model: value, model: prev.model, effort: prev.effort }
              : prev,
          )
        }
      })
      .catch(() => {})
      .finally(() => setSavingSubagent(false))
  }

  const saving = savingModel || savingEffort || savingSubagent

  // Composer-condensation round: each picker's label rides an overlay strip
  // that scrolls (a slow mono marquee) only when the text overflows its
  // clipped trigger width. Native selects alone cannot scroll their closed
  // label, so the select stays for a11y/test contracts and the overlay
  // (aria-hidden, pointer-events none) mirrors its display value.
  const modelRef = useRef<HTMLSelectElement>(null)
  const effortRef = useRef<HTMLSelectElement>(null)
  const subagentRef = useRef<HTMLSelectElement>(null)
  const [modelOverflow, setModelOverflow] = useState(false)
  const [effortOverflow, setEffortOverflow] = useState(false)
  const [subagentOverflow, setSubagentOverflow] = useState(false)
  useLayoutEffect(() => {
    const check = (el: HTMLSelectElement | null, set: (v: boolean) => void) => {
      const wrap = el?.parentElement
      if (!el || !wrap) return
      const over = el.scrollWidth > el.clientWidth + 1
      set(over)
      // Exact scroll distance for the marquee: full text width minus the
      // visible clip, plus padding so the run ends just past the left edge.
      wrap.style.setProperty(
        '--imp-marquee-shift',
        over ? `${-(el.scrollWidth - el.clientWidth + 10)}px` : '0px',
      )
    }
    const checkAll = () => {
      check(modelRef.current, setModelOverflow)
      check(effortRef.current, setEffortOverflow)
      check(subagentRef.current, setSubagentOverflow)
    }
    checkAll()
    // Re-measure when a picker's WIDTH changes without its label changing —
    // window resize / layout shifts leave the overflow state stale otherwise
    // (CodeRabbit #698). jsdom has no ResizeObserver; the label-driven
    // re-checks above cover the tests.
    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(checkAll)
    for (const el of [modelRef.current, effortRef.current, subagentRef.current]) {
      if (el) ro.observe(el)
    }
    return () => ro.disconnect()
    // Deps are the displayed strings — the initial measurement depends on
    // the label text and the clip width (disabled stand-down is pure CSS).
  }, [model, effort, subagentModel])

  /**
   * #685 lockstep, review round: the new-chat default moves in the client
   * store IMMEDIATELY — a pick followed by "New chat" must seed the fresh
   * draft from the new default, not from whatever the last network refresh
   * left behind. Persistence follows; on failure refreshGlobals reconciles
   * the store with what actually persisted (per-stage tracking unnecessary:
   * config.json is the source of truth either way).
   */
  const moveDefault = (provider: string, m: string) => {
    const prevEffort = useAgent.getState().globalEffort
    // #1027: same confirmation rule as applyModel — the default effort
    // survives only when the new model CONFIRMS it (server caps or the
    // curated table; a blind rung does not confirm), and is held (not
    // reset) while the DESTINATION provider's catalog is not ready
    // (#1032 review: per-provider readiness).
    const keepDefaultEffort =
      !catalogReadyFor(`${provider}::${m}`) ||
      confirmedLevelsFor(byProvider, `${provider}::${m}`).includes(prevEffort)
    const nextDefaultEffort = keepDefaultEffort ? prevEffort : ''
    useAgent.setState({ globalModel: `${provider}::${m}`, globalEffort: nextDefaultEffort })
    const effortSave = keepDefaultEffort
      ? Promise.resolve()
      : updateConfig({ reasoning_effort: '' })
    Promise.all([setActiveModel(provider, m), effortSave])
      .then(refreshGlobals)
      .catch(() => refreshGlobals().catch(() => {}))
  }
  /** Same optimistic pattern for the default thought level. */
  const moveDefaultEffort = (e: string) => {
    useAgent.setState({ globalEffort: e })
    updateConfig({ reasoning_effort: e })
      .then(refreshGlobals)
      .catch(() => refreshGlobals().catch(() => {}))
  }
  // "No provider" means the config has none — not that the /models probe
  // returned nothing (a configured llama.cpp/Ollama server whose catalog
  // endpoint errors or is slow is NOT an unconfigured setup). While the
  // backend hasn't answered yet (activeProvider === null) show nothing:
  // rendering the banner there would flag a working setup as unconfigured.
  const noProvider = activeProvider === ''
  const downNotes = Object.entries(byProvider).filter(([, pm]) => pm.error)

  // #685: always-refresh-on-hover — hovering, focusing, or opening either
  // rail select re-probes the provider list when it's older than 60s. One
  // module-level clock is shared across every surface (see useModelList);
  // explicit refreshes (Settings close, provider saves) bypass the TTL.
  // mousedown/keydown (the select-open gestures) additionally broadcast
  // yaah-combobox-open so custom option sheets can sync their option list.
  /** Hover/focus stale-check: re-probe only past the shared 60s TTL. */
  const maybeRefreshModelList = () => {
    if (modelListStale()) refresh()
  }
  /** Open gesture on a rail select: stale-check plus the combobox-open
      broadcast for custom option sheets. */
  const onPickerOpen = () => {
    maybeRefreshModelList()
    window.dispatchEvent(new CustomEvent('yaah-combobox-open'))
  }
  /** Keyboard select-open gesture, treated like opening for refresh. */
  const onPickerKeyDown = (e: ReactKeyboardEvent<HTMLSelectElement>) => {
    if (!['Enter', ' ', 'ArrowDown', 'ArrowUp'].includes(e.key)) return
    onPickerOpen()
  }

  return (
    <div className="flex flex-col gap-0.5   bg-zinc-900/60 px-4 py-1.5">
      <div className="flex items-center gap-2" data-picker-row>
        {/* c7914de2 P3 rail, #685 consolidation: the rail is the ONLY model
            picker — its picks write the chat scope AND the new-chat default
            (see applyModel/applyEffort). Hover/focus/open refreshes the
            provider list when stale; the sidebar refresh button is gone. */}
        <span className="imp-picker imp-picker--grow" data-picker-wrap="model">
          <select
          ref={modelRef}
          data-picker="model"
          className="min-w-0 max-w-[16rem] flex-1 truncate rounded   bg-zinc-800 px-1.5 py-0.5 font-mono text-[11px] text-zinc-200 focus:border-zinc-500 focus:outline-none disabled:opacity-50"
          value={`${shownProvider}::${shownModel}`}
          onChange={(e) => applyModel(e.target.value)}
          onMouseEnter={maybeRefreshModelList}
          onFocus={maybeRefreshModelList}
          onMouseDown={onPickerOpen}
          onKeyDown={onPickerKeyDown}
          disabled={locked || saving || noProvider}
          aria-label="Chat model"
          title={
            isAgentChat
              ? "This chat's model (writes through to the owning agent)"
              : conversationId === null
                ? "This chat's model (pinned at first send)." + DEFAULT_LOCKSTEP_HINT
                : "This chat's model." + DEFAULT_LOCKSTEP_HINT
          }
        >
          <ModelOptions byProvider={byProvider} value={`${shownProvider}::${shownModel}`} />
        </select>
          <span className="imp-marquee-wrap" aria-hidden="true">
            <span className={`imp-marquee ${modelOverflow ? 'imp-marquee--scroll' : ''}`}>{shownModel}</span>
          </span>
        </span>
        <span className="imp-dotsep" aria-hidden="true">·</span>
        <span className="imp-picker" data-picker-wrap="effort">
          <select
          ref={effortRef}
          data-picker="effort"
          className={`rounded   bg-zinc-800 px-1.5 py-0.5 text-[11px] focus:border-zinc-500 focus:outline-none disabled:opacity-50 ${
            // The tier color rides the PICK: green when a known level is
            // stored, grey when a blind rung is, neutral at Default (the
            // absence of a level is not a tier state).
            !effort
              ? 'text-zinc-200'
              : effortTier === 'blind'
                ? 'text-zinc-500'
                : 'text-green-400'
          }`}
          value={effort}
          onChange={(e) => applyEffort(e.target.value)}
          onMouseEnter={maybeRefreshModelList}
          onFocus={maybeRefreshModelList}
          onMouseDown={onPickerOpen}
          onKeyDown={onPickerKeyDown}
          disabled={locked || saving}
          aria-label="Chat reasoning effort"
          title={`${EFFORT_HINT}${isAgentChat ? ' (writes through to the owning agent)' : DEFAULT_LOCKSTEP_HINT}`}
        >
          <EffortOptions resolved={effortResolved} />
        </select>
          <span className="imp-marquee-wrap" aria-hidden="true">
            <span
              className={`imp-marquee ${effortOverflow ? 'imp-marquee--scroll' : ''} ${
                !effort
                  ? ''
                  : effortTier === 'blind'
                    ? 'imp-marquee--blind'
                    : 'imp-marquee--known'
              }`}
            >
              {effort ? `${effort === 'off' ? 'Off' : effort.charAt(0).toUpperCase() + effort.slice(1)}${effortTier === 'blind' ? ' ?' : ''}` : 'Default'}
            </span>
          </span>
        </span>
        {/* #383: where this chat's spawn_agent delegations run. '' =
            sub-agent: auto — the global Settings scope, then this chat's
            own model. Writes are complete "provider::model" or ''. */}
        <span className="imp-dotsep" aria-hidden="true">·</span>
        <span className="imp-picker" data-picker-wrap="subagent">
          <select
          ref={subagentRef}
          data-picker="subagent"
          className="max-w-[14rem] rounded   bg-zinc-800 px-1.5 py-0.5 font-mono text-[11px] text-zinc-200 focus:border-zinc-500 focus:outline-none disabled:opacity-50"
          value={subagentModel}
          onChange={(e) => applySubagentModel(e.target.value)}
          onMouseEnter={maybeRefreshModelList}
          onFocus={maybeRefreshModelList}
          onMouseDown={onPickerOpen}
          onKeyDown={onPickerKeyDown}
          disabled={locked || saving || noProvider}
          aria-label="Chat sub-agent model"
          title={
            SUBAGENT_SCOPE_HINT +
            (isAgentChat ? ' (writes through to the owning agent)' : conversationId === null ? ' (pinned at first send)' : '')
          }
        >
          <option value="">{SUBAGENT_AUTO_LABEL}</option>
          <ModelOptions byProvider={byProvider} value={subagentModel} />
        </select>
          <span className="imp-marquee-wrap" aria-hidden="true">
            <span className={`imp-marquee ${subagentOverflow ? 'imp-marquee--scroll' : ''}`}>
              {subagentModel ? subagentModel.split('::')[1] ?? subagentModel : SUBAGENT_AUTO_LABEL}
            </span>
          </span>
        </span>
      </div>
      {/* Provider-state affordances (#51): moved here from the sidebar so
          they sit next to the picker that needs them. */}
      {noProvider && (
        <p className="text-[10px] leading-relaxed text-zinc-400">
          No model provider configured — add one in Settings to start.
        </p>
      )}
      {downNotes.map(([name, pm]) => (
        <p key={name} className="text-[10px] leading-relaxed text-zinc-400">
          {name}: {pm.error}
        </p>
      ))}
    </div>
  )
}

// Narration dedupe latch (#237). This MUST live at module level, keyed on
// "the last say TEXT spoken for this msgId", not in a component ref:
//
//  - A turn is ONE coalesced message: post-tool emissions append into the
//    same msg.id and each `say` OVERWRITES msg.say. A per-message boolean
//    latch (n.said) early-returns after the first briefing, silencing every
//    later emission of the turn.
//
//  - Component refs re-initialize on remount (chat switch away and back):
//    the narrate effect re-feeds the unchanged msg.say, queueing N duplicate
//    reads. The module-level map survives remounts.
//
// The key is the say TEXT, so a NEW briefing for the same msgId (the next
// emission of the turn) is a different key and gets spoken. The verbatim
// fallback (no tag at all) is guarded by the msgId key only, and stays
// once-per-message per mount — the mount-level lastSpokenMsgIdRef below.
const lastSpokenSayByMsg = new Map<string, string>()
function recordSaySpoken(msgId: string, say: string): void {
  lastSpokenSayByMsg.set(msgId, say)
  if (lastSpokenSayByMsg.size > 200) {
    const k = lastSpokenSayByMsg.keys().next().value
    if (k) lastSpokenSayByMsg.delete(k)
  }
}
/** Test-only: clear the module-level dedupe latch between tests. */
export function _resetNarrationDedupeForTests(): void {
  lastSpokenSayByMsg.clear()
}

// #1245 / CodeRabbit #768: the context fence. Four async readers of the
// context endpoint can answer LATE -- ChatPanel's mount-time load, the
// done/error/stopped settle, and the usage tick's window-resolution
// fallback -- and any of them could otherwise overwrite a NEWER cost or
// token count (a queued autosend starts the next turn before the previous
// read resolves). Every store write through applyContext bumps the
// conversation's generation; a reader captures it when it starts and
// applies its answer only while that generation still holds. The registry
// is module scope because the readers live in TWO components (ChatPanel and
// Composer) -- a per-component ref would fence only its own writes and let
// the other component's late answer through.
const contextGen = new Map<string, number>()
/** Bump a conversation's context generation, invalidating in-flight reads. */
function bumpContextGen(convId: number): number {
  const key = String(convId)
  const next = (contextGen.get(key) ?? 0) + 1
  contextGen.set(key, next)
  return next
}
/** Current context generation for a conversation (0 when never written). */
function currentContextGen(convId: number): number {
  return contextGen.get(String(convId)) ?? 0
}
/** Apply a context update, bumping the generation it belongs to.
 *  #1342: the spend slice rides along - a caller that does not know it
 *  passes null (the chip hides: unset means the dial does not exist). */
function applyContext(
  convId: number,
  tokens: number,
  window: number | null,
  model: string | null,
  cost: number | null,
  completionTokens?: number | null,
  spend?: { spent: number | null; ceiling: number | null; estimated: boolean } | null,
): void {
  bumpContextGen(convId)
  useAgent.getState().setContext(convId, tokens, window, model, cost, completionTokens, spend ?? null)
}

export function ChatPanel() {  const conversationId = useAgent((s) => s.conversationId)
  // #564: the old inline selector ended in `?? []` — a fresh array identity
  // on every store check once no messages were cached for the key, which
  // useSyncExternalStore reads as "store changed" → infinite re-render →
  // "Maximum update depth exceeded" → the whole tree unmounted (the grey
  // window on any chat click). selectMessages returns a stable reference.
  const messages = useAgent(selectMessages)
  const status = useStatus()
  // #1182: ids the live mirror opened for runs it does not own - the
  // narration effects below stay silent for these rows.
  const mirroredAssistantIds = useAgent((s) => s.mirroredAssistantIds)
  // #1182 review round 11 (CodeRabbit, "Require initiating ownership
  // before starting run narration"): a mirrored `model_call` sets the
  // streaming status BEFORE any mirrored row exists, so the narration
  // effect can still see the PREVIOUS run's assistant row - not marked
  // (that run settled), so the id-only guard let it arm narration on a
  // row that belongs to a finished run while the new mirrored run is
  // still waiting for the model. The ownership guard below checks WHO
  // owns the live run, not just the last row's id.
  const runLiveByConv = useAgent((s) => s.runLiveByConv)
  // #844 (follow-up): the on-screen conversation's durable objective, as a
  // stable string selector (re-renders only when the objective changes). The
  // iteration count derives from the already-reactive `messages` below, so the
  // objective card advances in lockstep with the verifier loop.
  const objectiveText = useAgent(
    (s) => s.objectiveByConv[s.conversationId === null ? 'draft' : String(s.conversationId)],
  )
  // #893 (part 2): the model-produced summary line for the goal overlay.
  // Display-only; the cap (summarizeObjective) renders while it's absent.
  const objectiveSummary = useAgent(
    (s) => s.objectiveSummaryByConv[s.conversationId === null ? 'draft' : String(s.conversationId)] ?? '',
  )
  // #855: the durable multi-goal checklist, reactive so the card updates as
  // TodoWrite tool_result events arrive.
  const todos = useAgent(
    (s) => s.todosByConv[s.conversationId === null ? 'draft' : String(s.conversationId)],
  )
  // Floating goal-checklist overlay is dismissable; it only shows once a
  // checklist exists (#892: it is now the only goal surface in the local chat).
  const [showGoalOverlay, setShowGoalOverlay] = useState(false)
  // Phone pass (V3/V4 pick, 2026-12-13): below the small-screen gate the
  // goal surface is a collapsible ledger band under the header instead of
  // the floating card. The band starts collapsed; the meta-row "goal · n/m"
  // chip toggles it. On phones the band's toggle replaces dismissal, so the
  // auto-open effect below stays dormant there (a fresh checklist surfaces
  // by expanding the band, not by covering the transcript).
  const [isPhone, setIsPhone] = useState(
    () => typeof window !== 'undefined' && window.matchMedia('(max-width: 767.5px)').matches,
  )
  useEffect(() => {
    const mq = window.matchMedia('(max-width: 767.5px)')
    const onChange = (e: MediaQueryListEvent) => setIsPhone(e.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])
  const [goalBandOpen, setGoalBandOpen] = useState(false)
  const error = useError()
  const pendingQuestion = useAgent((s) => {
    const key = s.bufferKey()
    // A question belongs to the turn that asked it: only render when its
    // conversation is on screen (a hidden turn's ask must not leak here).
    return s.pendingQuestions[key] ?? null
  })
  const pendingApproval = useAgent((s) => {
    const key = s.bufferKey()
    // Same screen-scoping as questions: a hidden turn's approval request
    // must not render over an unrelated conversation.
    return s.pendingApprovals[key] ?? null
  })
  const pendingPlanApproval = useAgent((s) => {
    const key = s.bufferKey()
    return s.pendingPlanApprovals[key] ?? null
  })
  // #52: the transcript scrolls in THIS container (the bottomRef div is its
  // last child), so the scroll listener lives here. Force-snap when input is
  // required (question / approval / plan) — that is when the user's eyes are.
  const { containerRef: transcriptRef, onScroll: onTranscriptScroll } = useStickToBottom(
    Boolean(pendingQuestion || pendingApproval || pendingPlanApproval),
    [messages],
  )
  // #1455: scroll-up pagination. The buffer may be a bounded TAIL window
  // (hasMoreByConv): when the reader is within ~1 viewport of the top and
  // older rows exist, fetch the next older page (cursor = the oldest row
  // id in the window), prepend it, and pin the scroll position so the row
  // being read does not jump. The fetch is guarded (one in flight at a
  // time); the pin runs in a layout effect once the prepended rows land
  // in the DOM.
  const hasMore = useAgent((s) =>
    s.conversationId === null ? false : (s.hasMoreByConv[String(s.conversationId)] ?? false),
  )
  const prependHistory = useAgent((s) => s.prependHistory)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const olderFetchInFlight = useRef(false)
  // The anchor for the pin: the scrollTop and the container height BEFORE
  // the prepend; after the rows land, scrollTop += (newHeight - oldHeight).
  const pinRef = useRef<{ scrollTop: number; height: number } | null>(null)
  const fetchOlder = useCallback(() => {
    const cid = conversationId
    if (cid === null || olderFetchInFlight.current) return
    const buf = useAgent.getState().messagesByConv[String(cid)] ?? []
    // Cursor = the oldest PERSISTED row id in the window (`db<row id>`);
    // a fold marker or live row at the head is skipped.
    let cursor: number | null = null
    for (let i = buf.length - 1; i >= 0; i--) {
      const m = buf[i]
      if (m.id.startsWith('db')) {
        const n = Number(m.id.slice(2))
        if (Number.isFinite(n)) cursor = n
        break
      }
    }
    if (cursor === null) {
      // Nothing persisted in the buffer yet (or only live rows): the
      // window state is unknown — mark exhausted, never spin.
      prependHistory(cid, [], false)
      return
    }
    olderFetchInFlight.current = true
    setLoadingOlder(true)
    const el = transcriptRef.current
    pinRef.current = el ? { scrollTop: el.scrollTop, height: el.scrollHeight } : null
    getMessagePage(cid, TRANSCRIPT_PAGE, cursor)
      .then((rows) => {
        // #1455: a page that comes back SHORT of the page size means the
        // oldest row was reached - the window is exhausted (no more pages
        // server-side). A full page keeps the mark armed.
        prependHistory(cid, rows, rows.length === TRANSCRIPT_PAGE)
      })
      .catch(() => {
        // A failed page fetch leaves the mark armed (the reader can retry
        // by scrolling again); the indicator clears either way.
      })
      .finally(() => {
        olderFetchInFlight.current = false
        setLoadingOlder(false)
      })
  }, [conversationId, prependHistory, transcriptRef])
  // The pin: after the prepended rows render, shift scrollTop by the added
  // height so the anchored row stays under the reader's eyes.
  useLayoutEffect(() => {
    const pin = pinRef.current
    const el = transcriptRef.current
    if (!pin || !el) return
    pinRef.current = null
    el.scrollTop = pin.scrollTop + (el.scrollHeight - pin.height)
  }, [messages])
  const onTranscriptScrollWithOlder = useCallback(
    () => {
      onTranscriptScroll()
      const el = transcriptRef.current
      if (!hasMore || loadingOlder || !el) return
      // Within ~1 viewport of the top: fetch the next older page.
      if (el.scrollTop <= el.clientHeight) fetchOlder()
    },
    [onTranscriptScroll, transcriptRef, hasMore, loadingOlder, fetchOlder],
  )
  const streaming = status === 'thinking' || status === 'running-tool'
  // #201/#276: right-click on an active transcript selection -> ONE custom
  // menu AT THE CURSOR with Copy + "Search on Google". When there is a
  // selection we preventDefault() so the WebView2 native menu does not also
  // appear (two menus for one right-click was the bug); with no selection
  // the native menu is untouched. Menu state is the selected query text plus
  // the pointer coordinates (null = closed); activating Search goes through
  // the proven openExternal -> open_external default-browser path, Copy via
  // the clipboard API.
  // Review: the menu keeps the RAW selected text (Copy must preserve line
  // breaks / indentation) alongside the normalized search query.
  const [searchMenu, setSearchMenu] = useState<{ query: string; text: string; x: number; y: number } | null>(null)
  const onTranscriptContextMenu = useCallback((e: React.MouseEvent) => {
    const query = transcriptSelection(transcriptRef.current)
    if (query === null) return
    e.preventDefault()
    // Review: keep the raw selection for Copy; the query stays normalized.
    const text = window.getSelection()?.toString() ?? query
    setSearchMenu({ query, text, x: e.clientX, y: e.clientY })
  }, [])
  // Review: the menu does not take focus when it opens, so an Escape hit
  // anywhere must close it (a global keydown listener, removed on close).
  useEscClose(searchMenu !== null, () => setSearchMenu(null))
  // Review: keep the at-cursor menu inside the viewport when opened near an
  // edge — clamp against the fixed menu size (w-44 = 11rem = 176px) and a
  // small measured height.
  const MENU_MAX_W = 176
  const MENU_MAX_H = 96
  const searchMenuPos = searchMenu === null ? null : {
    left: Math.min(searchMenu.x, Math.max(0, window.innerWidth - MENU_MAX_W)),
    top: Math.min(searchMenu.y, Math.max(0, window.innerHeight - MENU_MAX_H)),
  }
  // A scheduled agent run streams inside the backend — no live buffer, the
  // messages arrive by history reload — but its ticker/tape should still
  // show on the newest message while the run is going.
  const agents = useAgent((s) => s.agents)
  const agentRunLive =
    conversationId !== null &&
    agents.some((a) => a.running && a.conversation_id === conversationId)
  // Only the in-flight assistant message shows the ephemeral ticker; every
  // finished turn collapses to the one-line trace. The steer path (#steer)
  // splits after an injected user message, so the last message can be an
  // assistant emission or a user row while the turn keeps running — keying
  // liveness on the absolute tail would flip the active ticker to a finished
  // TraceLine summary mid-run. Key it on the last ASSISTANT message instead.
  const liveId = (() => {
    if (!(streaming || agentRunLive) || messages.length === 0) return null
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'assistant') return messages[i].id
    }
    return messages[messages.length - 1].id
  })()

  // ---- session metadata: context size + git branch (status strip) ----
  const contextInfo = useAgent((s) =>
    s.conversationId === null ? undefined : s.contextByConv[String(s.conversationId)],
  )
  const [gitInfo, setGitInfo] = useState<GitInfo | null>(null)
  // #1108: the git-info poll cadence. Hidden window -> no requests at all;
  // idle with a stable work tree -> a slow cadence; busy or recently
  // changed -> the fast cadence. The refs live across effect re-runs so a
  // status flip does not reset the equal-run counter.
  //
  // Status-flip blink fix: this effect re-runs on every `streaming`/`status`
  // change — a run flips them at EVERY tool-call boundary. The old body
  // opened with setGitInfo(null), which unmounted GitChipCluster until the
  // next HTTP round-trip landed: the branch chip and the local/origin
  // readout vanished and reappeared between tool calls, and the meta row
  // reflowed (the ctx counter shifted right, the chat area stuttered).
  // The readout is per-conversation data now: only a CONVERSATION change
  // may clear it. A status flip just re-cadences the poll; the previous
  // readout stays on screen until the fresh one lands.
  const gitEqualStreak = useRef(0)
  const gitLastKey = useRef<string | null>(null)
  const gitInfoConvRef = useRef<number | null>(null)
  useEffect(() => {
    if (conversationId !== gitInfoConvRef.current) {
      // A different conversation (or none): the readout on screen belongs
      // to the old one — clear it, then start fresh.
      gitInfoConvRef.current = conversationId
      setGitInfo(null)
      gitEqualStreak.current = 0
      gitLastKey.current = null
    }
    if (conversationId === null) return
    let cancelled = false
    // Exact context readout: persisted by the backend at every model call.
    // Fenced: this read can resolve after a turn's usage tick (or another
    // settle) already wrote a newer cost/token count, and must not clobber
    // it (CodeRabbit #768).
    const gen = bumpContextGen(conversationId)
    getContext(conversationId)
      .then((c) => {
        if (cancelled || gen !== currentContextGen(conversationId)) return
        // #1342: the spent line survives a reload - the seed applies
        // even when no context size was stamped yet (the early return
        // below stays exactly as it was: a context-less chat seeds no
        // token count, but the spend slice still lands).
        applyContext(
          conversationId,
          c.context_tokens ?? 0,
          c.context_window,
          c.context_model,
          c.cost_spent ?? null,
          null,
          c.token_ceiling
            ? { spent: c.tokens_spent, ceiling: c.token_ceiling, estimated: c.tokens_estimated }
            : null,
        )
        if (c.context_tokens === null || c.context_tokens <= 0) return
      })
      .catch(() => {})
    // Git cluster readout: TTL-cached backend read (branch, dirty, counts,
    // hashes). #1108: the cadence adapts instead of a flat 2 s tick:
    //   - hidden window: NO requests (the strip is not seen; the readout
    //     refreshes on the visibilitychange resume tick);
    //   - streaming (or just after a change): the fast 2 s cadence;
    //   - idle with two consecutive equal results: a slow 12 s cadence.
    // The data shown is unchanged; only the request rate adapts.
    const FAST_MS = 2000
    const SLOW_MS = 12000
    const keyOf = (info: GitInfo | null): string =>
      info === null
        ? 'null'
        : [info.branch, info.local_hash, info.remote_hash, info.ahead, info.behind,
           info.added, info.deleted, info.dirty, info.untracked, info.changed,
           info.offline ?? 0].join('|')
    let timer = 0
    const schedule = () => {
      window.clearTimeout(timer)
      if (cancelled || document.hidden) return
      const idle = status === 'idle' && gitEqualStreak.current >= 2
      timer = window.setTimeout(tick, idle ? SLOW_MS : FAST_MS)
    }
    const tick = () => {
      if (cancelled || document.hidden) return
      getGitInfo(conversationId)
        .then((r) => {
          if (cancelled) return
          setGitInfo(r.info)
          const k = keyOf(r.info)
          gitEqualStreak.current = k === gitLastKey.current ? gitEqualStreak.current + 1 : 0
          gitLastKey.current = k
          schedule()
        })
        .catch(() => schedule())
    }
    const onVisibility = () => {
      if (!document.hidden && !cancelled) tick()
    }
    tick()
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [conversationId, streaming, status])
  // After a UI-driven git command, refresh the readout immediately (the
  // backend already invalidated its caches) instead of waiting for the poll.
  const refreshGitInfo = useCallback(() => {
    if (conversationId === null) return
    getGitInfo(conversationId)
      .then((r) => setGitInfo(r.info))
      .catch(() => {})
  }, [conversationId])
  // ---- read-aloud (TTS) ----
  const ttsEnabled = useTts((s) => s.enabled)
  const ttsReady = useTts((s) => s.ready)
  const ttsSpeaking = useTts((s) => s.speaking)
  const ttsError = useTts((s) => s.error)
  const speakMessage = useTts((s) => s.speakMessage)
  const speakQuestion = useTts((s) => s.speakQuestion)
  const ttsSetEnabled = useTts((s) => s.setEnabled)
  const ttsSync = useTts((s) => s.syncFromServer)
  // Hydrate readiness + persisted enabled flag once at mount.
  useEffect(() => {
    ttsStatus()
      .then((s) => {
        ttsSync({ available: s.available, tts_enabled: s.tts_enabled })
        // #451: gate the ear-shaping in speech.ts on the engine family.
        // `!== false` so an older remote backend (no flag) keeps the
        // kokoro shaping instead of silently dropping it.
        setKokoroShaping(s.kokoro !== false)
      })
      .catch(() => {})
  }, [ttsSync])
  // Briefing-first narration (#66 + #75): while an emission streams, its
  // completed sentences are HELD (counted, not appended). When the backend's
  // per-emission `say` briefing arrives, the held verbatim sentences are
  // discarded and only the briefing is appended — the voice channel is a
  // briefing per emission, not a read-aloud. If an emission completes
  // without a usable tag, the held sentences flush verbatim at the swap
  // (before the next emission's utterance claims the player) or at run end
  // — never silence. The emission lane is serialized (#83): each emission
  // is one stream utterance queued on the player's process queue — an
  // emission arriving mid-briefing waits for the current utterance to
  // drain instead of cutting it off mid-word. Only a hard stop (mute /
  // per-message) kills current audio and drops queued emissions.
  const lastMsg = messages.length ? messages[messages.length - 1] : null
  const lastAssistantId = lastMsg && lastMsg.role === 'assistant' ? lastMsg.id : null
  const lastAssistantContent = lastMsg && lastMsg.role === 'assistant' ? lastMsg.content : ''
  const wasStreamingRef = useRef(false)
  const lastSpokenRef = useRef<string | null>(null)
  const narrationRef = useRef<{
    msgId: string
    spoken: number
    said: boolean
    feed: { append: (chunk: string) => void; end: () => void }
  } | null>(null)
  const beginNarration = useTts((s) => s.beginNarration)
  useEffect(() => {
    if (!streaming) return
    wasStreamingRef.current = true
    if (!ttsEnabled || !ttsReady || !lastAssistantId || !lastAssistantContent) return
    // #1182: a mirrored run is silent. The live mirror (RunHubMirror)
    // registers the ids of the rows IT opened for a run it does not own;
    // the initiating client owns the voice, so the narration effects
    // never arm on those rows (the text->say sequence included).
    if (mirroredAssistantIds.includes(lastAssistantId)) return
    // #1182 review round 11: ownership, not just row identity - while a
    // mirrored run is live (streaming status set by a mirrored frame,
    // no local stream), NO row of this conversation narrates: the
    // initiating client owns the voice for the whole run, including the
    // window before the mirror's first row exists. runLiveByConv is
    // only ever true for this client's own sends and a mirrored run
    // never sets it, so a streaming status without local ownership IS
    // the mirrored-run case.
    if (streaming && !runLiveByConv[String(conversationId)]) return
    const msgSay = messages.find((m) => m.id === lastAssistantId)?.say
    let n = narrationRef.current
    if (!n || n.msgId !== lastAssistantId) {
      // Emission swap (different message id): flush the previous emission's
      // held sentences (it ended without a usable tag) BEFORE the new
      // utterance is announced. beginStream no longer supersedes (#83): the
      // player queues the new emission until the current utterance drains,
      // so the flushed sentences play through and the new voice starts
      // right after.
      const prev = n
      if (prev) {
        // Close the previous emission's stream utterance OUT: end() is what
        // lets startUtterance's stream wait finish and drain the process
        // queue. Without it the first emission spins forever and every
        // later emission queues behind it, never starting — the voice goes
        // silent after the first emission of a turn.
        const prevMsg = messages.find((m) => m.id === prev.msgId)
        // #291: the run-end flush's guard, mirrored at the swap. The held
        // sentences flush ONLY when the previous emission ended without its
        // (spoken) briefing. When it WAS narrated via its <say> (said=true,
        // `spoken` stays 0), the hold path deliberately discarded its held
        // sentences — an unguarded flush here re-feeds the WHOLE message
        // content verbatim on top of the already-spoken briefing. This is
        // the swap of the two real mid-run msgId swaps: a steer
        // (startAssistantEmissionAfterUser) and the exit_plan approval
        // split (splitAtPlanApproval).
        const prevSay = prevMsg?.say
        if (!prev.said && (prevSay == null || !(lastSpokenSayByMsg.get(prev.msgId) === prevSay))) {
          const chunks = splitSentences(liveProse(prevMsg?.content ?? ''))
          // Nothing was appended while holding (see the hold path below), so
          // the flush hands over ALL held chunks: an emission without a
          // usable <say> tag still speaks, verbatim.
          for (let i = prev.spoken; i < chunks.length; i++) prev.feed.append(chunks[i])
        }
        prev.feed.end()
        n = null // prev is closed; the block below opens the new emission's feed
      }
      // New emission of the same message (coalesced turn): the PREVIOUS
      // emission's narration must be closed out even though the msgId is
      // unchanged — end() lets its stream utterance drain so the next
      // briefing is not stuck behind it. The flush loops below read the
      // CURRENT msg.say, so they skip the fallback when this emission has
      // its own briefing (same dedupe key as the spoken path).
      if (n && msgSay != null && n.said) {
        n.feed.end()
        n = null
      }
      if (!n) {
        const feed = beginNarration(lastAssistantId)
        if (!feed) return
        n = { msgId: lastAssistantId, spoken: 0, said: false, feed }
        narrationRef.current = n
        lastSpokenRef.current = lastAssistantId
      }
    }
    if (n.said) {
      // #237: a coalesced turn overwrites msg.say per emission on the SAME
      // msgId. A different say text is a NEW emission's briefing: close the
      // previous utterance out (end() lets its stream drain, #83) and start
      // a fresh narration for the new briefing. The same-say early return
      // is the remount guard: the module latch says this briefing played.
      if (msgSay == null || lastSpokenSayByMsg.get(lastAssistantId) === msgSay) return
      n.feed.end()
      const feed = beginNarration(lastAssistantId)
      if (!feed) return
      n = { msgId: lastAssistantId, spoken: 0, said: false, feed }
      narrationRef.current = n
    }
    if (msgSay != null) {
      // Briefing arrived: drop the held verbatim sentences, speak the
      // briefing alone (spokenLine clamps it to the cap; markdown-free).
      // #237: the latch is the say TEXT at module scope — a remount must
      // not re-feed this briefing, but a NEW briefing for the same msgId
      // (the next emission of the turn) must still be spoken.
      if (lastSpokenSayByMsg.get(lastAssistantId) === msgSay) {
        n.said = true
        return
      }
      recordSaySpoken(lastAssistantId, msgSay)
      n.said = true
      n.feed.append(spokenLine(msgSay, lastAssistantContent))
      return
    }
    // No tag yet: hold. Nothing is appended while the emission streams —
    // the held sentences are discarded wholesale when the briefing lands
    // (said path above), or handed over whole at the swap / run-end flush.
    // `spoken` therefore stays 0 until a flush runs, which is exactly what
    // makes those flushes append everything.
  }, [streaming, lastAssistantId, lastAssistantContent, messages, ttsEnabled, ttsReady, beginNarration, mirroredAssistantIds, runLiveByConv, conversationId])
  // Run finished → close the live narration; fall back to the classic
  // end-of-run read ONLY when nothing was narrated live (e.g. TTS was
  // enabled mid-run). Fires on the streaming→idle transition only (a
  // history load or conversation switch also lands here with
  // streaming=false, but lastSpokenRef guards against re-speaking
  // anything that already played).
  useEffect(() => {
    if (streaming) {
      wasStreamingRef.current = true
      return
    }
    if (!wasStreamingRef.current) return // idle at mount / history load: stay silent
    wasStreamingRef.current = false
    // #1182: a mirrored run's rows are silent as well - the run-end
    // fallback read must not speak a briefing the initiating client
    // already voiced.
    if (lastAssistantId && mirroredAssistantIds.includes(lastAssistantId)) return
    const n = narrationRef.current
    if (n) {
      const msgSay = messages.find((m) => m.id === n.msgId)?.say
      if (!n.said && (msgSay == null || !(lastSpokenSayByMsg.get(n.msgId) === msgSay))) {
        // The last emission ended without a (spoken) briefing: flush its
        // held sentences so the fallback stays verbatim, never silence.
        // #237: on a remount the new narration entry starts said=false even
        // though the briefing already played (module-scope latch) — the
        // wasSaySpoken guard keeps that remount from flushing the fallback
        // verbatim on top of the already-spoken briefing.
        if (msgSay != null) { recordSaySpoken(n.msgId, msgSay) }
        const msg = messages.find((m) => m.id === n.msgId)
        const chunks = splitSentences(liveProse(msg?.content ?? ''))
        for (let i = n.spoken; i < chunks.length; i++) n.feed.append(chunks[i])
      }
      n.feed.end() // playback drains; nothing new is fed
      narrationRef.current = null
      return
    }
    if (!ttsEnabled || !ttsReady || !lastAssistantId) return
    if (lastSpokenRef.current === lastAssistantId) return
    lastSpokenRef.current = lastAssistantId
    speakMessage(
      lastAssistantId,
      lastAssistantContent,
      messages.find((m) => m.id === lastAssistantId)?.say,
    )
  }, [streaming, lastAssistantId, lastAssistantContent, messages, ttsEnabled, ttsReady, speakMessage, mirroredAssistantIds, runLiveByConv, conversationId])
  // ask_user appears → speak the question (options stay visual). #1456:
  // a round card speaks its questions in order (one utterance each, the
  // player queues them); the card itself stays visual.
  const spokenQuestionRef = useRef<string | null>(null)
  useEffect(() => {
    if (pendingQuestion && ttsEnabled && ttsReady) {
      if (spokenQuestionRef.current !== pendingQuestion.callId) {
        spokenQuestionRef.current = pendingQuestion.callId
        if (pendingQuestion.round && pendingQuestion.round.length > 0) {
          // #1456 review: ONE utterance for the whole round - the
          // player keeps only 3 pending emissions and drops the
          // oldest, so enqueueing 8 separate utterances would never
          // speak questions 2-5. Concatenating keeps the complete
          // batch in the queue.
          speakQuestion(
            pendingQuestion.callId,
            pendingQuestion.round.map((rq) => rq.question).join(' '),
          )
        } else {
          speakQuestion(pendingQuestion.callId, pendingQuestion.question)
        }
      }
    }
  }, [pendingQuestion, ttsEnabled, ttsReady, speakQuestion])
  // #855: show the floating checklist overlay as soon as the agent creates a
  // checklist (ycode/zcode behaviour) — no user action needed. Open it when
  // the FIRST checklist for a conversation arrives, so a conversation that
  // starts with no todos (or an initial draft with both IDs null) still opens
  // the moment the first TodoWrite or session hydration supplies a checklist.
  // A later TodoWrite that replaces `todos` does not reopen an overlay the
  // user already dismissed. The live `todos` are still passed through, so the
  // overlay stays in sync while it is open.
  const openedForConvRef = useRef<number | null>(null)
  const dismissedRef = useRef(false)
  // Track dismissal in sync with the real overlay visibility: true when the
  // overlay is hidden, so a later checklist replacement can tell whether the
  // user already dismissed.
  useEffect(() => {
    dismissedRef.current = !showGoalOverlay
  }, [showGoalOverlay])
  useEffect(() => {
    const key = conversationId ?? null
    const hasChecklist = todos != null && todos.length > 0
    if (openedForConvRef.current !== key) {
      // Conversation changed (or first run): reset tracking and open if a
      // checklist is already present.
      openedForConvRef.current = key
      dismissedRef.current = false
      if (hasChecklist && !isPhone) setShowGoalOverlay(true)
      return
    }
    // Same conversation as when we opened. Reopen on a checklist replacement
    // only if the user has not dismissed it; otherwise leave it dismissed.
    // Phones: the band is the surface — never force it open (V3/V4 pick).
    if (hasChecklist && !dismissedRef.current && !isPhone) {
      setShowGoalOverlay(true)
    }
  }, [todos, conversationId, isPhone])
  // Persist the toggle; the backend merges it into voice.tts_enabled.
  const toggleTts = () => {
    const next = !ttsEnabled
    ttsSetEnabled(next)
    updateConfig({ voice: { tts_enabled: next } }).catch(() => {})
  }

  return (
    <main className="flex min-w-0 flex-1 flex-col">
      {/* #51/#76 scope pickers moved into the composer's bottom rail
          (session c7914de2) — rendered by Composer now. */}
      <div
        ref={transcriptRef}
        onScroll={onTranscriptScrollWithOlder}
        onContextMenu={onTranscriptContextMenu}
        className="min-w-0 flex-1 space-y-4 overflow-y-auto p-4"
      >
        {/* #201/#276: at-cursor context menu (FilesPanel pattern) —
            PORTALED to document.body. Rendered in place (the #282 bug) the
            menu inherited the transcript's space-y-4 sibling margin (+16px
            top even at zoom 1.0) and resolved its fixed left/top against
            #root's zoomed box — UiScale applies CSS zoom there — so the menu
            drifted from the cursor by (zoom-1) x cursor (hundreds of px in
            real sessions: "nowhere near the mouse cursor"). As a body child
            it shares the viewport coordinate space the contextmenu event
            reports, so clientX/clientY land exactly and the clamp below is
            computed in the right space. Escape / click-away / right-click-away
            close it. */}
        {searchMenu !== null &&
          createPortal(
            <>
              <div className="fixed inset-0 z-40" onClick={() => setSearchMenu(null)} onContextMenu={(e) => { e.preventDefault(); setSearchMenu(null) }} />
              <div
                className="fixed z-50 w-44 rounded bg-zinc-900 py-1 text-xs shadow-xl"
                role="menu"
                aria-label="Search selection"
                style={searchMenuPos === null ? undefined : { left: searchMenuPos.left, top: searchMenuPos.top }}
                onKeyDown={(e) => { if (e.key === 'Escape') setSearchMenu(null) }}
              >
                <button
                  className="block w-full px-3 py-1 text-left text-zinc-300 hover:bg-zinc-800"
                  role="menuitem"
                  onClick={() => {
                    // Review: Copy writes the RAW selection (formatting kept);
                    // failure surfaces on the shared error-toast path.
                    navigator.clipboard.writeText(searchMenu.text).catch((error) => {
                      const detail = error instanceof Error ? error.message : String(error)
                      useAgent.getState().pushToast({
                        kind: 'error',
                        title: 'Could not copy selection',
                        body: detail,
                      })
                    })
                    setSearchMenu(null)
                  }}
                >
                  Copy
                </button>
                <button
                  className="block w-full px-3 py-1 text-left text-zinc-300 hover:bg-zinc-800"
                  role="menuitem"
                  onClick={(e) => {
                    openExternal(googleSearchUrl(searchMenu.query), e)
                    setSearchMenu(null)
                  }}
                >
                  Search on Google
                </button>
              </div>
            </>,
            document.body,
          )}
        {conversationId === null && (
          <DraftDestinationCard />
        )}
        {messages.length === 0 && (
          <div className="mt-12 text-center">
            <p className="text-sm text-zinc-300">
              Point me at a project and describe a task.
            </p>
            <ol className="mt-4 inline-block space-y-1.5 text-left text-xs text-zinc-500">
              <li>
                <span className="mr-1.5 text-zinc-700">1.</span>
                Pick a workspace in the sidebar — choose one or add a folder.
              </li>
              <li>
                <span className="mr-1.5 text-zinc-700">2.</span>
                Add a model provider in Settings (your own API key), if you haven't.
              </li>
              <li>
                <span className="mr-1.5 text-zinc-700">3.</span>
                Describe your task below — type{' '}
                <span className="font-mono text-indigo-300">/</span> to load a skill's instructions.
              </li>
            </ol>
            <p className="mt-5 text-[11px] text-zinc-600">
              Tool calls stream live as chips, then collapse to an expandable trace.
            </p>
          </div>
        )}
        {/* #1455: the scroll-up loading indicator — the next older page is
            in flight. Sits above the newest rows (the window's head). */}
        {loadingOlder && (
          <div className="py-1 text-center text-[11px] text-zinc-500" role="status">
            loading older messages…
          </div>
        )}
        {/* #892: the inline goal card is gone — the goal surface is the
            floating GoalOverlay below, rendered once a checklist exists. The
            card and the overlay both drew the objective + checklist in the
            same chat, which was never the intent. */}
        {messages.map((m) => (
          <MessageView key={m.id} msg={m} live={m.id === liveId} />
        ))}
        {pendingQuestion && (!pendingQuestion.round || pendingQuestion.round.length === 0) && (
          <div className="lg-card">
            <div className="lg-head">
              <span aria-hidden="true" className="run-pulse lg-caret">?</span>
              <span className="lg-title">agent asks</span>
            </div>
            {/* #113: the question renders inside the scrollable transcript
                so a multi-screen question scrolls away with the chat instead
                of pushing the pinned answer controls off-screen. Ledger band
                (2026-11-05): matches AskUserTrace / the remote card's Q-row;
                the orange pre-ledger chrome is gone. */}
            <div className="lg-sheet">
              <div className="lg-row">
                <span aria-hidden="true" className="lg-key">Q</span>
                <p className="lg-val lg-val--q">{pendingQuestion.question}</p>
              </div>
            </div>
          </div>
        )}
      </div>
      {/* #855/#892: the single goal surface in the local chat. Phones get
          the collapsible ledger band (V3/V4 pick); wider screens keep the
          floating overlay. The band mounts in-flow under the header — the
          transcript scrolls beneath it. */}
      {isPhone && todos && todos.length > 0 ? (
        <GoalOverlay
          objective={objectiveText}
          summary={objectiveSummary}
          iteration={goalIterationCount(messages)}
          todos={todos}
          variant="band"
          open={goalBandOpen}
          onToggle={() => setGoalBandOpen((o) => !o)}
        />
      ) : (!isPhone && showGoalOverlay && todos && todos.length > 0 && (
        <GoalOverlay
          objective={objectiveText}
          summary={objectiveSummary}
          iteration={goalIterationCount(messages)}
          todos={todos}
          onClose={() => setShowGoalOverlay(false)}
        />
      ))}
      {error && (
        <div className="status-strip status-strip--error">{error}</div>
      )}
      {pendingQuestion && (
        <div className="status-strip status-strip--ask">
          {/* #113 + key: the question text itself lives in the transcript
              (above); only the answer affordances render here. key: each
              question mounts a FRESH card — without it React reuses the
              instance across consecutive questions and any stuck local
              state (submitting, custom text) wedges every later ask.
              #1456: a round card carries its own questions - the
              transcript annotation above stays single-question only. */}
          {pendingQuestion.round && pendingQuestion.round.length > 0 ? (
            <AskRoundCard key={pendingQuestion.callId} pending={pendingQuestion} />
          ) : (
            <AskUserCard key={pendingQuestion.callId} pending={pendingQuestion} />
          )}
        </div>
      )}
      {pendingApproval && pendingApproval.convKey === (useAgent.getState().bufferKey()) && (
        <div className="status-strip status-strip--ask">
          <ApprovalCard key={pendingApproval.callId} approval={pendingApproval} />
        </div>
      )}
      {pendingPlanApproval && pendingPlanApproval.convKey === (useAgent.getState().bufferKey()) && (
        <div className="status-strip status-strip--plan">
          <PlanApprovalCard key={pendingPlanApproval.callId} pending={pendingPlanApproval} />
        </div>
      )}
      <Composer
        rightSlot={
          <>
            <ContextChip info={contextInfo} />
            <GitChipCluster
              info={gitInfo}
              streaming={streaming}
              conversationId={conversationId}
              onCommandDone={refreshGitInfo}
              openUp={false}
            />
            {ttsReady && (
              <button
                className={`rounded   px-1.5 py-0.5 ${
                  ttsError
                    ? 'border-red-700 text-red-300'
                    : ttsSpeaking
                      ? 'border-amber-600/70 text-amber-300'
                      : ttsEnabled
                        ? ' text-zinc-200 hover:bg-zinc-800'
                        : ' text-zinc-600 hover:text-zinc-400'
                }`}
                title={
                  ttsError
                    ? `Read-aloud error: ${ttsError}`
                    : ttsEnabled
                      ? 'Read-aloud on — click to mute'
                      : 'Read-aloud off — click to hear responses'
                }
                aria-pressed={ttsEnabled}
                aria-label={ttsEnabled ? 'Mute read-aloud' : 'Unmute read-aloud'}
                onClick={toggleTts}
              >
                {ttsSpeaking ? (
                  <span className="run-pulse inline-block text-[10px] leading-[12px]">●</span>
                ) : (
                  <svg width="12" height="12" viewBox="0 0 14 14" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" aria-hidden="true">
                    <path d="M2 5.5h2L7 3v8L4 8.5H2z" />
                    <path d="M9.5 5a3 3 0 0 1 0 4" />
                  </svg>
                )}
              </button>
            )}
          </>
        }
        goalButton={
          todos && todos.length > 0 && (
            <button
              onClick={() => (isPhone ? setGoalBandOpen((o) => !o) : setShowGoalOverlay((o) => !o))}
              title="Show goal checklist"
              aria-label="Show goal checklist"
              className={`ml-2 rounded px-1.5 py-0.5 text-[10px] font-mono ${
                (isPhone ? goalBandOpen : showGoalOverlay) ? 'bg-zinc-800 text-zinc-200' : 'text-zinc-500 hover:text-zinc-300'
              }`}
            >
              goal · {todos.filter((t) => t.status === 'completed').length}/{todos.length}
            </button>
          )
        }
      />
      {/* The app-floor strip keeps ONE job: the machine-state dot (amber
          working / red error / emerald idle) and its label. Context, git,
          and read-aloud moved onto the composer card itself. */}
      <div className="flex items-center gap-2 px-4 pb-1 pt-0.5 font-mono text-[10px] text-zinc-600">
        <span className="flex items-center gap-2">
          <span
            className={`inline-block h-1.5 w-1.5 rounded-full ${
              streaming ? 'run-pulse bg-amber-400' : status === 'error' ? 'bg-red-500' : 'bg-emerald-600'
            }`}
          />
          {streaming ? 'working' : status}
        </span>
        {/* #770 stage 2: the detached-processes chip renders nothing unless a
            process is running, so the strip keeps its one job when idle. */}
        <DetachedProcessesChip />
      </div>
    </main>
  )
}


/** Image staged for sending; dataUrl doubles as the thumbnail src. */
interface ImageAttachment {
  name: string
  dataUrl: string
}

const MAX_IMAGE_BYTES = 5_000_000
// Files at or under this ride inline in the message as a fenced block;
// anything bigger is staged in the workspace and referenced by path.

const MAX_TEXT_BYTES = 2_000_000

/** Exported for the say wire-contract test (#226); App composes it here.
 *  Composer-condensation round: the card owns the session meta — rightSlot
 *  (context readout, git cluster, read-aloud toggle) renders on the card's
 *  TOP edge, right-aligned. */
export function Composer({
  rightSlot,
  goalButton,
}: {
  /** Session meta, top edge, right-aligned. */
  rightSlot?: ReactNode
  /** Optional goal-checklist toggle button, rendered in the composer meta row. */
  goalButton?: ReactNode
} = {}) {
  // #1107: per-field selectors instead of the full store. Composer holds the
  // Lexical editor - the most expensive full-store subscriber - so a write
  // to any unrelated field (model call, tape, another conversation's status)
  // must not re-render it. All the action fields are stable store
  // identities; only conversationId/workspace are state.
  const conversationId = useAgent((s) => s.conversationId)
  const workspace = useAgent((s) => s.workspace)
  const appendUserMessage = useAgent((s) => s.appendUserMessage)
  const appendAssistantPlaceholder = useAgent((s) => s.appendAssistantPlaceholder)
  const appendTextDelta = useAgent((s) => s.appendTextDelta)
  const setSay = useAgent((s) => s.setSay)
  const startToolCall = useAgent((s) => s.startToolCall)
  const appendToolOutput = useAgent((s) => s.appendToolOutput)
  const finishToolCall = useAgent((s) => s.finishToolCall)
  const splitAtPlanApproval = useAgent((s) => s.splitAtPlanApproval)
  const appendTape = useAgent((s) => s.appendTape)
  const startSubAgent = useAgent((s) => s.startSubAgent)
  const subAgentTextDelta = useAgent((s) => s.subAgentTextDelta)
  const subAgentToolStart = useAgent((s) => s.subAgentToolStart)
  const subAgentToolProgress = useAgent((s) => s.subAgentToolProgress)
  const subAgentToolResult = useAgent((s) => s.subAgentToolResult)
  const appendSubAgentTelemetry = useAgent((s) => s.appendSubAgentTelemetry)
  const finishSubAgent = useAgent((s) => s.finishSubAgent)
  const settleSubAgents = useAgent((s) => s.settleSubAgents)
  const setStatus = useAgent((s) => s.setStatus)
  const setModelCall = useAgent((s) => s.setModelCall)
  const setError = useAgent((s) => s.setError)
  const adoptDraft = useAgent((s) => s.adoptDraft)
  const setPendingQuestion = useAgent((s) => s.setPendingQuestion)
  const setPendingApproval = useAgent((s) => s.setPendingApproval)
  const setPendingPlanApproval = useAgent((s) => s.setPendingPlanApproval)
  const appendRawMessage = useAgent((s) => s.appendRawMessage)
  const setAbortController = useAgent((s) => s.setAbortController)
  const removeMessage = useAgent((s) => s.removeMessage)
  const status = useStatus()
  // Live ask_user card, for PTT question routing (mirror kept in a ref below
  // so the global-hotkey handlers never go stale).
  const pendingQuestion = useAgent((s) => {
    const key = s.bufferKey()
    return s.pendingQuestions[key] ?? null
  })
  // Same gate pattern for the access-mode approval and plan-approval cards:
  // a pending gate in THIS conversation must block steering/queuing (the
  // composer input is the gate's answer channel).
  const pendingApproval = useAgent((s) => {
    const key = s.bufferKey()
    return s.pendingApprovals[key] ?? null
  })
  const pendingPlanApproval = useAgent((s) => {
    const key = s.bufferKey()
    return s.pendingPlanApprovals[key] ?? null
  })
  const [input, setInput] = useState('')
  // The Lexical composer now renders real skill chips (inline nodes) instead
  // of the old canvas-measured indigo overlay (#711 phase 2). The overlay,
  // tokenRects state, and canvas measurement are gone — chips are real nodes
  // that serialize to `$name` tokens for the send path.
  const [sending, setSending] = useState(false)
  // Issue #7 queue: echoes of messages queued during this run (transcript
  // rows marked queued) + pill open state + steer-in-flight flag.
  const bufKeyForQueue = useAgent.getState().bufferKey()
  const setQueueEcho = useAgent((s) => s.setQueueEcho)
  const dropQueuedEcho = useAgent((s) => s.dropQueuedEcho)
  const markQueuedAsNormal = useAgent((s) => s.markQueuedAsNormal)
  const setSteerFlag = useAgent((s) => s.setSteer)
  const pendingQueueAutosendRef = useRef<Record<string, Array<{ id: number; text: string; skills?: string[]; images?: string[] }>>>({})
  // #1229 review round 16: batch signatures this session already
  // accepted. The drain ref is single-shot (the send's finally deletes
  // it before firing), so a later snapshot that still carries the same
  // batch - the accept POST still in flight, or a poll racing the
  // server clear - must not reinstall and re-fire the prompts.
  const acceptedHandoffBatchesRef = useRef<Set<string>>(new Set())
  // Re-read the context endpoint and apply it only if no newer update
  // landed while the request was in flight.
  const refreshContext = (convId: number) => {
    const gen = bumpContextGen(convId)
    getContext(convId)
      .then((c) => {
        if (gen !== currentContextGen(convId)) return
        applyContext(convId, c.context_tokens ?? 0, c.context_window, c.context_model, c.cost_spent ?? null, c.completion_tokens_total,
          c.token_ceiling ? { spent: c.tokens_spent, ceiling: c.token_ceiling, estimated: c.tokens_estimated } : null)
      })
      .catch(() => {})
  }
  // Buffer key of the conversation with a send closure in flight (issue #10:
  // several chats can run at once — gates and the Stop button are scoped to
  // the conversation they belong to, not to the whole app).
  const [sendingKey, setSendingKey] = useState<string | null>(null)
  const [attachments, setAttachments] = useState<Attachment[]>([])
  const [images, setImages] = useState<ImageAttachment[]>([])
  const [dragOver, setDragOver] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const streaming = status === 'thinking' || status === 'running-tool'
  // Agent chats (issue #41): the composer files standing instructions, it
  // never starts a run.
  const agentChatByConv = useAgent((s) => s.agentChatByConv)
  const isAgentChat =
    conversationId !== null && Boolean(agentChatByConv[String(conversationId)])

  // The Lexical composer handles its own auto-grow; the old textarea height
  // reset is no longer needed (removed with the overlay in #711 phase 2).

  // ---- skills (/ autocomplete + chips, $ inline invocation) ----
  const [skills, setSkills] = useState<SkillInfo[]>([])
  const [skillMenuOpen, setSkillMenuOpen] = useState(false)
  const [skillQuery, setSkillQuery] = useState('')
  const [skillIndex, setSkillIndex] = useState(0)
  // True only after the user points at a row (arrows or hover). Enter commits
  // a skill solely on this explicit selection; otherwise Enter sends the
  // literal text — typing a message that starts with "/" stays possible.
  const [skillNavigated, setSkillNavigated] = useState(false)
  /** Which character opened the menu: '/' adds a chip, '$' completes inline. */
  const [skillTrigger, setSkillTrigger] = useState<'/' | '$'>('/')
  // Composer editor handle for focus (Lexical composer replaces the old
  // textarea; focus targets the editor root element).
  const composerRef = useRef<ComposerHandle | null>(null)
  // #1456 review: dictate-before-approve handshake for the round card.
  // Enter routes the composer's dictated text to the card (yaah-round-
  // dictate); the card applies it and reports back (yaah-round-
  // dictated). Only an APPLIED transcript may approve - an unmatched
  // one leaves the transcript in the composer and does not submit.
  const roundDictateReq = useRef(0)
  const roundAwaited = useRef<number | null>(null)
  useEffect(() => {
    const onDictated = (e: Event) => {
      const { callId, requestId, applied } =
        (e as CustomEvent<{ callId: string; requestId: number; applied: boolean }>).detail ?? {}
      if (roundAwaited.current !== requestId || requestId === 0) return
      roundAwaited.current = null
      if (!applied) {
        // #1456 review round 4: the card owns the user-facing message
        // (an ambiguous shared label explains itself on the card and in
        // the footer); the composer adds no toast - the transcript stays
        // in the composer and nothing is submitted.
        return
      }
      // The card re-rendered with the answer applied; approve after the
      // render flush so the card's approve listener re-subscribes with
      // the fresh picks (not the ones from before the dictation).
      setTimeout(() => {
        window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId } }))
      }, 0)
    }
    window.addEventListener('yaah-round-dictated', onDictated)
    return () => window.removeEventListener('yaah-round-dictated', onDictated)
    // The card's report lands in a microtask; the React re-render that
    // applies it may not have flushed yet, so the approve rides a
    // macrotask - by then the card's approve listener has re-subscribed
    // with the fresh picks (not the pre-dictation ones).
  }, [])

  // ---- voice dictation (click-to-toggle; text lands in the input) ----
  const [voiceState, setVoiceState] = useState<'idle' | 'recording' | 'transcribing'>('idle')
  const [micAvailable, setMicAvailable] = useState<boolean | null>(null) // null = checking
  const recorderRef = useRef<VoiceRecorder | null>(null)

  useEffect(() => {
    // Availability gate for the mic button. Probe fast at first: on a fresh
    // launch this request races backend startup (the supervisor may still
    // be cycling). Once the fast budget is spent, keep probing on a slow
    // cadence rather than giving up silently — the button must never depend
    // on catching a one-shot 'up' event (the supervisor emits it into a
    // webview that may not have listeners attached yet) or the user loses
    // dictation for the whole session (post-update report, 2026-10-04).
    // While unavailable the probe is the only traffic; a healthy answer
    // stops the ladder until a status event restarts it.
    let cancelled = false
    let timer = 0
    const check = (attempt = 0) => {
      if (cancelled) return
      transcribeStatus()
        .then((s) => {
          if (!cancelled) setMicAvailable(s.engine === 'cloud' ? s.cloud_configured : s.local_available)
        })
        .catch(() => {
          if (cancelled) return
          // Fast backoff for the first 9 attempts (1.5s..13.5s, ~54s
          // total), then a steady 15s poll for as long as it takes.
          const delay = attempt >= 8 ? 15_000 : 1500 * (attempt + 1)
          timer = window.setTimeout(() => check(attempt + 1), delay)
        })
    }
    check()
    const onBackendStatus = () => {
      // Supervisor events (up/down/error) force an immediate re-check;
      // drop any pending slow poll so the two ladders can't stack.
      window.clearTimeout(timer)
      check()
    }
    window.addEventListener('backend-status', onBackendStatus)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
      window.removeEventListener('backend-status', onBackendStatus)
    }
  }, [])

  // Shared mic-start with error triage (used by both click-dictation and PTT).
  const startRecorder = async () => {
    const rec = new VoiceRecorder()
    try {
      await rec.start()
    } catch (e) {
      const err = e as DOMException
      const reason =
        err?.name === 'NotAllowedError'
          ? 'permission denied'
          : err?.name === 'NotFoundError'
            ? 'no microphone found'
            : err?.message || 'unknown error'
      pushReject(`Microphone unavailable — ${reason}`)
      return null
    }
    return rec
  }

  const toggleDictation = async () => {
    if (voiceState === 'transcribing') return
    if (voiceState === 'recording') {
      setVoiceState('transcribing')
      try {
        const blob = await recorderRef.current!.stop()
        const { text } = await transcribeAudio(blob)
        if (text) {
          setInput((cur) => (cur ? `${cur.trimEnd()} ${text}` : text))
        } else {
          pushReject('Heard nothing — try speaking closer to the mic')
        }
      } catch (e) {
        pushReject(`Dictation failed: ${(e as Error).message}`)
      } finally {
        recorderRef.current = null
        setVoiceState('idle')
        composerRef.current?.focus()
      }
      return
    }
    // idle → recording
    const rec = await startRecorder()
    if (!rec) return
    recorderRef.current = rec
    setVoiceState('recording')
  }

  // Auto-stop on silence (VAD): once you've spoken and stayed quiet for
  // ~1.6s, finish the recording and transcribe. Manual click still wins.
  // Never fires for push-to-talk: the hotkey release is the only stop.
  useEffect(() => {
    if (voiceState !== 'recording' || pttHeldRef.current) return
    const id = window.setInterval(() => {
      const rec = recorderRef.current
      if (!rec) return
      const m = rec.metrics()
      if (m.speechStarted && m.silenceMs >= 1600) void toggleDictation()
    }, 200)
    return () => window.clearInterval(id)
  }, [voiceState])

  // ---- push-to-talk: system-wide hotkey, hold = record, release = send ----
  // Spec (2026-09-13): global accelerator via tauri-plugin-global-shortcut;
  // release transcribes and sends as its own message (same path as Enter,
  // from the background, no focus steal). Empty/silent recordings are a
  // silent no-op. PTT takes the mic from click-dictation (which is
  // cancelled and discarded). Registration failure → warning toast, PTT
  // stays off until re-picked in Settings.
  //
  // Interrupt (2026-09-13): pressing the hotkey while a turn is running
  // cancels that turn first (same path as the Stop button), so a new
  // dictation never queues behind a long run.
  //
  // Question routing (2026-09-13): while an ask_user card is up, the PTT
  // transcript is routed to that question instead of the composer — a fuzzy
  // match on an option label answers it directly, anything else fills the
  // free-text "Something else…" box. Dictated in a different language than
  // the labels? Rejected with a hint (a match would not mean what the user
  // thinks it means).
  const pttHeldRef = useRef(false)
  const pttTargetRef = useRef<{ conversationId: number | null; workspace: string } | null>(null)
  const pttBusyRef = useRef(false) // a release is still transcribing/sending
  const prevTitleRef = useRef('')
  const voiceStateRef = useRef<'idle' | 'recording' | 'transcribing'>('idle')
  // PTT routes dictated text to the pending gate rather than steering it.
  // The refs stay live while the global hotkey handler remains mounted.
  const pendingQuestionRef = useRef<PendingQuestion | null>(null)
  const anyQuestionRef = useRef<PendingQuestion | null>(null)
  const anyQuestion = useAgent((s) => Object.values(s.pendingQuestions)[0] ?? null)
  useEffect(() => {
    anyQuestionRef.current = anyQuestion
  }, [anyQuestion])
  // #1456 review: sync the conversation-scoped pending question into
  // the PTT ref too - before this the ref was never assigned, so the
  // round-router branch below could never fire and a dictated answer
  // fell through to steering (whose pending-question guard then
  // dropped it).
  const pendingQuestionForPtt = useAgent((s) => s.pendingQuestions[s.bufferKey()] ?? null)
  useEffect(() => {
    pendingQuestionRef.current = pendingQuestionForPtt
  }, [pendingQuestionForPtt])
  const anyApprovalRef = useRef<PendingApproval | null>(null)
  const anyApproval = useAgent((s) => Object.values(s.pendingApprovals)[0] ?? null)
  useEffect(() => {
    anyApprovalRef.current = anyApproval
  }, [anyApproval])
  const anyPlanRef = useRef<PendingPlanApproval | null>(null)
  const anyPlan = useAgent((s) => Object.values(s.pendingPlanApprovals)[0] ?? null)
  useEffect(() => {
    anyPlanRef.current = anyPlan
  }, [anyPlan])
  // Live approval card (same ref pattern: the stream handler owns the store
  // copy; PTT reads a ref so the hotkey handler never goes stale). Unscoped:
  // an approval in a background conversation must still shield its turn from
  // the interrupt below.
  // Live exit_plan card (same ref pattern): a plan waiting for approval must
  // shield its turn from the PTT interrupt, and a dictated answer resolves it.
  // Assigned after `send`/`stop` are declared below (TDZ-safe via refs).
  const sendRef = useRef<(
    text?: string,
    opts?: {
      interrupt?: boolean
      queueHandoff?: boolean
      target?: { conversationId: number | null; workspace: string }
      images?: string[]
      skills?: string[]
    },
  ) => Promise<void>>(
    async () => {},
  )

  useEffect(() => {
    voiceStateRef.current = voiceState
  }, [voiceState])

  const setPttTitle = (on: boolean) => {
    if (on) {
      prevTitleRef.current = document.title
      document.title = '● Recording — release to dictate'
    } else if (prevTitleRef.current) {
      document.title = prevTitleRef.current
      prevTitleRef.current = ''
    }
  }

  const pttPress = async () => {
    if (pttBusyRef.current) return // previous release is still in flight
    // #717: pressing the mic to dictate cuts active narration. The old
    // release-time stop left the queue running across the whole press, so a
    // long hold kept talking while the user was trying to speak. Drop it now,
    // at the moment the mic is taken.
    useTts.getState().stop()
    const targetState = useAgent.getState()
    const pttTarget = {
      conversationId: targetState.conversationId,
      workspace:
        targetState.conversationId === null
          ? (targetState.draftDestination ?? targetState.workspace)
          : targetState.workspace,
    }
    if (voiceStateRef.current === 'transcribing') return
    // Mid-run PTT queues and steers only after a non-empty transcript is
    // available. A gate remains protected and receives dictated answers via
    // the existing release-time routing below.
    if (voiceStateRef.current === 'recording') {
      // Take the mic over from click-dictation; discard its audio.
      try {
        await recorderRef.current?.stop()
      } catch {
        /* already dead — proceed */
      }
      recorderRef.current = null
      setVoiceState('idle')
    }
    const rec = await startRecorder()
    if (!rec) return
    recorderRef.current = rec
    pttHeldRef.current = true
    pttTargetRef.current = pttTarget
    setVoiceState('recording')
    setPttTitle(true)
  }

  const pttRelease = async () => {
    pttHeldRef.current = false
    setPttTitle(false)
    const rec = recorderRef.current
    if (voiceStateRef.current !== 'recording' || !rec) return
    // No speech at all (accidental tap): silently stop, send nothing.
    if (!rec.metrics().speechStarted) {
      recorderRef.current = null
      setVoiceState('idle')
      void rec.stop().catch(() => {})
      return
    }
    // The release is the commit point: capture the destination AND target
    // conversation now, before transcription. A subsequent chat switch must
    // not redirect this recording into whichever chat happens to be visible
    // when transcription finishes.
    const releaseTarget = pttTargetRef.current ?? {
      conversationId: useAgent.getState().conversationId,
      workspace: useAgent.getState().workspace,
    }
    pttTargetRef.current = null
    // Release-time snapshot for the cleanup paths: only a release that was
    // committed on an UNFILED draft owns the pin — clearing must never
    // stomp a pin made later on a different draft (or an adopted chat).
    const ownedUnfiledDraft = releaseTarget.conversationId === null
    const clearOrphanedDraftPin = () => {
      if (!ownedUnfiledDraft) return
      useAgent.getState().clearOrphanedDraftPin()
    }
    setVoiceState('transcribing')
    pttBusyRef.current = true
    try {
      const blob = await rec.stop()
      const { text, language } = await transcribeAudio(blob)
      if (!text) {
        // Empty transcript after real speech: whisper heard noise — stay
        // quiet. The release-time pin must not survive (#88): no draft
        // was filed, so the next typed draft follows the live workspace.
        useAgent.getState().clearOrphanedDraftPin()
        return
      }
      const q = pendingQuestionRef.current
      if (q) {
        // #1456: a round card's voice answer routes to the row whose
        // labels match ("question — label" prefixed labels are unique
        // across the round); a transcript matching nothing stages into
        // the card's free text through the same event.
        if (q.round && q.round.length > 0) {
          // #1456 review round 4: the router resolves the transcript to a
          // ROW + LABEL pair (resolveRoundHit) and dispatches the PAIR as
          // an object; the card pins the row directly - no re-matching in
          // the card, so an em-dash question or an apostrophe can never
          // break a split. An ambiguous shared bare label resolves to no
          // pair, and the transcript stages as free text on the card.
          const hit = resolveRoundHit(text, q.round)
          if (!hit) {
            // Language gate (the matcher's own rejection) or no clean
            // pair: keep the free-text staging path below.
            const allLabels = q.round.flatMap((rq) =>
              rq.options.map((o) => `${rq.question} — ${o.label}`),
            )
            const picked = matchOptionLabel(text, allLabels, language)
            if (picked === false) {
              clearOrphanedDraftPin()
              pushReject(
                `Heard "${text.trim().slice(0, 40)}" — dictated in a different language than the options; use one of the labels or Something else…`,
              )
              return
            }
          }
          clearOrphanedDraftPin()
          window.dispatchEvent(
            new CustomEvent('yaah-answer-ask', {
              detail: hit
                ? { callId: q.callId, roundHit: hit }
                : { callId: q.callId, answer: text.trim() },
            }),
          )
          return
        }
        const picked = matchOptionLabel(text, q.options.map((o) => o.label), language)
        if (picked === false) {
          clearOrphanedDraftPin()
          pushReject(
            `Heard "${text.trim().slice(0, 40)}" — dictated in a different language than the options; use one of the labels or Something else…`,
          )
          return
        }
        if (picked !== null) {
          clearOrphanedDraftPin()
          window.dispatchEvent(
            new CustomEvent('yaah-answer-ask', { detail: { callId: q.callId, answer: picked } }),
          )
          return
        }
        // No option matched: the transcript IS the free-text answer.
        clearOrphanedDraftPin()
        window.dispatchEvent(
          new CustomEvent('yaah-answer-ask', { detail: { callId: q.callId, answer: text.trim() } }),
        )
        return
      }
      // Approval routing: "approve/deny (it)" or yes/no resolves the gate;
      // anything else is a denial carrying the transcript as guidance.
      const ap = anyApprovalRef.current
      if (ap) {
        const t = text.trim().toLowerCase()
        clearOrphanedDraftPin()
        if (/^(approve|approve it|allow|yes|ok|go ahead|confirmed)\b/.test(t)) {
          window.dispatchEvent(
            new CustomEvent('yaah-answer-ask', { detail: { callId: ap.callId, answer: 'approve' } }),
          )
        } else {
          window.dispatchEvent(
            new CustomEvent('yaah-answer-ask', { detail: { callId: ap.callId, answer: text.trim() } }),
          )
        }
        return
      }
      // Plan routing: "approve/go ahead" approves the plan; anything else is
      // a change request for the model to incorporate.
      const pl = anyPlanRef.current
      if (pl) {
        const t = text.trim().toLowerCase()
        const decision = /^(approve|approve it|approved|allow|yes|ok|go ahead|confirmed|looks good)\b/.test(t)
          ? 'approve'
          : text.trim()
        clearOrphanedDraftPin()
        window.dispatchEvent(
          new CustomEvent('yaah-answer-plan', { detail: { callId: pl.callId, answer: decision } }),
        )
        return
      }
      const targetKey = bufferKeyFor(releaseTarget.conversationId)
      const targetStatus = useAgent.getState().statusByConv[targetKey]
      if ((targetStatus === 'thinking' || targetStatus === 'running-tool') && releaseTarget.conversationId !== null) {
        await steerInput(text.trim(), releaseTarget.conversationId)
      } else {
        void sendRef.current(text, { target: releaseTarget })
      }
    } catch (e) {
      // Transcription failed: nothing was filed, so the release-time pin
      // must not leak into the next typed draft (#88).
      clearOrphanedDraftPin()
      pushReject(`Dictation failed: ${(e as Error).message}`)
    } finally {
      recorderRef.current = null
      pttBusyRef.current = false
      setVoiceState('idle')
    }
  }

  // Register the configured accelerator once at startup; re-registered live
  // by Settings via the 'ptt-hotkey-changed' event. Pressed/Released are also
  // bridged onto window events so tests (and the capture UI) can drive the
  // handlers without the Tauri plugin.


  const registeredHotkeyRef = useRef<string | null>(null)
  const pttHandlerRef = useRef<(e: { state: string }) => void>(() => {})
  pttHandlerRef.current = (event) => {
    if (event.state === 'Pressed') void pttPress()
    else if (event.state === 'Released') void pttRelease()
  }

  const applyPttHotkey = async (hk: string): Promise<void> => {
    // Already bound to exactly this accelerator: re-registering would churn
    // the OS shortcut and toast on every unrelated settings save.
    if (hk === (registeredHotkeyRef.current ?? '')) return
    const gss = await import('@tauri-apps/plugin-global-shortcut')
    if (registeredHotkeyRef.current) {
      const old = registeredHotkeyRef.current
      registeredHotkeyRef.current = null
      
      await gss.unregister(old).catch(() => {})
    }
    if (!hk) return
    // Handlers are read through pttHandlerRef, so re-registration never
    // goes stale on press/release closures.
    await gss.register(hk, (e) => pttHandlerRef.current(e as { state: string }))
    registeredHotkeyRef.current = hk
    
  }

  useEffect(() => {
    let disposed = false
    // Route through pttHandlerRef (reassigned every render), not the
    // mount-time closures: pttPress reads `status`, and a closure captured
    // at mount would see 'idle' forever — the interrupt would never fire.
    const press = () => pttHandlerRef.current({ state: 'Pressed' })
    const release = () => pttHandlerRef.current({ state: 'Released' })
    ;(async () => {
      try {
        const cfg = await getConfig()
        const hk = cfg.voice?.ptt_hotkey ?? ''
        if (!hk || disposed) return
        await applyPttHotkey(hk)
      } catch (e) {
        if (!disposed) {
          pushReject(
            `Push-to-talk hotkey could not be registered (${errorMessage(e)}) — pick another in Settings`,
          )
        }
      }
    })()
    const onHotkeyChanged = (e: Event) => {
      const hk = (e as CustomEvent<string>).detail ?? ''
      applyPttHotkey(hk)
        .then(() => {
          if (hk) pushReject(`Push-to-talk bound to ${hk}`)
        })
        .catch((err) => {
          pushReject(
            `Hotkey ${hk || '(disabled)'} could not be registered (${errorMessage(err)})`,
          )
        })
    }
    window.addEventListener('ptt-press', press)
    window.addEventListener('ptt-release', release)
    window.addEventListener('ptt-hotkey-changed', onHotkeyChanged)
    return () => {
      disposed = true
      window.removeEventListener('ptt-press', press)
      window.removeEventListener('ptt-release', release)
      window.removeEventListener('ptt-hotkey-changed', onHotkeyChanged)
      setPttTitle(false)
      if (registeredHotkeyRef.current) {
        void import('@tauri-apps/plugin-global-shortcut').then((m) =>
          m.unregister(registeredHotkeyRef.current!).catch(() => {}),
        )
      }
    }
    // Handlers read state through refs; register once.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // ---- attachment rejection feedback (harden: silent drops are a trust bug) ----
  const [rejects, setRejects] = useState<string[]>([])
  const [sendError, setSendError] = useState<string | null>(null)
  // A turn that died mid-stream: the banner offers Resume (continue the same
  // turn server-side, no duplicate user message) and dismiss. Keyed by the
  // failing conversation's buffer (issue #39): the banner belongs to the chat
  // that failed, so switching chats must hide it — and Resume must target the
  // failed conversation, not whichever chat happens to be on screen.
  const [turnErrorByConv, setTurnErrorByConv] = useState<Record<string, string>>({})
  const screenKey = useAgent.getState().bufferKey()
  const turnError = turnErrorByConv[screenKey] ?? null
  const setTurnError = (key: string, message: string | null) =>
    setTurnErrorByConv((m) => {
      if (message === null) {
        if (!(key in m)) return m
        const next = { ...m }
        delete next[key]
        return next
      }
      return { ...m, [key]: message }
    })
  const pushReject = useCallback((msg: string) => {
    setRejects((r) => [...r.slice(-3), msg])
    // Auto-clear after 6s; each new rejection resets the timer.
    window.setTimeout(() => {
      setRejects((r) => (r.includes(msg) ? r.filter((x) => x !== msg) : r))
    }, 6000)
  }, [])

  // Issue #109: a Settings → Providers save means credentials changed; the
  // failed turn this banner remembers died on the OLD key (the backend
  // re-reads config per call), so the latch is a stale display. Drop it —
  // the user can simply send again; if the new key is also broken the next
  // turn re-latches with the fresh error.
  useEffect(() => {
    const onProvidersChanged = () => setTurnErrorByConv({})
    window.addEventListener('providers-changed', onProvidersChanged)
    return () => window.removeEventListener('providers-changed', onProvidersChanged)
  }, [])

  const loadSkills = useCallback(() => {
    listSkills()
      .then((r) => setSkills(r.skills))
      .catch(() => setSkills([]))
  }, [])

  useEffect(loadSkills, [loadSkills])

  // The menu opens when the input is exactly "/" or starts with "/" —
  // the query is whatever follows, and the list narrows as it grows. The
  // same menu serves "$": the query is the unfinished $name at the very end
  // of the input; picking one adds a chip and strips the token, same as /.
  useEffect(() => {
    const mq = menuQuery(input)
    if (mq) {
      setSkillMenuOpen(true)
      setSkillTrigger(mq.trigger)
      setSkillQuery(mq.query)
      setSkillIndex(0)
      setSkillNavigated(false)
      return
    }
    setSkillMenuOpen(false)
  }, [input])

  const filteredSkills = skills.filter((s) =>
    skillQuery ? s.name.toLowerCase().startsWith(skillQuery.toLowerCase()) : true,
  )

  const knownSkillNamesSet = useMemo(() => new Set(skills.map((s) => s.name)), [skills])

  const pickSkill = (s: SkillInfo) => {
    // Unified token flow (#105 follow-up): both triggers complete the token
    // IN the text — canonical `$name ` with a trailing space. `$` replaces
    // just the typed partial; `/` (start-of-input gesture) rewrites the
    // whole leading token. The chip is now a real Lexical node (the old
    // overlay is gone, #711 phase 2); the editor keeps the caret after the
    // inserted token.
    const mq = menuQuery(input)
    if (mq) {
      setInput(completeToken(input, mq, s.name))
      composerRef.current?.focus()
    }
    setSkillMenuOpen(false)
    setSkillNavigated(false)
  }

  // Raw "/name" + Enter auto-invokes a matching skill (Q17/Q18): the
  // literal typed text sends and deriveInvokedSkills picks up the leading
  // slash token, so the model gets chip + text. Only when nothing else is
  // staged — the PTT-style send bypasses attachments/images. Unknown
  // names fall through to a literal send (Q19).
  const sendRawSlashInvocation = (): boolean => {
    const m = LEADING_SLASH_RE.exec(input.trim())
    if (!m || !knownSkillNamesSet.has(m[1])) return false
    if (attachments.length > 0 || images.length > 0) return false
    void send(input.trim())
    setInput('')
    return true
  }

  const addImageFile = (f: File) => {
    if (!f.type.startsWith('image/')) {
      pushReject(`"${f.name}" skipped — not an image file`)
      return
    }
    if (f.size > MAX_IMAGE_BYTES) {
      pushReject(
        `"${f.name}" skipped — ${(f.size / 1_000_000).toFixed(1)} MB exceeds the 5 MB limit`,
      )
      return
    }
    const reader = new FileReader()
    reader.onload = () => {
      const dataUrl = String(reader.result)
      if (dataUrl.startsWith('data:image/')) {
        setImages((imgs) => {
          if (imgs.length >= 4) {
            pushReject(`"${f.name}" skipped — 4 images max per message`)
            return imgs
          }
          return [...imgs, { name: f.name, dataUrl }]
        })
      } else {
        pushReject(`"${f.name}" skipped — unreadable image data`)
      }
    }
    reader.onerror = () => pushReject(`"${f.name}" skipped — could not be read`)
    reader.readAsDataURL(f)
  }

  /** Unified entry for every file that enters the composer — picker, drag,
   *  or paste. Images go to the vision path; everything else is read as
   *  text: small files stage inline, large ones are copied into the
   *  workspace so the agent can read_file them. Binary content is rejected
   *  with an explanation, never silently dropped. */
  const addFiles = (files: FileList | File[]) => {
    void (async () => {
      const added: Attachment[] = []
      for (const f of Array.from(files)) {
        if (f.type.startsWith('image/')) {
          addImageFile(f)
          continue
        }
        if (f.size > MAX_TEXT_BYTES) {
          pushReject(
            `"${f.name}" skipped — ${(f.size / 1_000_000).toFixed(1)} MB exceeds the 2 MB text limit`,
          )
          continue
        }
        let content: string
        try {
          content = await f.text()
        } catch {
          pushReject(`"${f.name}" skipped — could not be read`)
          continue
        }
        if (content.includes('\u0000')) {
          pushReject(
            `"${f.name}" skipped — binary file (only images and text/code files are supported)`,
          )
          continue
        }
        if (f.size <= INLINE_LIMIT_BYTES) {
          added.push({ name: f.name, content, size: f.size })
          continue
        }
        // Large file: stage a copy in the workspace for read_file. The Default
        // workspace resolves to the home directory, so staging always has a
        // sandboxed target.
        try {
          const { path } = await uploadAttachment(workspace, f.name, content)
          added.push({ name: f.name, savedPath: path, size: f.size })
        } catch (e) {
          pushReject(`"${f.name}" skipped — could not stage file: ${(e as Error).message}`)
        }
      }
      if (added.length) setAttachments((a) => [...a, ...added])
    })()
  }

  /** One shared stream-event handler for both a fresh send and a resume:
   *  everything keys off the in-flight assistant message id and the buffer
   *  captured at send time — a stream never writes to "what's on screen".
   *  curId advances past an approved exit_plan (splitAtPlanApproval), so
   *  the execution half of the turn streams into its own message. */
  // Issue #279: per-conversation registry of the rAF text-buffer flushers,
  // so the terminal paths (done/stopped/abort) can drain a pending buffer
  // before writing final status — buffered text must never land after
  // 'idle'/'error', and a Stop must not orphan a scheduled rAF.
  const streamBufferFlushers = new Map<string, () => void>()
  // #1203: the run-event applier. The turn POST returns immediately;
  // every event arrives on the hub and lands here (send/resume wire the
  // hub listener to this applier). The name keeps the historical shape
  // (the event handler the run feeds), minus the stream-era param.
  const handleRunEvent = (bufKey: string, asstId: string) => {
    let curId = asstId
    let awaitingPostSteerEmission = false
    // True while text is allowed to flow without an emission separator: the
    // stream starts mid-emission (first emission of a fresh message), and a
    // tool event closes the emission — the next text opens a new one (#17).
    let textSinceTool = true
    // Issue #279: coalesce text deltas behind requestAnimationFrame (see
    // src/deltaBuffer.ts) — identical painted output, store-write rate
    // collapsed to at most one per frame.
    const textDeltas = createDeltaBuffer((msgId, text) =>
      useAgent.getState().appendTextDelta(bufKey, msgId, text),
    )
    streamBufferFlushers.set(bufKey, textDeltas.flush)
    const startPostSteerEmission = (firstText?: string) => {
      if (!awaitingPostSteerEmission) return false
      textDeltas.flush()
      const nextId = useAgent.getState().startAssistantEmissionAfterUser(bufKey, firstText)
      if (nextId) curId = nextId
      awaitingPostSteerEmission = false
      textSinceTool = true
      return nextId !== null
    }
    return (ev: AgentEvent, opts?: { skipTape?: boolean }) => {
    // #1229 review round 13 (bot follow-up): a LATE frame whose
    // sequence the catch-up already delivered must not append its
    // telemetry a second time - but its LIVE effects (tool row,
    // approval card, say briefing) still apply. The listener passes
    // skipTape for that frame; every telemetry write below gates on
    // it. The default (no opts) is the normal path, untouched.
    const skipTape = opts?.skipTape === true
    if (ev.type === 'skill_not_found') {
      // The user invoked a skill the backend registry doesn't know (the chip
      // renders from the UI list, which can drift from the backend cache):
      // surface it as a visible system row instead of a silent prompt note.
      appendRawMessage(bufKey, {
        id: `skill-not-found-${(ev.skills ?? []).join('-')}-${Date.now()}`,
        role: 'system',
        content: JSON.stringify({
          skill_not_found: { skills: ev.skills ?? [] },
        }),
      })
    } else if (ev.type === 'note') {
      // System notice mid-run (issue #428): rendered as a system row like
      // skill_not_found; the turn continues after it.
      appendRawMessage(bufKey, {
        id: `note-${Date.now()}`,
        role: 'system',
        content: JSON.stringify({ note: ev.text ?? '' }),
      })
    } else if (ev.type === 'compaction') {
      // #1213: a context fold committed. The chip pair (compact_history
      // tool_start/tool_result) already showed the fold AS it happened;
      // this event is the persistent record - a system note that survives
      // the turn, plus a context-endpoint refresh so the pill drops to
      // the post-fold number without waiting for the next model call.
      // #1217: the id is derived from the watermark, not the clock - the
      // history-reload reconstruction (#1217, store.ts) keys on the same
      // id, so a live marker and the reconstructed one can never both
      // survive into the same buffer as duplicates.
      const compWatermark = (ev as { watermark?: number }).watermark ?? null
      appendRawMessage(bufKey, {
        id: `compaction-${compWatermark ?? Date.now()}`,
        role: 'system',
        content: JSON.stringify({
          compaction: {
            phase: (ev as { phase?: string }).phase ?? '',
            prompt_tokens: ev.prompt_tokens ?? null,
            watermark: compWatermark,
          },
        }),
      })
      const compConvId = Number(bufKey)
      if (Number.isInteger(compConvId) && compConvId > 0) refreshContext(compConvId)
    } else if (ev.type === 'goal') {
      // #844: the post-turn completion verifier rejected a natural
      // completion. Flush iteration 1's text, surface the verifier's verdict
      // as a visible system row, and open a fresh emission for the steered
      // re-run — so the goal row sits BETWEEN the two iterations (not after
      // both are concatenated). A silent re-run would otherwise look like the
      // model just kept going.
      textDeltas.flush()
      const goal = {
        phase: ev.phase ?? 'verification_failed',
        passed: ev.passed ?? false,
        reason: ev.reason ?? '',
        nextAction: ev.nextAction ?? '',
      }
      const nextId = useAgent.getState().beginGoalIteration(bufKey, goal)
      if (nextId) {
        curId = nextId
        textSinceTool = true
      } else {
        // Last row wasn't an assistant emission (edge case): still surface
        // the verdict, then open a fresh emission so the goal row sits
        // BETWEEN iterations and the steered re-run attaches to the new
        // emission. Reset textSinceTool so the first delta starts fresh.
        appendRawMessage(bufKey, {
          id: `goal-${Date.now()}`,
          role: 'system',
          content: JSON.stringify({ goal }),
        })
        curId = useAgent.getState().appendAssistantPlaceholder(bufKey)
        textSinceTool = true
      }
    } else if (ev.type === 'text') {
      setStatus(bufKey, 'thinking')
      if (ev.text) {
        const text = textSinceTool ? ev.text : '\n' + ev.text
        textSinceTool = true
        if (!startPostSteerEmission(text)) textDeltas.push(curId, text)
      }
    } else if (ev.type === 'say') {
      // Spoken briefing (#66): captured on its message for read-aloud,
      // never rendered. #226: the wire field is `text` (loop.py ships
      // {"type":"say","text":...}); `ev.say` never existed, so briefings
      // were captured as '' and the voice always fell back to the
      // heuristic first/last-sentence read. Read `text` first; keep a
      // defensive `say` fallback in case the shape ever grows one.
      startPostSteerEmission()
      setSay(bufKey, curId, ev.text ?? ev.say ?? '')
    } else if (ev.type === 'thinking') {
      setStatus(bufKey, 'thinking')
      // Model reasoning flows onto the tape (UI-only; never stored).
      const chunk = tapeChunkForEvent(ev)
      if (chunk && !skipTape) appendTape(bufKey, chunk)
    } else if (ev.type === 'tool_start') {
      startPostSteerEmission()
      setStatus(bufKey, 'running-tool')
      textSinceTool = false
      // Buffered text must land BEFORE the call exists: emission-segment
      // content offsets are computed from message content, and a segment
      // boundary computed over un-flushed text would be wrong (#279).
      textDeltas.flush()
      // Create the call row NOW: tool_result attaches results to calls by
      // id, and a result arriving with no started call is silently dropped
      // — every live chip/rich render (inline images, #401) vanished with
      // this row (lost in the b1f4629 mic-triage extraction).
      startToolCall(bufKey, curId, ev.call_id ?? '', ev.name ?? 'tool', ev.args)
      // Telemetry tape: every tool event of the turn flows into one
      // per-conversation line that survives gaps and turn boundaries.
      if (!skipTape) appendTape(bufKey, tapeChunkForEvent(ev) ?? '')
      if (ev.name === 'ask_user' || ev.name === 'ask_round') {
        const a = (ev.args ?? {}) as {
          question?: string
          options?: Array<{ label: string; description?: string }>
          questions?: unknown
        }
        setPendingQuestion({
          callId: ev.call_id ?? '',
          question: a.question ?? '',
          // #564: normalize the model-owned payload (see askOptions.ts).
          options: normalizeAskOptions(a.options),
          // #1456: an ask_round frame carries the round rows.
          ...(ev.name === 'ask_round'
            ? { round: normalizeRoundQuestions(a.questions) }
            : {}),
          convKey: bufKey,
        })
      }
      if (ev.name === 'exit_plan') {
        const a = (ev.args ?? {}) as { plan?: string }
        setPendingPlanApproval({
          callId: ev.call_id ?? '',
          plan: a.plan ?? '',
          convKey: bufKey,
        })
      }
    } else if (ev.type === 'file_changes') {
      appendRawMessage(bufKey, {
        id: `file-changes-${Date.now()}`,
        role: 'system',
        content: JSON.stringify({
          file_changes: {
            files: ev.files ?? [],
            added: ev.added ?? 0,
            deleted: ev.deleted ?? 0,
            // #1362: the live-writer collision marker rides the same row.
            ...(ev.collisions ? { collisions: ev.collisions } : {}),
          },
        }),
      })
    } else if (ev.type === 'tool_progress') {
      if (ev.chunk) {
        appendToolOutput(bufKey, curId, ev.call_id ?? '', ev.chunk)
        if (!skipTape) appendTape(bufKey, tapeChunkForEvent(ev) ?? '')
      }
    } else if (ev.type === 'tool_result') {
      finishToolCall(bufKey, curId, ev.call_id ?? '', ev.result, ev.duration_ms)

      // Close the call's tape segment: response summary + duration.
      // #445: the server-measured duration is preferred (it is correct
      // even when the chip started before this client connected); the
      // client clock pair stays the fallback for pre-#445 servers.
      {
        const callId = ev.call_id ?? ''
        const msg = (useAgent.getState().messagesByConv[bufKey] ?? []).find((m) => m.id === curId)
        const tc = msg?.toolCalls?.slice().reverse().find((t) => t.id === callId)
        const clientMs = clientElapsedMs(tc?.startedAt, tc?.finishedAt)
        const elapsed =
          ev.duration_ms !== undefined
            ? formatElapsed(ev.duration_ms)
            : clientMs !== undefined
              ? formatElapsed(clientMs)
              : undefined
        if (!skipTape) appendTape(bufKey, tapeChunkForEvent(ev, elapsed) ?? '')
      }
      if (ev.name === 'ask_user' || ev.name === 'ask_round') {
        setPendingQuestion((q) => (q && q.callId === ev.call_id ? null : q))
      }
      // #855: TodoWrite carries the updated checklist in its result. Keep the
      // store's todosByConv in sync so the goal card reflects it live.
      // #868: an explicit objective refreshes the durable summary so the goal
      // card shows the agent's current understanding in lockstep with the
      // checklist. Persist it only when present (an absent objective leaves
      // the existing summary intact).
      if (ev.name === 'TodoWrite' && ev.result && typeof ev.result === 'object') {
        const result = ev.result as { todos?: TodoItem[]; objective?: string }
        const todos = result.todos
        if (Array.isArray(todos)) {
          useAgent.getState().setTodos(bufKey, todos)
        }
        if (typeof result.objective === 'string' && result.objective.trim()) {
          useAgent.getState().setObjective(bufKey, result.objective.trim())
        }
      }
      if (ev.name === 'exit_plan') {
        setPendingPlanApproval((p) => (p && p.callId === ev.call_id ? null : p))
        // Approved -> the rest of the turn is implementation: split the live
        // message so the pre-plan emission stays its own (foldable) block.
        const nid = splitAtPlanApproval(bufKey, curId)
        if (nid) {
          curId = nid
          // Fresh block: its first emission needs no separator line.
          textSinceTool = true
        }
      }
    } else if (ev.type === 'approval_request') {
      startPostSteerEmission()
      setStatus(bufKey, 'running-tool')
      startToolCall(bufKey, curId, ev.call_id ?? '', ev.name ?? 'tool', ev.args)
      setPendingApproval({
        callId: ev.call_id ?? '',
        tool: ev.name ?? 'tool',
        args: (ev.args ?? {}) as Record<string, unknown>,
        convKey: bufKey,
      })
    } else if (ev.type === 'approval_decision') {
      setPendingApproval((a) => (a && a.callId === ev.call_id ? null : a))
    } else if (ev.type === 'sub_agent_spawned') {
      setStatus(bufKey, 'running-tool')
      // Same offset rule as tool_start: flush before the call exists (#279).
      textDeltas.flush()
      startSubAgent(
        bufKey,
        curId,
        ev.call_id ?? '',
        ev.agent_id ?? 0,
        ev.agent_type ?? 'sub-agent',
        ev.prompt ?? '',
      )
      if (!skipTape) appendTape(bufKey, `\n▸ spawned ${ev.agent_type ?? 'sub-agent'}    `)

    } else if (ev.type === 'sub_agent_progress') {
      const spawnCallId = ev.call_id ?? ''
      const tapeEvent: AgentEvent = { ...ev, type: ev.kind as AgentEvent['type'] }
      if (ev.kind !== 'tool_result') {
        const tapeChunk = tapeChunkForEvent(tapeEvent)
        if (tapeChunk) appendSubAgentTelemetry(bufKey, curId, spawnCallId, tapeChunk)
      }
      if (ev.kind === 'text' && ev.text) {
        subAgentTextDelta(bufKey, curId, spawnCallId, ev.text)
      }
      if (ev.kind === 'tool_start') {
        subAgentToolStart(bufKey, curId, spawnCallId, ev.tool_call_id ?? '', ev.name ?? 'tool', ev.args)
        appendSubAgentTelemetry(bufKey, curId, spawnCallId, `\n▸ ${ev.name ?? 'tool'}    `)
      } else if (ev.kind === 'tool_progress') {
        if (ev.chunk) subAgentToolProgress(bufKey, curId, spawnCallId, ev.tool_call_id ?? '', ev.chunk)
      } else if (ev.kind === 'tool_result') {
        // Stamps finishedAt on the child row - the client-clock fallback
        // below reads that pair.
        subAgentToolResult(bufKey, curId, spawnCallId, ev.tool_call_id ?? '', ev.result, ev.duration_ms)
        // #445: server-measured duration preferred; client clock as
        // the live fallback for servers that do not stamp it.
        {
          const msg = (useAgent.getState().messagesByConv[bufKey] ?? []).find((m) => m.id === curId)
          const childTool = msg?.toolCalls?.find((call) => call.id === spawnCallId)?.subAgent?.tools.find(
            (tool) => tool.id === ev.tool_call_id,
          )
          const clientMs = clientElapsedMs(childTool?.startedAt, childTool?.finishedAt)
          const elapsed =
            ev.duration_ms !== undefined
              ? formatElapsed(ev.duration_ms)
              : clientMs !== undefined
                ? formatElapsed(clientMs)
                : undefined
          const resultChunk = tapeChunkForEvent(tapeEvent, elapsed)
          if (resultChunk) appendSubAgentTelemetry(bufKey, curId, spawnCallId, resultChunk)
        }
      } else if (ev.kind === 'approval_request') {
        setStatus(bufKey, 'running-tool')
        setPendingApproval({
          // Approval requests carry their separate namespaced gate ID.
          callId: ev.approval_call_id ?? '',
          tool: ev.name ?? 'tool',
          args: (ev.args ?? {}) as Record<string, unknown>,
          convKey: bufKey,
        })
      } else if (ev.kind === 'approval_decision') {
        setPendingApproval((a) => (a && a.callId === ev.approval_call_id ? null : a))
      }
    } else if (ev.type === 'sub_agent_done') {
      finishSubAgent(bufKey, curId, ev.call_id ?? '', ev.status ?? 'completed', ev.turns ?? 0, ev.note, ev.duration_ms)
      // #1245: the sub's billed spend rides sub_agent_done — raise the
      // session total without waiting for the next parent usage tick
      // (sub-agent model calls never pass the parent loop's persist).
      if (ev.cost_spent != null) {
        const subDoneConvId = Number(bufKey)
        const knownDone = useAgent.getState().contextByConv[String(subDoneConvId)]
        if (Number.isInteger(subDoneConvId) && subDoneConvId > 0 && knownDone?.cost != null) {
          applyContext(subDoneConvId, knownDone.tokens, knownDone.window, knownDone.model, knownDone.cost + ev.cost_spent, knownDone.completionTokens)
        }
      }
      appendSubAgentTelemetry(
        bufKey,
        curId,
        ev.call_id ?? '',
        `\n${ev.status === 'completed' ? '✓' : ev.status === 'cancelled' ? '■' : '!'} ${ev.status ?? 'completed'} · ${ev.turns ?? 0} turns    `,
      )

    } else if (ev.type === 'error') {
      textDeltas.flush()
      setStatus(bufKey, 'error')
      setError(bufKey, ev.message ?? 'Unknown agent error')
      setTurnError(bufKey, ev.message ?? 'Unknown agent error')
      settleSubAgents(bufKey, curId)
      setPendingQuestion((q) => (q && q.convKey === bufKey ? null : q))
      setPendingApproval((a) => (a && a.convKey === bufKey ? null : a))
      setPendingPlanApproval((p) => (p && p.convKey === bufKey ? null : p))
      // #1245: a turn that ends on error still persisted every model call's
      // cost at its usage chunk, and the last tick can lag that write --
      // re-read so the chip ends at the settled total (CodeRabbit #768).
      const errConvId = Number(bufKey)
      if (Number.isInteger(errConvId) && errConvId > 0) refreshContext(errConvId)
    } else if (ev.type === 'stopped') {
      textDeltas.flush()
      setStatus(bufKey, 'idle')
      setSteerFlag(bufKey, false)
      appendTextDelta(bufKey, curId, '\n[stopped]')
      settleSubAgents(bufKey, curId)
      setPendingQuestion((q) => (q && q.convKey === bufKey ? null : q))
      setPendingApproval((a) => (a && a.convKey === bufKey ? null : a))
      setPendingPlanApproval((p) => (p && p.convKey === bufKey ? null : p))
      // Hard Stop holds the queue (#7): the queued echoes stay in the
      // transcript marked queued until the user sends or discards them.
      // No count state - the pill renders from queueEchoByConv.
      // #1245: same settle as error/done -- a Stop after a usage chunk can
      // leave the stored cost ahead of the last tick (CodeRabbit #768).
      const stopConvId = Number(bufKey)
      if (Number.isInteger(stopConvId) && stopConvId > 0) refreshContext(stopConvId)
    } else if (ev.type === 'done') {
      textDeltas.flush()
      setStatus(bufKey, 'idle')
      setSteerFlag(bufKey, false)
      // #1245: the last usage tick is one model call behind the final DB
      // total — completion tokens land with the reply, the cost row writes
      // after it. Re-read the endpoint so the chip ends the turn at the
      // authoritative session total. Generation-fenced: a queued autosend
      // can start the next turn before this resolves, and its usage ticks
      // must not be overwritten by this turn's older snapshot.
      const doneConvId = Number(bufKey)
      if (Number.isInteger(doneConvId) && doneConvId > 0) {
        refreshContext(doneConvId)
      }
      // A completed turn must leave no block pulsing: settle anything the
      // stream ended without a sub_agent_done for (defensive; the backend
      // always emits done events in the normal path).
      settleSubAgents(bufKey, curId)
      setPendingQuestion((q) => (q && q.convKey === bufKey ? null : q))
      setPendingApproval((a) => (a && a.convKey === bufKey ? null : a))
      setPendingPlanApproval((p) => (p && p.convKey === bufKey ? null : p))
      // Successful completion drains the backend queue. Any echo left after
      // injected/autosend events is stale and would expose invalid remove ids.
      if (!pendingQueueAutosendRef.current[bufKey]) setQueueEcho(bufKey, [])
    } else if (ev.type === 'title') {
      const convId = Number(bufKey)
      // #1466 review: same ownership rejection as the mirrored-run handler
      // above - an automatic title event never replaces a manual rename.
      if (ev.title && Number.isInteger(convId) && convId > 0
          && !useAgent.getState().manualTitleByConv[String(convId)]) {
        useAgent.getState().setTitle(convId, ev.title)
      }
    } else if (ev.type === 'user_injected') {
      // Soft injection landed (#7): promote the optimistic echo (matched
      // by the backend's queued-item id). Later assistant text must not keep
      // appending to the earlier emission above this user message.
      awaitingPostSteerEmission = true
      const echoes = useAgent.getState().queueEchoByConv[bufKey] ?? []
      const echo = echoes.find((e) => e.id === ev.id)
      if (echo) {
        useAgent.getState().reconcileInjected(bufKey, echo.tempId, ev.images ?? echo.images, ev.skills ?? echo.skills)
      } else if (ev.watch_notice && typeof ev.watch_notice === 'object') {
        // #1334: a watch notice has no local queue echo either (it was
        // queued by the settle path), so append the labeled row here -
        // the same meta shape the persisted row carries.
        useAgent.getState().appendRawMessage(bufKey, {
          id: `inj-${ev.id ?? Date.now()}`,
          role: 'user',
          content: ev.text ?? '',
          images: ev.images,
          skills: ev.skills,
          meta: { watch_notice: ev.watch_notice },
        })
      } else if (ev.peer_note && typeof ev.peer_note === 'object') {
        // #1333 review round 5 (CodeRabbit): a peer note has NO local
        // queue echo (the sender queued it from another chat), so the
        // echo-reconcile path inserts nothing and the owner would see the
        // note only after a history reload. Append the labeled row here:
        // the same meta shape the persisted row carries, so the chip
        // renders live exactly as it does after reload.
        useAgent.getState().appendRawMessage(bufKey, {
          id: `inj-${ev.id ?? Date.now()}`,
          role: 'user',
          content: ev.text ?? '',
          images: ev.images,
          skills: ev.skills,
          meta: { peer_note: ev.peer_note },
        })
      }
      setSteerFlag(bufKey, false)
      setQueueEcho(
        bufKey,
        echoes.filter((e) => e.id !== ev.id),
      )
    } else if (ev.type === 'queued_autosend') {
      // The run ended (naturally or on error) with messages still queued
      // (#7): the backend hands them back - fire them as fresh turns.
      // #1229 review round 6: accepting the handoff clears the
      // server-side custody record (a catch-up drain must not re-fire
      // what the live path already delivered).
      const handoffBatch = ev.items ?? []
      const handoffSig = `${bufKey}:${JSON.stringify(handoffBatch)}`
      if (!acceptedHandoffBatchesRef.current.has(handoffSig)) {
        acceptedHandoffBatchesRef.current.add(handoffSig)
        pendingQueueAutosendRef.current[bufKey] = handoffBatch
        if (Number.isInteger(Number(bufKey))) {
          // #1229 review round 16: the accept is BATCH-MATCHED - a
          // stale accept can never erase a successor run's record.
          void postAgentHandoffAccept(Number(bufKey), handoffBatch).catch(() => {})
        }
      }
    } else if (ev.type === 'model_call') {
      // Issue #43: a chat call is dispatched and nothing has come back yet.
      // #1203: the waiting readout rides the model_call event itself (the
      // hub listener feeds setModelCall); this branch keeps the status dot
      // honest.
      setStatus(bufKey, 'thinking')
    } else if (ev.type === 'usage') {
      // Exact context size of the latest model call — now emitted per call
      // (live ticks during the run), not just at turn end. Numeric
      // conversation ids only — the draft buffer has no row yet; the
      // open-time fetch covers it. cost_spent is the session cumulative
      // (#1245): the DB total at this tick, equal to turn start's stored
      // total plus the run's live spend — replacing the per-turn
      // turn_cost, which reset every turn and shrank the chip.
      const convId = Number(bufKey)
      if (Number.isInteger(convId) && convId > 0) {
        const cost = ev.cost_spent ?? ev.turn_cost ?? null
        // Window re-resolution is sticky: once resolved, reuse the known
        // value instead of re-fetching per tick.
        const known = useAgent.getState().contextByConv[String(convId)]
        // #1342: the usage tick carries the dial's live slice when the
        // chat has a ceiling (the chip reads it); a ceiling-less chat
        // keeps its null slice (the chip stays hidden - unset means the
        // dial does not exist).
        const spendSlice = known?.spend ?? null
        if (known?.window) {
          applyContext(convId, ev.usage_tokens ?? 0, known.window, ev.model ?? known.model ?? null, cost, null, spendSlice)
        } else {
          // The tick's own values land first (generation-bumped, so any
          // in-flight refresh is superseded); the window is filled in by a
          // generation-fenced re-read. The tick's cost stays authoritative
          // over an older captured value, but a NEWER endpoint total wins
          // because this refresh only applies while its generation holds.
          applyContext(convId, ev.usage_tokens ?? 0, null, ev.model ?? null, cost, null, spendSlice)
          const gen = bumpContextGen(convId)
          getContext(convId)
            .then((c) => {
              if (gen !== currentContextGen(convId)) return
              // #1342: the re-read carries the endpoint's truth - the
              // live spent figure wins over the tick's stale slice.
              applyContext(convId, ev.usage_tokens ?? 0, c.context_window, ev.model ?? c.context_model, c.cost_spent ?? cost, null,
                c.token_ceiling ? { spent: c.tokens_spent, ceiling: c.token_ceiling, estimated: c.tokens_estimated } : null)
            })
            .catch(() => {})
        }
      }
    }
    }
  }

  /** Flush a conversation's coalesced text buffer if one is pending. Safe
   *  to call when no stream is active (no-op). */
  const flushTextBufferSafe = (bufKey: string) => {
    streamBufferFlushers.get(bufKey)?.()
  }

  /** #1229 review round 10 (CodeRabbit, terminal-recovery failure): the
   *  tape response's terminal event is independent of the resume cursor -
   *  an event published while this chat was unsubscribed can be the
   *  outcome even when the tail read is empty. A done/stopped here means
   *  the run is over (the live `running` flag lags the outcome write), so
   *  the recovery must treat it as a terminal read instead of draining an
   *  empty tail off a finished run. */
  const tapeResponseIsTerminal = (
    res: { running?: boolean; outcome?: { type?: string } | null },
  ): boolean =>
    res.running === false ||
    res.outcome?.type === 'done' ||
    res.outcome?.type === 'stopped' ||
    res.outcome?.type === 'error'

  /** #1203: wait until the conversation's run reaches a terminal state.
   *  The terminal event (done/stopped) is applied by the hub listener
   *  (handleRunEvent) BEFORE this resolves - the error branch's
   *  statusByConv check sees it. The stop path ends the wait by
   *  aborting the caller's signal (the catch handles it); the run
   *  itself keeps going on the server until the cancel endpoint
   *  settles it (#1203: a client disconnect never cancels a run).
   *
   *  #1229 review (Major, the hub-recovery cluster): the wait is a
   *  STATUS poll - a socket drop before the terminal event would strand
   *  the send (the mirror's reconcile skips runLiveByConv clients, and
   *  that flag clears only after this wait returns). The recovery path:
   *  when the terminal status never lands, reconcile against BACKEND
   *  truth (the tape's running flag + the persisted transcript) instead
   *  of waiting forever on an event that may already be history. */
  const reconcileTerminalFromTape = async (
    bufKey: string,
    cid: number,
    optsDeliveredSeq?: () => number,
    optsCancelled?: () => boolean,
  ) => {
    const key = bufKey
      // #1229 review round 16: when THIS read began. A gate card a
      // later poll hydrated from a newer read is not this read's to
      // retire (a successor run's live card survives).
      const resReadAt = Date.now()
    try {
      const res = await getAgentTape(cid, useAgent.getState().tapeContiguousSeq(key))
      if (optsCancelled?.()) return false
      // #1229 review round 5: a LIVE run still gets tape catch-up. The
      // mirror's reconcile skips runLiveByConv clients by design (this
      // send OWNS the narration), so a frame missed before the
      // subscription registered - an ask_user tool_start most of all -
      // had no other recovery: the run parks on an answer with no card.
      // The events drain through the same tape lane (dedup by tape_seq
      // against the delivered cursors; the question lane syncs through
      // tapeQuestionAction - set on the ask, cleared by the result).
      // Text/tool ROWS stay hub-owned while live (thinking is UI-only
      // and cannot be restored from rows); the wait keeps polling for
      // the terminal status.
      const stC = useAgent.getState()
      const catchUp = (after: number) => {
        const first = res.events[0]?.tape_seq
        if (first !== undefined && first > after + 1) stC.advanceTapeFloor(key, first - 1)
        // #1229 review round 10: a LIVE frame already delivered is
        // claimed in the shared lane here too (the #1182 round-14
        // contract: a late socket frame for the same event must not
        // append it a second time). The send's delivery watermark is
        // the only thing the live path knows - without the claim a
        // drain re-appended every live thinking/tool event.
        const delivered = optsDeliveredSeq?.() ?? 0
        // #1229 review round 10: the tape's terminal frame (when the
        // read carries one) clears the question lane - a clear that
        // landed AFTER the missed telemetry would wipe the tape with
        // it. The terminal frame drains WITH the sync; anything behind
        // it drains WITHOUT (the events are still telemetry - the run
        // is over, nothing re-opens).
        const drain = (events: AgentTapeEvent[], syncQuestions: boolean) => {
          drainTapeEvents(
            key,
            events,
            (seq) => stC.claimTapeSeq(key, seq),
            syncQuestions,
            () => delivered,
          )
        }
        const terminalIdx = res.events.findIndex(
          (e) => e.type === 'done' || e.type === 'stopped' || e.type === 'error',
        )
        if (terminalIdx === -1) {
          drain(res.events, true)
        } else {
          drain(res.events.slice(0, terminalIdx + 1), true)
          drain(res.events.slice(terminalIdx + 1), false)
        }
      }
      if (res.running && !tapeResponseIsTerminal(res)) {
        // Stale only when a live question-lane write landed during the
        // request flight. Computed BEFORE the catch-up drain: the drain
        // clears the lane when a missed decision event answers the
        // question, and that clear would otherwise stamp AFTER
        // resReadAt - the snapshot's own card (opened before the
        // request) would read as stale and be skipped (CodeRabbit
        // review of 1dad2906). The threshold is the REQUEST-START stamp
        // (#1245 round 21): the old post-response capture could never
        // see a mid-flight live write as newer (the remote lane's
        // pre-request readStartedAt is the reference shape).
        const questionSnapshotStale = (useAgent.getState().questionLaneAt[key] ?? 0) > resReadAt
        catchUp(useAgent.getState().tapeContiguousSeq(key))
        // The snapshot is authoritative for the question lane while the
        // run is live: restore the card the events missed, drop one
        // already answered (the backend clears the registration the
        // moment the wait ends - a null here means answered/never asked,
        // the #1182 mid-run subscriber contract).
        const pq = res.pending_question
        const existing = useAgent.getState().pendingQuestions[key]
        // #1229 review round 16 (bot additional comment, 3444): a
        // snapshot read that began BEFORE this client's last
        // question-lane write is stale - it must not replace or clear
        // the newer live card (see the pre-drain guard above).
        if (pq && typeof pq.call_id === 'string' && pq.call_id) {
          if ((!existing || existing.callId !== pq.call_id) && !questionSnapshotStale) {
            // #1456: a round registration (kind "ask_round") hydrates
            // the round card from its questions.
            const isRound = (pq as { kind?: string }).kind === 'ask_round'
            useAgent.getState().setPendingQuestion({
              callId: pq.call_id,
              question: pq.args?.question ?? '',
              options: normalizeAskOptions(pq.args?.options),
              ...(isRound
                ? { round: normalizeRoundQuestions((pq.args as { questions?: unknown })?.questions) }
                : {}),
              convKey: key,
            })
          }
        } else if (existing && !questionSnapshotStale) {
          useAgent.getState().setPendingQuestion((q) => (q && q.convKey === key ? null : q))
        }
        // #1229 review round 16: the pending APPROVAL/PLAN gate hydrates
        // its own lane - a missed approval_request left the run parked
        // with no card to answer (the finding's scenario). Installs carry
        // openedAt so a newer LIVE card is never regressed by an older
        // tape read (the question lane's stale-read guard, mirrored).
        const gate = res.pending_gate
        // #1245 round 21 (CodeRabbit): the request-start stamp - a
        // post-response capture could never see a mid-flight live
        // install as newer.
        const gateReadStartedAt = resReadAt
        const existingGate = stC.pendingApprovals[key]
        const existingPlan = stC.pendingPlanApprovals[key]
        const liveGateNewer = (existingGate ? (existingGate.openedAt ?? Infinity) : 0) > gateReadStartedAt || (existingPlan ? (existingPlan.openedAt ?? Infinity) : 0) > gateReadStartedAt
        if (gate && typeof gate.call_id === 'string' && gate.call_id && !liveGateNewer) {
          // #1245 re-review: the registration's tape sequence rides the
          // card so a replayed older snapshot cannot masquerade as the
          // newest install (mirrors the remote recovery lane).
          const gateTapeSeq = (gate as { tape_seq?: number }).tape_seq
          const seqField = typeof gateTapeSeq === 'number' ? { tapeSeq: gateTapeSeq } : {}
          // #1245 epoch scoping: the snapshot carries the backend
          // epoch - the recovered card rides it so the sequence
          // guard stays epoch-scoped.
          const epochField = res.epoch ? { tapeEpoch: res.epoch } : {}
          if (gate.kind === 'plan') {
            stC.setPendingPlanApproval({
              callId: gate.call_id,
              plan: ((gate.args ?? {}) as { plan?: string }).plan ?? '',
              convKey: key,
              openedAt: gateReadStartedAt,
              ...seqField,
              ...epochField,
            })
          } else {
            stC.setPendingApproval({
              callId: gate.call_id,
              tool: gate.tool ?? 'tool',
              args: (gate.args ?? {}) as Record<string, unknown>,
              convKey: key,
              openedAt: gateReadStartedAt,
              ...seqField,
              ...epochField,
            })
          }
        // (A null registration deliberately does NOT clear a held
        // card here: a tape read that started BEFORE the hub delivered
        // a newer approval would wipe the live card - the same stale-
        // read race the question lane guards with openedAt. Clears ride
        // the drain lane: the decision/tool_result frame, or the
        // terminal event. The terminal-time clear lands with the
        // reconcile-before-release change.)
        }
        // #1229 review round 6: the drained queued_autosend custody
        // record - a handoff frame missed before the subscription
        // registered is recovered here (the same lane the events drain
        // through). Accepting it clears the server record so a later
        // catch-up cannot re-fire the prompts.
        if (res.handoff_items && res.handoff_items.length > 0) {
          // #1229 review round 16: batch-matched accept, deduped
          // against a batch this session already accepted.
          const handoffSig = `${key}:${JSON.stringify(res.handoff_items)}`
          if (!acceptedHandoffBatchesRef.current.has(handoffSig)) {
            acceptedHandoffBatchesRef.current.add(handoffSig)
            pendingQueueAutosendRef.current[key] = res.handoff_items
            void postAgentHandoffAccept(cid, res.handoff_items).catch(() => {})
          }
        }
        return false
      }
      catchUp(useAgent.getState().tapeContiguousSeq(key))
      // #1245 (CodeRabbit): the replayed card's identity at drain time -
      // a successor's ask_user arriving during the history reads below
      // carries a DIFFERENT callId and must survive the clear.
      const drainedQuestionCallId = useAgent.getState().pendingQuestions[key]?.callId
      // The backend says the run is OVER. Reconcile BOTH buffers: the
      // persisted transcript (the terminal rows the hub frames never
      // delivered) and the status (idle, so the wait resolves and the
      // composer reopens).
      // #1229 review round 6: the transcript is fetched FIRST and the
      // status settles only AFTER the rows merge. Setting idle first
      // let the 100ms poll resolve the wait and release ownership
      // before the rows landed - a slow or failed fetch settled the
      // send on a possibly-empty transcript, and a LATE success could
      // replace a newer run's rows. A failed fetch keeps the wait
      // alive (the retry cadence above fires again) instead of
      // settling on incomplete rows.
      // preserveIds carries this client's own rows across the rebuild
      // (an empty list is a valid merge, never a local takeover).
      // #1229 review round 16 (CodeRabbit minor): the terminal reload
      // carries the row's durable fold metadata (the conversation-open
      // path's shape) - a live compaction event inserted a marker the
      // reload supplies no metadata for, and loadHistory dropped it
      // (the user saw the fold during the turn, then lost it at the
      // settle). Best-effort: an old row (or a failed read) loads
      // without metadata, as before.
      let compactionMeta: { watermark?: number | null; summary?: string | null } | undefined
      try {
        // BOUNDED: a hung row read must not stall the settle (the
        // marker is cosmetic; the rows are the contract). 2s races the
        // read against a timer.
        const conv = await Promise.race([
          getConversation(cid),
          new Promise<null>((r) => setTimeout(() => r(null), 2000)),
        ])
        if (conv && conv.compaction_watermark !== undefined && conv.compaction_watermark !== null) {
          compactionMeta = { watermark: conv.compaction_watermark, summary: conv.compaction_summary }
        }
      } catch {
        // the fold marker survives only if the row read succeeds
      }
      if (optsCancelled?.()) return false
      // #1455: tail-only - the terminal rows the settle reconciles are
      // the newest rows; a windowed buffer stays windowed across it.
      const rows = await getMessagePage(cid, TRANSCRIPT_PAGE)
      if (optsCancelled?.()) return false
      // #1229 review round 5: `releaseProtected` is the documented
      // escape for the live-ownership guard (store.ts): the send's
      // ownership flag is still set while this wait runs, and the run
      // is OVER - the buffer's live rows are stale by definition, the
      // persisted rows replace them.
      useAgent.getState().loadHistory(cid, rows, {
        preserveIds: useAgent.getState().mirroredAssistantIds,
        releaseProtected: true,
        ...(compactionMeta ? { compaction: compactionMeta } : {}),
        ...(useAgent.getState().hasMoreByConv[String(cid)] ? { windowed: true } : {}),
      })
      // #1229 review round 16 (CodeRabbit, components.tsx:10738): the
      // custody record SURVIVES the run's retirement, so a handoff
      // frame the hub dropped is recoverable from the SETTLED snapshot
      // too - the old shape read handoff_items only while the tape
      // reported a live run, and a ws-only drop across the terminal
      // frames lost the batch forever. Dedupe against a batch the live
      // path already delivered: install only when none is held (a
      // newer live delivery wins; the drain fires once either way).
      if (res.handoff_items && res.handoff_items.length > 0) {
        // #1229 review round 16: batch-matched accept, deduped
        // against a batch this session already accepted (the drain
        // ref is single-shot - a later settled snapshot must not
        // re-install and re-fire the prompts).
        const handoffSig = `${key}:${JSON.stringify(res.handoff_items)}`
        if (!acceptedHandoffBatchesRef.current.has(handoffSig)) {
          acceptedHandoffBatchesRef.current.add(handoffSig)
          pendingQueueAutosendRef.current[key] = res.handoff_items
          void postAgentHandoffAccept(cid, res.handoff_items).catch(() => {})
        }
      }
      // #1229 review round 16: the run is OVER (backend truth) - a
      // gate card recovered for it retires with it. Recency-scoped:
      // a card installed AFTER this read began belongs to a successor
      // run and survives (a live card without a stamp counts newer).
      const st = useAgent.getState()
      st.setPendingApproval((a) => (a && a.convKey === key && (a.openedAt ?? Infinity) <= resReadAt ? null : a))
      st.setPendingPlanApproval((pl) => (pl && pl.convKey === key && (pl.openedAt ?? Infinity) <= resReadAt ? null : pl))
      // #1245 (CodeRabbit): the question-lane clear runs AFTER the
      // drain - the drain can replay a missed ask frame and
      // syncTapeQuestion would reinstall a card the live done
      // already cleared; running after the drain, the replay cannot
      // strand a card for a run that is over.
      // #1245 (CodeRabbit review): identity-scoped - the clear retires
      // only the identity the drain left behind (drainedQuestionCallId);
      // a successor's card installed during the history reads survives.
      st.setPendingQuestion((q) => (q && q.convKey === key && q.callId === drainedQuestionCallId ? null : q))
      // #1229 review round 16 (CodeRabbit, components.tsx:10765): apply
      // the terminal OUTCOME the missed frames carried - a fatal error
      // missed live still restores its message and the Resume action
      // (matching handleRunEvent's live error branch); a successful
      // outcome settles normally and clears any stale strip (the
      // round-14 contract).
      if (res.outcome?.type === 'error') {
        st.setError(key, (res.outcome as { message?: string }).message ?? 'Unknown agent error')
        setTurnError(key, (res.outcome as { message?: string }).message ?? 'Unknown agent error')
        st.setStatus(key, 'error')
      } else {
        st.setError(key, null)
      }
      if (useAgent.getState().statusByConv[key] === 'thinking') useAgent.getState().setStatus(key, 'idle')
      return true
    } catch {
      // The backend is unreachable: stay in the wait (the mirror's
      // reconnect reconcile owns recovery from there).
    }
    return false
  }

  const followRunToTerminal = async (
    bufKey: string,
    cid: number,
    opts?: { deliveredSeq?: () => number; cancelled?: () => boolean },
  ) => {
    // #1229 review: bounded status poll with backend-truth recovery -
    // a missed terminal event (socket drop, fast run finishing before
    // the subscription registered) reconciles from the tape + transcript
    // instead of stranding the send at "thinking" forever.
    //
    // #1229 review round 8: the terminal catch-up. The hub is a live
    // tail - a frame published while the mirror had this chat
    // unsubscribed (a chat switch mid-send) is gone, and when the
    // terminal frame lands INSIDE the 5s recovery window the wait
    // resolves on the partial live buffer: the poll sees idle/error
    // and returns before the recovery ever fires. On terminal, when
    // the caller's delivered-sequence tracker shows a gap (the last
    // delivered frame's tape_seq > the contiguous cursor + 1), drain
    // the tape ONCE through the same lane (tape_seq dedup against the
    // delivered cursors; the OVER branch's transcript reload covers
    // the rows) before resolving. No tracker (or no gap): the existing
    // shapes are untouched.
    const POLL_MS = 100
    const RECOVER_AFTER_MS = 5000
    const started = Date.now()
    let lastRecover = 0
    // Returns true when the catch-up is done and the wait may resolve:
    // no gap (nothing missed), or the backend-truth reconcile SETTLED the
    // run (transcript reloaded, status idle/error). A gap whose reconcile
    // came back unsettled - the tape or the transcript fetch FAILED, or
    // the tape still reports the run live - keeps the wait ALIVE (same
    // contract as the periodic recovery: a failed fetch retries on the
    // cadence; it never settles on incomplete rows).
    const terminalCatchUp = async (): Promise<boolean> => {
      // #1229 review round 12 (bot follow-up): the watermark-vs-cursor
      // short-circuit is GONE. It could not prove "nothing was
      // missed": the live path claims its frames in the lane, so the
      // cursor can look whole while a tape event BETWEEN them was
      // missed - the reconcile (the backend-truth read) is the only
      // honest gap check, and it runs on EVERY terminal (the
      // round-5/6 contract; the periodic recovery does the same).
      const statusNow = () => {
        const s = useAgent.getState().statusByConv[bufKey]
        return s === 'idle' || s === 'error'
      }
      const settled = await reconcileTerminalFromTape(bufKey, cid, opts?.deliveredSeq, opts?.cancelled)
      // #1229 review round 12 (bot follow-up, the failed history
      // fetch): the OLD shape's `settled || !statusNow()` RELEASED the
      // wait on a FAILED catch-up while the conversation sat terminal
      // (!statusNow() true) - ownership released on rows that never
      // landed, no retry. The contract: settled -> resolve; failed and
      // STILL terminal -> keep the wait alive (the cadence retries);
      // failed and no longer terminal (a steer started a new run) ->
      // resolve - the NEW run's own wait owns this conversation.
      if (settled) return true
      return !statusNow()
    }
    await new Promise<void>((resolve) => {
      // #1229 review round 16 (finding #8/Stop): when this probe says
      // cancelled (Stop aborted the client controller), the wait
      // releases - reconciliation hands back to the mirror's reconnect
      // reconcile, and the send's own cleanup runs.
      const cancelled = () => opts?.cancelled?.() === true
      // #1229 review round 16: a FAILED terminal catch-up retries on
      // the 5s recovery cadence, not on every 100ms tick - the old
      // shape re-fired the tape+history pair ten times a second while
      // the backend was unreachable.
      let lastTerminalAttempt = 0
      let settling = false
      const check = window.setInterval(() => {
        // #1245 round 21 (CodeRabbit): cancellation WINS over the
        // settling guard - a Stop pressed while a settle is in flight
        // releases the wait immediately (the in-flight catch-up's own
        // cancelled checks keep it from settling on stale rows).
        if (cancelled()) {
          window.clearInterval(check)
          resolve()
          return
        }
        if (settling) return
        const status = useAgent.getState().statusByConv[bufKey]
        if (status === 'idle' || status === 'error') {
          const nowTs = Date.now()
          if (nowTs - lastTerminalAttempt < RECOVER_AFTER_MS) return
          settling = true
          lastTerminalAttempt = nowTs
          settling = true
          // Terminal: catch up any frames published while this chat
          // was unsubscribed BEFORE resolving on the partial buffer.
          // An unsettled catch-up (failed fetch, tape still live) keeps
          // the wait alive - the cadence retries. Bounded: the periodic
          // recovery's cadence takes over after RECOVER_AFTER_MS so an
          // unreachable backend can never strand the wait forever.
          void Promise.resolve()
            .then(terminalCatchUp)
            .then((done) => {
              // #1229 review round 12 (bot follow-up): the 5s bound no
              // longer releases the wait on a FAILED catch-up. An
              // unsettled catch-up (failed fetch, tape still live)
              // keeps the wait alive PAST the window - the periodic
              // cadence below takes over and resolves only when the
              // reconcile SETTLES (the rows landed). Ownership is
              // never released on incomplete rows; the stop path
              // (abort) still ends the wait.
              if (!done) {
                settling = false
                return
              }
              window.clearInterval(check)
              resolve()
            })
          return
        }
        const elapsed = Date.now() - started
        if (elapsed >= RECOVER_AFTER_MS && Date.now() - lastRecover >= RECOVER_AFTER_MS) {
          lastRecover = Date.now()
          settling = true
          void Promise.resolve()
            .then(() => reconcileTerminalFromTape(bufKey, cid, opts?.deliveredSeq, opts?.cancelled))
            .then((settled) => {
              settling = false
              if (settled) {
                window.clearInterval(check)
                resolve()
              }
            })
        }
      }, POLL_MS)
    })
  }

  const send = async (
    pttText?: string,
    opts?: {
      interrupt?: boolean
      queueHandoff?: boolean
      throwOnError?: boolean
      target?: { conversationId: number | null; workspace: string }
      images?: string[]
      skills?: string[]
    },
  ) => {
    // Push-to-talk passes explicit text: it sends as its own message and
    // must not touch (or clear) whatever draft is sitting in the composer.
    // Its target is captured at release, not read from this render after
    // asynchronous transcription.
    const isPtt = pttText !== undefined
    // An explicit target pins the destination: PTT captures its own at
    // release, and the end-of-run queue drain (#460) pins the conversation
    // that ran. Without one, the composer's render-time selection decides —
    // the historical behavior for click/Enter sends.
    const target = opts?.target
    const targetConversationId = target ? target.conversationId : conversationId
    // Draft destination (#94/#134): the pinned destination wins over the
    // stale active workspace — the destination card's Change… picker and the
    // + add-workspace flow both pin it; 0376bee dropped this read for
    // click-sends, filing the chat under the previously-selected workspace.
    const targetWorkspace = resolveSendTarget(
      target,
      targetConversationId,
      useAgent.getState().draftDestination,
      workspace,
    )
    const handedOffPayload = opts?.images !== undefined || opts?.skills !== undefined
    const text = (pttText ?? input).trim()
    if (
      (!text && (isPtt || (attachments.length === 0 && images.length === 0))) ||
      (sendingKey === (bufferKeyFor(targetConversationId)) && !opts?.queueHandoff)
    )
      return
    // Agent chat (issue #41): typed messages NEVER trigger a run — each one
    // becomes a standing instruction the agent sees at every scheduled fire.
    if (conversationId !== null && !isPtt) {
      const agentId = useAgent.getState().agentChatByConv[String(conversationId)]
      if (agentId) {
        if (!text) return
        try {
          await addAgentInstruction(agentId, text)
          appendUserMessage(String(conversationId), text)
          useAgent.getState().pushToast({
            kind: 'info',
            title: 'Standing instruction saved',
            body: 'Messages in an agent chat never start a run — this rides along at every fire.',
          })
        } catch (e) {
          useAgent.getState().pushToast({
            kind: 'error',
            title: 'Could not save standing instruction',
            body: errorMessage(e),
          })
        }
        setInput('')
        return
      }
    }
    setSending(true)
    setSendError(null)
    // #1229 review: a fresh send clears any stale pre-admission stop
    // (the flag is consumed at the admission check below; a send that
    // never reached it must not leave the stop armed for the next one).
    pendingSendStopRef.current = false

    // Structured attachments (#142): the attachments travel as data
    // alongside the message — the visible text holds only the user's words.
    // PTT skips this — the attachments belong to the untouched draft.
    const attachmentRecords = (!isPtt && !handedOffPayload)
      ? attachments.map((a) => ({
          name: a.name,
          size: a.size,
          ...(a.content !== undefined
            ? { content: a.content }
            : { path: a.path ?? a.savedPath }),
        }))
      : []
    const displayText =
      (!isPtt && !handedOffPayload && !text && attachments.length > 0 && images.length === 0)
        ? `[${attachments.length} attachment${attachments.length === 1 ? '' : 's'}]`
        : text
    const imageDataUrls = opts?.images ?? images.map((i) => i.dataUrl)
    // Skill invocations derive entirely from the message text (#105 design):
    // every valid $name token (plus a whole-message leading /name) invokes,
    // unknown names stay literal text, and the token text rides in the body
    // verbatim so the model sees the in-context usage. Menu chips are just
    // the rendered view of these tokens — there is no separate chip list.
    const invokedSkills = opts?.skills ?? deriveInvokedSkills(displayText, knownSkillNamesSet)
    // Captured draft: if the turn fails before the agent answers, the
    // composer gets it back — a failed send must not cost the prompt.
    const draft = { input, attachments, images }
    if (!isPtt && !handedOffPayload) {
      setInput('')
      setAttachments([])
      setImages([])
    }
    // Capture the turn's target buffer now: everything this turn writes —
    // optimistic messages, stream deltas, tool traces — goes there, even if
    // the user switches to another conversation mid-stream (Q11: free).
    // `let` because adopting a newly created conversation re-keys the
    // buffer: events before adoption target 'draft', after it the real id.
    let bufKey = bufferKeyFor(targetConversationId)
    const entryKey = bufKey
    setError(bufKey, null)
    // A new send supersedes a failed turn: drop the stale mid-stream banner
    // (#39) so it doesn't linger above the composer during the replacement
    // turn. (Resume remains for when the user wants the same turn continued.)
    setTurnError(bufKey, null)
    setSendingKey(bufKey)
    const userId = appendUserMessage(
      bufKey,
      displayText,
      imageDataUrls,
      invokedSkills.length ? invokedSkills : undefined,
      false,
      attachmentRecords,
    )
    const asstId = appendAssistantPlaceholder(bufKey)
    const ac = new AbortController()
    setAbortController(bufKey, ac)
    try {
      let cid: number
      // The effective destination for a first send (#94): the pinned draft
      // destination — which newConversation pins and the card's Change…
      // picker can override — else the workspace captured by the send. Both
      // the row and turn use the same destination.
      const dest = targetWorkspace
      if (targetConversationId === null) {
        // #51/#76: the draft's header pickers pin the new chat's scope —
        // written into the row at creation so the first turn already
        // resolves through the conversation (the header values ARE what
        // runs). Falls back to the current defaults when untouched.
        const ds = useAgent.getState().draftScope
        // Issue #255: provider-injected `<system_*>` control text (the
        // low-context warning) must never become the chat's name — strip it
        // before the mechanical slice.
        const created = await createConversation(stripProviderMarkup(displayText).slice(0, 40) || 'New chat', dest, {
          model: ds?.model ?? useAgent.getState().globalModel,
          effort: ds?.effort ?? useAgent.getState().globalEffort,
          // #383: the draft's sub-agent pin, when the user set one.
          subagent_model: ds?.subagent_model ?? '',
        })
        cid = created.id
        // Atomic: re-key the draft buffer (optimistic messages included).
        // If this PTT belongs to a draft the user has since left, keep that
        // draft filed but don't steal focus from the currently selected chat.
        const preserveSelection = target && useAgent.getState().conversationId !== targetConversationId
        adoptDraft(cid, preserveSelection ? { preserveSelection: true } : undefined)
        bufKey = String(cid)
        // Move the run's abort handle and in-flight marker to the new key.
        setAbortController(bufKey, ac)
        setAbortController(entryKey, null)
        setSendingKey(bufKey)
      } else {
        cid = targetConversationId
      }
      // #1229 review (Minor): a Stop that landed while the draft's
      // conversation was being created has no endpoint to cancel - the
      // pre-admission flag carries it here. Abort BEFORE the POST: the
      // conversation exists (the user sees it) but its first turn never
      // starts. The ac abort rolls the optimistic rows back through the
      // existing AbortError path.
      if (pendingSendStopRef.current) {
        pendingSendStopRef.current = false
        ac.abort()
        throw new DOMException('stopped before admission', 'AbortError')
      }
      // #895: a new run's root prompt becomes the durable objective, mirroring
      // the backend's session_goal reset (loop.py). The overlay STEPS refresh
      // live via every TodoWrite, but the SUMMARY (objectiveByConv) was only
      // re-seeded when the turn ENDED (ChatScopePickers' getConversation), so
      // a new run in an existing chat showed the PREVIOUS goal until it
      // finished. Refresh it here, at run-start — the same trigger as the
      // steps. A steer (queued mid-run) is a separate queueInput/steerInput
      // path and never reaches here, and the backend deliberately leaves
      // session_goal alone on a steer, so this is safe.
      //
      // Skip image/attachment-only turns (empty text): the backend keeps the
      // last user message's goal in that case, so don't blank it.
      if (displayText.trim()) {
        useAgent.getState().setObjective(bufKey, displayText.trim())
      }
      // #895: mark the run live for the row-seed guard (ChatScopePickers must
      // not re-seed the objective from the row while this run is in flight —
      // at run-start the row still holds the previous run's session_goal).
      // Cleared in the finally below; a same-value re-seed at run-end is
      // harmless and re-asserts the authoritative row.
      useAgent.getState().setRunLive(bufKey, true)
      setStatus(bufKey, 'thinking')
      // #1203 (ADR-0036): the turn POST returns immediately ("run
      // started"); every event arrives on the hub. Subscribe FIRST (the
      // socket re-subscribes on every reconnect), then POST, then follow
      // the hub until the terminal event - the run belongs to the server;
      // this client only watches (a disconnect cannot touch it).
      // #1229 review round 5: ONE applier per send - the closure's event
    // state (emission cursor, post-steer flag, text separator, rAF text
    // buffer) must survive across frames; calling handleRunEvent INSIDE
    // the frame callback rebuilt it per frame and reset all of it.
    const applyRunEvent = handleRunEvent(bufKey, asstId)
    // #1229 review round 8: the delivered tape sequences. The hub is a
    // live tail - a frame published while the mirror had this chat
    // unsubscribed (a chat switch mid-send) is gone, and the 5s-gated
    // recovery never fires when the terminal frame lands inside the
    // window: the send would settle on the partial live buffer. The
    // wait's terminal path checks the gap (first delivered seq >
    // contiguous + 1) and drains the tape once before resolving.
    let lastDeliveredSeq = 0
    const offHub = hubOnEvent((frame) => {
        if (frame.conversation_id !== cid) return
        const ev = frame.event as unknown as AgentEvent
        if (ev.type === 'model_call') {
          setModelCall(bufKey, {
            provider: ev.provider ?? '',
            model: ev.model ?? '',
            startedAt: Date.now(),
          })
        } else {
          setModelCall(bufKey, null)
        }
        // #1229 review round 8 (fix): the delivered sequence is tracked
        // INDEPENDENTLY of the shared dedup cursor. The cursor is a
        // tape-lane concept the mirror and the fallback drain claim
        // against - a frame the live path delivered is claimed there
        // too (or the cursor advanced past it through another drain),
        // so comparing the delivered tracker against the cursor can
        // never see the gap this catch-up exists for. The tracker is
        // this send's own delivery watermark, full stop.
        // #1229 review round 10: the frame's tape sequence rides BESIDE
        // the event (hub.py pops it out of the payload) - read it from
        // the FRAME; reading the event never saw a sequence, so the
        // gap check never fired.
        const frameSeq = (frame as { tape_seq?: number }).tape_seq
        // #1229 review round 12 (bot follow-up): claim the frame's
        // sequence in the SHARED lane before applying. A frame whose
        // sequence the lane ALREADY holds (the catch-up delivered it
        // first) must not apply twice - the claim returns false and
        // the frame is dropped. An unstamped frame (no sequence) and a
        // first-delivery stamped frame both apply (the claim succeeds
        // or there is nothing to claim against). The drop is
        // telemetry-only by construction: the catch-up that claimed
        // the sequence already drained the event's chunk; the rows
        // and status the live path would have written come from the
        // transcript reload, never from a duplicate frame.
        if (typeof frameSeq === 'number') {
          const held = !useAgent.getState().claimTapeSeq(bufKey, frameSeq)
          // #1229 review round 13 (bot follow-up): the lane already
          // holds this sequence AND the event writes telemetry - the
          // catch-up delivered the chunk; a second append is the
          // finding. Suppress ONLY the telemetry write (skipTape): the
          // live effects - tool row, approval card, say briefing -
          // still apply, because the tape drain does not create those.
          if (held && tapeChunkForEvent(ev)) {
            applyRunEvent(ev, { skipTape: true })
          } else {
            applyRunEvent(ev)
          }
        } else {
          applyRunEvent(ev)
        }
        if (typeof frameSeq === 'number' && frameSeq > lastDeliveredSeq) {
          lastDeliveredSeq = frameSeq
        }
      })
      hubSubscribe(cid)
      try {
        await postAgentTurn(
          cid,
          displayText,
          dest,
          ac.signal,
          imageDataUrls,
          invokedSkills,
          false,
          attachmentRecords,
        )
        await followRunToTerminal(bufKey, cid, { deliveredSeq: () => lastDeliveredSeq, cancelled: () => ac.signal.aborted })
      } finally {
        // #1203 review: the LISTENER leaves; the hubUnsubscribe below
        // releases THIS send's OWN consumer seat only (hubSubscribe took
        // one above) - the wire subscription itself stays while another
        // consumer (the mirror's) holds the key.
        offHub()
        // #1245 round 21 (CodeRabbit): the seat leak - this send's
        // hubSubscribe incremented the key's consumer count and the
        // finally never released it; the count grew one per send and
        // the wire unsubscribe could never fire for the send's seat.
        hubUnsubscribe(cid)
      }
      // Run done: a scheduled rAF may still hold buffered text — flush
      // before the terminal status write so nothing lands after 'idle'.
      flushTextBufferSafe(bufKey)
      if (useAgent.getState().statusByConv[bufKey] !== 'error') setStatus(bufKey, 'idle')
    } catch (e) {
      setPendingQuestion((q) => (q && q.convKey === bufKey ? null : q))
      if ((e as Error).name === 'AbortError') {
        flushTextBufferSafe(bufKey)
        setStatus(bufKey, 'idle')
        const tailId = lastAssistantId(bufKey) ?? asstId
        appendTextDelta(bufKey, tailId, '\n[stopped]')
        // Stop pressed mid-delegation: settle any still-running sub-agent
        // blocks so nothing keeps pulsing after the stream is gone.
        settleSubAgents(bufKey, tailId)
      } else {
        // The turn never started (network, bad key, server down): roll back
        // the optimistic messages and restore the draft so nothing is lost.
        removeMessage(bufKey, asstId)
        removeMessage(bufKey, userId)
        // PTT has no input to clear, so its dictated text must come back
        // too — a failed send must not cost the dictation either.
        if (!handedOffPayload) {
          setInput(isPtt ? (draft.input ? `${draft.input.trimEnd()} ${text}` : text) : draft.input)
          setAttachments(draft.attachments)
          setImages(draft.images)
        }
        // Drain a pending rAF buffer before the terminal status write (#279):
        // nothing may land after 'error' — though on this path the rollback
        // above already removed the message the buffer targets.
        flushTextBufferSafe(bufKey)
        setStatus(bufKey, 'error')
        setSendError(
          `Message not sent — the agent could not be reached. Your draft was restored.`,
        )
        // A first send that never started filed nothing (#88): drop the
        // release-time pin so the restored draft follows the live
        // workspace again instead of freezing on the old one.
        useAgent.getState().clearOrphanedDraftPin()
        composerRef.current?.focus()
        if (opts?.throwOnError) throw e
      }
    } finally {
      setSending(false)
      setAbortController(bufKey, null)
      // #895: the run is over — lift the row-seed guard so the next
      // chat-switch/resume re-seeds the objective from the row again.
      useAgent.getState().setRunLive(bufKey, false)
      if (entryKey !== bufKey) useAgent.getState().setRunLive(entryKey, false)
      setSendingKey((k) => (k === entryKey || k === bufKey ? null : k))
      const autosend = pendingQueueAutosendRef.current[bufKey]
      if (autosend) {
        delete pendingQueueAutosendRef.current[bufKey]
        void drainQueueOnEnd(bufKey, autosend, send)
      }
    }
  }
  // Keep the PTT handlers pointed at the latest send (stale-closure shield).
  sendRef.current = send

  /** Continue a turn that died mid-stream: same conversation, same prompt,
   *  no duplicate user message (backend resume flag). The banner only renders
   *  for the conversation that failed (#39), so the key captured here IS the
   *  failed chat — the guard keeps a mid-click chat switch from resuming a
   *  turn into the wrong buffer. */
  const resumeTurn = async () => {
    if (conversationId === null || sending) return
    const bufKey = String(conversationId)
    if (turnErrorByConv[bufKey] === undefined) return
    setSending(true)
    setSendingKey(bufKey)
    setSendError(null)
    setTurnError(bufKey, null)
    setError(bufKey, null)
    // #1182 review round 12 (CodeRabbit, "resumeTurn ownership"): a
    // resumed turn is this client's OWN local stream - send() sets
    // runLiveByConv before the status and clears it in its finally.
    // Without it the narration ownership guard suppressed the resumed
    // turn's briefing entirely (streaming without local ownership IS
    // the mirrored-run case), and the mirror's dual-path guards stayed
    // open on a conversation this client was streaming.
    useAgent.getState().setRunLive(bufKey, true)
    const asstId = appendAssistantPlaceholder(bufKey)
    const ac = new AbortController()
    setAbortController(bufKey, ac)
    try {
      setStatus(bufKey, 'thinking')
      // #1203: the resumed turn is a server-owned run like any other -
      // subscribe to the hub FIRST, POST (resume flag), follow to the
      // terminal event.
      // #1229 review round 5: ONE applier per resume - same contract as
    // the fresh send (see the send site above).
    const applyRunEvent = handleRunEvent(bufKey, asstId)
    // #1229 review round 8: the resume wait carries the same terminal
    // catch-up as the fresh send (the delivered-sequence gap check).
    let lastDeliveredSeq = 0
    const offHub = hubOnEvent((frame) => {
        if (frame.conversation_id !== conversationId) return
        const ev = frame.event as unknown as AgentEvent
        if (ev.type === 'model_call') {
          setModelCall(bufKey, {
            provider: ev.provider ?? '',
            model: ev.model ?? '',
            startedAt: Date.now(),
          })
        } else {
          setModelCall(bufKey, null)
        }
        // #1229 review round 10: the sequence rides the FRAME, not the
        // event (same contract as the fresh-send listener above).
        const frameSeq = (frame as { tape_seq?: number }).tape_seq
        // #1229 review round 12 (bot follow-up): claim the frame's
        // sequence in the SHARED lane before applying (the resume twin
        // of the fresh-send claim). A frame whose sequence the lane
        // already holds is dropped - the catch-up delivered it first
        // (same contract as the fresh-send listener above).
        if (typeof frameSeq === 'number') {
          const held = !useAgent.getState().claimTapeSeq(bufKey, frameSeq)
          // Same telemetry-only suppression as the fresh-send listener:
          // a held sequence with a telemetry chunk skips the append
          // (skipTape), the live effects still apply.
          if (held && tapeChunkForEvent(ev)) {
            applyRunEvent(ev, { skipTape: true })
          } else {
            applyRunEvent(ev)
          }
        } else {
          applyRunEvent(ev)
        }
        if (typeof frameSeq === 'number' && frameSeq > lastDeliveredSeq) {
          lastDeliveredSeq = frameSeq
        }
      })
      hubSubscribe(conversationId)
      try {
        await postAgentTurn(
          conversationId,
          'resume',
          workspace,
          ac.signal,
          [],
          [],
          true,
        )
        await followRunToTerminal(bufKey, conversationId, { deliveredSeq: () => lastDeliveredSeq, cancelled: () => ac.signal.aborted })
      } finally {
        // #1203 review: the LISTENER leaves - the hubUnsubscribe below
        // releases THIS resume's own consumer seat only (hubSubscribe
        // took one above); the wire subscription stays while another
        // consumer (the mirror's) holds the key.
        offHub()
        // #1245 round 21 (CodeRabbit): the send path's twin - release
        // the seat this resume took.
        hubUnsubscribe(conversationId)
      }
      flushTextBufferSafe(bufKey)
      if (useAgent.getState().statusByConv[bufKey] !== 'error') setStatus(bufKey, 'idle')
    } catch (e) {
      setPendingQuestion((q) => (q && q.convKey === bufKey ? null : q))
      if ((e as Error).name === 'AbortError') {
        flushTextBufferSafe(bufKey)
        setStatus(bufKey, 'idle')
        const tailId = lastAssistantId(bufKey) ?? asstId
        appendTextDelta(bufKey, tailId, '\n[stopped]')
        settleSubAgents(bufKey, tailId)
      } else {
        setStatus(bufKey, 'error')
        setTurnError(bufKey, errorMessage(e))
        settleSubAgents(bufKey, lastAssistantId(bufKey) ?? asstId)
      }
    } finally {
      setSending(false)
      setAbortController(bufKey, null)
      // The run is over - lift the ownership flag like send() does.
      useAgent.getState().setRunLive(bufKey, false)
      setSendingKey((k) => (k === bufKey ? null : k))
    }
  }

  // #1229 review (Minor): a Stop landing while a DRAFT send is still
  // creating its conversation (conversationId null, the POST not yet
  // sent) has no endpoint to cancel - the flag below carries the stop
  // into the pre-admission window; send() checks it before posting.
  const pendingSendStopRef = useRef(false)

  const stop = () => {
    // Cancel server-side (mid-loop) - scoped to the conversation on
    // screen (issue #10: a background chat's run must keep running).
    // #1203: the cancel endpoint is the ONLY stop channel; the client
    // signal no longer tears anything down (the run is server-owned -
    // a client-side abort would only end this viewer's wait).
    if (conversationId !== null) {
      void cancelAgent(conversationId).catch(() => {})
    // #1229 review round 16 (finding #8/Stop): the server cancel is
    // the RUN's stop channel; this abort releases THIS window's own
    // wait - a stalled recovery loop can no longer hold the composer
    // past Stop. The send resolves its wait and runs its cleanup.
    useAgent.getState().abortByConv[String(conversationId)]?.abort()
      return
    }
    // #1229 review: pre-admission Stop - the draft's conversation does
    // not exist yet; remember the stop so the send aborts before the
    // POST instead of starting a run nobody stopped.
    pendingSendStopRef.current = true
  }

  /** Queue the current composer draft into the running turn (#7): POST it
   *  to the server queue (persisted with the run), echo it optimistically
   *  into the transcript marked queued, and clear the composer. */
  const queueInput = async (
    messageOverride?: string,
    targetConversationId: number | null = conversationId,
  ): Promise<boolean> => {
    const fromComposer = messageOverride === undefined
    const text = messageOverride ?? input.trim()
    if ((!text && (fromComposer ? attachments.length === 0 && images.length === 0 : true)) || targetConversationId === null) return false
    // Structured attachments (#142): queued messages carry the records as
    // data; the echoed text holds only the user's words.
    const attachmentRecords = fromComposer
      ? attachments.map((a) => ({
          name: a.name,
          size: a.size,
          ...(a.content !== undefined
            ? { content: a.content }
            : { path: a.path ?? a.savedPath }),
        }))
      : []
    const displayText =
      !text && fromComposer && attachments.length > 0 && images.length === 0
        ? `[${attachments.length} attachment${attachments.length === 1 ? '' : 's'}]`
        : text
    const skillNames = fromComposer
      ? deriveInvokedSkills(displayText, knownSkillNamesSet)
      : []
    if (fromComposer && images.length > 4) {
      useAgent.getState().pushToast({
        kind: 'error',
        title: 'Too many images',
        body: 'A message can include up to four images. Remove the extras before queuing.',
      })
      return false
    }
    const imageDataUrls = fromComposer ? images.map((image) => image.dataUrl) : []
    try {
      const targetKey = String(targetConversationId)
      const res = await queueMessage(targetConversationId, displayText || '[Image attachment]', skillNames, imageDataUrls, attachmentRecords)
      const tempId = appendUserMessage(
        targetKey,
        displayText || '[Image attachment]',
        imageDataUrls,
        skillNames,
        true,
        attachmentRecords,
      )
      const echoes = [
        ...(useAgent.getState().queueEchoByConv[targetKey] ?? []),
        { id: res.item.id, tempId, text: displayText || '[Image attachment]', images: imageDataUrls, skills: skillNames },
      ]
      setQueueEcho(targetKey, echoes)
      if (fromComposer && targetKey === bufKeyForQueue) {
        setInput('')
        setImages([])
        setAttachments([])
      }
      return true
    } catch (e) {
      useAgent.getState().pushToast({
        kind: 'error',
        title: 'Could not queue message',
        body: `${errorMessage(e)}. Your draft was kept; send it normally if the run has ended.`,
      })
      return false
    }
  }

  /** Steer (#7): interrupt the in-flight step so queued messages land at
   *  the next boundary now; the run continues with full context. */
  const steerNow = async (targetConversationId: number | null = conversationId) => {
    if (targetConversationId === null) return
    const targetKey = String(targetConversationId)
    if (useAgent.getState().pendingQuestions[targetKey] || useAgent.getState().pendingApprovals[targetKey] || useAgent.getState().pendingPlanApprovals[targetKey]) return
    setSteerFlag(targetKey, true)
    try {
      const result = await steerAgent(targetConversationId)
      // Run ended before steer arrived (#460). If the backend returned queued
      // items, start a fresh turn with them instead of failing.
      if (result.run_ended && result.queued && result.queued.length > 0) {
        setSteerFlag(targetKey, false)
        // Prevent the done handler from wiping echoes until all items are sent.
        pendingQueueAutosendRef.current[targetKey] = result.queued
        // Resolve the conversation's own workspace once (#460): same
        // contract as the end-of-run drain — never the active workspace.
        const steerWs = await resolveSendTargetAsync(
          { conversationId: targetConversationId, workspace: '' },
          targetConversationId,
          null,
          workspace,
        )
        // Drain the queue by sending items as fresh turns.
        for (const item of result.queued) {
          // Reconcile the queued echo before sending the fresh turn.
          const echoes = useAgent.getState().queueEchoByConv[targetKey] ?? []
          const echo = echoes.find((e) => e.id === item.id)
          let promoted = false
          if (echo) {
            markQueuedAsNormal(targetKey, echo.tempId)
            dropQueuedEcho(targetKey, echo.tempId)
            promoted = true
          }
          // Send the fresh turn. If it fails and we already promoted the echo,
          // restore it so the item isn't lost (it remains queued for the next
          // manual send).
          try {
            await send(item.text, { queueHandoff: true, throwOnError: true, images: item.images ?? [], skills: item.skills ?? [], target: { conversationId: targetConversationId, workspace: steerWs } })
          } catch (e) {
            if (promoted && echo) {
              // Re-add the echo so the item survives.
              const restoredEchoes = useAgent.getState().queueEchoByConv[targetKey] ?? []
              restoredEchoes.push(echo)
              setQueueEcho(targetKey, restoredEchoes)
            }
            throw e
          }
        }
      }
    } catch (e) {
      setSteerFlag(targetKey, false)
      useAgent.getState().pushToast({
        kind: 'error',
        title: 'Could not steer',
        body: `${errorMessage(e)}. The message remains queued; use Stop to end the run, or leave it for the next boundary.`,
      })
    } finally {
      // The flag clears when the injection lands (user_injected) or when
      // the run ends; this is just a safety reset if the POST failed.
      setTimeout(() => setSteerFlag(targetKey, false), 3000)
    }
  }

  const steerInput = async (
    messageOverride?: string,
    targetConversationId: number | null = conversationId,
  ) => {
    if (pendingQuestion || pendingApproval || pendingPlanApproval || targetConversationId === null) return
    if (await queueInput(messageOverride, targetConversationId)) {
      await steerNow(targetConversationId)
    }
  }

  /** Fire queued messages as fresh turns after the run ended with them
   *  still queued (#7: auto-send on natural completion or error). */
  const drainQueueOnEnd = async (
    key: string,
    items: Array<{ id: number; text: string; skills?: string[]; images?: string[] }>,
    sendQueued: (text?: string, opts?: { queueHandoff?: boolean; images?: string[]; skills?: string[]; target?: { conversationId: number | null; workspace: string } }) => Promise<void>,
  ) => {
    // The drain's destination is the conversation THAT RAN, never the
    // composer's render-time selection (#460): `sendQueued` is the `send`
    // captured by the finished turn's render — if the user has since moved
    // to a fresh draft, that closure still resolves `conversationId ===
    // null` and `send` takes the `createConversation` branch, filing a
    // brand-new chat. Pin the numeric id whenever the key is one; a draft
    // drain (still "draft") stays unpinned.
    const drainId = Number(key)
    let drainedTarget: { conversationId: number; workspace: string } | undefined
    if (Number.isInteger(drainId) && drainId > 0) {
      // Resolve the conversation's own workspace ONCE per drain; a cache
      // miss awaits the row fetch (#460, CodeRabbit major) — the drained
      // turns must never stream against the active workspace on a guess.
      const ws = await resolveSendTargetAsync(
        { conversationId: drainId, workspace: '' },
        drainId,
        null,
        workspace,
      )
      drainedTarget = { conversationId: drainId, workspace: ws }
    }
    for (const it of items) {
      const echoes = useAgent.getState().queueEchoByConv[key] ?? []
      const echo = echoes.find((e) => e.id === it.id)
      if (echo) {
        markQueuedAsNormal(key, echo.tempId)
        dropQueuedEcho(key, echo.tempId)
      }
      await sendQueued(it.text, {
        queueHandoff: true,
        images: it.images ?? [],
        skills: it.skills ?? [],
        target: drainedTarget,
      })
    }
    // Any echo without a matching backend item is stale: the backend's
    // drained list is authoritative after the run-end handoff.
    setQueueEcho(key, [])
  }

  return (
    <div
      className="imp-composer-zone flex justify-center p-3"
      onDragOver={(e) => {
        e.preventDefault()
        setDragOver(true)
      }}
      onDragLeave={() => setDragOver(false)}
      onDrop={(e) => {
        e.preventDefault()
        setDragOver(false)
        const outcome = classifyDrop(e.dataTransfer)
        if (outcome.kind === 'files') {
          addFiles(outcome.files)
        } else if (outcome.kind === 'files-but-inaccessible') {
          pushReject('The dropped file(s) could not be read by the app — attach them with the + button instead')
        }
      }}
    >
      {/* Composer-condensation round: the card is a fixed-width instrument
          (max 720px, centered — empty air stays on each side at wide
          windows) instead of stretching edge to edge. Session meta (context
          readout, git cluster, read-aloud toggle) crams onto the card's TOP
          edge via the metaSlot/rightSlot portals from ChatPanel. */}
      <div className="imp-composer-wrap relative w-full min-w-0 max-w-[720px]">
      {skillMenuOpen && (
        <div className="relative">
          <div className="absolute bottom-1 left-0 z-10 max-h-56 w-80 overflow-y-auto rounded   bg-zinc-900 shadow-lg">
            {filteredSkills.length === 0 ? (
              <div className="px-3 py-2 text-xs text-zinc-500">No matching skills</div>
            ) : (
              filteredSkills.map((s, i) => (
                <button
                  key={s.name}
                  className={`block w-full px-3 py-1.5 text-left ${
                    i === skillIndex ? 'bg-zinc-800' : 'hover:bg-zinc-800/60'
                  }`}
                  onMouseEnter={() => {
                    setSkillIndex(i)
                    setSkillNavigated(true)
                  }}
                  onMouseDown={(e) => {
                    e.preventDefault() // keep textarea focus
                    pickSkill(s)
                  }}
                >
                  <div className="font-mono text-xs text-indigo-300">
                    {skillTrigger === '$' ? '$' : '/'}
                    {s.name}
                  </div>
                  {s.description && (
                    <div className="truncate text-[10px] text-zinc-500">{s.description}</div>
                  )}
                </button>
              ))
            )}
            <div className="  px-3 py-1 text-[10px] text-zinc-600">
              ↑↓ navigate · Tab adds · Esc closes — Enter sends your text
            </div>
            <button
              className="block w-full px-3 py-1.5 text-left text-[10px] text-zinc-500 hover:text-zinc-300"
              onMouseDown={(e) => {
                e.preventDefault()
                refreshSkills().then(loadSkills)
              }}
            >
              ↻ Rescan skills folder
            </button>
          </div>
        </div>
      )}
      <div className="imp-composer-meta">
        <span className="imp-composer-meta__right">{rightSlot}</span>
        {goalButton}
      </div>
      <div

        data-composer=""

        className={`imp-composer rounded-lg border bg-zinc-800/50 transition-colors ${

          dragOver

            ? 'border-blue-500 border-dashed'

            : ' border-zinc-700 focus-within:border-blue-500'

        }`}

      >

        {images.length > 0 && (

          <div className="flex flex-wrap gap-2 px-3 pt-3">

            {images.map((img, i) => (

              <span key={i} className="relative">

                <img

                  src={img.dataUrl}

                  alt={img.name}

                  title={img.name}

                  className="h-16 rounded border border-zinc-700"

                />

                <button

                  className="absolute -right-1.5 -top-1.5 h-4 w-4 rounded-full bg-zinc-700 text-[10px] leading-4 text-zinc-300 hover:bg-red-600 hover:text-white"

                  onClick={() => setImages((arr) => arr.filter((_, j) => j !== i))}

                >

                  ×

                </button>

              </span>

            ))}

          </div>

        )}

        {attachments.length > 0 && (

          <div className="flex flex-wrap gap-1 px-3 pt-3">

            {attachments.map((a, i) => (

              <span

                key={i}

                title={a.savedPath ?? a.name}

                className="flex items-center gap-1 rounded bg-zinc-800 px-2 py-0.5 font-mono text-[10px] text-zinc-300"

              >

                {a.name}

                {a.content !== undefined && <span className="text-zinc-500">· inline</span>}

                {a.savedPath && (

                  <span className="text-zinc-500">

                    · {Math.max(1, Math.round(a.size / 1_000))} KB · staged

                  </span>

                )}

                <button

                  className="text-zinc-500 hover:text-red-400"

                  onClick={() => setAttachments((arr) => arr.filter((_, j) => j !== i))}

                >

                  ×

                </button>

              </span>

            ))}

          </div>

        )}

        {rejects.length > 0 && (

          <div className="space-y-1 px-3 pt-3" aria-live="polite">

            {rejects.map((msg, i) => (

              <p

                key={`${msg}-${i}`}

                className="rounded   bg-zinc-800/60 px-2 py-1 text-[11px] text-zinc-300"

              >

                {msg}

              </p>

            ))}

          </div>

        )}

        {sendError && (

          <div

            className="mx-3 mt-3 flex items-center justify-between gap-2 rounded border border-red-800/60 bg-red-950/40 px-2 py-1.5"

            role="alert"

          >

            <p className="text-[11px] text-red-300">{sendError}</p>

            <button

              className="shrink-0 text-[10px] text-red-400 hover:text-red-200"

              onClick={() => setSendError(null)}

            >

              dismiss

            </button>

          </div>

        )}

        {turnError && (

          <div

            className="mx-3 mt-3 flex items-center justify-between gap-2 rounded border border-red-800/60 bg-red-950/40 px-2 py-1.5"

            role="alert"

          >

            <p className="min-w-0 flex-1 truncate text-[11px] text-red-300" title={turnError}>

              The turn failed mid-stream — {turnError}

            </p>

            <button

              className="shrink-0 rounded border border-red-700 px-2 py-0.5 text-[10px] text-red-300 hover:bg-red-950"

              disabled={sending}

              onClick={() => void resumeTurn()}

            >

              Resume turn

            </button>

            <button

              className="shrink-0 text-[10px] text-red-400 hover:text-red-200"

              onClick={() => setTurnError(screenKey, null)}

            >

              dismiss

            </button>

          </div>

        )}

        <ComposerEditor

          ref={composerRef}

          value={input}

          onChange={setInput}

          knownSkills={knownSkillNamesSet}

          placeholder={

            voiceState === 'recording'

              ? pttHeldRef.current

                ? 'Recording — release the hotkey to transcribe and send'

                : 'Listening — speak your message (stops automatically on silence)'

              : voiceState === 'transcribing'

                ? 'Transcribing your message…'

                : isAgentChat

                  ? 'This is an agent chat — messages become standing instructions (they never start a run)'

                  : 'Describe a task… (drop/paste/attach images or text files; type / to load a skill)'

          }
          /* Phone pass (V2 pick): the pill's single-line editor clips the
             long placeholder; a short hint is set under the small-screen
             gate in index.css (.imp-composer-zone .composer-placeholder).
             The full hint stays the desktop + a11y text. The hook class
             rides the styled wrapper (className), which carries the inline
             size contract the gate overrides. */
          className="imp-ph"

          onKeyDown={(e) => {

            // IME safety: Enter confirming a CJK composition must never send

            // or pick a skill (isComposing is true for the whole composition).

            if (e.nativeEvent.isComposing || e.keyCode === 229) return

            if (skillMenuOpen && filteredSkills.length > 0) {

              if (e.key === 'ArrowDown') {

                e.preventDefault()

                setSkillIndex((i) => (i + 1) % filteredSkills.length)

                setSkillNavigated(true)

                return

              }

              if (e.key === 'ArrowUp') {

                e.preventDefault()

                setSkillIndex((i) => (i - 1 + filteredSkills.length) % filteredSkills.length)

                setSkillNavigated(true)

                return

              }

              if (e.key === 'Tab') {

                // Tab completes the highlighted skill but never sends.

                e.preventDefault()

                pickSkill(filteredSkills[skillIndex] ?? filteredSkills[0])

                return

              }

              if (e.key === 'Enter') {

                e.preventDefault()

                // Enter commits only an explicitly selected row; with no

                // selection it closes the menu so the literal text sends —

                // except a raw whole-message "/name" matching a skill,

                // which auto-invokes (Q17): same send path a menu pick

                // would take, with the typed text kept verbatim.

                if (skillNavigated) {

                  pickSkill(filteredSkills[skillIndex] ?? filteredSkills[0])

                } else {

                  setSkillMenuOpen(false)

                  if (sendRawSlashInvocation()) return

                  if (streaming && conversationId !== null) {

                    if (!pendingQuestion && !pendingApproval && !pendingPlanApproval) void steerInput()
                else if (pendingQuestion?.round && pendingQuestion.round.length > 0 && !pendingQuestion.question) {
                  // #1456: Enter approves a live grill round (the round
                  // card's contract); a single question keeps steering.
                  // #1456 review: dictated composer text goes to the CARD
                  // (which owns per-question matching and drafts) and the
                  // approve fires only after the card reports the answer
                  // was applied - otherwise the transcript stays in the
                  // composer while the existing picks submit in its place,
                  // and an unmatched transcript must never approve at all.
                  const dictated = input.trim()
                  if (dictated) {
                    const requestId = ++roundDictateReq.current
                    roundAwaited.current = requestId
                    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
                      detail: { callId: pendingQuestion.callId, text: dictated, requestId },
                    }))
                  } else {
                    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: pendingQuestion.callId } }))
                  }
                }

                  } else {

                    void send()

                  }

                }

                return

              }

              if (e.key === 'Escape') {

                e.preventDefault()

                setSkillMenuOpen(false)

                return

              }

            }

            if (e.key === 'Enter' && !e.shiftKey) {

              e.preventDefault()

              // Raw whole-message "/name" auto-invokes a matching skill

              // even when the menu already closed (Esc) — same contract as

              // the menu branch above (Q17).

              if (!streaming && sendRawSlashInvocation()) return

              if (streaming && conversationId !== null) {

                if (!pendingQuestion && !pendingApproval && !pendingPlanApproval) void steerInput()
                else if (pendingQuestion?.round && pendingQuestion.round.length > 0 && !pendingQuestion.question) {
                  // #1456: Enter approves a live grill round (the round
                  // card's contract); a single question keeps steering.
                  // #1456 review: dictated composer text goes to the CARD
                  // (which owns per-question matching and drafts) and the
                  // approve fires only after the card reports the answer
                  // was applied - otherwise the transcript stays in the
                  // composer while the existing picks submit in its place,
                  // and an unmatched transcript must never approve at all.
                  const dictated = input.trim()
                  if (dictated) {
                    const requestId = ++roundDictateReq.current
                    roundAwaited.current = requestId
                    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
                      detail: { callId: pendingQuestion.callId, text: dictated, requestId },
                    }))
                  } else {
                    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: pendingQuestion.callId } }))
                  }
                }

                return

              }

              void send()

            }

          }}

          onPasteFiles={addFiles}

        />

        <input

          ref={fileInputRef}

          type="file"

          multiple

          className="hidden"

          onChange={(e) => {

            addFiles(e.target.files ?? [])

            e.target.value = ''

          }}

        />

        {/* #988 phone pass (V2 pick, 2026-12-13): the scope rail doubles as
            the pill's chip strip below the small-screen gate — the rail row
            renders under the card (index.css order), showing the mode dot,
            the three scope labels, and the attach/mic glyph controls. The
            in-card rail (pickers + send) collapses to zero height there;
            the selects stay mounted, so the a11y + test contracts hold and
            the rail's open-gesture hooks keep working. Desktop untouched. */}
        <div className="imp-scope-rail imp-rail-row" data-scope-rail>

          <AccessModeControl />

          <ChatScopePickers />

          <div className="imp-rail-actions ml-auto flex items-center gap-1">

            {!streaming && input.trim().length > 0 && (

              <span className="imp-v2-hint" aria-hidden="true">↵ enter</span>

            )}

            <button

              title="Attach files"

              aria-label="Attach files"

              className="rounded p-1.5 text-zinc-400 hover:bg-zinc-800/60 hover:text-zinc-200"

              onClick={() => fileInputRef.current?.click()}

            >

              <svg

                width="14"

                height="14"

                viewBox="0 0 14 14"

                fill="none"

                stroke="currentColor"

                strokeWidth="1.5"

                strokeLinecap="round"

                aria-hidden="true"

              >

                <path d="M7 2v10M2 7h10" />

              </svg>

            </button>

            {/* #988: no mic capture on a LAN page - plain HTTP is an
                insecure context, so getUserMedia does not exist there and
                the button would be a dead control. */}
            {micAvailable === true && !IS_LAN_PAGE && (

              <button

                title={

                  voiceState === 'recording'

                    ? 'Stop and transcribe (auto-stops ~1.5s after you stop talking)'

                    : voiceState === 'transcribing'

                      ? 'Transcribing…'

                      : 'Dictate (voice to text; stops automatically on silence)'

                }

                aria-label={

                  voiceState === 'recording' ? 'Stop and transcribe' : 'Dictate (voice to text)'

                }

                aria-pressed={voiceState === 'recording'}

                className={`rounded p-1.5 ${

                  voiceState === 'recording'

                    ? 'text-red-400'

                    : voiceState === 'transcribing'

                      ? 'text-amber-300'

                      : 'text-zinc-400 hover:bg-zinc-800/60 hover:text-zinc-200'

                }`}

                onClick={() => void toggleDictation()}

              >

                {voiceState === 'transcribing' ? (

                  <span className="run-pulse inline-block text-[10px] leading-[14px]">●</span>

                ) : (

                  <svg

                    width="14"

                    height="14"

                    viewBox="0 0 14 14"

                    fill="none"

                    stroke="currentColor"

                    strokeWidth="1.5"

                    strokeLinecap="round"

                    aria-hidden="true"

                  >

                    <rect x="5" y="1.25" width="4" height="7" rx="2" />

                    <path d="M2.75 6.5a4.25 4.25 0 0 0 8.5 0M7 10.75v2" />

                  </svg>

                )}

              </button>

            )}

            {streaming || sendingKey === (useAgent.getState().bufferKey()) ? (

              <button

                type="button"

                className="imp-stop-square"

                title="Stop streaming"

                aria-label="Stop streaming"

                onClick={stop}

              >

                <svg width="10" height="10" viewBox="0 0 10 10" fill="currentColor" aria-hidden="true">

                  <rect x="2" y="2" width="6" height="6" rx="1" />

                </svg>

              </button>

            ) : (

              <button

                type="button"

                className="imp-send"

                title="Send — or press Enter"

                aria-label="Send"

                disabled={!input.trim() && attachments.length === 0 && images.length === 0}

                onClick={() => void send()}

              >

                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">

                  <path d="M12 19V6M5.5 12.5L12 6l6.5 6.5" />

                </svg>

              </button>

            )}

          </div>

        </div>

        {dragOver && (

          <div className="imp-drop-note" aria-hidden="true">

            <span>drop to attach</span>

          </div>

        )}

      </div>

      </div>
    </div>
  )
}

// ---- LAN thin-client hosting card (#988) -----------------------------------
// Settings - Connect. Toggle + port + the LAN URL to open on any device,
// plus the paired-device list with presence (last-seen based "active now")
// and per-device revoke. Save order matters: PUT the config first (the
// backend hot-applies the listener itself), then call /api/lan/apply for
// the firewall best-effort and fresh server truth.
// Desktop-only surface by construction: it lives in the desktop's own
// Settings view; a paired browser sees the same card data but the
// management routes answer 409 to it (pinned by the backend tests).

const LAN_ACTIVE_WINDOW_MS = 90_000

function formatLastSeen(ts: number): string {
  const delta = Date.now() - ts * 1000
  if (delta < LAN_ACTIVE_WINDOW_MS) return 'active now'
  const minutes = Math.round(delta / 60_000)
  if (minutes < 60) return `last seen ${Math.max(minutes, 1)} min ago`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `last seen ${hours} h ago`
  return `last seen ${Math.round(hours / 24)} d ago`
}

export function LanHostingSettingsCard() {
  const [enabled, setEnabled] = useState(false)
  const [port, setPort] = useState('8766')
  const [pairPass, setPairPass] = useState('')
  const [hasDedicatedPass, setHasDedicatedPass] = useState(false)
  const [url, setUrl] = useState('')
  const [devices, setDevices] = useState<LanSessionRow[]>([])
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)

  const refreshDevicesOnly = async () => {
    // Periodic tick: ONLY the device list + presence. Config drafts
    // (toggle, port, passphrase field) are the user's unsaved edits and
    // must never be overwritten by a background refresh.
    try {
      const sessions = await listLanSessions()
      setDevices(sessions.devices)
    } catch {
      // keep the last known list
    }
  }

  const refresh = async () => {
    try {
      const status = await getLanStatus()
      setEnabled(status.enabled)
      setPort(String(status.port))
      setUrl(status.url ?? '')
      setHasDedicatedPass(!!status.has_dedicated_passphrase)
      await refreshDevicesOnly()
    } catch {
      // The card renders with defaults; the save path reports real errors.
    }
  }

  useEffect(() => {
    void refresh()
    // Review minor: the device list and presence stamps must stay current
    // while Settings stays open - a phone that pairs mid-session appears
    // without a reopen, and 'active now' labels age correctly.
    const timer = window.setInterval(() => {
      void refreshDevicesOnly()
    }, 15000)
    return () => window.clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const save = async () => {
    setBusy(true)
    setNotice('')
    try {
      const patch: { lan_hosting: { enabled: boolean; port: number; pair_passphrase?: string } } = {
        lan_hosting: { enabled, port: Number(port) || 8766 },
      }
      if (pairPass.trim()) {
        // A typed value sets the dedicated passphrase.
        patch.lan_hosting.pair_passphrase = pairPass
        setHasDedicatedPass(true)
      }
      await updateConfig(patch)
      const applied = await applyLanHosting()
      setUrl(applied.url ?? '')
      // Round-3 review (components.tsx 12823): set the notice from the
      // apply result BEFORE the session refresh - a rejected
      // listLanSessions() must not jump to catch and replace the bind
      // error (or the on/off notice) with a raw session-list error.
      // M9: a failed bind is a real error the user must see, with the
      // stored config intact so the same or another port can be retried.
      if (applied.error) {
        setNotice(`Could not start the listener: ${applied.error} Fix the port and save again.`)
      } else {
        setNotice(applied.enabled ? 'Hosting on - open the URL on any device.' : 'Hosting off.')
      }
      // A refresh failure keeps the notice above; the list just goes stale
      // until the next 15s poll or save.
      try {
        const sessions = await listLanSessions()
        setDevices(sessions.devices)
      } catch {
        // session list is non-critical; the notice stays as set above
      }
      setPairPass('')
    } catch (e) {
      setNotice(String(e))
    } finally {
      setBusy(false)
    }
  }

  const revoke = async (id: string) => {
    try {
      await revokeLanSession(id)
      setDevices((rows) => rows.filter((row) => row.id !== id))
    } catch (e) {
      setNotice(String(e))
    }
  }

  return (
    <SettingsCard title="LAN thin client" className="w-full mb-3.5">
      <p className="mb-2.5 text-[11px] leading-relaxed text-zinc-500">
        Serve this YAAH instance to any browser on your network: open the URL,
        pair with the passphrase, and the phone becomes a remote control for
        this desktop. The passphrase is the one from Connect (remote access)
        unless you set a separate one below.
      </p>
      <p className="mb-2.5 rounded border border-amber-700/50 bg-amber-900/20 px-2 py-1.5 text-[11px] leading-relaxed text-amber-200/90">
        The LAN link is not encrypted: passphrases and tokens cross it in
        cleartext (the accepted #988 trade-off). Pair only on a trusted
        network; use a VPN or SSH tunnel away from home, and revoke a device
        if you suspect its token was captured.
      </p>
      <label className="mb-2.5 flex items-center gap-2 text-xs text-zinc-300">
        <input
          type="checkbox"
          checked={enabled}
          onChange={(e) => setEnabled(e.target.checked)}
        />
        Host the thin client on the LAN (port {port || '8766'})
      </label>
      <div className="mb-2.5 flex items-center gap-2 text-xs text-zinc-300">
        <span className="text-zinc-500">Port</span>
        <input
          value={port}
          onChange={(e) => setPort(e.target.value.replace(/[^0-9]/g, ''))}
          inputMode="numeric"
          aria-label="LAN port"
          className="w-20 rounded border border-zinc-700 bg-zinc-800 px-2 py-1 text-xs text-zinc-200"
        />
      </div>
      <div className="mb-2.5 text-xs text-zinc-300">
        <span className="text-zinc-500">Pairing passphrase&nbsp;</span>
        <input
          type="password"
          value={pairPass}
          onChange={(e) => setPairPass(e.target.value)}
          placeholder={hasDedicatedPass ? 'set - leave blank to keep' : 'uses the Connect passphrase'}
          aria-label="Dedicated pairing passphrase"
          className="w-44 rounded border border-zinc-700 bg-zinc-800 px-2 py-1 text-xs text-zinc-200 placeholder-zinc-600"
        />
      </div>
      {enabled && url && (
        <div className="mb-2.5 flex items-center gap-2 text-xs">
          <code className="rounded bg-zinc-800 px-1.5 py-0.5 text-[11px] text-zinc-300">{url}</code>
          <button
            type="button"
            className="rounded border border-zinc-600 px-1.5 py-0.5 text-[11px] text-zinc-400 hover:bg-zinc-800"
            onClick={() => {
              void navigator.clipboard?.writeText(url)
              setNotice('URL copied.')
            }}
          >
            copy
          </button>
        </div>
      )}
      {devices.length > 0 && (
        <div className="mb-2.5" aria-label="Paired devices">
          <div className="mb-1 font-mono text-[10px] uppercase tracking-wider text-zinc-500">
            Paired devices
          </div>
          {devices.map((row) => (
            <div key={row.id} className="flex items-center justify-between py-0.5 text-xs">
              <span className="truncate text-zinc-300">
                {row.name}
                <span className="ml-1.5 text-[10px] text-zinc-500">{formatLastSeen(row.last_seen)}</span>
              </span>
              <button
                type="button"
                className="rounded border border-zinc-600 px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
                onClick={() => void revoke(row.id)}
              >
                revoke
              </button>
            </div>
          ))}
        </div>
      )}
      {notice && (
        <p className="mb-2 text-[11px] text-zinc-400" role="status">
          {notice}
        </p>
      )}
      <button
        type="button"
        disabled={busy}
        onClick={() => void save()}
        className="rounded bg-zinc-700 px-3 py-1 text-xs text-zinc-100 hover:bg-zinc-600 disabled:opacity-50"
      >
        {busy ? 'Saving...' : 'Save'}
      </button>
    </SettingsCard>
  )
}


